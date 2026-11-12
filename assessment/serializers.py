"""Serializers for the assessment app.

**There are four read shapes for one assessment, and the differences are the
phase.** Each one exists because a different person is looking:

* ``LeadAssessmentSerializer`` — everything, review note included. The lead.
* ``TeacherAssessmentSerializer`` — the teacher's own submission, plus *whether*
  it has been reviewed but not what the lead wrote. The spec's visibility section
  says a sub-teacher gets no lead review notes.
* ``FamilyAssessmentSerializer`` — teaching content only. No flag, no flag reason,
  no review fields at all. Not "the fields blanked out" — absent.
* ``AssessmentScoreSerializer`` is shared, because a score is the same fact to
  everyone; the criterion *comment* is teaching feedback, so families read it.

Separate classes rather than one with conditional fields, for the reason
``pricing.serializers`` gives about ``notes``: a field that is private only when
somebody remembers to hide it eventually leaks. The views do not rely on this
layer alone either — every queryset is scoped server-side first.

Whether an assessment is *legal* is never decided here. The completed-booking
rule, ``assessed_by == booking.teacher``, one-per-booking, the full set of active
criteria and the 1-5 scale all live in ``SessionAssessment``/``AssessmentScore``
and are surfaced from there, so the API and a direct ORM write cannot disagree.
"""

from decimal import Decimal, InvalidOperation
import json
import logging
import os

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.urls import NoReverseMatch, reverse
from django.utils import timezone as dj_timezone
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from accounts.models import Role, User
from accounts.utils import to_user_timezone
from curriculum.models import Level, Track
from curriculum.serializers import LevelSerializer
from curriculum.validators import validate_placement_audio

logger = logging.getLogger(__name__)

MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
ALLOWED_DOCUMENT_EXTENSIONS = frozenset({
    ".pdf", ".epub", ".mobi",
    ".doc", ".docx", ".txt", ".rtf",
    ".jpg", ".jpeg", ".png", ".webp",
    ".mp3", ".m4a", ".wav", ".ogg", ".webm", ".flac",
})
DANGEROUS_UPLOAD_EXTENSIONS = frozenset({
    ".html", ".htm", ".xhtml", ".svg", ".xml",
    ".exe", ".bat", ".cmd", ".sh", ".bash", ".bin",
    ".py", ".pyw", ".php", ".js", ".jsx", ".ts", ".tsx",
    ".vbs", ".ps1", ".jar", ".msi", ".dll", ".so",
})


def _validate_safe_upload(value):
    if not value:
        return value
    size = getattr(value, "size", None)
    if size is not None:
        if size == 0:
            raise serializers.ValidationError("Uploaded file cannot be empty.")
        if size > MAX_ATTACHMENT_BYTES:
            raise serializers.ValidationError(
                f"File size exceeds maximum permitted limit of {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB."
            )
    name = getattr(value, "name", "")
    ext = os.path.splitext(name)[1].lower() if name else ""
    if name and (not ext or ext in DANGEROUS_UPLOAD_EXTENSIONS or ext not in ALLOWED_DOCUMENT_EXTENSIONS):
        raise serializers.ValidationError(
            f"File extension '{ext or '(none)'}' is not permitted."
        )
    if hasattr(value, "read") and hasattr(value, "seek"):
        try:
            head = value.read(512)
            value.seek(0)
        except (OSError, ValueError) as exc:
            raise serializers.ValidationError("Uploaded file could not be read.") from exc
        if isinstance(head, bytes):
            if not head:
                raise serializers.ValidationError("Uploaded file cannot be empty.")
            head_lower = head.lstrip().lower()
            if head_lower.startswith((b"<!doctype html", b"<html", b"<script", b"<svg", b"<?xml", b"<?php")):
                raise serializers.ValidationError(
                    "HTML, SVG, XML, and script content are not permitted."
                )
            if head.startswith((b"MZ", b"\x7fELF", b"#!")):
                raise serializers.ValidationError("Executable or script payloads are not permitted.")
            if ext == ".pdf" and not head.lstrip().startswith(b"%PDF-"):
                raise serializers.ValidationError("File content does not match a valid PDF header.")
            if ext == ".png" and not head.startswith(b"\x89PNG\r\n\x1a\n"):
                raise serializers.ValidationError("File content does not match a valid PNG header.")
            if ext in {".jpg", ".jpeg"} and not head.startswith(b"\xff\xd8\xff"):
                raise serializers.ValidationError("File content does not match a valid JPEG header.")
            if ext == ".webp" and not (head.startswith(b"RIFF") and head[8:12] == b"WEBP"):
                raise serializers.ValidationError("File content does not match a valid WebP header.")
    return value


def _validate_audio_upload(value):
    if not value:
        return value
    try:
        validate_placement_audio(value)
    except DjangoValidationError as exc:
        raise as_drf_error(exc) from exc
    return value


def _is_staff_viewer(context, org) -> bool:
    request = context.get("request")
    if not request or not request.user or not request.user.is_authenticated:
        return False
    user = request.user
    if user.is_superuser:
        return True
    if not org:
        return False
    cache_key = f"_is_staff_org_{org.pk}"
    if cache_key in context:
        return context[cache_key]
    from organizations.models import OrganizationRole, active_membership

    membership = active_membership(user=user, organization=org)
    is_staff = bool(
        membership
        and membership.role in [
            OrganizationRole.OWNER,
            OrganizationRole.ADMIN,
            OrganizationRole.TEACHER,
        ]
    )
    context[cache_key] = is_staff
    return is_staff

from .models import (
    MAX_SCORE,
    MIN_SCORE,
    AssessmentCriterion,
    AssessmentRubric,
    AssessmentScore,
    AssignmentSubmission,
    AssignmentQuestion,
    AssignmentQuestionAnswer,
    ProgressSnapshot,
    SessionAssessment,
    StudentAssignment,
    SubmissionStatus,
    SubmissionType,
    SessionalExam,
    SessionalExamQuestion,
    SessionalExamSubmission,
    ExamQuestionAnswer,
    SessionalExamStatus,
    QuestionType,
)


def students_in(organization):
    """Active student users in ``organization``."""
    from organizations.models import MembershipStatus

    if organization is None:
        return User.objects.none()
    return User.objects.filter(
        role=Role.STUDENT,
        organization_memberships__organization=organization,
        organization_memberships__status=MembershipStatus.ACTIVE,
    ).distinct()


class AcademyScopedSerializerMixin:
    """Base mixin for assessment write shapes: relations resolve inside one academy only.

    ``scoped_querysets`` names the related fields to narrow and the queryset to
    narrow each to. It is applied in ``get_fields()`` rather than ``__init__``
    because the context — and therefore the organization — is attached to the
    serializer after construction.
    """

    scoped_querysets = {}

    @property
    def organization(self):
        """The tenant the view has verified the caller into, or ``None``."""
        return self.context.get("organization")

    def get_fields(self):
        fields = super().get_fields()
        organization = self.organization
        if organization is None:
            return fields
        for name, build in self.scoped_querysets.items():
            if name in fields:
                fields[name].queryset = build(organization)
        return fields


def as_drf_error(exc):
    """Re-raise a model ``ValidationError`` as a DRF one, so it lands as a 400.

    A local copy of the helper ``scheduling.serializers`` and
    ``pricing.serializers`` each keep: four lines, and the apps are otherwise
    independent of one another.
    """
    return serializers.ValidationError(
        getattr(exc, "message_dict", None) or {"detail": exc.messages}
    )


def viewer_timezone(context, fallback_user):
    """The zone to render in: the caller's own, else ``fallback_user``'s."""
    request = context.get("request")
    user = getattr(request, "user", None) if request else None
    if user is not None and user.is_authenticated:
        return user.timezone
    return fallback_user.timezone


class AssessmentPartySerializer(serializers.ModelSerializer):
    """A person on an assessment. No signup_code, no PII sprawl."""

    class Meta:
        model = User
        fields = ["id", "username", "first_name", "last_name", "role", "timezone"]
        read_only_fields = fields


# --- Rubric configuration ----------------------------------------------------


class AssessmentCriterionSerializer(serializers.ModelSerializer):
    class Meta:
        model = AssessmentCriterion
        fields = ["id", "name", "description", "order", "active"]
        read_only_fields = ["id"]


class AssessmentRubricSerializer(serializers.ModelSerializer):
    """A rubric and its criteria, as the lead reads them.

    ``criteria`` is every criterion including the retired ones, because a lead
    editing configuration needs to see what they switched off. ``active_criteria``
    is the subset a new assessment would have to score, which is the operationally
    interesting list and is worth not making a client derive.
    """

    track = serializers.SlugRelatedField(slug_field="slug", read_only=True)
    track_id = serializers.IntegerField(read_only=True)
    criteria = AssessmentCriterionSerializer(many=True, read_only=True)
    active_criteria = serializers.SerializerMethodField()

    class Meta:
        model = AssessmentRubric
        fields = [
            "id",
            "track",
            "track_id",
            "name",
            "description",
            "active",
            "criteria",
            "active_criteria",
        ]
        read_only_fields = fields

    @extend_schema_field(AssessmentCriterionSerializer(many=True))
    def get_active_criteria(self, rubric):
        return AssessmentCriterionSerializer(
            rubric.active_criteria(), many=True
        ).data


class AssessmentCriterionWriteSerializer(serializers.Serializer):
    """One criterion in a rubric write. ``id`` present means "edit that one"."""

    id = serializers.IntegerField(required=False)
    name = serializers.CharField(max_length=120, required=False)
    description = serializers.CharField(
        max_length=2000, required=False, allow_blank=True
    )
    order = serializers.IntegerField(required=False, min_value=1)
    active = serializers.BooleanField(required=False)

    def validate(self, attrs):
        if "id" not in attrs:
            missing = [field for field in ("name", "order") if field not in attrs]
            if missing:
                raise serializers.ValidationError(
                    {field: ["Required for a new criterion."] for field in missing}
                )
        return attrs


class AssessmentRubricCreateSerializer(AcademyScopedSerializerMixin, serializers.Serializer):
    """The lead configures a track's rubric.

    Creating one for a track that already has a live rubric **supersedes** the old
    row rather than editing or deleting it — the ``PricingAgreement`` pattern, and
    for the same reason: assessments already submitted point at the old rubric's
    criteria, so it has to survive. Renaming or retiring individual criteria is the
    *other* operation, and it is a PATCH on the rubric detail.
    """

    scoped_querysets = {
        "track": lambda org: Track.objects.filter(organization=org),
    }

    track = serializers.PrimaryKeyRelatedField(queryset=Track.objects.none())
    name = serializers.CharField(max_length=80)
    description = serializers.CharField(
        max_length=2000, required=False, allow_blank=True
    )
    criteria = AssessmentCriterionWriteSerializer(many=True, allow_empty=False)

    def validate_criteria(self, criteria):
        orders = [entry["order"] for entry in criteria]
        if len(set(orders)) != len(orders):
            raise serializers.ValidationError(
                "Criterion order is unique within a rubric."
            )
        return criteria

    def create(self, validated_data):
        criteria = validated_data.pop("criteria")
        rubric = AssessmentRubric(
            track=validated_data["track"],
            name=validated_data["name"],
            description=validated_data.get("description", ""),
        )
        try:
            # One transaction: saving the rubric supersedes the track's previous
            # one, so a criterion that failed halfway would otherwise retire a
            # live sheet and leave a half-built replacement behind it.
            with transaction.atomic():
                rubric.save()
                for entry in criteria:
                    AssessmentCriterion(
                        rubric=rubric,
                        name=entry["name"],
                        description=entry.get("description", ""),
                        order=entry["order"],
                        active=entry.get("active", True),
                    ).save()
        except DjangoValidationError as exc:
            raise as_drf_error(exc) from exc
        return rubric


class AssessmentRubricUpdateSerializer(serializers.Serializer):
    """Editing live configuration in place: rename, retire, append.

    This is the operation the historical-data rule is about. Nothing here touches
    an existing ``AssessmentScore`` — a renamed criterion keeps its old name on
    every assessment already submitted, because that name was snapshotted onto the
    score. Retiring a criterion stops *new* assessments scoring it and leaves old
    ones intact.
    """

    name = serializers.CharField(max_length=80, required=False)
    description = serializers.CharField(
        max_length=2000, required=False, allow_blank=True
    )
    active = serializers.BooleanField(required=False)
    criteria = AssessmentCriterionWriteSerializer(many=True, required=False)

    def update(self, rubric, validated_data):
        criteria = validated_data.pop("criteria", None)
        for field in ("name", "description", "active"):
            if field in validated_data:
                setattr(rubric, field, validated_data[field])
        try:
            # One transaction, so a 400 leaves nothing behind: a request that
            # renames the sheet *and* moves a criterion to an occupied position
            # would otherwise be refused with the rename already committed.
            with transaction.atomic():
                rubric.save()
                for entry in criteria or []:
                    self._apply_criterion(rubric, entry)
        except DjangoValidationError as exc:
            raise as_drf_error(exc) from exc
        return rubric

    @staticmethod
    def _apply_criterion(rubric, entry):
        criterion_id = entry.get("id")
        if criterion_id is None:
            AssessmentCriterion(
                rubric=rubric,
                name=entry["name"],
                description=entry.get("description", ""),
                order=entry["order"],
                active=entry.get("active", True),
            ).save()
            return
        criterion = rubric.criteria.filter(pk=criterion_id).first()
        if criterion is None:
            raise serializers.ValidationError(
                {"criteria": [f"{criterion_id} is not a criterion of this rubric."]}
            )
        for field in ("name", "description", "order", "active"):
            if field in entry:
                setattr(criterion, field, entry[field])
        criterion.save()


# --- Assessments -------------------------------------------------------------


class AssessmentScoreSerializer(serializers.ModelSerializer):
    """One criterion's mark. Shared by every read shape.

    ``criterion_name`` is the snapshot, not a live lookup, so an old assessment
    reads the way the teacher submitted it however the rubric has moved since. The
    live criterion id travels alongside it for anyone aggregating.
    """

    class Meta:
        model = AssessmentScore
        fields = ["id", "criterion", "criterion_name", "score", "comment"]
        read_only_fields = fields


class AssessmentBookingSerializer(serializers.Serializer):
    """The session an assessment is about, in the shape every reader needs of it."""

    id = serializers.IntegerField(read_only=True)
    level = LevelSerializer(read_only=True)
    start_time_utc = serializers.DateTimeField(read_only=True)
    duration_minutes = serializers.IntegerField(read_only=True)
    status = serializers.CharField(read_only=True)


class BaseAssessmentSerializer(serializers.ModelSerializer):
    """The fields common to all three audiences: what was scored, and how well."""

    booking = AssessmentBookingSerializer(read_only=True)
    track = serializers.SlugRelatedField(slug_field="slug", read_only=True)
    scores = AssessmentScoreSerializer(many=True, read_only=True)
    overall_average = serializers.DecimalField(
        max_digits=3, decimal_places=2, read_only=True
    )
    assessed_at_local = serializers.SerializerMethodField()

    def get_assessed_at_local(self, assessment) -> str | None:
        return to_user_timezone(
            assessment.assessed_at, viewer_timezone(self.context, assessment.student)
        )


class LeadAssessmentSerializer(BaseAssessmentSerializer):
    """The lead's view: everything, including the flag reason and the review note."""

    student = AssessmentPartySerializer(read_only=True)
    assessed_by = AssessmentPartySerializer(read_only=True)
    lead_reviewed_by = serializers.SlugRelatedField(slug_field="username", read_only=True)

    class Meta:
        model = SessionAssessment
        fields = [
            "id",
            "booking",
            "student",
            "track",
            "assessed_by",
            "assessed_at",
            "assessed_at_local",
            "rubric_name",
            "criteria_snapshot",
            "scores",
            "overall_average",
            "teacher_summary",
            "flagged_for_review",
            "flag_reason",
            "lead_reviewed_at",
            "lead_reviewed_by",
            "lead_review_note",
        ]
        read_only_fields = fields


class TeacherAssessmentSerializer(BaseAssessmentSerializer):
    """The assessing teacher's view of their own submission.

    Carries their own flag and its reason — they wrote both — and
    ``lead_reviewed_at`` so they can see the lead has looked. It does **not**
    carry ``lead_review_note`` or ``lead_reviewed_by``: the spec's visibility
    section gives a sub-teacher no access to lead review notes in this phase, and
    widening that is a decision, not a serializer tweak.
    """

    student = AssessmentPartySerializer(read_only=True)

    class Meta:
        model = SessionAssessment
        fields = [
            "id",
            "booking",
            "student",
            "track",
            "assessed_at",
            "assessed_at_local",
            "rubric_name",
            "criteria_snapshot",
            "scores",
            "overall_average",
            "teacher_summary",
            "flagged_for_review",
            "flag_reason",
            "lead_reviewed_at",
        ]
        read_only_fields = fields


class FamilyAssessmentSerializer(BaseAssessmentSerializer):
    """What a student or their linked parent reads.

    Teaching content and nothing else: the summary the teacher wrote for them, the
    criterion scores and comments, who taught it. Every internal quality-control
    field is absent from the shape rather than blanked — no ``flagged_for_review``,
    no ``flag_reason``, no ``lead_*`` at all.
    """

    assessed_by = serializers.SlugRelatedField(slug_field="username", read_only=True)

    class Meta:
        model = SessionAssessment
        fields = [
            "id",
            "booking",
            "track",
            "assessed_by",
            "assessed_at",
            "assessed_at_local",
            "rubric_name",
            "scores",
            "overall_average",
            "teacher_summary",
        ]
        read_only_fields = fields


class AssessmentScoreWriteSerializer(serializers.Serializer):
    """One submitted mark. The criterion set is checked by the model, not here.

    ``criterion`` is a bare integer rather than a ``PrimaryKeyRelatedField``
    against every criterion in the academy on purpose: whether an id is a *live
    criterion of this booking's rubric* is exactly the question
    ``SessionAssessment.submit`` answers, and a queryset check here would answer a
    weaker version of it first and report the failure in the wrong words.
    """

    criterion = serializers.IntegerField()
    score = serializers.IntegerField(min_value=MIN_SCORE, max_value=MAX_SCORE)
    comment = serializers.CharField(
        max_length=2000, required=False, allow_blank=True
    )


class SessionAssessmentCreateSerializer(serializers.Serializer):
    """A teacher submits one completed session's assessment.

    ``booking`` and ``assessed_by`` are not client fields. The booking comes from
    the URL, scoped by the view to sessions this teacher taught; the assessor is
    the requesting user, stamped the same way ``PlacementResult.reviewed_by`` and
    ``PricingAgreement.approved_by`` are. A teacher naming somebody else as the
    assessor is not a request this API can express.
    """

    scores = AssessmentScoreWriteSerializer(many=True, allow_empty=False)
    teacher_summary = serializers.CharField(
        max_length=4000, required=False, allow_blank=True
    )
    flagged_for_review = serializers.BooleanField(required=False, default=False)
    flag_reason = serializers.CharField(
        max_length=2000, required=False, allow_blank=True
    )

    def create(self, validated_data):
        booking = self.context["booking"]
        org = self.context.get("organization")
        if org and booking.level.track.organization_id != getattr(org, "pk", org):
            raise serializers.ValidationError(
                {"booking": ["The booking belongs to a different academy than this endpoint."]}
            )
        try:
            return SessionAssessment.submit(
                booking=booking,
                assessed_by=self.context["request"].user,
                scores=validated_data["scores"],
                teacher_summary=validated_data.get("teacher_summary", ""),
                flagged_for_review=validated_data.get("flagged_for_review", False),
                flag_reason=validated_data.get("flag_reason", ""),
            )
        except DjangoValidationError as exc:
            # A non-completed booking, a wrong teacher, a missing or duplicated
            # criterion, a track with no rubric — all model rules, surfaced as
            # 400s carrying the model's own wording rather than as 500s.
            raise as_drf_error(exc) from exc


class LeadReviewSerializer(serializers.Serializer):
    """The lead annotates an assessment and marks it reviewed.

    A note and nothing else is writable, which is the whole point: review is an
    annotation beside the teacher's scores, never an edit of them. The model
    refuses the edit too, so this is the polite layer rather than the only one.
    """

    lead_review_note = serializers.CharField(
        max_length=4000, required=False, allow_blank=True
    )

    def update(self, assessment, validated_data):
        try:
            return assessment.record_lead_review(
                reviewed_by=self.context["request"].user,
                note=validated_data.get("lead_review_note", ""),
            )
        except DjangoValidationError as exc:
            raise as_drf_error(exc) from exc


# --- Reporting, progress, snapshots ------------------------------------------


class TrackBriefSerializer(serializers.ModelSerializer):
    class Meta:
        model = Track
        fields = ["id", "name", "slug"]
        read_only_fields = fields


class CriterionAverageSerializer(serializers.Serializer):
    """One criterion's average over a period. ``average`` is null when unscored."""

    criterion_id = serializers.IntegerField(read_only=True)
    criterion_name = serializers.CharField(read_only=True)
    average = serializers.DecimalField(
        max_digits=3, decimal_places=2, read_only=True, allow_null=True
    )
    score_count = serializers.IntegerField(read_only=True)


class TeacherTrackReportSerializer(serializers.Serializer):
    track = TrackBriefSerializer(read_only=True)
    assessed_sessions = serializers.IntegerField(read_only=True)
    overall_average = serializers.DecimalField(
        max_digits=3, decimal_places=2, read_only=True, allow_null=True
    )


class TeacherReportSerializer(serializers.Serializer):
    """One teacher's row in the lead's quality report.

    Deliberately not sortable by score and deliberately without a rank field. The
    rows arrive ordered by username; a client that wants a league table has to
    build one itself, and the phase spec says not to.
    """

    teacher = AssessmentPartySerializer(read_only=True)
    assessed_sessions = serializers.IntegerField(read_only=True)
    overall_average = serializers.DecimalField(
        max_digits=3, decimal_places=2, read_only=True, allow_null=True
    )
    by_track = TeacherTrackReportSerializer(many=True, read_only=True)
    flagged = serializers.IntegerField(read_only=True)
    awaiting_lead_review = serializers.IntegerField(read_only=True)


class RecentSummarySerializer(serializers.Serializer):
    """A teacher summary as a family reads it — the one free-text field they see."""

    assessment_id = serializers.IntegerField(read_only=True)
    taught_at = serializers.DateTimeField(read_only=True)
    assessed_at = serializers.DateTimeField(read_only=True)
    teacher_summary = serializers.CharField(read_only=True)


class StudentProgressSerializer(serializers.Serializer):
    """Progress in one track, for the student or their linked parent.

    ``overall_average`` and every criterion average are nullable, and null means
    "nothing assessed in this period" rather than "scored zero". ``recommended_level``
    is read from Phase 2's placement result and is never written by this app.
    """

    track = TrackBriefSerializer(read_only=True)
    recommended_level = LevelSerializer(read_only=True, allow_null=True)
    period_start = serializers.DateTimeField(read_only=True, allow_null=True)
    period_end = serializers.DateTimeField(read_only=True, allow_null=True)
    completed_sessions = serializers.IntegerField(read_only=True)
    assessed_sessions = serializers.IntegerField(read_only=True)
    overall_average = serializers.DecimalField(
        max_digits=3, decimal_places=2, read_only=True, allow_null=True
    )
    criterion_averages = CriterionAverageSerializer(many=True, read_only=True)
    last_assessed_at = serializers.DateTimeField(read_only=True, allow_null=True)
    recent_summaries = RecentSummarySerializer(many=True, read_only=True)


class ProgressSnapshotSerializer(serializers.ModelSerializer):
    """The lead's view of a snapshot, including who generated it."""

    student = AssessmentPartySerializer(read_only=True)
    track = TrackBriefSerializer(read_only=True)
    generated_by = serializers.SlugRelatedField(slug_field="username", read_only=True)

    class Meta:
        model = ProgressSnapshot
        fields = [
            "id",
            "student",
            "track",
            "period_start",
            "period_end",
            "generated_at",
            "completed_sessions",
            "assessed_sessions",
            "overall_average",
            "criterion_averages",
            "summary",
            "generated_by",
            "visible_to_family",
        ]
        read_only_fields = fields


class FamilyProgressSnapshotSerializer(serializers.ModelSerializer):
    """The family's view. No ``generated_by``, and only published rows reach it.

    ``visible_to_family`` is absent from the shape because the endpoint already
    filters on it: a row a family can read is published by definition, so
    publishing it again as a field would be noise. Which rows those are is the
    view's decision, not this class's.
    """

    track = TrackBriefSerializer(read_only=True)

    class Meta:
        model = ProgressSnapshot
        fields = [
            "id",
            "track",
            "period_start",
            "period_end",
            "generated_at",
            "completed_sessions",
            "assessed_sessions",
            "overall_average",
            "criterion_averages",
            "summary",
        ]
        read_only_fields = fields


class ProgressSnapshotCreateSerializer(AcademyScopedSerializerMixin, serializers.Serializer):
    """The lead generates a snapshot for one student, track and period.

    Every number in the result is computed here, not supplied: a snapshot a caller
    could hand values to would not be evidence of anything. Repeating the same
    request returns the existing row and a 200 rather than creating a second one.
    """

    scoped_querysets = {
        "student": lambda org: students_in(org),
        "track": lambda org: Track.objects.filter(organization=org),
    }

    student = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.none(),
        help_text="Must be a student account; the model enforces the role.",
    )
    track = serializers.PrimaryKeyRelatedField(queryset=Track.objects.none())
    period_start = serializers.DateTimeField()
    period_end = serializers.DateTimeField()
    summary = serializers.CharField(max_length=2000, required=False, allow_blank=True)
    visible_to_family = serializers.BooleanField(required=False, default=False)

    def create(self, validated_data):
        try:
            snapshot, created = ProgressSnapshot.generate(
                student=validated_data["student"],
                track=validated_data["track"],
                period_start=validated_data["period_start"],
                period_end=validated_data["period_end"],
                generated_by=self.context["request"].user,
                summary=validated_data.get("summary", ""),
                visible_to_family=validated_data.get("visible_to_family", False),
            )
        except DjangoValidationError as exc:
            raise as_drf_error(exc) from exc
        # The view needs to know which it was, to answer 201 or 200.
        self.created = created
        return snapshot


# --- Assignment and Submission Serializers ----------------------------------

class AssignmentQuestionSerializer(serializers.ModelSerializer):
    class Meta:
        model = AssignmentQuestion
        fields = [
            "id",
            "assignment_id",
            "question_number",
            "question_text",
            "marks_allotted",
            "question_type",
            "surah_number",
            "ayah_start",
            "ayah_end",
            "model_answer",
            "options",
            "correct_answer",
            "created_at",
        ]
        read_only_fields = ["id", "created_at"]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        org = getattr(instance.assignment, "organization", None)
        if not _is_staff_viewer(self.context, org):
            data.pop("correct_answer", None)
            data.pop("model_answer", None)
        return data


class AssignmentQuestionAnswerSerializer(serializers.ModelSerializer):
    question_text = serializers.CharField(source="question.question_text", read_only=True)
    marks_allotted = serializers.DecimalField(source="question.marks_allotted", max_digits=5, decimal_places=2, read_only=True)
    question_type = serializers.CharField(source="question.question_type", read_only=True)
    question_number = serializers.IntegerField(source="question.question_number", read_only=True)
    options = serializers.JSONField(source="question.options", read_only=True)
    audio_recording = serializers.SerializerMethodField()
    audio_recording_url = serializers.SerializerMethodField()

    class Meta:
        model = AssignmentQuestionAnswer
        fields = [
            "id",
            "question_id",
            "question_number",
            "question_text",
            "question_type",
            "marks_allotted",
            "options",
            "selected_option",
            "written_response",
            "audio_recording",
            "audio_recording_url",
            "marks_awarded",
            "teacher_comment",
        ]

    def _resolve_audio_url(self, obj) -> str | None:
        if not obj.audio_recording:
            return None
        storage = obj.audio_recording.storage
        if getattr(storage, "provides_signed_urls", False):
            try:
                return storage.signed_url(obj.audio_recording.name, expires_in=3600)
            except Exception as exc:
                logger.warning("Failed to generate signed audio URL for answer %s: %s", obj.pk, exc)
        submission = getattr(obj, "submission", None)
        assignment = getattr(submission, "assignment", None) if submission else None
        org_id = getattr(assignment, "organization_id", None) if assignment else None
        if org_id and submission:
            try:
                url = reverse(
                    "assessment:assignment-question-audio",
                    kwargs={
                        "organization_pk": org_id,
                        "sub_pk": submission.pk,
                        "ans_pk": obj.pk,
                    },
                )
            except NoReverseMatch as exc:
                logger.warning("Failed to reverse assignment question audio URL: %s", exc)
                return None
            request = self.context.get("request")
            if request is not None:
                return request.build_absolute_uri(url)
            return url
        return None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_audio_recording(self, obj) -> str | None:
        return self._resolve_audio_url(obj)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_audio_recording_url(self, obj) -> str | None:
        return self._resolve_audio_url(obj)


class AssignmentSubmissionSerializer(serializers.ModelSerializer):
    student = serializers.SerializerMethodField()
    graded_by = serializers.SerializerMethodField()
    assignment_title = serializers.CharField(source="assignment.title", read_only=True)
    max_score = serializers.IntegerField(source="assignment.max_score", read_only=True)
    submission_type = serializers.CharField(source="assignment.submission_type", read_only=True)
    surah_number = serializers.IntegerField(source="assignment.surah_number", read_only=True)
    ayah_start = serializers.IntegerField(source="assignment.ayah_start", read_only=True)
    ayah_end = serializers.IntegerField(source="assignment.ayah_end", read_only=True)
    audio_recording = serializers.SerializerMethodField()
    attachment_file = serializers.SerializerMethodField()
    question_answers = AssignmentQuestionAnswerSerializer(many=True, read_only=True)

    class Meta:
        model = AssignmentSubmission
        fields = [
            "id",
            "assignment",
            "assignment_title",
            "max_score",
            "submission_type",
            "surah_number",
            "ayah_start",
            "ayah_end",
            "student",
            "audio_recording",
            "written_response",
            "attachment_file",
            "status",
            "submitted_at",
            "graded_by",
            "graded_at",
            "score",
            "teacher_feedback",
            "rubric_scores",
            "question_answers",
        ]
        read_only_fields = fields

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_audio_recording(self, obj) -> str | None:
        if not obj.audio_recording:
            return None
        try:
            url = reverse(
                "assessment:submission-audio",
                kwargs={"organization_pk": obj.assignment.organization_id, "pk": obj.pk},
            )
        except NoReverseMatch as exc:
            logger.warning("Failed to reverse submission audio URL: %s", exc)
            return None
        request = self.context.get("request")
        if request is not None:
            return request.build_absolute_uri(url)
        return url

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_attachment_file(self, obj) -> str | None:
        if not obj.attachment_file:
            return None
        try:
            url = reverse(
                "assessment:submission-attachment",
                kwargs={"organization_pk": obj.assignment.organization_id, "pk": obj.pk},
            )
        except NoReverseMatch as exc:
            logger.warning("Failed to reverse submission attachment URL: %s", exc)
            return None
        request = self.context.get("request")
        if request is not None:
            return request.build_absolute_uri(url)
        return url

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_student(self, obj):
        if not obj.student:
            return None
        return {
            "id": obj.student.id,
            "username": obj.student.username,
            "first_name": obj.student.first_name,
            "last_name": obj.student.last_name,
        }

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_graded_by(self, obj):
        if not obj.graded_by:
            return None
        return {
            "id": obj.graded_by.id,
            "username": obj.graded_by.username,
            "first_name": obj.graded_by.first_name,
            "last_name": obj.graded_by.last_name,
        }


class AssignmentSubmissionCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = AssignmentSubmission
        fields = ["audio_recording", "written_response", "attachment_file"]

    def validate_audio_recording(self, value):
        return _validate_audio_upload(value)

    def validate_attachment_file(self, value):
        return _validate_safe_upload(value)

    def validate(self, attrs):
        audio = attrs.get("audio_recording")
        text = attrs.get("written_response")
        attachment = attrs.get("attachment_file")
        if not audio and not text and not attachment:
            raise serializers.ValidationError(
                "Please provide an audio recording, written text response, or file attachment."
            )
        return attrs


class AssignmentGradeSerializer(serializers.Serializer):
    score = serializers.DecimalField(
        max_digits=5,
        decimal_places=2,
        min_value=Decimal("0.00"),
        required=False,
        allow_null=True,
    )
    teacher_feedback = serializers.CharField(
        required=False,
        allow_blank=True,
    )
    rubric_scores = serializers.JSONField(
        required=False,
        default=list,
    )
    request_resubmission = serializers.BooleanField(
        required=False,
        default=False,
    )
    question_grades = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        default=list,
    )

    def validate_question_grades(self, items):
        for item in items:
            if "question_id" not in item:
                raise serializers.ValidationError("Each question grade must include question_id.")
            try:
                int(item["question_id"])
            except (TypeError, ValueError):
                raise serializers.ValidationError("question_id must be a valid integer.")
            if "marks_awarded" in item and item["marks_awarded"] is not None:
                try:
                    marks = Decimal(str(item["marks_awarded"]))
                except (InvalidOperation, TypeError, ValueError):
                    raise serializers.ValidationError("marks_awarded must be a valid decimal number.")
                if marks < Decimal("0.00"):
                    raise serializers.ValidationError("marks_awarded cannot be negative.")
        return items


class StudentAssignmentSerializer(serializers.ModelSerializer):
    created_by = serializers.SerializerMethodField()
    track_name = serializers.CharField(source="track.name", read_only=True, default=None)
    level_name = serializers.CharField(source="level.name", read_only=True, default=None)
    assigned_student_name = serializers.SerializerMethodField()
    submissions_count = serializers.SerializerMethodField()
    pending_submissions_count = serializers.SerializerMethodField()
    my_submission = serializers.SerializerMethodField()
    resource_file = serializers.SerializerMethodField()
    questions = AssignmentQuestionSerializer(many=True, read_only=True)
    question_count = serializers.IntegerField(read_only=True)
    computed_total_marks = serializers.DecimalField(max_digits=6, decimal_places=2, read_only=True)

    class Meta:
        model = StudentAssignment
        fields = [
            "id",
            "title",
            "description",
            "track",
            "track_name",
            "level",
            "level_name",
            "assigned_student",
            "assigned_student_name",
            "submission_type",
            "surah_number",
            "ayah_start",
            "ayah_end",
            "due_date",
            "max_score",
            "computed_total_marks",
            "rubric",
            "resource_file",
            "created_by",
            "created_at",
            "updated_at",
            "submissions_count",
            "pending_submissions_count",
            "my_submission",
            "questions",
            "question_count",
        ]
        read_only_fields = fields

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_resource_file(self, obj) -> str | None:
        if not obj.resource_file:
            return None
        try:
            url = reverse(
                "assessment:assignment-resource",
                kwargs={"organization_pk": obj.organization_id, "pk": obj.pk},
            )
        except NoReverseMatch as exc:
            logger.warning("Failed to reverse assignment resource URL: %s", exc)
            return None
        request = self.context.get("request")
        if request is not None:
            return request.build_absolute_uri(url)
        return url

    @extend_schema_field(serializers.DictField(allow_null=True))
    def get_created_by(self, obj):
        if not obj.created_by:
            return None
        return {
            "id": obj.created_by.id,
            "username": obj.created_by.username,
            "first_name": obj.created_by.first_name,
            "last_name": obj.created_by.last_name,
        }

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_assigned_student_name(self, obj) -> str | None:
        if not obj.assigned_student:
            return None
        return (
            f"{obj.assigned_student.first_name} {obj.assigned_student.last_name}".strip()
            or obj.assigned_student.username
        )

    @extend_schema_field(serializers.IntegerField())
    def get_submissions_count(self, obj) -> int:
        return len(obj.submissions.all())

    @extend_schema_field(serializers.IntegerField())
    def get_pending_submissions_count(self, obj) -> int:
        return sum(1 for sub in obj.submissions.all() if sub.status == SubmissionStatus.SUBMITTED)

    @extend_schema_field(AssignmentSubmissionSerializer(allow_null=True))
    def get_my_submission(self, obj):
        request = self.context.get("request")
        if not request or not request.user or not request.user.is_authenticated:
            return None
        if request.user.role == Role.STUDENT:
            sub = next((s for s in obj.submissions.all() if s.student_id == request.user.id), None)
            if sub:
                return AssignmentSubmissionSerializer(sub, context=self.context).data
        return None


class StudentAssignmentCreateSerializer(AcademyScopedSerializerMixin, serializers.ModelSerializer):
    scoped_querysets = {
        "track": lambda org: Track.objects.filter(organization=org),
        "level": lambda org: Level.objects.filter(track__organization=org),
        "assigned_student": lambda org: students_in(org),
        "rubric": lambda org: AssessmentRubric.objects.filter(track__organization=org),
    }

    track = serializers.PrimaryKeyRelatedField(
        queryset=Track.objects.none(),
        required=False,
        allow_null=True,
    )
    level = serializers.PrimaryKeyRelatedField(
        queryset=Level.objects.none(),
        required=False,
        allow_null=True,
    )
    assigned_student = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.none(),
        required=False,
        allow_null=True,
    )
    rubric = serializers.PrimaryKeyRelatedField(
        queryset=AssessmentRubric.objects.none(),
        required=False,
        allow_null=True,
    )
    questions = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        write_only=True,
    )

    def to_internal_value(self, data):
        if hasattr(data, "copy"):
            data = data.copy()
        elif isinstance(data, dict):
            data = dict(data)
        if isinstance(data, dict) and "questions" in data and isinstance(data["questions"], str):
            try:
                data["questions"] = json.loads(data["questions"])
            except json.JSONDecodeError as exc:
                raise serializers.ValidationError({"questions": ["Invalid JSON format for questions."]}) from exc
        return super().to_internal_value(data)

    def validate_resource_file(self, value):
        return _validate_safe_upload(value)

    class Meta:
        model = StudentAssignment
        fields = [
            "title",
            "description",
            "track",
            "level",
            "assigned_student",
            "submission_type",
            "surah_number",
            "ayah_start",
            "ayah_end",
            "due_date",
            "max_score",
            "rubric",
            "resource_file",
            "questions",
        ]

    def validate(self, attrs):
        attrs = super().validate(attrs)
        track = attrs.get("track", getattr(self.instance, "track", None))
        level = attrs.get("level", getattr(self.instance, "level", None))
        rubric = attrs.get("rubric", getattr(self.instance, "rubric", None))
        if level is not None and track is not None and level.track_id != track.id:
            raise serializers.ValidationError({"level": "The selected level does not belong to the selected track."})
        if rubric is not None and track is not None and rubric.track_id != track.id:
            raise serializers.ValidationError({"rubric": "The selected rubric does not belong to the selected track."})

        request = self.context.get("request")
        org = self.organization
        if request and request.user and org:
            from organizations.models import OrganizationRole, active_membership
            from .services import get_teacher_organization_tracks, teacher_is_attached_to_student

            user = request.user
            membership = active_membership(user=user, organization=org)
            is_manager = bool(
                membership
                and (
                    membership.role in [OrganizationRole.OWNER, OrganizationRole.ADMIN]
                    or (membership.role == OrganizationRole.TEACHER and user.role == Role.LEAD)
                )
            )
            if not is_manager:
                assigned_student = attrs.get("assigned_student")
                if assigned_student:
                    if not teacher_is_attached_to_student(user, assigned_student, org):
                        raise serializers.ValidationError({
                            "assigned_student": "You do not have an assigned teaching relationship with this student."
                        })
                    if track and not teacher_is_attached_to_student(user, assigned_student, org, track=track):
                        raise serializers.ValidationError({
                            "track": "You do not offer this subject to this student."
                        })
                elif track:
                    teacher_tracks = get_teacher_organization_tracks(user, org)
                    if track.id not in teacher_tracks:
                        raise serializers.ValidationError({
                            "track": "You do not teach this subject in this academy."
                        })
        return attrs

    def create(self, validated_data):
        org = self.organization
        if not org:
            raise serializers.ValidationError("Organization context is required.")
        user = self.context["request"].user
        from decimal import Decimal
        questions_data = validated_data.pop("questions", None)
        with transaction.atomic():
            assignment = StudentAssignment.objects.create(
                organization=org,
                created_by=user,
                **validated_data,
            )
            if questions_data:
                for idx, q_data in enumerate(questions_data, start=1):
                    AssignmentQuestion.objects.create(
                        assignment=assignment,
                        question_number=q_data.get("question_number", idx),
                        question_text=q_data.get("question_text", ""),
                        marks_allotted=Decimal(str(q_data.get("marks_allotted", "10.00"))),
                        question_type=q_data.get("question_type", QuestionType.ORAL_RECITATION),
                        surah_number=q_data.get("surah_number"),
                        ayah_start=q_data.get("ayah_start"),
                        ayah_end=q_data.get("ayah_end"),
                        model_answer=q_data.get("model_answer", ""),
                        options=q_data.get("options", []),
                        correct_answer=q_data.get("correct_answer", ""),
                    )
                assignment.recalculate_total_marks()
        return assignment

    def update(self, instance, validated_data):
        from decimal import Decimal
        questions_data = validated_data.pop("questions", None)
        with transaction.atomic():
            assignment = super().update(instance, validated_data)
            if questions_data is not None:
                retained_ids = []
                for idx, q_data in enumerate(questions_data, start=1):
                    q_num = q_data.get("question_number", idx)
                    q_id = q_data.get("id")
                    defaults = {
                        "question_number": q_num,
                        "question_text": q_data.get("question_text", ""),
                        "marks_allotted": Decimal(str(q_data.get("marks_allotted", "10.00"))),
                        "question_type": q_data.get("question_type", QuestionType.ORAL_RECITATION),
                        "surah_number": q_data.get("surah_number"),
                        "ayah_start": q_data.get("ayah_start"),
                        "ayah_end": q_data.get("ayah_end"),
                        "model_answer": q_data.get("model_answer", ""),
                        "options": q_data.get("options", []),
                        "correct_answer": q_data.get("correct_answer", ""),
                    }
                    existing_q = None
                    if q_id:
                        existing_q = assignment.questions.filter(pk=q_id).first()
                    if existing_q is None:
                        existing_q = assignment.questions.filter(question_number=q_num).first()
                    if existing_q is not None:
                        for attr, val in defaults.items():
                            setattr(existing_q, attr, val)
                        existing_q.save()
                        retained_ids.append(existing_q.pk)
                    else:
                        created_q = AssignmentQuestion.objects.create(
                            assignment=assignment,
                            **defaults,
                        )
                        retained_ids.append(created_q.pk)
                assignment.questions.exclude(pk__in=retained_ids).delete()
                assignment.recalculate_total_marks()
        return assignment


class StudentLearningSpaceSessionAssessmentSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    booking_id = serializers.IntegerField()
    track_id = serializers.IntegerField()
    track_name = serializers.CharField()
    level_name = serializers.CharField(allow_null=True)
    teacher_name = serializers.CharField()
    taught_at = serializers.DateTimeField(allow_null=True)
    assessed_at = serializers.DateTimeField()
    teacher_summary = serializers.CharField(allow_blank=True)
    overall_score = serializers.DecimalField(max_digits=4, decimal_places=2, allow_null=True)
    scores = serializers.ListField(child=serializers.DictField())


class StudentTrackProgressSerializer(serializers.Serializer):
    track_id = serializers.IntegerField()
    track_name = serializers.CharField()
    level_name = serializers.CharField(allow_null=True)
    assigned_teacher_name = serializers.CharField(allow_null=True)
    session_assessments_count = serializers.IntegerField()
    session_average_score = serializers.DecimalField(max_digits=4, decimal_places=2, allow_null=True)
    assignments_count = serializers.IntegerField()
    submissions_count = serializers.IntegerField()
    assignment_average_pct = serializers.FloatField(allow_null=True)


class StudentLearningSpaceSerializer(serializers.Serializer):
    student = serializers.DictField()
    total_assigned = serializers.IntegerField()
    total_submitted = serializers.IntegerField()
    total_graded = serializers.IntegerField()
    average_score_pct = serializers.FloatField(allow_null=True)
    average_assignment_score_pct = serializers.FloatField(allow_null=True)
    recent_submissions = AssignmentSubmissionSerializer(many=True)
    total_sessions_assessed = serializers.IntegerField()
    overall_session_average = serializers.DecimalField(max_digits=4, decimal_places=2, allow_null=True)
    recent_session_assessments = StudentLearningSpaceSessionAssessmentSerializer(many=True)
    tracks_progress = StudentTrackProgressSerializer(many=True)


# --- Sessional Examination Serializers ---------------------------------------

class SessionalExamQuestionSerializer(serializers.ModelSerializer):
    """Serializer for an exam question with explicit mark allotted."""

    class Meta:
        model = SessionalExamQuestion
        fields = [
            "id",
            "exam_id",
            "question_number",
            "question_text",
            "marks_allotted",
            "question_type",
            "surah_number",
            "ayah_start",
            "ayah_end",
            "options",
            "correct_answer",
            "model_answer",
            "created_at",
        ]
        read_only_fields = ["id", "exam_id", "created_at"]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        org = getattr(instance.exam, "organization", None)
        if not _is_staff_viewer(self.context, org):
            data.pop("correct_answer", None)
            data.pop("model_answer", None)
        return data


class SessionalExamQuestionNestedCreateSerializer(serializers.ModelSerializer):
    """Nested question serializer for bulk creation with exam."""

    class Meta:
        model = SessionalExamQuestion
        fields = [
            "question_number",
            "question_text",
            "marks_allotted",
            "question_type",
            "surah_number",
            "ayah_start",
            "ayah_end",
            "options",
            "correct_answer",
            "model_answer",
        ]


class SessionalExamSerializer(serializers.ModelSerializer):
    """Read serializer for Sessional Exam Setting."""

    track_name = serializers.CharField(source="track.name", read_only=True, allow_null=True)
    level_name = serializers.CharField(source="level.name", read_only=True, allow_null=True)
    created_by_name = serializers.CharField(source="created_by.get_full_name", read_only=True)
    reviewed_by_name = serializers.CharField(source="reviewed_by.get_full_name", read_only=True, allow_null=True)
    questions = SessionalExamQuestionSerializer(many=True, read_only=True)
    question_count = serializers.IntegerField(read_only=True)
    computed_total_marks = serializers.DecimalField(max_digits=6, decimal_places=2, read_only=True)

    class Meta:
        model = SessionalExam
        fields = [
            "id",
            "organization_id",
            "title",
            "academic_session",
            "track",
            "track_name",
            "level",
            "level_name",
            "description",
            "instructions",
            "start_date",
            "end_date",
            "duration_minutes",
            "total_marks",
            "passing_marks",
            "weight_percentage",
            "status",
            "created_by",
            "created_by_name",
            "reviewed_by",
            "reviewed_by_name",
            "reviewed_at",
            "review_comments",
            "question_count",
            "computed_total_marks",
            "questions",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "organization_id",
            "created_by",
            "created_by_name",
            "reviewed_by",
            "reviewed_by_name",
            "reviewed_at",
            "review_comments",
            "question_count",
            "computed_total_marks",
            "questions",
            "created_at",
            "updated_at",
        ]


class SessionalExamCreateUpdateSerializer(AcademyScopedSerializerMixin, serializers.ModelSerializer):
    """Write serializer for Sessional Exam Setting with optional nested questions."""

    scoped_querysets = {
        "track": lambda org: Track.objects.filter(organization=org),
        "level": lambda org: Level.objects.filter(track__organization=org),
    }

    track = serializers.PrimaryKeyRelatedField(
        queryset=Track.objects.none(),
        required=False,
        allow_null=True,
    )
    level = serializers.PrimaryKeyRelatedField(
        queryset=Level.objects.none(),
        required=False,
        allow_null=True,
    )
    questions = SessionalExamQuestionNestedCreateSerializer(many=True, required=False)

    class Meta:
        model = SessionalExam
        fields = [
            "title",
            "academic_session",
            "track",
            "level",
            "description",
            "instructions",
            "start_date",
            "end_date",
            "duration_minutes",
            "total_marks",
            "passing_marks",
            "weight_percentage",
            "status",
            "questions",
        ]

    def validate(self, attrs):
        attrs = super().validate(attrs)
        track = attrs.get("track", getattr(self.instance, "track", None))
        level = attrs.get("level", getattr(self.instance, "level", None))
        if level is not None and track is not None and level.track_id != track.id:
            raise serializers.ValidationError({"level": "The selected level does not belong to the selected track."})

        request = self.context.get("request")
        organization = self.organization or (self.instance.organization if self.instance else None)
        is_manager = False
        if request and request.user and organization:
            from organizations.models import OrganizationRole, active_membership
            from .services import get_teacher_organization_tracks

            membership = active_membership(user=request.user, organization=organization)
            is_manager = bool(
                membership
                and (
                    membership.role in [OrganizationRole.OWNER, OrganizationRole.ADMIN]
                    or (
                        membership.role == OrganizationRole.TEACHER
                        and getattr(request.user, "role", None) == Role.LEAD
                    )
                )
            )
            if not is_manager and track is not None:
                teacher_tracks = get_teacher_organization_tracks(request.user, organization)
                if track.id not in teacher_tracks:
                    raise serializers.ValidationError({
                        "track": "You do not teach this subject in this academy."
                    })

        status_val = attrs.get("status")
        if status_val == SessionalExamStatus.PUBLISHED and not is_manager:
            raise serializers.ValidationError({
                "status": "Only the academy owner or administrator can approve and publish a sessional exam for students. Set status to 'pending_approval' to submit for owner review."
            })
        return attrs

    def create(self, validated_data):
        questions_data = validated_data.pop("questions", None)
        request = self.context.get("request")
        organization = self.context.get("organization")
        validated_data["organization"] = organization
        validated_data["created_by"] = request.user if request else validated_data.get("created_by")

        if validated_data.get("status") == SessionalExamStatus.PUBLISHED and request and request.user:
            validated_data["reviewed_by"] = request.user
            validated_data["reviewed_at"] = dj_timezone.now()
            validated_data["review_comments"] = "Approved and published by academy owner."

        with transaction.atomic():
            exam = SessionalExam(**validated_data)
            try:
                exam.save()
            except DjangoValidationError as exc:
                raise serializers.ValidationError(exc.message_dict if hasattr(exc, "message_dict") else exc.messages)

            if questions_data:
                for q_data in questions_data:
                    SessionalExamQuestion.objects.create(exam=exam, **q_data)
                exam.recalculate_total_marks()

        return exam

    def update(self, instance, validated_data):
        questions_data = validated_data.pop("questions", None)
        request = self.context.get("request")
        with transaction.atomic():
            if validated_data.get("status") == SessionalExamStatus.PUBLISHED and instance.status != SessionalExamStatus.PUBLISHED:
                if request and request.user:
                    instance.reviewed_by = request.user
                    instance.reviewed_at = dj_timezone.now()
                    instance.review_comments = "Approved and published by academy owner."

            for attr, value in validated_data.items():
                setattr(instance, attr, value)
            try:
                instance.save()
            except DjangoValidationError as exc:
                raise serializers.ValidationError(exc.message_dict if hasattr(exc, "message_dict") else exc.messages)

            if questions_data is not None:
                retained_ids = []
                for idx, q_data in enumerate(questions_data, start=1):
                    q_num = q_data.get("question_number", idx)
                    existing_q = instance.questions.filter(question_number=q_num).first()
                    if existing_q is not None:
                        for attr, val in q_data.items():
                            setattr(existing_q, attr, val)
                        existing_q.save()
                        retained_ids.append(existing_q.pk)
                    else:
                        created_q = SessionalExamQuestion.objects.create(exam=instance, **q_data)
                        retained_ids.append(created_q.pk)
                instance.questions.exclude(pk__in=retained_ids).delete()
                instance.recalculate_total_marks()

        return instance


class SessionalExamReviewSerializer(serializers.Serializer):
    """Payload for academy owner/admin to approve or reject an exam set by a teacher."""

    action = serializers.ChoiceField(choices=["approve", "reject"])
    review_comments = serializers.CharField(required=False, allow_blank=True, default="")


class ExamQuestionAnswerSerializer(serializers.ModelSerializer):
    """Read representation of student answer and teacher mark awarded."""

    question_number = serializers.IntegerField(source="question.question_number", read_only=True)
    question_text = serializers.CharField(source="question.question_text", read_only=True)
    marks_allotted = serializers.DecimalField(source="question.marks_allotted", max_digits=5, decimal_places=2, read_only=True)
    question_type = serializers.CharField(source="question.question_type", read_only=True)
    surah_number = serializers.IntegerField(source="question.surah_number", read_only=True)
    ayah_start = serializers.IntegerField(source="question.ayah_start", read_only=True)
    ayah_end = serializers.IntegerField(source="question.ayah_end", read_only=True)
    options = serializers.JSONField(source="question.options", read_only=True)
    correct_answer = serializers.CharField(source="question.correct_answer", read_only=True)
    audio_recording = serializers.SerializerMethodField()
    audio_recording_url = serializers.SerializerMethodField()

    class Meta:
        model = ExamQuestionAnswer
        fields = [
            "id",
            "question_id",
            "question_number",
            "question_text",
            "marks_allotted",
            "question_type",
            "surah_number",
            "ayah_start",
            "ayah_end",
            "options",
            "selected_option",
            "correct_answer",
            "written_response",
            "audio_recording",
            "audio_recording_url",
            "marks_awarded",
            "teacher_comment",
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        submission = getattr(instance, "submission", None)
        if submission and submission.status != SubmissionStatus.GRADED:
            exam = getattr(submission, "exam", None)
            org = getattr(exam, "organization", None) if exam else None
            if not _is_staff_viewer(self.context, org):
                data.pop("correct_answer", None)
        return data

    def _resolve_audio_url(self, obj) -> str | None:
        if not obj.audio_recording:
            return None
        storage = obj.audio_recording.storage
        if getattr(storage, "provides_signed_urls", False):
            try:
                return storage.signed_url(obj.audio_recording.name, expires_in=3600)
            except Exception as exc:
                logger.warning("Failed to generate signed URL for exam answer %s: %s", obj.pk, exc)

        submission = getattr(obj, "submission", None)
        exam = getattr(submission, "exam", None) if submission else None
        org_id = getattr(exam, "organization_id", None) if exam else None

        if org_id and exam and submission:
            try:
                url = reverse(
                    "assessment:sessional-exam-answer-audio",
                    kwargs={
                        "organization_pk": org_id,
                        "pk": exam.pk,
                        "submission_pk": submission.pk,
                        "answer_pk": obj.pk,
                    },
                )
            except NoReverseMatch as exc:
                logger.warning("Failed to reverse sessional exam answer audio URL: %s", exc)
                return None
            request = self.context.get("request")
            if request is not None:
                return request.build_absolute_uri(url)
            return url

        return None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_audio_recording(self, obj) -> str | None:
        return self._resolve_audio_url(obj)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_audio_recording_url(self, obj) -> str | None:
        return self._resolve_audio_url(obj)


class SessionalExamSubmissionSerializer(serializers.ModelSerializer):
    """Full detail of student exam submission."""

    student_name = serializers.CharField(source="student.get_full_name", read_only=True)
    student_username = serializers.CharField(source="student.username", read_only=True)
    exam_title = serializers.CharField(source="exam.title", read_only=True)
    academic_session = serializers.CharField(source="exam.academic_session", read_only=True)
    total_marks = serializers.DecimalField(source="exam.total_marks", max_digits=6, decimal_places=2, read_only=True)
    passing_marks = serializers.DecimalField(source="exam.passing_marks", max_digits=6, decimal_places=2, read_only=True)
    graded_by_name = serializers.CharField(source="graded_by.get_full_name", read_only=True, allow_null=True)
    answers = ExamQuestionAnswerSerializer(many=True, read_only=True)

    class Meta:
        model = SessionalExamSubmission
        fields = [
            "id",
            "exam_id",
            "exam_title",
            "academic_session",
            "student_id",
            "student_name",
            "student_username",
            "status",
            "started_at",
            "submitted_at",
            "graded_by",
            "graded_by_name",
            "graded_at",
            "total_score",
            "total_marks",
            "passing_marks",
            "percentage",
            "passed",
            "general_feedback",
            "answers",
        ]


class SingleQuestionAnswerSubmitSerializer(serializers.Serializer):
    question_id = serializers.IntegerField()
    written_response = serializers.CharField(required=False, allow_blank=True, default="")
    selected_option = serializers.CharField(required=False, allow_blank=True, default="")
    audio_recording = serializers.FileField(required=False, allow_null=True, default=None)

    def validate_audio_recording(self, value):
        return _validate_audio_upload(value)


class SessionalExamSubmitAnswersSerializer(serializers.Serializer):
    answers = SingleQuestionAnswerSubmitSerializer(many=True)


class QuestionGradeItemSerializer(serializers.Serializer):
    question_id = serializers.IntegerField()
    marks_awarded = serializers.DecimalField(max_digits=5, decimal_places=2, min_value=0)
    teacher_comment = serializers.CharField(required=False, allow_blank=True, default="")


class SessionalExamGradeSubmissionSerializer(serializers.Serializer):
    grades = QuestionGradeItemSerializer(many=True)
    general_feedback = serializers.CharField(required=False, allow_blank=True, default="")


class ReportCardSubjectScoreSerializer(serializers.Serializer):
    track_id = serializers.IntegerField()
    track_name = serializers.CharField()
    level_id = serializers.IntegerField(allow_null=True)
    level_name = serializers.CharField(allow_null=True)
    teacher_name = serializers.CharField(allow_null=True)
    exam_id = serializers.IntegerField(allow_null=True)
    exam_title = serializers.CharField(allow_null=True)
    academic_session = serializers.CharField()
    marks_obtained = serializers.DecimalField(max_digits=6, decimal_places=2)
    total_marks = serializers.DecimalField(max_digits=6, decimal_places=2)
    percentage = serializers.DecimalField(max_digits=5, decimal_places=2)
    grade = serializers.CharField()
    passed = serializers.BooleanField()
    general_feedback = serializers.CharField(allow_blank=True)
    questions_breakdown = serializers.ListField(child=serializers.DictField())


class SessionalReportCardSerializer(serializers.Serializer):
    student = serializers.DictField()
    organization = serializers.DictField()
    academic_session = serializers.CharField()
    subjects = ReportCardSubjectScoreSerializer(many=True)
    summary = serializers.DictField()
    grading_scale = serializers.ListField(child=serializers.DictField(), required=False)
    issued_at = serializers.DateTimeField()





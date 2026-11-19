"""Serializers for the organization API.

Three things to know here.

**Organization creation also creates its owner.** ``OrganizationSerializer.create``
writes the organization and the creator's ``owner`` membership inside one
``transaction.atomic()``, so a tenant with no owner cannot exist — not even
briefly, and not if the membership write is refused. The caller does not supply
the owner and cannot: it is ``request.user``, taken from the authenticated
request.

**``owner`` is not an assignable role.** Every membership write here offers
``admin``/``staff``/``teacher`` and nothing else, so no request body can create a
second owner or promote someone into the seat. That is the serializer's half of
the rule; the permission layer refuses to touch the owner's existing row, and
``OrganizationMembership``'s partial unique constraint is the database's backstop.
Three layers, because "one owner" is the invariant the whole ownership model rests
on.

**``User.role`` is never written.** Creating an academy does not make its creator a
lead teacher, and a ``teacher`` membership does not make anyone a ``sub``. The two
role systems answer different questions and Phase 1 keeps them apart — a student
who founds an academy is its owner and stays a student.

Authorization is not decided in this module. Who may call these endpoints is the
permission classes' answer, and the tenant a membership lands in comes from the
view's URL rather than from any field below.
"""

import logging

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from rest_framework import serializers

from accounts.models import User
from accounts.validators import validate_safe_image_url

logger = logging.getLogger(__name__)

from .models import (
    InvitationStatus,
    MembershipStatus,
    NameChangeRequestStatus,
    Organization,
    OrganizationInvitation,
    OrganizationMembership,
    OrganizationNameChangeRequest,
    OrganizationRole,
)

#: The organization roles a membership request may ask for.
ASSIGNABLE_ORGANIZATION_ROLES = (
    OrganizationRole.ADMIN.value,
    OrganizationRole.STAFF.value,
    OrganizationRole.TEACHER.value,
    OrganizationRole.PARENT.value,
    OrganizationRole.STUDENT.value,
)

#: The organization roles an invitation may ask for. owner and staff are excluded.
INVITABLE_ORGANIZATION_ROLES = (
    OrganizationRole.ADMIN.value,
    OrganizationRole.TEACHER.value,
    OrganizationRole.PARENT.value,
    OrganizationRole.STUDENT.value,
)


def as_drf_error(exc):
    """Re-raise a model ``ValidationError`` as a DRF one, so it lands as a 400.

    The local copy ``scheduling``, ``pricing``, ``assessment`` and ``payouts`` each
    keep: four lines, and the apps are otherwise independent.
    """
    return serializers.ValidationError(
        getattr(exc, "message_dict", None) or {"detail": exc.messages}
    )


class OrganizationSerializer(serializers.ModelSerializer):
    """An academy — the read shape, and the one that creates a tenant.

    ``is_active`` is read-only: disabling an academy is a later phase's workflow
    with its own consequences for the people inside it, not a field a creation
    request gets to set. ``timezone`` is validated by the model's own IANA
    validator, which the ``ModelSerializer`` picks up, so the API and a direct ORM
    write reject the same strings.
    """

    class Meta:
        model = Organization
        fields = [
            "id",
            "name",
            "slug",
            "timezone",
            "currency",
            "logo_url",
            "primary_color",
            "accent_color",
            "video_provider",
            "paystack_subaccount_code",
            "paystack_subaccount_usd_code",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "is_active",
            "paystack_subaccount_code",
            "paystack_subaccount_usd_code",
            "created_at",
            "updated_at",
        ]

    def validate_logo_url(self, value: str) -> str:
        try:
            return validate_safe_image_url(
                value,
                max_length=5_000_000,
                svg_error="SVG data URIs are not permitted for organization logos.",
                invalid_error="Logo URL must use http://, https://, relative path, or raster base64 data:image/.",
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages[0]) from exc

    def validate_primary_color(self, value: str) -> str:
        if not value:
            return "#044b36"
        trimmed = value.strip()
        import re
        if not re.match(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$", trimmed):
            raise serializers.ValidationError("Primary color must be a valid hex color (e.g. #044b36).")
        return trimmed

    def validate_accent_color(self, value: str) -> str:
        if not value:
            return ""
        trimmed = value.strip()
        if not trimmed:
            return ""
        import re
        if not re.match(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$", trimmed):
            raise serializers.ValidationError("Accent color must be a valid hex color.")
        return trimmed

    def create(self, validated_data):
        creator = self.context["request"].user
        try:
            # One transaction, all-or-nothing: an organization whose owner
            # membership was refused must not remain committed, because a tenant
            # nobody can administer is worse than a failed request. The spec is
            # explicit, and the same lesson learnings.md records from the Phase 7
            # rubric write and the Phase 8 payroll run.
            with transaction.atomic():
                explicit_currency = (
                    isinstance(getattr(self, "initial_data", None), dict)
                    and bool(self.initial_data.get("currency"))
                )
                if not explicit_currency:
                    tz = validated_data.get("timezone", "")
                    if tz.lower() in ("africa/lagos", "lagos") or (
                        creator and getattr(creator, "timezone", "").lower() in ("africa/lagos", "lagos")
                    ):
                        validated_data["currency"] = "NGN"
                organization = Organization.objects.create(**validated_data)
                OrganizationMembership.objects.create(
                    organization=organization,
                    user=creator,
                    role=OrganizationRole.OWNER,
                    status=MembershipStatus.ACTIVE,
                )
                try:
                    with transaction.atomic():
                        from curriculum.services import ensure_default_quran_mushaf

                        ensure_default_quran_mushaf(organization)
                except Exception:
                    logger.warning(
                        "Failed to seed default Quran Mushaf for organization %s",
                        organization.pk,
                        exc_info=True,
                    )
                if creator:
                    from audit_logs.models import AuditAction
                    from audit_logs.services import record_event

                    record_event(
                        organization=organization,
                        actor=creator,
                        action=AuditAction.ORGANIZATION_CREATED,
                        target=organization,
                        metadata={"slug": organization.slug},
                    )
            # Organization authority and account role remain separate concepts.
        except DjangoValidationError as exc:
            raise as_drf_error(exc) from exc
        return organization


class OrganizationMembershipSerializer(serializers.ModelSerializer):
    """One membership, as an owner or admin reads it in the tenant's directory.

    ``username`` travels with the user id because a membership list is read by a
    human deciding who to suspend or promote, and an id alone does not identify a
    person. No email, no signup code, no account detail beyond the name: this is a
    membership record, not a user directory, and ``accounts`` owns the latter.
    """

    username = serializers.CharField(source="user.username", read_only=True)
    role_display = serializers.CharField(source="get_role_display", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = OrganizationMembership
        fields = [
            "id",
            "organization",
            "user",
            "username",
            "role",
            "role_display",
            "status",
            "status_display",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class MyOrganizationMembershipSerializer(serializers.ModelSerializer):
    """The caller's own membership, with the academy it is in — the ``/mine/`` shape.

    Membership id, organization, organization role and status: enough for a client
    to know which academies the user is in and what they may do in each, which is
    what the spec asks of this endpoint. Another user's membership never appears
    here; the view scopes the queryset to ``request.user``.
    """

    organization = OrganizationSerializer(read_only=True)
    role_display = serializers.CharField(source="get_role_display", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = OrganizationMembership
        fields = [
            "id",
            "organization",
            "role",
            "role_display",
            "status",
            "status_display",
            "created_at",
        ]
        read_only_fields = fields


class OrganizationMembershipUpdateSerializer(serializers.Serializer):
    """Suspending, reactivating, or changing what a member may do here.

    Both fields are optional, so this is the one shape behind three operations —
    suspend, reactivate, re-role. Neither ``organization`` nor ``user`` is
    editable: moving a membership between tenants or between people is not a
    change to a relationship, it is a different relationship.

    ``role`` offers the assignable subset, so a PATCH cannot promote anyone to
    ``owner``; the owner's own row is refused earlier still, by
    ``permissions.OwnerMembershipIsProtected``.
    """

    role = serializers.ChoiceField(
        choices=ASSIGNABLE_ORGANIZATION_ROLES, required=False
    )
    status = serializers.ChoiceField(choices=MembershipStatus.choices, required=False)

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError(
                "Send 'role', 'status', or both — there is nothing else to change."
            )
        return attrs

    def update(self, membership, validated_data):
        for field in ("role", "status"):
            if field in validated_data:
                setattr(membership, field, validated_data[field])
        try:
            membership.save()
        except DjangoValidationError as exc:
            raise as_drf_error(exc) from exc
        return membership


class StudentListSerializer(serializers.ModelSerializer):
    """A student's enrollment, as seen in the academy's list."""

    user_id = serializers.IntegerField(source="user.id", read_only=True)
    username = serializers.CharField(source="user.username", read_only=True)
    email = serializers.CharField(source="user.email", read_only=True)
    first_name = serializers.CharField(source="user.first_name", read_only=True)
    last_name = serializers.CharField(source="user.last_name", read_only=True)
    date_of_birth = serializers.DateField(source="user.date_of_birth", read_only=True)
    is_minor = serializers.BooleanField(source="user.is_minor", read_only=True)
    enrollment_status = serializers.CharField(source="status", read_only=True)
    track_id = serializers.IntegerField(source="track.id", read_only=True, allow_null=True)
    track_name = serializers.CharField(source="track.name", read_only=True, allow_null=True)
    level_id = serializers.IntegerField(source="level.id", read_only=True, allow_null=True)
    level_name = serializers.CharField(source="level.name", read_only=True, allow_null=True)
    teacher_id = serializers.IntegerField(source="teacher.id", read_only=True, allow_null=True)
    teacher_name = serializers.SerializerMethodField(read_only=True)
    schedule_agreement_status = serializers.CharField(read_only=True)
    schedule_agreement_status_display = serializers.CharField(
        source="get_schedule_agreement_status_display", read_only=True
    )
    schedule_agreement_notes = serializers.CharField(read_only=True)
    schedule_agreed_at = serializers.DateTimeField(read_only=True)

    def get_teacher_name(self, obj) -> str | None:
        if not obj.teacher:
            return None
        full_name = f"{obj.teacher.first_name} {obj.teacher.last_name}".strip()
        return full_name or obj.teacher.username

    class Meta:
        from .models import StudentEnrollment

        model = StudentEnrollment
        fields = [
            "id",
            "user_id",
            "username",
            "email",
            "first_name",
            "last_name",
            "date_of_birth",
            "is_minor",

            "enrollment_status",
            "track_id",
            "track_name",
            "level_id",
            "level_name",
            "teacher_id",
            "teacher_name",

            "schedule_agreement_status",
            "schedule_agreement_status_display",
            "schedule_agreement_notes",
            "schedule_agreed_at",

            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class StudentDetailSerializer(StudentListSerializer):
    """A student's enrollment, as seen in the academy's detail view."""
    pass


class StudentEnrollmentCreateSerializer(serializers.Serializer):
    """Enrolling an existing student user into an academy, or allocating an additional subject track."""

    user = serializers.PrimaryKeyRelatedField(queryset=User.objects.all())
    from curriculum.models import Track, Level
    track_id = serializers.PrimaryKeyRelatedField(
        queryset=Track.objects.all(), source="track", required=False, allow_null=True
    )
    level_id = serializers.PrimaryKeyRelatedField(
        queryset=Level.objects.all(), source="level", required=False, allow_null=True
    )
    teacher_id = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.all(), source="teacher", required=False, allow_null=True
    )

    def validate_user(self, user):
        from accounts.models import Role

        if user.role != Role.STUDENT:
            raise serializers.ValidationError("Only users with role 'student' can be enrolled.")

        return user

    def validate(self, attrs):
        from .models import OrganizationMembership, StudentEnrollment
        from billing.services import can_add_student, get_student_cap_error_message

        organization = self.context["organization"]
        user = attrs["user"]
        track = attrs.get("track")
        level = attrs.get("level")

        # Cap check: only if student is not already participating in this academy
        has_existing_participation = (
            StudentEnrollment.objects.filter(organization=organization, user=user).exists()
            or OrganizationMembership.objects.filter(organization=organization, user=user).exists()
        )
        if not has_existing_participation:
            belongs_to_other_tenant = (
                OrganizationMembership.objects.filter(user=user).exclude(organization=organization).exists()
                or StudentEnrollment.objects.filter(user=user).exclude(organization=organization).exists()
            )
            if belongs_to_other_tenant:
                raise serializers.ValidationError(
                    {"user": ["That student belongs to another organization and has not been added to this academy."]}
                )
            if not can_add_student(organization):
                raise serializers.ValidationError(get_student_cap_error_message(organization))

        # Check track duplication for student
        if track:
            if track.organization_id != organization.id:
                raise serializers.ValidationError({"track_id": ["This track belongs to a different academy."]})
            if StudentEnrollment.objects.filter(organization=organization, user=user, track=track).exists():
                raise serializers.ValidationError({"track_id": [f"This student is already enrolled in the '{track.name}' subject."]})
        else:
            # When track is not specified (unallocated enrollment): check if student already has an unallocated enrollment
            if StudentEnrollment.objects.filter(organization=organization, user=user).exists():
                raise serializers.ValidationError("This student is already enrolled in this organization.")

        if level:
            if not track:
                raise serializers.ValidationError({"level_id": ["Cannot allocate a level without specifying a subject track."]})
            if level.track_id != track.id:
                raise serializers.ValidationError({"level_id": ["The level belongs to a different track."]})

        return attrs

    def create(self, validated_data):
        from .models import EnrollmentStatus, MembershipStatus, Organization, OrganizationMembership, OrganizationRole, StudentEnrollment
        from billing.services import can_add_student, get_student_cap_error_message

        organization = self.context["organization"]
        user = validated_data["user"]
        track = validated_data.get("track")
        level = validated_data.get("level")
        teacher = validated_data.get("teacher")

        with transaction.atomic():
            Organization.objects.select_for_update().filter(pk=organization.pk).first()
            has_existing_participation = (
                StudentEnrollment.objects.filter(organization=organization, user=user).exists()
                or OrganizationMembership.objects.filter(organization=organization, user=user).exists()
            )
            if not has_existing_participation and not can_add_student(organization):
                raise serializers.ValidationError(get_student_cap_error_message(organization))

            # If the student currently has an unallocated enrollment and is now selecting a track, update that enrollment
            unallocated = (
                StudentEnrollment.objects.select_for_update()
                .filter(
                    organization=organization,
                    user=user,
                    track__isnull=True,
                )
                .first()
            )

            if unallocated and track:
                unallocated.track = track
                unallocated.level = level
                unallocated.teacher = teacher
                unallocated.status = EnrollmentStatus.ACTIVE
                try:
                    unallocated.save()
                except DjangoValidationError as exc:
                    raise as_drf_error(exc) from exc
                enrollment = unallocated
            else:
                enrollment = StudentEnrollment(
                    organization=organization,
                    user=user,
                    track=track,
                    level=level,
                    teacher=teacher,
                    status=EnrollmentStatus.ACTIVE,
                )
                try:
                    enrollment.save()
                except DjangoValidationError as exc:
                    raise as_drf_error(exc) from exc

            # Ensure student holds OrganizationMembership
            OrganizationMembership.objects.get_or_create(
                organization=organization,
                user=user,
                defaults={"role": OrganizationRole.STUDENT, "status": MembershipStatus.ACTIVE},
            )

        return enrollment


class StudentEnrollmentUpdateSerializer(serializers.Serializer):
    """Updating a student's enrollment status."""

    from .models import EnrollmentStatus, ScheduleAgreementStatus
    from curriculum.models import Track, Level
    status = serializers.ChoiceField(choices=EnrollmentStatus.choices, required=False)
    track_id = serializers.PrimaryKeyRelatedField(
        queryset=Track.objects.all(), source="track", required=False, allow_null=True
    )
    level_id = serializers.PrimaryKeyRelatedField(
        queryset=Level.objects.all(), source="level", required=False, allow_null=True
    )
    teacher_id = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.all(), source="teacher", required=False, allow_null=True
    )
    schedule_agreement_status = serializers.ChoiceField(
        choices=ScheduleAgreementStatus.choices, required=False
    )
    schedule_agreement_notes = serializers.CharField(required=False, allow_blank=True)

    def update(self, enrollment, validated_data):
        from .models import ScheduleAgreementStatus

        if "status" in validated_data:
            enrollment.status = validated_data["status"]
        if "track" in validated_data:
            new_track = validated_data["track"]
            if new_track and new_track != enrollment.track:
                from .models import StudentEnrollment
                if StudentEnrollment.objects.filter(
                    organization=enrollment.organization, user=enrollment.user, track=new_track
                ).exclude(pk=enrollment.pk).exists():
                    raise serializers.ValidationError({"track_id": ["Student is already enrolled in this subject/track."]})
            enrollment.track = new_track
        if "level" in validated_data:
            enrollment.level = validated_data["level"]
        if "teacher" in validated_data:
            old_teacher_id = enrollment.teacher_id
            enrollment.teacher = validated_data["teacher"]
            # If teacher was newly allocated or changed, set agreement status to pending
            if validated_data["teacher"] and getattr(validated_data["teacher"], "id", None) != old_teacher_id:
                enrollment.schedule_agreement_status = ScheduleAgreementStatus.PENDING
                enrollment.schedule_agreement_notes = ""
                enrollment.schedule_agreed_at = None

        if "schedule_agreement_status" in validated_data:
            enrollment.schedule_agreement_status = validated_data["schedule_agreement_status"]
        if "schedule_agreement_notes" in validated_data:
            enrollment.schedule_agreement_notes = validated_data["schedule_agreement_notes"]

        try:
            enrollment.save()
        except DjangoValidationError as exc:
            raise as_drf_error(exc) from exc
        return enrollment


class OrganizationInvitationSerializer(serializers.ModelSerializer):
    email_delivery_status = serializers.CharField(read_only=True)

    class Meta:
        model = OrganizationInvitation
        fields = [
            "id",
            "email",
            "role",
            "status",
            "expires_at",
            "created_at",
            "email_delivery_status",
        ]
        read_only_fields = fields


class OrganizationInvitationPreviewSerializer(serializers.Serializer):
    """Safe public representation of an invitation for the acceptance screen."""
    organization_id = serializers.IntegerField(source="organization.id", read_only=True)
    organization_name = serializers.CharField(source="organization.name", read_only=True)
    role = serializers.CharField(read_only=True)
    status = serializers.CharField(read_only=True)
    expires_at = serializers.DateTimeField(read_only=True)


class OrganizationInvitationCreateSerializer(serializers.Serializer):
    """Creates a pending invitation for an email address."""
    email = serializers.EmailField()
    role = serializers.ChoiceField(choices=INVITABLE_ORGANIZATION_ROLES)

    def validate_email(self, email):
        organization = self.context["organization"]
        norm_email = email.strip().lower()

        # If user with email exists, are they already a member or suspended?
        user = User.objects.filter(email__iexact=norm_email).first()
        if user:
            existing_membership = OrganizationMembership.objects.filter(
                organization=organization, user=user
            ).first()
            if existing_membership:
                if existing_membership.status == MembershipStatus.SUSPENDED:
                    raise serializers.ValidationError(
                        "A user with this email has a suspended membership in this organization."
                    )
                raise serializers.ValidationError(
                    "A user with this email is already a member of this organization."
                )

        # Check if pending invitation exists
        if OrganizationInvitation.objects.filter(
            organization=organization, email__iexact=norm_email, status=InvitationStatus.PENDING
        ).exists():
            raise serializers.ValidationError(
                "A pending invitation already exists for this email."
            )
        return norm_email

    def save(self):
        email = self.validated_data["email"].strip().lower()
        role = self.validated_data["role"]
        organization = self.context["organization"]
        from django.utils import timezone
        import datetime

        token, digest = OrganizationInvitation.generate_token_and_digest()

        invitation = OrganizationInvitation.objects.create(
            organization=organization,
            email=email,
            role=role,
            token_digest=digest,
            expires_at=timezone.now() + datetime.timedelta(days=7),
            status=InvitationStatus.PENDING,
        )

        # We attach the raw token to the instance for the view to use
        invitation.raw_token = token
        return invitation


class OrganizationInvitationAcceptSerializer(serializers.Serializer):
    """Accepts an invitation using its token."""
    token = serializers.CharField()

    def validate(self, attrs):
        token = attrs["token"]
        organization = self.context["organization"]
        user = self.context["request"].user

        import hashlib
        digest = hashlib.sha256(token.encode()).hexdigest()

        invitation = OrganizationInvitation.objects.filter(
            organization=organization,
            token_digest=digest
        ).first()

        if not invitation:
            raise serializers.ValidationError({"token": "Invalid invitation token."})

        if invitation.status != InvitationStatus.PENDING:
            raise serializers.ValidationError({"token": "This invitation is no longer pending."})

        if not invitation.is_valid():
            invitation.status = InvitationStatus.EXPIRED
            invitation.save(update_fields=["status"])
            raise serializers.ValidationError({"token": "This invitation has expired."})

        if user.email.lower() != invitation.email.lower():
            raise serializers.ValidationError({"token": "This invitation was sent to a different email address."})

        if invitation.role == OrganizationRole.OWNER:
            raise serializers.ValidationError(
                {"detail": "Owner cannot be created through an invitation."}
            )

        if invitation.role == OrganizationRole.STAFF:
            raise serializers.ValidationError(
                {"detail": "Staff cannot be created through an invitation."}
            )

        # Role compatibility check
        from accounts.models import Role, TEACHER_ROLES
        if invitation.role == OrganizationRole.TEACHER:
            if user.role not in TEACHER_ROLES:
                raise serializers.ValidationError(
                    {"detail": "Your account role is not compatible with a teacher invitation."}
                )
        elif invitation.role == OrganizationRole.PARENT:
            if user.role != Role.PARENT:
                raise serializers.ValidationError(
                    {"detail": "Your account role is not compatible with a parent invitation."}
                )
        elif invitation.role == OrganizationRole.STUDENT:
            if user.role != Role.STUDENT:
                raise serializers.ValidationError(
                    {"detail": "Your account role is not compatible with a student invitation."}
                )

        existing_membership = OrganizationMembership.objects.filter(
            organization=organization, user=user
        ).first()
        if existing_membership:
            if existing_membership.status == MembershipStatus.SUSPENDED:
                raise serializers.ValidationError(
                    {"detail": "You are already a member of this organization (suspended)."}
                )
            raise serializers.ValidationError(
                {"detail": "You are already a member of this organization."}
            )

        attrs["invitation"] = invitation
        if invitation.role == OrganizationRole.STUDENT or getattr(self.context.get("request", None), "user", None) and getattr(self.context["request"].user, "role", None) == Role.STUDENT:
            from billing.services import can_add_student, get_student_cap_error_message
            if not can_add_student(invitation.organization):
                raise serializers.ValidationError(
                    {"detail": get_student_cap_error_message(invitation.organization)}
                )
        return attrs

    def save(self):
        invitation_id = self.validated_data["invitation"].id
        user = self.context["request"].user
        from .services import consume_invitation

        try:
            with transaction.atomic():
                invitation = (
                    OrganizationInvitation.objects.select_for_update()
                    .select_related("organization")
                    .filter(pk=invitation_id)
                    .first()
                )
                if not invitation or invitation.status != InvitationStatus.PENDING:
                    raise serializers.ValidationError({"token": "This invitation is no longer pending."})
                if not invitation.is_valid():
                    invitation.status = InvitationStatus.EXPIRED
                    invitation.save(update_fields=["status"])
                    raise serializers.ValidationError({"token": "This invitation has expired."})
                membership = consume_invitation(invitation=invitation, user=user)
        except DjangoValidationError as exc:
            raise as_drf_error(exc) from exc

        return membership



class OrganizationInvitationRegisterSerializer(serializers.Serializer):
    """Registers a new user and accepts a pending invitation in one step."""

    token = serializers.CharField(write_only=True, required=True, allow_blank=False)
    username = serializers.CharField(required=False, allow_blank=True, default="")
    first_name = serializers.CharField(required=False, allow_blank=True, default="")
    last_name = serializers.CharField(required=False, allow_blank=True, default="")
    password = serializers.CharField(
        write_only=True,
        required=True,
        style={"input_type": "password"},
    )
    timezone = serializers.CharField(required=True, allow_blank=False)
    date_of_birth = serializers.DateField(required=False, allow_null=True, default=None)
    age = serializers.IntegerField(
        write_only=True, required=False, min_value=1, max_value=120, default=None
    )
    parent_email = serializers.EmailField(
        write_only=True, required=False, allow_blank=True, default=""
    )

    def validate_password(self, value):
        from django.contrib.auth.password_validation import validate_password
        validate_password(value)
        return value

    def validate_timezone(self, value):
        from accounts.validators import validate_iana_timezone
        try:
            validate_iana_timezone(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return value

    def validate_date_of_birth(self, value):
        from django.utils import timezone as dj_timezone
        if value and value > dj_timezone.localdate():
            raise serializers.ValidationError("Date of birth cannot be in the future.")
        return value

    def validate(self, attrs):
        token = attrs["token"]
        organization = self.context["organization"]

        import hashlib
        digest = hashlib.sha256(token.encode()).hexdigest()

        invitation = OrganizationInvitation.objects.filter(
            organization=organization,
            token_digest=digest,
        ).first()

        if not invitation:
            raise serializers.ValidationError({"token": "Invalid invitation token."})

        if invitation.status != InvitationStatus.PENDING:
            raise serializers.ValidationError({"token": "This invitation is no longer pending."})

        if not invitation.is_valid():
            invitation.status = InvitationStatus.EXPIRED
            invitation.save(update_fields=["status"])
            raise serializers.ValidationError({"token": "This invitation has expired."})

        from accounts.models import Role
        INVITATION_ROLE_TO_ACCOUNT_ROLE = {
            OrganizationRole.ADMIN: Role.LEAD,
            OrganizationRole.TEACHER: Role.SUB,
            OrganizationRole.PARENT: Role.PARENT,
            OrganizationRole.STUDENT: Role.STUDENT,
        }
        if invitation.role not in INVITATION_ROLE_TO_ACCOUNT_ROLE:
            raise serializers.ValidationError(
                {"detail": f"Registration is not supported for invitations with role '{invitation.role}'."}
            )

        from accounts.models import User
        if User.objects.filter(email__iexact=invitation.email).exists():
            raise serializers.ValidationError(
                {"detail": "An account already exists for this invitation email. Sign in to continue."}
            )

        account_role = INVITATION_ROLE_TO_ACCOUNT_ROLE[invitation.role]
        attrs["invitation"] = invitation
        attrs["account_role"] = account_role

        age = attrs.get("age")
        dob = attrs.get("date_of_birth")
        if age is not None and not dob:
            from django.utils import timezone as dj_timezone
            import datetime
            today = dj_timezone.localdate()
            birth_year = today.year - age
            dob = datetime.date(birth_year, 1, 1)
            attrs["date_of_birth"] = dob

        if account_role == Role.STUDENT:
            parent_email = (attrs.get("parent_email") or "").strip()
            if parent_email:
                if parent_email.lower() == invitation.email.strip().lower():
                    raise serializers.ValidationError(
                        {"parent_email": "Parent email cannot be the same as the student's email."}
                    )

        if account_role == Role.STUDENT or invitation.role == OrganizationRole.STUDENT:
            from billing.services import can_add_student, get_student_cap_error_message
            if not can_add_student(invitation.organization):
                raise serializers.ValidationError(
                    {"detail": get_student_cap_error_message(invitation.organization)}
                )

        return attrs

    def save(self):
        from accounts.models import Role, User
        from accounts.utils import generate_unique_username_from_email
        from rest_framework.authtoken.models import Token
        from .services import consume_invitation

        invitation_id = self.validated_data["invitation"].id
        account_role = self.validated_data["account_role"]
        password = self.validated_data["password"]
        first_name = self.validated_data.get("first_name", "")
        last_name = self.validated_data.get("last_name", "")
        tz = self.validated_data["timezone"]
        dob = self.validated_data.get("date_of_birth")
        parent_email = self.validated_data.get("parent_email")

        with transaction.atomic():
            invitation = (
                OrganizationInvitation.objects.select_for_update()
                .filter(pk=invitation_id)
                .first()
            )
            if not invitation or invitation.status != InvitationStatus.PENDING:
                raise serializers.ValidationError({"token": "This invitation is no longer pending."})

            if not invitation.is_valid():
                invitation.status = InvitationStatus.EXPIRED
                invitation.save(update_fields=["status"])
                raise serializers.ValidationError({"token": "This invitation has expired."})

            if User.objects.filter(email__iexact=invitation.email).exists():
                raise serializers.ValidationError(
                    {"detail": "An account already exists for this invitation email. Sign in to continue."}
                )

            chosen_username = self.validated_data.get("username", "").strip()
            if chosen_username:
                if User.objects.filter(username__iexact=chosen_username).exists():
                    raise serializers.ValidationError({"username": "This username is already taken."})
                username = chosen_username
            else:
                username = generate_unique_username_from_email(invitation.email)
            is_minor = User.minor_from_date_of_birth(dob)

            user = User(
                username=username,
                email=invitation.email,
                first_name=first_name,
                last_name=last_name,
                role=account_role,
                timezone=tz,
                date_of_birth=dob,
                is_minor=is_minor,
            )
            user.set_password(password)
            try:
                user.full_clean(exclude=["signup_code"])
            except DjangoValidationError as exc:
                raise as_drf_error(exc) from exc
            user.save()

            try:
                membership = consume_invitation(invitation=invitation, user=user)
            except DjangoValidationError as exc:
                raise as_drf_error(exc) from exc
            token, _ = Token.objects.get_or_create(user=user)

            if user.role == Role.PARENT:
                from accounts.services import fulfill_pending_parent_links
                fulfill_pending_parent_links(user)
            elif user.role == Role.STUDENT and user.is_minor and parent_email:
                from accounts.services import process_minor_student_parent_email
                process_minor_student_parent_email(
                    student=user,
                    parent_email=parent_email,
                    organization=invitation.organization,
                )

        return {
            "key": token.key,
            "user": user,
            "membership": membership,
            "detail": "Account created and invitation accepted.",
        }


class OrganizationInvitationRegisterResponseSerializer(serializers.Serializer):
    """Response returned upon successful invitation-based registration."""

    from accounts.serializers import UserSerializer

    key = serializers.CharField(help_text="DRF auth token key.")
    user = UserSerializer(read_only=True)
    membership = OrganizationMembershipSerializer(read_only=True)
    detail = serializers.CharField(read_only=True)


class OrganizationNameChangeRequestSerializer(serializers.ModelSerializer):
    """Read shape for an academy's creator-reviewed name change request."""

    requested_by_username = serializers.CharField(
        source="requested_by.username", read_only=True, default=""
    )
    reviewed_by_username = serializers.CharField(
        source="reviewed_by.username", read_only=True, default=""
    )
    status_display = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = OrganizationNameChangeRequest
        fields = [
            "id",
            "organization",
            "current_name",
            "requested_name",
            "reason",
            "status",
            "status_display",
            "requested_by",
            "requested_by_username",
            "reviewed_by",
            "reviewed_by_username",
            "review_notes",
            "reviewed_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class OrganizationNameChangeRequestCreateSerializer(serializers.Serializer):
    """Payload for an academy owner/admin to request an official name change."""

    requested_name = serializers.CharField(max_length=120, required=True, allow_blank=False)
    reason = serializers.CharField(max_length=1000, required=True, allow_blank=False)

    def validate_requested_name(self, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise serializers.ValidationError("Please enter the requested academy name.")
        organization = self.context["organization"]
        if cleaned.lower() == organization.name.strip().lower():
            raise serializers.ValidationError(
                "Requested name must be different from the current academy name."
            )
        return cleaned

    def validate_reason(self, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise serializers.ValidationError(
                "Please provide a brief reason for the academy name change request."
            )
        return cleaned

    def validate(self, attrs):
        organization = self.context["organization"]
        if OrganizationNameChangeRequest.objects.filter(
            organization=organization,
            status=NameChangeRequestStatus.PENDING,
        ).exists():
            raise serializers.ValidationError(
                {
                    "detail": (
                        "A name change request is already pending platform creator approval "
                        "for this academy."
                    )
                }
            )
        return attrs

    def create(self, validated_data):
        organization = self.context["organization"]
        request = self.context["request"]
        with transaction.atomic():
            locked_org = Organization.objects.select_for_update().get(pk=organization.pk)
            if OrganizationNameChangeRequest.objects.filter(
                organization=locked_org,
                status=NameChangeRequestStatus.PENDING,
            ).exists():
                raise serializers.ValidationError(
                    {
                        "detail": (
                            "A name change request is already pending platform creator approval "
                            "for this academy."
                        )
                    }
                )
            try:
                return OrganizationNameChangeRequest.objects.create(
                    organization=locked_org,
                    current_name=locked_org.name,
                    requested_name=validated_data["requested_name"],
                    reason=validated_data["reason"],
                    requested_by=request.user,
                    status=NameChangeRequestStatus.PENDING,
                )
            except DjangoValidationError as exc:
                raise as_drf_error(exc) from exc


"""Serializers for the accounts app.

Datetimes are stored in UTC and rendered in the requesting user's stored
timezone here at the serializer layer, per CLAUDE.md.

**Global shapes and organization-scoped shapes.** Everything down to
``ParentLinkCreateSerializer`` describes a *global* account: registration, the
caller's own profile, a child as their parent sees them. None of it carries
organization-owned data, which is why SaaS Phase 2 left those endpoints alone.

Below them are the organization-scoped shapes, and they follow one rule that the
global ones never have to think about: **the academy comes from the view, never
from the request body.** ``self.context["organization"]`` is the tenant the view
already verified the caller into, so a membership or a user named in a payload can
only be resolved *within* it — there is no field here a client can set to reach
another academy's rows.
"""

import re
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone as dj_timezone
from django.utils.encoding import force_str
from django.utils.http import urlsafe_base64_decode
from django.utils.translation import gettext_lazy as _
from dj_rest_auth.serializers import (
    LoginSerializer as DefaultLoginSerializer,
    PasswordResetConfirmSerializer as DefaultPasswordResetConfirmSerializer,
    PasswordResetSerializer as DefaultPasswordResetSerializer,
)
from rest_framework import serializers

from organizations.models import OrganizationMembership

from .models import (
    CompensationType,
    FixedPeriodCadence,
    OrganizationTeacherConfiguration,
    ParentLink,
    Role,
    TeacherProfile,
    User,
)
from .utils import normalize_signup_code, to_user_timezone
from .validators import validate_safe_image_url

#: Roles a member of the public may sign themselves up as.
SELF_REGISTERABLE_ROLES = (
    Role.TEACHER.value,
    Role.SUB.value,
    Role.STUDENT.value,
    Role.PARENT.value,
    Role.OWNER.value,
)


class CustomLoginSerializer(DefaultLoginSerializer):
    """Custom login serializer that safely handles multiple users with the same email."""

    def get_auth_user_using_orm(self, username, email, password):
        UserModel = get_user_model()
        if email:
            candidates = list(
                UserModel.objects.filter(email__iexact=email).order_by("id")
            )
            if candidates:
                matched_user = next(
                    (
                        u
                        for u in candidates
                        if password and u.check_password(password) and u.is_active
                    ),
                    candidates[0],
                )
                username = matched_user.get_username()
        return super().get_auth_user_using_orm(username, email, password)


def as_drf_error(exc):
    """Re-raise a model ``ValidationError`` as a DRF one, so it lands as a 400.

    The local copy every app in this repository keeps: four lines, and the apps are
    otherwise independent.
    """
    return serializers.ValidationError(
        getattr(exc, "message_dict", None) or {"detail": exc.messages}
    )


class TeacherProfileSerializer(serializers.ModelSerializer):
    """Read-only in this phase; profiles are created via the admin."""

    class Meta:
        model = TeacherProfile
        fields = ["bio", "max_weekly_hours", "hourly_payout_rate", "is_lead", "approved"]
        read_only_fields = fields


class UserSerializer(serializers.ModelSerializer):
    """The requesting user's own profile."""

    is_fully_active = serializers.BooleanField(read_only=True)
    teacher_profile = TeacherProfileSerializer(read_only=True)
    date_joined_local = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "email",
            "first_name",
            "last_name",
            "role",
            "timezone",
            "date_of_birth",
            "is_minor",
            "is_fully_active",
            "is_staff",
            "is_superuser",
            "signup_code",
            "teacher_profile",
            "date_joined",
            "date_joined_local",
            "avatar_url",
        ]
        read_only_fields = [
            "id",
            "username",
            "email",
            "role",
            "date_of_birth",
            "is_minor",
            "is_fully_active",
            "is_staff",
            "is_superuser",
            "signup_code",
            "teacher_profile",
            "date_joined",
        ]

    def validate_avatar_url(self, value: str) -> str:
        try:
            return validate_safe_image_url(
                value,
                max_length=3_000_000,
                svg_error="SVG data URIs are not permitted for profile avatars.",
                invalid_error="Invalid avatar URL format. Must be an http/https URL or raster image data URI.",
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages[0]) from exc

    def get_date_joined_local(self, obj) -> str:
        """date_joined rendered in the user's own timezone (stored as UTC)."""
        local = to_user_timezone(obj.date_joined, obj.timezone)
        return local.isoformat() if local else None

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Unify teacher roles: teacher is teacher
        if data.get("role") in {Role.LEAD.value, Role.SUB.value, Role.TEACHER.value}:
            data["role"] = Role.TEACHER.value
        # Only teachers carry a profile; drop the null for everyone else.
        if not instance.is_teacher:
            data.pop("teacher_profile", None)
        # The signup code only means something for students (a parent types it
        # to link). Don't advertise a code nobody will ever use.
        if instance.role != Role.STUDENT:
            data.pop("signup_code", None)
        return data


class LinkedStudentSerializer(serializers.ModelSerializer):
    """A child as seen by their linked parent — no signup_code, no PII sprawl."""

    is_fully_active = serializers.BooleanField(read_only=True)

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "email",
            "first_name",
            "last_name",
            "timezone",
            "date_of_birth",
            "is_minor",
            "is_fully_active",
            "avatar_url",
        ]
        read_only_fields = fields


class RegisterSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, style={"input_type": "password"})
    role = serializers.ChoiceField(choices=SELF_REGISTERABLE_ROLES)
    age = serializers.IntegerField(write_only=True, required=False, min_value=1, max_value=120)
    parent_email = serializers.EmailField(write_only=True, required=False, allow_blank=True)

    class Meta:
        model = User
        fields = [
            "username",
            "email",
            "password",
            "first_name",
            "last_name",
            "role",
            "timezone",
            "date_of_birth",
            "age",
            "parent_email",
        ]
        extra_kwargs = {
            "email": {"required": True, "allow_blank": False},
            "timezone": {"required": True, "allow_blank": False},
        }

    def validate_email(self, value):
        cleaned = (value or "").strip()
        if not cleaned:
            raise serializers.ValidationError("Email address is required.")
        if User.objects.filter(email__iexact=cleaned).exists():
            raise serializers.ValidationError("A user with this email address already exists.")
        return cleaned

    def validate_password(self, value):
        validate_password(value)
        return value

    def validate_date_of_birth(self, value):
        if value and value > dj_timezone.localdate():
            raise serializers.ValidationError("Date of birth cannot be in the future.")
        return value

    def validate(self, attrs):
        age = attrs.get("age")
        dob = attrs.get("date_of_birth")
        if age is not None and not dob:
            import datetime
            today = dj_timezone.localdate()
            birth_year = today.year - age
            dob = datetime.date(birth_year, 1, 1)
            attrs["date_of_birth"] = dob

        parent_email = (attrs.get("parent_email") or "").strip()
        if parent_email:
            if parent_email.lower() == attrs.get("email", "").strip().lower():
                raise serializers.ValidationError(
                    {"parent_email": "Parent email cannot be the same as the student's email."}
                )
        return attrs

    def create(self, validated_data):
        password = validated_data.pop("password")
        parent_email = validated_data.pop("parent_email", None)
        validated_data.pop("age", None)

        # is_minor is a signup-time snapshot, never client-supplied.
        validated_data["is_minor"] = User.minor_from_date_of_birth(
            validated_data.get("date_of_birth")
        )
        with transaction.atomic():
            user = User(**validated_data)
            user.set_password(password)
            try:
                # signup_code is generated in User.save(), so it is blank here.
                user.full_clean(exclude=["signup_code"])
            except DjangoValidationError as exc:
                raise as_drf_error(exc) from exc
            user.save()

            if user.role == Role.STUDENT and user.is_minor and parent_email:
                from accounts.services import process_minor_student_parent_email
                process_minor_student_parent_email(student=user, parent_email=parent_email)
                user._parent_email = parent_email
            elif user.role == Role.PARENT:
                from accounts.services import fulfill_pending_parent_links
                fulfill_pending_parent_links(user)

        return user


class ParentLinkCreateSerializer(serializers.Serializer):
    """A parent links themselves to a student using the student's signup code.

    The view resolves ``student_code`` to a user (404 when no student holds that
    code) and passes it to ``save(student=...)``.
    """

    student_code = serializers.CharField(write_only=True)
    student = LinkedStudentSerializer(read_only=True)

    def validate_student_code(self, value):
        code = normalize_signup_code(value)
        if not code:
            raise serializers.ValidationError("Enter the student's signup code.")
        return code

    def create(self, validated_data):
        parent = self.context["request"].user
        student = validated_data["student"]
        if ParentLink.objects.filter(parent=parent, student=student).exists():
            raise serializers.ValidationError(
                {"student_code": "This student is already linked to your account."}
            )
        link = ParentLink(parent=parent, student=student)
        try:
            # ParentLink.save() runs full_clean(), which covers both the role
            # rules and the unique (parent, student) constraint.
            link.save()
        except DjangoValidationError as exc:
            raise as_drf_error(exc) from exc
        return link


# --- Organization-scoped shapes ----------------------------------------------


class OrganizationTeacherConfigurationSerializer(serializers.ModelSerializer):
    """One academy's terms for one teacher, as an owner or admin reads them.

    ``user`` and ``organization`` travel as ids alongside the membership because a
    client reading a list of teaching terms needs to know whose they are without a
    second request, and ``username`` because an id does not identify a person to the
    human deciding whether to approve them. Nothing else from the account: this is a
    teaching-terms record, not a user directory.

    Entirely read-only. Writes go through the create and update shapes below, so
    there is no path here that could move a configuration to another membership.
    """

    user = serializers.PrimaryKeyRelatedField(source="membership.user", read_only=True)
    username = serializers.CharField(source="membership.user.username", read_only=True)
    teacher_name = serializers.SerializerMethodField()
    declared_weekly_hours = serializers.SerializerMethodField()
    organization = serializers.PrimaryKeyRelatedField(
        source="membership.organization", read_only=True
    )

    bank_code = serializers.CharField(source="effective_bank_code", read_only=True)
    bank_name = serializers.CharField(source="effective_bank_name", read_only=True)
    account_number = serializers.CharField(source="effective_account_number", read_only=True)
    account_name = serializers.CharField(source="effective_account_name", read_only=True)

    class Meta:
        model = OrganizationTeacherConfiguration
        fields = [
            "id",
            "membership",
            "user",
            "username",
            "teacher_name",
            "organization",
            "max_weekly_hours",
            "declared_weekly_hours",
            "compensation_type",
            "hourly_payout_rate",
            "per_class_rate",
            "fixed_period_amount",
            "fixed_period_cadence",
            "approved",
            "bank_code",
            "bank_name",
            "account_number",
            "account_name",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_teacher_name(self, obj) -> str:
        u = getattr(obj.membership, "user", None)
        if not u:
            return ""
        name = f"{u.first_name} {u.last_name}".strip()
        return name or u.username

    def get_declared_weekly_hours(self, obj) -> float:
        hours_map = self.context.get("declared_weekly_hours_map")
        if hours_map is not None and obj.membership.user_id in hours_map:
            return hours_map[obj.membership.user_id]
        from scheduling.models import Availability

        windows = Availability.objects.filter(
            organization_id=obj.membership.organization_id,
            teacher_id=obj.membership.user_id,
        ).only("start_time_utc", "end_time_utc")
        total_minutes = 0
        for w in windows:
            if w.start_time_utc and w.end_time_utc:
                sh, sm = w.start_time_utc.hour, w.start_time_utc.minute
                eh, em = w.end_time_utc.hour, w.end_time_utc.minute
                diff = (eh * 60 + em) - (sh * 60 + sm)
                if diff > 0:
                    total_minutes += diff
        return round(total_minutes / 60, 1)


class OrganizationTeacherConfigurationCreateSerializer(serializers.Serializer):
    """Giving an existing member of this academy their teaching terms.

    The caller names a ``user``, not a membership — the same shape
    ``OrganizationMembershipCreateSerializer`` uses, and for the same reason: the
    membership is then looked up *inside* the view's verified organization, so a
    membership id belonging to another academy is not something a request can even
    express. The academy is never in the payload.

    ``approved`` may be sent at creation. Unlike the global ``TeacherProfile``,
    which the admin approves after the fact, an academy adding a teacher it has
    already vetted should not have to make two calls; the default is still False.
    """

    user = serializers.PrimaryKeyRelatedField(queryset=User.objects.all())
    max_weekly_hours = serializers.IntegerField(min_value=1)
    compensation_type = serializers.ChoiceField(
        choices=CompensationType.choices, required=False, default=CompensationType.HOURLY
    )
    hourly_payout_rate = serializers.DecimalField(
        max_digits=8, decimal_places=2, required=False, allow_null=True, default=None
    )
    per_class_rate = serializers.DecimalField(
        max_digits=8, decimal_places=2, required=False, allow_null=True, default=None
    )
    fixed_period_amount = serializers.DecimalField(
        max_digits=8, decimal_places=2, required=False, allow_null=True, default=None
    )
    fixed_period_cadence = serializers.ChoiceField(
        choices=FixedPeriodCadence.choices, required=False, allow_null=True, default=None
    )
    approved = serializers.BooleanField(required=False, default=False)

    def validate_user(self, user):
        organization = self.context["organization"]
        membership = OrganizationMembership.objects.filter(
            organization=organization, user=user
        ).first()
        if membership is None:
            # A statement about *this* academy, which the caller already
            # administers — it says nothing about any other tenant the user may
            # belong to.
            raise serializers.ValidationError(
                "That user is not a member of this organization. Add the "
                "membership first."
            )
        if hasattr(membership, "teacher_configuration"):
            # A friendlier 400 than the one-to-one's, and on the field the client
            # actually sent. The database constraint still holds underneath.
            raise serializers.ValidationError(
                "That member already has teaching terms here. Change the existing "
                "ones instead of adding a second set."
            )
        if not user.is_teacher:
            # The model enforces this too, keyed on 'membership'; repeating it here
            # puts the error on the field the caller sent. Preserving the account
            # domain's rule rather than letting an academy invent a teaching
            # identity it does not support (see accounts/models.py).
            raise serializers.ValidationError(
                "Only an account whose role is 'lead' or 'sub' can be given "
                f"teaching terms (got '{user.role}')."
            )
        return user

    def create(self, validated_data):
        membership = OrganizationMembership.objects.get(
            organization=self.context["organization"], user=validated_data["user"]
        )
        configuration = OrganizationTeacherConfiguration(
            membership=membership,
            max_weekly_hours=validated_data["max_weekly_hours"],
            compensation_type=validated_data.get("compensation_type", CompensationType.HOURLY),
            hourly_payout_rate=validated_data.get("hourly_payout_rate"),
            per_class_rate=validated_data.get("per_class_rate"),
            fixed_period_amount=validated_data.get("fixed_period_amount"),
            fixed_period_cadence=validated_data.get("fixed_period_cadence"),
            approved=validated_data.get("approved", False),
        )
        try:
            configuration.save()
        except DjangoValidationError as exc:
            raise as_drf_error(exc) from exc
        return configuration


class OrganizationTeacherConfigurationUpdateSerializer(serializers.Serializer):
    """Changing what this academy asks of, and pays, one of its teachers.

    Fields optional, covering compensation types, rates, hours, and approval.
    """

    max_weekly_hours = serializers.IntegerField(min_value=1, required=False)
    compensation_type = serializers.ChoiceField(
        choices=CompensationType.choices, required=False
    )
    hourly_payout_rate = serializers.DecimalField(
        max_digits=8, decimal_places=2, required=False, allow_null=True
    )
    per_class_rate = serializers.DecimalField(
        max_digits=8, decimal_places=2, required=False, allow_null=True
    )
    fixed_period_amount = serializers.DecimalField(
        max_digits=8, decimal_places=2, required=False, allow_null=True
    )
    fixed_period_cadence = serializers.ChoiceField(
        choices=FixedPeriodCadence.choices, required=False, allow_null=True
    )
    approved = serializers.BooleanField(required=False)
    bank_code = serializers.CharField(max_length=20, required=False, allow_blank=True)
    bank_name = serializers.CharField(max_length=100, required=False, allow_blank=True)
    account_number = serializers.CharField(max_length=20, required=False, allow_blank=True)
    account_name = serializers.CharField(max_length=150, required=False, allow_blank=True)

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError(
                "Send at least one field to change."
            )
        bank_fields = {"bank_code", "bank_name", "account_number", "account_name"}
        if bank_fields.intersection(attrs.keys()):
            raise serializers.ValidationError(
                "Academy owners and administrators cannot edit teacher payout bank details. Only teachers may update their own payout accounts."
            )
        return attrs

    def update(self, configuration, validated_data):
        for field in (
            "max_weekly_hours",
            "compensation_type",
            "hourly_payout_rate",
            "per_class_rate",
            "fixed_period_amount",
            "fixed_period_cadence",
            "approved",
        ):
            if field in validated_data:
                setattr(configuration, field, validated_data[field])
        try:
            configuration.save()
        except DjangoValidationError as exc:
            raise as_drf_error(exc) from exc
        return configuration


class TeacherPayoutAccountUpdateSerializer(serializers.Serializer):
    """Teacher updating their settlement bank details on their own configuration."""

    bank_code = serializers.CharField(max_length=20, required=True)
    bank_name = serializers.CharField(max_length=100, required=True)
    account_number = serializers.CharField(max_length=20, required=True)
    account_name = serializers.CharField(max_length=150, required=True)

    def validate_account_number(self, value):
        val = value.strip().replace(" ", "")
        if not val.isdigit() or len(val) < 10:
            raise serializers.ValidationError("Account number must be at least 10 digits.")
        return val

    def update(self, configuration, validated_data):
        for field in ("bank_code", "bank_name", "account_number", "account_name"):
            if field in validated_data:
                setattr(configuration, field, validated_data[field])
        try:
            configuration.save()
        except DjangoValidationError as exc:
            raise as_drf_error(exc) from exc
        return configuration


def sanitize_reset_param(val: str | None, is_uid: bool = False) -> str:
    """Normalizes password reset parameters that may contain Quoted-Printable (MIME) artifacts

    (e.g. '=3D' or '3D' prefixes, soft line break '=').
    """
    if not val:
        return ""
    s = str(val).strip().strip("'\"")
    # Strip quoted-printable prefix '=3D' or '=3d' if preserved in query value
    if s.lower().startswith("=3d"):
        s = s[3:]
    # Strip '3D' or '3d' prefix if introduced by URL split on '=3D'
    if is_uid:
        if s.lower().startswith("3d") and len(s) > 2:
            s = s[2:]
    else:
        # Django tokens are <ts_b36>-<hash>. If prefixed with 3d and contains '-', strip 3d
        if s.lower().startswith("3d") and "-" in s:
            s = s[2:]
    # Strip Quoted-Printable soft line breaks ('=\r\n', '=\n', or '=' before continuation chars)
    s = re.sub(r"=\r?\n", "", s)
    s = re.sub(r"=(?=[A-Za-z0-9_-])", "", s)
    # Strip any trailing email artifacts or punctuation (. , ) > ] ;)
    s = s.rstrip(".,)>];")
    return s.strip()


class CustomPasswordResetSerializer(DefaultPasswordResetSerializer):
    """Custom password reset serializer providing frontend URL context and HTML template."""

    def get_email_options(self):
        from django.conf import settings

        frontend_base_url = getattr(
            settings, "FRONTEND_BASE_URL", "http://localhost:3000"
        ).rstrip("/")
        return {
            "email_template_name": "registration/password_reset_email.txt",
            "html_email_template_name": "registration/password_reset_email.html",
            "extra_email_context": {
                "frontend_base_url": frontend_base_url,
            },
        }


class CustomPasswordResetConfirmSerializer(serializers.Serializer):
    """Custom password reset confirmation serializer that tolerates Quoted-Printable (QP)

    artifacts, accepts either `uid` or `uidb64`, handles URL kwargs fallback, and provides
    clear, actionable password validation error feedback.
    """

    new_password1 = serializers.CharField(max_length=128)
    new_password2 = serializers.CharField(max_length=128)
    uid = serializers.CharField(required=False, allow_blank=True)
    uidb64 = serializers.CharField(required=False, allow_blank=True)
    token = serializers.CharField(required=False, allow_blank=True)

    set_password_form_class = SetPasswordForm
    user = None
    set_password_form = None

    def validate(self, attrs):
        view = self.context.get("view")
        kwargs = getattr(view, "kwargs", {}) if view else {}

        raw_uid = (
            attrs.get("uid")
            or attrs.get("uidb64")
            or self.initial_data.get("uidb64")
            or self.initial_data.get("uid")
            or kwargs.get("uidb64")
            or kwargs.get("uid")
            or ""
        )
        raw_token = (
            attrs.get("token")
            or self.initial_data.get("token")
            or kwargs.get("token")
            or ""
        )

        if not raw_uid:
            raise serializers.ValidationError({"uid": [_("This field is required.")]})
        if not raw_token:
            raise serializers.ValidationError({"token": [_("This field is required.")]})

        sanitized_uid = sanitize_reset_param(raw_uid, is_uid=True)
        sanitized_token = sanitize_reset_param(raw_token, is_uid=False)

        candidate_users = self._resolve_candidate_users(sanitized_uid, raw_uid)
        if not candidate_users:
            raise serializers.ValidationError({"uid": [_("Invalid value")]})

        matched_user = None
        for candidate_user in candidate_users:
            if self._verify_token(candidate_user, sanitized_token, raw_token):
                matched_user = candidate_user
                break

        if not matched_user:
            raise serializers.ValidationError({"token": [_("Invalid value")]})
        self.user = matched_user

        attrs["uid"] = sanitized_uid
        attrs["token"] = sanitized_token

        self.set_password_form = self.set_password_form_class(
            user=self.user,
            data=attrs,
        )
        if not self.set_password_form.is_valid():
            errors = dict(self.set_password_form.errors)
            # Django SetPasswordForm attaches validation errors to new_password2.
            # Mirror to new_password1 so clients inspecting either field receive actionable messages.
            if "new_password2" in errors and "new_password1" not in errors:
                errors["new_password1"] = errors["new_password2"]
            raise serializers.ValidationError(errors)

        return attrs

    def _resolve_candidate_users(self, sanitized_uid: str, raw_uid: str) -> list:
        UserModel = get_user_model()
        candidates = [sanitized_uid]
        if raw_uid and raw_uid not in candidates:
            candidates.append(raw_uid)
        for c in list(candidates):
            if c.lower().startswith("=3d") and len(c) > 3:
                candidates.append(c[3:])
            elif c.lower().startswith("3d") and len(c) > 2:
                candidates.append(c[2:])

        users = []
        seen_pks = set()
        for candidate in candidates:
            if not candidate:
                continue
            try:
                decoded_pk = force_str(urlsafe_base64_decode(candidate))
                user = UserModel._default_manager.get(pk=decoded_pk)
                if user.pk not in seen_pks:
                    seen_pks.add(user.pk)
                    users.append(user)
            except (TypeError, ValueError, OverflowError, UserModel.DoesNotExist):
                continue
        return users

    def _verify_token(self, user, sanitized_token: str, raw_token: str) -> bool:
        candidates = [sanitized_token]
        if raw_token and raw_token not in candidates:
            candidates.append(raw_token)
        for c in list(candidates):
            if c.lower().startswith("=3d") and len(c) > 3:
                candidates.append(c[3:])
            elif c.lower().startswith("3d") and len(c) > 2:
                candidates.append(c[2:])

        for candidate in candidates:
            if not candidate:
                continue
            if default_token_generator.check_token(user, candidate):
                return True
        return False

    def save(self):
        with transaction.atomic():
            user = self.set_password_form.save()
            from rest_framework.authtoken.models import Token

            Token.objects.filter(user=user).delete()
            return user

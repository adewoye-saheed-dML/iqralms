"""Identity layer for the academy: users, parent links, teacher profiles.

Field sets here mirror specs/phase-1-accounts.md, plus three additions that were
each agreed explicitly rather than added silently:

* ``User.signup_code``, the parent-link mechanism (see learnings.md).
* ``TeacherProfile.specialties``, legacy global ManyToMany field (non-authoritative;
  authoritative teaching assignments are now academy-scoped via ``curriculum.TeacherTrack``).
* ``OrganizationTeacherConfiguration``, established by SaaS Phase 2 so the same teacher
  can work for two academies on different terms.

**What stays global, and what became per-academy.** ``User`` is one identity for
one person, and it gains no ``organization`` foreign key — a field like that would
hard-code "one user, one academy" into the model the whole platform points at.
``ParentLink`` likewise stays a global family relationship. What is
*organization-specific* is how a teacher operates inside a given academy — their
approval, capacity and rate — and that is captured in ``OrganizationTeacherConfiguration``,
which scheduling now reads directly when operating in an organization context.

Nothing about curriculum, booking or payment behaviour lives here.
"""

from decimal import Decimal
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone as dj_timezone

from .utils import generate_unique_signup_code
from .validators import validate_iana_timezone

MINOR_AGE = 18


class Role(models.TextChoices):
    TEACHER = "teacher", "Teacher"
    LEAD = "lead", "Teacher"
    SUB = "sub", "Teacher"
    STUDENT = "student", "Student"
    PARENT = "parent", "Parent"
    OWNER = "owner", "Academy owner"


#: Roles that may hold a TeacherProfile.
TEACHER_ROLES = frozenset({Role.TEACHER.value, Role.LEAD.value, Role.SUB.value})


class User(AbstractUser):
    """Every later phase points a foreign key at this model."""

    role = models.CharField(max_length=16, choices=Role.choices)
    timezone = models.CharField(
        max_length=64,
        validators=[validate_iana_timezone],
        help_text="IANA zone name, e.g. 'Africa/Lagos'. Required at signup.",
    )
    date_of_birth = models.DateField(null=True, blank=True)
    is_minor = models.BooleanField(
        default=False,
        help_text=(
            "Snapshot computed from date_of_birth at signup. Not recomputed on "
            "birthdays — see learnings.md."
        ),
    )
    signup_code = models.CharField(
        max_length=8,
        unique=True,
        blank=True,
        help_text=(
            "Opaque code a student shares with a parent so the parent can link "
            "to them. Generated automatically at signup."
        ),
    )
    avatar_url = models.TextField(
        blank=True,
        default="",
        db_default="",
        help_text="Direct URL or data URL to the user's profile headshot image.",
    )

    # Prompted for by createsuperuser, on top of AbstractUser's 'email'.
    REQUIRED_FIELDS = ["email", "role", "timezone"]

    @staticmethod
    def minor_from_date_of_birth(date_of_birth, today=None) -> bool:
        """True when ``date_of_birth`` is under MINOR_AGE as of ``today``."""
        if date_of_birth is None:
            return False
        today = today or dj_timezone.localdate()
        age = (
            today.year
            - date_of_birth.year
            - ((today.month, today.day) < (date_of_birth.month, date_of_birth.day))
        )
        return age < MINOR_AGE

    @property
    def is_teacher(self) -> bool:
        return self.role in TEACHER_ROLES

    @property
    def is_fully_active(self) -> bool:
        """Academy-level usability, deliberately distinct from ``is_active``.

        ``is_active`` governs whether Django lets the account authenticate. This
        governs whether the account is complete enough to be used (booking, in a
        later phase). A minor student is not complete until a parent is linked.
        """
        if self.role == Role.STUDENT and self.is_minor:
            return self.parent_links.exists()
        return True

    def save(self, *args, **kwargs):
        if self._state.adding and self.date_of_birth is not None and not self.is_minor:
            self.is_minor = self.minor_from_date_of_birth(self.date_of_birth)
        if not self.signup_code:
            self.signup_code = generate_unique_signup_code(type(self))
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.username} ({self.role})"


class ParentLink(models.Model):
    """A parent's guardianship of a student account.

    Many-to-many in practice: a student may have several parents linked and a
    parent several children.
    """

    parent = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="child_links",
    )
    student = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="parent_links",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["parent", "student"],
                name="unique_parent_student_link",
            )
        ]

    def clean(self):
        errors = {}
        if self.parent_id and self.parent.role != Role.PARENT:
            errors["parent"] = ValidationError(
                "Only a user with role 'parent' can be the parent of a link.",
                code="invalid_parent_role",
            )
        if self.student_id and self.student.role != Role.STUDENT:
            errors["student"] = ValidationError(
                "Only a user with role 'student' can be the student of a link.",
                code="invalid_student_role",
            )
        if self.parent_id and self.parent_id == self.student_id:
            errors[NON_FIELD_ERRORS] = ValidationError(
                "A user cannot be linked to themselves.",
                code="self_link",
            )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        # Role validity spans two tables, so it cannot be a DB constraint.
        # Validating in save() makes the rule hold for the API, the admin and
        # direct ORM writes alike.
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.parent} -> {self.student}"


class PendingParentLink(models.Model):
    """Pending parent-child guardianship invitation/link.

    Recorded when a minor student specifies a parent's email address during
    registration. When the parent registers or an existing parent account
    is identified, this link is fulfilled into a ParentLink.
    """

    student = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="pending_parent_links",
    )
    parent_email = models.EmailField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["student", "parent_email"],
                name="unique_student_parent_email_pending_link",
            )
        ]

    def clean(self):
        errors = {}
        if self.student_id and self.student.role != Role.STUDENT:
            errors["student"] = ValidationError(
                "Only a user with role 'student' can have a pending parent link.",
                code="invalid_student_role",
            )
        if self.student_id and self.student.email and self.parent_email:
            if self.student.email.strip().lower() == self.parent_email.strip().lower():
                errors["parent_email"] = ValidationError(
                    "Student email and parent email cannot be identical.",
                    code="self_link",
                )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.parent_email = self.parent_email.strip().lower()
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.student.username} -> {self.parent_email} (pending)"


class TeacherProfile(models.Model):
    """Teaching-side attributes. Only for role 'lead' or 'sub'.

    **Global profile and fallback layer.** Stores person-level attributes (`bio`)
    and global role alignment checks (`is_lead`).

    **Domain Architecture:**
    * **Authoritative fields:** ``bio`` (person-level), ``is_lead`` (validated against ``User.role``).
    * **Legacy / Non-authoritative fields:**
      - ``approved``: Legacy global approval. Authoritative academy-level approval is managed per-organization by ``OrganizationTeacherConfiguration.approved``.
      - ``max_weekly_hours``: Legacy global capacity dial. Authoritative academy-level capacity is managed per-organization by ``OrganizationTeacherConfiguration.max_weekly_hours``.
      - ``specialties``: Legacy global M2M to ``curriculum.Track``. Authoritative academy-level teaching assignment is managed by ``curriculum.TeacherTrack`` (via ``OrganizationMembership``).
      - ``hourly_payout_rate``: Global fallback payout rate.

    **Transition status:** Complete. Scheduling, routing, availability, and capacity validations enforce tenant-scoped configuration via ``OrganizationTeacherConfiguration`` and ``TeacherTrack``.
    **Intended end state:** ``TeacherProfile`` holds person-level defaults (`bio`, global role checks); all academy-specific operations enforce ``OrganizationTeacherConfiguration`` and ``TeacherTrack``.
    """

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="teacher_profile",
    )
    bio = models.TextField(blank=True)
    max_weekly_hours = models.PositiveIntegerField(
        validators=[MinValueValidator(1)],
        help_text="Capacity dial used by scheduling in a later phase.",
    )
    hourly_payout_rate = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Null for the lead teacher, who is not paid a per-hour rate.",
    )
    is_lead = models.BooleanField(default=False)
    approved = models.BooleanField(
        default=False,
        help_text="A sub-teacher is not bookable until a lead flips this true.",
    )
    specialties = models.ManyToManyField(
        # String reference, not an import: curriculum imports this module, so a
        # real import would be circular. Added in Phase 3 with explicit
        # approval — it is a change to an already-shipped model.
        "curriculum.Track",
        blank=True,
        related_name="specialist_teachers",
        help_text=(
            "Tracks this teacher is eligible to teach. Recorded now, not "
            "enforced: Phase 4's routing is what matches a level's track "
            "against this (see tech-debt.md)."
        ),
    )
    bank_code = models.CharField(
        max_length=20,
        blank=True,
        default="",
        help_text="Bank code or routing/sort code for teacher payout routing.",
    )
    bank_name = models.CharField(
        max_length=100,
        blank=True,
        default="",
        help_text="Settlement bank name.",
    )
    account_number = models.CharField(
        max_length=20,
        blank=True,
        default="",
        help_text="Bank account number or IBAN.",
    )
    account_name = models.CharField(
        max_length=150,
        blank=True,
        default="",
        help_text="Beneficiary name matching the bank account.",
    )

    def clean(self):
        errors = {}
        if self.user_id:
            if not self.user.is_teacher:
                errors["user"] = ValidationError(
                    "Only users with role 'lead' or 'sub' can have a teacher "
                    "profile (got '%(role)s').",
                    code="invalid_role_for_teacher_profile",
                    params={"role": self.user.role},
                )
            elif self.is_lead != (self.user.role == Role.LEAD):
                # is_lead duplicates User.role; keep them from contradicting
                # each other. See learnings.md.
                errors["is_lead"] = ValidationError(
                    "is_lead must be True exactly when the user's role is "
                    "'lead' (role is '%(role)s').",
                    code="is_lead_role_mismatch",
                    params={"role": self.user.role},
                )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"TeacherProfile({self.user.username})"


class CompensationType(models.TextChoices):
    HOURLY = "hourly", "Hourly"
    PER_CLASS = "per_class", "Per Class"
    FIXED_PERIOD = "fixed_period", "Fixed Period"


class FixedPeriodCadence(models.TextChoices):
    WEEKLY = "weekly", "Weekly"
    MONTHLY = "monthly", "Monthly"


class OrganizationTeacherConfiguration(models.Model):
    """How one teacher operates inside one academy: approved, capacity, rate.

    A teacher is one ``User`` and may work for several academies on entirely different terms:

    .. code-block:: text

        Teacher T
            Academy A  ->  approved, 10 h/week, 10.00/hour
            Academy B  ->  not approved, 20 h/week, 15.00/hour

    The configuration hangs off the *membership* (``OrganizationMembership``) — which means
    "this user in this academy", carries the uniqueness rule for that pair, and knows whether
    the relationship is active.

    **Domain Architecture:**
    * **Authoritative fields:** ``approved``, ``max_weekly_hours``, ``hourly_payout_rate`` for a teacher within a specific academy.
    * **Compatibility fields:** N/A (this is the primary model for academy-scoped teacher configuration).
    * **Transition status:** Complete. Scheduling and routing consume this configuration for active teacher membership, approval, and weekly capacity enforcement.
    * **Intended end state:** All academy-scoped operations consult ``OrganizationTeacherConfiguration`` via the teacher's ``OrganizationMembership``.

    A suspended membership keeps its configuration. The row is a record of the
    terms this academy set; whether it grants access is
    ``organizations.active_membership()``'s answer, not this model's.
    """

    membership = models.OneToOneField(
        # String reference rather than an import: ``organizations.models`` imports
        # this module, so a real import would be circular. The same pattern
        # ``TeacherProfile.specialties`` uses for ``curriculum.Track``.
        "organizations.OrganizationMembership",
        # The configuration is meaningless without the relationship it configures.
        # Nothing in the API deletes a membership — suspension keeps the row — so
        # this cascade only fires when an organization itself is removed.
        on_delete=models.CASCADE,
        related_name="teacher_configuration",
        help_text="The academy-and-teacher relationship these terms apply to.",
    )
    max_weekly_hours = models.PositiveIntegerField(
        validators=[MinValueValidator(1)],
        help_text=(
            "Capacity dial for this academy only. Scheduling still enforces "
            "TeacherProfile.max_weekly_hours until scheduling tenancy lands."
        ),
    )
    compensation_type = models.CharField(
        max_length=20,
        choices=CompensationType.choices,
        default=CompensationType.HOURLY,
        help_text="Compensation structure: hourly, per_class, or fixed_period.",
    )
    hourly_payout_rate = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        help_text=(
            "What this academy pays per hour. Null means no per-hour rate, as on "
            "TeacherProfile. Payout calculation reads this when compensation_type is hourly."
        ),
    )
    per_class_rate = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Fixed payment per completed class/session.",
    )
    fixed_period_amount = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Fixed compensation amount paid per cadence period.",
    )
    fixed_period_cadence = models.CharField(
        max_length=20,
        choices=FixedPeriodCadence.choices,
        null=True,
        blank=True,
        help_text="Cadence for fixed period compensation: weekly or monthly.",
    )
    approved = models.BooleanField(
        default=False,
        help_text=(
            "Approved to teach *here*. An academy approves its own teachers, so a "
            "teacher may be approved by one and not another."
        ),
    )
    bank_code = models.CharField(
        max_length=20,
        blank=True,
        default="",
        help_text="Bank code or routing/sort code for teacher payout routing.",
    )
    bank_name = models.CharField(
        max_length=100,
        blank=True,
        default="",
        help_text="Settlement bank name.",
    )
    account_number = models.CharField(
        max_length=20,
        blank=True,
        default="",
        help_text="Bank account number or IBAN.",
    )
    account_name = models.CharField(
        max_length=150,
        blank=True,
        default="",
        help_text="Beneficiary name matching the bank account.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["membership_id"]

    @property
    def user(self):
        """The teacher these terms are for. Reached through the membership."""
        return self.membership.user

    @property
    def organization(self):
        """The academy that set these terms."""
        return self.membership.organization

    @property
    def effective_bank_code(self) -> str:
        if self.bank_code:
            return self.bank_code
        profile = getattr(self.membership.user, "teacher_profile", None)
        return getattr(profile, "bank_code", "") if profile else ""

    @property
    def effective_bank_name(self) -> str:
        if self.bank_name:
            return self.bank_name
        profile = getattr(self.membership.user, "teacher_profile", None)
        return getattr(profile, "bank_name", "") if profile else ""

    @property
    def effective_account_number(self) -> str:
        if self.account_number:
            return self.account_number
        profile = getattr(self.membership.user, "teacher_profile", None)
        return getattr(profile, "account_number", "") if profile else ""

    @property
    def effective_account_name(self) -> str:
        if self.account_name:
            return self.account_name
        profile = getattr(self.membership.user, "teacher_profile", None)
        return getattr(profile, "account_name", "") if profile else ""

    def clean(self):
        errors = {}
        # The same rule TeacherProfile enforces, and deliberately the same rule:
        # only a 'lead' or 'sub' account can be configured to teach. Phase 2 was
        # asked to preserve existing product behaviour rather than let an
        # organization invent a teaching identity the account model does not
        # support, so a parent or student membership is refused here even when the
        # organization is happy to call them a teacher.
        #
        # Note what is *not* checked: OrganizationMembership.role. That field is
        # authority inside the academy, and requiring 'teacher' would lock out the
        # lead teacher who founded their own academy and therefore holds the
        # 'owner' row (see accounts/tenancy.py).
        if self.membership_id and not self.membership.user.is_teacher:
            errors["membership"] = ValidationError(
                "Only a member whose account role is 'lead' or 'sub' can "
                "be configured to teach (got '%(role)s').",
                code="invalid_role_for_teacher_configuration",
                params={"role": self.membership.user.role},
            )

        if self.compensation_type == CompensationType.HOURLY:
            if self.hourly_payout_rate is not None and self.hourly_payout_rate < Decimal("0.00"):
                errors["hourly_payout_rate"] = ValidationError(
                    "Hourly payout rate cannot be negative.",
                    code="negative_hourly_rate",
                )
        elif self.compensation_type == CompensationType.PER_CLASS:
            if self.per_class_rate is not None and self.per_class_rate < Decimal("0.00"):
                errors["per_class_rate"] = ValidationError(
                    "Per class rate cannot be negative.",
                    code="negative_per_class_rate",
                )
        elif self.compensation_type == CompensationType.FIXED_PERIOD:
            if self.fixed_period_amount is not None and self.fixed_period_amount < Decimal("0.00"):
                errors["fixed_period_amount"] = ValidationError(
                    "Fixed period amount cannot be negative.",
                    code="negative_fixed_period_amount",
                )
            if self.fixed_period_amount is not None and not self.fixed_period_cadence:
                errors["fixed_period_cadence"] = ValidationError(
                    "Fixed period cadence is required when fixed period amount is set.",
                    code="missing_fixed_period_cadence",
                )

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        # The repository convention: validate in save() so the API, the admin and a
        # direct ORM write cannot disagree about what a valid row is.
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.membership.user.username} @ {self.membership.organization.slug}"

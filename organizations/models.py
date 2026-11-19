"""The tenant boundary: an academy, and who belongs to it.

Field sets mirror ``specs/saas/SaaS Phase 1 — Organization Foundation.md``. Two
models, and the distinction between them is the entire point of the phase:

.. code-block:: text

    User                    =  global identity
    OrganizationMembership  =  one user's relationship with one academy

``accounts.User.role`` is deliberately *not* reused as the organization role.
``lead``/``sub``/``student``/``parent`` answers "what is this person to the
teaching business", and it already drives booking, pricing, assessment and payout
behaviour. ``OrganizationRole`` answers a different question — "what authority
does this person have inside this tenant" — so the two are allowed to disagree,
and a ``student`` who creates an academy is its ``owner`` while remaining a
student. Nothing in this module reads or writes ``User.role``.

**Domain Architecture & Tenant Boundaries:**
* ``Organization`` and ``OrganizationMembership`` establish the foundational tenant and access model.
* Subsequent domain migrations attached tenant boundaries to domain objects (e.g., ``Track.organization``, ``Availability.organization``, ``StudentEnrollment.organization``, and canonical properties on ``Level``, ``Booking``, ``Cohort``, ``TeacherWaitlist``).
* Membership access (``active_membership()``) is the single source of truth for organization permission and authorization across all domain operations.
* ``accounts.OrganizationTeacherConfiguration`` and ``curriculum.TeacherTrack`` hang off ``OrganizationMembership`` to provide tenant-scoped teacher configuration and eligibility.

Ownership is a *membership*, never a second field on ``Organization``. One source
of truth: the owner is the row whose role is ``owner``, and the database holds
"at most one of those per organization" as a constraint rather than trusting the
code that writes it.

**Membership vs Enrollment (B02):**

    Membership means *what authority a person holds inside this academy*;
    enrollment means *which academic programme a student is placed in here*.

Membership is the tenant-access relation: it decides whether a user may act inside
an academy and as what role (owner, admin, staff, teacher). Enrollment is the
academic-placement relation: it records which student is studying which track at
which level inside an academy. A student who is enrolled is not automatically a
membership-level participant, and a staff member who holds a membership is not
automatically a student. The two answer different questions and neither implies the
other.
"""

from typing import Optional

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from accounts.models import User
from accounts.validators import validate_iana_timezone


class OrganizationRole(models.TextChoices):
    """Authority inside one academy. Not ``accounts.Role`` — see the module docstring.

    Four levels, and the gap between ``admin`` and ``owner`` is the one that
    matters in Phase 1: both manage memberships, but only the owner's row *is*
    the ownership, and no endpoint here can create, move or demote it. Ownership
    transfer is a named later decision.
    """

    OWNER = "owner", "Owner"
    ADMIN = "admin", "Administrator"
    STAFF = "staff", "Staff"
    TEACHER = "teacher", "Teacher"
    PARENT = "parent", "Parent"
    STUDENT = "student", "Student"


class MembershipStatus(models.TextChoices):
    """The whole membership lifecycle. Two states, on purpose.

    ``suspended`` disables tenant access while keeping the row, which is why no
    endpoint deletes a membership. There is deliberately no ``pending`` or
    ``invited``: an invitation needs onboarding, token and delivery decisions that
    the spec assigns to a later phase, and a lifecycle state added now would have
    to be reinterpreted when those decisions are actually made.
    """

    ACTIVE = "active", "Active"
    SUSPENDED = "suspended", "Suspended"


#: Organization roles that may manage the tenant's membership list. Owner and
#: admin do the same job in Phase 1 — the difference between them is what may be
#: done *to* the owner's own row, which ``permissions.OwnerMembershipIsProtected``
#: answers rather than this set. A frozenset rather than a bare comparison so
#: widening it later is one visible edit.
MEMBERSHIP_MANAGER_ROLES = frozenset({OrganizationRole.OWNER, OrganizationRole.ADMIN})


class Organization(models.Model):
    """One independent academy operating on the platform. The tenant itself.

    Nothing points at this model yet except ``OrganizationMembership``. That is
    the phase boundary, not an oversight: making curriculum, scheduling, pricing,
    assessment and payouts organization-scoped is a sequence of later phases, each
    of which has to decide what its own existing uniqueness rules mean per tenant.
    """

    name = models.CharField(
        max_length=120,
        help_text=(
            "Human-readable institution name, e.g. 'Al-Huda Quran Academy'. Not "
            "unique — two academies may legitimately choose similar names."
        ),
    )
    slug = models.SlugField(
        max_length=64,
        unique=True,
        help_text=(
            "Machine-readable identifier, e.g. 'al-huda-quran-academy'. Globally "
            "unique, because the organization is itself the tenant and so has "
            "nothing to be scoped within."
        ),
    )
    timezone = models.CharField(
        max_length=64,
        validators=[validate_iana_timezone],
        help_text=(
            "IANA zone name, e.g. 'Africa/Lagos'. The academy's own zone, "
            "validated by the same rule as User.timezone."
        ),
    )
    is_active = models.BooleanField(
        default=True,
        help_text=(
            "Whether the academy is operating. Disabling an organization is a "
            "later phase's workflow, so nothing reads this yet — access is "
            "decided by active membership alone (see learnings.md)."
        ),
    )
    VIDEO_PROVIDER_CHOICES = [
        ("jitsi", "Jitsi"),
    ]
    video_provider = models.CharField(
        max_length=32,
        choices=VIDEO_PROVIDER_CHOICES,
        default="jitsi",
        help_text="The preferred video provider for this academy."
    )
    paystack_subaccount_code = models.CharField(
        max_length=100,
        null=True,
        blank=True,
        help_text="Paystack subaccount code for routing tuition directly to the academy bank account.",
    )
    paystack_subaccount_usd_code = models.CharField(
        max_length=100,
        null=True,
        blank=True,
        help_text="Paystack subaccount code for routing USD tuition to the academy bank account.",
    )
    currency = models.CharField(
        max_length=3,
        default="USD",
        help_text="Operating currency for tuition and billing (e.g. USD, EUR, GBP, NGN).",
    )
    logo_url = models.TextField(
        blank=True,
        default="",
        db_default="",
        help_text="Academy custom logo or icon URL/data URI.",
    )
    primary_color = models.CharField(
        max_length=16,
        blank=True,
        default="#044b36",
        db_default="#044b36",
        help_text="Academy primary display hex color (e.g. #044b36).",
    )
    accent_color = models.CharField(
        max_length=16,
        blank=True,
        default="",
        db_default="",
        help_text="Optional secondary accent hex color.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def get_paystack_subaccount_code(self, currency: str = "USD") -> Optional[str]:
        """Resolve the appropriate Paystack subaccount code based on transaction currency."""
        curr = (currency or "USD").upper()
        if curr == "USD":
            return self.paystack_subaccount_usd_code or (
                self.paystack_subaccount_code if (self.currency or "").upper() == "USD" else None
            )
        return self.paystack_subaccount_code

    class Meta:
        ordering = ["name", "pk"]

    @property
    def owner_membership(self):
        """The one membership that owns this organization, or None.

        There is no ``Organization.owner`` field to disagree with this, which is
        the point: ownership has a single representation, and this reads it.
        """
        return self.memberships.filter(role=OrganizationRole.OWNER).first()

    def clean(self):
        # CharField's blank check does not see a name made of spaces, and an
        # academy called "   " is not named. Normalizing here rather than in the
        # serializer keeps the rule true for the admin and direct ORM writes too.
        if self.name:
            self.name = self.name.strip()
        if not self.name:
            raise ValidationError(
                {
                    "name": ValidationError(
                        "An organization needs a name.", code="blank"
                    )
                }
            )

    def save(self, *args, **kwargs):
        # The repository convention (ParentLink, TeacherProfile, PricingAgreement,
        # TeacherPayout): validate in save() so the API, the admin and a direct
        # ORM write cannot disagree about what a valid row is.
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class OrganizationMembershipQuerySet(models.QuerySet):
    def active(self):
        """The memberships that grant tenant access. One definition, used everywhere.

        Phase 1's tenant rule is ``organization access == active
        OrganizationMembership`` in an active organization, so every endpoint
        that asks "may this caller reach this academy" comes through here — a
        suspended row or inactive organization is a record, not a key.
        """
        return self.filter(status=MembershipStatus.ACTIVE, organization__is_active=True)


class OrganizationMembership(models.Model):
    """A user's relationship with one academy: what they are allowed to be there.

    One row per user per organization, and the same user may hold rows in several
    organizations with different roles in each. That is why the foreign key runs
    this way round rather than ``User.organization`` — a field on ``User`` would
    hard-code "one user, one academy", which is not a safe assumption to build a
    multi-tenant platform on and would be expensive to undo later.
    """

    organization = models.ForeignKey(
        Organization,
        # Membership is a relationship rather than history: it holds no financial
        # or teaching record of its own in this phase, so it follows its
        # organization out. PROTECT would only be right once tenant-scoped records
        # hang off it, and organization deletion is an explicit later workflow.
        on_delete=models.CASCADE,
        related_name="memberships",
    )
    user = models.ForeignKey(
        User,
        # The same choice ParentLink makes for the same reason: the row describes
        # a relationship between two accounts and means nothing without both.
        on_delete=models.CASCADE,
        related_name="organization_memberships",
    )
    role = models.CharField(
        max_length=16,
        choices=OrganizationRole.choices,
        help_text=(
            "Authority inside this academy. Independent of User.role — a user may "
            "be 'teacher' here and 'student' globally."
        ),
    )
    status = models.CharField(
        max_length=16,
        choices=MembershipStatus.choices,
        default=MembershipStatus.ACTIVE,
        help_text="active grants tenant access; suspended keeps the row and revokes it.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = OrganizationMembershipQuerySet.as_manager()

    class Meta:
        # Creation order within an academy, which puts the owner first: their
        # membership is created in the same transaction as the organization.
        ordering = ["organization_id", "pk"]
        constraints = [
            # One row per user per organization. Phase 1 keeps no membership
            # history — reactivation flips ``status`` back rather than adding a
            # second row — so duplicates are prevented outright rather than
            # tolerated and filtered.
            models.UniqueConstraint(
                fields=["organization", "user"],
                name="unique_organization_membership",
                violation_error_message=(
                    "That user is already a member of this organization. Change "
                    "the existing membership instead of adding a second one."
                ),
            ),
            # "Exactly one initial owner, and no public API creates a second."
            # The serializers refuse to accept ``owner`` as an assignable role and
            # the permission layer refuses to touch the owner's row; this is the
            # backstop that also holds for the admin and a hand-written INSERT.
            # An ownership transfer will need to reckon with this constraint
            # deliberately, which is the intent — a transfer is a business
            # operation, not a role edit.
            models.UniqueConstraint(
                fields=["organization"],
                condition=Q(role=OrganizationRole.OWNER),
                name="unique_owner_per_organization",
                violation_error_message=(
                    "This organization already has an owner. Transferring "
                    "ownership is a separate operation, not a role change."
                ),
            ),
        ]

    @property
    def is_active(self) -> bool:
        return self.status == MembershipStatus.ACTIVE

    @property
    def can_manage_memberships(self) -> bool:
        """Owner and admin only, and only while the membership itself is active."""
        return self.is_active and self.role in MEMBERSHIP_MANAGER_ROLES

    def save(self, *args, **kwargs):
        # full_clean() covers the choice fields and, from Django 4.1, the two
        # constraints above — so a duplicate or a second owner is a
        # ValidationError with a readable message before it is an IntegrityError.
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.user.username} @ {self.organization.slug} ({self.role})"


def active_membership(*, user, organization):
    """The caller's active membership in that organization, or ``None``.

    The one function that answers "is this user inside this tenant". Both the
    permission classes and the views that need the organization object go through
    it, so there is a single place where tenant access is decided — and it reads
    ``user`` and ``organization`` from the server's own request state, never from
    a client-supplied role or organization id.

    Accepts an ``Organization`` or a bare pk, because callers have the URL's id
    rather than the object. Returns ``None`` for an anonymous user, a non-member,
    and a suspended member alike: none of the three has tenant access, and the
    endpoint's answer should not distinguish between them.
    """
    if not getattr(user, "is_authenticated", False):
        return None
    organization_id = getattr(organization, "pk", organization)
    if organization_id is None:
        return None
    return (
        OrganizationMembership.objects.active()
        .filter(
            user=user,
            organization_id=organization_id,
            organization__is_active=True,
        )
        .select_related("organization")
        .first()
    )


def active_enrollment(*, user, organization):
    """The student's active enrollment in that organization, or ``None``.

    The one function that answers "is this student an active participant in
    this academy". Uses ``StudentEnrollment`` — the canonical academic
    participation relation established in B02 — rather than
    ``OrganizationMembership``, which answers a different question (authority).

    Accepts an ``Organization`` or a bare pk, because callers have the URL's id
    rather than the object. Returns ``None`` for an anonymous user, a non-enrolled
    student, and an inactive enrollment alike.
    """
    # Import here to avoid circular reference at module level; StudentEnrollment
    # is defined later in this same file.
    if not getattr(user, "is_authenticated", False):
        return None
    organization_id = getattr(organization, "pk", organization)
    if organization_id is None:
        return None
    return (
        StudentEnrollment.objects.active()
        .filter(
            user=user,
            organization_id=organization_id,
            organization__is_active=True,
        )
        .select_related("organization")
        .first()
    )


class EnrollmentStatus(models.TextChoices):
    """Status of a student's enrollment in an academy."""

    ACTIVE = "active", "Active"
    INACTIVE = "inactive", "Inactive"


class ScheduleAgreementStatus(models.TextChoices):
    """Status of teacher agreement on a student's declared availability schedule."""

    PENDING = "pending", "Pending Teacher Agreement"
    AGREED = "agreed", "Agreed by Teacher"
    ALTERNATIVE_PROPOSED = "alternative_proposed", "Alternative Proposed"


class StudentEnrollmentQuerySet(models.QuerySet):
    def active(self):
        """The enrollments that represent active student participation in an academy.

        One definition, used everywhere. Mirrors ``OrganizationMembershipQuerySet.active()``
        for the enrollment relation: an inactive enrollment is a record, not participation.
        """
        return self.filter(status=EnrollmentStatus.ACTIVE)


class StudentEnrollment(models.Model):
    """A student's academic placement in one academy — *which programme they study here*.

    **Membership means what authority a person holds inside this academy;
    enrollment means which academic programme a student is placed in here.**

    This model answers the academy-specific academic questions:

    .. code-block:: text

        academy          → organization
        student          → user (must have role 'student')
        programme/track  → track (must belong to this organization)
        level/placement  → level (must belong to the enrollment's track)
        teacher          → user (must be teacher member authorized for track)
        status           → active or inactive

    It is deliberately separate from ``OrganizationMembership``, which answers
    the authority question — a staff member who holds a membership is not a
    student, and a student who is enrolled is not automatically an admin. The
    two relations answer different questions and neither implies the other.

    Invariants enforced in ``clean()``:

    * ``user.role == 'student'``
    * ``organization == track.organization`` (when track is set)
    * ``level.track == track`` (when both are set)
    * A level cannot be set without a track
    * Enrollment does not cross academy boundaries
    * Assigned teacher must be active teacher member and authorized for track (via TeacherTrack)
    """

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="student_enrollments",
        help_text="The academy the student is enrolled in.",
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="organization_enrollments",
        help_text="The student user.",
    )

    track = models.ForeignKey(
        "curriculum.Track",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="student_enrollments",
        help_text="The academic track the student is enrolled in.",
    )
    level = models.ForeignKey(
        "curriculum.Level",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="student_enrollments",
        help_text="The student's current level in the track.",
    )
    teacher = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_student_enrollments",
        help_text="The teacher assigned to instruct this student in this academy.",
    )
    status = models.CharField(
        max_length=16,
        choices=EnrollmentStatus.choices,
        default=EnrollmentStatus.ACTIVE,
        help_text="Whether the student is currently active in this academy.",
    )
    schedule_agreement_status = models.CharField(
        max_length=32,
        choices=ScheduleAgreementStatus.choices,
        default=ScheduleAgreementStatus.PENDING,
        help_text="Status of teacher agreement on the student's declared availability schedule.",
    )
    schedule_agreement_notes = models.TextField(
        blank=True,
        default="",
        help_text="Teacher's alternative time proposal notes or agreement comments.",
    )
    schedule_agreed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the allocated teacher agreed to the current student availability schedule.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = StudentEnrollmentQuerySet.as_manager()

    class Meta:
        ordering = ["organization_id", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "user", "track"],
                condition=models.Q(track__isnull=False),
                name="unique_student_enrollment_track",
                violation_error_message=(
                    "This student is already enrolled in this subject/track in this organization."
                ),
            ),
            models.UniqueConstraint(
                fields=["organization", "user"],
                condition=models.Q(track__isnull=True),
                name="unique_student_unallocated_enrollment",
                violation_error_message=(
                    "This student already has an unallocated enrollment in this organization."
                ),
            ),
        ]

    @property
    def is_active(self) -> bool:
        return self.status == EnrollmentStatus.ACTIVE

    def clean(self):
        from accounts.models import Role

        if getattr(self, "track_id", None):
            if self.track.organization_id != self.organization_id:
                raise ValidationError(
                    {
                        "track": ValidationError(
                            "The track belongs to a different organization.",
                            code="track_organization_mismatch",
                        )
                    }
                )
        if getattr(self, "level_id", None):
            if not getattr(self, "track_id", None):
                raise ValidationError(
                    {
                        "level": ValidationError(
                            "Cannot set a level without a track.",
                            code="level_without_track",
                        )
                    }
                )
            if self.level.track_id != self.track_id:
                raise ValidationError(
                    {
                        "level": ValidationError(
                            "The level belongs to a different track.",
                            code="level_track_mismatch",
                        )
                    }
                )
        if self.user_id and self.user.role != Role.STUDENT:
            raise ValidationError(
                {
                    "user": ValidationError(
                        "Only users with the 'student' role can be enrolled.",
                        code="invalid_student_role",
                    )
                }
            )
        if getattr(self, "teacher_id", None):
            from curriculum.models import TeacherTrack

            if not getattr(self.teacher, "is_teacher", False):
                raise ValidationError(
                    {
                        "teacher": ValidationError(
                            "Only users with a teacher role can be assigned as instructors.",
                            code="invalid_teacher_role",
                        )
                    }
                )

            is_active_member = OrganizationMembership.objects.active().filter(
                organization_id=self.organization_id,
                user_id=self.teacher_id,
            ).exists()
            if not is_active_member:
                raise ValidationError(
                    {
                        "teacher": ValidationError(
                            "The assigned teacher does not have an active membership in this academy.",
                            code="teacher_not_in_organization",
                        )
                    }
                )

            if getattr(self, "track_id", None):
                is_eligible = TeacherTrack.objects.filter(
                    membership__user_id=self.teacher_id,
                    membership__organization_id=self.organization_id,
                    track_id=self.track_id,
                    active=True,
                ).exists()
                if not is_eligible:
                    raise ValidationError(
                        {
                            "teacher": ValidationError(
                                f"{self.teacher.username} is not authorized to teach {self.track.name} in this academy.",
                                code="teacher_not_assigned_to_track",
                            )
                        }
                    )

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.user.username} enrolled in {self.organization.slug} ({self.status})"

class InvitationStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    ACCEPTED = "accepted", "Accepted"
    EXPIRED = "expired", "Expired"
    REVOKED = "revoked", "Revoked"


class OrganizationInvitation(models.Model):
    """An invitation to join an academy with a specific role.

    Phase B04's implementation of a real invitation lifecycle. Unlike the
    original behaviour of creating an active membership immediately, this
    model tracks the invitation's state, preventing the invited user from
    gaining access until they explicitly accept.

    It also permits inviting email addresses that do not yet correspond to
    a registered user, and matches them up when they sign up and accept.
    """

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="invitations",
    )
    email = models.EmailField(
        help_text="The email address invited. Used to match the user on acceptance.",
        db_index=True,
    )
    role = models.CharField(
        max_length=16,
        choices=OrganizationRole.choices,
        help_text="The role the user will hold upon acceptance.",
    )
    token_digest = models.CharField(
        max_length=128,
        unique=True,
        help_text="Hashed version of the token sent to the user.",
    )
    status = models.CharField(
        max_length=16,
        choices=InvitationStatus.choices,
        default=InvitationStatus.PENDING,
    )
    expires_at = models.DateTimeField()
    accepted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "email"],
                condition=models.Q(status="pending"),
                name="unique_pending_invitation_per_email",
                violation_error_message="A pending invitation already exists for this email in this academy.",
            )
        ]

    def __str__(self):
        return f"{self.email} -> {self.organization.slug} ({self.status})"

    def is_valid(self) -> bool:
        """Returns True if the invitation is pending and not expired."""
        from django.utils import timezone

        return self.status == InvitationStatus.PENDING and self.expires_at > timezone.now()

    @property
    def email_delivery_status(self) -> str | None:
        """The latest delivery status for this invitation, or None."""
        latest = self.deliveries.order_by("-created_at", "-pk").first()
        return latest.status if latest else None

    @classmethod
    def generate_token_and_digest(cls) -> tuple[str, str]:
        """Generate a random secure token and its SHA-256 digest."""
        import secrets
        import hashlib

        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        return token, digest


class InvitationDelivery(models.Model):
    """Auditable delivery attempt of an invitation through a provider channel."""

    invitation = models.ForeignKey(
        OrganizationInvitation,
        on_delete=models.CASCADE,
        related_name="deliveries",
        help_text="The invitation this delivery attempt was for.",
    )
    channel = models.CharField(
        max_length=32,
        default="email",
        help_text="Channel used for delivery.",
    )
    provider = models.CharField(
        max_length=64,
        help_text="Provider adapter identifier (e.g. 'email_smtp').",
    )
    status = models.CharField(
        max_length=32,
        choices=[
            ("pending", "Pending"),
            ("sent", "Sent"),
            ("delivered", "Delivered"),
            ("failed", "Failed"),
        ],
        default="pending",
        db_index=True,
        help_text="Delivery status outcome.",
    )
    attempt_count = models.PositiveIntegerField(
        default=0,
        help_text="Number of delivery attempts executed.",
    )
    provider_message_id = models.CharField(
        max_length=255,
        blank=True,
        help_text="Identifier returned by the external provider.",
    )
    error_code = models.CharField(
        max_length=64,
        blank=True,
        help_text="Machine-readable error code if failed.",
    )
    error_message = models.TextField(
        blank=True,
        help_text="Human-readable error details if failed.",
    )
    attempted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp of the latest delivery attempt.",
    )
    delivered_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when delivery was confirmed.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return (
            f"Delivery #{self.pk} for invitation #{self.invitation_id} "
            f"via {self.channel} ({self.status})"
        )


class NameChangeRequestStatus(models.TextChoices):
    """Lifecycle of an academy name change request requiring platform creator approval."""

    PENDING = "pending", "Pending"
    APPROVED = "approved", "Approved"
    REJECTED = "rejected", "Rejected"


class OrganizationNameChangeRequest(models.Model):
    """Creator-approved workflow for renaming an academy after registration.

    Academy names are locked after onboarding so subscription billing, Paystack
    references, and creator payment reconciliation cannot be disrupted by
    unilateral renames. An academy owner or admin submits a request; only a
    platform creator/admin may approve or reject it.
    """

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="name_change_requests",
        help_text="The academy requesting a name change.",
    )
    current_name = models.CharField(
        max_length=120,
        help_text="Snapshot of the academy's registered name when the request was submitted.",
    )
    requested_name = models.CharField(
        max_length=120,
        help_text="The new academy name requested by the owner or administrator.",
    )
    reason = models.TextField(
        blank=True,
        default="",
        help_text="Justification provided by the academy for the requested rename.",
    )
    status = models.CharField(
        max_length=16,
        choices=NameChangeRequestStatus.choices,
        default=NameChangeRequestStatus.PENDING,
        db_index=True,
        help_text="Review status: pending, approved, or rejected.",
    )
    requested_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="academy_name_change_requests",
        help_text="Academy owner or admin who submitted the request.",
    )
    reviewed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_academy_name_change_requests",
        help_text="Platform creator/admin who approved or rejected the request.",
    )
    review_notes = models.TextField(
        blank=True,
        default="",
        help_text="Optional decision note from the platform creator.",
    )
    reviewed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when the platform creator reviewed this request.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization"],
                condition=Q(status="pending"),
                name="unique_pending_name_change_request_per_org",
                violation_error_message=(
                    "This academy already has a pending name change request awaiting creator review."
                ),
            )
        ]

    def clean(self):
        if self.requested_name:
            self.requested_name = self.requested_name.strip()
        if not self.requested_name:
            raise ValidationError(
                {"requested_name": ValidationError("Requested academy name cannot be blank.", code="blank")}
            )
        if self.current_name:
            self.current_name = self.current_name.strip()
        elif self.organization_id:
            self.current_name = self.organization.name
        if (
            self.status == NameChangeRequestStatus.PENDING
            and self.current_name
            and self.requested_name.lower() == self.current_name.lower()
        ):
            raise ValidationError(
                {
                    "requested_name": ValidationError(
                        "Requested name must be different from the current academy name.",
                        code="unchanged_name",
                    )
                }
            )

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.current_name} -> {self.requested_name} ({self.status})"

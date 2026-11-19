"""API views for the organization app — the Phase 1 surface, nothing more.

Five endpoints, and what makes them a tenant boundary is that every one of them
answers "which academy" from the *URL plus the caller's own membership*, never
from the request body:

.. code-block:: text

    POST  /api/organizations/                                create a tenant, become its owner
    GET   /api/organizations/mine/                           the caller's own memberships
    GET   /api/organizations/{id}/                           read one academy — members only
    GET   /api/organizations/{id}/memberships/               the tenant's directory — owner/admin
    POST  /api/organizations/{id}/memberships/               add an existing user
    PATCH /api/organizations/{id}/memberships/{member_id}/   suspend, reactivate, re-role

Two mechanisms do the isolating, and both are needed. The permission classes
refuse a caller with no active membership in the organization named by the URL.
The querysets are then scoped to that same organization, so a membership id
belonging to another tenant is a **404** rather than a 403 — a 403 would confirm
the row exists, which is itself a cross-tenant leak.

``OrganizationDetailView`` goes one step further and reaches its object *through*
the caller's membership rather than through ``Organization.objects``. There is no
broad organization queryset in this module for a filter to be forgotten on.

Nothing here writes to ``accounts``, ``curriculum``, ``scheduling``, ``pricing``,
``assessment`` or ``payouts``. Phase 1 adds a tenant layer beside the existing
product; it does not reach into it.
"""

from functools import cached_property

from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import generics, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from .models import (
    InvitationStatus,
    NameChangeRequestStatus,
    OrganizationInvitation,
    OrganizationMembership,
    OrganizationNameChangeRequest,
    OrganizationRole,
    active_membership,
)
from .permissions import (
    CanManageOrganizationMemberships,
    IsOrganizationMember,
    OwnerMembershipIsProtected,
)
from .serializers import (
    MyOrganizationMembershipSerializer,
    OrganizationInvitationAcceptSerializer,
    OrganizationInvitationCreateSerializer,
    OrganizationInvitationPreviewSerializer,
    OrganizationInvitationRegisterResponseSerializer,
    OrganizationInvitationRegisterSerializer,
    OrganizationInvitationSerializer,
    OrganizationMembershipSerializer,
    OrganizationMembershipUpdateSerializer,
    OrganizationNameChangeRequestCreateSerializer,
    OrganizationNameChangeRequestSerializer,
    OrganizationSerializer,
    StudentDetailSerializer,
    StudentEnrollmentCreateSerializer,
    StudentEnrollmentUpdateSerializer,
    StudentListSerializer,
)


class OrganizationScopedMixin:
    """Resolves the URL's organization to the caller's own membership, once.

    The permission classes and the querysets both need the same answer to "is this
    caller inside this tenant, and as what", and asking twice is how the two
    eventually disagree. So it is resolved here, cached for the request, and read
    from ``view.caller_membership`` by everything else.

    ``None`` means no access — non-member, suspended member and anonymous caller
    alike — and the permission layer turns that into a refusal before any handler
    runs. Which is why ``organization`` may assume it is not None: by the time a
    handler executes, the caller has an active membership in this organization.
    """

    #: The URL kwarg naming the organization: ``pk`` on the organization's own
    #: detail route, ``organization_pk`` on the membership routes nested under it.
    organization_url_kwarg = "pk"

    @cached_property
    def caller_membership(self):
        return active_membership(
            user=self.request.user,
            organization=self.kwargs.get(self.organization_url_kwarg),
        )

    @property
    def organization(self):
        """The tenant this request is about, reached through the caller's membership."""
        return self.caller_membership.organization

    @property
    def organization_id(self):
        return self.kwargs[self.organization_url_kwarg]


# --- Organizations -----------------------------------------------------------


class OrganizationCreateView(generics.CreateAPIView):
    """POST /api/organizations/ — any authenticated user may found an academy.

    The creator becomes the organization's single ``owner`` in the same
    transaction, which the serializer guarantees; there is no request in which one
    happens without the other. Their ``accounts`` role is left exactly as it was:
    a student who founds an academy owns it and is still a student.

    No permission class beyond authentication. Who may create a tenant is a
    signup/billing question, and Phase 1 has neither — restricting it now would be
    inventing a product rule the spec explicitly leaves to later phases.
    """

    serializer_class = OrganizationSerializer
    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses={
            201: OpenApiResponse(
                response=OrganizationSerializer,
                description=(
                    "Created, with the caller as its active owner. Read the "
                    "membership back from /api/organizations/mine/."
                ),
            ),
            400: OpenApiResponse(description="Taken slug, bad timezone, or no name."),
            401: OpenApiResponse(description="Not authenticated."),
        }
    )
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)


class MyOrganizationListView(generics.ListAPIView):
    """GET /api/organizations/mine/ — the academies the caller belongs to.

    One entry per active membership, each carrying the organization, the caller's
    role in it and the membership's status — enough for a client to know where the
    user can act and as what. A user in two academies sees two entries.

    Suspended memberships are absent, which is the same rule every other endpoint
    here applies: an active membership is what grants tenant access, and a
    suspended member reading the academy's name and timezone through this listing
    would be the one hole in it. Telling a suspended member *why* they lost access
    is a product decision for the onboarding phase (see learnings.md).
    """

    serializer_class = MyOrganizationMembershipSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        # Scoped to the caller and nothing else. There is no query parameter that
        # could widen this to another user's memberships.
        return (
            OrganizationMembership.objects.active()
            .filter(user=self.request.user, organization__is_active=True)
            .select_related("organization")
        )

    @extend_schema(
        responses={
            200: OpenApiResponse(response=MyOrganizationMembershipSerializer(many=True)),
            401: OpenApiResponse(description="Not authenticated."),
        }
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class OrganizationDetailView(OrganizationScopedMixin, generics.RetrieveUpdateAPIView):
    """GET/PATCH /api/organizations/{id}/ — one academy, for its members only.

    Knowing the id is not access. A non-member and a suspended member both get
    403, and the object is fetched through the caller's own membership rather than
    from ``Organization.objects``, so there is no queryset here that could return a
    tenant the caller does not belong to.

    Every active role may read the academy. Only owner and admin can update
    academy settings such as currency or timezone. Academy ``name`` and ``slug``
    are locked after registration and require platform creator approval via
    ``/api/organizations/{organization_pk}/name-change-requests/``.
    """

    serializer_class = OrganizationSerializer
    permission_classes = [IsAuthenticated, IsOrganizationMember]

    def get_object(self):
        return self.organization

    @staticmethod
    def _is_platform_creator(user) -> bool:
        return bool(
            getattr(user, "is_superuser", False)
            or getattr(user, "is_staff", False)
            or getattr(user, "is_platform_admin", False)
        )

    def _enforce_protected_identity_fields(self, request):
        if self._is_platform_creator(request.user):
            return
        if not hasattr(request, "data") or not isinstance(request.data, dict):
            return
        org = self.organization
        if "name" in request.data:
            raw_name = request.data.get("name")
            submitted_name = raw_name.strip() if isinstance(raw_name, str) else raw_name
            if submitted_name != org.name:
                raise PermissionDenied(
                    "Academy name cannot be changed directly. Submit a name change "
                    "request for platform creator approval."
                )
        if "slug" in request.data:
            raw_slug = request.data.get("slug")
            submitted_slug = raw_slug.strip() if isinstance(raw_slug, str) else raw_slug
            if submitted_slug != org.slug:
                raise PermissionDenied(
                    "Academy subdomain slug cannot be changed without platform creator approval."
                )

    def check_permissions(self, request):
        super().check_permissions(request)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            if not self.caller_membership or self.caller_membership.role not in (
                OrganizationRole.OWNER,
                OrganizationRole.ADMIN,
            ):
                raise PermissionDenied(
                    "Only an organization owner or administrator can edit organization settings."
                )

    @extend_schema(
        responses={
            200: OpenApiResponse(response=OrganizationSerializer),
            401: OpenApiResponse(description="Not authenticated."),
            403: OpenApiResponse(description="Not an active member of this organization."),
        }
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        request=OrganizationSerializer,
        responses={
            200: OpenApiResponse(response=OrganizationSerializer),
            400: OpenApiResponse(description="Invalid organization data."),
            401: OpenApiResponse(description="Not authenticated."),
            403: OpenApiResponse(
                description=(
                    "Only owner or admin can edit organization settings, and academy "
                    "name/slug changes require platform creator approval."
                )
            ),
        },
    )
    def put(self, request, *args, **kwargs):
        self._enforce_protected_identity_fields(request)
        previous_name = self.organization.name
        updated_fields = sorted(request.data.keys()) if isinstance(request.data, dict) else []
        response = super().put(request, *args, **kwargs)
        self._record_settings_update(request, updated_fields, previous_name)
        return response

    @extend_schema(
        request=OrganizationSerializer,
        responses={
            200: OpenApiResponse(response=OrganizationSerializer),
            400: OpenApiResponse(description="Invalid organization data."),
            401: OpenApiResponse(description="Not authenticated."),
            403: OpenApiResponse(
                description=(
                    "Only owner or admin can edit organization settings, and academy "
                    "name/slug changes require platform creator approval."
                )
            ),
        },
    )
    def patch(self, request, *args, **kwargs):
        self._enforce_protected_identity_fields(request)
        previous_name = self.organization.name
        updated_fields = sorted(request.data.keys()) if isinstance(request.data, dict) else []
        response = super().patch(request, *args, **kwargs)
        self._record_settings_update(request, updated_fields, previous_name)
        return response

    def _record_settings_update(self, request, updated_fields, previous_name):
        from audit_logs.models import AuditAction
        from audit_logs.services import record_event

        self.organization.refresh_from_db()
        if self.organization.name != previous_name:
            record_event(
                organization=self.organization,
                actor=request.user,
                action=AuditAction.ORGANIZATION_NAME_CHANGED,
                target=self.organization,
                metadata={
                    "previous_name": previous_name,
                    "new_name": self.organization.name,
                    "updated_fields": updated_fields,
                },
            )
        else:
            record_event(
                organization=self.organization,
                actor=request.user,
                action=AuditAction.ORGANIZATION_SETTINGS_UPDATED,
                target=self.organization,
                metadata={"updated_fields": updated_fields},
            )


class OrganizationNameChangeRequestListCreateView(
    OrganizationScopedMixin, generics.ListCreateAPIView
):
    """GET/POST /api/organizations/{organization_pk}/name-change-requests/

    Academy owners and administrators view past requests or submit a new academy
    name change request for platform creator approval.
    """

    permission_classes = [IsAuthenticated, CanManageOrganizationMemberships]
    organization_url_kwarg = "organization_pk"

    def get_queryset(self):
        return (
            OrganizationNameChangeRequest.objects.filter(
                organization_id=self.organization_id
            )
            .select_related("requested_by", "reviewed_by", "organization")
            .order_by("-created_at", "-pk")
        )

    def get_serializer_class(self):
        if self.request.method == "POST":
            return OrganizationNameChangeRequestCreateSerializer
        return OrganizationNameChangeRequestSerializer

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["organization"] = self.organization
        return context

    @extend_schema(
        responses={
            200: OrganizationNameChangeRequestSerializer(many=True),
            401: OpenApiResponse(description="Not authenticated."),
            403: OpenApiResponse(description="Not an owner or administrator here."),
        }
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        request=OrganizationNameChangeRequestCreateSerializer,
        responses={
            201: OrganizationNameChangeRequestSerializer,
            400: OpenApiResponse(
                description="Invalid request data or a pending request already exists."
            ),
            401: OpenApiResponse(description="Not authenticated."),
            403: OpenApiResponse(description="Not an owner or administrator here."),
        },
    )
    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        name_request = serializer.save()

        from audit_logs.models import AuditAction
        from audit_logs.services import record_event

        record_event(
            organization=self.organization,
            actor=request.user,
            action=AuditAction.ORGANIZATION_NAME_CHANGE_REQUESTED,
            target=name_request,
            metadata={
                "current_name": name_request.current_name,
                "requested_name": name_request.requested_name,
                "reason": name_request.reason,
            },
        )

        body = OrganizationNameChangeRequestSerializer(
            name_request, context=self.get_serializer_context()
        ).data
        return Response(body, status=status.HTTP_201_CREATED)


# --- Memberships -------------------------------------------------------------


class OrganizationMembershipListView(
    OrganizationScopedMixin, generics.ListAPIView
):
    """/api/organizations/{id}/memberships/ — the tenant's directory, owner/admin only.

    GET lists the organization's memberships. Staff and teacher members are refused
    this: an ordinary member does not receive the academy's member directory in
    Phase 1.
    """

    permission_classes = [IsAuthenticated, CanManageOrganizationMemberships]
    organization_url_kwarg = "organization_pk"
    serializer_class = OrganizationMembershipSerializer

    def get_queryset(self):
        return OrganizationMembership.objects.filter(
            organization_id=self.organization_id
        ).select_related("user", "organization")

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["organization"] = self.organization
        return context

    @extend_schema(
        responses={
            200: OpenApiResponse(response=OrganizationMembershipSerializer(many=True)),
            401: OpenApiResponse(description="Not authenticated."),
            403: OpenApiResponse(description="Not an owner or administrator here."),
        }
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class OrganizationMembershipDetailView(OrganizationScopedMixin, generics.UpdateAPIView):
    """PATCH /api/organizations/{id}/memberships/{member_id}/ — suspend, reactivate, re-role.

    The three membership-management operations the phase spec gives owner and
    admin, behind one partial update: ``status`` suspends or reactivates,
    ``role`` moves a member between ``admin``, ``staff`` and ``teacher``. The row
    is never deleted — a suspended membership is a record that someone was here.

    Two things this endpoint refuses. The owner's membership, to anyone including
    the owner, because demoting or suspending it is an ownership transfer rather
    than a role edit. And a membership belonging to another organization, which is
    a 404 from the queryset: the URL's tenant is the only one whose rows are
    visible here.

    PUT is not offered. A whole-object replace would have to accept
    ``organization`` and ``user``, and neither is editable — a membership pointing
    at a different tenant or a different person is a different membership.
    """

    serializer_class = OrganizationMembershipUpdateSerializer
    permission_classes = [
        IsAuthenticated,
        CanManageOrganizationMemberships,
        OwnerMembershipIsProtected,
    ]
    organization_url_kwarg = "organization_pk"
    http_method_names = ["patch", "head", "options"]

    def get_queryset(self):
        return OrganizationMembership.objects.filter(
            organization_id=self.organization_id
        ).select_related("user", "organization")

    @extend_schema(
        request=OrganizationMembershipUpdateSerializer,
        responses={
            200: OpenApiResponse(response=OrganizationMembershipSerializer),
            400: OpenApiResponse(
                description="Nothing to change, or a role that is not assignable."
            ),
            401: OpenApiResponse(description="Not authenticated."),
            403: OpenApiResponse(
                description=(
                    "Not an owner or administrator here, or the target is the "
                    "organization's owner."
                )
            ),
            404: OpenApiResponse(
                description="No such membership in this organization."
            ),
        },
    )
    def patch(self, request, *args, **kwargs):
        membership = self.get_object()
        old_role = membership.role
        old_status = membership.status
        
        serializer = self.get_serializer(membership, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        membership = serializer.save()
        
        from audit_logs.models import AuditAction
        from audit_logs.services import record_event

        if old_role != membership.role:
            record_event(
                organization=self.organization,
                actor=request.user,
                action=AuditAction.MEMBERSHIP_ROLE_CHANGED,
                target=membership,
                metadata={"old_role": old_role, "new_role": membership.role},
            )
        if old_status != membership.status:
            status_action = (
                AuditAction.MEMBERSHIP_SUSPENDED
                if membership.status == "suspended"
                else AuditAction.MEMBERSHIP_REACTIVATED
            )
            record_event(
                organization=self.organization,
                actor=request.user,
                action=status_action,
                target=membership,
                metadata={"old_status": old_status, "new_status": membership.status},
            )
        
        body = OrganizationMembershipSerializer(
            membership, context=self.get_serializer_context()
        ).data
        return Response(body, status=status.HTTP_200_OK)


# --- Students ----------------------------------------------------------------


class StudentEnrollmentListCreateView(OrganizationScopedMixin, generics.ListCreateAPIView):
    """/api/organizations/<organization_pk>/students/ — the tenant's students.

    GET lists the organization's students; POST attaches an existing student.
    """

    permission_classes = [IsAuthenticated, CanManageOrganizationMemberships]
    organization_url_kwarg = "organization_pk"

    def get_queryset(self):
        from django.db.models import Q
        from .models import StudentEnrollment

        queryset = StudentEnrollment.objects.filter(
            organization_id=self.organization_id
        ).select_related("user", "organization", "track", "level", "teacher")

        search = self.request.query_params.get("search")
        if search:
            queryset = queryset.filter(
                Q(user__username__icontains=search)
                | Q(user__email__icontains=search)
                | Q(user__first_name__icontains=search)
                | Q(user__last_name__icontains=search)
            )

        status_filter = self.request.query_params.get("status")
        if status_filter:
            queryset = queryset.filter(status=status_filter)

        teacher_filter = self.request.query_params.get("teacher_id")
        if teacher_filter:
            try:
                queryset = queryset.filter(teacher_id=int(teacher_filter))
            except (ValueError, TypeError):
                from rest_framework.exceptions import ValidationError

                raise ValidationError({"teacher_id": ["Must be a valid integer."]})

        return queryset

    def get_serializer_class(self):
        from .serializers import StudentListSerializer, StudentEnrollmentCreateSerializer

        if self.request.method == "POST":
            return StudentEnrollmentCreateSerializer
        return StudentListSerializer

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["organization"] = self.organization
        return context

    @extend_schema(
        responses={
            200: StudentListSerializer(many=True),
            401: OpenApiResponse(description="Not authenticated."),
            403: OpenApiResponse(description="Not an owner or administrator here."),
        }
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        request=StudentEnrollmentCreateSerializer,
        responses={
            201: StudentListSerializer,
            400: OpenApiResponse(description="Unknown user, not a student, or already enrolled"),
            401: OpenApiResponse(description="Not authenticated."),
            403: OpenApiResponse(description="Not an owner or administrator here."),
        }
    )
    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        enrollment = serializer.save()

        from audit_logs.models import AuditAction
        from audit_logs.services import record_event

        record_event(
            organization=self.organization,
            actor=request.user,
            action=AuditAction.ENROLLMENT_CREATED,
            target=enrollment,
            metadata={"student_id": enrollment.user_id, "track_id": enrollment.track_id},
        )

        from .serializers import StudentListSerializer

        body = StudentListSerializer(
            enrollment, context=self.get_serializer_context()
        ).data
        return Response(body, status=status.HTTP_201_CREATED)


class MyStudentEnrollmentListView(OrganizationScopedMixin, generics.ListAPIView):
    """GET /api/organizations/<organization_pk>/students/mine/ — role-specific student list.

    - Teachers/Lead teachers read students assigned to them via Booking or Enrollment in this academy.
    - Parents read their linked children enrolled in this academy.
    - Owners/Admins read all enrolled students in this academy.
    - Students read their own enrollments in this academy.
    """

    permission_classes = [IsAuthenticated, IsOrganizationMember]
    organization_url_kwarg = "organization_pk"

    def get_serializer_class(self):
        from .serializers import StudentListSerializer

        return StudentListSerializer

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["organization"] = self.organization
        return context

    def get_queryset(self):
        from .models import StudentEnrollment, OrganizationRole
        from .permissions import is_owner_or_admin, is_teacher
        from accounts.models import ParentLink, Role
        from scheduling.models import Booking

        user = self.request.user
        membership = self.caller_membership
        if not membership:
            return StudentEnrollment.objects.none()

        base_qs = (
            StudentEnrollment.objects.filter(organization_id=self.organization_id)
            .select_related("user", "organization", "track", "level", "teacher")
            .order_by("-created_at")
        )

        track_id = self.request.query_params.get("track_id")
        if track_id:
            try:
                base_qs = base_qs.filter(track_id=int(track_id))
            except (ValueError, TypeError):
                from rest_framework.exceptions import ValidationError

                raise ValidationError({"track_id": ["Must be a valid integer."]})

        if is_owner_or_admin(self, user):
            return base_qs

        if is_teacher(self, user):
            from django.db.models import Exists, OuterRef, Q

            booking_exists = Booking.objects.filter(
                level__track__organization_id=self.organization_id,
                teacher=user,
                student_id=OuterRef("user_id"),
            ).filter(
                Q(level__track_id=OuterRef("track_id")) | Q(level__track__isnull=True)
            )

            booking_student_ids = Booking.objects.filter(
                level__track__organization_id=self.organization_id,
                teacher=user,
            ).values_list("student_id", flat=True)

            return base_qs.filter(
                Q(teacher=user)
                | Exists(booking_exists)
                | Q(track__isnull=True, user_id__in=booking_student_ids)
            )

        if membership.role == OrganizationRole.PARENT or getattr(user, "role", None) == Role.PARENT:
            from accounts.tenancy import children_in_organization

            child_ids = children_in_organization(
                parent=user, organization=self.organization
            ).values("id")
            return base_qs.filter(user_id__in=child_ids)

        if membership.role == OrganizationRole.STUDENT or getattr(user, "role", None) == Role.STUDENT:
            return base_qs.filter(user=user)

        raise PermissionDenied("You do not have permission to view this student list.")

    @extend_schema(
        responses={
            200: OpenApiResponse(description="Assigned or linked students list."),
            401: OpenApiResponse(description="Not authenticated."),
            403: OpenApiResponse(description="Permission denied for this role."),
        }
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class StudentEnrollmentDetailView(OrganizationScopedMixin, generics.RetrieveUpdateAPIView):
    """/api/organizations/<organization_pk>/students/<id>/ — one student enrollment.

    GET retrieves the student's enrollment record.
    PATCH updates the enrollment status.
    """

    permission_classes = [IsAuthenticated, CanManageOrganizationMemberships]
    organization_url_kwarg = "organization_pk"
    http_method_names = ["get", "patch", "head", "options"]

    def get_queryset(self):
        from .models import StudentEnrollment

        return StudentEnrollment.objects.filter(
            organization_id=self.organization_id
        ).select_related("user", "organization", "track", "level", "teacher")

    def get_serializer_class(self):
        from .serializers import StudentDetailSerializer, StudentEnrollmentUpdateSerializer

        if self.request.method == "PATCH":
            return StudentEnrollmentUpdateSerializer
        return StudentDetailSerializer

    @extend_schema(
        responses={
            200: StudentDetailSerializer,
            401: OpenApiResponse(description="Not authenticated."),
            403: OpenApiResponse(description="Not an owner or administrator here."),
            404: OpenApiResponse(description="No such student in this organization."),
        }
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        request=StudentEnrollmentUpdateSerializer,
        responses={
            200: StudentDetailSerializer,
            400: OpenApiResponse(description="Nothing to change or invalid status"),
            401: OpenApiResponse(description="Not authenticated."),
            403: OpenApiResponse(description="Not an owner or administrator here."),
            404: OpenApiResponse(description="No such student in this organization."),
        }
    )
    def patch(self, request, *args, **kwargs):
        enrollment = self.get_object()
        old_status = enrollment.status
        serializer = self.get_serializer(enrollment, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        enrollment = serializer.save()

        from audit_logs.models import AuditAction
        from audit_logs.services import record_event
        from .models import EnrollmentStatus

        action = (
            AuditAction.ENROLLMENT_WITHDRAWN
            if old_status != enrollment.status and enrollment.status == EnrollmentStatus.INACTIVE
            else AuditAction.ENROLLMENT_UPDATED
        )
        record_event(
            organization=self.organization,
            actor=request.user,
            action=action,
            target=enrollment,
            metadata={"student_id": enrollment.user_id, "status": enrollment.status},
        )

        from .serializers import StudentDetailSerializer

        body = StudentDetailSerializer(
            enrollment, context=self.get_serializer_context()
        ).data
        return Response(body, status=status.HTTP_200_OK)


class OrganizationInvitationListCreateView(OrganizationScopedMixin, generics.ListCreateAPIView):
    """/api/organizations/{id}/invitations/"""
    permission_classes = [IsAuthenticated, CanManageOrganizationMemberships]
    organization_url_kwarg = "organization_pk"

    def get_queryset(self):
        return OrganizationInvitation.objects.filter(
            organization_id=self.organization_id
        ).order_by("-created_at")

    def get_serializer_class(self):
        if self.request.method == "POST":
            return OrganizationInvitationCreateSerializer
        return OrganizationInvitationSerializer

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["organization"] = self.organization
        return context

    def perform_create(self, serializer):
        invitation = serializer.save()
        raw_token = getattr(invitation, "raw_token", "")
        from notifications.services import send_invitation_email
        send_invitation_email(invitation, raw_token)

        from audit_logs.models import AuditAction
        from audit_logs.services import record_event
        record_event(
            organization=self.organization,
            actor=self.request.user,
            action=AuditAction.INVITATION_CREATED,
            target=invitation,
            metadata={
                "email": invitation.email,
                "role": invitation.role,
            },
        )
        if invitation.email_delivery_status == "failed":
            record_event(
                organization=self.organization,
                actor=self.request.user,
                action=AuditAction.INVITATION_EMAIL_FAILED,
                target=invitation,
                metadata={
                    "email": invitation.email,
                    "role": invitation.role,
                },
            )
        return invitation

    @extend_schema(
        responses={
            200: OrganizationInvitationSerializer(many=True),
            401: OpenApiResponse(description="Not authenticated."),
            403: OpenApiResponse(description="Not an owner or administrator here."),
        }
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        request=OrganizationInvitationCreateSerializer,
        responses={
            201: OrganizationInvitationSerializer,
            400: OpenApiResponse(description="Invalid invitation data."),
            401: OpenApiResponse(description="Not authenticated."),
            403: OpenApiResponse(description="Not an owner or administrator here."),
        }
    )
    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        invitation = self.perform_create(serializer)

        data = OrganizationInvitationSerializer(invitation).data
        return Response(data, status=status.HTTP_201_CREATED)


class OrganizationInvitationPreviewView(generics.GenericAPIView):
    """GET /api/organizations/{organization_pk}/invitations/preview/?token=<token>
    Safe public preview of an invitation before authentication/acceptance.
    """
    permission_classes = [AllowAny]
    serializer_class = OrganizationInvitationPreviewSerializer
    throttle_scope = "auth_invitation"

    @extend_schema(
        responses={
            200: OpenApiResponse(response=OrganizationInvitationPreviewSerializer),
            400: OpenApiResponse(description="Missing token query parameter."),
            404: OpenApiResponse(description="Invitation not found."),
        }
    )
    def get(self, request, *args, **kwargs):
        token = request.query_params.get("token")
        if not token:
            return Response(
                {"token": "Token query parameter is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        import hashlib
        digest = hashlib.sha256(token.encode()).hexdigest()

        invitation = (
            OrganizationInvitation.objects.filter(
                organization_id=self.kwargs["organization_pk"],
                organization__is_active=True,
                token_digest=digest,
            )
            .select_related("organization")
            .first()
        )

        if not invitation:
            return Response(
                {"detail": "Invitation not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        data = OrganizationInvitationPreviewSerializer(invitation).data
        if invitation.status == InvitationStatus.PENDING and not invitation.is_valid():
            data["status"] = InvitationStatus.EXPIRED
        return Response(data, status=status.HTTP_200_OK)


class OrganizationInvitationResendView(OrganizationScopedMixin, generics.GenericAPIView):
    """POST /api/organizations/{organization_pk}/invitations/{pk}/resend/
    Resends an invitation with a fresh token and resets expiry.
    """
    permission_classes = [IsAuthenticated, CanManageOrganizationMemberships]
    organization_url_kwarg = "organization_pk"
    serializer_class = OrganizationInvitationSerializer

    @extend_schema(
        request=None,
        responses={
            200: OpenApiResponse(response=OrganizationInvitationSerializer),
            400: OpenApiResponse(description="Invitation cannot be resent (accepted or revoked)."),
            404: OpenApiResponse(description="Invitation not found in this organization."),
        }
    )
    def post(self, request, *args, **kwargs):
        import datetime
        from django.utils import timezone
        from django.shortcuts import get_object_or_404
        from notifications.services import send_invitation_email
        from audit_logs.models import AuditAction
        from audit_logs.services import record_event

        invitation = get_object_or_404(
            OrganizationInvitation,
            pk=kwargs["pk"],
            organization_id=self.organization_id,
        )

        if invitation.status not in (InvitationStatus.PENDING, InvitationStatus.EXPIRED):
            return Response(
                {"detail": f"Cannot resend an invitation that is {invitation.status}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        token, digest = OrganizationInvitation.generate_token_and_digest()
        invitation.token_digest = digest
        invitation.expires_at = timezone.now() + datetime.timedelta(days=7)
        invitation.status = InvitationStatus.PENDING
        invitation.save(update_fields=["token_digest", "expires_at", "status"])
        invitation.raw_token = token

        send_invitation_email(invitation, token)

        record_event(
            organization=self.organization,
            actor=request.user,
            action=AuditAction.INVITATION_RESENT,
            target=invitation,
            metadata={
                "email": invitation.email,
                "role": invitation.role,
            },
        )
        if invitation.email_delivery_status == "failed":
            record_event(
                organization=self.organization,
                actor=request.user,
                action=AuditAction.INVITATION_EMAIL_FAILED,
                target=invitation,
                metadata={
                    "email": invitation.email,
                    "role": invitation.role,
                },
            )

        data = OrganizationInvitationSerializer(invitation).data
        return Response(data, status=status.HTTP_200_OK)


class OrganizationInvitationRevokeView(OrganizationScopedMixin, generics.GenericAPIView):
    """POST /api/organizations/{organization_pk}/invitations/{pk}/revoke/
    Explicitly revokes a pending invitation.
    """
    permission_classes = [IsAuthenticated, CanManageOrganizationMemberships]
    organization_url_kwarg = "organization_pk"
    serializer_class = OrganizationInvitationSerializer

    @extend_schema(
        request=None,
        responses={
            200: OpenApiResponse(response=OrganizationInvitationSerializer),
            400: OpenApiResponse(description="Only pending invitations can be revoked."),
            404: OpenApiResponse(description="Invitation not found in this organization."),
        }
    )
    def post(self, request, *args, **kwargs):
        from django.shortcuts import get_object_or_404
        from audit_logs.models import AuditAction
        from audit_logs.services import record_event

        invitation = get_object_or_404(
            OrganizationInvitation,
            pk=kwargs["pk"],
            organization_id=self.organization_id,
        )

        if invitation.status != InvitationStatus.PENDING:
            return Response(
                {"detail": "Only pending invitations can be revoked."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        invitation.status = InvitationStatus.REVOKED
        invitation.save(update_fields=["status"])

        record_event(
            organization=self.organization,
            actor=request.user,
            action=AuditAction.INVITATION_REVOKED,
            target=invitation,
            metadata={
                "email": invitation.email,
                "role": invitation.role,
            },
        )

        data = OrganizationInvitationSerializer(invitation).data
        return Response(data, status=status.HTTP_200_OK)


class OrganizationInvitationAcceptView(generics.GenericAPIView):
    """POST /api/organizations/{id}/invitations/accept/"""
    permission_classes = [IsAuthenticated]
    serializer_class = OrganizationInvitationAcceptSerializer
    throttle_scope = "auth_invitation"
    
    def get_organization(self):
        from django.shortcuts import get_object_or_404
        from .models import Organization
        return get_object_or_404(Organization, pk=self.kwargs["organization_pk"], is_active=True)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["organization"] = self.get_organization()
        return context

    @extend_schema(
        request=OrganizationInvitationAcceptSerializer,
        responses={200: OpenApiResponse(response=OrganizationMembershipSerializer)},
    )
    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        membership = serializer.save()
        
        # Return the resulting membership
        data = OrganizationMembershipSerializer(membership).data
        return Response(data, status=status.HTTP_200_OK)


class OrganizationInvitationRegisterView(generics.GenericAPIView):
    """POST /api/organizations/{organization_pk}/invitations/register/"""

    permission_classes = [AllowAny]
    serializer_class = OrganizationInvitationRegisterSerializer
    throttle_scope = "auth_invitation"

    def get_organization(self):
        from django.shortcuts import get_object_or_404
        from .models import Organization

        return get_object_or_404(Organization, pk=self.kwargs["organization_pk"], is_active=True)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["organization"] = self.get_organization()
        return context

    @extend_schema(
        request=OrganizationInvitationRegisterSerializer,
        responses={
            201: OpenApiResponse(
                response=OrganizationInvitationRegisterResponseSerializer,
                description="Account created and invitation accepted.",
            ),
            400: OpenApiResponse(
                description="Validation error (e.g. invalid token, expired invitation, account already exists, weak password, invalid timezone).",
            ),
            404: OpenApiResponse(description="Organization not found."),
        },
    )
    def post(self, request, *args, **kwargs):
        from accounts.serializers import UserSerializer

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = serializer.save()

        context = self.get_serializer_context()
        data = {
            "key": result["key"],
            "user": UserSerializer(result["user"], context=context).data,
            "membership": OrganizationMembershipSerializer(
                result["membership"], context=context
            ).data,
            "detail": result["detail"],
        }
        return Response(data, status=status.HTTP_201_CREATED)


class OrganizationBrandingView(generics.GenericAPIView):
    """GET/POST/DELETE /api/organizations/{id}/branding/ — persist academy branding in PostgreSQL."""

    permission_classes = [IsAuthenticated]
    serializer_class = OrganizationSerializer

    def _get_organization_for_member(self, request):
        from django.shortcuts import get_object_or_404
        from .models import Organization

        if getattr(request.user, "is_superuser", False):
            return get_object_or_404(Organization, pk=self.kwargs["pk"], is_active=True)
        membership = active_membership(user=request.user, organization=self.kwargs["pk"])
        if not membership:
            raise PermissionDenied("Not an active member of this organization.")
        return membership.organization

    def _get_organization_for_manager(self, request):
        from django.shortcuts import get_object_or_404
        from .models import Organization

        if getattr(request.user, "is_superuser", False):
            return get_object_or_404(Organization, pk=self.kwargs["pk"], is_active=True)
        membership = active_membership(user=request.user, organization=self.kwargs["pk"])
        if not membership or membership.role not in (OrganizationRole.OWNER, OrganizationRole.ADMIN):
            raise PermissionDenied("Only an organization owner or administrator can modify academy branding.")
        return membership.organization

    def _serialize_branding(self, org):
        has_custom = bool(
            org.logo_url
            or (org.primary_color and org.primary_color.lower() != "#044b36")
            or org.accent_color
        )
        if not has_custom:
            return None
        return {
            "academyId": org.id,
            "academyName": org.name,
            "logoUrl": org.logo_url or None,
            "primaryColor": org.primary_color or "#044b36",
            "accentColor": org.accent_color or None,
            "updatedAt": org.updated_at.isoformat(),
        }

    def get(self, request, *args, **kwargs):
        org = self._get_organization_for_member(request)
        return Response({"branding": self._serialize_branding(org)}, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        org = self._get_organization_for_manager(request)

        logo_url = request.data.get("logoUrl") if "logoUrl" in request.data else request.data.get("logo_url", org.logo_url)
        primary_color = (
            request.data.get("primaryColor")
            if "primaryColor" in request.data
            else request.data.get("primary_color", org.primary_color)
        )
        accent_color = (
            request.data.get("accentColor")
            if "accentColor" in request.data
            else request.data.get("accent_color", org.accent_color)
        )

        for field_name, field_val in (
            ("logoUrl", logo_url),
            ("primaryColor", primary_color),
            ("accentColor", accent_color),
        ):
            if field_val is not None and not isinstance(field_val, str):
                return Response(
                    {field_name: ["Must be a string or null."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        serializer = OrganizationSerializer(
            org,
            data={
                "logo_url": logo_url or "",
                "primary_color": primary_color or "#044b36",
                "accent_color": accent_color or "",
            },
            partial=True,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        org = serializer.save()

        from audit_logs.models import AuditAction
        from audit_logs.services import record_event

        record_event(
            organization=org,
            actor=request.user,
            action=AuditAction.ORGANIZATION_SETTINGS_UPDATED,
            target=org,
            metadata={"updated_fields": ["branding"]},
        )

        return Response(
            {
                "success": True,
                "branding": {
                    "academyId": org.id,
                    "academyName": org.name,
                    "logoUrl": org.logo_url or None,
                    "primaryColor": org.primary_color or "#044b36",
                    "accentColor": org.accent_color or None,
                    "updatedAt": org.updated_at.isoformat(),
                },
            },
            status=status.HTTP_200_OK,
        )

    def delete(self, request, *args, **kwargs):
        org = self._get_organization_for_manager(request)
        org.logo_url = ""
        org.primary_color = "#044b36"
        org.accent_color = ""
        org.save(update_fields=["logo_url", "primary_color", "accent_color", "updated_at"])

        from audit_logs.models import AuditAction
        from audit_logs.services import record_event

        record_event(
            organization=org,
            actor=request.user,
            action=AuditAction.ORGANIZATION_SETTINGS_UPDATED,
            target=org,
            metadata={"updated_fields": ["branding"], "reset": True},
        )

        return Response({"success": True, "branding": None}, status=status.HTTP_200_OK)



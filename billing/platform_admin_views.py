"""Views for Platform Creator / Super Admin Command Center."""

import logging
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from typing import Any, Dict, List, Set, Tuple

from django.conf import settings
from django.core.mail import send_mail
from django.db import connection, transaction
from django.db.models import Case, Count, IntegerField, Max, Q, Sum, Value, When
from django.shortcuts import get_object_or_404
from django.utils import timezone as dj_timezone
from django.utils.html import escape, strip_tags
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import permissions, status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from accounts.models import Role, User
from audit_logs.models import AuditAction, AuditLog
from organizations.models import (
    InvitationDelivery,
    InvitationStatus,
    MembershipStatus,
    NameChangeRequestStatus,
    Organization,
    OrganizationInvitation,
    OrganizationMembership,
    OrganizationNameChangeRequest,
    OrganizationRole,
    StudentEnrollment,
)
from scheduling.models import Booking
from .constants import SUBSCRIPTION_TIERS
from .models import (
    BillingWebhookEvent,
    PlatformAnnouncement,
    PlatformSubscription,
    SubscriberOnboardingDispatch,
    SubscriptionStatus,
    SubscriptionTier,
)
from .platform_admin_serializers import (
    GuideVideoSerializer,
    OnboardingEmailSendSerializer,
    PlatformAcademyDetailSerializer,
    PlatformActivitySerializer,
    PlatformAnnouncementSerializer,
    PlatformContactInquirySerializer,
    PlatformMoneyResponseSerializer,
    PlatformNameChangeRequestReviewSerializer,
    PlatformNameChangeRequestSerializer,
    PlatformOverviewSerializer,
    PlatformSystemLogsResponseSerializer,
    PlatformUsersResponseSerializer,
    SubscriberDetailSerializer,
    SubscriberOnboardingDispatchSerializer,
    SubscriberSubscriptionManageSerializer,
    PlatformVideoConfigSerializer,
)

logger = logging.getLogger(__name__)


class IsPlatformAdmin(permissions.BasePermission):
    """Strict permission: only global superuser, staff, or platform admin may access."""

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        return bool(
            user.is_superuser
            or user.is_staff
            or getattr(user, "is_platform_admin", False)
        )


class ContactInquiryRateThrottle(SimpleRateThrottle):
    """Limit public contact form submissions per client IP to prevent mail spam."""

    scope = "contact_inquiry"

    def get_rate(self):
        return "5/min"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


DEFAULT_GUIDE_VIDEOS: List[Dict[str, Any]] = [
    {
        "id": "video-1",
        "title": "Academy Setup & Custom Branding",
        "description": "Configure your Quran academy name, custom logo icon, timezone, and student tuition billing currency.",
        "duration": "4:15",
        "url": "https://iqralms.com/guides/setup-academy",
        "category": "Setup",
        "order": 1,
    },
    {
        "id": "video-2",
        "title": "Curriculum Architecture, Tracks & Progressive Levels",
        "description": "Establish progressive tracks (Hifz, Tajweed, Noorani Qaidah), age gates, and audio placement audition workflows.",
        "duration": "5:30",
        "url": "https://iqralms.com/guides/curriculum-levels",
        "category": "Curriculum",
        "order": 2,
    },
    {
        "id": "video-3",
        "title": "Faculty Recruitment, Compensation & Bulk Bank Payouts",
        "description": "Authorize instructors to teach specific tracks, define hourly/per-class compensation rates, generate bank payout CSVs, and manage teacher receipts.",
        "duration": "6:45",
        "url": "https://iqralms.com/guides/faculty-payouts",
        "category": "Faculty",
        "order": 3,
    },
    {
        "id": "video-4",
        "title": "Student Availability & Side-by-Side Teacher Allocation",
        "description": "How students and parents declare learning availability, comparing candidate teachers side-by-side with match quality badges, and teacher schedule agreements.",
        "duration": "4:50",
        "url": "https://iqralms.com/guides/schedule-matching",
        "category": "Scheduling",
        "order": 4,
    },
    {
        "id": "video-5",
        "title": "Virtual Classroom, Interactive Whiteboard & Session Recording",
        "description": "Using the built-in video room, interactive Quran page whiteboard, real-time audio recitation review, and attendance logs.",
        "duration": "5:10",
        "url": "https://iqralms.com/guides/classroom-tools",
        "category": "Classroom",
        "order": 5,
    },
]


def _categorize_audit_action(action: str) -> str:
    """Categorize an audit action string into a UI section."""
    if action.startswith("auth."):
        return "Security"
    if action.startswith("organization.") or action.startswith("membership."):
        return "Academies"
    if action.startswith("curriculum.") or action.startswith("enrollment."):
        return "Curriculum"
    if action.startswith("booking.") or action.startswith("availability.") or action.startswith("cohort."):
        return "Scheduling"
    if action.startswith("pricing.") or action.startswith("payout."):
        return "Billing & Payouts"
    if action.startswith("notification."):
        return "Notifications"
    return "Operations"


@extend_schema(
    summary="Platform Creator / Super Admin Overview KPIs",
    responses={200: PlatformOverviewSerializer},
    tags=["platform-admin"],
)
class PlatformAdminOverviewView(APIView):
    """Returns high-level platform health, MRR, academies, students, and subscriptions count."""

    permission_classes = [permissions.IsAuthenticated, IsPlatformAdmin]

    def get(self, request, *args, **kwargs):
        total_academies = Organization.objects.count()
        subs = PlatformSubscription.objects.all()

        active_subs = subs.filter(status=SubscriptionStatus.ACTIVE).select_related("organization")
        active_subscribers = active_subs.count()
        trial_subscribers = subs.filter(status=SubscriptionStatus.PENDING).count()
        past_due_subscribers = subs.filter(status=SubscriptionStatus.PAST_DUE).count()
        disabled_subscribers = subs.filter(status=SubscriptionStatus.DISABLED).count()

        # Count distinct active student placements across all tenant academies
        # (combines active student memberships and active student enrollments)
        active_member_students = set(
            OrganizationMembership.objects.filter(
                role=OrganizationRole.STUDENT,
                status=MembershipStatus.ACTIVE,
            ).values_list("organization_id", "user_id")
        )
        active_enrolled_students = set(
            StudentEnrollment.objects.filter(
                status="active",
            ).values_list("organization_id", "user_id")
        )
        total_students = len(active_member_students.union(active_enrolled_students))

        total_teachers = OrganizationMembership.objects.filter(
            role=OrganizationRole.TEACHER, status=MembershipStatus.ACTIVE
        ).values("user").distinct().count()

        total_completed_classes = Booking.objects.filter(status="completed").count()

        # Calculate MRR across active subscriptions
        mrr_usd = Decimal("0.00")
        mrr_ngn = Decimal("0.00")
        tiers_distribution: Dict[str, int] = {
            "starter": 0,
            "growth": 0,
            "professional": 0,
            "institutional": 0,
        }

        for sub in active_subs:
            tier_info = SUBSCRIPTION_TIERS.get(sub.tier, {})
            tiers_distribution[sub.tier] = tiers_distribution.get(sub.tier, 0) + 1
            org_currency = getattr(sub.organization, "currency", "USD") or "USD"

            if org_currency.upper() == "NGN":
                mrr_ngn += Decimal(str(tier_info.get("price_ngn") or 0))
            else:
                mrr_usd += Decimal(str(tier_info.get("price_usd") or 0))

        # Database health check
        db_healthy = True
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
        except Exception:
            db_healthy = False

        paystack_configured = bool(getattr(settings, "PAYSTACK_SECRET_KEY", ""))

        from .models import PlatformSystemConfig
        video_cfg = PlatformSystemConfig.get_current()

        from payments.models import FamilyPayment, PaymentWebhookEvent
        from notifications.models import DeliveryStatus, NotificationDelivery

        now = dj_timezone.now()
        last_24h = now - timedelta(hours=24)
        last_7d = now - timedelta(days=7)
        last_30d = now - timedelta(days=30)
        next_7d = now + timedelta(days=7)

        paid_tuition = FamilyPayment.objects.filter(status="paid")
        tuition_ngn = paid_tuition.filter(currency__iexact="NGN").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        tuition_usd = paid_tuition.exclude(currency__iexact="NGN").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        paid_tuition_count = paid_tuition.count()
        pending_tuition_count = FamilyPayment.objects.filter(status="pending").count()
        failed_tuition_count = FamilyPayment.objects.filter(status="failed").count()

        total_users = User.objects.count()
        active_users = User.objects.filter(is_active=True).count()
        new_users_7d = User.objects.filter(date_joined__gte=last_7d).count()
        new_users_30d = User.objects.filter(date_joined__gte=last_30d).count()

        role_counts_raw = User.objects.values("role").annotate(count=Count("id"))
        users_by_role = {
            "owner": 0,
            "teacher": 0,
            "student": 0,
            "parent": 0,
            "staff": User.objects.filter(Q(is_staff=True) | Q(is_superuser=True)).count(),
        }
        for row in role_counts_raw:
            r = (row["role"] or "").lower()
            if r in ("teacher", "lead", "sub"):
                users_by_role["teacher"] += row["count"]
            elif r in users_by_role:
                users_by_role[r] += row["count"]

        expiring_soon_subscribers = active_subs.filter(
            current_period_end__isnull=False,
            current_period_end__lte=next_7d,
        ).count()

        failed_deliveries_24h = (
            NotificationDelivery.objects.filter(status=DeliveryStatus.FAILED, created_at__gte=last_24h).count()
            + InvitationDelivery.objects.filter(status="failed", created_at__gte=last_24h).count()
        )
        recent_webhooks_24h = (
            BillingWebhookEvent.objects.filter(processed_at__gte=last_24h).count()
            + PaymentWebhookEvent.objects.filter(processed_at__gte=last_24h).count()
        )

        system_health = {
            "database": "operational" if db_healthy else "degraded",
            "paystack": "connected" if paystack_configured else "not_configured",
            "notifications": "degraded" if failed_deliveries_24h > 0 else "operational",
            "video_service": "operational",
            "video_provider": video_cfg.video_provider,
            "environment": "production" if getattr(settings, "PRODUCTION", False) else "development",
        }

        pending_name_change_requests = OrganizationNameChangeRequest.objects.filter(
            status=NameChangeRequestStatus.PENDING
        ).count()

        data = {
            "total_academies": total_academies,
            "active_subscribers": active_subscribers,
            "trial_subscribers": trial_subscribers,
            "past_due_subscribers": past_due_subscribers,
            "disabled_subscribers": disabled_subscribers,
            "expiring_soon_subscribers": expiring_soon_subscribers,
            "total_users": total_users,
            "active_users": active_users,
            "new_users_7d": new_users_7d,
            "new_users_30d": new_users_30d,
            "users_by_role": users_by_role,
            "total_students": total_students,
            "total_teachers": total_teachers,
            "total_completed_classes": total_completed_classes,
            "mrr_usd": round(float(mrr_usd), 2),
            "mrr_ngn": round(float(mrr_ngn), 2),
            "total_tuition_volume_usd": round(float(tuition_usd), 2),
            "total_tuition_volume_ngn": round(float(tuition_ngn), 2),
            "paid_tuition_count": paid_tuition_count,
            "pending_tuition_count": pending_tuition_count,
            "failed_tuition_count": failed_tuition_count,
            "platform_gross_volume_usd": round(float(mrr_usd + tuition_usd), 2),
            "platform_gross_volume_ngn": round(float(mrr_ngn + tuition_ngn), 2),
            "pending_name_change_requests": pending_name_change_requests,
            "failed_deliveries_24h": failed_deliveries_24h,
            "recent_webhooks_24h": recent_webhooks_24h,
            "tiers_distribution": tiers_distribution,
            "system_health": system_health,
        }
        return Response(data, status=status.HTTP_200_OK)


@extend_schema(
    summary="List All Academy Subscribers",
    parameters=[
        OpenApiParameter(name="q", description="Search academy name, slug, or owner email", required=False, type=str),
        OpenApiParameter(name="status", description="Filter by subscription status", required=False, type=str),
        OpenApiParameter(name="tier", description="Filter by subscription tier", required=False, type=str),
    ],
    responses={200: SubscriberDetailSerializer(many=True)},
    tags=["platform-admin"],
)
class PlatformAdminSubscribersView(APIView):
    """Lists all tenant academies with owner, subscription tier, student counts, and status."""

    permission_classes = [permissions.IsAuthenticated, IsPlatformAdmin]

    def get(self, request, *args, **kwargs):
        qs = Organization.objects.all().prefetch_related(
            "memberships__user",
            "student_enrollments",
        ).select_related("platform_subscription").order_by("-created_at")

        q = request.query_params.get("q", "").strip()
        if q:
            qs = qs.filter(
                Q(name__icontains=q)
                | Q(slug__icontains=q)
                | Q(memberships__user__email__icontains=q, memberships__role=OrganizationRole.OWNER)
                | Q(memberships__user__username__icontains=q, memberships__role=OrganizationRole.OWNER)
            ).distinct()

        status_filter = request.query_params.get("status", "").strip()
        if status_filter:
            qs = qs.filter(platform_subscription__status=status_filter)

        tier_filter = request.query_params.get("tier", "").strip()
        if tier_filter:
            qs = qs.filter(platform_subscription__tier=tier_filter)

        subscribers_data = []
        org_list = list(qs)
        org_ids = [org.id for org in org_list]

        # Batch query active student memberships and enrollments across listed academies
        member_students = OrganizationMembership.objects.filter(
            organization_id__in=org_ids,
            role=OrganizationRole.STUDENT,
            status=MembershipStatus.ACTIVE,
        ).values_list("organization_id", "user_id")

        enrolled_students = StudentEnrollment.objects.filter(
            organization_id__in=org_ids,
            status="active",
        ).values_list("organization_id", "user_id")

        org_students_map: Dict[int, Set[int]] = defaultdict(set)
        for o_id, u_id in member_students:
            org_students_map[o_id].add(u_id)
        for o_id, u_id in enrolled_students:
            org_students_map[o_id].add(u_id)

        # Batch query class counts per academy
        booking_stats = (
            Booking.objects.filter(level__track__organization_id__in=org_ids)
            .values("level__track__organization_id", "status")
            .annotate(count=Count("id"))
        )
        completed_classes_map: Dict[int, int] = defaultdict(int)
        scheduled_classes_map: Dict[int, int] = defaultdict(int)
        for row in booking_stats:
            o_id = row["level__track__organization_id"]
            if row["status"] == "completed":
                completed_classes_map[o_id] = row["count"]
            elif row["status"] == "scheduled":
                scheduled_classes_map[o_id] = row["count"]

        # Batch query paid tuition volume & payment count per academy
        from payments.models import FamilyPayment

        tuition_rows = (
            FamilyPayment.objects.filter(organization_id__in=org_ids, status="paid")
            .values("organization_id", "currency")
            .annotate(total=Sum("amount"), count=Count("id"))
        )
        tuition_ngn_map: Dict[int, float] = defaultdict(float)
        tuition_usd_map: Dict[int, float] = defaultdict(float)
        tuition_count_map: Dict[int, int] = defaultdict(int)
        for row in tuition_rows:
            o_id = row["organization_id"]
            amt = float(row["total"] or 0)
            tuition_count_map[o_id] += row["count"]
            if (row["currency"] or "").upper() == "NGN":
                tuition_ngn_map[o_id] += amt
            else:
                tuition_usd_map[o_id] += amt

        # Batch query pending name change requests & last audit activity per academy
        pending_name_map: Dict[int, str] = dict(
            OrganizationNameChangeRequest.objects.filter(
                organization_id__in=org_ids,
                status=NameChangeRequestStatus.PENDING,
            ).values_list("organization_id", "requested_name")
        )
        last_activity_map: Dict[int, Any] = dict(
            AuditLog.objects.filter(organization_id__in=org_ids)
            .values("organization_id")
            .annotate(last_at=Max("created_at"))
            .values_list("organization_id", "last_at")
        )

        for org in org_list:
            owner = org.owner_membership.user if org.owner_membership else None
            sub = getattr(org, "platform_subscription", None)

            tier = sub.tier if sub else "starter"
            tier_info = SUBSCRIPTION_TIERS.get(tier, {})
            sub_status = sub.status if sub else "pending"

            active_members = [m for m in org.memberships.all() if m.status == MembershipStatus.ACTIVE]
            active_students = len(org_students_map[org.id])
            teachers_count = sum(1 for m in active_members if m.role == OrganizationRole.TEACHER)
            admins_count = sum(1 for m in active_members if m.role == OrganizationRole.ADMIN)
            parents_count = sum(1 for m in active_members if m.role == OrganizationRole.PARENT)
            total_members_count = len(active_members)

            owner_name = ""
            if owner:
                owner_name = f"{owner.first_name} {owner.last_name}".strip() or owner.username

            currency = getattr(org, "currency", "USD") or "USD"
            subaccount_ngn = org.paystack_subaccount_code or ""
            subaccount_usd = getattr(org, "paystack_subaccount_usd_code", "") or ""

            subscribers_data.append({
                "id": org.id,
                "name": org.name,
                "slug": org.slug,
                "timezone": org.timezone or "UTC",
                "owner_id": owner.id if owner else None,
                "owner_username": owner.username if owner else "",
                "owner_email": owner.email if owner else "",
                "owner_name": owner_name,
                "tier": tier,
                "tier_display": tier.capitalize(),
                "status": sub_status,
                "status_display": sub_status.replace("_", " ").capitalize(),
                "currency": currency,
                "monthly_price_usd": tier_info.get("price_usd"),
                "monthly_price_ngn": tier_info.get("price_ngn"),
                "current_period_end": sub.current_period_end if sub else None,
                "active_students_count": active_students,
                "student_cap": tier_info.get("student_cap"),
                "teachers_count": teachers_count,
                "admins_count": admins_count,
                "parents_count": parents_count,
                "total_members_count": total_members_count,
                "completed_classes_count": completed_classes_map[org.id],
                "scheduled_classes_count": scheduled_classes_map[org.id],
                "tuition_paid_ngn": round(tuition_ngn_map[org.id], 2),
                "tuition_paid_usd": round(tuition_usd_map[org.id], 2),
                "tuition_payments_count": tuition_count_map[org.id],
                "paystack_customer_code": sub.paystack_customer_code if sub else "",
                "paystack_subscription_code": sub.paystack_subscription_code if sub else "",
                "paystack_subaccount_code": subaccount_ngn,
                "paystack_subaccount_usd_code": subaccount_usd,
                "has_paystack_subaccount": bool(subaccount_ngn or subaccount_usd),
                "pending_name_change_request_name": pending_name_map.get(org.id, ""),
                "last_activity_at": last_activity_map.get(org.id) or org.updated_at,
                "is_active": org.is_active,
                "onboarding_email_sent_at": sub.onboarding_email_sent_at if sub else None,
                "created_at": org.created_at,
            })

        return Response(subscribers_data, status=status.HTTP_200_OK)


@extend_schema(
    summary="Deep Academy Inspector for Platform Creator",
    responses={
        200: PlatformAcademyDetailSerializer,
        404: OpenApiResponse(description="Academy not found."),
    },
    tags=["platform-admin"],
)
class PlatformAdminSubscriberDetailView(APIView):
    """Returns full operational, people, billing, payment, and audit details for one academy."""

    permission_classes = [permissions.IsAuthenticated, IsPlatformAdmin]

    def get(self, request, pk, *args, **kwargs):
        from curriculum.models import Track
        from payments.models import FamilyPayment

        org = get_object_or_404(
            Organization.objects.select_related("platform_subscription").prefetch_related(
                "memberships__user",
                "student_enrollments",
            ),
            pk=pk,
        )
        owner = org.owner_membership.user if org.owner_membership else None
        sub = getattr(org, "platform_subscription", None)
        tier = sub.tier if sub else "starter"
        tier_info = SUBSCRIPTION_TIERS.get(tier, {})
        sub_status = sub.status if sub else "pending"

        now = dj_timezone.now()
        days_until_expiry = None
        if sub and sub.current_period_end:
            days_until_expiry = (sub.current_period_end - now).days

        all_memberships = list(org.memberships.all().select_related("user").order_by("role", "-created_at"))
        active_members = [m for m in all_memberships if m.status == MembershipStatus.ACTIVE]

        member_student_ids = {m.user_id for m in active_members if m.role == OrganizationRole.STUDENT}
        enrolled_active_ids = set(
            StudentEnrollment.objects.filter(organization=org, status="active").values_list("user_id", flat=True)
        )
        enrolled_inactive_ids = set(
            StudentEnrollment.objects.filter(organization=org, status="inactive").values_list("user_id", flat=True)
        )
        active_students_count = len(member_student_ids.union(enrolled_active_ids))
        inactive_students_count = len(enrolled_inactive_ids - member_student_ids.union(enrolled_active_ids))

        booking_counts = {
            row["status"]: row["count"]
            for row in Booking.objects.filter(level__track__organization=org)
            .values("status")
            .annotate(count=Count("id"))
        }

        org_payments = FamilyPayment.objects.filter(organization=org).select_related("student", "initiated_by")
        paid_qs = org_payments.filter(status="paid")
        tuition_paid_ngn = float(
            paid_qs.filter(currency__iexact="NGN").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        )
        tuition_paid_usd = float(
            paid_qs.exclude(currency__iexact="NGN").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        )
        last_payment = paid_qs.order_by("-paid_at", "-created_at").first()

        recent_payments = [
            {
                "id": p.id,
                "reference": p.paystack_reference,
                "organization_id": org.id,
                "organization_name": org.name,
                "organization_slug": org.slug,
                "student_username": p.student.username,
                "student_email": p.student.email or "",
                "payer_username": p.initiated_by.username,
                "payer_email": p.initiated_by.email or "",
                "amount": float(p.amount),
                "currency": p.currency,
                "status": p.status,
                "created_at": p.created_at,
                "paid_at": p.paid_at,
            }
            for p in org_payments.order_by("-created_at")[:15]
        ]

        recent_logs = [
            _serialize_audit_log(log)
            for log in AuditLog.objects.filter(organization=org)
            .select_related("organization", "actor")
            .order_by("-created_at")[:20]
        ]

        name_requests = [
            _serialize_platform_name_change_request(r)
            for r in OrganizationNameChangeRequest.objects.filter(organization=org)
            .select_related("organization", "organization__platform_subscription", "requested_by", "reviewed_by")
            .order_by("-created_at")[:10]
        ]

        members_payload = [
            {
                "id": m.id,
                "user_id": m.user_id,
                "username": m.user.username,
                "email": m.user.email or "",
                "full_name": f"{m.user.first_name} {m.user.last_name}".strip() or m.user.username,
                "role": m.role,
                "status": m.status,
                "last_login": m.user.last_login,
                "created_at": m.created_at,
            }
            for m in all_memberships[:50]
        ]

        owner_name = ""
        if owner:
            owner_name = f"{owner.first_name} {owner.last_name}".strip() or owner.username

        return Response(
            {
                "id": org.id,
                "name": org.name,
                "slug": org.slug,
                "timezone": org.timezone or "UTC",
                "currency": getattr(org, "currency", "USD") or "USD",
                "is_active": org.is_active,
                "video_provider": getattr(org, "video_provider", "jitsi") or "jitsi",
                "created_at": org.created_at,
                "updated_at": org.updated_at,
                "owner_id": owner.id if owner else None,
                "owner_username": owner.username if owner else "",
                "owner_email": owner.email if owner else "",
                "owner_name": owner_name,
                "owner_last_login": owner.last_login if owner else None,
                "tier": tier,
                "tier_display": tier.capitalize(),
                "status": sub_status,
                "status_display": sub_status.replace("_", " ").capitalize(),
                "monthly_price_usd": tier_info.get("price_usd"),
                "monthly_price_ngn": tier_info.get("price_ngn"),
                "current_period_end": sub.current_period_end if sub else None,
                "days_until_expiry": days_until_expiry,
                "paystack_customer_code": sub.paystack_customer_code if sub else "",
                "paystack_subscription_code": sub.paystack_subscription_code if sub else "",
                "paystack_subaccount_code": org.paystack_subaccount_code or "",
                "paystack_subaccount_usd_code": getattr(org, "paystack_subaccount_usd_code", "") or "",
                "active_students_count": active_students_count,
                "inactive_students_count": inactive_students_count,
                "student_cap": tier_info.get("student_cap"),
                "teachers_count": sum(1 for m in active_members if m.role == OrganizationRole.TEACHER),
                "admins_count": sum(1 for m in active_members if m.role == OrganizationRole.ADMIN),
                "parents_count": sum(1 for m in active_members if m.role == OrganizationRole.PARENT),
                "total_members_count": len(active_members),
                "completed_classes_count": booking_counts.get("completed", 0),
                "scheduled_classes_count": booking_counts.get("scheduled", 0),
                "cancelled_classes_count": booking_counts.get("cancelled", 0),
                "tracks_count": Track.objects.filter(organization=org).count(),
                "pending_invitations_count": OrganizationInvitation.objects.filter(
                    organization=org, status=InvitationStatus.PENDING
                ).count(),
                "tuition_paid_ngn": round(tuition_paid_ngn, 2),
                "tuition_paid_usd": round(tuition_paid_usd, 2),
                "tuition_paid_count": paid_qs.count(),
                "tuition_pending_count": org_payments.filter(status="pending").count(),
                "tuition_failed_count": org_payments.filter(status="failed").count(),
                "last_payment_at": last_payment.paid_at or last_payment.created_at if last_payment else None,
                "members": members_payload,
                "recent_payments": recent_payments,
                "recent_audit_logs": recent_logs,
                "name_change_requests": name_requests,
            },
            status=status.HTTP_200_OK,
        )


@extend_schema(
    summary="Manage Subscriber Academy Platform Subscription",
    request=SubscriberSubscriptionManageSerializer,
    responses={
        200: OpenApiResponse(description="Subscription updated successfully."),
        404: OpenApiResponse(description="Academy not found."),
    },
    tags=["platform-admin"],
)
class PlatformAdminSubscriberManageView(APIView):
    """Allows platform creator to activate, comp, suspend, change tier, or extend subscription."""

    permission_classes = [permissions.IsAuthenticated, IsPlatformAdmin]

    def post(self, request, pk, *args, **kwargs):
        org = get_object_or_404(Organization, pk=pk)
        serializer = SubscriberSubscriptionManageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        action = serializer.validated_data["action"]
        sub, _ = PlatformSubscription.objects.get_or_create(organization=org)

        now = dj_timezone.now()

        if action == "activate":
            sub.status = SubscriptionStatus.ACTIVE
            org.is_active = True
            if not sub.current_period_end or sub.current_period_end < now:
                sub.current_period_end = now + timedelta(days=30)
            sub.save()
            org.save(update_fields=["is_active"])

        elif action == "comp":
            sub.status = SubscriptionStatus.ACTIVE
            sub.current_period_end = now + timedelta(days=365)
            org.is_active = True
            sub.save()
            org.save(update_fields=["is_active"])

        elif action == "suspend":
            sub.status = SubscriptionStatus.DISABLED
            org.is_active = False
            sub.save()
            org.save(update_fields=["is_active"])

        elif action == "update_tier":
            new_tier = serializer.validated_data.get("tier")
            if not new_tier:
                raise ValidationError({"tier": "Tier is required for update_tier action."})
            sub.tier = new_tier
            sub.save()

        elif action == "extend_period":
            days = serializer.validated_data.get("extension_days", 30)
            base_date = sub.current_period_end if sub.current_period_end and sub.current_period_end > now else now
            sub.current_period_end = base_date + timedelta(days=days)
            sub.status = SubscriptionStatus.ACTIVE
            org.is_active = True
            sub.save()
            org.save(update_fields=["is_active"])

        elif action == "rename":
            new_name = (serializer.validated_data.get("name") or "").strip()
            if not new_name:
                raise ValidationError({"name": "A new academy name is required for rename action."})
            if new_name == org.name:
                raise ValidationError({"name": "New academy name must be different from the current name."})
            previous_name = org.name
            notes = (serializer.validated_data.get("notes") or "").strip()
            with transaction.atomic():
                locked_org = Organization.objects.select_for_update().get(pk=org.pk)
                locked_org.name = new_name
                locked_org.save()
                org = locked_org
            try:
                AuditLog.objects.create(
                    organization=org,
                    actor=request.user,
                    action=AuditAction.ORGANIZATION_NAME_CHANGED,
                    object_type="Organization",
                    object_id=str(org.id),
                    metadata={
                        "action": "rename",
                        "previous_name": previous_name,
                        "new_name": org.name,
                        "notes": notes,
                    },
                )
            except Exception as exc:
                logger.warning("Failed to record audit log for creator academy rename: %s", exc)
            return Response(
                {
                    "message": f"Academy renamed from '{previous_name}' to '{org.name}'.",
                    "name": org.name,
                    "previous_name": previous_name,
                    "tier": sub.tier,
                    "status": sub.status,
                    "current_period_end": sub.current_period_end,
                    "is_active": org.is_active,
                },
                status=status.HTTP_200_OK,
            )

        # Record in audit log
        try:
            AuditLog.objects.create(
                organization=org,
                actor=request.user,
                action="organization.settings_updated",
                object_type="PlatformSubscription",
                object_id=str(sub.id),
                metadata={
                    "action": action,
                    "tier": sub.tier,
                    "status": sub.status,
                    "current_period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
                },
            )
        except Exception as exc:
            logger.warning("Failed to record audit log for subscription management: %s", exc)

        return Response(
            {
                "message": f"Successfully performed '{action}' on {org.name}.",
                "tier": sub.tier,
                "status": sub.status,
                "current_period_end": sub.current_period_end,
                "is_active": org.is_active,
            },
            status=status.HTTP_200_OK,
        )


def _serialize_platform_name_change_request(req: OrganizationNameChangeRequest) -> Dict[str, Any]:
    sub = getattr(req.organization, "platform_subscription", None)
    return {
        "id": req.id,
        "organization_id": req.organization_id,
        "organization_slug": req.organization.slug,
        "current_name": req.current_name,
        "requested_name": req.requested_name,
        "reason": req.reason,
        "status": req.status,
        "status_display": req.get_status_display(),
        "requested_by_username": req.requested_by.username if req.requested_by else "",
        "requested_by_email": req.requested_by.email if req.requested_by else "",
        "reviewed_by_username": req.reviewed_by.username if req.reviewed_by else "",
        "review_notes": req.review_notes,
        "reviewed_at": req.reviewed_at,
        "subscription_status": sub.status if sub else "pending",
        "subscription_tier": sub.tier if sub else "starter",
        "paystack_customer_code": sub.paystack_customer_code if sub else "",
        "created_at": req.created_at,
    }


@extend_schema(
    summary="List Academy Name Change Requests",
    parameters=[
        OpenApiParameter(
            name="status",
            description="Filter by request status (pending, approved, rejected)",
            required=False,
            type=str,
        ),
    ],
    responses={200: PlatformNameChangeRequestSerializer(many=True)},
    tags=["platform-admin"],
)
class PlatformAdminNameChangeRequestListView(APIView):
    """Lists academy name change requests for platform creator review."""

    permission_classes = [permissions.IsAuthenticated, IsPlatformAdmin]

    def get(self, request, *args, **kwargs):
        status_filter = request.query_params.get("status", "").strip().lower()
        if status_filter and status_filter not in NameChangeRequestStatus.values:
            raise ValidationError(
                {"status": f"Invalid status. Must be one of: {', '.join(NameChangeRequestStatus.values)}."}
            )

        qs = (
            OrganizationNameChangeRequest.objects.select_related(
                "organization",
                "organization__platform_subscription",
                "requested_by",
                "reviewed_by",
            )
            .annotate(
                status_order=Case(
                    When(status=NameChangeRequestStatus.PENDING, then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                )
            )
            .order_by("status_order", "-created_at", "-pk")
        )
        if status_filter:
            qs = qs.filter(status=status_filter)

        payload = [_serialize_platform_name_change_request(item) for item in qs[:100]]
        return Response(payload, status=status.HTTP_200_OK)


@extend_schema(
    summary="Approve or Reject an Academy Name Change Request",
    request=PlatformNameChangeRequestReviewSerializer,
    responses={
        200: PlatformNameChangeRequestSerializer,
        400: OpenApiResponse(description="Invalid action or request already reviewed."),
        404: OpenApiResponse(description="Name change request not found."),
    },
    tags=["platform-admin"],
)
class PlatformAdminNameChangeRequestReviewView(APIView):
    """Allows the platform creator to approve or reject a pending academy name change."""

    permission_classes = [permissions.IsAuthenticated, IsPlatformAdmin]

    def post(self, request, pk, *args, **kwargs):
        serializer = PlatformNameChangeRequestReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        action = serializer.validated_data["action"]
        review_notes = (serializer.validated_data.get("review_notes") or "").strip()
        now = dj_timezone.now()

        with transaction.atomic():
            name_req = get_object_or_404(
                OrganizationNameChangeRequest.objects.select_for_update(of=("self",)).select_related(
                    "organization",
                    "organization__platform_subscription",
                    "requested_by",
                    "reviewed_by",
                ),
                pk=pk,
            )
            if name_req.status != NameChangeRequestStatus.PENDING:
                raise ValidationError(
                    {"detail": f"This request has already been {name_req.status}."}
                )

            org = Organization.objects.select_for_update().get(pk=name_req.organization_id)
            previous_name = org.name

            if action == "approve":
                org.name = name_req.requested_name
                org.save()
                name_req.status = NameChangeRequestStatus.APPROVED
                name_req.reviewed_by = request.user
                name_req.review_notes = review_notes
                name_req.reviewed_at = now
                name_req.save()
                audit_action = AuditAction.ORGANIZATION_NAME_CHANGED
                audit_metadata = {
                    "request_id": name_req.id,
                    "previous_name": previous_name,
                    "new_name": org.name,
                    "reason": name_req.reason,
                    "review_notes": review_notes,
                }
            else:
                name_req.status = NameChangeRequestStatus.REJECTED
                name_req.reviewed_by = request.user
                name_req.review_notes = review_notes
                name_req.reviewed_at = now
                name_req.save()
                audit_action = AuditAction.ORGANIZATION_NAME_CHANGE_REJECTED
                audit_metadata = {
                    "request_id": name_req.id,
                    "current_name": org.name,
                    "requested_name": name_req.requested_name,
                    "reason": name_req.reason,
                    "review_notes": review_notes,
                }

            try:
                AuditLog.objects.create(
                    organization=org,
                    actor=request.user,
                    action=audit_action,
                    object_type="OrganizationNameChangeRequest",
                    object_id=str(name_req.id),
                    metadata=audit_metadata,
                )
            except Exception as exc:
                logger.warning("Failed to record audit log for name change review: %s", exc)

            # Refresh relation so serializer reflects updated org name and reviewer
            name_req.organization = org

        return Response(
            _serialize_platform_name_change_request(name_req),
            status=status.HTTP_200_OK,
        )


def _serialize_audit_log(log: AuditLog) -> Dict[str, Any]:
    cat = _categorize_audit_action(log.action)
    action_display = log.action.replace(".", " - ").replace("_", " ").title()
    org_name = log.organization.name if log.organization else "System Wide"
    actor_user = log.actor.username if log.actor else "System Automator"
    actor_mail = log.actor.email if log.actor else ""
    return {
        "id": log.id,
        "organization_id": log.organization_id,
        "organization_name": org_name,
        "action": log.action,
        "action_display": action_display,
        "category": cat,
        "actor_username": actor_user,
        "actor_email": actor_mail,
        "object_type": log.object_type or "",
        "object_id": log.object_id or "",
        "request_id": log.request_id or "",
        "metadata": log.metadata or {},
        "created_at": log.created_at,
    }


def _summarize_webhook_event(source: str, event_type: str, payload: Any) -> Tuple[str, str]:
    """Extract a readable organization name and summary from a stored Paystack webhook payload."""
    if not isinstance(payload, dict):
        return "", event_type
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    org_name = str(meta.get("organization_name") or "")
    ref = str(data.get("reference") or data.get("subscription_code") or "")
    raw_amount = data.get("amount")
    currency = str(data.get("currency") or "").upper()
    parts = []
    if ref:
        parts.append(f"ref={ref}")
    if raw_amount is not None:
        try:
            major = Decimal(str(raw_amount)) / Decimal("100")
            parts.append(f"{currency} {major:,.2f}".strip())
        except Exception:
            pass
    customer = data.get("customer") if isinstance(data.get("customer"), dict) else {}
    if customer.get("email"):
        parts.append(str(customer["email"]))
    return org_name, " • ".join(parts) if parts else f"{source} event processed"


@extend_schema(
    summary="Oversee Notable Platform Activities",
    parameters=[
        OpenApiParameter(name="limit", description="Max activity records", required=False, type=int),
        OpenApiParameter(name="category", description="Filter category (Billing, Academies, Curriculum, Security, Scheduling, Notifications, Operations)", required=False, type=str),
        OpenApiParameter(name="search", description="Search actor, action, academy, or request ID", required=False, type=str),
        OpenApiParameter(name="organization_id", description="Filter by academy ID", required=False, type=int),
    ],
    responses={200: PlatformActivitySerializer(many=True)},
    tags=["platform-admin"],
)
class PlatformAdminActivitiesView(APIView):
    """Aggregates notable platform-wide audit log events for executive oversight."""

    permission_classes = [permissions.IsAuthenticated, IsPlatformAdmin]

    def get(self, request, *args, **kwargs):
        raw_limit = request.query_params.get("limit", 80)
        try:
            limit = max(1, min(int(raw_limit), 200))
        except (TypeError, ValueError):
            raise ValidationError({"limit": "limit must be a positive integer."})
        category_filter = request.query_params.get("category", "").strip().lower()
        search_q = (request.query_params.get("search") or request.query_params.get("q") or "").strip()
        org_id_raw = request.query_params.get("organization_id", "").strip()

        qs = AuditLog.objects.all().select_related("organization", "actor").order_by("-created_at")
        if org_id_raw:
            try:
                qs = qs.filter(organization_id=int(org_id_raw))
            except ValueError:
                raise ValidationError({"organization_id": "organization_id must be an integer."})
        if search_q:
            qs = qs.filter(
                Q(action__icontains=search_q)
                | Q(actor__username__icontains=search_q)
                | Q(actor__email__icontains=search_q)
                | Q(organization__name__icontains=search_q)
                | Q(organization__slug__icontains=search_q)
                | Q(object_type__icontains=search_q)
                | Q(request_id__icontains=search_q)
            )

        activities = []
        for log in qs[: limit * 2 if category_filter else limit]:
            item = _serialize_audit_log(log)
            if category_filter and category_filter not in item["category"].lower():
                continue
            activities.append(item)
            if len(activities) >= limit:
                break

        return Response(activities, status=status.HTTP_200_OK)


@extend_schema(
    summary="Monitor All Platform Users",
    parameters=[
        OpenApiParameter(name="q", description="Search username, email, or name", required=False, type=str),
        OpenApiParameter(name="role", description="Filter by role (owner, teacher, student, parent, staff)", required=False, type=str),
        OpenApiParameter(name="is_active", description="Filter by active status (true/false)", required=False, type=str),
        OpenApiParameter(name="organization_id", description="Filter by academy ID", required=False, type=int),
        OpenApiParameter(name="limit", description="Max user records (default 100, max 250)", required=False, type=int),
    ],
    responses={200: PlatformUsersResponseSerializer},
    tags=["platform-admin"],
)
class PlatformAdminUsersView(APIView):
    """Lists platform users with account metrics and academy memberships."""

    permission_classes = [permissions.IsAuthenticated, IsPlatformAdmin]

    def get(self, request, *args, **kwargs):
        now = dj_timezone.now()
        last_7d = now - timedelta(days=7)

        raw_limit = request.query_params.get("limit", 100)
        try:
            limit = max(1, min(int(raw_limit), 250))
        except (TypeError, ValueError):
            raise ValidationError({"limit": "limit must be a positive integer."})

        q = request.query_params.get("q", "").strip()
        role_filter = request.query_params.get("role", "").strip().lower()
        active_filter = request.query_params.get("is_active", "").strip().lower()
        org_id_raw = request.query_params.get("organization_id", "").strip()

        # Global summary
        role_counts_raw = User.objects.values("role").annotate(count=Count("id"))
        by_role = {
            "owner": 0,
            "teacher": 0,
            "student": 0,
            "parent": 0,
            "staff": User.objects.filter(Q(is_staff=True) | Q(is_superuser=True)).count(),
        }
        for row in role_counts_raw:
            r = (row["role"] or "").lower()
            if r in ("teacher", "lead", "sub"):
                by_role["teacher"] += row["count"]
            elif r in by_role:
                by_role[r] += row["count"]

        total_count = User.objects.count()
        active_count = User.objects.filter(is_active=True).count()
        summary = {
            "total": total_count,
            "active": active_count,
            "inactive": total_count - active_count,
            "new_7d": User.objects.filter(date_joined__gte=last_7d).count(),
            "by_role": by_role,
        }

        qs = User.objects.all().prefetch_related("organization_memberships__organization").order_by("-date_joined", "-id")
        if q:
            qs = qs.filter(
                Q(username__icontains=q)
                | Q(email__icontains=q)
                | Q(first_name__icontains=q)
                | Q(last_name__icontains=q)
            )
        if role_filter:
            if role_filter == "teacher":
                qs = qs.filter(role__in=[Role.TEACHER, Role.LEAD, Role.SUB])
            elif role_filter == "staff":
                qs = qs.filter(Q(is_staff=True) | Q(is_superuser=True))
            else:
                qs = qs.filter(role=role_filter)
        if active_filter in ("true", "1", "yes"):
            qs = qs.filter(is_active=True)
        elif active_filter in ("false", "0", "no"):
            qs = qs.filter(is_active=False)
        if org_id_raw:
            try:
                qs = qs.filter(organization_memberships__organization_id=int(org_id_raw)).distinct()
            except ValueError:
                raise ValidationError({"organization_id": "organization_id must be an integer."})

        results = []
        for u in qs[:limit]:
            academies = [
                {
                    "organization_id": m.organization_id,
                    "organization_name": m.organization.name,
                    "organization_slug": m.organization.slug,
                    "role": m.role,
                    "status": m.status,
                }
                for m in u.organization_memberships.all()
            ]
            full_name = f"{u.first_name} {u.last_name}".strip() or u.username
            results.append(
                {
                    "id": u.id,
                    "username": u.username,
                    "email": u.email or "",
                    "first_name": u.first_name or "",
                    "last_name": u.last_name or "",
                    "full_name": full_name,
                    "role": u.role,
                    "is_minor": bool(u.is_minor),
                    "is_active": bool(u.is_active),
                    "is_staff": bool(u.is_staff),
                    "is_superuser": bool(u.is_superuser),
                    "timezone": u.timezone or "UTC",
                    "date_joined": u.date_joined,
                    "last_login": u.last_login,
                    "academies": academies,
                }
            )

        return Response({"summary": summary, "results": results}, status=status.HTTP_200_OK)


@extend_schema(
    summary="Monitor Platform Revenue, Subscriptions & Payment Ledger",
    parameters=[
        OpenApiParameter(name="q", description="Search reference, academy, student, or payer", required=False, type=str),
        OpenApiParameter(name="status", description="Filter payments by status (paid, pending, failed, abandoned)", required=False, type=str),
        OpenApiParameter(name="currency", description="Filter payments by currency (NGN, USD)", required=False, type=str),
        OpenApiParameter(name="organization_id", description="Filter payments by academy ID", required=False, type=int),
        OpenApiParameter(name="limit", description="Max payment records (default 100, max 250)", required=False, type=int),
    ],
    responses={200: PlatformMoneyResponseSerializer},
    tags=["platform-admin"],
)
class PlatformAdminMoneyView(APIView):
    """Real-time revenue, at-risk subscription alerts, tuition ledger, and Paystack billing webhooks."""

    permission_classes = [permissions.IsAuthenticated, IsPlatformAdmin]

    def get(self, request, *args, **kwargs):
        from payments.models import FamilyPayment

        now = dj_timezone.now()
        next_7d = now + timedelta(days=7)

        raw_limit = request.query_params.get("limit", 100)
        try:
            limit = max(1, min(int(raw_limit), 250))
        except (TypeError, ValueError):
            raise ValidationError({"limit": "limit must be a positive integer."})

        subs = list(
            PlatformSubscription.objects.select_related("organization")
            .prefetch_related("organization__memberships__user")
            .order_by("current_period_end", "-created_at")
        )

        mrr_usd = Decimal("0.00")
        mrr_ngn = Decimal("0.00")
        active_subscriptions = 0
        pending_subscriptions = 0
        past_due_subscriptions = 0
        disabled_subscriptions = 0
        expiring_soon_count = 0
        at_risk = []

        for sub in subs:
            org = sub.organization
            tier_info = SUBSCRIPTION_TIERS.get(sub.tier, {})
            currency = (getattr(org, "currency", "USD") or "USD").upper()

            if sub.status == SubscriptionStatus.ACTIVE:
                active_subscriptions += 1
                if currency == "NGN":
                    mrr_ngn += Decimal(str(tier_info.get("price_ngn") or 0))
                else:
                    mrr_usd += Decimal(str(tier_info.get("price_usd") or 0))
            elif sub.status == SubscriptionStatus.PENDING:
                pending_subscriptions += 1
            elif sub.status == SubscriptionStatus.PAST_DUE:
                past_due_subscriptions += 1
            elif sub.status == SubscriptionStatus.DISABLED:
                disabled_subscriptions += 1

            days_remaining = (sub.current_period_end - now).days if sub.current_period_end else None
            risk_reason = ""
            if sub.status == SubscriptionStatus.PAST_DUE:
                risk_reason = "Payment Failed (Past Due)"
            elif sub.status == SubscriptionStatus.NOT_RENEWING:
                risk_reason = "Not Renewing"
            elif sub.status == SubscriptionStatus.DISABLED:
                risk_reason = "Subscription Disabled"
            elif (
                sub.status == SubscriptionStatus.ACTIVE
                and sub.current_period_end
                and sub.current_period_end <= next_7d
            ):
                expiring_soon_count += 1
                risk_reason = (
                    "Period Expired"
                    if sub.current_period_end < now
                    else f"Expires in {max(0, days_remaining or 0)}d"
                )

            if risk_reason:
                owner = org.owner_membership.user if org.owner_membership else None
                owner_name = (
                    f"{owner.first_name} {owner.last_name}".strip() or owner.username
                    if owner
                    else ""
                )
                at_risk.append(
                    {
                        "organization_id": org.id,
                        "organization_name": org.name,
                        "organization_slug": org.slug,
                        "owner_email": owner.email if owner else "",
                        "owner_name": owner_name,
                        "tier": sub.tier,
                        "status": sub.status,
                        "currency": currency,
                        "monthly_price_usd": tier_info.get("price_usd"),
                        "monthly_price_ngn": tier_info.get("price_ngn"),
                        "current_period_end": sub.current_period_end,
                        "days_remaining": days_remaining,
                        "risk_reason": risk_reason,
                    }
                )

        all_payments = FamilyPayment.objects.all()
        paid_qs = all_payments.filter(status="paid")
        tuition_paid_ngn = float(
            paid_qs.filter(currency__iexact="NGN").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        )
        tuition_paid_usd = float(
            paid_qs.exclude(currency__iexact="NGN").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        )

        summary = {
            "mrr_usd": round(float(mrr_usd), 2),
            "mrr_ngn": round(float(mrr_ngn), 2),
            "active_subscriptions": active_subscriptions,
            "pending_subscriptions": pending_subscriptions,
            "past_due_subscriptions": past_due_subscriptions,
            "disabled_subscriptions": disabled_subscriptions,
            "expiring_soon_count": expiring_soon_count,
            "tuition_paid_ngn": round(tuition_paid_ngn, 2),
            "tuition_paid_usd": round(tuition_paid_usd, 2),
            "tuition_paid_count": paid_qs.count(),
            "tuition_pending_count": all_payments.filter(status="pending").count(),
            "tuition_failed_count": all_payments.filter(status="failed").count(),
        }

        payments_qs = FamilyPayment.objects.select_related("organization", "student", "initiated_by").order_by(
            "-created_at"
        )
        q = request.query_params.get("q", "").strip()
        status_filter = request.query_params.get("status", "").strip().lower()
        currency_filter = request.query_params.get("currency", "").strip().upper()
        org_id_raw = request.query_params.get("organization_id", "").strip()

        if q:
            payments_qs = payments_qs.filter(
                Q(paystack_reference__icontains=q)
                | Q(organization__name__icontains=q)
                | Q(organization__slug__icontains=q)
                | Q(student__username__icontains=q)
                | Q(student__email__icontains=q)
                | Q(initiated_by__username__icontains=q)
                | Q(initiated_by__email__icontains=q)
            )
        if status_filter:
            payments_qs = payments_qs.filter(status=status_filter)
        if currency_filter:
            payments_qs = payments_qs.filter(currency__iexact=currency_filter)
        if org_id_raw:
            try:
                payments_qs = payments_qs.filter(organization_id=int(org_id_raw))
            except ValueError:
                raise ValidationError({"organization_id": "organization_id must be an integer."})

        payments = [
            {
                "id": p.id,
                "reference": p.paystack_reference,
                "organization_id": p.organization_id,
                "organization_name": p.organization.name,
                "organization_slug": p.organization.slug,
                "student_username": p.student.username,
                "student_email": p.student.email or "",
                "payer_username": p.initiated_by.username,
                "payer_email": p.initiated_by.email or "",
                "amount": float(p.amount),
                "currency": p.currency,
                "status": p.status,
                "created_at": p.created_at,
                "paid_at": p.paid_at,
            }
            for p in payments_qs[:limit]
        ]

        billing_webhooks = []
        for ev in BillingWebhookEvent.objects.order_by("-processed_at")[:30]:
            org_name, ev_summary = _summarize_webhook_event("billing", ev.event_type, ev.payload)
            billing_webhooks.append(
                {
                    "id": ev.id,
                    "source": "billing",
                    "event_id": ev.event_id,
                    "event_type": ev.event_type,
                    "organization_name": org_name,
                    "summary": ev_summary,
                    "processed_at": ev.processed_at,
                }
            )

        return Response(
            {
                "summary": summary,
                "at_risk_subscriptions": at_risk,
                "payments": payments,
                "billing_webhooks": billing_webhooks,
            },
            status=status.HTTP_200_OK,
        )


@extend_schema(
    summary="Monitor Platform System Logs (Audit Trail, Webhooks & Delivery Logs)",
    parameters=[
        OpenApiParameter(name="q", description="Search audit trail or delivery logs", required=False, type=str),
        OpenApiParameter(name="category", description="Filter audit category", required=False, type=str),
        OpenApiParameter(name="organization_id", description="Filter logs by academy ID", required=False, type=int),
        OpenApiParameter(name="limit", description="Max records per stream (default 60, max 150)", required=False, type=int),
    ],
    responses={200: PlatformSystemLogsResponseSerializer},
    tags=["platform-admin"],
)
class PlatformAdminSystemLogsView(APIView):
    """Unified system log monitoring: audit logs, Paystack webhooks, and email/notification deliveries."""

    permission_classes = [permissions.IsAuthenticated, IsPlatformAdmin]

    def get(self, request, *args, **kwargs):
        from notifications.models import DeliveryStatus, NotificationDelivery
        from payments.models import PaymentWebhookEvent

        now = dj_timezone.now()
        last_24h = now - timedelta(hours=24)

        raw_limit = request.query_params.get("limit", 60)
        try:
            limit = max(1, min(int(raw_limit), 150))
        except (TypeError, ValueError):
            raise ValidationError({"limit": "limit must be a positive integer."})

        q = request.query_params.get("q", "").strip()
        category_filter = request.query_params.get("category", "").strip().lower()
        org_id_raw = request.query_params.get("organization_id", "").strip()
        org_id = None
        if org_id_raw:
            try:
                org_id = int(org_id_raw)
            except ValueError:
                raise ValidationError({"organization_id": "organization_id must be an integer."})

        summary = {
            "total_audit_logs_24h": AuditLog.objects.filter(created_at__gte=last_24h).count(),
            "security_events_24h": AuditLog.objects.filter(
                created_at__gte=last_24h, action__startswith="auth."
            ).count(),
            "billing_webhooks_24h": BillingWebhookEvent.objects.filter(processed_at__gte=last_24h).count(),
            "tuition_webhooks_24h": PaymentWebhookEvent.objects.filter(processed_at__gte=last_24h).count(),
            "failed_deliveries_24h": (
                NotificationDelivery.objects.filter(status=DeliveryStatus.FAILED, created_at__gte=last_24h).count()
                + InvitationDelivery.objects.filter(status="failed", created_at__gte=last_24h).count()
            ),
        }

        audit_qs = AuditLog.objects.select_related("organization", "actor").order_by("-created_at")
        if org_id is not None:
            audit_qs = audit_qs.filter(organization_id=org_id)
        if q:
            audit_qs = audit_qs.filter(
                Q(action__icontains=q)
                | Q(actor__username__icontains=q)
                | Q(actor__email__icontains=q)
                | Q(organization__name__icontains=q)
                | Q(organization__slug__icontains=q)
                | Q(object_type__icontains=q)
                | Q(request_id__icontains=q)
            )

        audit_logs = []
        for log in audit_qs[: limit * 2 if category_filter else limit]:
            item = _serialize_audit_log(log)
            if category_filter and category_filter not in item["category"].lower():
                continue
            audit_logs.append(item)
            if len(audit_logs) >= limit:
                break

        webhook_events = []
        for ev in BillingWebhookEvent.objects.order_by("-processed_at")[:limit]:
            org_name, ev_summary = _summarize_webhook_event("billing", ev.event_type, ev.payload)
            webhook_events.append(
                {
                    "id": ev.id,
                    "source": "billing",
                    "event_id": ev.event_id,
                    "event_type": ev.event_type,
                    "organization_name": org_name,
                    "summary": ev_summary,
                    "processed_at": ev.processed_at,
                }
            )
        for ev in PaymentWebhookEvent.objects.order_by("-processed_at")[:limit]:
            org_name, ev_summary = _summarize_webhook_event("tuition", ev.event_type, ev.payload)
            webhook_events.append(
                {
                    "id": ev.id,
                    "source": "tuition",
                    "event_id": ev.event_id,
                    "event_type": ev.event_type,
                    "organization_name": org_name,
                    "summary": ev_summary,
                    "processed_at": ev.processed_at,
                }
            )
        webhook_events.sort(key=lambda x: x["processed_at"], reverse=True)
        webhook_events = webhook_events[:limit]

        delivery_logs = []
        notif_qs = NotificationDelivery.objects.select_related(
            "notification__organization", "notification__recipient"
        ).order_by("-created_at")
        inv_qs = InvitationDelivery.objects.select_related("invitation__organization").order_by("-created_at")
        if org_id is not None:
            notif_qs = notif_qs.filter(notification__organization_id=org_id)
            inv_qs = inv_qs.filter(invitation__organization_id=org_id)

        for d in notif_qs[:limit]:
            delivery_logs.append(
                {
                    "id": d.id,
                    "source": "notification",
                    "organization_id": d.notification.organization_id if d.notification else None,
                    "organization_name": d.notification.organization.name if d.notification and d.notification.organization else "",
                    "recipient": d.notification.recipient.email or d.notification.recipient.username if d.notification and d.notification.recipient else "",
                    "channel": d.channel,
                    "provider": d.provider or "",
                    "status": d.status,
                    "attempt_count": d.attempt_count,
                    "error_code": d.error_code or "",
                    "error_message": d.error_message or "",
                    "created_at": d.created_at,
                }
            )
        for d in inv_qs[:limit]:
            delivery_logs.append(
                {
                    "id": d.id,
                    "source": "invitation",
                    "organization_id": d.invitation.organization_id if d.invitation else None,
                    "organization_name": d.invitation.organization.name if d.invitation and d.invitation.organization else "",
                    "recipient": d.invitation.email if d.invitation else "",
                    "channel": d.channel,
                    "provider": d.provider or "",
                    "status": d.status,
                    "attempt_count": d.attempt_count,
                    "error_code": d.error_code or "",
                    "error_message": d.error_message or "",
                    "created_at": d.created_at,
                }
            )
        delivery_logs.sort(key=lambda x: x["created_at"], reverse=True)
        delivery_logs = delivery_logs[:limit]

        return Response(
            {
                "summary": summary,
                "audit_logs": audit_logs,
                "webhook_events": webhook_events,
                "delivery_logs": delivery_logs,
            },
            status=status.HTTP_200_OK,
        )


@extend_schema(
    summary="List Subscriber Onboarding Guide Videos",
    responses={200: GuideVideoSerializer(many=True)},
    tags=["platform-admin"],
)
class PlatformAdminOnboardingVideosView(APIView):
    """Returns the official suite of onboarding walkthrough videos."""

    permission_classes = [permissions.IsAuthenticated, IsPlatformAdmin]

    def get(self, request, *args, **kwargs):
        return Response(DEFAULT_GUIDE_VIDEOS, status=status.HTTP_200_OK)


@extend_schema(
    summary="Dispatch Onboarding Email with Guide Videos to a Subscriber",
    request=OnboardingEmailSendSerializer,
    responses={
        200: OpenApiResponse(description="Onboarding email dispatched successfully."),
        400: OpenApiResponse(description="Invalid request payload."),
    },
    tags=["platform-admin"],
)
class PlatformAdminSendOnboardingEmailView(APIView):
    """Sends rich onboarding email containing video links, walkthroughs, and setup steps."""

    permission_classes = [permissions.IsAuthenticated, IsPlatformAdmin]

    def post(self, request, *args, **kwargs):
        serializer = OnboardingEmailSendSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        org_id = serializer.validated_data.get("organization_id")
        recipient = serializer.validated_data.get("recipient_email", "").strip()
        custom_msg = serializer.validated_data.get("custom_message", "").strip()
        subject = serializer.validated_data.get(
            "subject", "Welcome to Iqra LMS: Complete Academy Setup Guide & Video Walkthroughs"
        )
        include_all = serializer.validated_data.get("include_all_videos", True)
        selected_ids = set(serializer.validated_data.get("selected_video_ids", []))

        organization = None
        if org_id:
            organization = get_object_or_404(Organization, pk=org_id)
            if not recipient and organization.owner_membership and organization.owner_membership.user:
                recipient = organization.owner_membership.user.email

        if not recipient:
            raise ValidationError({"recipient_email": "A valid recipient email or organization is required."})

        # Select videos
        if include_all or not selected_ids:
            videos = DEFAULT_GUIDE_VIDEOS
        else:
            videos = [v for v in DEFAULT_GUIDE_VIDEOS if v["id"] in selected_ids]

        academy_name = escape(organization.name) if organization else "your new Quran academy"
        safe_custom_msg = escape(custom_msg) if custom_msg else ""
        safe_frontend_url = escape(str(getattr(settings, "FRONTEND_BASE_URL", "http://localhost:3000")).rstrip("/"))

        # Compose HTML email body with video cards
        videos_html = "".join([
            f"""
            <div style="background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 14px; margin-bottom: 12px;">
                <div style="font-weight: 600; font-size: 14px; color: #0f172a; margin-bottom: 4px;">
                    Step {escape(str(v['order']))}: {escape(str(v['title']))} <span style="background: #e0f2fe; color: #0369a1; padding: 2px 6px; border-radius: 4px; font-size: 11px; margin-left: 6px;">{escape(str(v['duration']))}</span>
                </div>
                <p style="font-size: 12px; color: #475569; margin: 0 0 8px 0;">{escape(str(v['description']))}</p>
                <a href="{escape(str(v['url']))}" style="display: inline-block; background: #0284c7; color: #ffffff; text-decoration: none; padding: 6px 12px; border-radius: 6px; font-size: 12px; font-weight: 500;">
                    ▶ Watch Video Guide ({escape(str(v['duration']))})
                </a>
            </div>
            """
            for v in videos
        ])

        html_content = f"""
        <!DOCTYPE html>
        <html>
        <head><meta charset="utf-8"></head>
        <body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f1f5f9; padding: 24px; color: #1e293b;">
            <div style="max-width: 600px; margin: 0 auto; background: #ffffff; border-radius: 12px; overflow: hidden; border: 1px solid #cbd5e1; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.05);">
                <div style="background: linear-gradient(135deg, #0369a1, #0284c7); padding: 24px; text-align: center; color: #ffffff;">
                    <h1 style="margin: 0; font-size: 20px; font-weight: 700;">Iqra LMS Academy Founder Guide</h1>
                    <p style="margin: 6px 0 0 0; font-size: 13px; opacity: 0.9;">Everything you need to launch and manage {academy_name}</p>
                </div>
                <div style="padding: 24px;">
                    <p style="font-size: 14px; line-height: 1.5; color: #334155;">
                        Assalamu Alaikum! Welcome to <strong>Iqra LMS</strong>. We are thrilled to partner with you to deliver world-class Quranic memorization, recitation, and Islamic education.
                    </p>
                    {f'<div style="background: #f0fdf4; border-left: 4px solid #16a34a; padding: 12px; margin: 16px 0; font-size: 13px; color: #166534;"><strong>Note from Platform Founder:</strong><br>{safe_custom_msg}</div>' if safe_custom_msg else ''}
                    <h2 style="font-size: 16px; font-weight: 600; color: #0f172a; margin: 20px 0 12px 0;">Video Guides &amp; Launch Walkthroughs</h2>
                    {videos_html}
                    <div style="text-align: center; margin-top: 24px; padding-top: 20px; border-top: 1px solid #e2e8f0;">
                        <a href="{safe_frontend_url}/app/dashboard" style="background: #0f172a; color: #ffffff; text-decoration: none; padding: 10px 24px; border-radius: 8px; font-size: 14px; font-weight: 600; display: inline-block;">
                            Log In to Your Academy Portal &rarr;
                        </a>
                    </div>
                </div>
                <div style="background: #f8fafc; padding: 16px; text-align: center; font-size: 11px; color: #94a3b8; border-top: 1px solid #e2e8f0;">
                    &copy; Iqra LMS Platform. Sent by Platform Administration.
                </div>
            </div>
        </body>
        </html>
        """

        plain_text = strip_tags(html_content)

        # Dispatch email
        from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "support@iqralms.com")
        try:
            send_mail(
                subject=subject,
                message=plain_text,
                from_email=from_email,
                recipient_list=[recipient],
                html_message=html_content,
                fail_silently=False,
            )
        except Exception as exc:
            logger.error("Onboarding email send failed for %s: %s", recipient, exc)
            return Response(
                {"detail": "Unable to send onboarding guide email. Please check mail configuration."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        # Record dispatch
        dispatch = None
        if organization:
            dispatch = SubscriberOnboardingDispatch.objects.create(
                organization=organization,
                recipient_email=recipient,
                subject=subject,
                sent_by=request.user if request.user.is_authenticated else None,
                video_links=videos,
                custom_message=custom_msg,
            )

            # Update organization subscription onboarding timestamp
            if hasattr(organization, "platform_subscription"):
                organization.platform_subscription.onboarding_email_sent_at = dj_timezone.now()
                organization.platform_subscription.save(update_fields=["onboarding_email_sent_at"])

        return Response(
            {
                "message": f"Onboarding guide email successfully sent to {recipient}.",
                "recipient": recipient,
                "videos_included_count": len(videos),
                "dispatch_id": dispatch.id if dispatch else None,
            },
            status=status.HTTP_200_OK,
        )


@extend_schema(
    summary="List Onboarding Email Dispatches",
    responses={200: SubscriberOnboardingDispatchSerializer(many=True)},
    tags=["platform-admin"],
)
class PlatformAdminDispatchesView(APIView):
    """Lists history of sent onboarding emails."""

    permission_classes = [permissions.IsAuthenticated, IsPlatformAdmin]

    def get(self, request, *args, **kwargs):
        dispatches = SubscriberOnboardingDispatch.objects.all().select_related(
            "organization", "sent_by"
        ).order_by("-created_at")[:100]
        serializer = SubscriberOnboardingDispatchSerializer(dispatches, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


@extend_schema(
    summary="Platform Global Announcements",
    request=PlatformAnnouncementSerializer,
    responses={200: PlatformAnnouncementSerializer(many=True)},
    tags=["platform-admin"],
)
class PlatformAdminAnnouncementsView(APIView):
    """List or create platform-wide broadcasts."""

    permission_classes = [permissions.IsAuthenticated, IsPlatformAdmin]

    def get(self, request, *args, **kwargs):
        announcements = PlatformAnnouncement.objects.all().select_related("created_by")[:50]
        serializer = PlatformAnnouncementSerializer(announcements, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        serializer = PlatformAnnouncementSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(created_by=request.user)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


@extend_schema(
    summary="Platform Video Classroom Provider Configuration",
    request=PlatformVideoConfigSerializer,
    responses={200: PlatformVideoConfigSerializer},
    tags=["platform-admin"],
)
class PlatformAdminVideoProviderView(APIView):
    """Retrieve or update platform-wide live classroom video provider settings."""

    permission_classes = [permissions.IsAuthenticated, IsPlatformAdmin]

    def _get_data(self, config):
        from scheduling.models import Booking, ClassSessionRecording
        active_sessions = Booking.objects.filter(status="scheduled").count()
        total_recordings = ClassSessionRecording.objects.count()

        return {
            "video_provider": "jitsi",
            "video_provider_display": "Jitsi Meet (Self-Hosted VPS / Open-Source)",
            "jitsi_domain": config.jitsi_domain,
            "active_classroom_sessions_count": active_sessions,
            "total_recorded_sessions_count": total_recordings,
            "updated_at": config.updated_at,
            "updated_by": config.updated_by.username if config.updated_by else "System Default",
        }

    def get(self, request, *args, **kwargs):
        from .models import PlatformSystemConfig
        config = PlatformSystemConfig.get_current()
        return Response(self._get_data(config), status=status.HTTP_200_OK)

    def post(self, request, *args, **kwargs):
        from .models import PlatformSystemConfig
        serializer = PlatformVideoConfigSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        config = PlatformSystemConfig.get_current()
        config.video_provider = data["video_provider"]
        if "jitsi_domain" in data and data["jitsi_domain"]:
            config.jitsi_domain = data["jitsi_domain"].strip()

        config.updated_by = request.user
        config.save()

        # Record audit log
        try:
            first_org = Organization.objects.order_by("id").first()
            if first_org:
                AuditLog.objects.create(
                    organization=first_org,
                    action=AuditAction.VIDEO_PROVIDER_UPDATED,
                    actor=request.user,
                    actor_id_snapshot=str(request.user.id),
                    object_type="PlatformSystemConfig",
                    object_id=str(config.pk),
                    metadata={
                        "video_provider": config.video_provider,
                        "jitsi_domain": config.jitsi_domain,
                    },
                )
        except Exception as exc:
            logger.warning("Failed to record VIDEO_PROVIDER_UPDATED audit log: %s", exc)

        return Response(self._get_data(config), status=status.HTTP_200_OK)


@extend_schema(
    summary="Submit Institutional Contact / Onboarding Inquiry",
    request=PlatformContactInquirySerializer,
    responses={
        201: OpenApiResponse(description="Inquiry received and dispatched."),
        503: OpenApiResponse(description="Email dispatch unavailable."),
    },
    tags=["platform-admin"],
)
class PlatformContactInquiryView(APIView):
    """Public endpoint for prospective academies and users to send support/onboarding inquiries."""

    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = [ContactInquiryRateThrottle]

    def post(self, request, *args, **kwargs):
        serializer = PlatformContactInquirySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        name = data["name"].strip()
        email = data["email"].strip()
        institution = data.get("institution", "").strip()
        message = data["message"].strip()

        from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "support@iqralms.org")
        superusers = list(
            User.objects.filter(is_superuser=True, is_active=True)
            .exclude(email="")
            .values_list("email", flat=True)
        )
        recipients = list(dict.fromkeys([from_email, *superusers]))

        subject = f"[Iqra LMS Inquiry] {institution or name} ({email})"
        body = (
            f"New institutional inquiry submitted via Iqra LMS Contact Portal:\n\n"
            f"Name: {name}\n"
            f"Email: {email}\n"
            f"Institution: {institution or 'Not specified'}\n\n"
            f"Message:\n{message}\n"
        )
        try:
            send_mail(
                subject=subject,
                message=body,
                from_email=from_email,
                recipient_list=recipients,
                fail_silently=False,
            )
        except Exception as exc:
            logger.error("Contact inquiry email send failed: %s", exc)
            return Response(
                {"detail": "Unable to dispatch your inquiry right now. Please try again later."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response(
            {
                "detail": "Thank you for reaching out. Your inquiry has been logged and sent to our institutional onboarding team.",
                "name": name,
                "email": email,
            },
            status=status.HTTP_201_CREATED,
        )


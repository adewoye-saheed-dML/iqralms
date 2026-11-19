"""Serializers for Platform Creator / Super Admin Command Center."""

import re
from decimal import Decimal
from rest_framework import serializers
from django.utils import timezone as dj_timezone

from accounts.models import User
from organizations.models import Organization, OrganizationRole, MembershipStatus
from .models import (
    PlatformSubscription,
    SubscriptionStatus,
    SubscriptionTier,
    SubscriberOnboardingDispatch,
    PlatformAnnouncement,
)
from .constants import SUBSCRIPTION_TIERS


class GuideVideoSerializer(serializers.Serializer):
    """Guide video item for subscriber onboarding."""

    id = serializers.CharField()
    title = serializers.CharField()
    description = serializers.CharField()
    duration = serializers.CharField()
    url = serializers.CharField()
    category = serializers.CharField()
    order = serializers.IntegerField()


class SystemHealthSerializer(serializers.Serializer):
    """System health metrics."""

    database = serializers.CharField()
    paystack = serializers.CharField()
    notifications = serializers.CharField()
    video_service = serializers.CharField()
    video_provider = serializers.CharField(required=False, default="jitsi")
    environment = serializers.CharField()


class PlatformOverviewSerializer(serializers.Serializer):
    """Executive KPI metrics for the platform creator."""

    total_academies = serializers.IntegerField()
    active_subscribers = serializers.IntegerField()
    trial_subscribers = serializers.IntegerField()
    past_due_subscribers = serializers.IntegerField()
    disabled_subscribers = serializers.IntegerField()
    expiring_soon_subscribers = serializers.IntegerField(required=False, default=0)
    total_users = serializers.IntegerField(required=False, default=0)
    active_users = serializers.IntegerField(required=False, default=0)
    new_users_7d = serializers.IntegerField(required=False, default=0)
    new_users_30d = serializers.IntegerField(required=False, default=0)
    users_by_role = serializers.DictField(required=False)
    total_students = serializers.IntegerField()
    total_teachers = serializers.IntegerField()
    total_completed_classes = serializers.IntegerField()
    mrr_usd = serializers.FloatField()
    mrr_ngn = serializers.FloatField()
    total_tuition_volume_usd = serializers.FloatField(required=False, default=0.0)
    total_tuition_volume_ngn = serializers.FloatField(required=False, default=0.0)
    paid_tuition_count = serializers.IntegerField(required=False, default=0)
    pending_tuition_count = serializers.IntegerField(required=False, default=0)
    failed_tuition_count = serializers.IntegerField(required=False, default=0)
    platform_gross_volume_usd = serializers.FloatField()
    platform_gross_volume_ngn = serializers.FloatField()
    pending_name_change_requests = serializers.IntegerField(required=False, default=0)
    failed_deliveries_24h = serializers.IntegerField(required=False, default=0)
    recent_webhooks_24h = serializers.IntegerField(required=False, default=0)
    tiers_distribution = serializers.DictField()
    system_health = SystemHealthSerializer()


class SubscriberDetailSerializer(serializers.Serializer):
    """Detailed view of an academy subscriber for the creator."""

    id = serializers.IntegerField()
    name = serializers.CharField()
    slug = serializers.CharField()
    timezone = serializers.CharField(allow_blank=True, required=False, default="UTC")
    owner_id = serializers.IntegerField(allow_null=True)
    owner_username = serializers.CharField(allow_blank=True)
    owner_email = serializers.CharField(allow_blank=True)
    owner_name = serializers.CharField(allow_blank=True)
    tier = serializers.CharField()
    tier_display = serializers.CharField()
    status = serializers.CharField()
    status_display = serializers.CharField()
    currency = serializers.CharField()
    monthly_price_usd = serializers.FloatField(allow_null=True)
    monthly_price_ngn = serializers.FloatField(allow_null=True)
    current_period_end = serializers.DateTimeField(allow_null=True)
    active_students_count = serializers.IntegerField()
    student_cap = serializers.IntegerField(allow_null=True)
    teachers_count = serializers.IntegerField()
    admins_count = serializers.IntegerField(required=False, default=0)
    parents_count = serializers.IntegerField(required=False, default=0)
    total_members_count = serializers.IntegerField(required=False, default=0)
    completed_classes_count = serializers.IntegerField(required=False, default=0)
    scheduled_classes_count = serializers.IntegerField(required=False, default=0)
    tuition_paid_ngn = serializers.FloatField(required=False, default=0.0)
    tuition_paid_usd = serializers.FloatField(required=False, default=0.0)
    tuition_payments_count = serializers.IntegerField(required=False, default=0)
    paystack_customer_code = serializers.CharField(allow_blank=True)
    paystack_subscription_code = serializers.CharField(allow_blank=True)
    paystack_subaccount_code = serializers.CharField(allow_blank=True)
    paystack_subaccount_usd_code = serializers.CharField(allow_blank=True, required=False, default="")
    has_paystack_subaccount = serializers.BooleanField(required=False, default=False)
    pending_name_change_request_name = serializers.CharField(allow_blank=True, required=False, default="")
    last_activity_at = serializers.DateTimeField(allow_null=True, required=False)
    is_active = serializers.BooleanField()
    onboarding_email_sent_at = serializers.DateTimeField(allow_null=True)
    created_at = serializers.DateTimeField()


class SubscriberSubscriptionManageSerializer(serializers.Serializer):
    """Payload to update an academy's platform subscription or perform creator rename."""

    action = serializers.ChoiceField(
        choices=["update_tier", "activate", "comp", "suspend", "extend_period", "rename"]
    )
    tier = serializers.ChoiceField(
        choices=SubscriptionTier.choices, required=False
    )
    status = serializers.ChoiceField(
        choices=SubscriptionStatus.choices, required=False
    )
    extension_days = serializers.IntegerField(required=False, min_value=1, max_value=365)
    name = serializers.CharField(required=False, allow_blank=False, max_length=120)
    notes = serializers.CharField(required=False, allow_blank=True, default="", max_length=1000)


class PlatformNameChangeRequestSerializer(serializers.Serializer):
    """Academy name change request presented in the Platform Creator Command Center."""

    id = serializers.IntegerField()
    organization_id = serializers.IntegerField()
    organization_slug = serializers.CharField()
    current_name = serializers.CharField()
    requested_name = serializers.CharField()
    reason = serializers.CharField(allow_blank=True)
    status = serializers.CharField()
    status_display = serializers.CharField()
    requested_by_username = serializers.CharField(allow_blank=True)
    requested_by_email = serializers.CharField(allow_blank=True)
    reviewed_by_username = serializers.CharField(allow_blank=True)
    review_notes = serializers.CharField(allow_blank=True)
    reviewed_at = serializers.DateTimeField(allow_null=True)
    subscription_status = serializers.CharField(allow_blank=True)
    subscription_tier = serializers.CharField(allow_blank=True)
    paystack_customer_code = serializers.CharField(allow_blank=True)
    created_at = serializers.DateTimeField()


class PlatformNameChangeRequestReviewSerializer(serializers.Serializer):
    """Payload for the platform creator to approve or reject an academy rename request."""

    action = serializers.ChoiceField(choices=["approve", "reject"])
    review_notes = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=1000
    )


class PlatformActivitySerializer(serializers.Serializer):
    """Unified notable platform activity event."""

    id = serializers.IntegerField()
    organization_id = serializers.IntegerField(allow_null=True)
    organization_name = serializers.CharField()
    action = serializers.CharField()
    action_display = serializers.CharField()
    category = serializers.CharField()
    actor_username = serializers.CharField()
    actor_email = serializers.CharField()
    object_type = serializers.CharField(allow_blank=True)
    object_id = serializers.CharField(allow_blank=True)
    request_id = serializers.CharField(allow_blank=True, required=False, default="")
    metadata = serializers.DictField()
    created_at = serializers.DateTimeField()


class PlatformUserMembershipSerializer(serializers.Serializer):
    """Compact academy membership summary attached to a platform user."""

    organization_id = serializers.IntegerField()
    organization_name = serializers.CharField()
    organization_slug = serializers.CharField()
    role = serializers.CharField()
    status = serializers.CharField()


class PlatformUserRecordSerializer(serializers.Serializer):
    """Platform-wide user account view for creator monitoring."""

    id = serializers.IntegerField()
    username = serializers.CharField()
    email = serializers.CharField(allow_blank=True)
    first_name = serializers.CharField(allow_blank=True)
    last_name = serializers.CharField(allow_blank=True)
    full_name = serializers.CharField(allow_blank=True)
    role = serializers.CharField()
    is_minor = serializers.BooleanField()
    is_active = serializers.BooleanField()
    is_staff = serializers.BooleanField()
    is_superuser = serializers.BooleanField()
    timezone = serializers.CharField(allow_blank=True)
    date_joined = serializers.DateTimeField()
    last_login = serializers.DateTimeField(allow_null=True)
    academies = PlatformUserMembershipSerializer(many=True)


class PlatformUsersSummarySerializer(serializers.Serializer):
    total = serializers.IntegerField()
    active = serializers.IntegerField()
    inactive = serializers.IntegerField()
    new_7d = serializers.IntegerField()
    by_role = serializers.DictField()


class PlatformUsersResponseSerializer(serializers.Serializer):
    summary = PlatformUsersSummarySerializer()
    results = PlatformUserRecordSerializer(many=True)


class PlatformPaymentRecordSerializer(serializers.Serializer):
    """Tuition payment transaction row for creator financial monitoring."""

    id = serializers.IntegerField()
    reference = serializers.CharField()
    organization_id = serializers.IntegerField()
    organization_name = serializers.CharField()
    organization_slug = serializers.CharField()
    student_username = serializers.CharField()
    student_email = serializers.CharField(allow_blank=True)
    payer_username = serializers.CharField()
    payer_email = serializers.CharField(allow_blank=True)
    amount = serializers.FloatField()
    currency = serializers.CharField()
    status = serializers.CharField()
    created_at = serializers.DateTimeField()
    paid_at = serializers.DateTimeField(allow_null=True)


class PlatformAtRiskSubscriptionSerializer(serializers.Serializer):
    """Subscription requiring creator attention (past due, disabled, or expiring soon)."""

    organization_id = serializers.IntegerField()
    organization_name = serializers.CharField()
    organization_slug = serializers.CharField()
    owner_email = serializers.CharField(allow_blank=True)
    owner_name = serializers.CharField(allow_blank=True)
    tier = serializers.CharField()
    status = serializers.CharField()
    currency = serializers.CharField()
    monthly_price_usd = serializers.FloatField(allow_null=True)
    monthly_price_ngn = serializers.FloatField(allow_null=True)
    current_period_end = serializers.DateTimeField(allow_null=True)
    days_remaining = serializers.IntegerField(allow_null=True)
    risk_reason = serializers.CharField()


class PlatformWebhookLogSerializer(serializers.Serializer):
    """Unified Paystack billing or tuition webhook processing record."""

    id = serializers.IntegerField()
    source = serializers.CharField()
    event_id = serializers.CharField()
    event_type = serializers.CharField()
    organization_name = serializers.CharField(allow_blank=True)
    summary = serializers.CharField(allow_blank=True)
    processed_at = serializers.DateTimeField()


class PlatformMoneySummarySerializer(serializers.Serializer):
    mrr_usd = serializers.FloatField()
    mrr_ngn = serializers.FloatField()
    active_subscriptions = serializers.IntegerField()
    pending_subscriptions = serializers.IntegerField()
    past_due_subscriptions = serializers.IntegerField()
    disabled_subscriptions = serializers.IntegerField()
    expiring_soon_count = serializers.IntegerField()
    tuition_paid_ngn = serializers.FloatField()
    tuition_paid_usd = serializers.FloatField()
    tuition_paid_count = serializers.IntegerField()
    tuition_pending_count = serializers.IntegerField()
    tuition_failed_count = serializers.IntegerField()


class PlatformMoneyResponseSerializer(serializers.Serializer):
    summary = PlatformMoneySummarySerializer()
    at_risk_subscriptions = PlatformAtRiskSubscriptionSerializer(many=True)
    payments = PlatformPaymentRecordSerializer(many=True)
    billing_webhooks = PlatformWebhookLogSerializer(many=True)


class PlatformDeliveryLogSerializer(serializers.Serializer):
    """Notification or invitation delivery outcome for system reliability monitoring."""

    id = serializers.IntegerField()
    source = serializers.CharField()
    organization_id = serializers.IntegerField(allow_null=True)
    organization_name = serializers.CharField(allow_blank=True)
    recipient = serializers.CharField(allow_blank=True)
    channel = serializers.CharField()
    provider = serializers.CharField(allow_blank=True)
    status = serializers.CharField()
    attempt_count = serializers.IntegerField()
    error_code = serializers.CharField(allow_blank=True)
    error_message = serializers.CharField(allow_blank=True)
    created_at = serializers.DateTimeField()


class PlatformSystemLogsSummarySerializer(serializers.Serializer):
    total_audit_logs_24h = serializers.IntegerField()
    security_events_24h = serializers.IntegerField()
    billing_webhooks_24h = serializers.IntegerField()
    tuition_webhooks_24h = serializers.IntegerField()
    failed_deliveries_24h = serializers.IntegerField()


class PlatformSystemLogsResponseSerializer(serializers.Serializer):
    summary = PlatformSystemLogsSummarySerializer()
    audit_logs = PlatformActivitySerializer(many=True)
    webhook_events = PlatformWebhookLogSerializer(many=True)
    delivery_logs = PlatformDeliveryLogSerializer(many=True)


class PlatformAcademyMemberSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    user_id = serializers.IntegerField()
    username = serializers.CharField()
    email = serializers.CharField(allow_blank=True)
    full_name = serializers.CharField(allow_blank=True)
    role = serializers.CharField()
    status = serializers.CharField()
    last_login = serializers.DateTimeField(allow_null=True)
    created_at = serializers.DateTimeField()


class PlatformAcademyDetailSerializer(serializers.Serializer):
    """Deep inspection payload for a single academy in the Creator Command Center."""

    id = serializers.IntegerField()
    name = serializers.CharField()
    slug = serializers.CharField()
    timezone = serializers.CharField(allow_blank=True)
    currency = serializers.CharField()
    is_active = serializers.BooleanField()
    video_provider = serializers.CharField(allow_blank=True)
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()
    owner_id = serializers.IntegerField(allow_null=True)
    owner_username = serializers.CharField(allow_blank=True)
    owner_email = serializers.CharField(allow_blank=True)
    owner_name = serializers.CharField(allow_blank=True)
    owner_last_login = serializers.DateTimeField(allow_null=True)
    tier = serializers.CharField()
    tier_display = serializers.CharField()
    status = serializers.CharField()
    status_display = serializers.CharField()
    monthly_price_usd = serializers.FloatField(allow_null=True)
    monthly_price_ngn = serializers.FloatField(allow_null=True)
    current_period_end = serializers.DateTimeField(allow_null=True)
    days_until_expiry = serializers.IntegerField(allow_null=True)
    paystack_customer_code = serializers.CharField(allow_blank=True)
    paystack_subscription_code = serializers.CharField(allow_blank=True)
    paystack_subaccount_code = serializers.CharField(allow_blank=True)
    paystack_subaccount_usd_code = serializers.CharField(allow_blank=True)
    active_students_count = serializers.IntegerField()
    inactive_students_count = serializers.IntegerField()
    student_cap = serializers.IntegerField(allow_null=True)
    teachers_count = serializers.IntegerField()
    admins_count = serializers.IntegerField()
    parents_count = serializers.IntegerField()
    total_members_count = serializers.IntegerField()
    completed_classes_count = serializers.IntegerField()
    scheduled_classes_count = serializers.IntegerField()
    cancelled_classes_count = serializers.IntegerField()
    tracks_count = serializers.IntegerField()
    pending_invitations_count = serializers.IntegerField()
    tuition_paid_ngn = serializers.FloatField()
    tuition_paid_usd = serializers.FloatField()
    tuition_paid_count = serializers.IntegerField()
    tuition_pending_count = serializers.IntegerField()
    tuition_failed_count = serializers.IntegerField()
    last_payment_at = serializers.DateTimeField(allow_null=True)
    members = PlatformAcademyMemberSerializer(many=True)
    recent_payments = PlatformPaymentRecordSerializer(many=True)
    recent_audit_logs = PlatformActivitySerializer(many=True)
    name_change_requests = PlatformNameChangeRequestSerializer(many=True)


class OnboardingEmailSendSerializer(serializers.Serializer):
    """Payload to trigger an onboarding guide email to a subscriber."""

    organization_id = serializers.IntegerField(required=False)
    recipient_email = serializers.EmailField(required=False)
    subject = serializers.CharField(
        required=False,
        default="Welcome to Iqra LMS: Complete Academy Setup Guide & Video Walkthroughs",
    )
    custom_message = serializers.CharField(
        required=False, allow_blank=True, default=""
    )
    include_all_videos = serializers.BooleanField(required=False, default=True)
    selected_video_ids = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )


class SubscriberOnboardingDispatchSerializer(serializers.ModelSerializer):
    """Model serializer for sent onboarding emails."""

    organization_name = serializers.CharField(source="organization.name", read_only=True)
    sent_by_username = serializers.CharField(source="sent_by.username", read_only=True)

    class Meta:
        model = SubscriberOnboardingDispatch
        fields = [
            "id",
            "organization",
            "organization_name",
            "recipient_email",
            "subject",
            "sent_by",
            "sent_by_username",
            "video_links",
            "custom_message",
            "created_at",
        ]
        read_only_fields = ["id", "created_at"]


class PlatformAnnouncementSerializer(serializers.ModelSerializer):
    """Model serializer for platform announcements."""

    created_by_username = serializers.CharField(source="created_by.username", read_only=True)

    class Meta:
        model = PlatformAnnouncement
        fields = [
            "id",
            "title",
            "message",
            "is_active",
            "level",
            "created_by",
            "created_by_username",
            "created_at",
        ]
        read_only_fields = ["id", "created_by", "created_at"]


_HOSTNAME_RE = re.compile(r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+$")


class PlatformVideoConfigSerializer(serializers.Serializer):
    """Serializer for platform-wide live video classroom provider configuration."""

    video_provider = serializers.ChoiceField(
        choices=["jitsi"],
        default="jitsi",
        help_text="Active video provider across all academies (jitsi).",
    )
    video_provider_display = serializers.CharField(read_only=True)
    jitsi_domain = serializers.CharField(
        required=False,
        default="meet.jit.si",
        max_length=255,
        help_text="Custom Jitsi VPS domain, e.g. meet.yourvps.com",
    )
    active_classroom_sessions_count = serializers.IntegerField(read_only=True)
    total_recorded_sessions_count = serializers.IntegerField(read_only=True)
    updated_at = serializers.DateTimeField(read_only=True)
    updated_by = serializers.CharField(read_only=True)

    def validate_jitsi_domain(self, value):
        cleaned = (value or "").strip()
        if cleaned and not _HOSTNAME_RE.match(cleaned):
            raise serializers.ValidationError("Enter a valid hostname (for example, meet.jit.si) without protocol or path.")
        return cleaned or "meet.jit.si"


class PlatformContactInquirySerializer(serializers.Serializer):
    """Public contact inquiry submission payload."""

    name = serializers.CharField(max_length=120)
    email = serializers.EmailField()
    institution = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")
    message = serializers.CharField(max_length=4000)

    @staticmethod
    def _reject_newlines(value: str, field_name: str) -> str:
        if "\r" in value or "\n" in value:
            raise serializers.ValidationError(f"{field_name} cannot contain line breaks.")
        return value.strip()

    def validate_name(self, value):
        return self._reject_newlines(value, "name")

    def validate_email(self, value):
        return self._reject_newlines(value, "email")

    def validate_institution(self, value):
        return self._reject_newlines(value, "institution")


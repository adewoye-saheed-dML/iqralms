"""Services for platform subscription management and webhook processing (Phase 9a)."""

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Tuple

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from rest_framework.exceptions import ValidationError as DRFValidationError

from payments.paystack import PaystackClient
from .constants import SUBSCRIPTION_TIERS, get_tier_plan_code
from .models import (
    BillingWebhookEvent,
    PlatformSubscription,
    SubscriptionStatus,
    SubscriptionTier,
)

logger = logging.getLogger(__name__)


def _parse_tx_metadata(raw_meta: Any) -> Dict[str, Any]:
    if isinstance(raw_meta, dict):
        return raw_meta
    if isinstance(raw_meta, str):
        import json

        try:
            parsed = json.loads(raw_meta)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def verify_and_activate_subscription_charge(
    subscription: PlatformSubscription,
    tx_data: Dict[str, Any],
    *,
    require_status: bool = True,
) -> Tuple[bool, str]:
    """Validate Paystack transaction payload against a subscription and activate if valid.

    Must be called inside transaction.atomic() with ``subscription`` locked via select_for_update().
    """
    tx_status = tx_data.get("status")
    if require_status:
        if str(tx_status or "").lower() != "success":
            return False, "status_mismatch"
    elif tx_status is not None and str(tx_status).lower() != "success":
        return False, "status_mismatch"

    meta = _parse_tx_metadata(tx_data.get("metadata"))
    meta_org_id = meta.get("organization_id")
    if meta_org_id is not None and str(meta_org_id) != str(subscription.organization_id):
        logger.error(
            "Subscription charge org mismatch for subscription %s: expected org %s, got %s",
            subscription.pk,
            subscription.organization_id,
            meta_org_id,
        )
        return False, "organization_mismatch"

    from .geo import get_client_country

    target_tier = subscription.pending_tier or subscription.tier
    tier_info = SUBSCRIPTION_TIERS.get(target_tier, {})

    usd_plan_code = get_tier_plan_code(target_tier, currency="USD")
    ngn_plan_code = get_tier_plan_code(target_tier, currency="NGN")
    if subscription.paystack_plan_code and subscription.paystack_plan_code == usd_plan_code:
        sub_currency = "USD"
    elif subscription.paystack_plan_code and subscription.paystack_plan_code == ngn_plan_code:
        sub_currency = "NGN"
    else:
        sub_currency = "NGN" if get_client_country(None, subscription.organization) == "NG" else "USD"

    paid_currency = str(tx_data.get("currency") or "").upper()
    if paid_currency != sub_currency:
        logger.error(
            "Subscription charge currency mismatch for subscription %s: expected %s, got %s",
            subscription.pk,
            sub_currency,
            paid_currency or "<missing>",
        )
        return False, "currency_mismatch"

    tier_price = tier_info.get("price_ngn") if sub_currency == "NGN" else tier_info.get("price_usd")
    expected_subunit = int(tier_price) * 100 if tier_price is not None else None
    if expected_subunit is not None and expected_subunit > 0:
        raw_amount = tx_data.get("amount")
        if raw_amount is None:
            logger.error(
                "Subscription charge missing amount for subscription %s (expected %s %s).",
                subscription.pk,
                expected_subunit,
                sub_currency,
            )
            return False, "amount_mismatch"
        try:
            paid_subunit = int(raw_amount)
        except (TypeError, ValueError):
            logger.error(
                "Subscription charge invalid amount %r for subscription %s.",
                raw_amount,
                subscription.pk,
            )
            return False, "invalid_amount"
        if paid_subunit < int(expected_subunit):
            logger.error(
                "Subscription charge amount mismatch for subscription %s: expected %s, got %s",
                subscription.pk,
                expected_subunit,
                paid_subunit,
            )
            return False, "amount_mismatch"

    if subscription.status != SubscriptionStatus.ACTIVE:
        subscription.status = SubscriptionStatus.ACTIVE
        if subscription.pending_tier:
            subscription.tier = subscription.pending_tier
            subscription.pending_tier = None
        customer_code = (
            tx_data.get("customer", {}).get("customer_code", "")
            if isinstance(tx_data.get("customer"), dict)
            else ""
        )
        if customer_code:
            subscription.paystack_customer_code = customer_code
        plan_obj = tx_data.get("plan_object") if isinstance(tx_data.get("plan_object"), dict) else {}
        sub_code = (
            tx_data.get("subscription_code")
            or plan_obj.get("subscription_code")
        )
        if sub_code:
            subscription.paystack_subscription_code = sub_code
        if not subscription.current_period_end:
            subscription.current_period_end = timezone.now() + timedelta(days=30)
        subscription.save()

        org = subscription.organization
        if not org.is_active:
            org.is_active = True
            org.save(update_fields=["is_active", "updated_at"])

    return True, "activated"


@transaction.atomic
def process_platform_subscription_charge_webhook(payload: Dict[str, Any]) -> Tuple[bool, str]:
    """Process a Paystack charge.* webhook tagged with metadata.type == 'platform_subscription'."""
    from payments.services import build_webhook_event_id

    event_type = payload.get("event")
    data = payload.get("data")
    if not isinstance(data, dict):
        return False, "invalid_payload"

    event_id = build_webhook_event_id(event_type, payload, data)
    if BillingWebhookEvent.objects.filter(event_id=event_id).exists():
        logger.info("Billing webhook event %s already processed; ignoring.", event_id)
        return True, "already_processed"

    if event_type == "charge.success":
        sub = _find_subscription_for_event(data)
        if sub:
            sub = PlatformSubscription.objects.select_for_update().filter(pk=sub.pk).first()
        if sub:
            ok, reason = verify_and_activate_subscription_charge(sub, data, require_status=False)
            if not ok:
                return False, reason
            logger.info(
                "Platform subscription %s activated via charge.success (ref=%s).",
                sub.pk,
                data.get("reference"),
            )

    try:
        with transaction.atomic():
            BillingWebhookEvent.objects.create(
                event_id=event_id,
                event_type=event_type or "unknown",
                payload=payload,
            )
    except IntegrityError:
        logger.info("Billing webhook event %s already recorded concurrently.", event_id)
        return True, "already_processed"
    return True, "processed"


def get_student_cap(organization) -> Optional[int]:
    """Return the student cap for the organization's subscription tier, or None if unlimited."""
    subscription = getattr(organization, "platform_subscription", None)
    if not subscription:
        # Default to starter tier cap if none exists yet
        return SUBSCRIPTION_TIERS["starter"]["student_cap"]
    tier = subscription.tier
    tier_info = SUBSCRIPTION_TIERS.get(tier, {})
    return tier_info.get("student_cap")


def get_active_student_count(organization) -> int:
    """Return the count of distinct active students in the organization."""
    from organizations.models import (
        EnrollmentStatus,
        MembershipStatus,
        OrganizationMembership,
        OrganizationRole,
        StudentEnrollment,
    )

    membership_student_ids = OrganizationMembership.objects.filter(
        organization=organization,
        role=OrganizationRole.STUDENT,
        status=MembershipStatus.ACTIVE,
    ).values_list("user_id", flat=True)
    enrollment_student_ids = StudentEnrollment.objects.filter(
        organization=organization,
        status=EnrollmentStatus.ACTIVE,
    ).values_list("user_id", flat=True)
    return len(set(membership_student_ids).union(set(enrollment_student_ids)))


def can_add_student(organization, additional_count: int = 1) -> bool:
    """Check if an organization can add additional_count student(s) under its tier cap.
    
    Returns True if unlimited (institutional tier) or if within student cap limit.
    """
    cap = get_student_cap(organization)
    if cap is None:
        return True
    current = get_active_student_count(organization)
    return (current + additional_count) <= cap


def get_student_cap_error_message(organization) -> str:
    """Generate the specific limit message required by the Phase 9 spec."""
    subscription = getattr(organization, "platform_subscription", None)
    tier = subscription.tier if subscription else "starter"
    tier_name = SUBSCRIPTION_TIERS.get(tier, {}).get("name", "Starter")
    return f"This academy has reached its student limit for the {tier_name} plan."


def check_can_add_student(organization, additional_count: int = 1) -> None:
    """Raise ValidationError if the organization has reached its student limit."""
    from django.core.exceptions import ValidationError
    if not can_add_student(organization, additional_count):
        raise ValidationError(
            {"organization": get_student_cap_error_message(organization)},
            code="student_cap_reached",
        )


import uuid
from organizations.models import OrganizationRole


def initialize_platform_subscription(
    organization,
    user,
    tier: str = "starter",
    currency: str = "NGN",
    callback_url: Optional[str] = None,
    client: Optional[PaystackClient] = None,
) -> Tuple[PlatformSubscription, Dict[str, Any]]:
    """Initialize first platform subscription payment via Paystack transaction/initialize with plan."""
    if tier == SubscriptionTier.INSTITUTIONAL or tier == "institutional":
        raise DRFValidationError("Institutional tier is sales-assisted and cannot be subscribed self-serve.")

    if tier not in SUBSCRIPTION_TIERS:
        raise DRFValidationError(f"Invalid tier: {tier}. Must be one of {list(SUBSCRIPTION_TIERS.keys())}.")

    # Guard against creating second subscriptions while one is active/past_due/not_renewing
    existing_sub = PlatformSubscription.objects.filter(organization=organization).first()
    if existing_sub and existing_sub.status in {
        SubscriptionStatus.ACTIVE,
        SubscriptionStatus.PAST_DUE,
        SubscriptionStatus.NOT_RENEWING,
    }:
        raise DRFValidationError(
            "This academy already has a subscription. Plan switching is not currently supported automatically."
        )

    currency = str(currency).upper()
    tier_info = SUBSCRIPTION_TIERS[tier]

    if currency == "USD":
        price_usd = tier_info.get("price_usd")
        if not price_usd:
            raise DRFValidationError("Selected tier has no payable USD rate configured.")
        amount_subunit = int(price_usd * 100)  # Cents
    else:
        price_ngn = tier_info.get("price_ngn")
        if not price_ngn:
            raise DRFValidationError("Selected tier has no payable rate configured.")
        amount_subunit = int(price_ngn * 100)  # Kobo

    # Server-authoritative plan code resolution: client cannot spoof plan code
    resolved_plan_code = get_tier_plan_code(tier, currency=currency)
    if not resolved_plan_code:
        raise DRFValidationError(f"No Paystack plan code is configured for tier '{tier}' in {currency}.")

    client = client or PaystackClient()
    reference = f"sub_{uuid.uuid4().hex[:16]}"

    metadata = {
        "organization_id": organization.pk,
        "organization_name": organization.name,
        "organization_slug": organization.slug,
        "tier": tier,
        "currency": currency,
        "type": "platform_subscription",
    }

    init_data = client.initialize_transaction(
        email=user.email,
        amount_kobo=amount_subunit,
        reference=reference,
        plan_code=resolved_plan_code,
        callback_url=callback_url,
        metadata=metadata,
        currency=currency,
    )

    with transaction.atomic():
        subscription = PlatformSubscription.objects.filter(organization=organization).first()
        if subscription:
            subscription.paystack_initialization_reference = reference
            subscription.paystack_plan_code = resolved_plan_code
            subscription.tier = tier
            subscription.pending_tier = None
            subscription.status = SubscriptionStatus.PENDING
            subscription.save()
        else:
            subscription = PlatformSubscription.objects.create(
                organization=organization,
                tier=tier,
                paystack_plan_code=resolved_plan_code,
                paystack_initialization_reference=reference,
                status=SubscriptionStatus.PENDING,
            )

    return subscription, init_data


def subscribe_organization(
    organization,
    user,
    tier: str = "starter",
    currency: str = "NGN",
    client: Optional[PaystackClient] = None,
) -> PlatformSubscription:
    """Subscribe an academy to a self-serve IqraLMS platform plan (starter, growth, professional)."""
    sub, _ = initialize_platform_subscription(
        organization=organization,
        user=user,
        tier=tier,
        currency=currency,
        client=client,
    )
    return sub


def create_institutional_subscription(
    organization,
    user=None,
) -> PlatformSubscription:
    """Manually provision an institutional platform subscription for an academy (sales-assisted)."""
    with transaction.atomic():
        subscription, _ = PlatformSubscription.objects.update_or_create(
            organization=organization,
            defaults={
                "tier": SubscriptionTier.INSTITUTIONAL,
                "paystack_plan_code": None,
                "paystack_customer_code": getattr(user, "email", "") if user else "",
                "status": SubscriptionStatus.ACTIVE,
            },
        )
        if not organization.is_active:
            organization.is_active = True
            organization.save(update_fields=["is_active", "updated_at"])

    return subscription



def _find_subscription_for_event(data: Dict[str, Any]) -> Optional[PlatformSubscription]:
    """Resolve a PlatformSubscription from a webhook event data object."""
    ref = data.get("reference")
    if ref:
        sub = PlatformSubscription.objects.filter(paystack_initialization_reference=ref).first()
        if sub:
            return sub

    subscription_code = data.get("subscription_code") or data.get("code")
    if subscription_code:
        sub = PlatformSubscription.objects.filter(paystack_subscription_code=subscription_code).first()
        if sub:
            return sub

    customer_code = data.get("customer", {}).get("customer_code")
    if customer_code:
        sub = PlatformSubscription.objects.filter(paystack_customer_code=customer_code).first()
        if sub:
            return sub

    org_id = data.get("metadata", {}).get("organization_id")
    if org_id:
        sub = PlatformSubscription.objects.filter(organization_id=org_id).first()
        if sub:
            return sub

    return None


@transaction.atomic
@transaction.atomic
def process_billing_webhook(payload: Dict[str, Any]) -> Tuple[bool, str]:
    """Process a Paystack platform subscription webhook event.

    Ensures at-most-once processing using BillingWebhookEvent.
    Returns (success, message).
    """
    from payments.services import build_webhook_event_id

    event_type = payload.get("event")
    data = payload.get("data")
    if not isinstance(data, dict):
        logger.warning("Billing webhook payload missing valid data object.")
        return False, "invalid_payload"

    event_id = build_webhook_event_id(event_type, payload, data)

    if BillingWebhookEvent.objects.filter(event_id=event_id).exists():
        logger.info("Billing webhook event %s already processed; ignoring.", event_id)
        return True, "already_processed"

    subscription = _find_subscription_for_event(data)
    if subscription:
        subscription = PlatformSubscription.objects.select_for_update().filter(pk=subscription.pk).first()

    if event_type == "subscription.create":
        subscription_code = data.get("subscription_code", "")
        email_token = data.get("email_token", "")
        customer_code = data.get("customer", {}).get("customer_code", "")

        if subscription:
            subscription.status = SubscriptionStatus.ACTIVE
            if subscription.pending_tier:
                subscription.tier = subscription.pending_tier
                subscription.pending_tier = None
            if subscription_code:
                subscription.paystack_subscription_code = subscription_code
            if email_token:
                subscription.paystack_email_token = email_token
            if customer_code:
                subscription.paystack_customer_code = customer_code
            subscription.save()
            if not subscription.organization.is_active:
                subscription.organization.is_active = True
                subscription.organization.save(update_fields=["is_active", "updated_at"])

    elif event_type == "invoice.create":
        # Informational: Paystack is about to attempt next charge
        logger.info("Invoice create event received for subscription %s", subscription)

    elif event_type == "invoice.update":
        # Charge succeeded; refresh current_period_end
        if subscription:
            next_payment = data.get("subscription", {}).get("next_payment_date") or data.get("period_end")
            if next_payment:
                dt = parse_datetime(next_payment)
                if dt:
                    subscription.current_period_end = dt
            if subscription.status == SubscriptionStatus.PAST_DUE:
                subscription.status = SubscriptionStatus.ACTIVE
            subscription.save()

    elif event_type == "invoice.payment_failed":
        # Start dunning: status = past_due.
        # DO NOT flip organization.is_active to False (Decision D-012)
        if subscription:
            subscription.status = SubscriptionStatus.PAST_DUE
            subscription.save(update_fields=["status", "updated_at"])
            logger.warning("Subscription %s past due; dunning alert active.", subscription.pk)

    elif event_type == "subscription.not_renew":
        if subscription:
            subscription.status = SubscriptionStatus.NOT_RENEWING
            subscription.save(update_fields=["status", "updated_at"])

    elif event_type == "subscription.disable":
        # Hard cutoff: status = disabled, and Organization.is_active = False
        if subscription:
            subscription.status = SubscriptionStatus.DISABLED
            subscription.save(update_fields=["status", "updated_at"])
            org = subscription.organization
            org.is_active = False
            org.save(update_fields=["is_active", "updated_at"])
            logger.warning("Subscription %s disabled; Organization %s deactivated.", subscription.pk, org.slug)

    try:
        with transaction.atomic():
            BillingWebhookEvent.objects.create(
                event_id=event_id,
                event_type=event_type or "unknown",
                payload=payload,
            )
    except IntegrityError:
        logger.info("Billing webhook event %s already recorded concurrently.", event_id)
        return True, "already_processed"
    return True, "processed"

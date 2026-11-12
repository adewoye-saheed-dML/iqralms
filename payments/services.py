"""Tuition payment services and webhook processor (Phase 9b)."""

import hashlib
import json
import logging
import uuid
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, Optional, Tuple

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.models import Role, User
from pricing.models import PricingAgreement
from .models import FamilyPayment, FamilyPaymentStatus, PaymentWebhookEvent
from .paystack import PaystackClient

logger = logging.getLogger(__name__)


def resolve_academy_subaccount(
    organization,
    bank_code: str,
    account_number: str,
    client: Optional[PaystackClient] = None,
    currency: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve bank details with Paystack without creating a subaccount."""
    client = client or PaystackClient()
    currency = (currency or getattr(organization, "currency", "USD") or "USD").upper()

    account_name = ""
    try:
        resolved = client.resolve_account_number(
            account_number=account_number,
            bank_code=bank_code,
        )
        account_name = resolved.get("account_name", "")
    except Exception as exc:
        if currency != "NGN":
            logger.info("Non-NGN bank resolution skipped for %s (%s): %s", bank_code, currency, exc)
            account_name = organization.name
        else:
            raise

    if not account_name:
        if currency != "NGN":
            account_name = organization.name
        else:
            raise ValidationError("Could not resolve account name with Paystack.")

    return {
        "account_name": account_name,
        "bank_code": bank_code,
        "account_number": account_number,
        "currency": currency,
    }


def confirm_academy_subaccount(
    organization,
    bank_code: str,
    account_number: str,
    business_name: Optional[str] = None,
    client: Optional[PaystackClient] = None,
    currency: Optional[str] = None,
) -> Dict[str, Any]:
    """Re-resolve bank details and create a Paystack subaccount for an academy."""
    client = client or PaystackClient()
    business_name = business_name or organization.name
    currency = (currency or getattr(organization, "currency", "USD") or "USD").upper()

    account_name = ""
    try:
        resolved = client.resolve_account_number(
            account_number=account_number,
            bank_code=bank_code,
        )
        account_name = resolved.get("account_name", "")
    except Exception as exc:
        if currency != "NGN":
            logger.info("Non-NGN bank resolution skipped during confirmation (%s, %s): %s", bank_code, currency, exc)
            account_name = business_name
        else:
            raise

    if not account_name:
        if currency != "NGN":
            account_name = business_name
        else:
            raise ValidationError("Could not resolve account name with Paystack upon confirmation.")

    subaccount_data = client.create_subaccount(
        business_name=business_name,
        settlement_bank=bank_code,
        account_number=account_number,
        percentage_charge=0.0,  # 0% platform commission (Decision D-011)
        description=f"Tuition settlement subaccount for {business_name} ({currency})",
        currency=currency,
    )
    subaccount_code = subaccount_data.get("subaccount_code")
    if not subaccount_code:
        raise ValidationError("Paystack did not return a subaccount code.")

    update_fields = ["updated_at"]
    if currency == "USD":
        organization.paystack_subaccount_usd_code = subaccount_code
        update_fields.append("paystack_subaccount_usd_code")
        if (organization.currency or "").upper() == "USD" or not organization.paystack_subaccount_code:
            organization.paystack_subaccount_code = subaccount_code
            update_fields.append("paystack_subaccount_code")
    else:
        organization.paystack_subaccount_code = subaccount_code
        update_fields.append("paystack_subaccount_code")

    organization.save(update_fields=update_fields)

    return {
        "account_name": account_name,
        "subaccount_code": subaccount_code,
        "bank_code": bank_code,
        "account_number": account_number,
        "currency": currency,
    }


def get_academy_subaccount_status(
    organization,
    client: Optional[PaystackClient] = None,
    currency: Optional[str] = None,
) -> Dict[str, Any]:
    """Retrieve existing subaccount status for an academy."""
    currency = (currency or getattr(organization, "currency", "NGN") or "NGN").upper()
    subaccount_code = organization.get_paystack_subaccount_code(currency)
    if not subaccount_code and currency != "USD":
        subaccount_code = organization.paystack_subaccount_code

    if not subaccount_code:
        return {
            "is_configured": False,
            "subaccount_code": None,
            "subaccount_usd_code": organization.paystack_subaccount_usd_code,
            "account_name": None,
            "bank_code": None,
            "account_number": None,
            "currency": currency,
        }

    client = client or PaystackClient()
    account_name = ""
    bank_code = ""
    account_number = ""

    try:
        data = client.fetch_subaccount(subaccount_code)
        account_name = data.get("account_name", "")
        bank_code = data.get("settlement_bank", "")
        account_number = data.get("account_number", "")
    except Exception as exc:
        logger.warning("Failed to fetch subaccount details from Paystack for %s: %s", subaccount_code, exc)

    return {
        "is_configured": True,
        "subaccount_code": subaccount_code,
        "subaccount_usd_code": organization.paystack_subaccount_usd_code,
        "account_name": account_name,
        "bank_code": bank_code,
        "account_number": account_number,
        "currency": currency,
    }


def initialize_family_payment(
    payer: User,
    student: User,
    pricing_agreement: PricingAgreement,
    callback_url: Optional[str] = None,
    client: Optional[PaystackClient] = None,
) -> Tuple[FamilyPayment, Dict[str, Any]]:
    """Initialize a tuition payment for a student."""
    if payer.is_minor:
        raise PermissionDenied("Minor students cannot initiate payments.")

    if student.role != Role.STUDENT:
        raise ValidationError("Target must be a student.")

    if pricing_agreement.student_id != student.pk:
        raise ValidationError("Pricing agreement does not belong to this student.")

    organization = pricing_agreement.organization
    if not organization:
        raise ValidationError("Pricing agreement has no associated organization.")

    currency = getattr(pricing_agreement, "currency", None) or getattr(organization, "currency", None) or "NGN"
    currency = currency.strip().upper() if currency else "NGN"

    # Match currency to appropriate subaccount code
    subaccount_code = organization.get_paystack_subaccount_code(currency)
    if not subaccount_code:
        if currency == "USD" and organization.paystack_subaccount_code and (organization.currency or "").upper() != "USD":
            raise ValidationError("Academy has not configured a USD settlement bank account for Dollar tuition payments.")
        subaccount_code = organization.paystack_subaccount_code

    if not subaccount_code:
        raise ValidationError("Academy has not configured bank details for tuition collection yet.")

    amount = pricing_agreement.agreed_rate
    if amount <= Decimal("0"):
        raise ValidationError("Pricing agreement has no payable rate.")

    client = client or PaystackClient()
    reference = f"iqra_{uuid.uuid4().hex[:16]}"
    amount_subunit = int(amount * 100)

    payment = FamilyPayment.objects.create(
        student=student,
        organization=organization,
        initiated_by=payer,
        pricing_agreement=pricing_agreement,
        amount=amount,
        currency=currency,
        paystack_reference=reference,
        status=FamilyPaymentStatus.PENDING,
    )

    try:
        init_kwargs = {
            "email": payer.email,
            "amount_kobo": amount_subunit,
            "reference": reference,
            "bearer": "subaccount",  # Academy absorbs fees out of settlement (Decision D-009)
            "callback_url": callback_url,
            "currency": currency,
            "metadata": {
                "payment_id": payment.pk,
                "student_id": student.pk,
                "organization_id": organization.pk,
            },
        }
        if subaccount_code:
            init_kwargs["subaccount"] = subaccount_code

        init_data = client.initialize_transaction(**init_kwargs)
    except Exception as exc:
        payment.status = FamilyPaymentStatus.FAILED
        payment.save(update_fields=["status"])
        raise

    return payment, init_data


def verify_family_payment(reference: str, client: Optional[PaystackClient] = None) -> Dict[str, Any]:
    """Verify payment status on Paystack for immediate redirect feedback.

    Does not move the record to 'paid' itself — charge.success webhook alone does that.
    """
    client = client or PaystackClient()
    return client.verify_transaction(reference)


def build_webhook_event_id(event_type: Optional[str], payload: Dict[str, Any], data: Dict[str, Any]) -> str:
    """Build a deterministic webhook event identifier within the 100-char DB limit."""
    raw_id = payload.get("id") or data.get("id")
    if raw_id:
        candidate = str(raw_id).strip()
        if len(candidate) <= 100:
            return candidate
        digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:32]
        return f"id_{digest}"

    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:24]
    ref = str(data.get("reference") or data.get("subscription_code") or "no_ref")
    prefix = f"{event_type or 'event'}_{ref}"[: 100 - len(digest) - 1]
    return f"{prefix}_{digest}"


def _record_payment_webhook_event(event_id: str, event_type: str, payload: Dict[str, Any]) -> bool:
    """Persist a PaymentWebhookEvent safely under concurrent delivery. Returns False on duplicate."""
    try:
        with transaction.atomic():
            PaymentWebhookEvent.objects.create(
                event_id=event_id,
                event_type=event_type or "unknown",
                payload=payload,
            )
        return True
    except IntegrityError:
        logger.info("Tuition webhook event %s already recorded concurrently.", event_id)
        return False


@transaction.atomic
def process_tuition_webhook(payload: Dict[str, Any]) -> Tuple[bool, str]:
    """Process Paystack tuition webhook event.

    Ensures at-most-once processing:
    - Only charge.success moves FamilyPayment to paid.
    - If reference not matched, logs and exits without creating payment records.
    - Re-delivery is idempotent and concurrent-safe.
    """
    event_type = payload.get("event")
    data = payload.get("data")
    if not isinstance(data, dict):
        logger.warning("Tuition webhook payload missing valid data object.")
        return False, "invalid_payload"

    event_id = build_webhook_event_id(event_type, payload, data)

    if PaymentWebhookEvent.objects.filter(event_id=event_id).exists():
        logger.info("Tuition webhook event %s already processed; ignoring.", event_id)
        return True, "already_processed"

    reference = data.get("reference")
    if not reference:
        logger.warning("Tuition webhook missing transaction reference.")
        return False, "missing_reference"

    payment = FamilyPayment.objects.select_for_update().filter(paystack_reference=reference).first()
    if not payment:
        logger.warning("No FamilyPayment found for reference '%s'. Exiting without creating record.", reference)
        if not _record_payment_webhook_event(event_id, event_type, payload):
            return True, "already_processed"
        return False, "payment_not_found"

    if event_type == "charge.success":
        if payment.status == FamilyPaymentStatus.PAID:
            logger.info("Payment %s already marked paid; idempotent return.", payment.pk)
        else:
            tx_status = data.get("status")
            if tx_status is not None and str(tx_status).lower() != "success":
                logger.warning("Tuition webhook charge.success has non-success status '%s'.", tx_status)
                return False, "status_mismatch"

            paid_amount = data.get("amount")
            paid_currency = data.get("currency")
            expected_subunit = int((payment.amount * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            if paid_amount is not None:
                try:
                    paid_subunit = int(paid_amount)
                except (TypeError, ValueError):
                    logger.error("Invalid webhook amount %r for payment %s", paid_amount, payment.pk)
                    return False, "invalid_amount"
                if paid_subunit < expected_subunit:
                    logger.error(
                        "Webhook amount mismatch for payment %s: expected %s, got %s",
                        payment.pk, expected_subunit, paid_subunit,
                    )
                    return False, "amount_mismatch"
            if paid_currency and str(paid_currency).upper() != (payment.currency or "").upper():
                logger.error(
                    "Webhook currency mismatch for payment %s: expected %s, got %s",
                    payment.pk, payment.currency, paid_currency,
                )
                return False, "currency_mismatch"

            payment.status = FamilyPaymentStatus.PAID
            payment.paid_at = timezone.now()
            payment.raw_webhook_payload = payload
            payment.save()
            logger.info("Payment %s marked paid via charge.success webhook.", payment.pk)

    elif event_type == "charge.failed":
        if payment.status == FamilyPaymentStatus.PENDING:
            payment.status = FamilyPaymentStatus.FAILED
            payment.save(update_fields=["status"])
            logger.info("Payment %s marked failed via webhook.", payment.pk)

    if not _record_payment_webhook_event(event_id, event_type, payload):
        return True, "already_processed"
    return True, "processed"

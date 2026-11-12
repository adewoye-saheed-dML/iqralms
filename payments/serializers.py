"""Serializers for tuition payments and subaccount onboarding (Phase 9b)."""

from rest_framework import serializers

from .models import FamilyPayment


class SubaccountResolveSerializer(serializers.Serializer):
    """Payload to resolve an academy's settlement bank details."""

    organization_id = serializers.IntegerField(required=True)
    bank_code = serializers.CharField(required=True, max_length=50)
    account_number = serializers.CharField(required=True, max_length=34)
    currency = serializers.CharField(required=False, allow_blank=True, default="", max_length=10)


class SubaccountResolveResponseSerializer(serializers.Serializer):
    """Response returned upon resolving bank account name."""

    account_name = serializers.CharField()
    bank_code = serializers.CharField()
    account_number = serializers.CharField()
    currency = serializers.CharField(required=False, default="USD")


class SubaccountConfirmSerializer(serializers.Serializer):
    """Payload to confirm and create an academy's settlement subaccount."""

    organization_id = serializers.IntegerField(required=True)
    bank_code = serializers.CharField(required=True, max_length=50)
    account_number = serializers.CharField(required=True, max_length=34)
    business_name = serializers.CharField(required=False, allow_blank=True, default="")
    currency = serializers.CharField(required=False, allow_blank=True, default="", max_length=10)


class SubaccountSetupResponseSerializer(serializers.Serializer):
    """Response after resolving and creating subaccount."""

    account_name = serializers.CharField()
    subaccount_code = serializers.CharField()
    bank_code = serializers.CharField()
    account_number = serializers.CharField()
    currency = serializers.CharField(required=False, default="USD")


class SubaccountStatusResponseSerializer(serializers.Serializer):
    """Status of an academy's settlement subaccount configuration."""

    is_configured = serializers.BooleanField()
    subaccount_code = serializers.CharField(allow_null=True, required=False)
    subaccount_usd_code = serializers.CharField(allow_null=True, required=False)
    account_name = serializers.CharField(allow_null=True, required=False)
    bank_code = serializers.CharField(allow_null=True, required=False)
    account_number = serializers.CharField(allow_null=True, required=False)
    currency = serializers.CharField(required=False, default="USD")


class PaymentInitializeSerializer(serializers.Serializer):
    """Payload to initiate a tuition payment."""

    pricing_agreement_id = serializers.IntegerField(required=False, default=None)
    organization_id = serializers.IntegerField(required=False, default=None)
    student_id = serializers.IntegerField(required=False, default=None)
    callback_url = serializers.URLField(required=False, allow_blank=True, default=None)

    def validate_callback_url(self, value):
        if value:
            normalized = value.strip()
            if not normalized.startswith(("http://", "https://")):
                raise serializers.ValidationError("callback_url must be an http:// or https:// URL.")
            return normalized
        return None


class PaymentInitializeResponseSerializer(serializers.Serializer):
    """Response returned upon successful payment initialization."""

    payment_id = serializers.IntegerField()
    reference = serializers.CharField()
    amount = serializers.DecimalField(max_digits=10, decimal_places=2)
    currency = serializers.CharField()
    authorization_url = serializers.URLField(required=False)
    access_code = serializers.CharField(required=False)


class FamilyPaymentSerializer(serializers.ModelSerializer):
    """Detailed view of a family tuition payment."""

    student_name = serializers.CharField(source="student.get_full_name", read_only=True)
    student_username = serializers.CharField(source="student.username", read_only=True)
    organization_name = serializers.CharField(source="organization.name", read_only=True)
    initiated_by_username = serializers.CharField(source="initiated_by.username", read_only=True)

    class Meta:
        model = FamilyPayment
        fields = [
            "id",
            "student",
            "student_username",
            "student_name",
            "organization",
            "organization_name",
            "initiated_by",
            "initiated_by_username",
            "pricing_agreement",
            "amount",
            "currency",
            "paystack_reference",
            "status",
            "created_at",
            "paid_at",
        ]
        read_only_fields = fields


class PaystackWebhookPayloadSerializer(serializers.Serializer):
    """Generic schema for Paystack webhook events."""

    event = serializers.CharField()
    data = serializers.DictField()


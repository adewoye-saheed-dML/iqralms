"""Tests for Platform Creator / Super Admin Command Center (Phase 9/Creator Dashboard)."""

from datetime import timedelta
from unittest.mock import patch
from django.core import mail
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone as dj_timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Role, User
from audit_logs.models import AuditAction, AuditLog
from billing.models import (
    PlatformAnnouncement,
    PlatformSubscription,
    SubscriberOnboardingDispatch,
    SubscriptionStatus,
    SubscriptionTier,
)
from organizations.models import (
    MembershipStatus,
    Organization,
    OrganizationMembership,
    OrganizationRole,
    StudentEnrollment,
)


class PlatformAdminTests(TestCase):
    def setUp(self):
        self.client = APIClient()

        # 1. Superuser / Creator Admin
        self.superadmin = User.objects.create_superuser(
            username="platform_creator",
            email="creator@iqralms.com",
            password="StrongPassword123!",
            role="owner",
            timezone="UTC",
        )

        # 2. Regular academy owner (not superuser)
        self.regular_owner = User.objects.create_user(
            username="regular_owner",
            email="owner@academy.com",
            password="StrongPassword123!",
            role=Role.OWNER,
            timezone="UTC",
        )

        # 3. Regular student
        self.student_user = User.objects.create_user(
            username="student_user",
            email="student@academy.com",
            password="StrongPassword123!",
            role=Role.STUDENT,
            timezone="UTC",
        )

        # 4. Academy 1 with Active Subscription
        self.org1 = Organization.objects.create(
            name="Al-Noor Academy",
            slug="al-noor",
            timezone="UTC",
            currency="USD",
            is_active=True,
        )
        OrganizationMembership.objects.create(
            organization=self.org1,
            user=self.regular_owner,
            role=OrganizationRole.OWNER,
            status=MembershipStatus.ACTIVE,
        )
        self.sub1 = PlatformSubscription.objects.create(
            organization=self.org1,
            tier=SubscriptionTier.GROWTH,
            status=SubscriptionStatus.ACTIVE,
            current_period_end=dj_timezone.now() + timedelta(days=20),
        )

        # Add student enrollment to org1
        StudentEnrollment.objects.create(
            organization=self.org1,
            user=self.student_user,
            status="active",
        )

        # 5. Academy 2 with Pending Subscription
        self.org2 = Organization.objects.create(
            name="Al-Hikmah Academy",
            slug="al-hikmah",
            timezone="UTC",
            currency="NGN",
            is_active=True,
        )
        self.sub2 = PlatformSubscription.objects.create(
            organization=self.org2,
            tier=SubscriptionTier.STARTER,
            status=SubscriptionStatus.PENDING,
        )

        # Add Audit log
        AuditLog.objects.create(
            organization=self.org1,
            actor=self.regular_owner,
            action=AuditAction.ORGANIZATION_CREATED,
            object_type="Organization",
            object_id=str(self.org1.id),
        )

    def test_unauthenticated_cannot_access_platform_admin(self):
        resp = self.client.get("/api/platform-admin/overview/")
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_regular_user_cannot_access_platform_admin(self):
        self.client.force_authenticate(user=self.student_user)
        resp = self.client.get("/api/platform-admin/overview/")
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_regular_academy_owner_without_staff_cannot_access(self):
        self.client.force_authenticate(user=self.regular_owner)
        resp = self.client.get("/api/platform-admin/overview/")
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_superadmin_can_retrieve_overview_kpis(self):
        self.client.force_authenticate(user=self.superadmin)
        resp = self.client.get("/api/platform-admin/overview/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.json()

        self.assertEqual(data["total_academies"], 2)
        self.assertEqual(data["active_subscribers"], 1)
        self.assertEqual(data["trial_subscribers"], 1)
        self.assertEqual(data["total_students"], 1)
        self.assertIn("mrr_usd", data)
        self.assertIn("system_health", data)
        self.assertEqual(data["system_health"]["database"], "operational")

    def test_superadmin_can_list_and_filter_subscribers(self):
        self.client.force_authenticate(user=self.superadmin)
        resp = self.client.get("/api/platform-admin/subscribers/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.json()
        self.assertEqual(len(data), 2)

        # Filter by status
        resp_filtered = self.client.get("/api/platform-admin/subscribers/?status=active")
        self.assertEqual(resp_filtered.status_code, status.HTTP_200_OK)
        filtered_data = resp_filtered.json()
        self.assertEqual(len(filtered_data), 1)
        self.assertEqual(filtered_data[0]["slug"], "al-noor")
        self.assertEqual(filtered_data[0]["tier"], "growth")
        self.assertEqual(filtered_data[0]["active_students_count"], 1)

    def test_superadmin_can_manage_subscriber_subscription(self):
        self.client.force_authenticate(user=self.superadmin)

        # Comp subscription (extend 365 days and activate)
        resp = self.client.post(
            f"/api/platform-admin/subscribers/{self.org2.id}/manage/",
            {"action": "comp"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.sub2.refresh_from_db()
        self.assertEqual(self.sub2.status, SubscriptionStatus.ACTIVE)
        self.assertIsNotNone(self.sub2.current_period_end)

        # Update tier to professional
        resp_tier = self.client.post(
            f"/api/platform-admin/subscribers/{self.org2.id}/manage/",
            {"action": "update_tier", "tier": "professional"},
            format="json",
        )
        self.assertEqual(resp_tier.status_code, status.HTTP_200_OK)
        self.sub2.refresh_from_db()
        self.assertEqual(self.sub2.tier, SubscriptionTier.PROFESSIONAL)

    def test_superadmin_can_view_notable_activities(self):
        self.client.force_authenticate(user=self.superadmin)
        resp = self.client.get("/api/platform-admin/activities/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.json()
        self.assertGreaterEqual(len(data), 1)
        self.assertEqual(data[0]["action"], "organization.created")
        self.assertEqual(data[0]["category"], "Academies")

    def test_superadmin_can_send_onboarding_guide_email(self):
        self.client.force_authenticate(user=self.superadmin)
        mail.outbox.clear()

        resp = self.client.post(
            "/api/platform-admin/send-onboarding-email/",
            {
                "organization_id": self.org1.id,
                "custom_message": "Welcome Ustadh! Let us know if you need any assistance getting started.",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.json()
        self.assertEqual(data["recipient"], "owner@academy.com")
        self.assertEqual(data["videos_included_count"], 5)

        # Verify email was sent
        self.assertEqual(len(mail.outbox), 1)
        sent_email = mail.outbox[0]
        self.assertIn("owner@academy.com", sent_email.to)
        self.assertIn("Iqra LMS", sent_email.subject)
        self.assertIn("Academy Setup &amp; Custom Branding", sent_email.body)

        # Verify database records
        self.sub1.refresh_from_db()
        self.assertIsNotNone(self.sub1.onboarding_email_sent_at)
        self.assertEqual(SubscriberOnboardingDispatch.objects.count(), 1)

    def test_superadmin_can_create_and_list_announcements(self):
        self.client.force_authenticate(user=self.superadmin)

        resp = self.client.post(
            "/api/platform-admin/announcements/",
            {
                "title": "Platform Maintenance Scheduled",
                "message": "We will be rolling out recitation video recording upgrades on Sunday at 02:00 UTC.",
                "level": "info",
                "is_active": True,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(PlatformAnnouncement.objects.count(), 1)

        resp_list = self.client.get("/api/platform-admin/announcements/")
        self.assertEqual(resp_list.status_code, status.HTTP_200_OK)
        self.assertEqual(len(resp_list.json()), 1)

    def test_superadmin_can_get_and_update_video_provider_config(self):
        self.client.force_authenticate(user=self.superadmin)

        # 1. Get default video provider config
        resp = self.client.get("/api/platform-admin/video-provider/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.json()
        self.assertEqual(data["video_provider"], "jitsi")
        self.assertEqual(data["jitsi_domain"], "meet.jit.si")

        # 2. Platform owner configures Jitsi with custom self-hosted domain
        update_resp = self.client.post(
            "/api/platform-admin/video-provider/",
            {
                "video_provider": "jitsi",
                "jitsi_domain": "meet.quranvps.com",
            },
            format="json",
        )
        self.assertEqual(update_resp.status_code, status.HTTP_200_OK)
        updated_data = update_resp.json()
        self.assertEqual(updated_data["video_provider"], "jitsi")
        self.assertEqual(updated_data["jitsi_domain"], "meet.quranvps.com")

    def test_regular_owner_cannot_access_platform_video_provider_config(self):
        self.client.force_authenticate(user=self.regular_owner)
        resp = self.client.get("/api/platform-admin/video-provider/")
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

        post_resp = self.client.post(
            "/api/platform-admin/video-provider/",
            {"video_provider": "jitsi"},
            format="json",
        )
        self.assertEqual(post_resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_student_counting_combines_memberships_and_enrollments_without_duplicates(self):
        """Verify platform overview and subscribers list count registered/enrolled students accurately."""
        self.client.force_authenticate(user=self.superadmin)

        # In setUp:
        # org1 has self.student_user in StudentEnrollment (no membership). Count org1 = 1.
        # org2 has 0 students.
        # Overview total_students = 1.

        # 1. Add a student to org2 via OrganizationMembership only (e.g. invited / accepted invite)
        student_member_only = User.objects.create_user(
            username="stud_member_only",
            email="stud_member@academy.com",
            password="StrongPassword123!",
            role=Role.STUDENT,
            timezone="UTC",
        )
        OrganizationMembership.objects.create(
            organization=self.org2,
            user=student_member_only,
            role=OrganizationRole.STUDENT,
            status=MembershipStatus.ACTIVE,
        )

        resp = self.client.get("/api/platform-admin/overview/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        # Should now count 2 students (1 in org1 via enrollment, 1 in org2 via membership)
        self.assertEqual(resp.json()["total_students"], 2)

        # 2. Add OrganizationMembership for student_user in org1 (now in both StudentEnrollment and OrganizationMembership)
        OrganizationMembership.objects.create(
            organization=self.org1,
            user=self.student_user,
            role=OrganizationRole.STUDENT,
            status=MembershipStatus.ACTIVE,
        )

        resp = self.client.get("/api/platform-admin/overview/")
        # Still exactly 2: student_user must not be double-counted in org1
        self.assertEqual(resp.json()["total_students"], 2)

        # 3. Add second track enrollment for student_user in org1
        from curriculum.models import Track
        track2 = Track.objects.create(
            organization=self.org1,
            name="Tajweed Advanced",
            slug="tajweed-adv",
        )
        StudentEnrollment.objects.create(
            organization=self.org1,
            user=self.student_user,
            track=track2,
            status="active",
        )

        resp = self.client.get("/api/platform-admin/overview/")
        # Still exactly 2: multiple subject enrollments for one student in an academy must not duplicate count
        self.assertEqual(resp.json()["total_students"], 2)

        # 4. Check subscribers list endpoint reflects exact active student counts per subscriber
        resp_subscribers = self.client.get("/api/platform-admin/subscribers/")
        self.assertEqual(resp_subscribers.status_code, status.HTTP_200_OK)
        subs = {s["slug"]: s for s in resp_subscribers.json()}
        self.assertEqual(subs["al-noor"]["active_students_count"], 1)
        self.assertEqual(subs["al-hikmah"]["active_students_count"], 1)

    @patch("billing.platform_admin_views.send_mail", side_effect=RuntimeError("SMTP down"))
    def test_onboarding_email_failure_returns_503_and_does_not_record_dispatch(self, _mock_mail):
        self.client.force_authenticate(user=self.superadmin)
        resp = self.client.post(
            "/api/platform-admin/send-onboarding-email/",
            {"organization_id": self.org1.pk, "include_all_videos": True},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(SubscriberOnboardingDispatch.objects.filter(organization=self.org1).count(), 0)
        self.sub1.refresh_from_db()
        self.assertIsNone(self.sub1.onboarding_email_sent_at)

    def test_activities_rejects_non_integer_limit(self):
        self.client.force_authenticate(user=self.superadmin)
        resp = self.client.get("/api/platform-admin/activities/?limit=abc")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_contact_inquiry_rejects_newlines_and_throttles(self):
        cache.clear()
        bad_resp = self.client.post(
            "/api/contact/",
            {
                "name": "Malicious\r\nBcc: victim@example.com",
                "email": "attacker@example.com",
                "institution": "Test",
                "message": "Hello",
            },
            format="json",
        )
        self.assertEqual(bad_resp.status_code, status.HTTP_400_BAD_REQUEST)

        cache.clear()
        for _ in range(5):
            ok_resp = self.client.post(
                "/api/contact/",
                {
                    "name": "Prospective Dean",
                    "email": "dean@madrasa.org",
                    "institution": "Madrasa",
                    "message": "Interested in onboarding.",
                },
                format="json",
            )
            self.assertEqual(ok_resp.status_code, status.HTTP_201_CREATED)

        throttled = self.client.post(
            "/api/contact/",
            {
                "name": "Prospective Dean",
                "email": "dean@madrasa.org",
                "institution": "Madrasa",
                "message": "Sixth attempt.",
            },
            format="json",
        )
        self.assertEqual(throttled.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        cache.clear()

    @patch("billing.platform_admin_views.send_mail", side_effect=RuntimeError("SMTP unavailable"))
    def test_contact_inquiry_returns_503_on_mail_failure(self, _mock_mail):
        cache.clear()
        resp = self.client.post(
            "/api/contact/",
            {
                "name": "Prospective Dean",
                "email": "dean@madrasa.org",
                "institution": "Madrasa",
                "message": "Interested in onboarding.",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        cache.clear()

    def test_non_platform_admin_cannot_list_or_review_name_change_requests(self):
        from organizations.models import OrganizationNameChangeRequest

        req = OrganizationNameChangeRequest.objects.create(
            organization=self.org1,
            current_name=self.org1.name,
            requested_name="Al-Noor International Academy",
            reason="Registered legal name update",
            requested_by=self.regular_owner,
        )

        self.client.force_authenticate(user=self.regular_owner)
        list_resp = self.client.get("/api/platform-admin/name-change-requests/")
        self.assertEqual(list_resp.status_code, status.HTTP_403_FORBIDDEN)

        review_resp = self.client.post(
            f"/api/platform-admin/name-change-requests/{req.id}/review/",
            {"action": "approve"},
            format="json",
        )
        self.assertEqual(review_resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_superadmin_can_approve_academy_name_change_request(self):
        from organizations.models import NameChangeRequestStatus, OrganizationNameChangeRequest

        req = OrganizationNameChangeRequest.objects.create(
            organization=self.org1,
            current_name=self.org1.name,
            requested_name="Al-Noor International Academy",
            reason="Rebranding after charity registration.",
            requested_by=self.regular_owner,
        )

        self.client.force_authenticate(user=self.superadmin)

        # Overview reflects pending count
        overview_resp = self.client.get("/api/platform-admin/overview/")
        self.assertEqual(overview_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(overview_resp.json()["pending_name_change_requests"], 1)

        # List pending requests
        list_resp = self.client.get("/api/platform-admin/name-change-requests/?status=pending")
        self.assertEqual(list_resp.status_code, status.HTTP_200_OK)
        items = list_resp.json()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["organization_id"], self.org1.id)
        self.assertEqual(items[0]["organization_slug"], "al-noor")
        self.assertEqual(items[0]["requested_name"], "Al-Noor International Academy")

        # Approve request
        review_resp = self.client.post(
            f"/api/platform-admin/name-change-requests/{req.id}/review/",
            {"action": "approve", "review_notes": "Verified Paystack & billing records."},
            format="json",
        )
        self.assertEqual(review_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(review_resp.json()["status"], NameChangeRequestStatus.APPROVED)

        # Organization name updated while slug remains stable for billing tracking
        self.org1.refresh_from_db()
        self.assertEqual(self.org1.name, "Al-Noor International Academy")
        self.assertEqual(self.org1.slug, "al-noor")

        req.refresh_from_db()
        self.assertEqual(req.status, NameChangeRequestStatus.APPROVED)
        self.assertEqual(req.reviewed_by, self.superadmin)
        self.assertIsNotNone(req.reviewed_at)

        # Audit log recorded
        audit = AuditLog.objects.filter(
            organization=self.org1,
            action=AuditAction.ORGANIZATION_NAME_CHANGED,
        ).first()
        self.assertIsNotNone(audit)
        self.assertEqual(audit.metadata["previous_name"], "Al-Noor Academy")
        self.assertEqual(audit.metadata["new_name"], "Al-Noor International Academy")

        # Reviewing an already-reviewed request fails with 400
        second_review = self.client.post(
            f"/api/platform-admin/name-change-requests/{req.id}/review/",
            {"action": "reject"},
            format="json",
        )
        self.assertEqual(second_review.status_code, status.HTTP_400_BAD_REQUEST)

    def test_superadmin_can_reject_name_change_request_and_direct_rename_academy(self):
        from organizations.models import NameChangeRequestStatus, OrganizationNameChangeRequest

        req = OrganizationNameChangeRequest.objects.create(
            organization=self.org2,
            current_name=self.org2.name,
            requested_name="Confusing Name",
            reason="Just testing",
            requested_by=self.regular_owner,
        )

        self.client.force_authenticate(user=self.superadmin)
        reject_resp = self.client.post(
            f"/api/platform-admin/name-change-requests/{req.id}/review/",
            {"action": "reject", "review_notes": "Please provide legal registration proof."},
            format="json",
        )
        self.assertEqual(reject_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(reject_resp.json()["status"], NameChangeRequestStatus.REJECTED)

        # Name remains unchanged after rejection
        self.org2.refresh_from_db()
        self.assertEqual(self.org2.name, "Al-Hikmah Academy")

        # Direct creator rename via subscriber manage endpoint
        rename_resp = self.client.post(
            f"/api/platform-admin/subscribers/{self.org2.id}/manage/",
            {
                "action": "rename",
                "name": "Al-Hikmah Quran Institute",
                "notes": "Verified founder identity on call.",
            },
            format="json",
        )
        self.assertEqual(rename_resp.status_code, status.HTTP_200_OK)
        self.org2.refresh_from_db()
        self.assertEqual(self.org2.name, "Al-Hikmah Quran Institute")
        self.assertTrue(
            AuditLog.objects.filter(
                organization=self.org2,
                action=AuditAction.ORGANIZATION_NAME_CHANGED,
            ).exists()
        )

    def test_superadmin_can_inspect_single_academy_detail(self):
        self.client.force_authenticate(user=self.superadmin)
        resp = self.client.get(f"/api/platform-admin/subscribers/{self.org1.id}/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.json()
        self.assertEqual(data["id"], self.org1.id)
        self.assertEqual(data["name"], "Al-Noor Academy")
        self.assertEqual(data["owner_email"], "owner@academy.com")
        self.assertEqual(data["active_students_count"], 1)
        self.assertIn("members", data)
        self.assertIn("recent_payments", data)
        self.assertIn("recent_audit_logs", data)
        self.assertIn("name_change_requests", data)

        # Regular owner is forbidden
        self.client.force_authenticate(user=self.regular_owner)
        forbidden = self.client.get(f"/api/platform-admin/subscribers/{self.org1.id}/")
        self.assertEqual(forbidden.status_code, status.HTTP_403_FORBIDDEN)

    def test_superadmin_can_monitor_users_directory_with_filters(self):
        self.client.force_authenticate(user=self.superadmin)
        resp = self.client.get("/api/platform-admin/users/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.json()
        self.assertGreaterEqual(data["summary"]["total"], 3)
        self.assertIn("by_role", data["summary"])
        usernames = {u["username"] for u in data["results"]}
        self.assertIn("regular_owner", usernames)
        self.assertIn("student_user", usernames)

        # Search and filter by organization
        filtered = self.client.get(
            f"/api/platform-admin/users/?q=regular_owner&organization_id={self.org1.id}"
        )
        self.assertEqual(filtered.status_code, status.HTTP_200_OK)
        self.assertEqual(len(filtered.json()["results"]), 1)
        self.assertEqual(filtered.json()["results"][0]["academies"][0]["organization_slug"], "al-noor")

        # Regular user denied
        self.client.force_authenticate(user=self.regular_owner)
        self.assertEqual(
            self.client.get("/api/platform-admin/users/").status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_superadmin_can_monitor_money_and_system_logs(self):
        from decimal import Decimal
        from billing.models import BillingWebhookEvent
        from curriculum.models import Level, Track
        from payments.models import FamilyPayment, PaymentWebhookEvent
        from pricing.models import PricingAgreement, PricingReason

        lead_teacher = User.objects.create_user(
            username="org1_lead",
            email="lead@academy.com",
            password="StrongPassword123!",
            role=Role.LEAD,
            timezone="UTC",
        )
        OrganizationMembership.objects.create(
            organization=self.org1,
            user=lead_teacher,
            role=OrganizationRole.TEACHER,
            status=MembershipStatus.ACTIVE,
        )
        track = Track.objects.create(organization=self.org1, name="Hifz", slug="hifz")
        level = Level.objects.create(track=track, name="Level 1", order=1)

        agreement = PricingAgreement.objects.create(
            student=self.student_user,
            level=level,
            standard_rate=Decimal("50000.00"),
            agreed_rate=Decimal("50000.00"),
            reason=PricingReason.STANDARD,
            approved_by=lead_teacher,
            currency="NGN",
            active=True,
        )
        FamilyPayment.objects.create(
            organization=self.org1,
            student=self.student_user,
            initiated_by=self.student_user,
            pricing_agreement=agreement,
            amount=Decimal("50000.00"),
            currency="NGN",
            paystack_reference="ref_tuition_001",
            status="paid",
            paid_at=dj_timezone.now(),
        )
        BillingWebhookEvent.objects.create(
            event_id="evt_bill_1",
            event_type="invoice.update",
            payload={
                "data": {
                    "reference": "sub_ref_1",
                    "amount": 6500000,
                    "currency": "NGN",
                    "metadata": {"organization_name": "Al-Noor Academy"},
                }
            },
        )
        PaymentWebhookEvent.objects.create(
            event_id="evt_pay_1",
            event_type="charge.success",
            payload={"data": {"reference": "ref_tuition_001", "amount": 5000000, "currency": "NGN"}},
        )

        # Make org2 past due so at_risk_subscriptions catches it
        self.sub2.status = SubscriptionStatus.PAST_DUE
        self.sub2.save()

        self.client.force_authenticate(user=self.superadmin)

        money_resp = self.client.get("/api/platform-admin/money/")
        self.assertEqual(money_resp.status_code, status.HTTP_200_OK)
        money = money_resp.json()
        self.assertEqual(money["summary"]["tuition_paid_ngn"], 50000.0)
        self.assertEqual(money["summary"]["tuition_paid_count"], 1)
        self.assertEqual(len(money["payments"]), 1)
        self.assertEqual(money["payments"][0]["reference"], "ref_tuition_001")
        self.assertTrue(any(s["organization_id"] == self.org2.id for s in money["at_risk_subscriptions"]))
        self.assertEqual(len(money["billing_webhooks"]), 1)

        logs_resp = self.client.get("/api/platform-admin/system-logs/?q=al-noor")
        self.assertEqual(logs_resp.status_code, status.HTTP_200_OK)
        logs = logs_resp.json()
        self.assertGreaterEqual(logs["summary"]["total_audit_logs_24h"], 1)
        self.assertEqual(logs["summary"]["billing_webhooks_24h"], 1)
        self.assertEqual(logs["summary"]["tuition_webhooks_24h"], 1)
        self.assertGreaterEqual(len(logs["audit_logs"]), 1)
        self.assertEqual(len(logs["webhook_events"]), 2)

        # Regular user denied
        self.client.force_authenticate(user=self.regular_owner)
        self.assertEqual(
            self.client.get("/api/platform-admin/money/").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.get("/api/platform-admin/system-logs/").status_code,
            status.HTTP_403_FORBIDDEN,
        )


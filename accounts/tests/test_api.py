"""API tests for the accounts app.

Every endpoint gets a happy path and at least one failure case, per CLAUDE.md.
Acceptance criterion 4 (a linked parent can see their child) is covered by
ParentLinkAPITests.test_parent_sees_linked_child_after_creating_link.
"""

from datetime import timedelta

from django.core import mail
from django.urls import reverse
from django.utils import timezone as dj_timezone
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import ParentLink, PendingParentLink, Role, User

from .factories import (
    DEFAULT_PASSWORD,
    LeadTeacherProfileFactory,
    MinorStudentFactory,
    ParentFactory,
    ParentLinkFactory,
    StudentFactory,
    SubTeacherFactory,
)

STRONG_PASSWORD = "Tilawah-Api-Pass-91"


def registration_payload(**overrides):
    payload = {
        "username": "newstudent",
        "email": "newstudent@example.com",
        "password": STRONG_PASSWORD,
        "role": Role.STUDENT.value,
        "timezone": "Africa/Lagos",
    }
    payload.update(overrides)
    return payload


class RegisterAPITests(APITestCase):
    url = reverse("rest_register")

    def test_adult_student_registers_as_active(self):
        adult_dob = (dj_timezone.localdate() - timedelta(days=365 * 30)).isoformat()
        response = self.client.post(
            self.url, registration_payload(date_of_birth=adult_dob), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["status"], "active")
        self.assertTrue(response.data["user"]["is_fully_active"])
        self.assertFalse(response.data["user"]["is_minor"])

        user = User.objects.get(username="newstudent")
        self.assertEqual(user.role, Role.STUDENT)
        self.assertEqual(user.timezone, "Africa/Lagos")
        self.assertTrue(user.check_password(STRONG_PASSWORD))
        self.assertNotIn("password", response.data["user"])

    def test_minor_student_registration_reports_pending_parent_link(self):
        """Acceptance criterion 3, at the API layer."""
        minor_dob = (dj_timezone.localdate() - timedelta(days=365 * 11)).isoformat()
        response = self.client.post(
            self.url, registration_payload(date_of_birth=minor_dob), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["status"], "pending_parent_link")
        self.assertTrue(response.data["user"]["is_minor"])
        self.assertFalse(response.data["user"]["is_fully_active"])
        # The student is told the code a parent will need.
        self.assertIn(response.data["user"]["signup_code"], response.data["detail"])

    def test_parent_registers_without_date_of_birth(self):
        response = self.client.post(
            self.url,
            registration_payload(
                username="newparent", email="p@example.com", role=Role.PARENT.value
            ),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["status"], "active")
        # Signup codes are a student-linking device; not surfaced for parents.
        self.assertNotIn("signup_code", response.data["user"])

    def test_timezone_is_required(self):
        payload = registration_payload()
        payload.pop("timezone")
        response = self.client.post(self.url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("timezone", response.data)

    def test_invalid_timezone_is_rejected(self):
        response = self.client.post(
            self.url, registration_payload(timezone="Not/AZone"), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("timezone", response.data)

    def test_weak_password_is_rejected(self):
        response = self.client.post(
            self.url, registration_payload(password="123"), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("password", response.data)

    def test_duplicate_username_is_rejected(self):
        StudentFactory(username="taken")
        response = self.client.post(
            self.url, registration_payload(username="taken"), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("username", response.data)

    def test_future_date_of_birth_is_rejected(self):
        tomorrow = (dj_timezone.localdate() + timedelta(days=1)).isoformat()
        response = self.client.post(
            self.url, registration_payload(date_of_birth=tomorrow), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("date_of_birth", response.data)

    def test_lead_role_cannot_be_self_registered(self):
        """The single lead account is created via createsuperuser/admin."""
        response = self.client.post(
            self.url, registration_payload(role=Role.LEAD.value), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("role", response.data)
        self.assertFalse(User.objects.filter(role=Role.LEAD).exists())

    def test_client_cannot_forge_is_minor(self):
        minor_dob = (dj_timezone.localdate() - timedelta(days=365 * 9)).isoformat()
        response = self.client.post(
            self.url,
            registration_payload(date_of_birth=minor_dob, is_minor=False),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(User.objects.get(username="newstudent").is_minor)

    def test_minor_student_registration_with_parent_email_creates_pending_link_and_sends_email(self):
        from django.core import mail
        response = self.client.post(
            self.url,
            registration_payload(
                username="minorstudent1",
                email="minor1@example.com",
                age=12,
                parent_email="guardian@example.com",
            ),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["status"], "pending_parent_link")
        self.assertIn("guardian@example.com", response.data["detail"])
        student = User.objects.get(username="minorstudent1")
        self.assertTrue(student.is_minor)
        self.assertTrue(PendingParentLink.objects.filter(student=student, parent_email="guardian@example.com").exists())
        self.assertTrue(any("guardian@example.com" in m.to for m in mail.outbox))

    def test_parent_registration_fulfills_pending_links(self):
        student = StudentFactory(is_minor=True)
        PendingParentLink.objects.create(student=student, parent_email="auto_parent@example.com")

        response = self.client.post(
            self.url,
            registration_payload(
                username="autoparent",
                email="auto_parent@example.com",
                role=Role.PARENT.value,
            ),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        parent_user = User.objects.get(username="autoparent")
        self.assertTrue(ParentLink.objects.filter(parent=parent_user, student=student).exists())
        self.assertFalse(PendingParentLink.objects.filter(parent_email="auto_parent@example.com").exists())

    def test_minor_student_with_existing_parent_email_auto_links(self):
        parent = ParentFactory(email="existing_mom@example.com")
        response = self.client.post(
            self.url,
            registration_payload(
                username="minorstudent2",
                email="minor2@example.com",
                age=14,
                parent_email="existing_mom@example.com",
            ),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        student = User.objects.get(username="minorstudent2")
        self.assertTrue(ParentLink.objects.filter(parent=parent, student=student).exists())
        self.assertTrue(student.is_fully_active)

    def test_minor_cannot_use_own_email_as_parent_email(self):
        response = self.client.post(
            self.url,
            registration_payload(
                username="minorstudent3",
                email="same@example.com",
                age=10,
                parent_email="same@example.com",
            ),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("parent_email", response.data)


class LoginAPITests(APITestCase):
    url = reverse("rest_login")

    def test_login_returns_a_token(self):
        user = StudentFactory()
        response = self.client.post(
            self.url,
            {"username": user.username, "password": DEFAULT_PASSWORD},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("key", response.data)
        self.assertTrue(response.data["key"])

    def test_login_with_wrong_password_is_rejected(self):
        user = StudentFactory()
        response = self.client.post(
            self.url,
            {"username": user.username, "password": "definitely-not-it"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_token_authenticates_a_subsequent_request(self):
        user = StudentFactory()
        token = self.client.post(
            self.url,
            {"username": user.username, "password": DEFAULT_PASSWORD},
            format="json",
        ).data["key"]

        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token}")
        response = self.client.get(reverse("accounts:me"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["username"], user.username)


class MeAPITests(APITestCase):
    url = reverse("accounts:me")

    def test_returns_role_and_timezone_for_logged_in_user(self):
        user = StudentFactory(timezone="Europe/London")
        self.client.force_authenticate(user=user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["id"], user.id)
        self.assertEqual(response.data["role"], Role.STUDENT.value)
        self.assertEqual(response.data["timezone"], "Europe/London")
        self.assertTrue(response.data["is_fully_active"])

    def test_requires_authentication(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_teacher_sees_their_teacher_profile(self):
        profile = LeadTeacherProfileFactory()
        self.client.force_authenticate(user=profile.user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["role"], "teacher")
        self.assertEqual(
            response.data["teacher_profile"]["max_weekly_hours"],
            profile.max_weekly_hours,
        )
        self.assertTrue(response.data["teacher_profile"]["is_lead"])
        self.assertTrue(response.data["teacher_profile"]["approved"])

    def test_non_teacher_has_no_teacher_profile_key(self):
        self.client.force_authenticate(user=ParentFactory())
        response = self.client.get(self.url)
        self.assertNotIn("teacher_profile", response.data)

    def test_minor_student_without_link_is_not_fully_active(self):
        self.client.force_authenticate(user=MinorStudentFactory())
        response = self.client.get(self.url)
        self.assertFalse(response.data["is_fully_active"])
        self.assertTrue(response.data["is_minor"])

    def test_date_joined_is_rendered_in_the_users_own_timezone(self):
        """Stored UTC, converted at the serializer layer (CLAUDE.md)."""
        user = StudentFactory(timezone="Africa/Lagos")  # UTC+01:00, no DST
        self.client.force_authenticate(user=user)
        response = self.client.get(self.url)
        self.assertTrue(response.data["date_joined_local"].endswith("+01:00"))
        self.assertTrue(response.data["date_joined"].endswith("Z"))


class ParentLinkAPITests(APITestCase):
    url = reverse("accounts:parent-link-create")

    def test_parent_sees_linked_child_after_creating_link(self):
        """Acceptance criterion 4."""
        parent, student = ParentFactory(), MinorStudentFactory()
        self.client.force_authenticate(user=parent)

        response = self.client.post(
            self.url, {"student_code": student.signup_code}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["student"]["id"], student.id)
        self.assertTrue(ParentLink.objects.filter(parent=parent, student=student).exists())

        children = self.client.get(reverse("accounts:my-children"))
        self.assertEqual(children.status_code, status.HTTP_200_OK)
        self.assertEqual([c["id"] for c in children.data], [student.id])
        # The link completes the minor's account.
        self.assertTrue(children.data[0]["is_fully_active"])

    def test_code_is_accepted_with_dashes_and_lowercase(self):
        parent, student = ParentFactory(), MinorStudentFactory()
        self.client.force_authenticate(user=parent)
        messy = f"{student.signup_code[:4].lower()}-{student.signup_code[4:].lower()}"

        response = self.client.post(self.url, {"student_code": messy}, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(ParentLink.objects.filter(parent=parent, student=student).exists())

    def test_unknown_code_returns_404(self):
        self.client.force_authenticate(user=ParentFactory())
        response = self.client.post(self.url, {"student_code": "ZZZZ9999"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(ParentLink.objects.exists())

    def test_code_belonging_to_a_non_student_returns_404(self):
        """A parent's own code must not be linkable as a child."""
        parent, other_parent = ParentFactory(), ParentFactory()
        self.client.force_authenticate(user=parent)
        response = self.client.post(
            self.url, {"student_code": other_parent.signup_code}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(ParentLink.objects.exists())

    def test_non_parent_cannot_create_a_link(self):
        student = MinorStudentFactory()
        self.client.force_authenticate(user=SubTeacherFactory())
        response = self.client.post(
            self.url, {"student_code": student.signup_code}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(ParentLink.objects.exists())

    def test_duplicate_link_returns_400(self):
        link = ParentLinkFactory()
        self.client.force_authenticate(user=link.parent)
        response = self.client.post(
            self.url, {"student_code": link.student.signup_code}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(ParentLink.objects.count(), 1)

    def test_requires_authentication(self):
        student = MinorStudentFactory()
        response = self.client.post(
            self.url, {"student_code": student.signup_code}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class MyChildrenAPITests(APITestCase):
    url = reverse("accounts:my-children")

    def test_lists_only_the_calling_parents_children(self):
        parent = ParentFactory()
        mine = [ParentLinkFactory(parent=parent).student for _ in range(2)]
        ParentLinkFactory()  # someone else's child

        self.client.force_authenticate(user=parent)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            sorted(c["id"] for c in response.data), sorted(s.id for s in mine)
        )
        # Another user's signup code is never exposed.
        self.assertNotIn("signup_code", response.data[0])

    def test_parent_with_no_children_gets_an_empty_list(self):
        self.client.force_authenticate(user=ParentFactory())
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(list(response.data), [])

    def test_non_parent_is_forbidden(self):
        self.client.force_authenticate(user=StudentFactory())
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_requires_authentication(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class PasswordResetAPITests(APITestCase):
    reset_url = reverse("rest_password_reset")
    confirm_url = reverse("rest_password_reset_confirm")

    def test_password_reset_sends_email_with_frontend_link(self):
        user = StudentFactory(email="student.reset@example.com")
        response = self.client.post(self.reset_url, {"email": user.email}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), 1)
        sent_body = mail.outbox[0].body
        self.assertIn("/reset-password?uid=", sent_body)
        self.assertIn("&token=", sent_body)
        self.assertIn(f"({user.username})", sent_body)

    def test_password_reset_confirm_flow(self):
        import re
        user = StudentFactory(email="student.confirm@example.com")
        response = self.client.post(self.reset_url, {"email": user.email}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        sent_body = mail.outbox[0].body
        match = re.search(r"/reset-password\?uid=([^&\s]+)&token=([^\s]+)", sent_body)
        self.assertIsNotNone(match)
        uid, token = match.group(1), match.group(2)
        confirm_resp = self.client.post(
            self.confirm_url,
            {
                "uid": uid,
                "token": token,
                "new_password1": "SecurePass123!@#",
                "new_password2": "SecurePass123!@#",
            },
            format="json",
        )
        self.assertEqual(confirm_resp.status_code, status.HTTP_200_OK, confirm_resp.data)
        user.refresh_from_db()
        self.assertTrue(user.check_password("SecurePass123!@#"))

    def test_password_reset_confirm_handles_quoted_printable_artifacts(self):
        import re
        user = StudentFactory(email="student.qp@example.com")
        self.client.post(self.reset_url, {"email": user.email}, format="json")
        sent_body = mail.outbox[0].body
        match = re.search(r"/reset-password\?uid=([^&\s]+)&token=([^\s]+)", sent_body)
        self.assertIsNotNone(match)
        uid, token = match.group(1), match.group(2)

        # Simulate Quoted-Printable artifacts: '=3D' or '3D' prefixes, soft break '='
        qp_uid = f"3D{uid}"
        qp_token = f"3D{token}"
        confirm_resp = self.client.post(
            self.confirm_url,
            {
                "uid": qp_uid,
                "token": qp_token,
                "new_password1": "AnotherSecurePass987!",
                "new_password2": "AnotherSecurePass987!",
            },
            format="json",
        )
        self.assertEqual(confirm_resp.status_code, status.HTTP_200_OK, confirm_resp.data)
        user.refresh_from_db()
        self.assertTrue(user.check_password("AnotherSecurePass987!"))

    def test_password_reset_confirm_accepts_uidb64_parameter(self):
        import re
        user = StudentFactory(email="student.b64@example.com")
        self.client.post(self.reset_url, {"email": user.email}, format="json")
        sent_body = mail.outbox[0].body
        match = re.search(r"/reset-password\?uid=([^&\s]+)&token=([^\s]+)", sent_body)
        self.assertIsNotNone(match)
        uid, token = match.group(1), match.group(2)

        confirm_resp = self.client.post(
            self.confirm_url,
            {
                "uidb64": uid,
                "token": token,
                "new_password1": "B64PassReset123!",
                "new_password2": "B64PassReset123!",
            },
            format="json",
        )
        self.assertEqual(confirm_resp.status_code, status.HTTP_200_OK, confirm_resp.data)
        user.refresh_from_db()
        self.assertTrue(user.check_password("B64PassReset123!"))

    def test_password_reset_confirm_returns_field_errors_for_weak_password(self):
        import re
        user = StudentFactory(email="student.weak@example.com")
        self.client.post(self.reset_url, {"email": user.email}, format="json")
        sent_body = mail.outbox[0].body
        match = re.search(r"/reset-password\?uid=([^&\s]+)&token=([^\s]+)", sent_body)
        self.assertIsNotNone(match)
        uid, token = match.group(1), match.group(2)

        confirm_resp = self.client.post(
            self.confirm_url,
            {
                "uid": uid,
                "token": token,
                "new_password1": "password",
                "new_password2": "password",
            },
            format="json",
        )
        self.assertEqual(confirm_resp.status_code, status.HTTP_400_BAD_REQUEST)
        # Verify errors are present and mirrored so clients see the clear reason
        self.assertIn("new_password1", confirm_resp.data)
        self.assertIn("new_password2", confirm_resp.data)
        self.assertIn("common", str(confirm_resp.data["new_password1"]))


class AvatarAndProfileAPITests(APITestCase):
    me_url = reverse("accounts:me")
    avatar_url = reverse("accounts:me-avatar")

    def test_patch_me_updates_profile_fields_and_avatar_url(self):
        user = StudentFactory(first_name="Original", last_name="Name")
        self.client.force_authenticate(user=user)

        patch_resp = self.client.patch(
            self.me_url,
            {
                "first_name": "Saheed",
                "last_name": "Adewoye",
                "avatar_url": "https://example.com/saheed.png",
            },
            format="json",
        )
        self.assertEqual(patch_resp.status_code, status.HTTP_200_OK, patch_resp.data)
        user.refresh_from_db()
        self.assertEqual(user.first_name, "Saheed")
        self.assertEqual(user.last_name, "Adewoye")
        self.assertEqual(user.avatar_url, "https://example.com/saheed.png")

    def test_upload_avatar_file_creates_optimized_webp_data_uri(self):
        import io
        from PIL import Image
        from django.core.files.uploadedfile import SimpleUploadedFile

        user = StudentFactory()
        self.client.force_authenticate(user=user)

        # Create in-memory test image
        img = Image.new("RGB", (400, 300), color=(80, 120, 160))
        img_io = io.BytesIO()
        img.save(img_io, format="JPEG")
        img_file = SimpleUploadedFile("headshot.jpg", img_io.getvalue(), content_type="image/jpeg")

        response = self.client.post(self.avatar_url, {"avatar": img_file}, format="multipart")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["avatar_url"].startswith("data:image/webp;base64,"))

        user.refresh_from_db()
        self.assertEqual(user.avatar_url, response.data["avatar_url"])

    def test_delete_avatar_clears_user_avatar_url(self):
        user = StudentFactory(avatar_url="https://example.com/old-avatar.png")
        self.client.force_authenticate(user=user)

        del_resp = self.client.delete(self.avatar_url)
        self.assertEqual(del_resp.status_code, status.HTTP_200_OK)
        user.refresh_from_db()
        self.assertEqual(user.avatar_url, "")

    def test_patch_me_cannot_overwrite_email_or_username(self):
        user = StudentFactory(username="original_user", email="original@example.com")
        self.client.force_authenticate(user=user)

        resp = self.client.patch(
            self.me_url,
            {
                "username": "hijacked_user",
                "email": "victim@example.com",
                "first_name": "Updated",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        user.refresh_from_db()
        self.assertEqual(user.username, "original_user")
        self.assertEqual(user.email, "original@example.com")
        self.assertEqual(user.first_name, "Updated")

    def test_patch_me_and_avatar_upload_reject_svg_and_javascript_urls(self):
        user = StudentFactory()
        self.client.force_authenticate(user=user)

        for bad_url in (
            "javascript:alert(1)",
            "data:image/svg+xml;base64,PHN2Zz48c2NyaXB0PmFsZXJ0KDEpPC9zY3JpcHQ+PC9zdmc+",
        ):
            patch_resp = self.client.patch(
                self.me_url, {"avatar_url": bad_url}, format="json"
            )
            self.assertEqual(patch_resp.status_code, status.HTTP_400_BAD_REQUEST)

            post_resp = self.client.post(
                self.avatar_url, {"avatar_url": bad_url}, format="json"
            )
            self.assertEqual(post_resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_avatar_rejects_corrupt_data_uri_and_corrupt_upload(self):
        import base64
        from django.core.files.uploadedfile import SimpleUploadedFile

        user = StudentFactory()
        self.client.force_authenticate(user=user)

        fake_png_b64 = base64.b64encode(b"not a real png payload").decode("ascii")
        resp = self.client.post(
            self.avatar_url,
            {"avatar_url": f"data:image/png;base64,{fake_png_b64}"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

        corrupt_file = SimpleUploadedFile(
            "corrupt.png", b"not-an-image", content_type="image/png"
        )
        upload_resp = self.client.post(
            self.avatar_url, {"avatar": corrupt_file}, format="multipart"
        )
        self.assertEqual(upload_resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(upload_resp.data["detail"], "Invalid or unsupported image file.")

    def test_logout_requires_auth_and_revokes_token(self):
        from rest_framework.authtoken.models import Token

        logout_url = reverse("rest_logout")
        unauth_resp = self.client.post(logout_url)
        self.assertEqual(unauth_resp.status_code, status.HTTP_401_UNAUTHORIZED)

        user = StudentFactory()
        token, _ = Token.objects.get_or_create(user=user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        resp = self.client.post(logout_url)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertFalse(Token.objects.filter(key=token.key).exists())

    def test_register_rejects_duplicate_email_case_insensitive(self):
        StudentFactory(email="Existing@Example.com")
        resp = self.client.post(
            reverse("rest_register"),
            {
                "username": "new_student_dup_email",
                "email": "existing@example.com",
                "password": "StrongPassword123!",
                "first_name": "Test",
                "last_name": "Student",
                "role": "student",
                "timezone": "UTC",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("email", resp.data)


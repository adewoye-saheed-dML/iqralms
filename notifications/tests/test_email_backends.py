"""Tests for custom email backends, specifically the GoogleAppsScriptEmailBackend."""

import json
from unittest.mock import MagicMock, patch

from django.core.mail import EmailMessage, EmailMultiAlternatives, send_mail
from django.test import SimpleTestCase, override_settings

from notifications.email_backends import GoogleAppsScriptEmailBackend


class GoogleAppsScriptEmailBackendTests(SimpleTestCase):
    def test_missing_relay_url_raises_error_when_fail_silently_false(self):
        backend = GoogleAppsScriptEmailBackend(relay_url="", fail_silently=False)
        msg = EmailMessage("Subject", "Body", "from@example.com", ["to@example.com"])
        with self.assertRaises(ValueError) as ctx:
            backend.send_messages([msg])
        self.assertIn("GMAIL_RELAY_URL is not configured", str(ctx.exception))

    def test_missing_relay_url_returns_zero_when_fail_silently_true(self):
        backend = GoogleAppsScriptEmailBackend(relay_url="", fail_silently=True)
        msg = EmailMessage("Subject", "Body", "from@example.com", ["to@example.com"])
        self.assertEqual(backend.send_messages([msg]), 0)

    def test_empty_messages_returns_zero(self):
        backend = GoogleAppsScriptEmailBackend(relay_url="https://script.google.com/macros/s/test/exec")
        self.assertEqual(backend.send_messages([]), 0)

    @patch("requests.post")
    def test_successful_plain_text_send(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"status": "success"}
        mock_post.return_value = mock_resp

        backend = GoogleAppsScriptEmailBackend(
            relay_url="https://script.google.com/macros/s/test/exec",
            relay_secret="test_secret_123",
        )
        msg = EmailMessage("Welcome!", "Hello World", "from@example.com", ["student@example.com"])
        sent = backend.send_messages([msg])

        self.assertEqual(sent, 1)
        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        self.assertTrue(kwargs["allow_redirects"])
        data = json.loads(kwargs["data"].decode("utf-8"))
        self.assertEqual(data["secret"], "test_secret_123")
        self.assertEqual(data["to"], "student@example.com")
        self.assertEqual(data["subject"], "Welcome!")
        self.assertEqual(data["body"], "Hello World")
        self.assertEqual(data["html_body"], "")

    @patch("requests.post")
    def test_successful_html_send(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"status": "success"}
        mock_post.return_value = mock_resp

        backend = GoogleAppsScriptEmailBackend(
            relay_url="https://script.google.com/macros/s/test/exec",
            relay_secret="test_secret_123",
        )
        msg = EmailMultiAlternatives(
            "Invite", "Plain text body", "from@example.com", ["parent@example.com"]
        )
        msg.attach_alternative("<p>HTML body</p>", "text/html")
        sent = backend.send_messages([msg])

        self.assertEqual(sent, 1)
        _, kwargs = mock_post.call_args
        data = json.loads(kwargs["data"].decode("utf-8"))
        self.assertEqual(data["html_body"], "<p>HTML body</p>")

    @patch("requests.post")
    def test_script_error_response_raises_when_not_fail_silently(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"status": "error", "message": "Unauthorized"}
        mock_post.return_value = mock_resp

        backend = GoogleAppsScriptEmailBackend(
            relay_url="https://script.google.com/macros/s/test/exec",
            relay_secret="wrong_secret",
            fail_silently=False,
        )
        msg = EmailMessage("Test", "Body", "from@example.com", ["to@example.com"])
        with self.assertRaises(RuntimeError) as ctx:
            backend.send_messages([msg])
        self.assertIn("Google Apps Script error: Unauthorized", str(ctx.exception))

    @patch("requests.post")
    def test_http_error_silenced_when_fail_silently_true(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_resp.text = "Internal Server Error"
        mock_post.return_value = mock_resp

        backend = GoogleAppsScriptEmailBackend(
            relay_url="https://script.google.com/macros/s/test/exec",
            relay_secret="secret",
            fail_silently=True,
        )
        msg = EmailMessage("Test", "Body", "from@example.com", ["to@example.com"])
        sent = backend.send_messages([msg])
        self.assertEqual(sent, 0)

    @patch("requests.post")
    def test_send_mail_integration_with_settings(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"status": "success"}
        mock_post.return_value = mock_resp

        with override_settings(
            EMAIL_BACKEND="notifications.email_backends.GoogleAppsScriptEmailBackend",
            GMAIL_RELAY_URL="https://script.google.com/macros/s/live-key/exec",
            GMAIL_RELAY_SECRET="live-secret",
        ):
            res = send_mail(
                subject="Invitation",
                message="Click link below",
                from_email="noreply@example.com",
                recipient_list=["invited@example.com"],
                fail_silently=False,
            )
            self.assertEqual(res, 1)

    @patch("requests.post")
    def test_blocks_ssrf_and_non_https_relay_urls(self, mock_post):
        msg = EmailMessage("Test", "Body", "from@example.com", ["to@example.com"])
        unsafe_urls = [
            "http://script.google.com/macros/s/test/exec",
            "https://localhost/relay",
            "https://127.0.0.1/relay",
            "https://169.254.169.254/latest/meta-data/",
            "https://10.0.0.5/internal",
            "https://metadata.google.internal/computeMetadata/v1/",
            "file:///etc/passwd",
        ]
        for bad_url in unsafe_urls:
            with self.subTest(url=bad_url):
                backend = GoogleAppsScriptEmailBackend(
                    relay_url=bad_url, fail_silently=False
                )
                with self.assertRaises(ValueError):
                    backend.send_messages([msg])
        mock_post.assert_not_called()

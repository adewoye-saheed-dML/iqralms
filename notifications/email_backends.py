"""Custom Email Backends for Iqra LMS.

Provides HTTP-based relay email backends to deliver transactional emails
from hosting environments (like Render Free tier) where outbound SMTP ports
(25, 465, 587) are restricted by provider network firewalls.
"""

import json
import logging
from typing import List

from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend
from django.core.mail.message import EmailMessage

logger = logging.getLogger(__name__)


class GoogleAppsScriptEmailBackend(BaseEmailBackend):
    """Django Email Backend that sends emails via a Google Apps Script HTTPS Webhook Relay.

    This bypasses cloud hosting provider SMTP port blocks (e.g. Render Free blocking ports 25, 465, 587)
    and delivers emails directly through Google's authentic mail servers using a personal or workspace Gmail
    without requiring a custom domain, credit card, or third-party email provider approval.
    """

    def __init__(self, relay_url=None, relay_secret=None, fail_silently=False, **kwargs):
        super().__init__(**kwargs)
        self.fail_silently = fail_silently
        self.relay_url = (relay_url or getattr(settings, "GMAIL_RELAY_URL", "")).strip()
        self.relay_secret = (relay_secret or getattr(settings, "GMAIL_RELAY_SECRET", "")).strip()

    def send_messages(self, email_messages: List[EmailMessage]) -> int:
        if not email_messages:
            return 0

        if not self.relay_url:
            msg = "GMAIL_RELAY_URL is not configured in settings or environment."
            logger.error(msg)
            if not self.fail_silently:
                raise ValueError(msg)
            return 0

        num_sent = 0

        for message in email_messages:
            recipients = message.recipients()
            if not recipients:
                continue

            html_body = ""
            if hasattr(message, "alternatives"):
                for content, mimetype in message.alternatives:
                    if mimetype == "text/html":
                        html_body = content
                        break

            payload = {
                "secret": self.relay_secret,
                "to": ", ".join(recipients),
                "subject": message.subject,
                "body": message.body,
                "html_body": html_body,
            }

            try:
                if self._send_payload(payload):
                    num_sent += 1
            except Exception as exc:
                logger.warning(
                    "Failed to deliver email to %s via Google Apps Script relay: %s",
                    recipients,
                    exc,
                )
                if not self.fail_silently:
                    raise

        return num_sent

    def _send_payload(self, payload: dict) -> bool:
        """Send JSON payload to the Google Apps Script Web App URL over HTTPS."""
        data_bytes = json.dumps(payload).encode("utf-8")

        try:
            import requests

            resp = requests.post(
                self.relay_url,
                data=data_bytes,
                headers={"Content-Type": "application/json"},
                timeout=15,
                allow_redirects=True,
            )
            if resp.status_code != 200:
                raise RuntimeError(
                    f"Google Apps Script relay returned HTTP {resp.status_code}: {resp.text}"
                )
            try:
                res_json = resp.json()
                if isinstance(res_json, dict) and res_json.get("status") == "error":
                    raise RuntimeError(f"Google Apps Script error: {res_json.get('message')}")
            except (ValueError, json.JSONDecodeError):
                pass
            return True

        except ImportError:
            import urllib.request
            import urllib.error

            req = urllib.request.Request(
                self.relay_url,
                data=data_bytes,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status not in (200, 302):
                    raise RuntimeError(f"Google Apps Script relay returned HTTP {resp.status}")
                return True

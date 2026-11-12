"""Custom Email Backends for Iqra LMS.

Provides HTTP-based relay email backends to deliver transactional emails
from hosting environments (like Render Free tier) where outbound SMTP ports
(25, 465, 587) are restricted by provider network firewalls.
"""

import ipaddress
import json
import logging
import socket
from typing import List
from urllib.parse import urlparse

from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend
from django.core.mail.message import EmailMessage

logger = logging.getLogger(__name__)

_BLOCKED_RELAY_HOSTS = frozenset({"localhost", "metadata.google.internal"})


def _is_public_ip(ip_obj) -> bool:
    return bool(
        ip_obj.is_global
        and not ip_obj.is_private
        and not ip_obj.is_loopback
        and not ip_obj.is_link_local
        and not ip_obj.is_multicast
        and not ip_obj.is_reserved
        and not ip_obj.is_unspecified
    )


def _validate_relay_url(url: str) -> None:
    """Ensure the outbound email relay URL is HTTPS and targets a public host."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError("GMAIL_RELAY_URL must be a valid https:// URL.")

    host = parsed.hostname.rstrip(".").lower()
    if (
        host in _BLOCKED_RELAY_HOSTS
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".internal")
    ):
        raise ValueError("GMAIL_RELAY_URL hostname is not permitted.")

    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if not _is_public_ip(ip_obj):
            raise ValueError("GMAIL_RELAY_URL IP address is not permitted.")
        return

    try:
        addr_infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        # DNS may be unavailable in offline/unit-test environments; IP literal & host checks still ran.
        return

    for info in addr_infos:
        addr_str = info[4][0].split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(addr_str)
        except ValueError:
            continue
        if not _is_public_ip(resolved_ip):
            raise ValueError("GMAIL_RELAY_URL resolves to a disallowed network address.")


class GoogleAppsScriptEmailBackend(BaseEmailBackend):
    """Django Email Backend that sends emails via a Google Apps Script HTTPS Webhook Relay.

    This bypasses cloud hosting provider SMTP port blocks (e.g. Render Free blocking ports 25, 465, 587)
    and delivers emails directly through Google's authentic mail servers using a personal or workspace Gmail
    without requiring a custom domain, credit card, or third-party email provider approval.
    """

    def __init__(self, relay_url=None, relay_secret=None, fail_silently=False, **kwargs):
        super().__init__(**kwargs)
        self.fail_silently = fail_silently
        raw_url = getattr(settings, "GMAIL_RELAY_URL", "") if relay_url is None else relay_url
        raw_secret = getattr(settings, "GMAIL_RELAY_SECRET", "") if relay_secret is None else relay_secret
        self.relay_url = (raw_url or "").strip()
        self.relay_secret = (raw_secret or "").strip()

    def send_messages(self, email_messages: List[EmailMessage]) -> int:
        if not email_messages:
            return 0

        if not self.relay_url:
            msg = "GMAIL_RELAY_URL is not configured in settings or environment."
            logger.error(msg)
            if not self.fail_silently:
                raise ValueError(msg)
            return 0

        try:
            _validate_relay_url(self.relay_url)
        except ValueError as exc:
            logger.error("Invalid GMAIL_RELAY_URL configuration: %s", exc)
            if not self.fail_silently:
                raise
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

            clean_recipients = [
                str(r).replace("\r", "").replace("\n", "").strip()
                for r in recipients
                if str(r).replace("\r", "").replace("\n", "").strip()
            ]
            if not clean_recipients:
                continue
            clean_subject = str(message.subject or "").replace("\r", " ").replace("\n", " ").strip()

            payload = {
                "secret": self.relay_secret,
                "to": ", ".join(clean_recipients),
                "subject": clean_subject,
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
        _validate_relay_url(self.relay_url)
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
            history = getattr(resp, "history", None)
            if isinstance(history, (list, tuple)):
                for hop in history:
                    hop_url = getattr(hop, "url", None)
                    if isinstance(hop_url, str) and hop_url:
                        _validate_relay_url(hop_url)
            final_url = getattr(resp, "url", None)
            if isinstance(final_url, str) and final_url:
                _validate_relay_url(final_url)

            if resp.status_code != 200:
                snippet = str(getattr(resp, "text", ""))[:200]
                raise RuntimeError(
                    f"Google Apps Script relay returned HTTP {resp.status_code}: {snippet}"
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

            class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    _validate_relay_url(newurl)
                    return super().redirect_request(req, fp, code, msg, headers, newurl)

            opener = urllib.request.build_opener(_SafeRedirectHandler)
            req = urllib.request.Request(
                self.relay_url,
                data=data_bytes,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req, timeout=15) as resp:
                if resp.status not in (200, 302):
                    raise RuntimeError(f"Google Apps Script relay returned HTTP {resp.status}")
                return True

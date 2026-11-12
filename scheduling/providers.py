import hashlib
import hmac
from dataclasses import dataclass
from django.conf import settings

@dataclass
class MeetingResult:
    provider: str
    provider_meeting_id: str
    join_url: str

class MeetingProvider:
    def create_meeting(self, identity: str, **kwargs) -> MeetingResult:
        raise NotImplementedError

class JitsiProvider(MeetingProvider):
    def create_meeting(self, identity: str, **kwargs) -> MeetingResult:
        # Derive room names via HMAC-SHA256 keyed by SECRET_KEY so they remain
        # deterministic for a given booking identity yet unguessable externally.
        jitsi_domain = kwargs.get("jitsi_domain") or getattr(settings, "JITSI_DOMAIN", "meet.jit.si")
        secret = (getattr(settings, "SECRET_KEY", None) or "iqralms-jitsi-fallback").encode("utf-8")
        hash_hex = hmac.new(secret, identity.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
        room_name = f"quranacademy-{hash_hex}"
        join_url = f"https://{jitsi_domain}/{room_name}"
        return MeetingResult(
            provider="jitsi",
            provider_meeting_id=room_name,
            join_url=join_url
        )

def get_provider(provider_name: str = "jitsi") -> MeetingProvider:
    # Jitsi is the sole video conferencing provider
    return JitsiProvider()

def create_meeting(provider_name: str, identity: str, **kwargs) -> MeetingResult:
    provider = get_provider(provider_name)
    return provider.create_meeting(identity, **kwargs)

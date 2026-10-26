import hashlib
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
        # Jitsi room names exist just by making the URL
        # We hash the identity to make it idempotent and stable for the same session.
        jitsi_domain = kwargs.get("jitsi_domain") or getattr(settings, "JITSI_DOMAIN", "meet.jit.si")
        hash_hex = hashlib.sha256(identity.encode('utf-8')).hexdigest()[:16]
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

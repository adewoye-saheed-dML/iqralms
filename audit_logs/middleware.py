import contextvars
import re
import uuid

_request_id_ctx: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "request_id", default=None
)
_SAFE_REQUEST_ID_RE = re.compile(r"[^a-zA-Z0-9._\-:]")


def get_current_request_id():
    return _request_id_ctx.get()


class RequestIDMiddleware:
    """
    Reads X-Request-ID from incoming headers, sanitizes it, or generates a UUID.
    Stores it in a contextvar for audit logging and sets X-Request-ID on the response.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        raw_id = request.headers.get("X-Request-ID")
        request_id = ""
        if raw_id:
            request_id = _SAFE_REQUEST_ID_RE.sub("", str(raw_id))[:128]
        if not request_id:
            request_id = str(uuid.uuid4())

        request.id = request_id
        token = _request_id_ctx.set(request_id)
        try:
            response = self.get_response(request)
        finally:
            _request_id_ctx.reset(token)

        response["X-Request-ID"] = request_id
        return response

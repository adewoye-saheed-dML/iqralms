"""Field-level validators for the accounts app."""

import base64
import binascii
import io
from functools import lru_cache
from urllib.parse import urlparse
from zoneinfo import available_timezones

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator

_RASTER_DATA_URI_FORMATS = {
    "data:image/png;base64,": {"PNG"},
    "data:image/jpeg;base64,": {"JPEG"},
    "data:image/jpg;base64,": {"JPEG"},
    "data:image/webp;base64,": {"WEBP"},
    "data:image/gif;base64,": {"GIF"},
}
_MAX_IMAGE_DATA_URI_BYTES = 4 * 1024 * 1024
_MAX_IMAGE_PIXELS = 25_000_000
_URL_VALIDATOR = URLValidator(schemes=["http", "https"])


@lru_cache(maxsize=1)
def _known_timezones() -> frozenset:
    # available_timezones() walks the tz database; cache it for the process.
    return frozenset(available_timezones())


def validate_iana_timezone(value):
    """Require a real IANA zone name, e.g. 'Africa/Lagos'.

    Students and teachers span timezones, so a typo here silently misplaces
    every future session. Fail at write time instead.
    """
    if value not in _known_timezones():
        raise ValidationError(
            "%(value)s is not a valid IANA timezone name (e.g. 'Africa/Lagos').",
            code="invalid_timezone",
            params={"value": value},
        )


def validate_safe_image_url(
    value: str,
    *,
    max_length: int = 3_000_000,
    svg_error: str = "SVG data URIs are not permitted.",
    invalid_error: str = "Invalid image URL format. Must be an http/https URL or raster image data URI.",
) -> str:
    """Validate an avatar/logo URL or raster data URI against XSS and malformed payloads."""
    if not value:
        return ""
    if not isinstance(value, str):
        raise ValidationError(invalid_error, code="invalid_image_url")
    trimmed = value.strip()
    if not trimmed:
        return ""
    if len(trimmed) > max_length:
        raise ValidationError(
            "Image URL or data URI exceeds maximum permitted size.",
            code="image_url_too_large",
        )
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in trimmed):
        raise ValidationError(invalid_error, code="invalid_image_url")

    lower = trimmed.lower()
    if lower.startswith("data:image/svg"):
        raise ValidationError(svg_error, code="svg_not_permitted")

    if lower.startswith("data:"):
        matched_prefix = next(
            (prefix for prefix in _RASTER_DATA_URI_FORMATS if lower.startswith(prefix)),
            None,
        )
        if not matched_prefix or "," not in trimmed:
            raise ValidationError(invalid_error, code="invalid_image_url")

        _, b64_payload = trimmed.split(",", 1)
        try:
            raw_bytes = base64.b64decode(b64_payload, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValidationError(
                "Image data URI contains invalid base64 content.",
                code="invalid_image_data_uri",
            ) from exc

        if not raw_bytes or len(raw_bytes) > _MAX_IMAGE_DATA_URI_BYTES:
            raise ValidationError(
                "Image data URI exceeds maximum permitted decoded size.",
                code="image_data_uri_too_large",
            )

        from PIL import Image, UnidentifiedImageError

        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                if img.width * img.height > _MAX_IMAGE_PIXELS:
                    raise ValidationError(
                        "Image dimensions exceed maximum permitted size.",
                        code="image_too_large",
                    )
                img_format = img.format
                img.verify()
        except ValidationError:
            raise
        except (
            UnidentifiedImageError,
            Image.DecompressionBombError,
            OSError,
            ValueError,
        ) as exc:
            raise ValidationError(
                "Image data URI does not contain a valid raster image.",
                code="invalid_image_data_uri",
            ) from exc

        if img_format not in _RASTER_DATA_URI_FORMATS[matched_prefix]:
            raise ValidationError(
                "Image data URI content does not match its declared MIME type.",
                code="image_mime_mismatch",
            )
        return trimmed

    if trimmed.startswith("/"):
        if trimmed.startswith("//") or "\\" in trimmed:
            raise ValidationError(invalid_error, code="invalid_image_url")
        return trimmed

    if lower.startswith(("http://", "https://")):
        parsed = urlparse(trimmed)
        if not parsed.netloc:
            raise ValidationError(invalid_error, code="invalid_image_url")
        _URL_VALIDATOR(trimmed)
        return trimmed

    raise ValidationError(invalid_error, code="invalid_image_url")

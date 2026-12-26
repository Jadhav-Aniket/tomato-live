import hashlib
import hmac
import time

from app.config import get_settings
from app.errors import ApiError


def sign(raw: bytes, timestamp: int | None = None) -> str:
    t = int(time.time()) if timestamp is None else timestamp
    return f"t={t},v1={_digest(str(t), raw)}"


def _digest(t: str, raw: bytes) -> str:
    secret = get_settings().payment_webhook_secret.encode()
    return hmac.new(secret, t.encode() + b"." + raw, hashlib.sha256).hexdigest()


def verify(header: str | None, raw: bytes) -> None:
    """Reject forgeries, and replays of old captures. Replays inside the window are caught by the event id."""
    if not header:
        raise ApiError(401, "SIGNATURE_MISSING", "Send an X-Signature header.")
    parts = [p.strip().partition("=") for p in header.split(",")]
    t = next((v for k, _, v in parts if k == "t"), "")
    given = [v for k, _, v in parts if k == "v1"]
    expected = _digest(t, raw).encode()
    if not (t.isascii() and t.isdigit() and len(t) <= 12) or not any(
        hmac.compare_digest(expected, v.encode()) for v in given
    ):
        raise ApiError(401, "SIGNATURE_INVALID", "The webhook signature does not match.")
    if abs(time.time() - int(t)) > get_settings().webhook_tolerance_seconds:
        raise ApiError(401, "SIGNATURE_EXPIRED", "The webhook timestamp is outside the allowed window.")

import hashlib
import hmac

from oms.core.config import Settings
from oms.core.exceptions import UnauthorizedError
from oms.modules.orders.adapters.base import ChannelType


def _get_channel_secret(channel: ChannelType, settings: Settings) -> str:
    secret_map: dict[ChannelType, str] = {
        "COUPANG": settings.webhook_secret_coupang,
        "SMARTSTORE": settings.webhook_secret_smartstore,
        "OWN_MALL": settings.webhook_secret_own_mall,
    }
    return secret_map[channel]


def compute_webhook_signature(secret: str, raw_body: bytes) -> str:
    """원시 HTTP 본문 바이트에 대한 sha256=<hex> HMAC 서명을 생성한다."""
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_webhook_signature(
    channel: ChannelType,
    raw_body: bytes,
    signature_header: str | None,
    settings: Settings,
) -> None:
    """상수 시간 비교(hmac.compare_digest)로 채널 웹훅 서명 무결성을 검증한다.

    JSON 재직렬화 시 공백·키 순서 차이로 오검증이 발생하므로 반드시 raw_body를 사용한다.
    """
    if signature_header is None or not signature_header.startswith("sha256="):
        raise UnauthorizedError("Missing or malformed X-Webhook-Signature header")

    expected = compute_webhook_signature(_get_channel_secret(channel, settings), raw_body)
    if not hmac.compare_digest(expected, signature_header.strip()):
        raise UnauthorizedError("Invalid webhook HMAC signature")

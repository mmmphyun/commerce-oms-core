from oms.core.exceptions import UnprocessableError
from oms.modules.orders.adapters.base import ChannelOrderAdapter, ChannelType
from oms.modules.orders.adapters.coupang import CoupangOrderAdapter
from oms.modules.orders.adapters.own_mall import OwnMallOrderAdapter
from oms.modules.orders.adapters.smartstore import SmartStoreOrderAdapter

ADAPTER_REGISTRY: dict[ChannelType, ChannelOrderAdapter] = {
    "COUPANG": CoupangOrderAdapter(),
    "SMARTSTORE": SmartStoreOrderAdapter(),
    "OWN_MALL": OwnMallOrderAdapter(),
}


def normalize_channel(channel: str) -> ChannelType:
    """경로 파라미터 채널명을 대문자로 정규화하고 지원 여부를 검증한다."""
    normalized = channel.strip().upper()
    if normalized not in ADAPTER_REGISTRY:
        raise UnprocessableError(f"Unsupported channel: {channel}")
    return normalized  # type: ignore[return-value]


def get_adapter(channel: str) -> ChannelOrderAdapter:
    """채널명에 매핑된 주문 어댑터를 반환한다."""
    return ADAPTER_REGISTRY[normalize_channel(channel)]

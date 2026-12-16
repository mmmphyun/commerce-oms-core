import pytest

from oms.core.config import Settings
from oms.core.exceptions import UnauthorizedError, UnprocessableError
from oms.modules.orders.adapters import get_adapter
from oms.modules.orders.webhook_auth import (
    compute_webhook_signature,
    verify_webhook_signature,
)


def test_coupang_adapter_normalizes_payload() -> None:
    adapter = get_adapter("coupang")
    normalized = adapter.parse(
        {
            "orderId": "CP-20261216-001",
            "orderedAt": "2026-12-16T09:00:00+09:00",
            "discount": {"couponCode": "WELCOME5000", "couponAmount": 5000},
            "orderItems": [
                {
                    "vendorItemId": "SKU-A",
                    "vendorItemName": "상품A",
                    "shippingCount": 2,
                    "salesPrice": 10000,
                }
            ],
        }
    )

    assert normalized.channel == "COUPANG"
    assert normalized.external_order_id == "CP-20261216-001"
    assert normalized.coupon_discount_amount == 5000
    assert normalized.items[0].sku == "SKU-A"
    assert normalized.items[0].quantity == 2
    assert normalized.items[0].unit_price == 10000


def test_smartstore_adapter_normalizes_payload() -> None:
    adapter = get_adapter("SMARTSTORE")
    normalized = adapter.parse(
        {
            "order": {"orderId": "SS-99001", "paymentDate": "2026-12-16T09:05:00+09:00"},
            "coupon": {"code": "SS1000", "discountPrice": 1000},
            "productOrders": [
                {
                    "sellerProductCode": "SKU-B",
                    "productName": "상품B",
                    "quantity": 1,
                    "unitPrice": 15000,
                }
            ],
        }
    )

    assert normalized.channel == "SMARTSTORE"
    assert normalized.external_order_id == "SS-99001"
    assert normalized.coupon_code == "SS1000"
    assert normalized.items[0].sku == "SKU-B"


def test_own_mall_adapter_normalizes_payload() -> None:
    adapter = get_adapter("own_mall")
    normalized = adapter.parse(
        {
            "external_order_id": "OWN-777",
            "ordered_at": "2026-12-16T00:10:00Z",
            "coupon_code": None,
            "coupon_discount_amount": 0,
            "items": [{"sku": "SKU-C", "name": "상품C", "qty": 3, "price": 8000}],
        }
    )

    assert normalized.channel == "OWN_MALL"
    assert normalized.items[0].quantity == 3


def test_unsupported_channel_and_invalid_payload_raise_422() -> None:
    with pytest.raises(UnprocessableError):
        get_adapter("11st")

    adapter = get_adapter("COUPANG")
    with pytest.raises(UnprocessableError):
        adapter.parse({"orderId": "CP-BAD", "orderedAt": "2026-12-16T00:00:00Z", "orderItems": []})


def test_hmac_webhook_signature_verification() -> None:
    settings = Settings()
    raw_body = b'{"orderId":"CP-1"}'
    valid_sig = compute_webhook_signature(settings.webhook_secret_coupang, raw_body)

    verify_webhook_signature("COUPANG", raw_body, valid_sig, settings)

    with pytest.raises(UnauthorizedError):
        verify_webhook_signature("COUPANG", raw_body, None, settings)

    with pytest.raises(UnauthorizedError):
        verify_webhook_signature("COUPANG", b'{"orderId":"CP-2"}', valid_sig, settings)

    wrong_channel_sig = compute_webhook_signature(settings.webhook_secret_smartstore, raw_body)
    with pytest.raises(UnauthorizedError):
        verify_webhook_signature("COUPANG", raw_body, wrong_channel_sig, settings)

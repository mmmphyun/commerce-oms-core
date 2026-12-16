from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header

from oms.core.exceptions import InvalidTenantHeaderError, TenantHeaderMissingError


def get_tenant_id(
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
) -> UUID:
    """요청 헤더에서 테넌트 UUID를 추출·검증한다.

    RLS 세션 변수 오염을 피하기 위해 모든 요청은 명시적 헤더로 테넌트를 식별한다.
    """
    if x_tenant_id is None or not x_tenant_id.strip():
        raise TenantHeaderMissingError()
    try:
        return UUID(x_tenant_id.strip())
    except ValueError as exc:
        raise InvalidTenantHeaderError() from exc


TenantId = Annotated[UUID, Depends(get_tenant_id)]

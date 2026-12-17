from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse


class AppError(Exception):
    """도메인 및 경계 계층에서 사용하는 표준 애플리케이션 예외."""

    def __init__(self, status_code: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail


class TenantHeaderMissingError(AppError):
    """필수 X-Tenant-Id 헤더가 누락된 경우 발생."""

    def __init__(self, detail: str = "X-Tenant-Id header is required") -> None:
        super().__init__(status_code=400, code="TENANT_HEADER_MISSING", detail=detail)


class InvalidTenantHeaderError(AppError):
    """X-Tenant-Id 헤더 값이 유효한 UUID 형식이 아닌 경우 발생."""

    def __init__(self, detail: str = "X-Tenant-Id must be a valid UUID") -> None:
        super().__init__(status_code=400, code="INVALID_TENANT_ID", detail=detail)


class UnauthorizedError(AppError):
    """웹훅 HMAC 서명 누락 또는 위조 시 발생."""

    def __init__(self, detail: str = "Unauthorized webhook signature") -> None:
        super().__init__(status_code=401, code="UNAUTHORIZED", detail=detail)


class NotFoundError(AppError):
    """요청한 테넌트 범위 내 리소스를 찾지 못한 경우 발생."""

    def __init__(self, detail: str = "Resource not found") -> None:
        super().__init__(status_code=404, code="NOT_FOUND", detail=detail)


class ConflictError(AppError):
    """멱등키 충돌·버전 경합 등 상태 불일치 시 발생."""

    def __init__(self, detail: str = "Resource conflict") -> None:
        super().__init__(status_code=409, code="CONFLICT", detail=detail)


class UnprocessableError(AppError):
    """비즈니스 규칙 또는 정산/재고 불변식 위반 시 발생."""

    def __init__(self, detail: str = "Unprocessable request") -> None:
        super().__init__(status_code=422, code="UNPROCESSABLE_ENTITY", detail=detail)


class InsufficientStockError(AppError):
    """출고 가능 로트 총재고가 주문 요청 수량보다 부족할 때 발생."""

    def __init__(self, detail: str = "Insufficient available stock") -> None:
        super().__init__(status_code=422, code="INSUFFICIENT_STOCK", detail=detail)


class OptimisticLockConflictError(AppError):
    """낙관적 락 CAS 재시도 상한을 초과했을 때 발생."""

    def __init__(self, detail: str = "Optimistic lock retry limit exceeded") -> None:
        super().__init__(status_code=409, code="OPTIMISTIC_LOCK_CONFLICT", detail=detail)


def register_exception_handlers(app: FastAPI) -> None:
    """FastAPI 앱에 공통 AppError 예외 핸들러를 등록한다."""

    @app.exception_handler(AppError)
    async def handle_app_error(_request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"code": exc.code, "detail": exc.detail},
        )

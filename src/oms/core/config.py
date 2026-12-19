from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """애플리케이션 전역 환경 설정."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "commerce-oms-core"
    environment: str = "local"

    # 동시 100건 FEFO 부하 시 커넥션 풀 고갈과 lock 대기 경계를 분리 관측하기 위해 풀 상한을 고정
    database_url: str = "postgresql+asyncpg://oms:oms_dev_pw@localhost:5432/commerce_oms"
    db_pool_size: int = 20
    db_max_overflow: int = 30
    db_pool_timeout: int = 30

    # Docker 내부 통신 주소와 호스트 클라이언트용 SigV4 서명 주소를 분리해 403 불일치 방지
    minio_internal_endpoint: str = "http://localhost:9000"
    minio_public_endpoint: str = "http://localhost:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "minioadmin"
    minio_bucket: str = "oms-settlements"
    minio_region: str = "us-east-1"
    # Presigned 업로드 상한(기본 50MiB), URL 유효시간 및 MinIO 소켓 타임아웃 경계
    settlement_upload_max_bytes: int = 50 * 1024 * 1024
    presigned_upload_ttl_seconds: int = 300
    presigned_download_ttl_seconds: int = 300
    minio_connect_timeout_seconds: int = 5
    minio_read_timeout_seconds: int = 10
    # S3/MinIO Multipart 마지막 파트 외 최소 5MiB 제약 및 Core 스트리밍 fetch 청크 행 수
    export_multipart_part_bytes: int = 5 * 1024 * 1024
    export_stream_yield_per: int = 1000

    # Lease 만료 전까지 중복 요청을 PROCESSING으로 차단하는 기본 시간(초)
    idempotency_lease_seconds: int = 30

    # 채널별 웹훅 HMAC-SHA256 서명 검증 시크릿(로컬/테스트 기본값, 운영 환경은 env 주입 필수)
    webhook_secret_coupang: str = "dev-coupang-webhook-secret"
    webhook_secret_smartstore: str = "dev-smartstore-webhook-secret"
    webhook_secret_own_mall: str = "dev-own-mall-webhook-secret"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """캐시된 환경 설정 인스턴스를 반환한다."""
    return Settings()

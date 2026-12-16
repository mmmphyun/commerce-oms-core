# commerce-oms-core

멀티채널 이커머스용 주문·유통기한 로트재고(FEFO)·결제 멱등성·복식 정산 원장 B2B 백엔드 코어입니다.

## 핵심 구현 축 (4대 축)
1. **다채널 주문 수집 정규화**: 쿠팡·스마트스토어·자사몰 주문 JSON/웹훅을 공통 스키마로 정규화하는 어댑터 패턴 및 주문 시점 쿠폰 정수 배분·끝수 보정.
2. **FEFO 로트 재고 동시성**: 유통기한 임박 로트 다중 분할 차감, `inventory_allocations` 기반 부분 취소 원로트 복원, 비관적 락(`FOR UPDATE`) vs 낙관적 락(`version` CAS) 동시 100건 벤치마크.
3. **멱등키 2-Phase 결제 및 복식 정산 원장**: `Idempotency-Key` 3상태(`PROCESSING/COMPLETED/FAILED`), `locked_until` Lease TTL 복구, `request_hash` 검증, Append-only 복식 부기 원장(`settlement_ledger`).
4. **S3(MinIO) Presigned URL 정산서 파이프라인**: 외부 CSV Presigned PUT 직접 업로드, DB 원장 `O(chunk)` 스트리밍 월별 CSV 생성, Presigned GET 다운로드(`boto3` + `run_in_threadpool` 격리).

## 확정 아키텍처 요약
| 항목 | 선택 구조 | 참고 |
| :--- | :--- | :--- |
| 백엔드 구조 | Python 3.12 + FastAPI 모듈러 모놀리스 | 타 모듈 ORM 직접 참조 금지 (`import-linter` 검증) |
| 데이터베이스 | PostgreSQL 16 (SQLAlchemy 2.0 Async + `asyncpg`) | 전 테이블 `tenant_id NOT NULL` + 복합 FK |
| 원장 무결성 | 4계정 복식 부기 + DB 트리거(`no_mutate`, `balanced`) | `UPDATE`/`DELETE` 및 불균형 분개 커밋 차단 |
| 스토리지 경계 | MinIO S3 호환 + Presigned URL + `run_in_threadpool` | 내부/외부 SigV4 엔드포인트 분리 |

## 상세 문서 및 실측 결과
- 핵심 CS·도메인 개념 정리: [docs/architecture-concepts.md](docs/architecture-concepts.md)
- ADR 및 동시성·장애 주입 벤치마크 결과표: Milestone 3에서 실측 수치 반영 예정

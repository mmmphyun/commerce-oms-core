# commerce-oms-core

멀티채널 이커머스용 주문·유통기한 로트 재고(FEFO)·결제 멱등성·복식 정산 원장 B2B 백엔드 코어입니다.

## 핵심 구현 축 (4대 축)
1. **다채널 주문 수집 정규화**: 쿠팡·스마트스토어·자사몰 주문 웹훅(`raw_body` HMAC-SHA256, `hmac.compare_digest`)을 `Protocol` 어댑터로 공통 스키마에 정규화하고, 정수 `divmod` 최대 잔여법으로 쿠폰 배분·끝수 보정과 `ON CONFLICT DO NOTHING` 멱등 적재를 수행합니다.
2. **FEFO 로트 재고 동시성**: 유통기한(`expires_at`) 임박 로트 다중 분할 차감, 1:1 부모 헤더(`inventory_allocation_headers`) DDL 이중 할당 차단, 2계층 전역 락 순서, 부분 취소 원로트 역순 복원을 구현하고 비관적 락 vs 낙관적 락을 동시 100건 부하로 실측했습니다.
3. **멱등 2-Phase 결제 및 복식 정산 원장**: `Idempotency-Key` 3상태(`PROCESSING/COMPLETED/FAILED`), `locked_until` Lease TTL CAS 회수 및 `attempt_count` 펜싱, `request_hash` 검증, 전액 쿠폰 0원 결제 3중 방어, Append-only 4계정 복식 부기 원장(`DEFERRABLE` 대차일치 트리거)과 KST 정산월을 강제합니다.
4. **S3(MinIO) Presigned URL 및 `O(chunk)` 스트리밍**: 이중 엔드포인트(`MINIO_INTERNAL_ENDPOINT`/`MINIO_PUBLIC_ENDPOINT`) SigV4 분리, 불투명 Object Key·헤더 바인딩 Presigned PUT/GET, `run_in_threadpool` 격리, `REPEATABLE READ READ ONLY` + Core `conn.stream(yield_per=1000)` + 5MiB 지연 Multipart 월별 CSV 익스포터를 제공합니다.

## 선택한 구조 vs 버린 대안 (ADR)
| 영역 | 선택 구조 | 버린 대안 | 문서 |
| :--- | :--- | :--- | :--- |
| 아키텍처·DB | 4모듈 단방향 DAG(`import-linter` 5계약) + 단일 Primary PostgreSQL + 복합 FK | MSA+Kafka/Saga, 단일 패키지, Read Replica 기본 도입, PostgreSQL RLS | [ADR 0001](docs/adr/0001-modular-monolith-and-single-db.md) |
| 재고 동시성 | `PessimisticStrategy`(`FOR UPDATE`) 기본 + 헤더 DDL + 부분 인덱스 | `OptimisticStrategy` 기본 채택, Advisory Lock 단독, 단일 로트 차감 | [ADR 0002](docs/adr/0002-fefo-pessimistic-vs-optimistic.md) |
| 결제·원장 | `session_factory` 2-Phase 분리 + Lease/펜싱 + 4계정 복식 부기 원장 | 단일 트랜잭션 PG 호출, 타임아웃 즉시 `FAILED`, 단식 부기, 단순 버림 | [ADR 0003](docs/adr/0003-idempotent-two-phase-and-lease.md) |
| 파일·익스포트 | Presigned 오프로딩 + 공식 동기 `boto3`/스레드풀 + `REPEATABLE READ` + 5MiB 지연 Multipart | FastAPI 프록시 업로드, `aioboto3`, `BackgroundTasks`, Keyset 청크 분리, `aws_s3` | [ADR 0004](docs/adr/0004-presigned-url-and-streaming-export.md) |

## CI 실측 벤치마크 및 장애 주입 결과
> 검증 기준선: GitHub Actions `lint-and-test` (`ruff` 69 files, `import-linter` `5 kept, 0 broken`, Run `#50444380292`: 단위·통합·장애 주입 **84건 통과**, 벤치마크 **6건 통과**).
> 아래 표는 각 기능 도입 시점의 기준선 Run ID를 고정 인용했습니다. 공용 CI VM 특성상 실행 간 절대 지연(ms/TPS) 편차가 존재하므로 결정론적 지표(블록 수, 피크 메모리, `409`/`422` 비율)와 전략 간 상대 경향을 핵심 근거로 삼습니다.

### 1. FEFO 동시성 100건 실측 (CI Run `#50207988831`, PostgreSQL 16 루프백)
| 시나리오 | 전략 | OK/Total | 409 | 422 | Retries | p99 (ms) | TPS |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| Hot-Lot 충분 (100/100) | `PESSIMISTIC` | 100/100 | 0 | 0 | 0 | 886.04 | 107.1 |
| Hot-Lot 충분 (100/100) | `OPTIMISTIC` | 53/100 | 47 | 0 | 572 | 2822.50 | 34.3 |
| 선착순 품절 (50/100) | `PESSIMISTIC` | 50/100 | 0 | 50 | 0 | 758.86 | 126.1 |
| 선착순 품절 (50/100) | `OPTIMISTIC` | 50/100 | 36 | 14 | 498 | 1896.71 | 51.6 |
| 다중 SKU 분산 (10x3) | `PESSIMISTIC` | 100/100 | 0 | 0 | 0 | 694.81 | 132.6 |
| 다중 SKU 분산 (10x3) | `OPTIMISTIC` | 100/100 | 0 | 0 | 265 | 1261.10 | 75.9 |

- **부분 인덱스(`idx_inventory_lots_fefo`, 소진 5,000행 + 가용 20행)**: `Partial Index` (`LockRows -> Index Scan`, `22 blocks`, `0.064ms`) vs `Forced Seq Scan` (`LockRows -> Sort -> Seq Scan`, `87 blocks`, `0.304ms`).
- **커넥션 풀 상한 역전(동시 100건 `PESSIMISTIC`)**: `Pool(10+10=20)` `p99=514.67ms, TPS=185.2` > `Pool(20+30=50)` `p99=877.76ms, TPS=109.6` > `Pool(40+40=80)` `p99=1237.19ms, TPS=79.2` (단일 VM·단독 부하 결과이므로 `config.py` 기본값 `20+30=50`은 즉시 하향하지 않고 RDS·혼합 트래픽 튜닝 기준으로 유지).
- **`SAVEPOINT` vs 외부 롤백 재시도**: 무충돌 순차 50건 오버헤드 `+1.026ms/req` (`5.182ms` vs `4.156ms`); 고경합 동시 100건(`Pool=20`) `SAVEPOINT-Retry` `92/100 (TPS=76.0)` > `OuterRollback-Retry` `67/100 (TPS=48.6)`.

### 2. 50,000행 월별 CSV 스트리밍 및 `EXPLAIN` (CI Run `#50440235934`, PostgreSQL 16 + `pgsty/minio`)
| Rows | CSV (MiB) | Mode | Parts | Elapsed (s) | Peak Memory (MiB) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 50000 | 9.60 | MULTIPART | 2 | 2.243 | 17.71 |

| 구간 (`54,000`행) | Plan Nodes | Indexes | Hit | Read | Total | ms |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `2026-12` (50k, 92.6%) | `Index Scan` | `pk_settlement_ledger` | 1252 | 0 | 1252 | 9.862 |
| `2026-11` (4k, 7.4%) | `Sort -> Bitmap Heap Scan -> Bitmap Index Scan` | `idx_ledger_tenant_month_id` | 129 | 0 | 129 | 1.899 |
| `2026-11` Forced Seq Scan | `Sort -> Seq Scan` | - | 1103 | 0 | 1103 | 6.079 |

### 3. 장애 주입 검증 요약 (`tests/fault_injection`, Run `#50444380292`)
- **결제 멱등성**: 동일 키 동시 20건 PG 호출 1회, `request_hash` 불일치 `422`, 타임아웃 후 Lease 만료 회수 시 이중 과금 0건, 다른 키 동시 결제 `409` 차단.
- **이벤트 루프 비블로킹**: 동기 `boto3` 1초 블로킹(`head_object`, `head_bucket`) 중 `GET /health` 5회 연속 응답 `< 50ms`.

### 측정 타당성 한계 (단일 VM 루프백 기준)
1. **네트워크 RTT(루프백 약 0.1ms vs VPC 1-3ms)**: `asyncio.sleep()`은 DB `ClientRead` 왕복 대기 연장을 재현하지 못함(`tc netem`/Toxiproxy 필요).
2. **Cold Disk I/O**: `EXPLAIN` `Read Blocks`가 `0`(Warm Cache)이므로 디스크 스필 시 인덱스 격차 확대 가설이 남음.
3. **혼합 트래픽 풀 공유**: 단독 재고 부하에서의 `SAVEPOINT` 자연 스로틀링은 조회·결제 공유 시 Head-of-Line Blocking으로 전환될 수 있음.
4. **단일 VM CPU 경합 vs 물리 분리 멀티 Pod**: RDS 물리 분리 환경에서는 최적 풀 상한과 절대 TPS가 달라짐.
5. **MVCC Dead Tuple·Autovacuum**: `TRUNCATE` 직후 클린 테이블 측정치이므로 장기 Hot-Row 갱신 부하 검증이 별도로 필요함.

## 핵심 API 엔드포인트
> 모든 도메인 API는 `X-Tenant-Id` (UUID) 헤더가 필수입니다.

| Method | Path | 설명 |
| :--- | :--- | :--- |
| `GET` | `/health` | 이벤트 루프 생존 확인 (DB/MinIO I/O 무의존) |
| `POST` | `/api/v1/orders/ingest/{channel}` | `COUPANG` / `SMARTSTORE` / `OWN_MALL` 웹훅 `X-Webhook-Signature` HMAC-SHA256 검증 및 멱등 수집 |
| `GET` | `/api/v1/orders/{order_id}` | 주문·품목 조회 (`raw_payload` 미노출) |
| `POST` | `/api/v1/inventory/lots` | 유통기한 로트 입고 |
| `GET` | `/api/v1/inventory/lots` | FEFO 순서(`expires_at ASC, id ASC`) 로트 조회 |
| `POST` | `/api/v1/inventory/allocations` | FEFO 다중 로트 분할 할당 (`PESSIMISTIC` / `OPTIMISTIC`) |
| `POST` | `/api/v1/inventory/releases` | 부분 취소 원로트 역순 복원 |
| `POST` | `/api/v1/payments/orders/{order_id}/charge` | `Idempotency-Key` 기반 2-Phase 재고 할당·결제·복식 분개 |
| `POST` | `/api/v1/payments/orders/{order_id}/cancel` | `Idempotency-Key` 기반 부분·전액 취소 및 끝수 보정 환불 |
| `GET` | `/api/v1/payments/orders/{order_id}/transactions` | 주문 결제·환불 트랜잭션 이력 조회 |
| `POST` | `/api/v1/settlements/files/upload-url` | 외부 정산 CSV Presigned PUT URL 발급 (`Content-Length`/`Content-Type` 서명) |
| `POST` | `/api/v1/settlements/files/{file_id}/complete` | `head_object` ETag·바이트 검증 확정 (`PENDING -> READY / FAILED`) |
| `GET` | `/api/v1/settlements/files/{file_id}/download-url` | `Content-Disposition: attachment` Presigned GET URL 발급 |
| `GET` | `/api/v1/settlements/files` | 테넌트·정산월·방향별 파일 메타데이터 조회 |
| `POST` | `/api/v1/settlements/exports/monthly` | 월별 원장 `O(chunk)` 스트리밍 CSV 불변 스냅샷 생성 |

## 로컬 재현 가이드 (Windows PowerShell)
```powershell
# 1. 의존성 설치 및 인프라 기동 (PostgreSQL 16 + pgsty/minio)
uv sync --frozen
docker compose up -d --wait

# 2. DB 마이그레이션 적용
uv run alembic upgrade head

# 3. 정적 검사 및 모듈 경계 검증
uv run ruff format --check src tests alembic
uv run ruff check src tests alembic
uv run lint-imports

# 4. 전체 테스트 및 벤치마크 실행
uv run pytest tests/unit tests/integration tests/fault_injection -v
uv run pytest tests/benchmarks -v -s
```
- 로컬 Docker Desktop 미기동 환경에서는 DB·MinIO 의존 없는 검증(`ruff`, `lint-imports`, `uv run pytest tests/unit tests/fault_injection/test_storage_nonblocking.py -v`)만 실행 가능합니다.

## 상세 문서
- 핵심 CS·DB·보안 개념 정리 (1-32절): [docs/architecture-concepts.md](docs/architecture-concepts.md)
- 아키텍처 결정 기록 (ADR): [0001](docs/adr/0001-modular-monolith-and-single-db.md), [0002](docs/adr/0002-fefo-pessimistic-vs-optimistic.md), [0003](docs/adr/0003-idempotent-two-phase-and-lease.md), [0004](docs/adr/0004-presigned-url-and-streaming-export.md)

## 설계 배경과 실측으로 바뀐 생각
- **시작 동기**: 주문·정산처럼 실제 돈이 오가는 도메인은 처음이라 낯설었지만, 그렇기 때문에 더 많은 고민이 필요하다고 생각했습니다. 단순 CRUD 대신 실무에서 흔히 발생하는 장애 시나리오(고경합, PG 타임아웃, 1초 블로킹, 50,000행 대용량 부하)를 주입해 방어 설계의 한계와 트레이드오프를 숫자로 검증해 보고 싶었습니다.
- **로트(Lot)와 FEFO**: 구현하면서 개인적으로 가장 흥미로웠던 부분은 로트 모델이었습니다. 포병 복무 중 알게 모르게 접했던 탄약의 로트 번호 개념이 이커머스 유통기한 로트 재고와 그대로 맞닿아 있었고, 선입선출을 넘어 유통기한 기준 분할 차감과 출고 전 주문 부분 취소(할당 해제)의 역순 복원·정순 락 순서를 분리해 설계하는 과정이 재미있었습니다.
- **`SAVEPOINT` 자연 스로틀링 역설**: 처음에는 서브트랜잭션(`SAVEPOINT`)이 더 무겁기만 할 것이라고 예상했습니다. 하지만 고경합(`Pool=20`) 동시 100건 실측에서는 `SAVEPOINT-Retry`(`92/100`, `TPS 76.0`)가 외부 롤백 재시도(`67/100`, `TPS 48.6`)보다 더 잘 버텼습니다. 헤더 재삽입 비용 절감과 백오프 중 커넥션 점유의 자연 스로틀링이 겹친 단독 부하 결과였으며, 혼합 트래픽 Head-of-Line Blocking 및 `pg_subtrans` SLRU 경계까지 함께 고려해야 한다는 점이 인상 깊었습니다.
- **앞으로 더 실험해 보고 싶은 방향**: 현재 구조는 동시성을 PostgreSQL이 온전히 받아내고 있습니다. 이후에는 SKU 단위 요청 직렬화 큐(Redis/메시지큐)나 커넥션 멀티플렉싱(PgBouncer)을 앞단에 붙여 부하를 완충하는 실무 확장 구조로 넓혀 보고 싶고, 반대로 캐시 없이 DB 단독으로 동시성을 받아내는 접근이 PostgreSQL에서도 어디까지 가능한지 비교 실험해 보고 싶습니다. 단일 VM 루프백 한계(네트워크 RTT, 혼합 트래픽 풀 공유, Autovacuum)도 분산 환경에서 다시 확인하는 것이 다음 목표입니다.

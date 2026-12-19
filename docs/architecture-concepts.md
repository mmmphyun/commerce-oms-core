# `commerce-oms-core` 핵심 아키텍처 및 CS 개념 정리

본 문서는 `commerce-oms-core`의 핵심 설계 결정과 저수준 동작 원리·트레이드오프를 정리한 아키텍처 기술 레퍼런스입니다.

---

## 1. 로트(Lot)와 FEFO 재고 차감 모델

### 1.1 로트(Lot)와 FIFO vs FEFO
- **로트(Lot)**: 동일 상품(SKU)이라도 제조 배치와 유통기한이 같은 재고 묶음입니다. 군수 탄약 관리의 로트 번호와 동일한 개념이며, DB `inventory_lots` 테이블의 행(Row) 1건에 대응합니다.
- **FIFO (First-In, First-Out)**: 창고 입고 시각(`created_at`)이 빠른 재고부터 출고합니다.
- **FEFO (First-Expired, First-Out)**: **유통기한(`expires_at`)이 가장 짧은 로트**부터 출고합니다. 제조사 출하 순서가 뒤바뀌어 늦게 입고된 물량의 유통기한이 더 짧을 수 있으므로 유통기한 관리가 필수인 소비재·식품·의약품 도메인에서는 FEFO가 표준입니다.

### 1.2 총재고 vs 임박 로트 잔량 (다중 로트 분할 차감의 필요성)
- **예시**: 동일 SKU에 로트 A(유통기한 1월, 잔량 **3개**)와 로트 B(유통기한 6월, 잔량 **50개**)가 존재합니다. 총재고는 **53개**, 최임박 로트 잔량은 **3개**입니다.
- **단일 로트 차감의 한계**: 고객이 5개를 주문할 때 단일 행에서만 전량 차감하면 두 가지 결함이 생깁니다.
  - 최임박 로트(A)만 검사하면 총재고가 53개인데도 `3 < 5`로 주문이 실패합니다.
  - 잔량 5개 이상인 로트(B)로 건너뛰면 로트 A의 3개가 영원히 소진되지 않아 FEFO 원칙이 깨집니다.
- **해법 (다중 로트 분할 차감)**: 로트 A에서 3개를 먼저 차감하고, 부족한 2개를 로트 B에서 이어 차감합니다.

### 1.3 할당 이력(`inventory_allocations`)과 락(Lock)의 구분
- **락(비관적/낙관적)**: 동시 트랜잭션이 `inventory_lots.available_qty`를 덮어쓰지 못하게 막는 **동시성 제어 수단**입니다.
- **할당 이력(`inventory_allocations`)**: 락 방식과 무관하게 "주문 품목 X가 로트 A에서 3개, 로트 B에서 2개를 차감했다"는 **매핑 사실**을 기록하는 테이블입니다. 이 기록이 있어야 부분 취소 시 원래 차감한 로트로 수량을 정확히 복원합니다.

---

## 2. 비관적 락 vs 낙관적 락과 Hot-Row 경합 계측

| 구분 | 비관적 락 (`SELECT ... FOR UPDATE`) | 낙관적 락 (`version` CAS) |
| :--- | :--- | :--- |
| **동작 원리** | PostgreSQL이 대상 행에 Row-level Exclusive Lock을 걸어 후속 트랜잭션을 DB 락 큐에서 대기(Blocking)시킴 | 락 없이 읽은 뒤 `UPDATE ... SET version = version + 1 WHERE id = $1 AND version = $2` 실행 |
| **Hot-Row 경합 (동시 100건)** | 충돌 실패 0건. 단, 락 대기로 응답 지연과 DB 커넥션 점유 시간 증가 | 1건만 `rowcount = 1` 성공, 99건 `rowcount = 0` 충돌 -> 앱이 루프로 재시도(Retry) |
| **핵심 위험** | 다중 행 락 획득 순서가 다르면 데드락(`40P01`) 발생 -> `(expires_at ASC, id ASC)` 고정 정렬 필수 | 재시도 폭주(Thundering Herd) 시 DB RTT 급증 및 실패율 폭등 -> 지수 백오프 + Full Jitter 필수 |
| **계측 목적** | 커넥션 대기 시간과 처리량(TPS) 한계 확인 | 재시도 횟수, 최종 실패율, p95/p99 지연으로 비관적 락 대비 손익분기점 실증 |

---

## 3. 부분 취소, 쿠폰 끝수 보정, 단식 vs 복식 부기 원장

### 3.1 부분 취소를 유지하는 이유
- 멀티채널 이커머스 주문은 1건에 상품 여러 종이 묶이며, 쿠팡·스마트스토어 채널 API가 품목 단위 부분 취소(`PARTIAL_CANCEL`) 이벤트를 전송합니다.
- 전액 취소 후 재주문만 허용하면 정상 출고 품목의 매출까지 손실됩니다.
- 백엔드 관점에서도 부분 취소는 **정수 끝수 오차 방어, 누적 환불 상한, 부분 로트 복원, 부분 취소 멱등성**을 검증하는 핵심 경계입니다.

### 3.2 쿠폰 정수 비례 배분과 끝수(1원) 초과 환불 방어
- **오류 사례**: 10,000원 상품 3개(총 30,000원)에 정액 쿠폰 5,000원을 적용해 25,000원을 결제했습니다. 1개씩 3회 부분 취소 시 단순 버림(`floor(5000 / 3) = 1666원`)을 매번 적용하면 회당 `8,334원 * 3 = 25,002원`이 환불되어 실결제액보다 2원 초과 손실이 납니다.
- **방어 규칙 (Residual Adjustment)**: 마지막 잔여 수량을 취소할 때(`cancelled_quantity + cancel_qty == quantity`), 남은 쿠폰 배분액(`allocated_coupon_amount - refunded_coupon_amount`)과 남은 결제액(`net_amount - refunded_amount`)을 그대로 정산합니다.
  - 1차: 쿠폰 `1,666` / 환불 `8,334`
  - 2차: 쿠폰 `1,666` / 환불 `8,334`
  - 3차(최종 보정): 쿠폰 `1,668` / 환불 `8,332` -> 합계 `25,000원` 정확 일치.

### 3.3 단식 부기 vs 복식 부기 (체크섬 원리)
- **단식 부기(Single-entry)**: 가계부처럼 현금 변동만 행 1개로 기록합니다(`+25,000`). 쿠폰 취소 누락이나 부호 반전 버그가 나도 테이블 내부에 모순을 검증할 수학적 등식이 없어 **조용한 데이터 오염(Silent Data Corruption)**이 발생합니다.
- **복식 부기(Double-entry)**: 하나의 거래(`journal_id`)를 원인과 결과(차변 `DEBIT` / 대변 `CREDIT`)로 나누어 **차변 합 == 대변 합**을 강제합니다. 네트워크 패킷의 체크섬(Checksum)과 동일한 보존 법칙입니다.
  - 결제 예시(상품 30,000원, 쿠폰 5,000원, 실결제 25,000원):
    - `DEBIT` `PG_RECEIVABLE`: `25,000`
    - `DEBIT` `COUPON_EXPENSE`: `5,000`
    - `CREDIT` `SALES_REVENUE`: `30,000`
  - PostgreSQL `DEFERRABLE INITIALLY DEFERRED` 트리거가 커밋 시점에 `SUM(DEBIT) == SUM(CREDIT)`를 검사하므로, 1원이라도 어긋나거나 분개 행이 누락되면 DB가 즉시 롤백합니다.

---

## 4. 멱등키 3상태와 2-Phase 커밋·Lease 복구

- **단일 트랜잭션 안티패턴**: DB 트랜잭션을 연 채 외부 PG 응답을 기다리면 PG 지연 시 DB 커넥션 풀이 고갈되어 전체 API가 정지합니다.
- **2-Phase 커밋 경계**:
  1. **Phase 1**: `idempotency_keys`에 `(status='PROCESSING', request_hash, locked_until)`을 독립 트랜잭션으로 커밋하고 DB 커넥션을 반환합니다.
  2. **외부 PG 호출**: 동일 `Idempotency-Key`를 넘겨 비동기 PG 호출을 수행합니다.
  3. **Phase 2**: 새 트랜잭션에서 결제 내역, 복식 원장 분개, `idempotency_keys(status='COMPLETED', response_body)`를 원자적으로 커밋합니다.
- **장애·변조 방어**:
  - `request_hash`(SHA-256) 불일치: 같은 키로 금액·품목을 바꿔 보낸 버그 요청을 `409/422`로 거부합니다.
  - Lease TTL(`locked_until`): Phase 1 직후 서버가 크래시되어 `PROCESSING`이 고착된 경우, Lease 만료 후 CAS 갱신으로 재시도 소유권을 회수합니다.

---

## 5. S3(MinIO) Data Plane 오프로딩과 이벤트 루프 블로킹

### 5.1 백업이 아닌 Data Plane 분리와 청크 스트리밍 트레이드오프
- **역할**: S3(MinIO)는 DB WAL 백업이 아니라 월말 정산 CSV의 **불변 스냅샷 보관**과 **대용량 파일 전송 오프로딩(Data Plane)**을 담당합니다.
- **외부 정산서 업로드(Presigned PUT)**: 클라이언트가 MinIO에 직접 PUT 하므로 FastAPI 메모리 통과량이 **0바이트**입니다.
- **DB 원장 월별 CSV 생성 트레이드오프**:
  - 웹 요청에서 전체 행 로드 -> 동시 요청 시 OOM 및 반복 풀 스캔 발생.
  - DB 엔진 직접 덤프(`aws_s3`) -> AWS RDS 종속, 로컬 Docker 이식 불가, DB CPU/네트워크 직접 점유.
  - **청크 스트리밍 익스포터(채택)**: PostgreSQL 서버 커서로 일정 행씩 읽어 MinIO Multipart로 스트리밍하고 버퍼를 즉시 해제합니다. 생성 시 메모리가 `O(chunk)` 상수로 고정되며, 이후 다운로드는 Presigned GET으로 DB 조회 0회·FastAPI 메모리 0바이트를 달성합니다.

### 5.2 동기 `boto3`와 FastAPI 단일 이벤트 루프 정지
- FastAPI `async def` 엔드포인트는 **단일 메인 스레드의 `asyncio` 이벤트 루프**에서 `await` 지점마다 협력적으로 교대 실행합니다.
- 이 안에서 동기 `boto3`(블로킹 소켓 `connect()`/`recv()` 시스템 콜)를 직접 실행하면 OS 커널이 메인 스레드를 정지시켜 **모든 동시 HTTP 요청이 멈춥니다(Event Loop Starvation)**.
- **격리**: `run_in_threadpool`로 동기 `boto3` I/O를 별도 워커 스레드 풀로 위임합니다. 네트워크 I/O 시스템 콜 동안 Python GIL이 해제되므로 메인 이벤트 루프는 다른 요청을 정상 처리합니다.

---

## 6. SQLAlchemy 2.0 Async(`asyncpg`), 지연 로딩 및 Read Replica

### 6.1 지연 로딩(Lazy Loading)과 `lazy="raise"`
- **Async 개념**: `sync`가 동기(블로킹), `async`가 비동기(논블로킹)입니다. SQLAlchemy 2.0 Async는 비동기 드라이버(`asyncpg`) 위에서 `await session.execute(...)`를 수행합니다.
- **지연 로딩의 의미**: 시간 초과(Timeout)가 아니라, 부모(`Order`) 조회 후 나중에 코드가 `order.items` 속성에 접근하는 시점에 ORM이 몰래 추가 `SELECT`를 실행하는 방식입니다.
- **`MissingGreenlet` 발생 원리**: Python 문법상 일반 속성 접근(`order.items`)에 `await`를 붙일 수 없으므로, 비동기 루프에서 암묵적 DB I/O를 시도하면 즉시 런타임 예외가 발생합니다.
- **안전장치**:
  - `lazy="raise"`: 지연 로딩 시도 자체를 개발·테스트 단계에서 즉시 예외로 차단하고, `selectinload(...)` 명시적 즉시 로딩을 강제합니다(N+1 쿼리도 동시 차단).
  - `expire_on_commit=False`: 커밋 직후 ORM 객체 속성이 만료되어 재조회(지연 로딩)가 유발되는 현상을 막습니다.

### 6.2 PostgreSQL Read Replica를 이번 범위에서 제외한 이유
- PostgreSQL 스트리밍 복제는 기본적으로 비동기라 Primary와 Replica 사이에 **복제 지연(Replication Lag, 수 ms - 수백 ms)**이 존재합니다.
- 주문 생성, FEFO 재고 차감, 멱등 결제, 부분 취소는 **강한 일관성(Read-Your-Own-Writes)**이 필수이므로 Replica에서 읽으면 Stale Read 정합성 오류가 발생합니다.
- 복제 지연을 허용할 수 있는 작업은 월별 정산 CSV 배치 읽기뿐이므로, 2.5주 MVP에서는 단일 Primary 노드로 구현하고 정산 배치용 Read Replica 분리 전략은 ADR에 기록합니다.


---

## Part 2: PR #4 (`feat/schema-and-core`) 핵심 DB·인프라 개념

## 7. 복합 외래키(Composite FK) 기반 테넌트 교차 참조 차단

- **단일 FK의 IDOR 맹점**: 자식 테이블(`order_items`)이 `order_id -> orders(id)`만 참조하면, 애플리케이션 버그로 테넌트 B의 요청에 테넌트 A의 `order_id`가 전달되어도 DB 외래키 검증을 통과합니다.
- **복합 FK 방어 원리**: 부모 테이블(`orders`, `inventory_lots`, `payment_transactions`)에 `UNIQUE (tenant_id, id)`를 선언하고, 자식 테이블이 `FOREIGN KEY (tenant_id, parent_id) REFERENCES parent(tenant_id, id)`를 참조하도록 강제합니다.
- 이 구조에서는 `tenant_id`와 `parent_id` 쌍이 부모에 동시에 존재해야만 삽입을 허용하므로, 애플리케이션 버그가 발생해도 PostgreSQL 스토리지 계층이 즉시 `IntegrityError`로 교차 참조를 차단합니다.

---

## 8. PostgreSQL 부분 인덱스(Partial Index)와 실측 검증 경계

### 8.1 현재 스키마의 인덱스 배치 현황
- **부분 인덱스(Partial Index) 2곳**:
  - `inventory_lots`: `idx_inventory_lots_fefo ON (tenant_id, sku, expires_at ASC, id ASC) WHERE available_qty > 0` — 재고가 `0`으로 소진된 과거 로트를 B-Tree에서 제외해 FEFO 탐색 대상과 Shared Buffers 점유를 줄입니다.
  - `idempotency_keys`: `idx_idem_processing_lease ON (locked_until) WHERE status = 'PROCESSING'` — 완료된 99% 이상의 키를 제외하고 Lease 만료 복구 대상만 인덱싱합니다.
- **일반 복합 인덱스 (접근 패턴 기반)**:
  - `orders`: `(tenant_id, status, ordered_at DESC)` — 테넌트별 상태·최신순 주문 조회.
  - `order_items` / `inventory_allocations`: `(tenant_id, order_id)`, `(tenant_id, order_item_id)`, `(tenant_id, lot_id)` — 주문 품목 조회 및 부분 취소 원로트 역추적.
  - `settlement_ledger`: `(tenant_id, settlement_month, id ASC)` (월별 키셋·커서 CSV 스트리밍), `(tenant_id, journal_id)` (커밋 직전 대차일치 트리거 고속화).

### 8.2 실측 여부 (설계 vs 검증 분리)
- 현재 인덱스 배치는 **쿼리 액세스 패턴과 슬로우 쿼리 우려 지점을 기준으로 한 사전 예측 설계**이며, 아직 대량 데이터 대상 `EXPLAIN (ANALYZE, BUFFERS)` 실측은 수행하지 않았습니다.
- **검증 계획**: Issue #6(동시 100건 FEFO 부하 테스트) 및 Issue #8(50,000행 월별 원장 CSV 스트리밍)에서 실제 실행 계획과 버퍼 히트율을 계측해 인덱스 효율을 검증합니다.

---

## 9. `DEFERRABLE INITIALLY DEFERRED` 제약 트리거

- **일반 행 트리거의 한계**: 일반 `AFTER INSERT` 트리거는 `INSERT` 1건마다 즉시 실행됩니다. 복식 부기 분개는 최소 2-3행(예: `PG_RECEIVABLE` + `COUPON_EXPENSE` + `SALES_REVENUE`)을 순차 삽입하므로 1행째 삽입 직후 검사하면 무조건 차변과 대변이 불일치해 실패합니다.
- **지연 제약 트리거 원리**: `CREATE CONSTRAINT TRIGGER ... AFTER INSERT ... DEFERRABLE INITIALLY DEFERRED`를 선언하면 PostgreSQL이 트리거 실행 시점을 개별 `INSERT`가 아닌 **트랜잭션 `COMMIT` 직전**으로 미룹니다.
- 따라서 트랜잭션 내 모든 분개 행이 삽입된 뒤 `SUM(DEBIT) == SUM(CREDIT)`를 단 한 번 검증하고, 1원이라도 어긋나면 전체 트랜잭션을 롤백합니다.

---

## 10. `DELETE` 행 트리거 vs `TRUNCATE`의 PostgreSQL 내부 동작과 보안 경계

- **성능 차이가 핵심이 아닌 이유**: 프로덕션 환경에서 `settlement_ledger`는 Append-only 원장이므로 `DELETE`뿐 아니라 `TRUNCATE`도 절대 호출하지 않습니다. `TRUNCATE`는 오직 `tests/conftest.py`에서 테스트 케이스 간 테이블을 초기화할 때만 사용합니다.
- **PostgreSQL 내부 메커니즘 차이**:
  - `DELETE`: MVCC 규칙에 따라 행마다 `xmax` 트랜잭션 ID를 마킹하고, `BEFORE/AFTER DELETE FOR EACH ROW` 트리거를 발동하며, Dead Tuple을 남겨 이후 `VACUUM` 정리가 필요합니다. 따라서 `trg_settlement_ledger_no_mutate` 트리거가 행 단위 `DELETE`를 차단합니다.
  - `TRUNCATE`: 행을 스캔하거나 수정하지 않고 테이블 전체에 `ACCESS EXCLUSIVE` 락을 건 뒤 OS 레벨 데이터 파일(relfilenode)을 새 빈 파일로 교체합니다(`O(1)`). 행 단위(`FOR EACH ROW`) `DELETE` 트리거가 동작하지 않는 이유도 행을 읽지 않기 때문입니다.
- **DevSecOps 보안 경계**: 애플리케이션이 사용하는 DB 계정이 `TRUNCATE` 권한을 가지면 SQL 인젝션이나 운영 실수로 원장을 통째로 비울 수 있습니다. 프로덕션 배포 시에는 DB 최소 권한 원칙에 따라 `REVOKE TRUNCATE ON settlement_ledger FROM app_user;`를 적용해 `TRUNCATE` 우회 자체를 차단해야 합니다.

---

## 11. 커넥션 풀 수명주기(`lifespan`, `pool_pre_ping`, `NullPool`)와 실측 튜닝 계획

- **상주 웹 서버 vs 단발성 CLI 분리**:
  - **FastAPI (`db.py`)**: 앱 시작 시 `lifespan`에서 `pool_size=20, max_overflow=30, pool_pre_ping=True` 풀을 생성해 TCP 소켓·인증 핸드셰이크 비용을 재사용합니다. 유휴 중 DB 재시작·방화벽 차단으로 끊긴 반개방(half-open) 소켓은 `pool_pre_ping=True`의 `SELECT 1` 사전 탐지로 걸러내며, 앱 종료 시 `engine.dispose()`로 소켓을 반환합니다.
  - **Alembic (`env.py`)**: 마이그레이션 스크립트는 1회 실행 후 종료되므로 커넥션을 유지할 필요가 없어 `NullPool`을 사용합니다.
- **PostgreSQL 프로세스 모델과 풀 상한 트레이드오프**:
  - PostgreSQL은 커넥션 1개당 백엔드 OS 프로세스 1개(`fork()`)를 할당합니다. 커넥션 풀을 무작정 크게 잡으면 동시 부하 시 OS 컨텍스트 스위칭과 내부 `LWLock` 경합이 폭증해 오히려 처리량과 p99 지연이 악화됩니다.
- **실측 기반 개편 계획**: 현재 `20 + 30`(최대 50 커넥션)은 초기 기준값입니다. Issue #6 동시 100건 FEFO 부하 테스트에서 비관적 락(`FOR UPDATE`)과 낙관적 락(`version` CAS)을 비교할 때 풀 점유와 p95/p99 지연을 함께 실측하고, 최적 풀 크기를 도출해 ADR에 반영할 계획입니다.

---

## Part 3: 다채널 주문 수집·웹훅 보안·동시 멱등성·모듈 경계 설계

## 12. HTTP 원시 바이트(`raw_body`) HMAC-SHA256 검증 및 리플레이 경계

- **원시 바이트(`raw_body`) 서명 필수성**: 외부 채널은 HTTP 요청 본문의 바이트 스트림 그대로 HMAC-SHA256 다이제스트를 생성합니다. 서버가 JSON을 `dict`로 파싱한 뒤 `json.dumps()`로 재직렬화하면 공백, 키 순서, 유니코드 이스케이프가 1바이트만 달라도 해시값이 완전히 달라져 정상 웹훅이 `401 Unauthorized`로 실패합니다. 따라서 `await request.body()`로 읽은 원시 바이트를 서명 검증에 직접 사용합니다.
- **타이밍 부채널 방어(`hmac.compare_digest`)**: 일반 `==` 문자열 비교는 첫 불일치 바이트에서 즉시 `False`를 반환(Short-circuit)하므로 응답 시간 편차를 통계 분석해 서명을 1바이트씩 추론하는 타이밍 공격에 노출됩니다. `hmac.compare_digest`는 모든 바이트를 상수 시간(Constant-Time)에 XOR 비교해 부채널을 차단합니다.
- **리플레이 공격(Replay Attack) 경계**: 동일 웹훅 패킷 재전송은 `(tenant_id, channel, external_order_id)` 유니크 멱등성으로 중복 적재를 막습니다. 다만 유효 시간 창 제한이 요구되는 외부 연동에서는 `X-Webhook-Timestamp` 헤더를 서명 대상에 결합해 허용 윈도우(예: 300초) 초과 요청을 거부하는 확장을 적용합니다.

---

## 13. `INSERT ... ON CONFLICT DO NOTHING`과 `READ COMMITTED` 동시 멱등성

- **Check-Then-Act(TOCTOU) 한계**: `SELECT`로 존재 여부를 먼저 확인한 뒤 `INSERT`하면 동시 요청 2건(Tx A, Tx B)이 모두 미존재를 읽고 `INSERT`해 `UniqueViolation` 예외를 유발합니다.
- **PostgreSQL 유니크 인덱스 대기 메커니즘**: `INSERT INTO orders ... ON CONFLICT (tenant_id, channel, external_order_id) DO NOTHING RETURNING id`는 인덱스 레벨에서 원자적으로 경쟁합니다.
  - Tx A가 미커밋 상태에서 Tx B가 동일 키로 진입하면 PostgreSQL은 Tx A가 `COMMIT` 또는 `ROLLBACK`할 때까지 Tx B를 대기시킵니다.
  - **Tx A 롤백 시**: Tx B가 대기에서 깨어나 정상 `INSERT`에 성공하고 `201 Created`를 반환합니다.
  - **Tx A 커밋 시**: Tx B는 `None`을 반환받고 `await session.rollback()`으로 트랜잭션을 초기화한 뒤, 최신 커밋 스냅샷에서 `selectinload(Order.items)`로 기존 주문을 조회해 `200 OK`(`is_duplicate=true`)를 반환합니다.

---

## 14. `Protocol` 어댑터 패턴과 `import-linter` 정적 경계 강제

- **구조적 서브타이핑(`typing.Protocol`)**: `ChannelOrderAdapter`를 `ABC` 상속 대신 `Protocol`로 정의해 구현체 간 상속 결합을 없앴습니다. 각 채널 어댑터(`COUPANG`, `SMARTSTORE`, `OWN_MALL`)는 자신의 페이로드를 공통 DTO `NormalizedOrder`로만 변환하며, 신규 채널 추가 시 어댑터와 레지스트리 1줄만 추가하면 서비스·라우터·DB 스키마 수정 없이 확장됩니다.
- **정적 AST 경계 검증(`import-linter`)**: 모듈러 모놀리스의 아키텍처 부식(예: `oms.core`가 `oms.modules`를 역참조하거나 타 모듈 ORM을 직접 import하는 행위)은 코드 리뷰만으로 막기 어렵습니다. `import-linter`는 런타임 실행 없이 전체 소스의 AST `import` 그래프를 정적 분석해 금지 계약 위반 시 CI 빌드를 즉시 실패시킵니다.

---

## 15. 최대 잔여법 상한 보장과 `raw_payload` 최소 노출 분리

- **정수 `divmod` 최대 잔여법의 상한 불변식**: 끝수 차액을 마지막 품목에 몰아주는 방식(Tail Residual)은 소액 품목이 마지막에 위치할 때 `allocated_coupon_amount > item_gross`가 되어 DB `CHECK` 제약을 위반할 수 있습니다. 반면 정수 `divmod(total_coupon * gross, total_gross)` 기반 최대 잔여법은 `total_coupon <= total_gross` 전제에서 `remainder > 0`인 품목에만 +1원을 배분하므로 모든 품목에서 `0 <= allocated <= gross`를 수학적으로 보장합니다.
- **감사 추적과 API 응답 스키마 분리(OWASP API3)**: 장애 추적·재파싱 근거로 `orders.raw_payload`(JSONB)에는 채널 원본 JSON 전체를 저장하되, 외부 API 응답 모델 `OrderResponse`에서는 해당 필드를 의도적으로 제외해 불필요한 내부·개인정보 필드의 과다 노출을 차단합니다.

---

## Part 4: FEFO 로트 동시성 엔진·DDL 심층 방어·락 계층·모듈 격리

## 16. 1:N 분할 할당의 DDL 심층 방어와 유니크 인덱스 XID 대기

- **1:N 자식 테이블의 유니크 제약 한계**: 주문 품목 1건(`order_item_id`)이 복수 로트(`LOT-A`, `LOT-B`)에서 분할 차감되므로 `inventory_allocations`에는 동일 `order_item_id` 행이 2건 이상 존재해야 합니다. 따라서 자식 테이블에 `UNIQUE (tenant_id, order_item_id)`를 직접 걸 수 없습니다. 기존 `(tenant_id, order_item_id, lot_id)` 유니크 제약만으로는 1차 요청이 로트 A를 소진한 뒤 2차 중복 요청이 로트 B에 삽입될 때 차단이 불가능해 이중 차감이 발생합니다.
- **공유 메모리 락 vs 1:1 부모 헤더 트레이드오프**:
  - **`pg_advisory_xact_lock`**: PostgreSQL 공유 메모리 락 테이블(`LockMethodLockHash`)에 64비트 정수 키만 기록하므로 Heap·B-Tree 쓰기 증폭과 WAL I/O가 0입니다. 그러나 애플리케이션 협약에 의존하므로 락 호출이 누락된 경로에서는 이중 할당을 막지 못합니다.
  - **`inventory_allocation_headers` (1:1 부모 헤더 DDL 강제)**: 할당 1건당 부모 행 1건과 WAL 쓰기 증폭이 추가되는 대신, `UNIQUE (tenant_id, order_item_id)` B-Tree 인덱스가 스토리지 계층에서 이중 할당을 물리적으로 차단합니다. 또한 품목당 단일 헤더 행이 존재하므로 동시 부분 취소 시 `SELECT ... FOR UPDATE` 직렬화 지점으로도 활용됩니다.
- **유니크 B-Tree 인덱스의 MVCC 트랜잭션 대기 원리**: Tx A(`XID=100`)가 미커밋 상태로 키 `K`를 `INSERT`한 직후 Tx B(`XID=101`)가 동일 키로 진입하면, PostgreSQL B-Tree 검색이 `xmin=100` 튜플을 감지합니다. 커밋 전에는 중복 여부를 판정할 수 없으므로 Tx B는 `XactLockTableWait`를 통해 Tx A의 `XID` 락 해제를 대기합니다(`INSERT ... ON CONFLICT DO NOTHING`은 Speculative Insertion 토큰으로 데드락을 회피). Tx A 종료 후 `pg_xact` 상태에 따라 커밋이면 `None` 반환(`409 Conflict`), 롤백이면 정상 삽입합니다.

---

## 17. 2계층 전역 락 순서(Lock Hierarchy)와 역순 복원 분리

- **교차 SKU·차감-복원 데드락 원인**: 트랜잭션 1이 `[SKU-A, SKU-B]`, 트랜잭션 2가 `[SKU-B, SKU-A]` 순서로 로트 락을 요청하거나 차감(`ASC`)과 복원(`DESC`)이 반대 순서로 행 락을 잡으면 OS 수준 순환 대기가 형성되어 PostgreSQL 데드락(`40P01`)이 발생합니다.
- **2계층 전역 락 순서 고정**: 모든 할당·복원 경로는 반드시 아래 단일 방향으로만 락을 획득합니다.
  1. **Level 1 (`inventory_allocation_headers`)**: 할당 시 `order_item_id ASC` 순으로 헤더 예약, 복원 시 해당 헤더 1행 `FOR UPDATE`.
  2. **Level 2 (`inventory_lots`)**: `sku ASC`로 품목을 정렬한 뒤, 각 SKU 내 로트를 `(expires_at ASC, id ASC)` 순으로 락 획득 및 `UPDATE` 실행.
- **비즈니스 배분 순서와 DB 락 순서의 분리**: 부분 취소 시 비즈니스 손실 최소화를 위해 기한이 긴 로트(`expires_at DESC, lot_id DESC`)부터 수량을 복원하도록 배분 계획을 산출하되, 실제 PostgreSQL `SELECT ... FOR UPDATE`와 낙관적 CAS `UPDATE` 실행 순서는 `(expires_at ASC, id ASC)`로 고정합니다.
- **취소 시점 만료 로트 처리**: 할당 후 출고 대기 중 만료된 로트가 취소되면 `available_qty`를 그대로 복원해 재고 보존 등식(`SUM(allocated - released) == SUM(initial - available)`)을 유지하며, 출고 할당 쿼리의 `expires_at > as_of_date` 조건이 만료 로트 오출고를 차단합니다.

---

## 18. `SAVEPOINT` 격리, `populate_existing=True`와 Full Jitter CAS

- **`SAVEPOINT` 서브트랜잭션 격리**: 낙관적 락(`OptimisticStrategy`)으로 다중 로트 분할 차감 중 1번째 로트 CAS가 성공한 뒤 2번째 로트에서 `rowcount = 0` 충돌이 발생하면, `session.begin_nested()`(`ROLLBACK TO SAVEPOINT`)가 바깥 단일 트랜잭션(Unit of Work)과 할당 헤더 예약은 유지한 채 서브트랜잭션 내 선행 로트 차감과 행 락만 롤백합니다. 단, 백오프 `asyncio.sleep()` 동안 바깥 트랜잭션이 `idle in transaction`으로 커넥션을 점유하므로 커넥션 풀 임계점은 부하 벤치마크에서 실측 검증합니다.
- **Identity Map stale `version` 차단**: `AsyncSession`은 같은 트랜잭션 내 재조회 시 메모리의 Identity Map 캐시를 우선 반환할 수 있습니다. CAS 재시도마다 `execution_options(populate_existing=True)`를 명시해 DB 최신 스냅샷의 `available_qty`와 `version`으로 ORM 인스턴스를 덮어씁니다.
- **Full Jitter 지수 백오프**: 고정 백오프(No Jitter)는 충돌 트랜잭션들이 동일 시점에 동시 재진입하는 Thundering Herd를 유발하고, Equal Jitter는 후반 구간에 재시도가 편중됩니다. `[0, min(max_delay, base_delay * 2^attempt)]` 구간 균등 분포인 Full Jitter를 적용해 재시도 시각을 분산하고 총 DB 충돌 횟수와 p99 지연을 낮춥니다.

---

## 19. 교차 모듈 ORM 메타데이터 격리와 `flush()` Unit of Work 경계

- **교차 모듈 ORM 무의존과 DDL 복합 FK 활용**: `inventory` 모듈이 `orders.models`를 import하지 않도록 `InventoryAllocationHeader` ORM 정의에는 `order_items` 대상 `ForeignKeyConstraint`를 생략해 `NoReferencedTableError`와 모듈 결합을 차단합니다. 대신 Alembic `0002` DDL의 `fk_alloc_headers_order_item (tenant_id, order_item_id)`가 DB 스토리지 계층에서 타 테넌트·미존재 `order_item_id`를 강제 차단하며, 서비스 계층이 PostgreSQL `SQLSTATE 23503`을 `404 NotFoundError`로 변환합니다.
- **`flush()` 전용 서비스와 양방향 AST 경계**: `InventoryService`의 모든 쓰기 메서드는 `session.flush()`까지만 실행하고 `commit()`을 호출하지 않아, 향후 결제 오케스트레이터(`payments/service.py`)가 단일 `AsyncSession`으로 `[재고·결제·원장]` ACID 원자성을 보장할 수 있게 합니다. `import-linter`가 `oms.modules.orders`와 `oms.modules.inventory` 간 상호 import를 정적 AST 수준에서 영구 차단합니다.

---

## Part 5: 2-Phase 세션 분리·펜싱 토큰·0원 결제 정합성·오케스트레이터 DAG

## 20. `session_factory` 2-Phase 세션 분리와 다른 키 동시 결제 차단

- **`Depends(get_db)`의 커넥션 풀 고갈 위험**: FastAPI `DbSession` 의존성은 HTTP 핸들러 함수가 반환될 때까지 `AsyncSession`과 하위 `asyncpg` 소켓을 점유합니다. 이 안에서 수 초간 대기하는 외부 PG HTTP 호출을 실행하면 커넥션 풀(최대 50개)이 즉시 고갈되어 무관한 주문·조회 API까지 연쇄 정지합니다.
- **2-Phase 세션 분리 메커니즘**: `PaymentService`는 `DbSession` 대신 `async_sessionmaker`(`session_factory`)를 직접 받아 Phase 1과 Phase 2를 별도 `async with session_factory()` 블록으로 분리합니다. Phase 1(`PROCESSING` Lease 획득, `CREATED` 주문 재고 선할당, `PENDING` 결제 행 생성)이 `commit()` 후 블록을 빠져나가면 커넥션이 풀에 즉시 반환되므로, 외부 PG 비동기 호출 중 DB 커넥션 점유 수는 **0개**입니다.
- **서로 다른 키 동시 진입 방어**: `idempotency_keys`의 `UNIQUE (tenant_id, endpoint, idempotency_key)`는 동일 키 재전송만 막을 뿐, 동일 주문에 `pay-1`과 `pay-2`가 동시에 들어오는 경합은 통과시킵니다. Phase 1에서 `orders` 행을 `SELECT ... FOR UPDATE`로 잠근 뒤 기존 `payment_transactions(tx_type='CHARGE', status IN ('PENDING', 'SUCCEEDED'))` 존재 여부를 검사해 후행 요청을 `409 Conflict`로 차단합니다.

---

## 21. Lease TTL 만료 CAS 회수와 `attempt_count` 펜싱 토큰

- **타임아웃 시 `PROCESSING` 유지 원칙**: 외부 PG 호출에서 `TimeoutError`(`504 PG_GATEWAY_TIMEOUT`)가 발생하면 PG 내부 승인이 이미 완료된 뒤 응답 패킷만 유실되었을 가능성(좀비 결제)을 배제할 수 없습니다. 이때 `FAILED`로 확정해 새 키 재결제를 허용하면 이중 과금이 발생하므로 `PROCESSING`과 기존 `locked_until` Lease를 유지합니다.
- **Lease 만료 CAS 회수**: Lease TTL이 경과한 뒤 동일 `Idempotency-Key` 재시도가 진입하면 `WHERE id = :id AND status = 'PROCESSING' AND locked_until <= NOW() AND attempt_count = :prev` CAS 갱신으로 `attempt_count + 1`과 새 `locked_until`을 단일 워커만 회수합니다.
- **펜싱 토큰(Fencing Token) 검증**: Lease가 만료되어 워커 2가 `attempt_count = 2`를 회수한 뒤, 지연에서 깨어난 워커 1(`attempt_count = 1`)이 Phase 2 커밋을 시도할 수 있습니다. Phase 2 완료 시 `WHERE id = :id AND status = 'PROCESSING' AND attempt_count = :my_attempt` 조건을 강제하므로, 구 워커는 `rowcount = 0`으로 `ConflictError`를 만나 트랜잭션 전체를 롤백합니다.
- **오류 코드 분리**: 동일 키로 상이한 페이로드를 보낸 `request_hash` 불일치는 `422 Unprocessable Entity` (`IDEMPOTENCY_KEY_REUSED`), 진행 중 경합은 `409 Conflict` (`IDEMPOTENCY_IN_PROGRESS`)로 분리해 클라이언트의 재시도 가능 여부를 HTTP 상태 코드로 명확히 구분합니다.

---

## 22. 전액 쿠폰 0원 결제 3중 방어, `payment_refund_items` 감사 및 KST 정산월

- **전액 쿠폰(0원 실결제) 3중 정합성 방어**: `orders.net_amount >= 0`과 모순되는 `payment_transactions.amount > 0` 제약을 `amount >= 0`으로 완화하되, 계산 버그에 의한 0원 결제를 막기 위해 3중 방어를 적용합니다.
  1. `orders.gross_amount <= 0`인 무상·오류 주문은 결제 서비스에서 `422`로 차단합니다.
  2. `orders` 테이블의 DB 제약(`gross_amount - coupon_discount_amount = net_amount`)에 의해 `gross > 0`이면서 `net = 0`인 상태는 100% 쿠폰 할인일 때만 성립합니다.
  3. 실결제·실환불액이 `0`이면 외부 PG 호출을 생략하고, `settlement_ledger` (`CHECK amount > 0`)에서는 0원 계정(`PG_RECEIVABLE` 또는 `REFUND_PAYABLE`)을 생략해 `COUPON_EXPENSE` / `SALES_REVENUE` 2행 균형 분개만 기록합니다.
- **`payment_refund_items` 영구 감사 분리**: `idempotency_keys`는 단기 TTL로 정리되는 운영 테이블이고 `order_items`는 누적 환불액만 보관하므로, 나중에 SKU별 환불 내역을 사후 백필할 수 없습니다. 별도 `payment_refund_items` 테이블에 트랜잭션별 품목 취소 수량과 끝수 보정(`Residual Adjustment`) 금액을 영구 기록합니다.
- **UTC 저장과 KST 정산월 분리**: DB 시각 컬럼은 모두 `TIMESTAMPTZ`(UTC)로 저장하되, `settlement_month`(`YYYY-MM`) 문자열 산출만 `ZoneInfo("Asia/Seoul")` KST 기준으로 변환해 월말 00:00-09:00 구간의 한국 채널 정산서 대사 오차를 제거합니다.

---

## 23. 4모듈 오케스트레이터 DAG, `import-linter` 전이 검사 및 별도 `FOR UPDATE`

- **오케스트레이터 DAG(방향성 비순환 그래프)**: 도메인 의존 방향을 `payments` -> (`orders`, `inventory`, `settlements`) -> `core` 단방향 비순환 그래프로 고정해 하위 3모듈 간 상호 의존과 순환 결합을 차단합니다.
- **`import-linter` 전이적 차단과 `allow_indirect_imports`**: `import-linter`의 `forbidden` 계약은 기본적으로 간접 경로(`payments -> orders.service -> orders.models`)까지 전이적으로 차단합니다. 따라서 하위 3모듈 간에는 전이적 금지를 유지하고, 오케스트레이터 `payments`의 타 모듈 `models.py` 금지 계약에만 `allow_indirect_imports = true`를 설정해 `service.py` 인터페이스 경유는 허용하면서 ORM 직접 import만 정적 차단합니다.
- **PostgreSQL `outer-join` 락 오류 회피 및 리비전 ID 한도**: PostgreSQL은 `LEFT OUTER JOIN` 결과에 `FOR UPDATE`를 허용하지 않으므로 `Order` 헤더와 `OrderItem` 목록을 별도 `FOR UPDATE` 쿼리(`ORDER BY id ASC`)로 순차 잠금 처리합니다. 또한 Alembic 기본 메타 테이블 `alembic_version.version_num`은 `VARCHAR(32)`이므로 마이그레이션 리비전 식별자는 32자 이하로 유지합니다.

---

## Part 6: FEFO 동시성 실측 해석, 커넥션 풀·`SAVEPOINT` 역설 및 로컬 벤치마크 한계

## 24. Hot-Lot vs 분산 부하 실측 해석과 비관적 락 기본 채택 근거

- **단일 Hot-Lot 충분 재고(100/100) 실측**: 동시 100건 요청이 동일 최임박 로트 1행에 집중될 때 `PessimisticStrategy`는 `100/100` 성공(`409 = 0건`, `p99 = 886.04ms`, `TPS = 107.1`)을 기록했습니다. 반면 `OptimisticStrategy`는 재고가 충분한데도 `53/100`만 성공(`409` 허위 실패 `47건`, 총 재시도 `572회`, `p99 = 2822.50ms`, `TPS = 34.3`)했습니다.
- **선착순 품절(50/100) 실측**: 재고 50개에 동시 100건이 몰릴 때 `PESSIMISTIC`은 정확히 `50/100` 완판·`422` `50건`·`409` `0건`(`TPS = 126.1`)으로 수렴했으나, `OPTIMISTIC`은 `50건` 소진 과정에서 `36건`이 품절 안내(`422`) 대신 락 재시도 초과(`409`)로 이탈했습니다(`Retries = 498`, `TPS = 51.6`).
- **다중 SKU·다중 로트 분산(10 SKU x 3 로트) 실측**: 경합이 10개 SKU로 분산되자 `OPTIMISTIC`도 `100/100` 성공에 도달했으나, 각 SKU 최임박 로트 경합 때문에 재시도 `265회`(`p99 = 1261.10ms`, `TPS = 75.9`)가 발생해 `PESSIMISTIC`(`p99 = 694.81ms`, `TPS = 132.6`)보다 느렸습니다.
- **부분 인덱스(`idx_inventory_lots_fefo`) 실효성 실측**: 소진 로트(`available_qty = 0`) 5,000행과 가용 로트 20행 적재 후 `EXPLAIN (ANALYZE, BUFFERS)`를 대조한 결과, 부분 인덱스는 `LockRows -> Index Scan`(`22 blocks`, `0.064ms`)으로 강제 `Seq Scan`(`LockRows -> Sort -> Seq Scan`, `87 blocks`, `0.304ms`) 대비 버퍼 약 4배·실행 시간 약 4.75배를 절감하고 `Sort` 노드를 제거했습니다.

---

## 25. 커넥션 풀 역전 현상(20 > 50 > 80)과 `SAVEPOINT` 자연 스로틀링 역설

- **커넥션 풀 상한별 동시 100건 `PESSIMISTIC` 실측**:
  - `Pool(10+10=20)`: `p50 = 358.07ms`, `p99 = 514.67ms`, `TPS = 185.2`
  - `Pool(20+30=50)`: `p50 = 655.08ms`, `p99 = 877.76ms`, `TPS = 109.6`
  - `Pool(40+40=80)`: `p50 = 949.50ms`, `p99 = 1237.19ms`, `TPS = 79.2`
- **역전 원인**: PostgreSQL은 커넥션 1개당 백엔드 OS 프로세스 1개를 할당하므로, 소수 vCPU 환경에서 50-80개 프로세스가 동일 행에 동시 진입하면 OS 컨텍스트 스위칭과 내부 `LWLock`·튜플 락 큐 경합이 급증합니다. 반면 소형 풀(`20`)은 초과 요청을 앱 메모리 큐에서 대기시켜 DB 코어가 실제 튜플 갱신에만 집중하게 만듭니다.
- **`SAVEPOINT` vs 외부 롤백 재시도 실측**:
  - **무충돌 순차 50건**: `SAVEPOINT`는 요청당 `5.182ms`로 미사용(`4.156ms`) 대비 순수 오버헤드 약 `1.026ms/req`가 추가됩니다.
  - **고경합 동시 100건**: `Pool = 20` 기준 `SAVEPOINT-Retry`가 `92/100`(`409 = 8`, `Retries = 326`, `TPS = 76.0`)으로 `OuterRollback-Retry`(`67/100`, `409 = 33`, `Retries = 587`, `TPS = 48.6`)보다 성공률과 TPS 모두 우세했습니다(`Pool = 50`에서도 `60/100` vs `46/100`).
- **역설 원인 및 운영 경계**: 외부 롤백은 충돌마다 `inventory_allocation_headers` `INSERT`, 트랜잭션 시작·종료, 풀 체크아웃을 전부 재실행하는 비용이 컸으며, `SAVEPOINT`가 백오프 중 커넥션을 쥐고 있는 현상이 단독 부하에서는 동시 진입 워커 수를 제한하는 **자연 스로틀링(Backpressure)**으로 작용했습니다. 단, 조회·결제 API가 같은 풀을 공유하는 혼합 트래픽에서는 타 API를 굶기는 Head-of-Line Blocking으로 전환되므로, 운영 환경에서는 `pg_stat_activity`의 `idle in transaction` 점유와 풀 대기 지표를 관측해 최종 결정해야 합니다.

---

## 26. 로컬·CI 벤치마크의 타당성 한계와 미실측 운영 가설 분리

이번 CI 실측 데이터는 **단일 VM 위 루프백 PostgreSQL 16**에서 관측한 사실이며, 실운영 분산 환경에서는 아래 5가지 미실측 가설이 결과에 영향을 줍니다.

1. **네트워크 RTT (루프백 약 0.1ms vs VPC 1-3ms)**: Python `asyncio.sleep()`은 프로토콜 왕복(`BEGIN -> SELECT -> SAVEPOINT -> UPDATE -> COMMIT`) 중 PostgreSQL 백엔드가 행 락을 쥔 채 `ClientRead`로 대기하는 시간 연장을 재현하지 못합니다. 정밀 재현에는 OS 커널 `tc netem` 또는 TCP 프록시(Toxiproxy)가 필요합니다. 다만 RTT가 추가될수록 왕복 횟수가 많은 낙관적 락과 `SAVEPOINT`가 더 불리해지므로 비관적 락 기본 채택 결론은 유지됩니다.
2. **Warm Cache vs Cold Disk I/O**: CI `EXPLAIN`의 `Read Blocks`는 `0`(메모리 캐시 100% 적중)이었습니다. 수백만 건의 과거 소진 로트가 디스크에 내려간 실운영에서는 `Seq Scan`의 디스크 I/O가 폭증해 부분 인덱스의 성능 격차가 더 확대될 가설이 성립합니다.
3. **혼합 트래픽 커넥션 풀 공유**: 이번 측정은 재고 할당 단독 부하였습니다. 주문·조회·결제가 단일 풀을 공유하면 풀 크기와 PgBouncer(Transaction Pooling) 적용 여부에 따라 최적 상한과 Head-of-Line Blocking 양상이 달라집니다.
4. **단일 VM CPU 경합 vs 물리 분리 멀티 Pod**: CI는 Python 앱과 PostgreSQL이 동일 VM 자원을 공유했습니다. 앱 Pod 다수와 고코어 RDS가 물리 분리된 환경에서는 절대 TPS와 최적 풀 상한이 DB vCPU 수에 비례해 달라집니다.
5. **MVCC Dead Tuple과 Autovacuum**: 테스트는 `TRUNCATE` 직후 클린 테이블에서 수행되었습니다. 장시간 동일 Hot-Row를 갱신하는 운영 부하에서는 Dead Tuple 누적과 `autovacuum` 비용을 스테이징 장기 부하로 별도 검증해야 합니다.

---

## Part 7: MinIO 이중 엔드포인트 SigV4·Presigned 엣지 보안·스레드풀 비블로킹 격리

## 27. Control/Data Plane 분리, SigV4 이중 엔드포인트 및 `boto3` Path-Style·체크섬 제약

- **Control Plane과 Data Plane 분리**:
  - **Control Plane (`클라이언트 -> FastAPI -> PostgreSQL`)**: 파일 크기·타입 검증, `settlement_files(status='PENDING')` 메타데이터 기록, Presigned URL 발급, `complete` 시 `HTTP HEAD`(본문 0바이트) 검증만 수행합니다.
  - **Data Plane (`클라이언트 <-> MinIO/S3`)**: 대용량 CSV 바이트 전송(최대 50MiB)은 클라이언트가 서명된 URL로 MinIO에 직접 `PUT`/`GET`하므로 FastAPI 메모리 통과량은 **0바이트**입니다. 로컬·CI는 AWS S3 API·SigV4 규격과 호환되는 `pgsty/minio` 컨테이너를 사용하며, 운영 환경에서는 엔드포인트와 자격증명 교체만으로 AWS S3로 이식됩니다.
- **이중 엔드포인트 분리(`MINIO_INTERNAL_ENDPOINT` vs `MINIO_PUBLIC_ENDPOINT`)**:
  - Docker·Kubernetes 사설 네트워크에서 서버는 내부 DNS(`http://minio:9000`)로 MinIO에 연결하지만, 외부 클라이언트는 공용 주소(`http://localhost:9000` 등)로 접속해야 합니다.
  - AWS SigV4 서명은 Canonical Request에 HTTP `Host` 헤더 값을 포함해 해시를 계산합니다. 내부 주소로 서명한 URL의 호스트 문자열만 치환하면 클라이언트가 보내는 `Host` 헤더와 서명 원문이 불일치해 MinIO가 `403 SignatureDoesNotMatch`를 반환합니다.
  - 따라서 `MinioObjectStorage`는 내부 통신(`head_bucket`, `create_bucket`, `head_object`)용 `_internal_client`와 로컬 CPU SigV4 서명 전용 `_public_client`를 분리해 생성합니다.
- **Path-Style과 `boto3` 자동 체크섬 제약**:
  - Virtual-Hosted 스타일(`bucket.localhost:9000`)은 로컬·컨테이너 DNS에서 해석 실패하므로 `addressing_style="path"`를 고정합니다.
  - `boto3 1.36+`(현재 `1.45.0`)는 기본 설정에서 Presigned PUT에 자동 CRC32 체크섬 파라미터를 주입해 일반 HTTP 클라이언트의 단순 PUT과 충돌할 수 있습니다. `request_checksum_calculation="when_required"`와 `response_checksum_validation="when_required"`를 명시해 불필요한 체크섬 강제를 차단합니다.

---

## 28. 불투명 Object Key, SigV4 대칭키 엣지 방어 및 `complete` 상태 머신 경계

- **불투명 Object Key(파일 경로 식별자)**:
  - S3/MinIO의 Object Key는 암호화 키가 아니라 버킷 내부 **파일 경로 식별자**입니다.
  - 클라이언트 원본 파일명(`../../타테넌트.csv` 등)을 경로에 사용하지 않고, 서버가 검증한 `tenant_id`와 서버 생성 `UUID(file_id)`만으로 `tenants/{tenant_id}/settlements/{month}/uploads/{file_id}.csv`를 생성해 Path Traversal과 키 충돌을 원천 차단합니다.
- **SigV4 대칭키 HMAC 검증 및 엣지 보안**:
  - AWS SigV4 Presigned URL은 FastAPI와 MinIO가 동일한 비밀키(`MINIO_SECRET_KEY`)를 공유하는 **대칭키 `HMAC-SHA256`** 기반 MAC 검증입니다(공개키 기반 검증이 필요한 CloudFront Signed URL과 달리 빠른 대칭키 HMAC을 사용).
  - Presigned PUT은 `Content-Length`(1B-50MiB)와 `Content-Type`(`text/csv`)을 `X-Amz-SignedHeaders`에 포함해, 본문 저장 전 MinIO 엣지에서 용량 DoS와 타입 변조를 `403`으로 사전 차단합니다.
  - Presigned GET은 `ResponseContentDisposition=attachment`를 서명해 브라우저가 위장 HTML/스크립트를 인라인 실행하는 Stored XSS 위험을 차단합니다.
- **`complete` 상태 머신(`PENDING -> READY / FAILED`)**:
  - 미업로드(`404`): 호출 순서 오류 등 일시 실패로 간주해 `PENDING`을 유지하고 `409`(`UPLOAD_OBJECT_NOT_FOUND`)를 반환해 정상 URL 재시도를 허용합니다.
  - 크기·ETag(앞뒤 쌍따옴표 `"` 정규화)·MIME 불일치: 변조·손상으로 간주해 `FAILED` 전이 및 `error_message` 감사 기록 후 `422`를 반환하고 후속 `complete`/`download-url` 호출을 `409`로 차단합니다.
  - `READY` 재호출: `expected_etag` 생략 또는 일치 시 MinIO 왕복 없이 멱등 `200 OK`(불일치 시 `409`)를 반환합니다.
- **방어 범위 경계(막는 것 vs 못 막는 것)**:
  - 현재 구조는 경로 탈취, 타 테넌트 접근(`404`), 용량 DoS·헤더 위조(`403`), 인라인 실행 XSS, 메타데이터 불일치 확정을 차단합니다.
  - 다만 0바이트 오프로딩 특성상 지정 크기와 `text/csv` 헤더를 맞춘 본문 내 악성 페이로드·CSV 수식 인젝션과 미확정 고아 객체 누적은 FastAPI가 직접 검사하지 못하므로, 운영 환경에서는 2-Bucket Quarantine 비동기 스캔 워커와 S3 Lifecycle 만료 정책으로 보완합니다(ADR 0004 확장안).

---

## 29. 공식 동기 `boto3` 선택 근거, `run_in_threadpool` 제한적 비동기화 및 DCL·2-Phase 세션 분리

- **단일 메인 스레드와 `run_in_threadpool`·GIL 해제**:
  - FastAPI `async def` 엔드포인트는 `uvicorn` 단일 메인 스레드의 `asyncio` 이벤트 루프에서 HTTP 소켓 입출력(`epoll`/`IOCP`)과 모든 코루틴을 `await` 지점마다 교대 실행합니다.
  - 동기 `boto3`가 블로킹 소켓 시스템콜(`connect`/`recv`)을 메인 스레드에서 직접 호출하면 OS 커널이 이벤트 루프 자체를 정지시킵니다. `run_in_threadpool`은 동기 작업을 별도 OS 워커 스레드 풀(AnyIO 기본 40개)로 위임하며, 워커 스레드가 C 레벨 I/O 대기 중 **CPython GIL을 해제**하므로 메인 루프는 `/health`를 `< 50ms`로 계속 처리합니다(`test_storage_nonblocking.py` 1초 블로킹 실증).
- **공식 동기 `boto3` 선택 근거와 제한적 비동기 어댑팅 한계**:
  - AWS 공식 Python SDK는 동기 `boto3`뿐이며, 제3자 `aioboto3`/`aiobotocore`는 `botocore` 버전 핀 충돌과 최신 SigV4·체크섬 정책 반영 지연 위험이 있습니다. Presigned 오프로딩 환경에서는 서버가 짧은 `HEAD`와 로컬 서명만 수행하므로 공식 `boto3` + 스레드풀 격리가 운영 안정성 면에서 유리합니다.
  - 단, `asyncpg`/`epoll`처럼 단일 스레드가 수천 개 소켓을 대기하는 진정한 비동기가 아니라 **워커 스레드 수(40개)만큼만** 동시 대기가 가능한 제한적 비동기 어댑팅입니다. MinIO 지연 시 스레드 풀 고갈을 막기 위해 `connect_timeout=5s`, `read_timeout=10s`, `retries={"max_attempts": 1}`을 강제합니다.
- **이중 검사 락(DCL) Lazy 버킷 초기화와 2-Phase 세션 분리**:
  - `lifespan` 기동 시 `ensure_bucket()`을 강제하면 MinIO 장애가 `/health`·주문·결제 API 기동까지 연쇄 중단시킵니다. `_bucket_ready` 플래그와 `asyncio.Lock` 이중 검사(DCL)로 첫 스토리지 호출 시 1회만 `head_bucket`/`create_bucket`을 수행하고, 다중 인스턴스 경합 오류(`BucketAlreadyOwnedByYou`, `BucketAlreadyExists`)는 멱등 무시합니다.
  - `complete_upload`는 Phase 1에서 메타데이터만 읽고 DB 세션을 반환해 외부 `head_object` 중 DB 커넥션 점유 수를 **0개**로 유지한 뒤, Phase 2에서 `SELECT ... FOR UPDATE`로 동시 확정 경합을 직렬화합니다.

---

## Part 8: DB 원장 `O(chunk)` 스트리밍·5MiB 지연 Multipart·PostgreSQL 선택도 기반 실행 계획

## 30. PostgreSQL `IDENTITY` 비순차 커밋, `REPEATABLE READ READ ONLY` 서버 커서 및 `VACUUM` Horizon 한계

- **`IDENTITY` 시퀀스 비순차 커밋과 Keyset Pagination 누락 위험**:
  - PostgreSQL `IDENTITY` 시퀀스는 롤백 대상이 아닌 **트랜잭션 비종속 카운터**입니다. `INSERT` 락 경합을 피하기 위해 번호는 삽입 시점에 즉시 발급되지만 `COMMIT` 시점은 각 트랜잭션마다 다릅니다.
  - 따라서 Tx A(`id=100`)가 Tx B(`id=101`)보다 늦게 커밋될 수 있습니다. Keyset Pagination(`WHERE id > :last_id`)을 페이지별 별도 트랜잭션으로 끊어 실행하면, 1페이지가 `id=101`까지 읽고 지나간 뒤 커밋된 `id=100` 행을 2페이지에서 영구 누락해 CSV `차변 != 대변` 스냅샷 오염이 발생합니다.
- **단일 `REPEATABLE READ READ ONLY` MVCC 스냅샷과 Core 서버 커서**:
  - `MonthlyLedgerExporter`는 스트리밍 전체를 단일 `REPEATABLE READ` + `SET TRANSACTION READ ONLY` 트랜잭션에서 수행해 시작 시점의 MVCC 스냅샷을 고정하고 비순차 커밋 누락을 0건으로 차단합니다.
  - ORM 인스턴스 생성과 Identity Map 메모리 누적을 없애기 위해 SQLAlchemy Core 테이블 컬럼만 선택하고, `conn.stream(yield_per=1000)` 서버 커서(`DECLARE`/`FETCH`)로 1,000행 단위 청크만 읽어 처리합니다.
  - **CI Run #50440235934 실측**: `settlement_ledger` 50,000행(`9.60 MiB` CSV) 익스포트가 `2.243s`, `tracemalloc` 피크 메모리 **`17.71 MiB`**(`32 MiB` 상한 이내)로 완료되었습니다.
- **장기 스냅샷의 `VACUUM` Horizon 한계와 운영 확장**:
  - `REPEATABLE READ` 트랜잭션이 Primary DB에서 수 분 이상 열려 있으면 PostgreSQL이 그 시점 이후 발생한 Dead Tuple을 `VACUUM`하지 못해 테이블 팽창(Bloat)이 진행됩니다.
  - 수백만 행 규모의 실운영 환경에서는 HTTP 타임아웃 회피와 Primary 보호를 위해 `exporter.py` 코어를 전용 비동기 워커(`202 Accepted` + 큐)로 옮기고 Read Replica에서 스트리밍하도록 분리합니다(ADR 0001/0004).

---

## 31. S3/MinIO Multipart 5MiB 제약(`EntityTooSmall`), 지연 전환 및 고아 파트 수명주기

- **5MiB 프로토콜 제약과 지연 Multipart 전환**:
  - S3/MinIO Multipart Upload 규격은 마지막 파트를 제외한 모든 업로딩 파트가 최소 **5MiB(`5,242,880`B)** 이상이어야 하며, 미만 시 병합(`complete_multipart_upload`) 단계에서 `EntityTooSmall` 오류가 발생합니다.
  - `ChunkedObjectWriter`는 `bytearray` 버퍼에 1,000행 단위 CSV 바이트를 누적합니다. 5MiB 도달 전 EOF가 오면(소량 월·0행 헤더 전용 CSV 포함) `create_multipart_upload` 오버헤드 없이 단일 `put_object`로 1 RTT 전송합니다.
  - 버퍼가 5MiB에 도달하는 순간에만 `create_multipart_upload`를 지연 시작하고 정확히 5MiB씩 `upload_part` 후 버퍼를 비워 메모리를 `O(5MiB)` 상수로 고정합니다(50,000행 실측: `9.60 MiB`, `MULTIPART 2 parts`).
- **UTF-8 무BOM CSV와 0행 정산월 불변 스냅샷**:
  - UTF-8 BOM(`\xef\xbb\xbf`)은 구형 Excel 자동 감지에 유리하나 Python `csv`·pandas·SQL `COPY` 파이프라인에서 첫 컬럼명 파싱 오류를 유발합니다. 따라서 UTF-8(무BOM) + RFC 4180(`lineterminator="\n"`)을 표준으로 채택합니다.
  - 원장 행이 0건인 정산월도 헤더 행만 포함한 CSV를 업로드해 `READY(row_count=0)`로 확정함으로써 "해당 월 거래 없음"을 불변 스냅샷으로 감사·다운로드할 수 있게 합니다.
- **미완성 고아 파트 누수와 `abort_multipart_upload` 정리**:
  - Multipart가 시작된 뒤 `complete`나 `abort` 없이 중단되면 미완성 파트가 일반 `LIST`/`GET`에는 노출되지 않은 채 스토리지 디스크와 과금을 영구 점유합니다.
  - 스트리밍·업로드 예외 발생 시 즉시 `abort_multipart_upload`(`404`/`NoSuchUpload`는 멱등 무시)를 호출하고 별도 DB 세션에서 `settlement_files(status='FAILED', error_message=...)`를 기록합니다. 실운영 버킷에는 `AbortIncompleteMultipartUpload` Lifecycle 규칙을 이중 안전망으로 병행합니다.

---

## 32. PostgreSQL 비용 기반 옵티마이저 선택도 실측(`pk Index Scan` vs `Bitmap Index Scan` vs `Seq Scan`)

- **CI Run #50440235934 `EXPLAIN (ANALYZE, BUFFERS)` 실측 결과 (`54,000`행: `2026-12` `50,000`행 + `2026-11` `4,000`행)**:
  - **고비중 구간(`2026-12`, 92.6%)**: `Index Scan`(`pk_settlement_ledger`, `1,252` blocks, `Hit=1252`, `Read=0`, `9.862ms`, `Sort` 0회).
  - **다월·다테넌트 선택도 구간(`2026-11`, 7.4%)**: `Sort -> Bitmap Heap Scan -> Bitmap Index Scan`(`idx_ledger_tenant_month_id`, **`129` blocks**, `Hit=129`, `Read=0`, **`1.899ms`**).
  - **강제 Seq Scan 대조군(`2026-11`, `enable_indexscan=off`, `enable_bitmapscan=off`)**: `Sort -> Seq Scan`(**`1,103` blocks**, `Hit=1103`, `Read=0`, **`6.079ms`**).
- **선택도별 옵티마이저 판단 근거**:
  - 테이블의 92.6%를 `id ASC`로 조회할 때는 복합 인덱스(`UUID 16B + CHAR(7) + BIGINT 8B`)보다 8바이트 `BIGINT` PK B-Tree를 순회하며 필터링하는 비용이 더 작아 옵티마이저가 `pk_settlement_ledger`를 선택합니다.
  - 반면 특정 테넌트·정산월 비중이 낮은 실운영 다월·다테넌트 분포(7.4%)에서는 `idx_ledger_tenant_month_id`가 강제 `Seq Scan` 대비 버퍼 블록 **8.55배 절감**, 실행 시간 **3.2배 단축**을 달성합니다.
- **`Bitmap Index Scan`에 `Sort`가 수반되는 이유**:
  - 일반 `Index Scan`은 B-Tree 키 순서(`id ASC`)대로 힙 페이지를 개별 왕복하므로 힙 물리 순서가 분산돼 있으면 랜덤 I/O가 증가합니다.
  - `Bitmap Index Scan`은 인덱스에서 대상 힙 페이지 번호(TID)를 비트맵으로 먼저 수집한 뒤 **물리 디스크 순서대로 순차 읽기(`Bitmap Heap Scan`)**해 랜덤 I/O를 제거합니다. 이 과정에서 인덱스 정렬 순서가 해제되므로 필터링된 소수 행(4,000행)만 메모리 내에서 고속 `Sort`합니다.

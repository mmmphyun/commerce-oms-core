# `commerce-oms-core` 핵심 아키텍처 및 CS 개념 정리

본 문서는 설계 확정 과정에서 문답으로 검증한 6개 핵심 개념의 저수준 동작 원리와 트레이드오프를 정리합니다.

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

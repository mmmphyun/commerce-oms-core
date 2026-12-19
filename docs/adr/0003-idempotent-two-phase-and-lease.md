# ADR 0003: 멱등 2-Phase 세션 분리, Lease 펜싱 및 복식 부기 정산 원장

- **상태**: 채택 (2026-12-17)
- **관련 문서**: [docs/architecture-concepts.md](../architecture-concepts.md) (3, 4, 9, 10, 15, 20-22절)

## 배경
외부 PG 결제 호출을 DB 트랜잭션 안에서 대기하면 PG 지연 시 커넥션 풀(최대 50)이 고갈되어 무관한 조회 API까지 연쇄 정지한다. 또한 타임아웃 시 성급히 `FAILED`를 기록하면 PG 내부 승인 후 재결제로 인한 이중 과금이 발생하며, 단식 부기 원장은 쿠폰 누락·부호 반전 같은 조용한 데이터 오염(Silent Data Corruption)을 검출하지 못한다.

## 결정
1. **`session_factory` 2-Phase 세션 분리**: Phase 1(`PROCESSING` Lease 선점, 재고 선할당, `PENDING` 결제 행 생성)을 커밋·반환한 뒤 PG를 호출하므로 외부 대기 중 DB 커넥션 점유는 **0개**다.

```mermaid
sequenceDiagram
    participant C as Client
    participant S as PaymentService
    participant DB as PostgreSQL
    participant PG as Payment Gateway
    C->>S: POST /charge (Idempotency-Key)
    S->>DB: Phase 1 (PROCESSING Lease, attempt_count=1, ALLOCATED)
    DB-->>S: COMMIT 및 커넥션 반환
    S->>PG: 승인 요청 (동일 Idempotency-Key)
    alt Timeout
        PG-->>S: TimeoutError (504)
        Note over S,DB: PROCESSING 유지, Lease TTL 만료 후 CAS 회수
    else Approved
        PG-->>S: Approved (pg_tx_id)
        S->>DB: Phase 2 (attempt_count 펜싱, PAID, 복식 분개, COMPLETED)
        DB-->>S: COMMIT (DEFERRABLE 대차일치 검증)
        S-->>C: 201 Created
    end
```

2. **Lease TTL + `attempt_count` 펜싱 토큰**: 타임아웃 시 `PROCESSING`을 유지한다. `locked_until <= NOW()` 만료 후 재시도 워커가 CAS로 `attempt_count + 1`을 회수하며, Phase 2 완료는 `WHERE status = 'PROCESSING' AND attempt_count = :my_attempt` 조건으로 구 워커의 뒤늦은 커밋을 차단한다.
3. **동일 주문·다른 키 경합 및 페이로드 변조 방어**: Phase 1에서 `orders` 행을 `FOR UPDATE`로 잠가 중복 `CHARGE`(`PENDING`/`SUCCEEDED`)를 `409`로 차단하고, `request_hash`(SHA-256) 불일치는 `422`로 거부한다.
4. **전액 쿠폰(0원 결제) 3중 방어 및 끝수 보정**: `gross_amount <= 0` 차단, `gross - coupon = net` DB 제약, 실결제 0원 시 PG 호출·0원 분개 행 생략을 적용한다. 부분 취소는 마지막 잔여 수량에서 Residual Adjustment로 1원 초과 환불을 차단하고 `payment_refund_items`에 영구 감사 기록한다.
5. **4계정 복식 부기 원장 및 KST 정산월**: `settlement_ledger`는 Append-only 트리거(`trg_settlement_ledger_no_mutate`)와 `DEFERRABLE INITIALLY DEFERRED` 대차일치 트리거(`SUM(DEBIT) == SUM(CREDIT)`)로 보호한다. DB 시각은 UTC(`TIMESTAMPTZ`)로 저장하고 `settlement_month`만 `ZoneInfo("Asia/Seoul")` KST 기준으로 산출한다.

## 검토한 대안
| 대안 | 배제 사유 |
| :--- | :--- |
| 단일 트랜잭션 내 외부 PG 호출 | PG 지연·장애 시 커넥션 풀 고갈로 전체 API가 연쇄 정지함 |
| 타임아웃 시 즉시 `FAILED` 전환 | PG 내부 승인이 완료된 뒤 응답만 유실된 경우 새 키 재결제로 이중 과금이 발생함 |
| 단식 부기 원장(`+25,000` 단일 행) | 쿠폰 취소 누락·부호 반전 오류를 DB 내부 등식으로 검증할 수 없음 |
| 부분 취소 시 단순 버림(`floor`) 반복 | `8,334 * 3 = 25,002원`처럼 실결제액 대비 초과 환불 오차가 누적됨 |

## 실측 근거 및 트레이드오프
- **장애 주입 검증(`tests/fault_injection/test_payment_idempotency_faults.py`)**: 동일 키 동시 20건 PG 호출 정확히 1회, `request_hash` 불일치 `422`, 타임아웃 후 Lease 만료 회수 시 이중 과금 0건, 서로 다른 키 동시 결제 차단 통과(CI Run `#50444380292`, 전체 84건 통과).
- **트레이드오프**: 2-Phase 분리로 트랜잭션 경계가 2회로 늘고, 지연 타임아웃·크래시 직후 방치된 `ALLOCATED` 주문의 재고 예약이 즉시 해제되지 않는 중간 상태가 존재한다.

## 운영 확장안
- **방치 `ALLOCATED` 주문 예약 TTL 청소 워커**: 일정 시간 결제 확정되지 않은 `ALLOCATED` 주문을 주기적으로 스캔해 원로트 재고를 복원하고 상태를 `FAILED`로 정리한다.
- **`idempotency_keys` 보존 기간 정리 배치**: 만료된 `COMPLETED`/`FAILED` 멱등키를 주기적으로 파티션 드롭·삭제해 테이블 비대화를 방지한다.
- **실 PG 웹훅 대사(Reconciliation)**: 비동기 PG 승인 통보 웹훅과 내부 `PROCESSING` 고착 건을 주기적으로 교차 대사하는 배치 잡을 추가한다.

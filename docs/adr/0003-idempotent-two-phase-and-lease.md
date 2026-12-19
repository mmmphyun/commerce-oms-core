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
        PG-->>S: TimeoutError
        Note over S,DB: PROCESSING 유지, Lease TTL 만료 후 CAS 회수
        S-->>C: 504 Gateway Timeout
    else Declined / Gateway Error
        PG-->>S: GatewayError
        S->>DB: Phase 2 (FAILED 기록, 재시도용 ALLOCATED 유지)
        S-->>C: 502 Bad Gateway
    else Approved
        PG-->>S: Approved (pg_tx_id)
        S->>DB: Phase 2 (attempt_count 펜싱, PAID, 복식 분개, COMPLETED)
        DB-->>S: COMMIT (DEFERRABLE 대차일치 검증)
        S-->>C: 201 Created
    end
```

2. **Lease TTL + `attempt_count` 펜싱 토큰**: 타임아웃 시 `PROCESSING`을 유지한다. 현재 구현은 결정론적 시각 테스트 주입을 위해 앱 UTC 시각(`datetime.now(UTC)`)과 `locked_until`을 비교해 만료 후 재시도 워커가 CAS로 `attempt_count + 1`을 회수한다. Phase 2 완료는 `WHERE status = 'PROCESSING' AND attempt_count = :my_attempt` 조건으로 구 워커의 뒤늦은 커밋을 차단한다.
3. **동일 주문·다른 키 경합 및 페이로드 변조 방어**: Phase 1에서 `orders` 행을 `FOR UPDATE`로 잠가 중복 `CHARGE`(`PENDING`/`SUCCEEDED`)를 `409`로 차단하고, `request_hash`(SHA-256) 불일치는 `422`로 거부한다.
4. **전액 쿠폰(0원 결제) 3중 방어 및 끝수 보정**: `gross_amount <= 0` 차단, `gross - coupon = net` DB 제약, 실결제 0원 시 PG 호출·0원 분개 행 생략을 적용한다. 부분 취소는 마지막 잔여 수량에서 Residual Adjustment로 1원 초과 환불을 차단하고 `payment_refund_items`에 영구 감사 기록한다.
5. **4계정 복식 부기 원장 및 KST 정산월**: `settlement_ledger`는 Append-only 트리거(`trg_settlement_ledger_no_mutate`)와 `DEFERRABLE INITIALLY DEFERRED` 대차일치 트리거(`SUM(DEBIT) == SUM(CREDIT)`)로 보호한다. DB 시각은 UTC(`TIMESTAMPTZ`)로 저장하고 `settlement_month`만 `ZoneInfo("Asia/Seoul")` KST 기준으로 산출한다.

## 검토한 대안
| 대안 | 배제 사유 |
| :--- | :--- |
| 단일 트랜잭션 내 외부 PG 호출 | PG 지연·장애 시 커넥션 풀 고갈로 전체 API가 연쇄 정지함 |
| 타임아웃 시 즉시 `FAILED` 전환 | PG 내부 승인이 완료된 뒤 응답만 유실된 경우 새 키 재결제로 이중 과금이 발생함 |
| 단식 부기 원장(`+25,000` 단일 행) | 쿠폰 취소 누락·부호 반전 오류를 DB 내부 등식으로 검증할 수 없음 |
| 부분 취소 시 단순 버림(`floor`) 반복 | 30,000원/쿠폰 5,000원/3개 분할 취소 시 `8,334 * 3 = 25,002원`처럼 실결제액 대비 초과 환불 오차가 누적됨 |

## 실측 근거 및 트레이드오프
- **장애 주입 검증(`tests/fault_injection/test_payment_idempotency_faults.py`)**: 동일 키 동시 20건 PG 호출 정확히 1회, `request_hash` 불일치 `422`, 타임아웃 후 Lease 만료 회수 시 이중 과금 0건, 서로 다른 키 동시 결제 차단 통과(CI Run `#50444380292`, 전체 84건 통과).
- **외부 PG 멱등성 전제**: 타임아웃 복구 시 이중 과금 0건은 외부 PG가 동일 `Idempotency-Key`를 멱등 처리한다는 전제 위에서 성립한다. 멱등키를 미지원하는 PG 연동 시에는 재승인 전 거래 상태 조회(Inquiry) API 선행 호출이 필수다.
- **트레이드오프 및 알려진 경계**:
  - 2-Phase 분리로 트랜잭션 경계가 2회로 늘어나며, 타임아웃·크래시 직후뿐 아니라 명시적 PG 거절(`502`/`FAILED`) 시에도 새 키 재결제 편의를 위해 `orders.status = ALLOCATED`를 유지한다. 반복 실패 요청에 의한 재고 선점 DoS를 막기 위해 운영 환경에서는 영구 거절 코드 즉시 해제 및 재시도 상한이 필요하다.
  - 구 워커(`attempt_count=1`)가 지연 후 Phase 2를 시도할 때 SQL CAS(`rowcount == 0`)로 롤백되는 펜싱 차단 경로는 코드로 구현되어 있으며, 추후 전용 지연 워커 경합 테스트로 자동화 검증 범위를 넓힌다.

## 운영 확장안
- **DB 단일 시계 기준 Lease 비교**: 다중 Pod 배포 시 서버 간 NTP Clock Skew로 인한 Lease 조기 탈취를 차단하기 위해 만료 비교를 DB 서버 단일 시계(`func.now()`)로 전환한다.
- **방치 `ALLOCATED` 주문 예약 TTL 청소 워커**: 일정 시간 결제 확정되지 않은 `ALLOCATED` 주문을 주기적으로 스캔해 원로트 재고를 복원하고 상태를 `FAILED`로 정리하며, 영구 거절 코드(정지 카드 등)는 즉시 해제한다.
- **`idempotency_keys` 보존 기간 정리 배치**: 만료된 `COMPLETED`/`FAILED` 멱등키를 주기적으로 파티션 드롭·삭제해 테이블 비대화를 방지한다.
- **실 PG 웹훅 대사(Reconciliation)**: 비동기 PG 승인 통보 웹훅과 내부 `PROCESSING` 고착 건을 주기적으로 교차 대사하는 배치 잡을 추가한다.

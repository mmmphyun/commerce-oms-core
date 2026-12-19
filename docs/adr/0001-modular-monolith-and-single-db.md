# ADR 0001: 모듈러 모놀리스 DAG 및 단일 Primary PostgreSQL

- **상태**: 채택 (2026-12-16)
- **관련 문서**: [docs/architecture-concepts.md](../architecture-concepts.md) (6, 7, 10, 14, 19, 23절)

## 배경
다채널 주문 수집, 유통기한 로트 재고(FEFO) 차감, 멱등 결제, 복식 정산 원장은 단일 결제 흐름에서 강한 일관성(Read-Your-Own-Writes)을 요구한다. 초기 단계에서 마이크로서비스로 물리 분리하면 분산 트랜잭션(Saga/Outbox)과 네트워크 장애 복구 비용이 도메인 핵심 검증보다 커진다.

## 결정
1. **4모듈 단방향 DAG**: `src/oms/modules/`를 `orders`, `inventory`, `settlements`, `payments`로 분리하고 의존 방향을 아래와 같이 고정한다.

```mermaid
flowchart LR
    payments --> orders
    payments --> inventory
    payments --> settlements
    payments --> core
    orders --> core
    inventory --> core
    settlements --> core
```

2. **정적 AST 경계 강제(`import-linter` 5계약)**:
   - `oms.core`는 도메인 모듈을 참조하지 않는다.
   - `orders`, `inventory`, `settlements`는 상호 import를 전이적으로 차단한다.
   - `payments`는 타 모듈 `models.py` 직접 import를 금지한다(`allow_indirect_imports = true`로 `service.py`·DTO 경유만 허용).
3. **교차 모듈 DB 제약 분리**: ORM 모델 간 `ForeignKeyConstraint` 선언을 생략해 메타데이터 결합(`NoReferencedTableError`)을 피하고, Alembic DDL 복합 FK로 스토리지 무결성을 강제한다.
4. **단일 Primary PostgreSQL 16 + 논리 멀티테넌시**: `X-Tenant-Id` UUID 헤더 검증, 전 테이블 `tenant_id NOT NULL`, 부모 `UNIQUE (tenant_id, id)` + 자식 복합 FK로 테넌트 교차 참조(IDOR)를 차단한다.

## 검토한 대안
| 대안 | 배제 사유 |
| :--- | :--- |
| MSA + Kafka/Saga | 네트워크 파티션·보상 트랜잭션·메시지 브로커 운영 복잡도가 단일 DB ACID 이점을 상회함 |
| 단일 앱 패키지(경계 미강제) | 시간 경과에 따라 ORM·서비스 순환 참조가 누적되어 추후 분리 비용이 급증함 |
| Read Replica 기본 도입 | 비동기 복제 지연(수 ms-수백 ms)으로 주문·재고·결제 경로에서 Stale Read 정합성 오류가 발생함 |
| PostgreSQL RLS | 커넥션 풀 공유 시 `SET LOCAL` 누락 위험과 실행 계획·디버깅 복잡도가 복합 FK 대비 높음 |

## 실측 근거 및 트레이드오프
- **이점**: 오케스트레이터 호출 대상 하위 메서드(`OrderService` 상태 전이, `InventoryService`, `LedgerService`)가 `session.flush()`까지만 수행하므로, `payments`가 Phase 1(Lease·재고 선할당·`PENDING`)과 Phase 2(결제 확정/취소·원로트 복원·복식 원장·멱등 완료) 각각의 로컬 트랜잭션 원자성을 단일 DB로 확보한다(독립 엔드포인트인 `OrderService.ingest_order`, `SettlementFileService`, `MonthlyLedgerExporter`는 자체 `commit()` 수행).
- **검증**: `uv run lint-imports` CI 계약 `5 kept, 0 broken` 유지, `test_cross_tenant_composite_fk_is_blocked`로 교차 테넌트 FK 차단 확인.
- **트레이드오프**: 모든 읽기·쓰기 부하가 단일 Primary 노드에 집중되며, 대용량 정산 배치 쿼리는 OLTP 트래픽과 DB CPU·Shared Buffers를 공유한다.

## 운영 확장안
- **정산 배치용 Read Replica 분리**: 복제 지연을 허용할 수 있는 월별 정산 CSV 익스포트와 집계 조회 경로만 읽기 전용 Replica로 라우팅한다.
- **DB 최소 권한 강화**: 프로덕션 DB 앱 계정에 `REVOKE TRUNCATE ON settlement_ledger FROM app_user;`를 적용해 행 트리거를 우회하는 `TRUNCATE` 권한을 회수한다.
- **모듈 물리 분리 기준**: 특정 모듈의 배포 주기·트래픽 프로파일이 독립 스케일링을 요구할 때, 이미 분리된 `service.py`·DTO 경계와 DDL을 기준으로 서비스 추출을 검토한다.

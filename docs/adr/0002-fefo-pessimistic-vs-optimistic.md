# ADR 0002: FEFO 로트 동시성 전략(비관적 락 vs 낙관적 락)

- **상태**: 채택 (2026-12-17, 벤치마크 검증 2026-12-18)
- **관련 문서**: [docs/architecture-concepts.md](../architecture-concepts.md) (1, 2, 8, 11, 16-18, 24-26절)

## 배경
동일 SKU(`SKU-ITEM-A`)의 유통기한 최임박 로트에 동시 주문 100건이 집중되면 초과 판매(Overselling), 1:N 분할 차감 중 이중 할당, 교차 SKU 락 순서 불일치로 인한 데드락(`40P01`)이 발생한다.

## 결정
1. **기본 동시성 전략**: `PessimisticStrategy`(`SELECT ... FOR UPDATE`)를 기본값으로 채택하고, `OptimisticStrategy`(`version` CAS + `SAVEPOINT` + Full Jitter)는 비교 실험·저경합 확장 전략으로 유지한다.
2. **1:1 부모 헤더 DDL 이중 할당 차단**: 1:N 분할 할당 테이블(`inventory_allocations`)만으로는 품목 단위 중복 차감을 막을 수 없으므로, `inventory_allocation_headers`에 `UNIQUE (tenant_id, order_item_id)`를 강제한다.
3. **2계층 전역 락 순서 고정**: Level 1(`inventory_allocation_headers`: `order_item_id ASC`) -> Level 2(`inventory_lots`: `sku ASC`, `expires_at ASC, id ASC`). 출고 전 주문 부분 취소(할당 해제) 복원 배분만 `expires_at DESC, lot_id DESC`로 계획하되, 실제 DB 락 획득·갱신은 항상 정순(`ASC`)으로 실행한다.
4. **FEFO 부분 인덱스**: `idx_inventory_lots_fefo ON (tenant_id, sku, expires_at ASC, id ASC) WHERE available_qty > 0`으로 소진 로트를 B-Tree에서 제외한다.

## 검토한 대안
| 대안 | 배제 사유 |
| :--- | :--- |
| 낙관적 락(`version` CAS) 기본 채택 | Hot-Lot 동시 100건에서 재고가 충분한데도 `409` 허위 실패 47건·재시도 572회가 발생해 TPS가 비관적 락의 32%로 하락함 |
| `pg_advisory_xact_lock` 단독 사용 | 애플리케이션 호출 규약에 의존해 락 누락 경로에서 이중 할당을 스토리지 계층이 차단하지 못함 |
| 단일 로트 차감 | 최임박 로트 잔량 < 주문 수량일 때 총재고가 충분해도 실패하거나 FEFO 순서를 건너뛰게 됨 |

## 실측 근거 및 트레이드오프 (CI Run #50207988831, PostgreSQL 16 루프백)
| 시나리오 | 전략 | OK/Total | 409 | 422 | Retries | p99 (ms) | TPS |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| Hot-Lot 충분 (100/100) | `PESSIMISTIC` | 100/100 | 0 | 0 | 0 | 886.04 | 107.1 |
| Hot-Lot 충분 (100/100) | `OPTIMISTIC` | 53/100 | 47 | 0 | 572 | 2822.50 | 34.3 |
| 선착순 품절 (50/100) | `PESSIMISTIC` | 50/100 | 0 | 50 | 0 | 758.86 | 126.1 |
| 선착순 품절 (50/100) | `OPTIMISTIC` | 50/100 | 36 | 14 | 498 | 1896.71 | 51.6 |
| 다중 SKU 분산 (10x3) | `PESSIMISTIC` | 100/100 | 0 | 0 | 0 | 694.81 | 132.6 |
| 다중 SKU 분산 (10x3) | `OPTIMISTIC` | 100/100 | 0 | 0 | 265 | 1261.10 | 75.9 |

- **부분 인덱스(`EXPLAIN (ANALYZE, BUFFERS)`, 소진 5,000행 + 가용 20행)**: `Partial Index`(`LockRows -> Index Scan`, `22 blocks`, `0.064ms`) vs `Forced Seq Scan`(`LockRows -> Sort -> Seq Scan`, `87 blocks`, `0.304ms`).
- **커넥션 풀 상한 역전(동시 100건 `PESSIMISTIC`)**: `Pool(10+10=20)` `p99=514.67ms, TPS=185.2` > `Pool(20+30=50)` `p99=877.76ms, TPS=109.6` > `Pool(40+40=80)` `p99=1237.19ms, TPS=79.2`. 단, 이는 단일 VM·단독 재고 부하 기준이므로 `config.py` 기본값(`20+30=50`)은 즉시 하향하지 않고, 물리 분리 RDS와 혼합 트래픽 환경에서 PgBouncer·DB vCPU 비례 튜닝 기준으로 활용한다.
- **`SAVEPOINT` vs 외부 롤백 재시도**: 무충돌 순차 50건 오버헤드 `+1.026ms/req`(`5.182ms` vs `4.156ms`); 고경합 동시 100건(`Pool=20`) `SAVEPOINT-Retry` `92/100 (TPS=76.0)` > `OuterRollback-Retry` `67/100 (TPS=48.6)`. 단, 이 우세는 헤더 재삽입 비용 절감과 단독 부하 자연 스로틀링이 결합된 결과이며, 운영 중첩 서브트랜잭션 과다 시 `pg_subtrans` SLRU 경합과 혼합 트래픽 Head-of-Line Blocking을 주의해야 한다.

### 벤치마크 타당성 한계 5가지 (미실측 운영 가설)
1. **네트워크 RTT(루프백 약 0.1ms vs VPC 1-3ms)**: `asyncio.sleep()`은 DB 백엔드가 행 락을 쥔 채 `ClientRead`로 대기하는 왕복 지연을 재현하지 못함(`tc netem`/Toxiproxy 필요).
2. **Cold Disk I/O**: CI `EXPLAIN`의 `Read Blocks`는 `0`(Warm Cache 100%)이었으며, 디스크 스필 시 부분 인덱스 격차는 더 확대될 가설이 성립함.
3. **혼합 트래픽 커넥션 풀 공유**: 단독 재고 부하에서는 `SAVEPOINT`의 커넥션 점유가 자연 스로틀링으로 작용했으나, 조회·결제가 풀을 공유하면 Head-of-Line Blocking으로 전환됨.
4. **단일 VM CPU 경합 vs 물리 분리 멀티 Pod**: 앱과 DB가 동일 VM을 공유했으므로 고코어 RDS 분리 환경에서는 최적 풀 상한과 절대 TPS가 달라짐.
5. **MVCC Dead Tuple·Autovacuum**: `TRUNCATE` 직후 클린 테이블 측정치이므로 장기 Hot-Row 갱신 시 `autovacuum` 비용을 스테이징 부하로 별도 검증해야 함.

## 운영 확장안
- **방치 `ALLOCATED` 주문 예약 TTL 만료 청소 워커**: Phase 1 재고 선할당 후 장애·타임아웃으로 방치된 예약을 만료 시각 기준 자동 해제하는 워커를 도입한다.
- **앞단 완충 vs DB 단독 동시성 비교 실험**: 초고경합 선착순 트래픽에서 Redis/메시지큐 앞단 직렬화 구조와 PostgreSQL 단독 동시성 제어 간 지연·일관성·운영 비용을 스테이징 환경에서 비교 검증한다.

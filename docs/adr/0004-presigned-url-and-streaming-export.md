# ADR 0004: S3(MinIO) Presigned URL 오프로딩 및 `O(chunk)` 스트리밍 익스포터

- **상태**: 채택 (2026-12-19)
- **관련 문서**: [docs/architecture-concepts.md](../architecture-concepts.md) (5, 27-32절)

## 배경
외부 정산 CSV(최대 50MiB) 업로드·다운로드를 FastAPI 메모리에 통과시키면 동시 요청 시 RAM 점유가 급증하고, 동기 `boto3` 호출은 단일 `asyncio` 이벤트 루프를 정지시킨다. 월별 원장 익스포트 역시 ORM 전체 로드 시 OOM 위험이 있으며, S3/MinIO Multipart는 마지막 파트 외 최소 **5MiB** 제약(`EntityTooSmall`)과 PostgreSQL `IDENTITY` 비순차 커밋 누락 문제를 동반한다.

## 결정
1. **Control/Data Plane 분리 및 이중 엔드포인트**:
   - Control Plane(메타데이터·URL 발급·`HEAD` 검증)은 FastAPI가, Data Plane(대용량 CSV 전송)은 클라이언트와 MinIO가 직접 수행해 FastAPI 통과량을 **0바이트**로 유지한다.
   - 내부 통신(`MINIO_INTERNAL_ENDPOINT`)과 Presigned 서명(`MINIO_PUBLIC_ENDPOINT`)을 분리해 SigV4 `Host` 헤더 불일치(`403`)를 차단하고, `addressing_style="path"` 및 `request/response_checksum_calculation/validation="when_required"`를 고정한다.
2. **엣지 보안 경계 및 `complete` 상태 머신**:
   - 서버 생성 불투명 Object Key(`tenants/{tenant_id}/settlements/{month}/uploads/{file_id}.csv`)로 Path Traversal을 차단한다.
   - SigV4 대칭키 `HMAC-SHA256` 서명에 `Content-Length`(1B-50MiB)와 `Content-Type`(`text/csv`)을 바인딩하고, Presigned GET에 `ResponseContentDisposition=attachment`를 강제해 인라인 XSS를 차단한다.
   - `complete_upload`는 DB 세션을 닫은 채 `head_object`를 수행하며, 미업로드(`404`)는 `PENDING` 유지+`409`, 메타 불일치는 `FAILED`+`422`, `READY` 재호출은 멱등 `200`을 반환한다.
3. **공식 동기 `boto3` + `run_in_threadpool` 및 Lazy 버킷 초기화**:
   - 모든 동기 `boto3` 호출을 `run_in_threadpool`(AnyIO 기본 40 OS 워커 스레드)로 격리하고 `connect_timeout=5s`, `read_timeout=10s`, `retries={"max_attempts": 1}`(자동 재시도 0회, 총 1회 시도)을 강제해 스레드 풀 고갈을 차단한다.
   - 버킷 생성은 `lifespan`이 아닌 `asyncio.Lock` DCL Lazy 초기화로 처리해 MinIO 장애가 `/health`·주문·결제 기동을 연쇄 중단시키지 않게 한다.
4. **월별 원장 `O(chunk)` 스트리밍 및 5MiB 지연 Multipart**:
   - 단일 `REPEATABLE READ READ ONLY` MVCC 스냅샷에서 SQLAlchemy Core `conn.stream(yield_per=1000)`으로 스트리밍해 `IDENTITY` 비순차 커밋 누락을 차단한다.
   - `ChunkedObjectWriter`가 5MiB 버퍼를 유지하며 미만 시 단일 `put_object` 폴백, 5MiB 도달 시 지연 Multipart 전환, 예외 시 `abort_multipart_upload`(`404`/`NoSuchUpload` 멱등 무시) + 별도 세션 `FAILED` 기록을 수행한다.
   - CSV는 UTF-8(무BOM) + RFC 4180 이스케이프 규칙 + Unix LF(`\n`) 개행으로 직렬화하고, 0행 정산월은 헤더 전용 `READY(row_count=0)` 불변 스냅샷으로 보존한다.

## 검토한 대안
| 대안 | 배제 사유 |
| :--- | :--- |
| FastAPI 프록시 업로드/전체 행 로드 | 동시 요청 시 RAM·대역폭 병목 및 OOM 발생 |
| 제3자 `aioboto3`/`aiobotocore` | `botocore` 버전 핀 충돌 및 최신 SigV4·체크섬 정책 반영 지연 위험 |
| `BackgroundTasks`(`202 Accepted`) | 동일 웹 프로세스 메모리에 의존해 배포·크래시 시 `PENDING` 유실 및 재시도 불가 |
| Keyset Pagination 청크별 세션 분리 | PostgreSQL `IDENTITY` 비순차 커밋 시 늦게 커밋된 분개 행을 누락해 `차변 != 대변` 발생 |
| DB 엔진 직접 덤프(`aws_s3`) | AWS RDS 종속, 로컬 Docker 이식 불가, DB CPU·네트워크 직접 점유 |

## 실측 근거 및 트레이드오프
- **이벤트 루프 비블로킹 회귀(`test_storage_nonblocking.py`, CI Run `#50444380292`)**: 동기 `boto3` 1초 블로킹(`head_object`, `head_bucket`) 중 5회 연속 `GET /health` 응답이 모두 `< 50ms`로 통과했다.
- **50,000행 스트리밍·`tracemalloc` (CI Run `#50440235934`)**: CSV `9.60 MiB`, `MULTIPART` (`2 parts`), 소요 `2.243s`, 피크 메모리 **`17.71 MiB`** (`32.0 MiB` 상한 이내), 다운로드 후 50,000행 및 차변=대변 `250,000,000` 완전 일치. 피크가 버퍼(5MiB)의 약 3배인 이유는 `bytearray`(5MiB) + 슬라이스 복사 `bytes`(5MiB) + `boto3`/`urllib3` 전송 페이로드 + 1,000행 청크가 일시 공존하기 때문이며, `tracemalloc`은 OS RSS가 아닌 Python 힙 할당량만 계측한다.
- **선택도별 `EXPLAIN (ANALYZE, BUFFERS)` (`54,000`행, CI Run `#50440235934`)**:
  - `2026-12` (92.6%): `Index Scan` (`pk_settlement_ledger`), `1,252` blocks (`Hit=1252, Read=0`), `9.862ms`.
  - `2026-11` (7.4%): `Sort -> Bitmap Heap Scan -> Bitmap Index Scan` (`idx_ledger_tenant_month_id`), `129` blocks (`Hit=129, Read=0`), `1.899ms`.
  - `2026-11` 강제 `Seq Scan`: `Sort -> Seq Scan`, `1,103` blocks (`Hit=1103, Read=0`), `6.079ms` (복합 인덱스가 버퍼 **8.55배 절감**, 시간 **3.2배 단축**; 공용 CI VM 특성상 절대 ms는 실행마다 변동하며 결정론적 블록 수와 피크 메모리가 핵심 기준).
- **트레이드오프**: `run_in_threadpool`은 워커 스레드 상한(40개)이 있는 제한적 비동기 어댑팅이며, 0바이트 오프로딩 특성상 파일 본문 내용 검증을 FastAPI가 직접 수행하지 못한다.

## 운영 확장안
- **외부 업로드 보안 심화**: 2-Bucket Quarantine 비동기 스캔(매직 바이트·악성코드·CSV 수식 인젝션 `=`, `+`, `-`, `@` 방어), S3 Lifecycle 고아 객체·`AbortIncompleteMultipartUpload` 자동 만료, `PENDING` 쿼터·API Rate Limit, `If-None-Match: *` 조건부 쓰기를 적용한다.
- **대용량 배치 비동기 전환**: 수백만 행 익스포트에서 장기 `REPEATABLE READ` 트랜잭션이 Primary `VACUUM` Horizon을 묶어 Dead Tuple Bloat를 유발하지 않도록, `MonthlyLedgerExporter` 코어를 전용 큐 워커(`202 Accepted`)와 Read Replica로 분리한다.

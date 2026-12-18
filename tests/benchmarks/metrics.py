import math
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine


@dataclass(frozen=True, slots=True)
class BenchmarkRow:
    """동시성 부하 벤치마크 1개 시나리오 실측 요약 행."""

    scenario: str
    strategy: str
    total_requests: int
    succeeded: int
    conflict_409: int
    insufficient_422: int
    remaining_qty: int
    total_retries: int
    peak_pool_checked_out: int
    p50_ms: float
    p95_ms: float
    p99_ms: float
    elapsed_seconds: float
    tps: float


@dataclass(frozen=True, slots=True)
class ExplainSummary:
    """PostgreSQL EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) 요약 결과."""

    node_types: tuple[str, ...]
    index_names: tuple[str, ...]
    shared_hit_blocks: int
    shared_read_blocks: int
    execution_time_ms: float

    @property
    def total_blocks(self) -> int:
        return self.shared_hit_blocks + self.shared_read_blocks


def percentile_ms(samples_ms: Sequence[float], pct: float) -> float:
    """선형 보간 방식으로 지연 샘플(ms)의 백분위수를 계산한다."""
    if not 0.0 <= pct <= 100.0:
        raise ValueError("pct must be between 0.0 and 100.0")
    if not samples_ms:
        return 0.0
    ordered = sorted(samples_ms)
    if len(ordered) == 1:
        return float(ordered[0])

    rank = (pct / 100.0) * (len(ordered) - 1)
    low = int(math.floor(rank))
    high = int(math.ceil(rank))
    weight = rank - low
    return float(ordered[low] + (ordered[high] - ordered[low]) * weight)


def format_markdown_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
) -> str:
    """실측 결과를 Markdown 표 문자열로 포매팅한다."""
    header_line = "| " + " | ".join(headers) + " |"
    sep_line = "| " + " | ".join("---" for _ in headers) + " |"
    body_lines = ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join([header_line, sep_line, *body_lines])


def extract_explain_summary(plan_json: Sequence[dict[str, Any]]) -> ExplainSummary:
    """EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) 출력에서 노드·인덱스·버퍼 블록을 추출한다.

    Constraints:
    - PostgreSQL EXPLAIN JSON의 루트 Plan 버퍼 수치는 하위 노드를 이미 합산한 누적값이므로
      버퍼 블록은 루트 Plan에서만 읽고, 노드 유형·인덱스 이름만 재귀 수집한다.
    """
    if not plan_json:
        raise ValueError("EXPLAIN output is empty")

    root_wrapper = plan_json[0]
    root_plan: dict[str, Any] = root_wrapper["Plan"]
    node_types: list[str] = []
    index_names: list[str] = []

    def _walk(node: dict[str, Any]) -> None:
        node_type = node.get("Node Type")
        if isinstance(node_type, str):
            node_types.append(node_type)
        index_name = node.get("Index Name")
        if isinstance(index_name, str) and index_name not in index_names:
            index_names.append(index_name)
        for child in node.get("Plans", ()):
            _walk(child)

    _walk(root_plan)

    return ExplainSummary(
        node_types=tuple(node_types),
        index_names=tuple(index_names),
        shared_hit_blocks=int(root_plan.get("Shared Hit Blocks", 0)),
        shared_read_blocks=int(root_plan.get("Shared Read Blocks", 0)),
        execution_time_ms=float(root_wrapper.get("Execution Time", 0.0)),
    )


class PoolOccupancyTracker:
    """SQLAlchemy 커넥션 풀의 동시 체크아웃 피크 점유 수를 추적하는 컨텍스트 매니저."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._sync_engine = engine.sync_engine
        self._lock = threading.Lock()
        self.current_checked_out = 0
        self.peak_checked_out = 0
        self.total_checkouts = 0
        self._attached = False

    def _on_checkout(self, _dbapi_conn: Any, _conn_record: Any, _conn_proxy: Any) -> None:
        with self._lock:
            self.current_checked_out += 1
            self.total_checkouts += 1
            if self.current_checked_out > self.peak_checked_out:
                self.peak_checked_out = self.current_checked_out

    def _on_checkin(self, _dbapi_conn: Any, _conn_record: Any) -> None:
        with self._lock:
            if self.current_checked_out > 0:
                self.current_checked_out -= 1

    def attach(self) -> None:
        if not self._attached:
            event.listen(self._sync_engine, "checkout", self._on_checkout)
            event.listen(self._sync_engine, "checkin", self._on_checkin)
            self._attached = True

    def detach(self) -> None:
        if self._attached:
            event.remove(self._sync_engine, "checkout", self._on_checkout)
            event.remove(self._sync_engine, "checkin", self._on_checkin)
            self._attached = False

    def __enter__(self) -> "PoolOccupancyTracker":
        self.attach()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.detach()

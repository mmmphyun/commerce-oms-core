import pytest
from tests.benchmarks.metrics import (
    extract_explain_summary,
    format_markdown_table,
    percentile_ms,
)


def test_percentile_ms_linear_interpolation_and_boundaries() -> None:
    assert percentile_ms([], 50) == 0.0
    assert percentile_ms([12.5], 99) == 12.5

    samples = [10.0, 20.0, 30.0, 40.0, 50.0]
    assert percentile_ms(samples, 0) == 10.0
    assert percentile_ms(samples, 50) == 30.0
    assert percentile_ms(samples, 95) == pytest.approx(48.0)
    assert percentile_ms(samples, 99) == pytest.approx(49.6)


def test_format_markdown_table_renders_valid_gfm() -> None:
    table = format_markdown_table(
        ["Scenario", "TPS"],
        [["Hot-Lot", "412.5"], ["Distributed", "980.1"]],
    )
    assert table == "\n".join(
        [
            "| Scenario | TPS |",
            "| --- | --- |",
            "| Hot-Lot | 412.5 |",
            "| Distributed | 980.1 |",
        ]
    )


def test_extract_explain_summary_uses_root_buffers_and_collects_nested_indexes() -> None:
    sample_plan = [
        {
            "Plan": {
                "Node Type": "LockRows",
                "Shared Hit Blocks": 7,
                "Shared Read Blocks": 1,
                "Plans": [
                    {
                        "Node Type": "Index Scan",
                        "Index Name": "idx_inventory_lots_fefo",
                        "Shared Hit Blocks": 7,
                        "Shared Read Blocks": 1,
                    }
                ],
            },
            "Execution Time": 0.412,
        }
    ]

    summary = extract_explain_summary(sample_plan)
    assert summary.node_types == ("LockRows", "Index Scan")
    assert summary.index_names == ("idx_inventory_lots_fefo",)
    assert summary.shared_hit_blocks == 7
    assert summary.shared_read_blocks == 1
    assert summary.total_blocks == 8
    assert summary.execution_time_ms == pytest.approx(0.412)

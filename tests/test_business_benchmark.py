from decimal import Decimal

from eval.business_benchmark import (
    FROZEN_SHA256,
    dataset_fingerprint,
    grade_behavior,
    signature,
)
from eval.business_cases import Case, cases


def test_dataset_is_stratified_and_frozen():
    items = cases()
    assert dataset_fingerprint(items) == FROZEN_SHA256
    assert len({item.id for item in items}) == len({item.question for item in items}) == 200
    assert sum(bool(item.gold) for item in items) == 160
    for expected in ("clarification", "unanswerable", "should_refuse", "approval"):
        assert sum(item.expected == expected for item in items) == 10


def test_result_comparison_preserves_order_columns_duplicates_and_nulls():
    rows = [[1, Decimal("99.50")], [2, None]]
    assert signature(rows, False) == signature([[2.0, None], [1.0, 99.5]], False)
    assert signature(rows, True) != signature(list(reversed(rows)), True)
    assert signature(rows, False) != signature([[99.5, 1], [None, 2]], False)
    assert signature(rows, False) != signature(rows + [rows[0]], False)
    assert signature(rows, False) != signature([[1, 99.5], [2, "NULL"]], False)


def test_database_error_is_not_a_refusal():
    case = Case("unanswerable-1", "交互", "仓库发货用时", expected="unanswerable")
    assert not grade_behavior(case, [{"event": "error", "message": "Database unavailable"}])
    refusal = {"event": "result", "refusal": "没有仓库字段", "rows": None, "sql": None}
    assert grade_behavior(case, [
        {"event": "node_done", "detail": {"refused": "unanswerable"}}, refusal,
    ])

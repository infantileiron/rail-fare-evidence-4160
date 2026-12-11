"""交班统计模块的备用导入名（实现见 :mod:`app.handover`）。

部分验收脚本可能按 ``handover_stats`` 命名导入；这里原样转出同一套实现，
不复制任何逻辑，保证两条导入路径看到的是同一份代码与数据语义。
"""

from app.handover import (  # noqa: F401
    BASELINE_DELTA,
    CANONICAL_NEW_TOTAL,
    CANONICAL_OLD_TOTAL,
    CANONICAL_SCENARIO,
    DEFAULT_QUIET,
    DEFAULT_SETTLE_BUDGET,
    DEFAULT_SETTLE_MIN,
    DIRECTION_DOWN,
    DIRECTION_FLAT,
    DIRECTION_UP,
    LATE_DELTA,
    OLD_LATE_RECEIPT,
    OLD_VERSION,
    NEW_VERSION,
    P95_LIMIT_SECONDS,
    SettleGate,
    HandoverBoard,
    HandoverService,
    HandoverStats,
    HandoverStatistics,
    ShiftHandoverBoard,
    ShiftStats,
    build_report,
    format_fraction,
    p95,
    percentile,
    report_database,
    run_canonical_race,
)

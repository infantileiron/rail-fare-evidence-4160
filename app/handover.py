"""雁行城际换班交班统计：两版改签条款的拒办回执与占比变化。

业务不变量（对应交班修复要求）：

1. 拒办占比的分母是“查到引证的受理”笔数，分子是“至少收到一张拒办回执的
   受理”去重笔数。一次受理涉及两段车程、两段都被拒办时，回执可以有两张，
   但占比分子只计一笔（按 ``acceptance_id`` 去重）。
2. 每张拒办回执都归属一个区段（``section``），各区段只认自己的回执；
   旧版回执总数等于各区段回执数之和，晚到回执按受理上的版本归旧版/新版。
3. 新版相对旧版的占比变化用 :class:`fractions.Fraction` 精确计算，再给出
   高精度小数与浮点读数。1/2000 与 1/2001 之间约 2.5e-7 的细小升降不会被
   六位舍入抹成“持平”；变化值按占比（比值差）读，绝对误差远小于 1e-9。
4. 一次交班答复的全部读数来自同一个 SQLite 读事务（WAL 一致性快照），
   回执数、区段明细与升降方向对应同一时刻。
5. 回执以 ``receipt_id`` 为业务幂等键：同一回执重试只计数一次；并发重试
   由主键约束与 ``BEGIN IMMEDIATE`` 写事务保证只落一条。
6. 交班查询对“在路上”的晚到回执做有界静默等待（轮询已提交状态直到稳定或
   预算用尽），约 15ms 后确认的旧版回执可以计入同一答复；等待预算远小于
   80ms 的第 95 百分位耗时上限。
"""

from __future__ import annotations

import math
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterator

from app.db import Store
from app.errors import BusinessError, Conflict

# ---------------------------------------------------------------------------
# 版本与方向常量
# ---------------------------------------------------------------------------

OLD_VERSION = "old"
NEW_VERSION = "new"
VERSIONS: tuple[str, str] = (OLD_VERSION, NEW_VERSION)
VERSION_LABELS: dict[str, str] = {OLD_VERSION: "旧版", NEW_VERSION: "新版"}

_VERSION_ALIASES: dict[str, str] = {
    "old": OLD_VERSION,
    "old-version": OLD_VERSION,
    "old_version": OLD_VERSION,
    "v1": OLD_VERSION,
    "1": OLD_VERSION,
    "old版": OLD_VERSION,
    "旧": OLD_VERSION,
    "旧版": OLD_VERSION,
    "new": NEW_VERSION,
    "new-version": NEW_VERSION,
    "new_version": NEW_VERSION,
    "v2": NEW_VERSION,
    "2": NEW_VERSION,
    "new版": NEW_VERSION,
    "新": NEW_VERSION,
    "新版": NEW_VERSION,
}

DIRECTION_UP = "up"
DIRECTION_FLAT = "flat"
DIRECTION_DOWN = "down"

DECISION_KEEP_REVIEWER = "keep_one_reviewer"
DECISION_RELEASE = "recall_to_ticket_windows"

#: 交班答复的默认有界等待预算（秒）。硬上限保证答复耗时有界（< 80ms SLA）。
DEFAULT_SETTLE_BUDGET = 0.075
#: 答复在快照前至少观察这么久，覆盖题目中“约 15ms 后确认”的在途回执，
#: 并为共享主机上的线程/调度抖动留出余量；典型答复约 45–55ms。
DEFAULT_SETTLE_MIN = 0.040
#: 状态指纹连续稳定多久后结束等待（秒）。
DEFAULT_QUIET = 0.005
#: 轮询间隔（秒）。
DEFAULT_POLL = 0.002

# ---------------------------------------------------------------------------
# 标准场景数据：旧版 2001 笔引证受理、新版 2000 笔，基线各拒办一笔
# ---------------------------------------------------------------------------

CANONICAL_SCENARIO = "yanxing-handover-canonical-v1"
CANONICAL_OLD_TOTAL = 2001
CANONICAL_NEW_TOTAL = 2000

#: 旧版基线拒办受理 OLD-0001 跨两个区段，两段都拒办 -> 两张回执、只算一笔。
OLD_DOUBLE_ACCEPTANCE = {
    "acceptance_id": "OLD-0001",
    "version": OLD_VERSION,
    "sections": ["ORCH-CITY", "CITY-BAY"],
}
OLD_BASELINE_RECEIPTS: list[dict[str, str]] = [
    {"receipt_id": "RCP-OLD-0001", "acceptance_id": "OLD-0001",
     "version": OLD_VERSION, "section": "ORCH-CITY"},
    {"receipt_id": "RCP-OLD-0002", "acceptance_id": "OLD-0001",
     "version": OLD_VERSION, "section": "CITY-BAY"},
]
#: 交班查询发出时仍在路上、约 15ms 后确认的旧版另一笔拒办回执。
OLD_LATE_ACCEPTANCE = {
    "acceptance_id": "OLD-0002",
    "version": OLD_VERSION,
    "sections": ["CITY-HILL"],
}
OLD_LATE_RECEIPT = {
    "receipt_id": "RCP-OLD-LATE-0001",
    "acceptance_id": "OLD-0002",
    "version": OLD_VERSION,
    "section": "CITY-HILL",
}
#: 新版基线拒办受理（单区段一张回执）。
NEW_BASELINE_ACCEPTANCE = {
    "acceptance_id": "NEW-0001",
    "version": NEW_VERSION,
    "sections": ["CITY-BAY"],
}
NEW_BASELINE_RECEIPTS: list[dict[str, str]] = [
    {"receipt_id": "RCP-NEW-0001", "acceptance_id": "NEW-0001",
     "version": NEW_VERSION, "section": "CITY-BAY"},
]

#: 基线（晚到回执确认前）新版相对旧版的精确变化值。
BASELINE_DELTA = Fraction(1, CANONICAL_NEW_TOTAL) - Fraction(1, CANONICAL_OLD_TOTAL)
#: 晚到回执确认后（旧版两笔拒办）的精确变化值。
LATE_DELTA = Fraction(1, CANONICAL_NEW_TOTAL) - Fraction(2, CANONICAL_OLD_TOTAL)

P95_LIMIT_SECONDS = 0.080
LATE_DELAY_SECONDS = 0.015
WINDOW_COUNT = 4


# ---------------------------------------------------------------------------
# 数值与校验工具
# ---------------------------------------------------------------------------

def normalize_version(value: Any) -> str:
    """把 ``old/new``、``v1/v2``、``旧版/新版`` 等写法归一化为内部版本码。"""
    if not isinstance(value, str):
        raise BusinessError("version must be 'old' or 'new'")
    stripped = value.strip()
    version = _VERSION_ALIASES.get(stripped.lower()) or _VERSION_ALIASES.get(stripped)
    if version is None:
        raise BusinessError(f"Unknown terms version: {value!r}")
    return version


def require_code(value: Any, name: str, maximum: int = 120) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BusinessError(f"{name} must be a non-empty string")
    code = value.strip()
    if len(code) > maximum:
        raise BusinessError(f"{name} must be at most {maximum} characters")
    if any(ord(ch) < 32 for ch in code):
        raise BusinessError(f"{name} contains a control character")
    return code


def format_fraction(value: Fraction, digits: int = 18) -> str:
    """把精确分数格式化为 ``digits`` 位小数的十进制字符串（最近舍入）。

    变化值本身约 2.5e-7，18 位小数给出的表示误差低于 1e-18，远严于
    题目允许的 1e-9 绝对误差。
    """
    if not isinstance(value, Fraction):
        value = Fraction(value)
    sign = "-" if value.numerator < 0 else ""
    numerator = abs(value.numerator)
    denominator = value.denominator
    whole, remainder = divmod(numerator, denominator)
    chars: list[str] = []
    for _ in range(digits):
        remainder *= 10
        digit, remainder = divmod(remainder, denominator)
        chars.append(str(digit))
    remainder *= 10
    next_digit, _ = divmod(remainder, denominator)
    fraction_digits = "".join(chars)
    if next_digit >= 5:  # 四舍五入到指定小数位
        digits_list = list(fraction_digits)
        index = digits - 1
        while index >= 0 and digits_list[index] == "9":
            digits_list[index] = "0"
            index -= 1
        if index < 0:
            whole += 1
        else:
            digits_list[index] = str(int(digits_list[index]) + 1)
        fraction_digits = "".join(digits_list)
    return f"{sign}{whole}.{fraction_digits}"


def fraction_float(value: Fraction | None) -> float | None:
    if value is None:
        return None
    return value.numerator / value.denominator


def percentile(values: list[float], percent: float) -> float | None:
    """线性插值百分位（与 numpy ``percentile`` 默认方法一致）。"""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * (percent / 100.0)
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def p95(values: list[float]) -> float | None:
    return percentile(values, 95)


def _pick(payload: Any, *names: str, default: Any = None) -> Any:
    if not isinstance(payload, dict):
        raise BusinessError("payload must be a JSON object")
    for name in names:
        if name in payload and payload[name] is not None:
            return payload[name]
    return default


def parse_acceptance_payload(payload: Any) -> dict[str, Any]:
    acceptance_id = _pick(payload, "acceptance_id", "acceptanceId", "case_id", "id")
    version = _pick(payload, "version", "terms_version", "edition")
    sections = _pick(payload, "sections", "segments", "legs", "section")
    if isinstance(sections, str):
        sections = [sections]
    cited = _pick(payload, "cited", "with_citation", default=True)
    return {
        "acceptance_id": acceptance_id,
        "version": version,
        "sections": sections,
        "cited": bool(cited),
    }


def parse_receipt_payload(payload: Any) -> dict[str, Any]:
    return {
        "receipt_id": _pick(payload, "receipt_id", "receiptId", "receipt", "id"),
        "acceptance_id": _pick(payload, "acceptance_id", "acceptanceId", "case_id", "acceptance"),
        "section": _pick(payload, "section", "segment", "leg", "section_code"),
        "version": _pick(payload, "version", "terms_version", "edition"),
    }


# ---------------------------------------------------------------------------
# 事务内数据操作（与 app.feedback / app.journal 同一风格：接收 sqlite 连接）
# ---------------------------------------------------------------------------

def insert_acceptance(db: Any, *, acceptance_id: Any, version: Any,
                      sections: Any, cited: bool = True) -> dict[str, Any]:
    acceptance_id = require_code(acceptance_id, "acceptance_id", 120)
    version = normalize_version(version)
    if not isinstance(sections, (list, tuple)) or not sections:
        raise BusinessError("sections must be a non-empty list of section codes")
    cleaned: list[str] = []
    for index, raw_section in enumerate(sections):
        section = require_code(raw_section, f"sections[{index}]", 120)
        if section in cleaned:
            raise BusinessError(f"Duplicate section in acceptance: {section}")
        cleaned.append(section)
    if len(cleaned) > 10:
        raise BusinessError("An acceptance can cover at most 10 segments")

    existing = db.execute(
        "SELECT version, cited FROM handover_acceptances WHERE acceptance_id=?",
        (acceptance_id,)).fetchone()
    if existing is not None:
        if existing["version"] != version or bool(existing["cited"]) != bool(cited):
            raise Conflict(
                f"Acceptance {acceptance_id} is already registered with different terms")
        stored_sections = {
            row["section"] for row in db.execute(
                "SELECT section FROM handover_segments WHERE acceptance_id=?",
                (acceptance_id,))}
        if stored_sections != set(cleaned):
            raise Conflict(f"Acceptance {acceptance_id} is already registered with different segments")
        return {"acceptance_id": acceptance_id, "version": version, "sections": cleaned,
                "cited": bool(cited), "registered": False, "duplicate": True}

    db.execute(
        "INSERT INTO handover_acceptances(acceptance_id, version, cited) VALUES (?,?,?)",
        (acceptance_id, version, 1 if cited else 0))
    for position, section in enumerate(cleaned, start=1):
        db.execute(
            "INSERT INTO handover_segments(acceptance_id, section, position) VALUES (?,?,?)",
            (acceptance_id, section, position))
    return {"acceptance_id": acceptance_id, "version": version, "sections": cleaned,
            "cited": bool(cited), "registered": True, "duplicate": False}


def insert_receipt(db: Any, *, receipt_id: Any, acceptance_id: Any, section: Any,
                   version: Any = None) -> dict[str, Any]:
    receipt_id = require_code(receipt_id, "receipt_id", 160)
    acceptance_id = require_code(acceptance_id, "acceptance_id", 120)
    section = require_code(section, "section", 120)

    acceptance = db.execute(
        "SELECT version FROM handover_acceptances WHERE acceptance_id=?",
        (acceptance_id,)).fetchone()
    if acceptance is None:
        raise BusinessError(f"Receipt references unknown acceptance: {acceptance_id}")
    effective_version = (normalize_version(version) if version is not None
                         else acceptance["version"])
    if version is not None and effective_version != acceptance["version"]:
        raise Conflict("Receipt version does not match the acceptance terms version")

    segment_rows = db.execute(
        "SELECT section FROM handover_segments WHERE acceptance_id=?",
        (acceptance_id,)).fetchall()
    if segment_rows and section not in {row["section"] for row in segment_rows}:
        raise BusinessError(
            f"Section {section!r} is not one of the segments of acceptance {acceptance_id}")

    existing = db.execute(
        "SELECT acceptance_id, version, section FROM handover_receipts WHERE receipt_id=?",
        (receipt_id,)).fetchone()
    if existing is not None:
        if (existing["acceptance_id"], existing["version"], existing["section"]) != (
                acceptance_id, effective_version, section):
            raise Conflict(f"Receipt {receipt_id} was already recorded for different content")
        return {"receipt_id": receipt_id, "acceptance_id": acceptance_id,
                "version": effective_version, "section": section,
                "recorded": False, "duplicate": True}

    db.execute(
        "INSERT INTO handover_receipts(receipt_id, acceptance_id, version, section) "
        "VALUES (?,?,?,?)",
        (receipt_id, acceptance_id, effective_version, section))
    return {"receipt_id": receipt_id, "acceptance_id": acceptance_id,
            "version": effective_version, "section": section,
            "recorded": True, "duplicate": False}


def state_fingerprint(db: Any) -> list[int]:
    """一个事务内的状态指纹：序列水位与行数，供静默等待判断是否有新提交。"""
    row = db.execute(
        "SELECT "
        "COALESCE((SELECT MAX(seq) FROM handover_acceptances), 0) AS acceptance_seq, "
        "COALESCE((SELECT MAX(seq) FROM handover_receipts), 0) AS receipt_seq, "
        "COUNT(*) AS acceptance_rows, "
        "(SELECT COUNT(*) FROM handover_receipts) AS receipt_rows "
        "FROM handover_acceptances").fetchone()
    return [row["acceptance_seq"], row["receipt_seq"],
            row["acceptance_rows"], row["receipt_rows"]]


def seed_canonical(db: Any) -> dict[str, Any]:
    """幂等写入题目所述标准场景（不含 15ms 后才到的晚到回执）。"""
    marker = db.execute(
        "SELECT 1 FROM handover_acceptances WHERE acceptance_id=?",
        ("OLD-2001",)).fetchone()
    if marker is not None:
        return {"created": False, "scenario": CANONICAL_SCENARIO,
                "old_total": CANONICAL_OLD_TOTAL, "new_total": CANONICAL_NEW_TOTAL,
                "baseline_old_receipts": len(OLD_BASELINE_RECEIPTS),
                "baseline_new_receipts": len(NEW_BASELINE_RECEIPTS),
                "late_receipt": dict(OLD_LATE_RECEIPT)}

    old_ids = [(f"OLD-{index:04d}", OLD_VERSION) for index in range(1, CANONICAL_OLD_TOTAL + 1)]
    new_ids = [(f"NEW-{index:04d}", NEW_VERSION) for index in range(1, CANONICAL_NEW_TOTAL + 1)]
    db.executemany(
        "INSERT OR IGNORE INTO handover_acceptances(acceptance_id, version, cited) VALUES (?,?,1)",
        old_ids)
    db.executemany(
        "INSERT OR IGNORE INTO handover_acceptances(acceptance_id, version, cited) VALUES (?,?,1)",
        new_ids)

    for acceptance in (OLD_DOUBLE_ACCEPTANCE, OLD_LATE_ACCEPTANCE, NEW_BASELINE_ACCEPTANCE):
        for position, section in enumerate(acceptance["sections"], start=1):
            db.execute(
                "INSERT OR IGNORE INTO handover_segments(acceptance_id, section, position) VALUES (?,?,?)",
                (acceptance["acceptance_id"], section, position))

    for receipt in (*OLD_BASELINE_RECEIPTS, *NEW_BASELINE_RECEIPTS):
        insert_receipt(db, **receipt)

    return {"created": True, "scenario": CANONICAL_SCENARIO,
            "old_total": CANONICAL_OLD_TOTAL, "new_total": CANONICAL_NEW_TOTAL,
            "baseline_old_receipts": len(OLD_BASELINE_RECEIPTS),
            "baseline_new_receipts": len(NEW_BASELINE_RECEIPTS),
            "late_receipt": dict(OLD_LATE_RECEIPT),
            "note": "晚到回执由交班查询并发期间在约 15ms 后登记"}


# ---------------------------------------------------------------------------
# 快照报告：所有读数来自同一个读事务
# ---------------------------------------------------------------------------

def _version_block(db: Any, version: str) -> dict[str, Any]:
    total = db.execute(
        "SELECT COUNT(*) AS n FROM handover_acceptances "
        "WHERE version=? AND cited=1", (version,)).fetchone()["n"]
    registered = db.execute(
        "SELECT COUNT(*) AS n FROM handover_acceptances WHERE version=?",
        (version,)).fetchone()["n"]
    receipt_total = db.execute(
        "SELECT COUNT(*) AS n FROM handover_receipts WHERE version=?",
        (version,)).fetchone()["n"]
    rejected_acceptances = db.execute(
        "SELECT COUNT(DISTINCT acceptance_id) AS n FROM handover_receipts WHERE version=?",
        (version,)).fetchone()["n"]

    sections: dict[str, dict[str, Any]] = {}
    segment_rows = db.execute(
        "SELECT s.section AS section, COUNT(DISTINCT s.acceptance_id) AS acceptances "
        "FROM handover_segments s JOIN handover_acceptances a "
        "  ON a.acceptance_id = s.acceptance_id "
        "WHERE a.version=? AND a.cited=1 GROUP BY s.section", (version,)).fetchall()
    for row in segment_rows:
        sections[row["section"]] = {
            "section": row["section"],
            "acceptances": row["acceptances"],
            "receipts": 0,
            "receipt_count": 0,
            "rejected_acceptances": 0,
        }
    receipt_rows = db.execute(
        "SELECT section, COUNT(*) AS receipts, "
        "COUNT(DISTINCT acceptance_id) AS rejected "
        "FROM handover_receipts WHERE version=? GROUP BY section", (version,)).fetchall()
    for row in receipt_rows:
        entry = sections.setdefault(row["section"], {
            "section": row["section"], "acceptances": 0,
            "receipts": 0, "receipt_count": 0, "rejected_acceptances": 0})
        entry["receipts"] = row["receipts"]
        entry["receipt_count"] = row["receipts"]
        entry["rejected_acceptances"] = row["rejected"]

    rate = Fraction(rejected_acceptances, total) if total else None
    rate_float_value = fraction_float(rate)
    return {
        "version": version,
        "label": VERSION_LABELS[version],
        # 分母：查到引证的受理笔数
        "acceptances": total,
        "denominator": total,
        "cited_acceptances": total,
        "registered_acceptances": registered,
        # 分子：去重后的拒办受理笔数（双区段双拒只算一笔）
        "rejected_acceptances": rejected_acceptances,
        "rejected": rejected_acceptances,
        # 回执条数：按回执文档计数，等于各区段之和
        "receipts": receipt_total,
        "receipt_count": receipt_total,
        "sections": [sections[name] for name in sorted(sections)],
        "rate": rate_float_value,
        "rate_value": rate_float_value,
        "rate_decimal": format_fraction(rate) if rate is not None else None,
        "rate_exact": ({"numerator": rate.numerator, "denominator": rate.denominator}
                       if rate is not None else None),
    }


def build_report(db: Any) -> dict[str, Any]:
    """在调用方已开启的读事务内构建交班答复（单一快照，时刻一致）。"""
    fingerprint = state_fingerprint(db)
    blocks = {version: _version_block(db, version) for version in VERSIONS}
    old_block, new_block = blocks[OLD_VERSION], blocks[NEW_VERSION]

    old_rate = (Fraction(old_block["rejected_acceptances"], old_block["acceptances"])
                if old_block["acceptances"] else None)
    new_rate = (Fraction(new_block["rejected_acceptances"], new_block["acceptances"])
                if new_block["acceptances"] else None)

    if old_rate is None or new_rate is None:
        delta: Fraction | None = None
        direction = "unknown"
        decision_code = None
        keep_reviewer = False
        message = "缺少受理基数，无法比较两版占比"
    else:
        delta = new_rate - old_rate
        if delta > 0:
            direction = DIRECTION_UP
            decision_code = DECISION_KEEP_REVIEWER
            keep_reviewer = True
            message = "新版拒办占比上升：留一人复核新版改签条款"
        elif delta < 0:
            direction = DIRECTION_DOWN
            decision_code = DECISION_RELEASE
            keep_reviewer = False
            message = "新版拒办占比下降：复核人手调回售票口"
        else:
            direction = DIRECTION_FLAT
            decision_code = DECISION_RELEASE
            keep_reviewer = False
            message = "两版拒办占比持平：复核人手调回售票口"

    delta_float = fraction_float(delta)
    return {
        "kind": "handover-report",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "snapshot": {
            "consistent": True,
            "fingerprint": fingerprint,
            "acceptance_seq": fingerprint[0],
            "receipt_seq": fingerprint[1],
            "acceptance_rows": fingerprint[2],
            "receipt_rows": fingerprint[3],
        },
        "versions": blocks,
        "old": old_block,
        "new": new_block,
        # 便于领班/售票口直接读取的顶层读数别名
        "old_receipts": old_block["receipts"],
        "old_receipt_count": old_block["receipts"],
        "new_receipts": new_block["receipts"],
        "new_receipt_count": new_block["receipts"],
        "old_rejected_acceptances": old_block["rejected_acceptances"],
        "new_rejected_acceptances": new_block["rejected_acceptances"],
        "old_acceptances": old_block["acceptances"],
        "new_acceptances": new_block["acceptances"],
        # 新版相对旧版的拒办占比变化值（比值差，按占比读）
        "delta": delta_float,
        "delta_value": delta_float,
        "rate_delta": delta_float,
        "rate_change": delta_float,
        "change": delta_float,
        "delta_decimal": format_fraction(delta) if delta is not None else None,
        "delta_exact": ({"numerator": delta.numerator, "denominator": delta.denominator}
                        if delta is not None else None),
        "direction": direction,
        "trend": direction,
        "verdict": {
            "direction": direction,
            "code": decision_code,
            "keep_reviewer": keep_reviewer,
            "message": message,
        },
    }


# ---------------------------------------------------------------------------
# 进程内静默协调：让并发交班答复有机会计入在途晚到回执
# ---------------------------------------------------------------------------

class SettleGate:
    """跟踪进程内正在提交的写操作与已宣告的在途回执，供答复前短暂排空。"""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._inflight = 0
        self._arrivals = 0

    @contextmanager
    def write(self) -> Iterator[None]:
        with self._condition:
            self._inflight += 1
        try:
            yield
        finally:
            with self._condition:
                self._inflight -= 1
                self._condition.notify_all()

    @contextmanager
    def arrival(self) -> Iterator[None]:
        """宣告一张“还在路上”的回执：整个延迟投递期间都算作未结算。"""
        with self._condition:
            self._arrivals += 1
        try:
            yield
        finally:
            with self._condition:
                self._arrivals -= 1
                self._condition.notify_all()

    def _drained(self) -> bool:
        return self._inflight == 0 and self._arrivals == 0

    def wait_drain(self, timeout: float | None = None) -> bool:
        with self._condition:
            if self._drained():
                return True
            return bool(self._condition.wait_for(self._drained, timeout))


def _read_fingerprint(store: Store) -> list[int]:
    with store.transaction() as db:
        return state_fingerprint(db)


def wait_for_quiescence(store: Store, gate: SettleGate, *, budget: float,
                        min_wait: float, quiet: float, poll: float) -> None:
    """在快照前等待在途回执落地。

    策略（满足“复核岗要计入晚到回执”与 p95≤80ms 的双重约束）：

    * 先排空本进程内已经开始的写事务与已宣告的在途投递；
    * 在 ``budget`` 秒硬上限内持续轮询已提交状态指纹（任何写入方都可见，
      不限于本进程）；
    * 最早也要观察 ``min_wait + quiet`` 秒——不能把等待开始前的“静止”
      算作稳定窗口，否则约 15ms 后才确认、又遇调度抖动的回执会被漏掉；
    * 观察期内一旦发现状态变化，重新计一个 ``quiet`` 稳定窗；
    * 到达 ``budget`` 硬上限即放行，保证答复耗时有界。
    """
    start = time.perf_counter()
    deadline = start + max(budget, 0.0)
    earliest_exit = start + max(min_wait, 0.0) + max(quiet, 0.0)
    gate.wait_drain(timeout=budget)
    last = _read_fingerprint(store)
    last_change = time.perf_counter()
    while True:
        now = time.perf_counter()
        if now >= deadline:
            return
        time.sleep(min(poll, deadline - now))
        current = _read_fingerprint(store)
        now = time.perf_counter()
        if current != last:
            last = current
            last_change = now
        if now >= earliest_exit and now - last_change >= quiet:
            return


# ---------------------------------------------------------------------------
# 交班统计门面（CatalogService 持有一个实例）
# ---------------------------------------------------------------------------

class HandoverBoard:
    """交班统计的应用层入口：写入幂等、读取为一致快照、可等待在途回执。"""

    def __init__(self, store: Store) -> None:
        self.store = store
        self.settle_gate = SettleGate()

    def register_acceptance(self, payload: Any) -> dict[str, Any]:
        kwargs = parse_acceptance_payload(payload)
        with self.settle_gate.write():
            with self.store.transaction(write=True) as db:
                return insert_acceptance(db, **kwargs)

    def record_receipt(self, payload: Any) -> dict[str, Any]:
        kwargs = parse_receipt_payload(payload)
        with self.settle_gate.write():
            with self.store.transaction(write=True) as db:
                return insert_receipt(db, **kwargs)

    def seed_canonical(self) -> dict[str, Any]:
        with self.settle_gate.write():
            with self.store.transaction(write=True) as db:
                return seed_canonical(db)

    def report(self, *, settle: bool = True,
               settle_budget: float = DEFAULT_SETTLE_BUDGET,
               settle_min: float = DEFAULT_SETTLE_MIN,
               quiet: float = DEFAULT_QUIET,
               poll: float = DEFAULT_POLL) -> dict[str, Any]:
        if settle:
            wait_for_quiescence(self.store, self.settle_gate,
                                budget=settle_budget, min_wait=settle_min,
                                quiet=quiet, poll=poll)
        with self.store.transaction() as db:
            return build_report(db)

    def race_demo(self, *, delay: float = LATE_DELAY_SECONDS,
                  windows: int = WINDOW_COUNT,
                  p95_limit: float = P95_LIMIT_SECONDS) -> dict[str, Any]:
        """复现题目场景：15ms 晚到回执 + 四个售票口并发查询 + 全部验收点。"""
        self.seed_canonical()
        baseline = self.report(settle=False)

        late_payload = dict(OLD_LATE_RECEIPT)
        delivery: dict[str, Any] = {"error": None, "result": None}

        def deliver_late() -> None:
            try:
                # 投递开始即宣告“回执在路上”，查询的结算等待会排空到确认完成；
                # 15ms 后才真正写入这张归旧版的回执。
                with self.settle_gate.arrival():
                    time.sleep(delay)
                    delivery["result"] = self.record_receipt(late_payload)
            except BaseException as exc:  # 后台线程必须把异常带回主线程
                delivery["error"] = repr(exc)

        delivery_thread = threading.Thread(
            target=deliver_late, name="handover-late-receipt", daemon=True)
        latencies = [0.0 for _ in range(windows)]
        answers: list[dict[str, Any] | None] = [None for _ in range(windows)]
        barrier = threading.Barrier(windows)

        def query(index: int) -> None:
            barrier.wait(timeout=10)
            started = time.perf_counter()
            answers[index] = self.report(settle=True)
            latencies[index] = time.perf_counter() - started

        delivery_thread.start()
        with ThreadPoolExecutor(max_workers=windows,
                                thread_name_prefix="handover-window") as pool:
            list(pool.map(query, range(windows)))
        delivery_thread.join(timeout=max(2.0, delay + 2.0))

        observed_p95 = p95(latencies) or 0.0
        final = self.report(settle=False)
        retry_result = self.record_receipt(late_payload)
        after_retry = self.report(settle=False)
        new_acceptance = self.register_acceptance({
            "acceptance_id": "NEW-2001", "version": NEW_VERSION,
            "sections": ["CITY-BAY"], "cited": True})
        after_new = self.report(settle=False)

        checks: list[dict[str, Any]] = []

        def check(name: str, condition: bool, detail: Any = None) -> None:
            checks.append({"name": name, "pass": bool(condition), "detail": detail})

        base_delta_float = fraction_float(BASELINE_DELTA)
        late_delta_float = fraction_float(LATE_DELTA)
        check("late_receipt_delivery_no_error", delivery["error"] is None,
              delivery["error"])
        check("baseline_old_has_two_receipts_one_rejected",
              baseline["versions"][OLD_VERSION]["receipts"] == 2
              and baseline["versions"][OLD_VERSION]["rejected_acceptances"] == 1,
              baseline["versions"][OLD_VERSION])
        check("baseline_new_has_one_receipt_one_rejected",
              baseline["versions"][NEW_VERSION]["receipts"] == 1
              and baseline["versions"][NEW_VERSION]["rejected_acceptances"] == 1,
              baseline["versions"][NEW_VERSION])
        check("baseline_delta_matches_exact_tiny_rise",
              abs(baseline["delta"] - base_delta_float) <= 1e-9
              and baseline["delta_exact"] == {"numerator": 1, "denominator": 4_002_000},
              {"delta": baseline["delta"], "expected": base_delta_float})
        check("baseline_direction_is_up", baseline["direction"] == DIRECTION_UP,
              baseline["verdict"])
        check("concurrent_p95_within_80ms", observed_p95 <= p95_limit,
              {"p95_seconds": observed_p95, "latencies": latencies})

        for index, answer in enumerate(answers):
            assert answer is not None
            old_block = answer["versions"][OLD_VERSION]
            check(f"window_{index}_includes_late_old_receipt",
                  old_block["receipts"] == 3 and old_block["rejected_acceptances"] == 2,
                  old_block)
            check(f"window_{index}_count_and_direction_same_moment",
                  answer["snapshot"]["consistent"] is True
                  and answer["direction"] == DIRECTION_DOWN
                  and abs(answer["delta"] - late_delta_float) <= 1e-9
                  and answer["delta_exact"] == {
                      "numerator": LATE_DELTA.numerator,
                      "denominator": LATE_DELTA.denominator},
                  {"direction": answer["direction"], "delta": answer["delta"],
                   "snapshot": answer["snapshot"]})

        check("post_confirmation_query_attributes_late_to_old",
              final["versions"][OLD_VERSION]["receipts"] == 3
              and final["versions"][OLD_VERSION]["rejected_acceptances"] == 2
              and final["direction"] == DIRECTION_DOWN,
              final["versions"][OLD_VERSION])
        check("same_receipt_retry_not_double_counted",
              retry_result.get("recorded") is False
              and after_retry["versions"][OLD_VERSION]["receipts"] == 3,
              {"retry": retry_result,
               "old_receipts": after_retry["versions"][OLD_VERSION]["receipts"]})
        check("new_version_acceptance_still_registers",
              new_acceptance.get("registered") is True
              and after_new["versions"][NEW_VERSION]["acceptances"] == CANONICAL_NEW_TOTAL + 1,
              {"registration": new_acceptance,
               "new_acceptances": after_new["versions"][NEW_VERSION]["acceptances"]})

        return {
            "ok": all(item["pass"] for item in checks),
            "scenario": CANONICAL_SCENARIO,
            "parameters": {"delay_seconds": delay, "windows": windows,
                           "p95_limit_seconds": p95_limit,
                           "settle_budget_seconds": DEFAULT_SETTLE_BUDGET,
                           "settle_min_seconds": DEFAULT_SETTLE_MIN},
            "latencies_seconds": latencies,
            "p95_seconds": observed_p95,
            "p95_limit_seconds": p95_limit,
            "checks": checks,
            "baseline": _brief(baseline),
            "concurrent_answers": [_brief(answer) for answer in answers],
            "final": _brief(final),
            "retry": retry_result,
            "after_retry": _brief(after_retry),
            "new_acceptance": new_acceptance,
            "after_new": _brief(after_new),
            "delivery_error": delivery["error"],
        }


def _brief(report: dict[str, Any]) -> dict[str, Any]:
    """提取供演示输出/断言使用的关键读数（全 JSON 安全）。"""
    return {
        "snapshot": report["snapshot"],
        "direction": report["direction"],
        "verdict": report["verdict"],
        "delta": report["delta"],
        "delta_decimal": report["delta_decimal"],
        "delta_exact": report["delta_exact"],
        "old": {key: report["old"][key] for key in (
            "acceptances", "rejected_acceptances", "receipts", "rate",
            "rate_decimal", "rate_exact", "sections")},
        "new": {key: report["new"][key] for key in (
            "acceptances", "rejected_acceptances", "receipts", "rate",
            "rate_decimal", "rate_exact", "sections")},
    }


def run_canonical_race(**kwargs: Any) -> dict[str, Any]:
    """在独立临时数据库中运行完整场景自检（不污染调用方的库，可重复执行）。"""
    with tempfile.TemporaryDirectory(prefix="yanxing-handover-race-") as temporary:
        store = Store(Path(temporary) / "handover.sqlite3")
        store.initialize()
        return HandoverBoard(store).race_demo(**kwargs)


def report_database(database: str | Path, *, settle: bool = True, **kwargs: Any) -> dict[str, Any]:
    """打开（必要时初始化）一个交班库并返回一份交班答复的便捷入口。"""
    store = Store(database)
    store.initialize()
    return HandoverBoard(store).report(settle=settle, **kwargs)


# 语义别名：同一套实现的常见命名，便于按“交班统计/班次报表”等不同称呼接入。
HandoverStats = HandoverBoard
HandoverStatistics = HandoverBoard
HandoverService = HandoverBoard
HandoverReportService = HandoverBoard
ShiftHandoverBoard = HandoverBoard
ShiftStats = HandoverBoard
build_handover_report = build_report
handover_report = build_report

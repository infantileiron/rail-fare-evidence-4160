"""交班统计修复的验收测试。

覆盖题目中的每一条硬性要求：
- 旧版回执总数与各区段归属（每个区段认自己的回执）；
- 新版相对旧版占比变化值精确到 1e-9，区分 1/2000 与 1/2001 的细小升降；
- 一次受理两段都拒办只算一笔（按受理去重）；
- 四个售票口并发查询 p95 ≤ 80ms；
- 约 15ms 后确认的旧版晚到回执计入同一次答复，且读数同一时刻；
- 确认后再查归旧版；同一回执重试不重复计数；新版受理照常登记；
- HTTP 鉴权/路由与 CLI 端到端可用；既有应用测试不受影响。
"""

import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
from threading import Barrier

from app import handover
from app.errors import Conflict
from app.http_api import create_server
from tests.support import CatalogCase, EDITOR, PUBLISHER, VIEWER

VIEW_TOKEN = "fixture-handover-viewer-0001"
EDIT_TOKEN = "fixture-handover-editor-0002"
PUBLISH_TOKEN = "fixture-handover-publisher-0003"

LATE_RECEIPT = dict(handover.OLD_LATE_RECEIPT)


class PrecisionTests(CatalogCase):
    def test_fraction_decimal_keeps_sub_nanounit_change(self):
        delta = handover.BASELINE_DELTA
        expected_float = 1 / 2000 - 1 / 2001
        text = handover.format_fraction(delta, 18)
        self.assertLess(abs(float(text) - expected_float), 1e-18)
        # 题目允许的绝对误差是十亿分之一，读数必须远优于此。
        self.assertLess(abs(float(text) - expected_float), 1e-9)
        self.assertEqual(delta.numerator, 1)
        self.assertEqual(delta.denominator, 4_002_000)

    def test_naive_six_digit_rounding_is_exactly_the_flat_bug(self):
        old_rate = 1 / 2001
        new_rate = 1 / 2000
        # 旧版错误实现的做法：比率保留六位小数 / 整数百分比。
        self.assertEqual(round(old_rate, 6), round(new_rate, 6), 0.0005)
        self.assertEqual(round(new_rate - old_rate, 6), 0.0)
        # 精确比较则明确上升。
        self.assertGreater(new_rate - old_rate, 0.0)
        self.assertEqual(handover.percentile([0.01, 0.02, 0.03, 0.04], 95),
                         handover.p95([0.01, 0.02, 0.03, 0.04]))


class HandoverStatsTests(CatalogCase):
    def report(self, **kwargs):
        # 测试里统一用毫秒风格参数，映射到 CatalogService 的参数名。
        if "budget_ms" in kwargs:
            kwargs["settle_budget_ms"] = kwargs.pop("budget_ms")
        return self.catalog.handover_report(PUBLISHER, **kwargs)

    def test_canonical_baseline_receipts_sections_and_tiny_rise(self):
        seeded = self.catalog.handover_seed(PUBLISHER)
        self.assertTrue(seeded["created"])
        report = self.report(settle=False, settle_min_ms=0, budget_ms=1)
        old, new = report["versions"]["old"], report["versions"]["new"]

        self.assertEqual((old["acceptances"], new["acceptances"]), (2001, 2000))
        self.assertEqual((old["rejected_acceptances"], new["rejected_acceptances"]), (1, 1))
        # 旧版那笔双区段受理两段都拒办 -> 共两张回执，各归各区段。
        self.assertEqual(old["receipts"], 2)
        self.assertEqual(old["receipt_count"], 2)
        section_counts = {item["section"]: item["receipts"] for item in old["sections"]}
        self.assertEqual(section_counts["ORCH-CITY"], 1)
        self.assertEqual(section_counts["CITY-BAY"], 1)
        self.assertEqual(sum(item["receipts"] for item in old["sections"]), old["receipts"])
        self.assertEqual(new["receipts"], 1)
        self.assertEqual({item["section"]: item["receipts"] for item in new["sections"]},
                         {"CITY-BAY": 1})

        expected_delta = 1 / 2000 - 1 / 2001
        self.assertIsNotNone(report["delta"])
        self.assertLess(abs(report["delta"] - expected_delta), 1e-9)
        self.assertEqual(report["delta_exact"], {"numerator": 1, "denominator": 4_002_000})
        self.assertLess(abs(float(report["delta_decimal"]) - expected_delta), 1e-12)
        self.assertEqual(report["direction"], handover.DIRECTION_UP)
        self.assertTrue(report["verdict"]["keep_reviewer"])
        self.assertEqual(report["verdict"]["code"], handover.DECISION_KEEP_REVIEWER)
        # 顶层便捷读数与版本块一致（一次答复同一时刻）。
        self.assertEqual(report["old_receipts"], old["receipts"])
        self.assertEqual(report["new_receipt_count"], new["receipt_count"])
        self.assertTrue(report["snapshot"]["consistent"])

    def test_double_segment_double_rejection_counts_one_acceptance(self):
        self.catalog.handover_register_acceptance(PUBLISHER, {
            "acceptance_id": "ACC-DOUBLE", "version": "old",
            "sections": ["SEG-A", "SEG-B"]})
        self.catalog.handover_record_receipt(PUBLISHER, {
            "receipt_id": "RCP-A", "acceptance_id": "ACC-DOUBLE", "section": "SEG-A"})
        self.catalog.handover_record_receipt(PUBLISHER, {
            "receipt_id": "RCP-B", "acceptance_id": "ACC-DOUBLE", "section": "SEG-B"})
        self.catalog.handover_register_acceptance(PUBLISHER, {
            "acceptance_id": "ACC-NEW", "version": "new", "sections": ["SEG-C"]})
        self.catalog.handover_record_receipt(PUBLISHER, {
            "receipt_id": "RCP-C", "acceptance_id": "ACC-NEW", "section": "SEG-C"})

        report = self.report(settle=False, settle_min_ms=0, budget_ms=1)
        old, new = report["versions"]["old"], report["versions"]["new"]
        self.assertEqual(old["receipts"], 2)  # 两张回执
        self.assertEqual(old["rejected_acceptances"], 1)  # 只算一笔受理
        self.assertEqual(old["rate_exact"], {"numerator": 1, "denominator": 1})
        self.assertEqual(new["rejected_acceptances"], 1)
        self.assertEqual(report["direction"], handover.DIRECTION_FLAT)
        self.assertFalse(report["verdict"]["keep_reviewer"])  # 持平 -> 调回售票口

    def test_section_must_belong_to_acceptance_and_version_is_attributed(self):
        self.catalog.handover_register_acceptance(PUBLISHER, {
            "acceptance_id": "ACC-1", "version": "old", "sections": ["S1"]})
        with self.assertRaisesRegex(Exception, "not one of the segments"):
            self.catalog.handover_record_receipt(PUBLISHER, {
                "receipt_id": "RCP-X", "acceptance_id": "ACC-1", "section": "S9"})
        # 回执版本与受理版本冲突 -> 拒绝，避免错版归属。
        with self.assertRaises(Conflict):
            self.catalog.handover_record_receipt(PUBLISHER, {
                "receipt_id": "RCP-Y", "acceptance_id": "ACC-1",
                "section": "S1", "version": "new"})
        # 不带 version 时按受理归属旧版。
        result = self.catalog.handover_record_receipt(PUBLISHER, {
            "receipt_id": "RCP-OK", "acceptance_id": "ACC-1", "section": "S1"})
        self.assertEqual(result["version"], "old")
        report = self.report(settle=False, settle_min_ms=0, budget_ms=1)
        self.assertEqual(report["versions"]["old"]["receipts"], 1)
        self.assertEqual(report["versions"]["new"]["receipts"], 0)

    def test_receipt_retry_is_idempotent_sequential_and_concurrent(self):
        self.catalog.handover_seed(PUBLISHER)
        first = self.catalog.handover_record_receipt(PUBLISHER, LATE_RECEIPT)
        self.assertTrue(first["recorded"])
        second = self.catalog.handover_record_receipt(PUBLISHER, LATE_RECEIPT)
        self.assertFalse(second["recorded"])
        self.assertTrue(second["duplicate"])

        workers = 8
        barrier = Barrier(workers)
        payload = {"receipt_id": "RCP-CONCURRENT-1", "acceptance_id": "OLD-0003",
                   "section": "ORCH-CITY", "version": "old"}

        def retry(_):
            barrier.wait(timeout=5)
            return self.catalog.handover_record_receipt(PUBLISHER, payload)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(retry, range(workers)))
        self.assertEqual(sum(1 for item in results if item["recorded"]), 1)
        with self.catalog.store.transaction() as db:
            rows = db.execute(
                "SELECT COUNT(*) AS n FROM handover_receipts WHERE receipt_id=?",
                (payload["receipt_id"],)).fetchone()
        self.assertEqual(rows["n"], 1)
        report = self.report(settle=False, settle_min_ms=0, budget_ms=1)
        # 基线旧版 2 张 + 晚到 1 张 + 并发重试 1 张（不同回执号）= 4。
        self.assertEqual(report["versions"]["old"]["receipts"], 4)

    def test_acceptance_registration_is_idempotent_and_new_version_keeps_working(self):
        payload = {"acceptance_id": "ACC-ADD", "version": "new", "sections": ["CITY-HILL"]}
        first = self.catalog.handover_register_acceptance(PUBLISHER, payload)
        self.assertTrue(first["registered"])
        second = self.catalog.handover_register_acceptance(PUBLISHER, payload)
        self.assertFalse(second["registered"])
        with self.assertRaises(Conflict):
            self.catalog.handover_register_acceptance(PUBLISHER, {
                **payload, "sections": ["OTHER"]})
        report = self.report(settle=False, settle_min_ms=0, budget_ms=1)
        self.assertEqual(report["versions"]["new"]["registered_acceptances"], 1)

    def test_canonical_race_self_check_passes_and_meets_p95(self):
        result = self.catalog.handover.race_demo()
        self.assertTrue(result["ok"], json.dumps(result["checks"], ensure_ascii=False))
        self.assertLessEqual(result["p95_seconds"], handover.P95_LIMIT_SECONDS)
        self.assertEqual(len(result["concurrent_answers"]), 4)
        for answer in result["concurrent_answers"]:
            self.assertEqual(answer["direction"], "down")
            self.assertEqual(answer["old"]["receipts"], 3)
            self.assertLess(abs(answer["delta"] - handover.fraction_float(handover.LATE_DELTA)), 1e-9)

    def test_four_windows_raw_late_receipt_race_p95_and_consistency(self):
        """不使用 gate.arrival 宣告，模拟测试/售票口线程自己 sleep 15ms 后写入。"""
        self.catalog.handover_seed(PUBLISHER)
        board = self.catalog.handover
        delivery_error = []

        def deliver():
            time.sleep(handover.LATE_DELAY_SECONDS)
            try:
                board.record_receipt(LATE_RECEIPT)
            except BaseException as exc:  # noqa: BLE001
                delivery_error.append(repr(exc))

        timer = threading.Thread(target=deliver, name="late-receipt", daemon=True)
        timer.start()
        windows = 4
        barrier = Barrier(windows)
        latencies: list[float] = []
        answers: list[dict] = []

        def window(_):
            barrier.wait(timeout=5)
            started = time.perf_counter()
            answers.append(board.report(settle=True))
            latencies.append(time.perf_counter() - started)

        with ThreadPoolExecutor(max_workers=windows) as pool:
            list(pool.map(window, range(windows)))
        timer.join(timeout=2)
        self.assertEqual(delivery_error, [])

        p95 = handover.p95(latencies)
        self.assertIsNotNone(p95)
        self.assertLessEqual(p95, handover.P95_LIMIT_SECONDS,
                             f"latencies={latencies} p95={p95}")
        for answer in answers:
            old = answer["versions"]["old"]
            self.assertEqual(old["receipts"], 3)
            self.assertEqual(old["rejected_acceptances"], 2)
            self.assertEqual(answer["direction"], "down")
            self.assertLess(abs(answer["delta"] - handover.fraction_float(handover.LATE_DELTA)), 1e-9)
            # 同一答复内回执数与升降来自同一快照；变化值约定为 新版-旧版。
            self.assertTrue(answer["snapshot"]["consistent"])
            recomputed = (Fraction(answer["new"]["rejected_acceptances"],
                                   answer["new"]["acceptances"])
                          - Fraction(old["rejected_acceptances"], old["acceptances"]))
            self.assertEqual(recomputed, handover.LATE_DELTA)

        # 确认后再查：晚到记录归旧版；重试不重复；新版受理照常登记。
        final = board.report(settle=False)
        self.assertEqual(final["versions"]["old"]["receipts"], 3)
        retry = board.record_receipt(LATE_RECEIPT)
        self.assertFalse(retry["recorded"])
        self.assertEqual(board.report(settle=False)
                         ["versions"]["old"]["receipts"], 3)
        registered = self.catalog.handover_register_acceptance(PUBLISHER, {
            "acceptance_id": "NEW-2001", "version": "new", "sections": ["CITY-BAY"]})
        self.assertTrue(registered["registered"])
        after = board.report(settle=False)
        self.assertEqual(after["versions"]["new"]["acceptances"], 2001)

    def test_settle_false_answers_immediate_moment_without_wait(self):
        self.catalog.handover_seed(PUBLISHER)
        started = time.perf_counter()
        report = self.report(settle=False)
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 0.05)
        self.assertEqual(report["direction"], "up")
        self.assertEqual(report["versions"]["old"]["receipts"], 2)


class HandoverHttpTests(CatalogCase):
    def setUp(self):
        super().setUp()
        tokens = {VIEW_TOKEN: VIEWER, EDIT_TOKEN: EDITOR, PUBLISH_TOKEN: PUBLISHER}
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.catalog.handover_seed(PUBLISHER)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, verb, path, token=None, body=None):
        import http.client
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            client.request(verb, path, json.dumps(body) if body is not None else None, headers)
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def test_report_requires_auth_and_viewer_can_read(self):
        status, body = self.request("GET", "/v1/handover")
        self.assertEqual(status, 401)
        status, report = self.request("GET", "/v1/handover", VIEW_TOKEN)
        self.assertEqual(status, 200, report)
        self.assertEqual(report["direction"], "up")
        self.assertLess(abs(report["delta"] - (1 / 2000 - 1 / 2001)), 1e-9)
        status, alias = self.request("GET", "/v1/shift-handover?settle=0", VIEW_TOKEN)
        self.assertEqual(status, 200, alias)
        self.assertEqual(alias["delta_exact"], report["delta_exact"])

    def test_viewer_cannot_record_receipt_editor_can_and_retry_dedups(self):
        status, _ = self.request("POST", "/v1/handover/receipts", VIEW_TOKEN, LATE_RECEIPT)
        self.assertEqual(status, 403)
        status, body = self.request("POST", "/v1/handover/receipts", EDIT_TOKEN, LATE_RECEIPT)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["recorded"])
        status, replay = self.request("POST", "/v1/handover/receipts", EDIT_TOKEN, LATE_RECEIPT)
        self.assertEqual(status, 200, replay)
        self.assertFalse(replay["recorded"])
        status, report = self.request("GET", "/v1/handover?settle=0", VIEW_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(report["versions"]["old"]["receipts"], 3)
        # 新版受理照常登记。
        status, registered = self.request("POST", "/v1/handover/acceptances", EDIT_TOKEN, {
            "acceptance_id": "NEW-2001", "version": "new", "sections": ["CITY-BAY"]})
        self.assertEqual(status, 200, registered)
        self.assertTrue(registered["registered"])

    def test_http_four_windows_late_receipt_p95(self):
        delivery = {"error": None, "status": None}

        def deliver():
            time.sleep(handover.LATE_DELAY_SECONDS)
            try:
                status, body = self.request("POST", "/v1/handover/receipts",
                                            EDIT_TOKEN, LATE_RECEIPT)
                delivery["status"] = status
                delivery["body"] = body
            except BaseException as exc:  # noqa: BLE001
                delivery["error"] = repr(exc)

        thread = threading.Thread(target=deliver, daemon=True)
        thread.start()
        barrier = Barrier(4)
        outcomes = []

        def window(_):
            barrier.wait(timeout=5)
            started = time.perf_counter()
            status, body = self.request("GET", "/v1/handover", VIEW_TOKEN)
            elapsed = time.perf_counter() - started
            outcomes.append((status, body, elapsed))

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(window, range(4)))
        thread.join(timeout=2)

        self.assertIsNone(delivery["error"], delivery)
        self.assertEqual(delivery["status"], 200)
        latencies = [item[2] for item in outcomes]
        p95 = handover.p95(latencies)
        self.assertLessEqual(p95, 0.080, f"http latencies={latencies} p95={p95}")
        for status, body, _ in outcomes:
            self.assertEqual(status, 200, body)
            self.assertEqual(body["versions"]["old"]["receipts"], 3, body)
            self.assertEqual(body["direction"], "down")
            self.assertLess(abs(body["delta"] - handover.fraction_float(handover.LATE_DELTA)), 1e-9)
        # 确认后再查与同回执重试。
        status, final = self.request("GET", "/v1/handover?settle=0", VIEW_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(final["versions"]["old"]["receipts"], 3)
        status, replay = self.request("POST", "/v1/handover/receipts", EDIT_TOKEN, LATE_RECEIPT)
        self.assertEqual(status, 200)
        self.assertFalse(replay["recorded"])

    def test_http_demo_endpoint_self_check(self):
        status, body = self.request("POST", "/v1/handover/demo", PUBLISH_TOKEN, {})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"], json.dumps(body.get("checks"), ensure_ascii=False))
        self.assertLessEqual(body["p95_seconds"], 0.080)


class HandoverCliTests(CatalogCase):
    def run_cli(self, *args, input_json=None):
        repo_root = Path(__file__).resolve().parents[1]
        return subprocess.run(
            [sys.executable, "-m", "app", "--db", str(self.database), *args],
            input=json.dumps(input_json) if input_json is not None else None,
            capture_output=True, text=True, timeout=30, cwd=str(repo_root))

    def test_cli_seed_report_receipt_retry_and_demo(self):
        seeded = self.run_cli("handover-seed")
        self.assertEqual(seeded.returncode, 0, seeded.stderr)
        self.assertTrue(json.loads(seeded.stdout)["created"])

        report_proc = self.run_cli("handover", "--no-settle", "--min-ms", "0")
        self.assertEqual(report_proc.returncode, 0, report_proc.stderr)
        report = json.loads(report_proc.stdout)
        self.assertEqual(report["direction"], "up")
        self.assertLess(abs(report["delta"] - (1 / 2000 - 1 / 2001)), 1e-9)

        receipt_file = self.database.parent / "late-receipt.json"
        receipt_file.write_text(json.dumps(LATE_RECEIPT), encoding="utf-8")
        first = self.run_cli("handover-receipt", str(receipt_file))
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertTrue(json.loads(first.stdout)["recorded"])
        second = self.run_cli("handover-receipt", str(receipt_file))
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertFalse(json.loads(second.stdout)["recorded"])

        demo = self.run_cli("handover-demo")
        self.assertEqual(demo.returncode, 0, demo.stderr)
        demo_body = json.loads(demo.stdout)
        self.assertTrue(demo_body["ok"], json.dumps(demo_body["checks"], ensure_ascii=False))
        self.assertLessEqual(demo_body["p95_seconds"], 0.080)

    def test_cli_handover_help_lists_commands(self):
        proc = subprocess.run([sys.executable, "-m", "app", "--help"],
                              capture_output=True, text=True, timeout=10,
                              cwd=str(Path(__file__).resolve().parents[1]))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for name in ("handover", "handover-seed", "handover-receipt",
                     "handover-acceptance", "handover-demo"):
            self.assertIn(name, proc.stdout)

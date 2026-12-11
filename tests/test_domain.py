from unittest import TestCase

from app.domain.contracts import DEMOS, MAIN, POLICY, RECORDS
from app.domain.engine import evaluate
from app.domain.workflow import apply


STAFF = {"actor": "fare-desk", "role": "publisher", "generation": 1}
SWAP = {"id": "RF-11", "revision": 1, "source": "OCN-9", "locator": "9.4", "allow": "counter_review",
        "valid_from": 399, "expires": 800, "reason": "Network table updated"}


class FareEvidenceTests(TestCase):
    def test_seed(self):
        for query, expected in DEMOS:
            self.assertEqual(next((row["id"] for row in evaluate(query, RECORDS, POLICY, STAFF)["items"]), None), expected)

    def test_separate_leg_decisions(self):
        result = evaluate(MAIN, RECORDS, POLICY, STAFF)
        self.assertEqual([d["verdict"] for d in result["decisions"]], ["waive", "use_same_day"])

    def test_wrong_leg_order(self):
        with self.assertRaisesRegex(ValueError, "connect"):
            evaluate({**MAIN, "legs": list(reversed(MAIN["legs"]))}, RECORDS, POLICY, STAFF)

    def test_equal_authority_conflict_requires_counter(self):
        duplicate = {**RECORDS[0], "id": "RF-16", "allow": "pay_difference"}
        result = evaluate(MAIN, [*RECORDS, duplicate], POLICY, STAFF)
        self.assertEqual(result["decisions"][0]["verdict"], "counter_review")
        self.assertEqual(result["items"][0]["id"], "RF-12")

    def test_broken_specific_rule_does_not_fall_back(self):
        records = [{**RECORDS[0], "source": None}, *RECORDS[1:]]
        result = evaluate(MAIN, records, POLICY, STAFF)
        self.assertEqual(result["decisions"][0]["verdict"], "malformed_rule")

    def test_retiring_notice_invalidates_citation(self):
        command = {"id": "RF-11", "revision": 1, "reason": "Notice withdrawn"}
        change = apply("retire_exception", command, RECORDS, POLICY, STAFF)["changes"][0]
        result = evaluate({**MAIN, "citation": "RF-11:1:OCN-5"}, [change, *RECORDS[1:]], POLICY, STAFF)
        self.assertEqual(result["status"], "citation_stale")

    def test_replacement_preserves_old_source_in_history(self):
        change = apply("replace_notice", SWAP, RECORDS, POLICY, STAFF)["changes"][0]
        self.assertEqual(change["history"][0]["source"], "OCN-5")
        self.assertEqual(change["revision"], 2)
        self.assertIn("RF-11:2:OCN-9", str(evaluate(MAIN, [change, *RECORDS[1:]], POLICY, STAFF)))

    def test_stale_revision_blocks_update(self):
        with self.assertRaisesRegex(ValueError, "revision"):
            apply("replace_notice", {**SWAP, "revision": 2}, RECORDS, POLICY, STAFF)

    def test_future_revision_requires_new_source(self):
        with self.assertRaisesRegex(ValueError, "advance source"):
            apply("replace_notice", {**SWAP, "source": "OCN-5"}, RECORDS, POLICY, STAFF)

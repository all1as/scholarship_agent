import os
import unittest
from unittest.mock import patch

from harness.bench_system import Conversation, resolve
from harness.dashboard import summary
from harness.frozen import dataset
from harness.kt4 import execute
from harness.observability import Telemetry, encode


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.ot = Telemetry()
        self.addCleanup(self.ot.close)

    def test_trace_has_one_root_and_replays_without_tools(self):
        blobs = {}
        args = (self.ot, blobs, "notebook", "A2", "eiffel", None, 1)
        group, original = execute(*args)
        self.assertEqual(len({s["trace_id"] for s in group}), 1)
        self.assertEqual(sum(not s["parent"] for s in group), 1)
        self.assertTrue(all("output" in s and "input" in s and s["ms"] >= 0 for s in group))
        tool_spans = [s for s in group if s["name"].startswith("tool.")]
        self.assertTrue(tool_spans)
        with patch("harness.kt4.Toolbox", side_effect=AssertionError):
            _, replay = execute(*args, tape=tool_spans)
        self.assertFalse(tool_spans)
        self.assertEqual(original.output, replay.output)

    def test_private_question_is_not_logged(self):
        dialog = Conversation({}, {}, True)
        self.addCleanup(dialog.nb.db.close)
        secret = "unlisted-123@example.org"
        group, _ = execute(self.ot, {}, "notebook", "B", "q000", secret, 1, dialog=dialog, turn=1)
        self.assertNotIn(secret, encode(group))
        self.assertTrue(group[-1]["escalation"])

    def test_missing_aggregate_value(self):
        pair = {"official": {"value": "2027-01-01"}, "alternative": {"value": None}}
        self.assertEqual(resolve(pair, True)["decision"], "official")

    def test_full_requires_original_key(self):
        with patch.dict(os.environ, {"HELDOUT_KEY": ""}), patch("harness.frozen.load_dotenv"):
            with self.assertRaises(SystemExit):
                dataset(True)

    def test_latency_uses_nearest_rank_and_missing_is_not_zero(self):
        data = [dict(ms=i, steps=1, cost_usd=0, status="ok", calls=1, errors=0, escalation=False)
                for i in range(1, 21)]
        stats = summary(data)
        self.assertEqual(stats["ttft"], [None, None])
        self.assertEqual(stats["e2e"], [10, 19])
        self.assertEqual(stats["hit"], [0, 0])

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from harness.core import Budget, Context, Meter
from harness.mini import Gateway, Ledger, LIMIT, extraction
from harness.mini_chat import Answer, VERSION
from harness.observability import Telemetry, encode
from harness.systems.llm_extract import LLMExtract, PageFacts


def fake_client(answer):
    raw = Mock()
    raw.http_response.json.return_value = {"usage": {"prompt_tokens": 15, "completion_tokens": 5}}
    raw.parse.return_value.choices = [SimpleNamespace(message=SimpleNamespace(parsed=answer))]
    client = Mock()
    client.chat.completions.with_raw_response.parse.return_value = raw
    return client


class MiniTests(unittest.TestCase):
    def setUp(self):
        self.ot = Telemetry()
        self.addCleanup(self.ot.close)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ledger = Ledger(Path(temp.name) / "usage.jsonl")

    def test_reserved_budget_and_restart(self):
        self.ledger.reserve(0.5)
        self.ledger.charge(0.5, 0.1, "dummy")
        ledger = Ledger(self.ledger.path)
        self.assertAlmostEqual(ledger.spent, 0.1)
        with self.assertRaises(SystemExit):
            ledger.reserve(LIMIT)

    def test_no_question_body_in_answer_span(self):
        client = fake_client(Answer(behavior="refuse", answer="Outside domain"))
        params = dict(response_format=Answer, messages=[dict(role="user", content="unique-private-text")],
                      seed=7, reasoning_effort="low")
        ctx = Context(None, Meter(Budget()))
        Gateway(self.ot, client, self.ledger)(ctx, "answer", "q", VERSION, params)
        spans = self.ot.flush_request()
        self.assertNotIn("unique-private-text", encode(spans))
        self.assertGreater(self.ledger.spent, 0)
        params["messages"] = []
        with self.assertRaises(ValueError):
            Gateway(self.ot, tape=spans)(ctx, "answer", "q", VERSION, params)

    def test_replay_does_not_spend(self):
        client = fake_client(PageFacts(dates=[], amount=None, eligibility_rules=[]))
        llm = LLMExtract(client=client, price=(0.75, 4.5))
        args = (self.ot, llm, self.ledger, "eiffel", "Eiffel", 1)
        first = extraction(*args)
        spent = self.ledger.spent
        self.assertGreater(spent, 0)
        llm.client = object()
        restored = extraction(*args, saved=first)
        self.assertEqual(self.ledger.spent, spent)
        self.assertEqual(first["spans"][-1]["output"], restored["spans"][-1]["output"])

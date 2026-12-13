import json
import unittest
from unittest.mock import Mock

import tiktoken

from harness.agent import LLMExtractor, NotebookAgent
from harness.context import build_context
from harness.metrics import wilson
from harness.notebook import Notebook, NotebookError
from harness.systems.llm_extract import LLMExtract
from harness.tools import Page


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.nb = Notebook()
        self.addCleanup(self.nb.db.close)

    def test_owner_only_correction_and_undo(self):
        self.nb.recompute("s")
        fid, _ = self.nb.user_correction("s", "application_deadline", "2027-01-05", user="a")
        for viewer in (None, "b"):
            self.assertEqual(self.nb.facts("s", user=viewer), [])
            self.assertIsNone(self.nb.card("s", user=viewer)["deadline"]["working"])
            self.assertEqual(self.nb.summary_l3(user=viewer)["nearest"], [])
        with self.assertRaisesRegex(NotebookError, "forbidden"):
            self.nb.undo_correction(fid, user="b")
        self.assertEqual(self.nb.summary_l3(user="a")["nearest"][0]["deadline"], "2027-01-05")
        self.nb.undo_correction(fid, user="a")
        self.assertEqual(self.nb.summary_l3(user="a")["nearest"], [])

    def test_country_specific_deadlines(self):
        def add(country, date):
            return self.nb.add_fact("s", "application_deadline", date, scope="country", scope_detail=country,
                                    source_type="official", page="s/1", source_url="url", quote="q",
                                    checked_at="2026-10-25", cycle="2027/28")[1]

        self.assertTrue(add("FR", "2027-02-01"))
        self.assertTrue(add("DE", "2027-02-01"))
        self.assertFalse(add("DE", "2027-02-01"))
        self.assertTrue(add("IT", "2027-03-01"))
        self.assertEqual(self.nb.recompute("s")["deadline"]["status"], "подтверждён")

    def test_cache_depends_on_request(self):
        ctx = Mock()
        ctx.tools.fetch.return_value = Page("s/1", "url", "same", "", "2026-10-25")
        llm = LLMExtract(model="v1", client=Mock(), price=(1, 1))
        llm._call = Mock(return_value={"dates": [], "amount": None})
        agent = NotebookAgent(self.nb, LLMExtractor(llm))
        for key, value in [("model", "v1"), ("model", "v2"), ("seed", 42), ("reasoning_effort", "high")]:
            setattr(llm, key, value)
            for _ in range(2):
                agent.ingest(ctx, "s", ["s/1"])
        self.assertEqual(llm._call.call_count, 4)

    def test_serialized_context(self):
        context = build_context("system", {}, {}, [], [], "🙂漢字<|endoftext|>" * 2000)
        payload = json.dumps(context["parts"], ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(context["total"], len(tiktoken.get_encoding("o200k_base").encode_ordinary(payload)))
        self.assertLessEqual(context["total"], 16000)
        self.assertLessEqual(context["tokens"]["history"], 3000)
        with self.assertRaises(ValueError):
            build_context("🙂" * 17000, {}, {}, [], [], "", budget={"system": 50000})

    def test_wilson(self):
        self.assertEqual(wilson(5, 10), (0.237, 0.763))
        self.assertEqual(wilson(0, 0), (0.0, 0.0))

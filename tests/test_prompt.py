import unittest

from harness.core import Budget
from harness.runner import extract_tasks, run_tasks
from harness.systems.llm_extract import LLMExtract, _invalid
from tests.test_llm_extract import FakeClient


class ExtractionPromptTests(unittest.TestCase):
    def test_scholarship_in_request(self):
        tasks, labels = extract_tasks(["eiffel"])
        requests = []

        class Capture(FakeClient):
            def parse(self, model, messages, response_format, **kw):
                requests.append(messages)
                return super().parse(model, messages, response_format, **kw)

        model = LLMExtract(client=Capture(labels), price=(0, 0))
        result, = run_tasks(model, tasks, Budget())
        self.assertEqual(result.status, "ok")
        self.assertTrue(requests)
        for system, user in requests:
            self.assertIn(labels["eiffel"]["name"], user["content"])
            self.assertEqual(system["content"], model.config()["system_prompt"])

    def test_scope_and_calendar(self):
        fact = dict(type="application", scope="global", scope_detail=None, date="2026-02-16",
                    cycle="2026/27", granularity="day", quote="deadline")
        for change in (dict(scope="country"), dict(scope="program", scope_detail="  "),
                       dict(date="2027-02-29"), dict(date="2027-13", granularity="month"),
                       dict(cycle="2027/29")):
            with self.subTest(change=change):
                self.assertIsNotNone(_invalid(fact | change, "deadline"))
        for change in ({}, dict(scope="country", scope_detail="France"),
                       dict(date="--02-29", granularity="day_no_year", cycle=None),
                       dict(date="2026-02", granularity="month")):
            with self.subTest(change=change):
                self.assertIsNone(_invalid(fact | change, "deadline"))

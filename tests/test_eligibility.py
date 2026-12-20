import csv
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from harness.core import Budget, Result
from harness.eligibility import assess, deadline_status, export_csv, profiles
from harness.runner import extract_tasks, run_tasks
from harness.systems.llm_extract import LLMExtract, PageFacts


def rule(field, policy, *countries):
    return dict(field=field, policy=policy, countries=list(countries), quote="test")


class EligibilityTests(unittest.TestCase):
    def test_p3_geography(self):
        p3 = profiles()["P3"]
        uz = rule("citizenship", "only", "UZ")
        self.assertEqual(assess([uz], p3), "eligible")
        self.assertEqual(assess([uz], profiles()["P1"]), "ineligible")
        self.assertEqual(assess([uz, rule("study_country", "exclude", "RU")], p3), "ineligible")
        for field in ("residence_country", "application_country", "degree_country"):
            self.assertEqual(assess([uz, rule(field, "exclude", "RU")], p3), "conditional")
        self.assertEqual(assess([], p3), "unknown")
        self.assertEqual(assess([uz], p3, incomplete=True), "unknown")
        self.assertEqual(assess([uz, rule("citizenship", "exclude", "UZ")], p3), "conditional")

    def test_reject_unverified_condition(self):
        tasks, _ = extract_tasks(["eiffel"])
        body = PageFacts.model_validate(dict(dates=[], amount=None, eligibility_rules=[
            dict(rule("citizenship", "only", "UZ"), quote="Invented rule XYZ123")]))
        system = LLMExtract(client=object(), price=(1, 1))
        with patch.object(system, "_call", return_value=body.model_dump()):
            result, = run_tasks(system, tasks, Budget())
        self.assertTrue(result.output["rejected"])
        self.assertEqual(result.output["eligibility"]["P3"], "unknown")

    def test_keep_expired_and_undated(self):
        day = date(2026, 12, 13)
        self.assertEqual(deadline_status("2026-12", day), "unknown")
        self.assertEqual(deadline_status("--11-15", day), "unknown")
        self.assertEqual(deadline_status("2026-12-13", day), "today")
        facts = [{"date": "2025-01-01"}, {"date": "2027-01-01"}]
        condition = dict(rule("citizenship", "only", "UZ"), source_url="https://example.org")
        results = [Result("a", "ok", dict(application_deadlines=facts, eligibility_rules=[condition]), {}),
                   Result("b", "partial", {}, {})]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "report.csv"
            export_csv(path, results, {"a": "A", "b": "B"}, day)
            with path.open(encoding="utf-8-sig") as file:
                rows = list(csv.DictReader(file))
        self.assertEqual([r["deadline_status"] for r in rows], ["past", "future", "unknown"])
        self.assertEqual(rows[0]["P3"], "eligible")
        self.assertEqual(rows[0]["P1"], "ineligible")
        self.assertEqual(rows[-1]["P3"], "unknown")

"""Сопоставление географических условий и профилей без вызовов модели."""
import csv
import json
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from .tools import norm


class Restriction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    field: Literal["citizenship", "study_country", "residence_country", "degree_country",
                   "application_country", "other"]
    policy: Literal["only", "exclude", "all", "check"]
    countries: list[str]
    quote: str


def profiles():
    return json.loads(Path(__file__).with_name("profiles.json").read_text(encoding="utf-8"))


def verified(rule, normalized_page):
    quote = norm(rule["quote"])
    return bool(quote) and quote in normalized_page


def assess(rules, profile, incomplete=False):
    """Eligible means only that the listed geographical conditions match."""
    if incomplete or not rules:
        return "unknown"
    pending = False
    positive = False
    checks = {}
    for rule in rules:
        field, policy = rule["field"], rule["policy"]
        country = profile.get(field)
        codes = set(rule["countries"])
        if field == "other" or policy == "check":
            pending = True
            continue
        if policy == "all":
            match = True
        elif not country or not codes or any(len(c) != 2 or not c.isascii() or not c.isalpha()
                                             or not c.isupper() for c in codes):
            pending = True
            continue
        else:
            match = (country in codes) == (policy == "only")
        checks.setdefault(field, set()).add(match)
        positive |= match and policy in ("all", "only")
    if any(len(values) > 1 for values in checks.values()):
        return "conditional"
    if any(False in values for values in checks.values()):
        return "ineligible"
    if pending:
        return "conditional"
    return "eligible" if positive else "unknown"


def deadline_status(value, today):
    if not value or value.startswith("--"):
        return "unknown"
    try:
        if len(value) == 7:
            date.fromisoformat(value + "-01")
            month = today.isoformat()[:7]
            return "past" if value < month else "future" if value > month else "unknown"
        day = date.fromisoformat(value)
        return "past" if day < today else "future" if day > today else "today"
    except ValueError:
        return "unknown"


def export_csv(path, results, names, today):
    people = profiles()
    columns = ["id", "name", "result", "as_of", "deadline", "deadline_status", "cycle",
               "scope", "scope_detail", "source_url", "checked_at", *people, "eligibility_sources"]
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=columns)
        writer.writeheader()
        for result in results:
            out = result.output
            rules = out.get("eligibility_rules", [])
            sources = "\n".join(f"{r['field']} · {r['quote']} · {r['source_url']}" for r in rules)
            for fact in out.get("application_deadlines") or [{}]:
                value = fact.get("date")
                row = {k: fact.get(k) for k in ("cycle", "scope", "scope_detail", "source_url", "checked_at")}
                row.update(id=result.task_id, name=names[result.task_id], result=result.status,
                           as_of=today.isoformat(), deadline=value, deadline_status=deadline_status(value, today),
                           eligibility_sources=sources)
                for key, profile in people.items():
                    row[key] = assess(rules, profile, result.status != "ok" or out.get("eligibility_incomplete"))
                writer.writerow({k: "'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "@", "-"))
                                 and not (k == "deadline" and v.startswith("--")) else v for k, v in row.items()})

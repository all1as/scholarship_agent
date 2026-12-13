"""Standalone dashboard. Rebuild only from exported telemetry and frozen labels."""
import json
from statistics import mean
from pathlib import Path
from math import ceil

from .observability import encode


def summary(rows):
    def values(k):
        return [r[k] for r in rows if r.get(k) is not None]

    def quantile(k, p):
        v = sorted(values(k))
        return round(v[ceil(p*len(v))-1], 4) if v else None

    def share(k):
        v = values(k)
        return [sum(v), len(v)]

    return dict(n=len(rows), ttft=[quantile("ttft", p) for p in (.5, .95)],
                e2e=[quantile("ms", p) for p in (.5, .95)], usd=mean(values("cost_usd")),
                refused=sum(r["status"] == "refused" for r in rows), escalated=sum(values("escalation")),
                errors=[sum(values("errors")), sum(values("calls"))],
                steps=[round(mean(values("steps")), 3), quantile("steps", .95), max(values("steps"))],
                growth=sum(values("growth")), **{k: share(k) for k in
                ("hit", "irrelevant", "evicted", "match", "both", "m4", "m5")})


def render(dest, rows, scores, meta):
    stats = {}
    for system in meta["systems"]:
        for suite in ("A1", "A2", "A3", "A4", "B"):
            subset = [r for r in rows if r["system"] == system and r["suite"] == suite]
            stats[system + "/" + suite] = summary(subset)
    (dest / "metrics.json").write_text(json.dumps(dict(sli=stats, scores=scores), ensure_ascii=False,
                                                indent=2), encoding="utf8")
    (dest / "requests.jsonl").write_text("".join(encode(r)+"\n" for r in rows), encoding="utf8")
    template = Path(__file__).with_name("dashboard.html")
    with open(template, encoding="utf8") as file:
        html = file.read()
    data = encode(dict(rows=rows, meta=meta, examples=json.loads((dest / 'examples.json').read_text(encoding='utf8')))).replace("<", "\\u003c")
    (dest / "index.html").write_text(html.replace("/*DATA*/", data), encoding="utf8")

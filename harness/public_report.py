"""Открытый дашборд итоговой системы только по видимой части eval v1.

Полный отчёт конвейера (runs/kt4/full/<run>/report) содержит трейсы отложенной части: тексты закрытых историй B,
пары названий A4 и оценки по скрытым меткам. Его нельзя класть в Git. Здесь из него отбираются трейсы видимой части:
A2 — видимые стипендии, B — видимые истории, A4 — видимые пары, A1 и A3 — целиком (список A1 и пары конфликтов
открыты с КТ2). По отобранным трейсам заново считаются метрики и собирается тот же дашборд, что в kt4.report.

    uv run python -m harness.public_report terra-final     # → runs/kt4/public-terra
"""
import gzip
import json
import sys

from .frozen import dataset
from .kt4 import report
from .observability import encode, traces
from .runner import visible_ids
from .tools import ROOT


def build(run: str, out: str = "public-terra") -> None:
    src = ROOT / "runs/kt4/full" / run / "report"
    dest = ROOT / "runs/kt4" / out
    dest.mkdir(parents=True, exist_ok=True)
    labels, questions, pairs, _, _ = dataset(False)
    keep = {"A2": visible_ids(), "B": {q["id"] for q in questions}, "A4": {p["id"] for p in pairs}}
    kept = dropped = 0
    with gzip.open(dest / "spans.jsonl.gz", "wt", encoding="utf8") as file:
        for group in traces(src / "spans.jsonl.gz"):
            root = group[-1]
            suite, key = root["suite"], root["input"]["id"]
            if suite in keep and key not in keep[suite]:
                dropped += 1
                continue
            kept += 1
            for row in group:
                file.write(encode(row) + "\n")
    meta = json.loads((src / "meta.json").read_text(encoding="utf8"))
    meta.pop("overall", None)          # итоги по всему набору включают отложенную часть
    meta.update(full=False, mode="public-visible", source=f"runs/kt4/full/{run}/report",
                note="только видимая часть eval v1; отложенная часть — в design doc 7.10–7.11 сводными числами")
    (dest / "meta.json").write_text(encode(meta), encoding="utf8")
    report(dest)
    print(f"трейсов оставлено {kept}, отброшено (отложенная часть) {dropped} → {dest}")


if __name__ == "__main__":
    build(*(sys.argv[1:] or ["terra-final"]))

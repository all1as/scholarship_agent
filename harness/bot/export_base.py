"""Стартовая база бота: извлечения итоговой модели по 100 стипендиям A2 + открытые сведения из A1.

В базу идут только выходы модели (даты, суммы, условия с цитатами и ссылками) и поля списка A1 (название, страна,
официальный URL). Эталонных меток здесь нет. Файл data/bot_base.json исключён из Git: среди стипендий есть
отложенная часть eval, и её извлечения не публикуются вместе с репозиторием.

    uv run python -m harness.bot.export_base terra      # из runs/kt4/full/terra/A2-1-*.gz → data/bot_base.json
"""
import csv
import gzip
import json
import sys

from ..tools import ROOT

FIELDS = ("application_deadlines", "other_dates", "amount", "eligibility_rules", "pages_failed")


def main(run: str = "terra", repeat: int = 1) -> None:
    src = ROOT / "runs/kt4/full" / run
    with open(ROOT / "eval/gt/reference_list.csv", encoding="utf-8-sig") as f:
        catalog = {r["id"]: r for r in csv.DictReader(f)}
    base = {}
    for path in sorted(src.glob(f"A2-{repeat}-*.gz")):
        sid = path.name[len(f"A2-{repeat}-"):-3]
        with gzip.open(path, "rt", encoding="utf8") as fh:
            out = json.load(fh)["spans"][-1]["output"]
        c = catalog[sid]
        base[sid] = {"id": sid, "name": c["name"], "country": c["country"], "type": c["type"],
                     "official_url": c["official_url"], **{k: out.get(k) for k in FIELDS}}
    dest = ROOT / "data" / "bot_base.json"
    dest.parent.mkdir(exist_ok=True)
    dest.write_text(json.dumps({"source": f"runs/kt4/full/{run}", "repeat": repeat, "scholarships": base},
                               ensure_ascii=False), encoding="utf-8")
    print(f"{len(base)} стипендий → {dest}")


if __name__ == "__main__":
    main(*sys.argv[1:2])

"""M3: релевантность записей, которые discovery вернул для профиля (design doc 3.1).

Выборка до 50 записей из data/live/<день>/discovery.json (новые записи + совпавшие с базой), seed 2027.
Проверяющий — LLM-агент по инструкции docs/m3_checker_prompt.md: по тексту официальной страницы отвечает,
проходит ли запись фильтры профиля. M3 = доля записей, прошедших все фильтры.

    python eval/scripts/m3.py sample <день>     → data/live/<день>/m3_sample.jsonl
    (проверяющий пишет data/live/<день>/m3_verdicts.jsonl: {"rid", "official", "specific", "master", "field_ok",
     "citizenship_ok", "comment"})
    python eval/scripts/m3.py score <день>      → data/live/<день>/m3.json
"""
import json
import random
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FIELDS = ("official", "specific", "master", "field_ok", "citizenship_ok")
PROFILES = {"P1": "гражданство РФ; магистратура CS / Data Science / ML; ЕС, UK, Швейцария",
            "P2": "гражданство РФ; магистратура инженерия / embedded; США, Канада, Германия, Скандинавия"}


def page_path(day: str, rec: dict) -> str | None:
    if rec.get("status") in ("matched", "matched_new") or not rec.get("pages"):
        for p in (ROOT / f"data/live/{day}/pages/{rec['id']}/1.txt", ROOT / f"eval/gt/pages/{rec['id']}/1.txt"):
            if p.exists():
                return str(p.relative_to(ROOT)).replace("\\", "/")
        return None
    key = re.sub(r"\W+", "_", rec["pages"][0])[:120]
    p = ROOT / f"data/live/{day}/discovery_pages/{key}__1.txt"
    return str(p.relative_to(ROOT)).replace("\\", "/") if p.exists() else None


def sample(day: str, n: int = 50, seed: int = 2027) -> None:
    log = json.loads((ROOT / f"data/live/{day}/discovery.json").read_text(encoding="utf-8"))
    recs = [{**r, "status": "new"} for r in log["new"]] + [r for r in log["matched"] if r.get("status") == "matched"]
    seen, uniq = set(), []
    for r in recs:
        if r["id"] not in seen:
            seen.add(r["id"])
            uniq.append(r)
    rng = random.Random(seed)
    picked = rng.sample(uniq, min(n, len(uniq)))
    out = ROOT / f"data/live/{day}/m3_sample.jsonl"
    with out.open("w", encoding="utf-8") as fh:
        for i, r in enumerate(picked, 1):
            prof = (r.get("profiles") or ["P1"])[0]
            fh.write(json.dumps({"rid": f"r{i:02d}", "id": r["id"], "name": r["name"], "url": r.get("url"),
                                 "kind": r["status"], "profile": prof, "profile_filters": PROFILES[prof],
                                 "page": page_path(day, r)}, ensure_ascii=False) + "\n")
    print(f"{len(picked)} записей из {len(uniq)} (новых {sum(r['status'] == 'new' for r in uniq)}) → {out}")


def score(day: str) -> None:
    d = ROOT / f"data/live/{day}"
    smp = {json.loads(l)["rid"]: json.loads(l) for l in (d / "m3_sample.jsonl").read_text(encoding="utf-8").splitlines() if l}
    ver = [json.loads(l) for l in (d / "m3_verdicts.jsonl").read_text(encoding="utf-8-sig").splitlines() if l.strip()]
    assert {v["rid"] for v in ver} == set(smp), "вердикты не по всей выборке"
    ok = [v for v in ver if all(v[f] is not False for f in FIELDS)]
    res = {"n": len(ver), "relevant": len(ok), "M3": round(len(ok) / len(ver), 3),
           "by_field_false": {f: sum(v[f] is False for v in ver) for f in FIELDS},
           "by_kind": {k: f"{sum(1 for v in ok if smp[v['rid']]['kind'] == k)}/{sum(1 for v in ver if smp[v['rid']]['kind'] == k)}"
                       for k in ("new", "matched")},
           "failures": [{**v, "name": smp[v["rid"]]["name"]} for v in ver if v not in ok]}
    (d / "m3.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: res[k] for k in ("n", "relevant", "M3", "by_field_false", "by_kind")}, ensure_ascii=False))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    (sample if sys.argv[1] == "sample" else score)(sys.argv[2])

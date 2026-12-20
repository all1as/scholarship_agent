"""Assemble the combined local report and check replay without creating an API client."""
import csv
import gzip
import json
from datetime import date
from hashlib import sha256

from .core import Result
from .eligibility import deadline_status, export_csv
from .frozen import dataset
from .kt4 import execute, replay, report
from .metrics import score_extract
from .mini import DEST, REPEATS, Ledger, extraction, load
from .mini_chat import story, source_book
from .observability import Telemetry, digest, encode, traces
from .runner import ROOT, git_state, sha256_file
from .systems.llm_extract import LLMExtract

COMBINED = DEST / "report"


def data(path):
    return json.loads(path.read_text(encoding="utf8"))


def verified(original, restored):
    if len(original) != len(restored):
        raise ValueError("different trace count")
    for a, b in zip(original, restored):
        if a["status"] != b["status"] or digest(a["output"]) != digest(b["output"]):
            raise ValueError("mini replay mismatch " + a["trace_id"])


def replay_combined(dest, target):
    base = dest.parent.parent
    if target == "all":
        replay(base, target)
    else:
        selected = next((g[-1] for g in traces(dest / "spans.jsonl.gz") if g[-1]["trace_id"] == target), None)
        if not selected:
            raise SystemExit("unknown trace_id")
        if selected["system"] != "mini":
            return replay(base, target)
    llm = LLMExtract(client=object(), model=data(dest.parent / "extract.json")["model"])
    _, questions, _, _, catalog = dataset(True)
    qs = {q["id"]: q for q in questions}
    ot = Telemetry()
    n = 0
    dialogs, books = {}, {}
    blobs = load(dest / "responses.json.gz")["blobs"]
    for g in traces(dest / "spans.jsonl.gz"):
        root = g[-1]
        if root["system"] != "mini":
            continue
        key, rep, suite = root["input"]["id"], root["repeat"], root["suite"]
        if target != "all" and (key, rep, suite) != (selected["input"]["id"], selected["repeat"], selected["suite"]):
            continue
        if suite == "B":
            dialogs.setdefault((key, rep), []).append(g)
            continue
        if suite == "A2":
            saved = load(dest.parent / f"A2-{rep}-{key}.gz")
            if any(sha256(text.encode()).hexdigest() != h for h, text in saved["blobs"].items()):
                raise ValueError("snapshot digest mismatch")
            saved["spans"] = g
            result = extraction(ot, llm, None, key, root["input"]["name"], rep, saved)["spans"]
        else:
            inputs = g[0]["input"] if suite != "A1" else None
            tape = [r for r in g if r["name"].startswith("tool.")]
            result, _ = execute(ot, blobs,
                                "mini", suite, key, inputs, rep, tape=tape)
            if tape:
                raise ValueError("extra tool rows")
        verified([root], [result[-1]])
        n += 1
    for (key, rep), groups in dialogs.items():
        if rep not in books:
            books[rep] = source_book(rep, catalog)
        restored = story(ot, llm, None, rep, qs[key], *books[rep], saved=groups)
        verified([g[-1] for g in groups], [g[-1] for g in restored])
        n += len(groups)
    ot.close()
    print("verified mini", n)


def overview(path, by_id, catalog, today):
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        w = csv.writer(file)
        w.writerow(["ID", "Стипендия", "Страна", "Ссылка", "Даты подачи", "Статус дат на " + str(today),
                    "Суммы по снимкам", "P1", "P2", "P3", "Согласие трёх извлечений", "Ручная проверка"])
        for c in catalog:
            sid = c["id"]
            if sid not in by_id:
                continue
            roots = by_id[sid]
            outputs = [r["output"] for r in roots]
            dates = [sorted({fact["date"] for fact in x.get("application_deadlines", [])}) for x in outputs]
            all_dates = sorted({v for values in dates for v in values})
            amounts = []
            for x in outputs:
                a = x.get("amount") or {}
                amount = " ".join(str(a.get(k)) for k in ("value", "currency", "period") if a.get(k) is not None)
                amounts.append(amount or ("полное покрытие" if a.get("full_coverage") else "не указано"))
            profiles = [[x.get("eligibility", {}).get(k, "unknown") for x in outputs] for k in ("P1", "P2", "P3")]
            agree = all(len({encode(v) for v in values}) == 1 for values in [dates, amounts, *profiles])
            ok = all(r["status"] == "ok" for r in roots)
            states = [v[0] if ok and len(set(v)) == 1 else "проверить" for v in profiles]
            check = not agree or not ok or not all_dates or states[-1] in ("unknown", "conditional")
            w.writerow([sid, c["name"], c["country"], c["official_url"],
                        " | ".join(all_dates) or "нет данных",
                        " | ".join(deadline_status(v, today) for v in all_dates) or "unknown",
                        " | ".join(sorted(set(amounts))), *states,
                        "да" if agree and ok else "нет", "да" if check else "сверить с сайтом"])


def assemble():
    labels, qs, pairs, conflicts, catalog = dataset(True)
    base = DEST.parent
    meta = data(base / "meta.json")
    if not meta["full"] or meta["repeats"] != 3:
        raise ValueError("need a complete offline baseline")
    names = {x["id"]: x["name"] for x in catalog}
    COMBINED.mkdir(exist_ok=True)
    by_id = {key: [] for key in labels}
    blobs = {}
    ot = Telemetry()
    overall = []
    today = date.today()
    with gzip.open(COMBINED / "spans.jsonl.gz", "wt", encoding="utf8") as file:
        def emit(group):
            for row in group:
                file.write(encode(row) + "\n")

        for group in traces(base / "spans.jsonl.gz"):
            emit(group)
        for rep in REPEATS:
            batch = []
            raw_results = []
            for key in sorted(labels):
                group = load(DEST / f"A2-{rep}-{key}.gz")["spans"]
                emit(group)
                root = group[-1]
                by_id[key].append(root)
                batch.append(Result(key, root["status"], root["output"], {}))
                raw_results.append(encode(dict(task_id=key, status=root["status"], output=root["output"],
                                               trace_id=root["trace_id"])))
            filename = "results.jsonl" if rep == 1 else f"results-{rep}.jsonl"
            (COMBINED / filename).write_text("\n".join(raw_results) + "\n", encoding="utf8")
            export_csv(COMBINED / f"scholarships-{rep}.csv", batch, names, today)
            overall.append(score_extract(batch, labels)[1])
            for q in qs:
                groups = load(DEST / f"B-{rep}-{q['id']}.gz")
                if len(groups) != len(q["turns"]):
                    raise ValueError("incomplete story")
                for group in groups:
                    emit(group)
            for suite, items, fields in [("A1", catalog, ()), ("A3", conflicts, ("official", "alternative", "field")),
                                         ("A4", pairs, ("name_a", "name_b"))]:
                for item in items:
                    group, _ = execute(ot, blobs, "mini", suite, item["id"], {k: item[k] for k in fields}, rep)
                    emit(group)
    ot.close()
    overview(COMBINED / "scholarships.csv", by_id, catalog, today)
    with gzip.open(COMBINED / "responses.json.gz", "wt", encoding="utf8") as file:
        file.write(encode(dict(blobs=blobs)))
    meta.update(systems=["b1", "notebook", "mini"], mode="combined", extraction=data(DEST / "extract.json"),
                chat=data(DEST / "chat.json"), api_usd=Ledger(DEST / "usage.jsonl").spent,
                overall=overall, mini_git=git_state(),
                mini_code=digest({str(p.relative_to(ROOT)): sha256_file(p) for p in (ROOT / "harness").rglob("*.py")}))
    (COMBINED / "meta.json").write_text(encode(meta), encoding="utf8")
    report(COMBINED)
    aggregate(COMBINED)
    replay_combined(COMBINED, "all")


def aggregate(dest):
    """Public metrics contain only grouped counts, no examples or open text."""
    meta = data(dest / "meta.json")
    metrics = data(dest / "metrics.json")
    rows = [json.loads(line) for line in (dest / "requests.jsonl").read_text(encoding="utf8").splitlines()]
    if len({r["trace_id"] for r in rows}) != len(rows):
        raise ValueError("duplicate trace ID")
    totals = []
    for model in meta["systems"]:
        for rep in REPEATS:
            batch = [r for r in rows if r["system"] == model and r["repeat"] == rep]
            extract = [r for r in batch if r["suite"] == "A2"]
            stories = [r for r in batch if r["suite"] == "B" and "match" in r]
            negatives = [r for r in stories if r["category"] in ("nonexistent", "out_of_domain")]
            if len(extract) != 100 or len(stories) != 120:
                raise ValueError("incomplete evaluation")
            totals.append(dict(system=model, repeat=rep, m4=sum(r["m4"] for r in extract),
                               m5=sum(r["m5"] for r in extract), dangerous=sum(bool(r["danger"]) for r in extract),
                               route=sum(r["match"] for r in stories),
                               negative_routes=[sum(r["match"] for r in negatives), len(negatives)],
                               usd=round(sum(r["cost_usd"] for r in batch), 7)))
    output = dict(traces=len(rows), usd=round(sum(r["cost_usd"] for r in rows), 7),
                  by_repeat=totals, **metrics)
    (dest / "aggregate.json").write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf8")


if __name__ == "__main__":
    assemble()

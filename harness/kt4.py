"""python -m harness.kt4 run | report | replay TRACE_ID"""
import argparse
import gzip
import json
import os
import time
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

from .bench_system import Conversation, RecordedTools, extract, resolve, same_entity
from .core import Budget, BudgetExceeded, Context, Meter, Task
from .frozen import dataset, read_csv
from .metrics import score_extract
from .core import Result
from .observability import Telemetry, digest, encode, traces
from .runner import GT, ROOT, eval_fingerprint, git_state, sha256_file, visible_ids
from .tools import ToolError, Toolbox

DEST = ROOT / "runs" / "kt4"
LIMIT = Budget()
SYSTEMS = ("b1", "notebook")


def size(nb):
    return sum(nb.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
               for table in ("l1_facts", "l2_cards", "sessions", "user_lists"))


def execute(ot, blobs, system, suite, key, inputs, repeat, *, dialog=None, turn=0, tape=None):
    meter = Meter(LIMIT)
    enhanced = system in ("notebook", "mini")
    source = Toolbox(lambda: ctx, allowed_ids={key}) if suite in ("A1", "A2") and tape is None else None
    ctx = Context(tools=RecordedTools(source, ot, blobs, tape), meter=meter)
    status, ttft = "ok", None
    with ot.step("request", {"id": key, "turn": turn}, system=system, suite=suite, repeat=repeat) as root:
        start = time.perf_counter_ns()
        try:
            if suite == "A2":
                status, output = extract(Task(key, "extract", {"scholarship_id": key}), ctx, ot, enhanced)
            elif suite == "A1":
                meter.step()
                page = ctx.tools.fetch(key + "/1.txt")
                output = {"available": True, "page": page.page}
            elif suite in ("A3", "A4"):
                meter.step()
                with ot.step("resolve" if suite == "A3" else "deduplicate", inputs) as step:
                    output = resolve(inputs, enhanced) if suite == "A3" else {
                        "same": same_entity(inputs["name_a"], inputs["name_b"], enhanced)}
                    step.set_attribute("output", encode(output))
            else:
                meter.step()
                before = size(dialog.nb)
                with ot.step("chat", {"question": key, "turn": turn}) as step:
                    output = dialog.answer(inputs, ot, turn)
                    # Non-streaming: first and last byte available together.
                    ttft = (time.perf_counter_ns() - start) / 1e6
                    step.set_attributes({"output": encode(output), "rows_before": before,
                                         "rows_after": size(dialog.nb)})
                if output["behavior"] == "refuse":
                    status = "refused"
            meter.check()
        except ToolError as exc:
            status, output = "error", {"error": exc.code}
        except BudgetExceeded as exc:
            status, output = "budget_exhausted", {**ctx.partial, "limit": exc.limit}
        root.set_attributes(dict(output=encode(output), status=status, steps=meter.steps,
                                 cost_usd=meter.cost_usd, tokens_in=meter.tokens_in, tokens_out=meter.tokens_out,
                                 escalation=output.get("behavior") == "not_found" or status in ("partial", "error", "budget_exhausted")))
        if ttft is not None:
            root.set_attribute("ttft_ms", ttft)
    group = ot.flush_request()
    return group, Result(key, status, output, meter.usage())


def run(dest, full, repeats):
    if full and os.getenv("KT4_OTLP") == "1":
        raise SystemExit("Full traces must remain local")
    labels, questions, pairs, conflicts, catalog = dataset(full)
    dest.mkdir(parents=True, exist_ok=True)
    visible = visible_ids()
    ids = {x["id"] for x in read_csv(GT / "split.csv")}
    names = {x["id"]: x["name"] for x in catalog if x["id"] in visible}
    blobs, books = {}, {}
    ot = Telemetry(dest / "spans.jsonl.gz")
    try:
        for repeat in range(1, repeats + 1):
            for system in SYSTEMS:
                def request(suite, key, inputs=None, **kw):
                    return execute(ot, blobs, system, suite, key, inputs, repeat, **kw)[1]

                for item in catalog:
                    request("A1", item["id"])
                book = {sid: request("A2", sid).output for sid in sorted(ids)}
                books[f"{system}-{repeat}"] = {sid: book[sid] for sid in sorted(visible)}
                for pair in conflicts:
                    request("A3", pair["id"], {k: pair[k] for k in ("official", "alternative", "field")})
                for pair in pairs:
                    request("A4", pair["id"], {k: pair[k] for k in ("name_a", "name_b")})
                for q in questions:
                    dialog = Conversation(names, book, system == "notebook")
                    try:
                        for i, text in enumerate(q["turns"], 1):
                            request("B", q["id"], text, dialog=dialog, turn=i)
                    finally:
                        dialog.nb.db.close()
                print(system, repeat, "done", flush=True)
    finally:
        ot.close()
    with gzip.open(dest / "responses.json.gz", "wt", encoding="utf8") as file:
        file.write(encode(dict(blobs=blobs, books=books, names=names)))
    code = {p.relative_to(ROOT).as_posix(): sha256_file(p) for p in (ROOT / "harness").rglob("*.py")}
    meta = dict(git=git_state(), code_sha256=digest(code), eval=eval_fingerprint(), full=full,
                sealed_sha256=(GT.parent / "heldout/SHA256").read_text().split()[0] if full else None,
                visible_queries_sha256=sha256_file(GT.parent / "queries/visible.jsonl"),
                snapshot_hashes_sha256=digest(sorted(blobs)), lock_sha256=sha256_file(ROOT / "uv.lock"),
                budget=asdict(LIMIT), repeats=repeats, systems=SYSTEMS, model=None, prompt_version=None,
                temperature=None, seed=None, mode="offline", scored_A2=len(labels))
    (dest / "meta.json").write_text(encode(meta), encoding="utf8")
    report(dest)


def report(dest):
    from .dashboard import render
    meta = json.loads((dest / "meta.json").read_text(encoding="utf8"))
    labels, questions, pairs, conflicts, _ = dataset(meta["full"])
    visible = visible_ids()
    gold = {r["id"]: r for r in questions + pairs + conflicts}
    rows, results = [], {}
    examples = []
    for group in traces(dest / "spans.jsonl.gz"):
        root = group[-1]
        key, suite = root["input"]["id"], root["suite"]
        out = root["output"]
        row = dict(id=key, turn=root["input"]["turn"], **{k: root[k] for k in
                   ("system", "repeat", "trace_id", "suite", "ms", "steps", "cost_usd", "status", "escalation")})
        tools = [s for s in group if s["name"].startswith("tool.")]
        row.update(calls=len(tools), errors=sum(s["error"] for s in tools), ttft=root.get("ttft_ms"))
        if suite == "A2":
            row["split"] = "visible" if key in visible else "heldout"
            if key in labels:
                result = Result(key, row["status"], out, {})
                results.setdefault((root["system"], root["repeat"], row["split"]), []).append(result)
                detail = score_extract([result], labels)[0][0]
                row.update(m4=detail["m4"]["correct"], m5=detail["m5"]["correct"], danger=detail["m4"]["danger"])
        elif suite == "A3":
            row.update(match=out["decision"] == gold[key]["expected_resolution"], both=len(out["shown"]) == 2)
        elif suite == "A4":
            row.update(match=out["same"] == gold[key]["same"])
        elif suite == "B":
            q = gold[key]
            if row["turn"] == len(q["turns"]):
                row.update(match=out["behavior"] == q["expected"]["behavior"], category=q["category"])
            chat = next(s for s in group if s["name"] == "chat")
            row.update(growth=chat["rows_after"]-chat["rows_before"], behavior=out["behavior"])
            for s in group:
                if s["name"] == "memory.retrieve":
                    row["hit"] = bool(s["output"])
                if s["name"] == "memory.context":
                    row.update(evicted=bool(s["output"]["cut"]), tokens=s["context_tokens"])
                    if q.get("scholarship_ids"):
                        row["irrelevant"] = bool(set(s["output"]["selected"]) - set(q["scholarship_ids"]))
        if root["repeat"] == 1 and root["system"] in ("notebook", "mini") and (
                row.get("danger") or row.get("category") == "correction_memory" or
                (root["system"] == "mini" and row.get("m4") is False and row["split"] == "visible")):
            examples.append(group)
        rows.append(row)
    scores = [{"system": s, "repeat": r, "split": split, **score_extract(rs, labels)[1]}
              for (s, r, split), rs in results.items()]
    (dest / "examples.json").write_text(json.dumps(examples, ensure_ascii=False, indent=2), encoding="utf8")
    render(dest, rows, scores, meta)


def replay(dest, target):
    meta = json.loads((dest / "meta.json").read_text(encoding="utf8"))
    if "mini" in meta["systems"]:
        from .mini_report import replay_combined
        return replay_combined(dest, target)
    with gzip.open(dest / "responses.json.gz", "rt", encoding="utf8") as file:
        saved = json.load(file)
    ot = Telemetry()
    verified = 0
    dialogs = {}
    questions = {q["id"]: q for q in dataset(meta["full"])[1]}
    if target != "all":
        wanted = next((g[-1] for g in traces(dest / "spans.jsonl.gz") if g[-1]["trace_id"] == target), None)
        if wanted is None:
            raise SystemExit("unknown trace_id")
    for group in traces(dest / "spans.jsonl.gz"):
        root = group[-1]
        key, turn = root["input"]["id"], root["input"]["turn"]
        system, repeat, suite = root["system"], root["repeat"], root["suite"]
        selected = target in ("all", root["trace_id"])
        if not selected and (suite != "B" or key != wanted["input"]["id"] or system != wanted["system"] or repeat != wanted["repeat"]):
            continue
        tape = [r for r in group if r["name"].startswith("tool.")]
        for item in tape:
            if item["name"] == "tool.fetch" and not item["error"]:
                h = item["output"]["sha256"]
                if sha256(saved["blobs"][h].encode()).hexdigest() != h:
                    raise ValueError("recorded snapshot changed")
        inputs, dialog = None, None
        if suite == "B":
            ref = f"{system}-{repeat}"
            if turn == 1:
                dialogs[ref] = Conversation(saved["names"], saved["books"][ref], system == "notebook")
            dialog = dialogs[ref]
            inputs = questions[key]["turns"][turn - 1]
        elif suite in ("A3", "A4"):
            inputs = group[0]["input"]
        new, result = execute(ot, saved["blobs"], system, suite, key, inputs, repeat,
                              dialog=dialog, turn=turn, tape=tape)
        if selected:
            if tape or root["status"] != result.status or digest(root["output"]) != digest(result.output):
                raise ValueError("replay mismatch " + root["trace_id"])
            verified += 1
            if target != "all":
                print(encode(result.output))
                break
        if dialog and turn == len(questions[key]["turns"]):
            dialog.nb.db.close()
    ot.close()
    if not verified:
        raise SystemExit("unknown trace_id")
    print("verified", verified)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["run", "report", "replay", "show"])
    parser.add_argument("trace_id", nargs="?", default="all")
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    path = args.out or (DEST / ("full" if args.full else "public"))
    if args.command == "run":
        run(path, args.full, args.repeats)
    elif args.command == "show":
        trace = next((g for g in traces(path / "spans.jsonl.gz") if g[-1]["trace_id"] == args.trace_id), None)
        if not trace:
            raise SystemExit("unknown trace_id")
        print(json.dumps(trace, ensure_ascii=False, indent=2))
    elif args.command == "report":
        report(path)
    else:
        replay(path, args.trace_id)

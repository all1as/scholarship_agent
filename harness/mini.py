"""Metered mini experiment. Only frozen tasks, local spans and resumable checkpoints."""
import gzip
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from pydantic import ValidationError

from .bench_system import RecordedTools
from .core import Budget, BudgetExceeded, Context, Meter, Task
from .frozen import dataset
from .observability import Telemetry, digest, encode
from .systems.llm_extract import CACHED_PRICES, DEFAULT_MODEL, LLMExtract, PRICES, _error_code
from .tools import ROOT, ToolError, Toolbox

# Модель и каталог задаются окружением: EXTRACT_MODEL=gpt-6.1-terra KT4_RUN=terra. Имя системы в трейсах остаётся
# "mini" (LLM-вариант рядом с b1 и notebook), фактическая модель записана в атрибуте model каждого спана.
MODEL = os.getenv("EXTRACT_MODEL") or DEFAULT_MODEL
DEST = ROOT / "runs/kt4/full" / os.getenv("KT4_RUN", "mini")
LIMIT = 7.50
REPEATS = range(1, 4)
PRICE = PRICES[MODEL]
CACHED = CACHED_PRICES.get(MODEL, PRICE[0])


def cost(inp, out, cached=0):
    return ((inp - cached) * PRICE[0] + cached * CACHED + out * PRICE[1]) / 1e6


class Ledger:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.spent = sum(json.loads(x)["usd"] for x in path.read_text().splitlines()) if path.exists() else 0
        self.pending = 0
        self.stop = False

    def reserve(self, amount):
        with self.lock:
            if self.stop or self.spent + self.pending + amount > LIMIT:
                self.stop = True
                raise SystemExit("Stopped before next request: budget or provider error")
            self.pending += amount

    def charge(self, reserve, usd, item):
        with self.lock:
            self.pending -= reserve
            self.spent += usd
            with self.path.open("a", encoding="utf8") as file:
                file.write(encode(dict(usd=usd, item=item)) + "\n")


class Gateway:
    def __init__(self, ot, client=None, ledger=None, tape=None):
        self.ot, self.client, self.ledger, self.tape = ot, client, ledger, tape

    def __call__(self, ctx, kind, key, version, params):
        schema = params["response_format"]
        limit = 4096 if kind == "extract" else 1100
        params.update(max_completion_tokens=limit, store=False)
        inputs = dict(key=key, messages=params["messages"], seed=params["seed"],
                      reasoning_effort=params["reasoning_effort"], max_completion_tokens=limit,
                      schema_sha=digest(schema.model_json_schema()))
        input_bytes = len(encode(inputs).encode())
        if kind == "answer":
            inputs["messages_sha256"] = digest(inputs.pop("messages"))
        if self.tape is not None:
            row = self.tape.pop(0)
            if row["input"] != inputs or row["prompt_version"] != version:
                raise ValueError("model input mismatch")
            ctx.meter.charge(row["tokens_in"], row["tokens_out"], row["cost_usd"])
            if row["error"]:
                raise ToolError("extract_llm", row["output"]["error"])
            return schema.model_validate(row["output"])
        reserve = cost(input_bytes + len(encode(schema.model_json_schema()).encode()) + 2048, limit)
        self.ledger.reserve(reserve)
        usd = 0
        with self.ot.step("tool." + kind, inputs, model=MODEL, prompt_version=version) as span:
            try:
                raw = self.client.chat.completions.with_raw_response.parse(**params)
                usage = raw.http_response.json()["usage"]
                i, o = usage["prompt_tokens"], usage["completion_tokens"]
                usd = cost(i, o, (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
                ctx.meter.charge(i, o, usd)
                span.set_attributes(dict(tokens_in=i, tokens_out=o, cost_usd=usd))
                result = raw.parse().choices[0].message.parsed
                if result is None:
                    raise ToolError("extract_llm", "invalid_json")
                span.set_attribute("output", encode(result.model_dump()))
                return result
            except ToolError:
                raise
            except Exception as exc:
                status = getattr(exc, "status_code", None)
                if status in (400, 401, 403, 404) or getattr(exc, "code", "") == "insufficient_quota":
                    self.ledger.stop = True
                    raise SystemExit(f"provider refused request: HTTP {status}") from None
                code = "invalid_json" if isinstance(exc, (ValidationError, json.JSONDecodeError)) else _error_code(exc)
                raise ToolError("extract_llm", code) from None
            finally:
                self.ledger.charge(reserve, usd, key)


def save(path, data):
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf8") as file:
        file.write(encode(data))
    tmp.replace(path)


def load(path):
    with gzip.open(path, "rt", encoding="utf8") as file:
        return json.load(file)


def extraction(ot, llm, ledger, sid, name, repeat, saved=None):
    blobs = {} if saved is None else saved["blobs"]
    tape = None if saved is None else [s for s in saved["spans"] if s["name"].startswith("tool.")]
    source = Toolbox(lambda: ctx, allowed_ids={sid}) if tape is None else None
    ctx = Context(RecordedTools(source, ot, blobs, tape), Meter(Budget()))
    ctx.generate = Gateway(ot, llm.client, ledger, tape)
    with ot.step("request", dict(id=sid, turn=0, name=name), system="mini", suite="A2", repeat=repeat,
                 model=MODEL, prompt_version=llm.prompt_sha) as root:
        try:
            with ot.step("extract.validate", sid) as stage:
                status, out = llm.run(Task(sid, "extract", dict(scholarship_id=sid, name=name)), ctx)
                stage.set_attribute("output", encode(out))
            ctx.meter.check()
        except BudgetExceeded as err:
            status, out = "budget_exhausted", {**ctx.partial, "limit": err.limit}
        root.set_attributes(dict(status=status, output=encode(out), escalation=status != "ok",
                                 steps=ctx.meter.steps, tokens_in=ctx.meter.tokens_in,
                                 tokens_out=ctx.meter.tokens_out, cost_usd=ctx.meter.cost_usd))
    if tape:
        raise ValueError("unconsumed tape")
    return dict(spans=ot.flush_request(), blobs=blobs)


def live():
    labels, _, _, _, catalog = dataset(True)
    if os.getenv("OPENAI_BASE_URL") or MODEL not in PRICES:
        raise SystemExit("Expected an OpenAI model with a known price")
    llm = LLMExtract(model=MODEL)
    DEST.mkdir(parents=True, exist_ok=True)
    config = DEST / "extract.json"
    if config.exists() and config.read_text(encoding="utf8") != encode(llm.config()):
        raise SystemExit("configuration changed")
    config.write_text(encode(llm.config()), encoding="utf8")
    ledger = Ledger(DEST / "usage.jsonl")
    names = {r["id"]: r["name"] for r in catalog}

    def task(rep, sid):
        path = DEST / f"A2-{rep}-{sid}.gz"
        if path.exists():
            return
        ot = Telemetry()
        try:
            save(path, extraction(ot, llm, ledger, sid, names[sid], rep))
        finally:
            ot.close()

    with ThreadPoolExecutor(max_workers=5) as pool:
        for rep in REPEATS:
            jobs = [pool.submit(task, rep, sid) for sid in sorted(labels)]
            for n, job in enumerate(as_completed(jobs), 1):
                job.result()
                if n % 10 == 0:
                    print(rep, n, round(ledger.spent, 5), flush=True)


if __name__ == "__main__":
    live()

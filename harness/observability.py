"""OpenTelemetry for the frozen benchmark. No live chat or arbitrary request bodies."""
import gzip
import json
import os
import time
from contextlib import contextmanager
from hashlib import sha256

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode, use_span

from .tools import ToolError


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return sha256(encode(value).encode()).hexdigest()


class Telemetry:
    def __init__(self, path=None):
        self.provider = TracerProvider(resource=Resource.create({"service.name": "scholarship-eval"}))
        self.origin = time.time_ns() - time.perf_counter_ns()
        self.buffer = InMemorySpanExporter()
        self.provider.add_span_processor(SimpleSpanProcessor(self.buffer))
        if path and os.getenv("KT4_OTLP") == "1":
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
            self.provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        self.tracer = self.provider.get_tracer("harness.kt4")
        self.file = gzip.open(path, "wt", encoding="utf8") if path else None

    @contextmanager
    def step(self, name, inputs, **attributes):
        span = self.tracer.start_span(name, start_time=self.origin + time.perf_counter_ns())
        with use_span(span, record_exception=False, set_status_on_exception=False):
            span.set_attributes({"input": encode(inputs), "model": "none", "prompt_version": "none",
                                 "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, **attributes})
            try:
                yield span
            except Exception as error:
                span.set_status(StatusCode.ERROR)
                span.set_attribute("output", encode({"error": error.code if isinstance(error, ToolError)
                                                      else type(error).__name__}))
                raise
            finally:
                span.end(end_time=self.origin + time.perf_counter_ns())

    def flush_request(self):
        spans = self.buffer.get_finished_spans()
        self.buffer.clear()
        rows = []
        for span in spans:
            attrs = dict(span.attributes)
            for key in ("input", "output"):
                if key in attrs:
                    attrs[key] = json.loads(attrs[key])
            row = dict(trace_id=f"{span.context.trace_id:032x}", span_id=f"{span.context.span_id:016x}",
                       parent=f"{span.parent.span_id:016x}" if span.parent else None,
                       name=span.name, start_ns=span.start_time, ms=(span.end_time-span.start_time)/1e6,
                       error=span.status.status_code == StatusCode.ERROR, **attrs)
            rows.append(row)
            if self.file:
                self.file.write(encode(row) + "\n")
        return rows

    def close(self):
        if self.file:
            self.file.close()
        self.provider.shutdown()


def traces(path):
    group = []
    with gzip.open(path, "rt", encoding="utf8") as file:
        for line in file:
            row = json.loads(line)
            group.append(row)
            if not row["parent"]:
                if any(r["trace_id"] != row["trace_id"] for r in group):
                    raise ValueError("mixed traces")
                yield group
                group = []
    if group:
        raise ValueError("incomplete trace")

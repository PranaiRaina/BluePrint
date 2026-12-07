"""Benchmark: does PDF ingestion stall the event loop for everyone else?

Drives the real FastAPI app in-process (httpx ASGITransport, one event loop,
exactly like a single uvicorn worker). While N uploads run, a probe hits
GET /health every 20ms and a heartbeat task measures how late the loop wakes.

Real work: pymupdf4llm conversion, Presidio/spaCy redaction, chunking.
Stubbed (fixed latencies, so runs are comparable and offline):
  - Supabase storage upload + duplicate check  -> blocking, STORAGE_S / DEDUP_S
  - Embedding + pgvector insert (add_texts)     -> blocking, EMBED_S
  - Gemini calls (holdings, metadata, summaries) -> async,   LLM_S each
The stubs keep the real calls' sync/async shape - that shape is the thing
being measured.

    uv run python scripts/bench_upload_event_loop.py
    uv run python scripts/bench_upload_event_loop.py --pages 20 --uploads 4
"""

import argparse
import asyncio
import os
import statistics
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402
import pymupdf  # noqa: E402

from Auth.dependencies import get_current_user  # noqa: E402
from ManagerAgent import api  # noqa: E402
from RAG_PIPELINE.src import ingestion  # noqa: E402
from RAG_PIPELINE.src.doc_metadata import DocumentMetadata  # noqa: E402

FIXTURE = "tests/fixtures/specimen_bank_statement_mar2025.pdf"

STORAGE_S = 0.15  # Supabase Storage PUT of a statement-sized PDF
DEDUP_S = 0.08    # one PostgREST round trip
EMBED_S = 0.40    # batch embed + insert
LLM_S = 0.50      # one Gemini call


def build_pdf(pages: int) -> bytes:
    """A statement of `pages` pages, made by repeating the fixture."""
    src = pymupdf.open(FIXTURE)
    out = pymupdf.open()
    for _ in range(pages):
        out.insert_pdf(src)
    return out.tobytes()


# --- stubs ------------------------------------------------------------------

class _Query:
    def __getattr__(self, _name):
        return lambda *a, **k: self

    def execute(self):
        time.sleep(DEDUP_S)
        return SimpleNamespace(data=[])


class FakeSupabase:
    def table(self, _name):
        return _Query()

    @property
    def storage(self):
        def upload(**_kw):
            time.sleep(STORAGE_S)

        return SimpleNamespace(from_=lambda _b: SimpleNamespace(upload=upload))


class FakeVectorStore:
    def add_texts(self, texts, metadatas):
        time.sleep(EMBED_S)


async def fake_llm_list(*_a, **_k):
    await asyncio.sleep(LLM_S)
    return []


async def fake_metadata(_text):
    await asyncio.sleep(LLM_S)
    return DocumentMetadata(doc_type="bank_statement", issuer="Specimen Bank")


async def fake_summaries(chunks, _meta):
    await asyncio.sleep(LLM_S)
    return ["summary"] * len(chunks)


# --- measurement --------------------------------------------------------------

def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


async def run(pdf: bytes, uploads: int) -> dict:
    transport = httpx.ASGITransport(app=api.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        done = asyncio.Event()
        lags, health = [], []

        async def heartbeat():
            tick = 0.005
            while not done.is_set():
                t = time.perf_counter()
                await asyncio.sleep(tick)
                lags.append((time.perf_counter() - t - tick) * 1000)

        async def probe():
            # Latency is measured from when the request was *due*, not from
            # when the coroutine got to run. A blocked loop delays the send
            # itself; timing from the send hides exactly the stall we're after
            # (coordinated omission).
            interval = 0.02
            start = time.perf_counter()
            k = 0
            while not done.is_set():
                due = start + k * interval
                await asyncio.sleep(max(0.0, due - time.perf_counter()))
                r = await client.get("/health")
                assert r.status_code == 200
                health.append((time.perf_counter() - due) * 1000)
                k += 1
                # Requests that came due during a stall were never sent; a
                # client would have queued them, so charge each its wait.
                behind = int((time.perf_counter() - start) / interval) - k
                for j in range(max(0, behind)):
                    health.append((time.perf_counter() - (start + (k + j) * interval)) * 1000)
                k += max(0, behind)

        async def upload(i):
            t = time.perf_counter()
            r = await client.post(
                "/v1/agent/upload",
                files={"file": (f"stmt_{i}.pdf", pdf, "application/pdf")},
            )
            assert r.status_code == 200, r.text
            return time.perf_counter() - t

        hb, pr = asyncio.create_task(heartbeat()), asyncio.create_task(probe())
        await asyncio.sleep(0.2)  # baseline ticks before load
        t0 = time.perf_counter()
        per_upload = await asyncio.gather(*(upload(i) for i in range(uploads)))
        wall = time.perf_counter() - t0
        done.set()
        await asyncio.gather(hb, pr)

    return {
        "wall_s": wall,
        "upload_mean_s": statistics.mean(per_upload),
        "loop_lag_max_ms": max(lags),
        "loop_lag_p99_ms": pct(lags, 99),
        "health_p50_ms": pct(health, 50),
        "health_p99_ms": pct(health, 99),
        "health_max_ms": max(health),
        "health_samples": len(health),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=20)
    ap.add_argument("--uploads", type=int, default=4)
    ap.add_argument("--runs", type=int, default=3)
    args = ap.parse_args()

    pdf = build_pdf(args.pages)
    api.app.dependency_overrides[get_current_user] = lambda: {"sub": "bench-user"}
    ingestion.get_analyzer()  # cold spaCy load is one-off; keep it out of the numbers

    with tempfile.TemporaryDirectory() as _, \
         patch.object(api, "supabase", FakeSupabase()), \
         patch.object(ingestion, "get_supabase_client", FakeSupabase), \
         patch.object(ingestion, "get_vectorstore", FakeVectorStore), \
         patch.object(ingestion, "extract_holdings_from_text", fake_llm_list), \
         patch.object(ingestion, "extract_document_metadata", fake_metadata), \
         patch.object(ingestion, "summarize_chunks", fake_summaries):
        asyncio.run(run(pdf, 1))  # warm-up (imports, first-call caches)
        results = [asyncio.run(run(pdf, args.uploads)) for _ in range(args.runs)]

    print(f"\n{args.pages}-page statement x {args.uploads} concurrent uploads, "
          f"median of {args.runs} runs\n")
    for key in results[0]:
        vals = [r[key] for r in results]
        print(f"  {key:<18} {statistics.median(vals):>10.1f}")


if __name__ == "__main__":
    main()

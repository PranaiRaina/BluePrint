"""Benchmark: wall time of the LLM stages of ingestion.

process_pdf_scoped makes three kinds of Gemini call after redaction:
holdings extraction, document metadata, and one summary call per
SUMMARY_BATCH_SIZE chunks. This measures how long ingestion takes end to end
when only those calls cost anything.

Conversion/redaction is replaced by precomputed markdown (real pymupdf4llm
output of an N-page statement) and storage/DB/embedding are free, so the
number reflects the LLM critical path alone.

    uv run python scripts/bench_ingest_llm_path.py              # stubbed, LLM_S per call
    uv run python scripts/bench_ingest_llm_path.py --live       # real Gemini (uses GOOGLE_API_KEY)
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

import pymupdf  # noqa: E402

from RAG_PIPELINE.src import chunk_summary, ingestion  # noqa: E402
from RAG_PIPELINE.src.chunking import count_tokens, split_markdown  # noqa: E402
from RAG_PIPELINE.src.convert import to_markdown  # noqa: E402
from RAG_PIPELINE.src.doc_metadata import DocumentMetadata  # noqa: E402

FIXTURE = "tests/fixtures/specimen_bank_statement_mar2025.pdf"
LLM_S = 2.0  # one Gemini call; structured output on a 25-chunk batch is often more


def statement_markdown(pages: int) -> str:
    src = pymupdf.open(FIXTURE)
    out = pymupdf.open()
    for _ in range(pages):
        out.insert_pdf(src)
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        path = tmp.name
    try:
        out.save(path)
        return to_markdown(path)
    finally:
        os.remove(path)


class _Query:
    def __getattr__(self, _name):
        return lambda *a, **k: self

    def execute(self):
        return SimpleNamespace(data=[])


class _Supabase:
    def table(self, _name):
        return _Query()


class _VectorStore:
    def add_texts(self, texts, metadatas):
        pass


async def stub_holdings(_text):
    await asyncio.sleep(LLM_S)
    return [{"ticker": "AAPL", "asset_name": "Apple", "quantity": 1, "price": 1}]


async def stub_metadata(_text):
    await asyncio.sleep(LLM_S)
    return DocumentMetadata(doc_type="bank_statement", issuer="Specimen Bank",
                            period_start_ym=202503, period_end_ym=202503)


async def stub_batch(chunks, _meta):
    await asyncio.sleep(LLM_S)
    return ["summary"] * len(chunks)


async def ingest_once(md: str) -> float:
    with patch.object(ingestion, "_convert_and_redact",
                      lambda _b: (md, count_tokens(md), md)):
        t = time.perf_counter()
        result = await ingestion.process_pdf_scoped("s.pdf", os.urandom(16), "bench")
        elapsed = time.perf_counter() - t
    assert result.startswith("Successfully processed"), result
    return elapsed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, nargs="+", default=[1, 20, 50])
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--live", action="store_true", help="call real Gemini")
    args = ap.parse_args()

    stubs = [
        patch.object(ingestion, "get_supabase_client", _Supabase),
        patch.object(ingestion, "get_vectorstore", _VectorStore),
        patch("ManagerAgent.holdings_db.upsert_holding", lambda *_a, **_k: None),
    ]
    if not args.live:
        stubs += [
            patch.object(ingestion, "extract_holdings_from_text", stub_holdings),
            patch.object(ingestion, "extract_document_metadata", stub_metadata),
            patch.object(chunk_summary, "_summarize_batch", stub_batch),
        ]
    for s in stubs:
        s.start()

    mode = "live Gemini" if args.live else f"stubbed, {LLM_S:.1f}s per LLM call"
    print(f"\nLLM critical path of ingestion ({mode}), median of {args.runs} runs\n")
    print(f"  {'pages':>5} {'chunks':>6} {'batches':>7} {'wall_s':>8}  runs")
    for pages in args.pages:
        md = statement_markdown(pages)
        n = len(split_markdown(md))
        batches = -(-n // chunk_summary.SUMMARY_BATCH_SIZE)
        runs = [asyncio.run(ingest_once(md)) for _ in range(args.runs)]
        print(f"  {pages:>5} {n:>6} {batches:>7} {statistics.median(runs):>8.2f}  "
              + " ".join(f"{r:.2f}" for r in runs))


if __name__ == "__main__":
    main()

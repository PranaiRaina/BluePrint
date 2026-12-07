"""Ingestion's LLM calls run concurrently where they are independent.

- Summary batches: concurrent up to SUMMARY_MAX_CONCURRENCY, output still in
  chunk order (a misaligned summary is embedded permanently against the wrong
  chunk), and one failed batch falls back without sinking the others.
- Holdings extraction does not wait for metadata + summaries, or vice versa.

The batch wall-time bound uses LLM_S-sized sleeps with generous slack; a
sequential implementation misses it by whole multiples of LLM_S. The
holdings/metadata overlap is asserted by event order, which has no timing
slack to tune.
"""

import asyncio
import random
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from RAG_PIPELINE.src import chunk_summary, ingestion
from RAG_PIPELINE.src.chunk_summary import (
    SUMMARY_BATCH_SIZE,
    SUMMARY_MAX_CONCURRENCY,
    fallback_summary,
    summarize_chunks,
)
from RAG_PIPELINE.src.doc_metadata import DocumentMetadata

LLM_S = 0.2
META = DocumentMetadata(doc_type="bank_statement", issuer="Specimen Bank",
                        period_start_ym=202503, period_end_ym=202503)


def _chunks(batches: int) -> list[str]:
    return [f"chunk-{i}" for i in range(batches * SUMMARY_BATCH_SIZE)]


@pytest.mark.asyncio
async def test_summaries_stay_aligned_when_batches_finish_out_of_order():
    async def batch(chunks, _meta):
        await asyncio.sleep(random.uniform(0, LLM_S))  # finish in any order
        return [f"summary of {c}" for c in chunks]

    chunks = _chunks(4)
    with patch.object(chunk_summary, "_summarize_batch", batch):
        out = await summarize_chunks(chunks, META)

    assert out == [f"summary of {c}" for c in chunks]


@pytest.mark.asyncio
async def test_batches_run_concurrently_up_to_the_limit():
    in_flight = peak = 0

    async def batch(chunks, _meta):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(LLM_S)
        in_flight -= 1
        return ["s"] * len(chunks)

    batches = SUMMARY_MAX_CONCURRENCY * 2
    with patch.object(chunk_summary, "_summarize_batch", batch):
        t = time.perf_counter()
        await summarize_chunks(_chunks(batches), META)
        elapsed = time.perf_counter() - t

    assert peak == SUMMARY_MAX_CONCURRENCY
    # Two rounds, not `batches` sequential calls.
    assert elapsed < 3 * LLM_S, f"{elapsed:.2f}s for {batches} batches"


@pytest.mark.asyncio
async def test_one_failed_batch_falls_back_without_sinking_the_rest():
    async def batch(chunks, _meta):
        await asyncio.sleep(0)
        if chunks[0] == f"chunk-{SUMMARY_BATCH_SIZE}":  # second batch
            raise ValueError("count mismatch")
        return [f"summary of {c}" for c in chunks]

    chunks = _chunks(3)
    with patch.object(chunk_summary, "_summarize_batch", batch):
        out = await summarize_chunks(chunks, META)

    n = SUMMARY_BATCH_SIZE
    assert out[:n] == [f"summary of {c}" for c in chunks[:n]]
    assert out[n : 2 * n] == [fallback_summary(META)] * n
    assert out[2 * n :] == [f"summary of {c}" for c in chunks[2 * n :]]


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


@pytest.mark.asyncio
async def test_holdings_extraction_overlaps_metadata_and_summaries():
    staged = []
    events = []

    async def holdings(_text):
        events.append("holdings start")
        await asyncio.sleep(LLM_S)
        events.append("holdings end")
        return [{"ticker": "AAPL", "asset_name": "Apple", "quantity": 1, "price": 1}]

    async def metadata(_text):
        events.append("metadata start")
        await asyncio.sleep(LLM_S)
        events.append("metadata end")
        return META

    async def batch(chunks, _meta):
        await asyncio.sleep(LLM_S)
        return ["s"] * len(chunks)

    text = "# Statement\n\nRent 1200\n\nSalary 4000"
    with patch.object(ingestion, "_convert_and_redact", lambda _b: (text, 10, text)), \
         patch.object(ingestion, "get_supabase_client", _Supabase), \
         patch.object(ingestion, "get_vectorstore", _VectorStore), \
         patch.object(ingestion, "extract_holdings_from_text", holdings), \
         patch.object(ingestion, "extract_document_metadata", metadata), \
         patch.object(chunk_summary, "_summarize_batch", batch), \
         patch("ManagerAgent.holdings_db.upsert_holding",
               lambda user_id, item: staged.append((user_id, item))):
        result = await ingestion.process_pdf_scoped("s.pdf", b"%PDF", "user-1")

    assert result.startswith("Successfully processed"), result
    assert staged and staged[0][1]["status"] == "pending"
    # Ordering, not wall time. Two calls overlap only if each starts before
    # the other ends; sequential code satisfies one of these, never both.
    assert events.index("holdings start") < events.index("metadata end"), events
    assert events.index("metadata start") < events.index("holdings end"), events

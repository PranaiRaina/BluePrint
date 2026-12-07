"""PDF ingestion must not run blocking work on the event loop.

process_pdf_scoped is a coroutine on the server's single event loop. pymupdf
conversion, Presidio/spaCy redaction and supabase-py's synchronous HTTP calls
each take hundreds of ms to seconds; run inline they freeze every other request
on the worker - in-flight SSE chat streams included - for that long.

Each blocking stage is stubbed with a time.sleep. If any of them runs on the
loop, a heartbeat task sees a gap of at least that sleep.

Full-size numbers: scripts/bench_upload_event_loop.py.
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from RAG_PIPELINE.src import ingestion
from RAG_PIPELINE.src.doc_metadata import DocumentMetadata

BLOCK_S = 0.3
MAX_LAG_S = 0.1


def _block(result=None):
    def fn(*_a, **_k):
        time.sleep(BLOCK_S)
        return result

    return fn


class _Query:
    def __getattr__(self, _name):
        return lambda *a, **k: self

    def execute(self):
        time.sleep(BLOCK_S)
        return SimpleNamespace(data=[])


class _Supabase:
    def table(self, _name):
        return _Query()


class _VectorStore:
    add_texts = staticmethod(_block())


async def _holdings(_text):
    return [{"ticker": "AAPL", "asset_name": "Apple", "quantity": 1, "price": 1}]


async def _metadata(_text):
    return DocumentMetadata(doc_type="bank_statement", issuer="Specimen Bank")


async def _summaries(chunks, _meta):
    return ["s"] * len(chunks)


@pytest.mark.asyncio
async def test_process_pdf_scoped_keeps_event_loop_responsive():
    lags = []
    done = asyncio.Event()

    async def heartbeat():
        tick = 0.01
        while not done.is_set():
            t = time.perf_counter()
            await asyncio.sleep(tick)
            lags.append(time.perf_counter() - t - tick)

    with patch.object(ingestion, "get_supabase_client", _Supabase), \
         patch.object(ingestion, "get_vectorstore", _VectorStore), \
         patch.object(ingestion, "to_markdown", _block("# Statement\n\nBalance 100")), \
         patch.object(ingestion, "remove_pii", _block("# Statement\n\nBalance 100")), \
         patch.object(ingestion, "extract_holdings_from_text", _holdings), \
         patch.object(ingestion, "extract_document_metadata", _metadata), \
         patch.object(ingestion, "summarize_chunks", _summaries), \
         patch("ManagerAgent.holdings_db.upsert_holding", _block()):
        hb = asyncio.create_task(heartbeat())
        result = await ingestion.process_pdf_scoped("s.pdf", b"%PDF", "user-1")
        done.set()
        await hb

    assert result.startswith("Successfully processed"), result
    assert max(lags) < MAX_LAG_S, (
        f"event loop stalled {max(lags) * 1000:.0f}ms during ingestion - a "
        f"blocking call in process_pdf_scoped is running on the loop instead "
        f"of through asyncio.to_thread"
    )

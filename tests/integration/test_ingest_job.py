"""The ingest job against a real Postgres: done, skipped, failed, retried, never lost or doubled."""

from typing import Literal

import pytest
from arq import Retry
from pydantic import BaseModel
from sqlalchemy import func, select

from stw_guide.config import Settings
from stw_guide.db.ingest_jobs import IngestRepository
from stw_guide.db.models import (
    Chunk,
    Document,
    EmbeddingCache,
    IngestItem,
    IngestJob,
    ParseFailure,
)
from stw_guide.db.session import make_engine, make_sessionmaker
from stw_guide.ingest.embed import FakeEmbedder
from stw_guide.llm.gateway import FakeLLM, LLMError, LLMGateway
from stw_guide.workers.ingest import Pace, ingest_document

GOOD = '{"kind": "circular", "topics": ["fees"]}'


class Notice(BaseModel):
    kind: Literal["circular", "guideline"]
    topics: list[str]


async def no_sleep(seconds: float) -> None:
    pass


@pytest.fixture
async def world(database_url, tmp_path):
    """A clean database, three files on disk, and everything a job finds in its ctx."""
    settings = Settings(app_env="ci", database_url=database_url, _env_file=None)
    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)

    async with sessionmaker() as session:
        for table in (Document, ParseFailure, IngestJob):
            await session.execute(table.__table__.delete())
        await session.commit()

    (tmp_path / "fees.md").write_text(
        "# Fee rules\n\nFees change in 2024.",
        encoding="utf-8",
    )
    (tmp_path / "broken.pdf").write_bytes(b"this is not a pdf")

    def record(name: str, **changes) -> dict:
        base = {
            "url": f"https://x.test/{name}",
            "source": "x",
            "licence": "CC BY 4.0",
            "via": "http",
            "path": str(tmp_path / name),
            "sha256": "0" * 64,
            "status": "downloaded",
        }
        return base | changes

    llm = FakeLLM()
    ctx = {
        "settings": settings,
        "sessionmaker": sessionmaker,
        "http": None,
        "pace": Pace(6000, sleep=no_sleep),
        "gateway": LLMGateway([llm], sleep=no_sleep),
        "extract": {
            "schema": Notice,
            "prompt": "Fill.",
            "version": "extract_v1",
            "chars": 2000,
        },
    }

    async def queue(*records: dict) -> tuple[str, list[int]]:
        async with sessionmaker() as session:
            return await IngestRepository(session).create(list(records))

    async def item(item_id: int) -> IngestItem:
        async with sessionmaker() as session:
            return await session.get(IngestItem, item_id)

    async def count(table) -> int:
        async with sessionmaker() as session:
            return await session.scalar(select(func.count()).select_from(table))

    yield {
        "ctx": ctx,
        "llm": llm,
        "record": record,
        "queue": queue,
        "item": item,
        "count": count,
    }

    await engine.dispose()


async def test_known_urls_excludes_urls_from_previous_jobs(world):
    first_url = world["record"]("first.pdf")
    second_url = world["record"]("second.pdf")

    await world["queue"](first_url)

    async with world["ctx"]["sessionmaker"]() as session:
        repo = IngestRepository(session)
        known_urls = await repo.known_urls()

    assert first_url["url"] in known_urls
    assert second_url["url"] not in known_urls


async def test_a_poison_message_goes_to_the_dead_letter_list_without_retries(world):
    ctx = world["ctx"]

    by_hand = world["record"](
        "not-on-this-machine.pdf",
        via="manual",
    )
    job_id, (broken, missing) = await world["queue"](
        world["record"]("broken.pdf"),
        by_hand,
    )

    assert await ingest_document(ctx, broken) == "failed"
    assert await ingest_document(ctx, missing) == "failed"

    assert (await world["item"](broken)).error.startswith("parse: ")
    assert "Downloaded manually" in (await world["item"](missing)).error

    assert await world["count"](ParseFailure) == 1
    assert await world["count"](Document) == 0

    async with ctx["sessionmaker"]() as session:
        repo = IngestRepository(session)
        progress = await repo.progress(job_id)

        assert progress["status"] == "finished"
        assert progress["counts"]["failed"] == 2
        assert {entry["attempts"] for entry in progress["dead_letter"]} == {1}

        assert len(await repo.known_ids()) == 1
        assert len(await repo.failed_records()) == 2


async def test_a_temporary_failure_is_retried_and_only_then_given_up(world):
    ctx, llm = world["ctx"], world["llm"]

    _, (item_id,) = await world["queue"](world["record"]("fees.md"))

    llm.script = [LLMError("HTTP 429: slow down", retryable=False)] * 3

    with pytest.raises(Retry):
        await ingest_document(ctx, item_id)

    waiting = await world["item"](item_id)

    assert (waiting.status, waiting.attempts) == ("queued", 1)
    assert "429" in waiting.error
    assert await world["count"](Document) == 1

    async with ctx["sessionmaker"]() as session:
        assert await IngestRepository(session).open_item_ids() == [item_id]

    with pytest.raises(Retry):
        await ingest_document(ctx, item_id)

    assert await ingest_document(ctx, item_id) == "failed"

    assert "gave up after 3 tries" in (await world["item"](item_id)).error

    _, (later,) = await world["queue"](world["record"]("fees.md"))

    llm.script = [GOOD]
    ctx["gateway"] = LLMGateway([llm], sleep=no_sleep)

    assert await ingest_document(ctx, later) == "done"
    assert await world["count"](Document) == 1


async def test_a_document_that_keeps_killing_the_worker_is_given_up(world):
    ctx = world["ctx"]

    _, (item_id,) = await world["queue"](world["record"]("fees.md"))

    async with ctx["sessionmaker"]() as session:
        item = await session.get(IngestItem, item_id)
        item.status, item.attempts = "running", 3
        await session.commit()

    assert await ingest_document(ctx, item_id) == "failed"

    assert "never finished" in (await world["item"](item_id)).error

    assert await world["count"](Document) == 0


async def test_failed_records_includes_parsed_documents_without_successful_retry(world):
    ctx = world["ctx"]
    record = world["record"]("parsed-but-not-extracted.pdf")
    record["sha256"] = "1" * 64

    from stw_guide.ingest.store import document_id

    async with ctx["sessionmaker"]() as session:
        session.add(
            Document(
                external_id=document_id(record["sha256"]),
                title="Parsed document",
                source_url=record["url"],
                licence=record["licence"],
                doc_type="guideline",
                sha256=record["sha256"],
                metadata_={},
            )
        )

        job_id, _ = await IngestRepository(session).create([record])
        item = await session.scalar(
            select(IngestItem).where(IngestItem.job_id == job_id)
        )
        item.status = "failed"
        await session.commit()

    async with ctx["sessionmaker"]() as session:
        failed = await IngestRepository(session).failed_records()

    assert [item["url"] for item in failed] == [record["url"]]


async def test_failed_records_excludes_items_recovered_by_later_success(world):
    ctx = world["ctx"]
    record = world["record"]("recovered.pdf")

    async with ctx["sessionmaker"]() as session:
        failed_job, _ = await IngestRepository(session).create([record])
        failed_item = await session.scalar(
            select(IngestItem).where(IngestItem.job_id == failed_job)
        )
        failed_item.status = "failed"

        success_job, _ = await IngestRepository(session).create([record])
        success_item = await session.scalar(
            select(IngestItem).where(IngestItem.job_id == success_job)
        )
        success_item.status = "done"
        await session.commit()

    async with ctx["sessionmaker"]() as session:
        failed = await IngestRepository(session).failed_records()

    assert failed == []


async def test_the_job_cuts_chunks_even_when_extraction_fails_and_updates_them_later(
    world,
):
    ctx, llm = world["ctx"], world["llm"]
    _, (first,) = await world["queue"](world["record"]("fees.md"))
    llm.script = ["not json"] * 3
    assert await ingest_document(ctx, first) == "failed"
    assert (await world["item"](first)).error.startswith("extract: ")
    chunks = await world["count"](Chunk)
    assert chunks >= 1

    _, (again,) = await world["queue"](world["record"]("fees.md"))
    llm.script = [GOOD]
    assert await ingest_document(ctx, again) == "done"
    async with ctx["sessionmaker"]() as session:
        chunk = await session.scalar(select(Chunk))
    assert chunk.metadata_["kind"] == "circular" and chunk.page_no == 1
    assert await world["count"](Chunk) == chunks


async def test_ingest_embeds_chunks_and_caches_vectors(world):
    ctx = world["ctx"]
    llm = world["llm"]
    llm.script = [GOOD]
    embedder = FakeEmbedder(dims=64)
    ctx["embedder"] = embedder

    _, (item_id,) = await world["queue"](world["record"]("fees.md"))

    result = await ingest_document(ctx, item_id)
    item = await world["item"](item_id)
    assert result == "done", f"Worker error: {item.error}"

    assert embedder.calls > 0
    assert embedder.texts

    async with ctx["sessionmaker"]() as session:
        cached = await session.scalar(select(func.count()).select_from(EmbeddingCache))

    assert cached > 0

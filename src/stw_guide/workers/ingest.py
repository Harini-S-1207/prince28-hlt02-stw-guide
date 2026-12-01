"""One job = one document: get the file, parse it, extract its record, store everything."""

import asyncio
import hashlib
import logging
import re
import tempfile
import time
from pathlib import Path

import httpx
from arq import Retry
from sqlalchemy import select

from stw_guide.db.models import Document, IngestItem
from stw_guide.ingest.fetch import (
    RETRYABLE,
    HostGate,
    Robots,
    Source,
    fetch_one,
)
from stw_guide.ingest.parse import ParseError, parse_file
from stw_guide.ingest.store import document_id, save_document, save_failure
from stw_guide.llm.extract import document_text, extract, save

logger = logging.getLogger("stw_guide.worker")
GITHUB_BLOB = re.compile(r"^https://github\.com/([^/]+/[^/]+)/blob/[^/]+/(.+)$")


class Permanent(Exception):
    """An error that will not be fixed by retrying."""


def plan(
    records,
    done_ids: set[str],
    *,
    known_urls: set[str] | None = None,
    source: str = "",
    limit: int = 0,
):
    todo = []
    seen = set(done_ids)
    seen_urls = set(known_urls or ())

    for record in records:
        if record.get("status") != "downloaded" or (
            source and record.get("source") != source
        ):
            continue

        url = record.get("url", "")
        if url and url in seen_urls:
            continue

        doc_id = document_id(record["sha256"])
        if doc_id in seen:
            continue

        seen.add(doc_id)
        if url:
            seen_urls.add(url)
        todo.append(record)

    return todo[:limit] if limit else todo


def raw_url(record: dict) -> str:
    """Convert a GitHub blob URL into a pinned raw-content URL."""
    match = GITHUB_BLOB.match(record["url"])

    if record.get("via") == "git" and match and record.get("commit"):
        return (
            f"https://raw.githubusercontent.com/"
            f"{match[1]}/{record['commit']}/{match[2]}"
        )

    return record["url"]


def sha256_of(path: Path) -> str:
    """Calculate a file's SHA-256 hash."""
    digest = hashlib.sha256()

    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)

    return digest.hexdigest()


class Pace:
    """Limit model calls per minute across this worker."""

    def __init__(
        self,
        per_minute: float,
        clock=time.monotonic,
        sleep=asyncio.sleep,
    ) -> None:
        if per_minute <= 0:
            raise ValueError("per_minute must be greater than zero")

        self._gap = 60 / per_minute
        self._clock = clock
        self._sleep = sleep
        self._next = 0.0

    async def wait(self) -> None:
        now = self._clock()
        delay = max(0.0, self._next - now)
        self._next = max(now, self._next) + self._gap

        if delay:
            await self._sleep(delay)


async def get_file(
    record: dict,
    folder: Path,
    client: httpx.AsyncClient,
    sleep=asyncio.sleep,
) -> Path:
    """Use the local file if available; otherwise download it."""
    path = Path(record["path"])

    if path.is_file():
        return path

    if record.get("via") == "manual":
        raise Permanent("Downloaded manually: the file is unavailable on this machine")

    source = Source(
        raw_url(record),
        record["source"],
        record.get("licence") or "unknown",
    )

    result = await fetch_one(
        client,
        source,
        root=folder,
        raw_dir=folder / "raw",
        robots=Robots(client),
        gate=HostGate(0.5, sleep),
        slots=asyncio.Semaphore(1),
        max_attempts=2,
        sleep=sleep,
    )

    if result["status"] == "downloaded":
        return folder / result["path"]

    problem = f"download {result['status']}: {result.get('error', '')}"

    if result["status"] == "blocked" or result.get("http_status") not in {
        None,
        *RETRYABLE,
    }:
        raise Permanent(problem)

    raise RuntimeError(problem)


async def process(
    ctx: dict,
    item: IngestItem,
) -> tuple[str, int]:
    """Process an item without holding a database session during model calls."""
    record = dict(item.record)

    with tempfile.TemporaryDirectory() as folder:
        path = await get_file(
            record,
            Path(folder),
            ctx["http"],
        )

        record["sha256"] = await asyncio.to_thread(sha256_of, path)
        doc_id = document_id(record["sha256"])

        async with ctx["sessionmaker"]() as session:
            document = await session.scalar(
                select(Document).where(Document.external_id == doc_id)
            )
            status = "skipped"

            if document is None:
                try:
                    parsed = await asyncio.to_thread(parse_file, path)
                except ParseError as error:
                    await save_failure(session, record, error)
                    raise Permanent(f"parse: {error.reason}") from error

                await save_document(session, record, parsed)
                await session.commit()

                status = "done"
                document = await session.scalar(
                    select(Document).where(Document.external_id == doc_id)
                )

            if document is None:
                raise RuntimeError("document was not available after saving")

            document_id_value = document.id
            title = document.title
            pages = int(document.metadata_.get("pages", 0))
            note = document.metadata_.get("extract") or {}

        task = ctx.get("extract")

        if task and (note.get("prompt") != task["version"] or "error" in note):
            await ctx["pace"].wait()

            async with ctx["sessionmaker"]() as session:
                document = await session.get(Document, document_id_value)

                if document is None:
                    raise RuntimeError("document disappeared before text extraction")

                text = await document_text(
                    session,
                    document,
                    task["chars"],
                )

            # No database session is open during the LLM call.
            result = await extract(
                ctx["gateway"],
                task["schema"],
                task["prompt"],
                task["version"],
                title,
                text,
            )

            async with ctx["sessionmaker"]() as session:
                document = await session.get(Document, document_id_value)

                if document is None:
                    raise RuntimeError("document disappeared before extraction save")

                await save(
                    session,
                    document,
                    result,
                    task["version"],
                )

            if result.record is None:
                raise Permanent(f"extract: {result.errors[-1][:200]}")

            status = "done"

        return status, pages


async def ingest_document(ctx: dict, item_id: int) -> str:
    """ARQ job function: process one document with persistent retry tracking."""
    max_tries = ctx["settings"].ingest_max_tries

    async with ctx["sessionmaker"]() as session:
        item = await session.get(IngestItem, item_id)

        if item is None or item.status not in ("queued", "running"):
            return "ignored"

        if item.attempts >= max_tries:
            item.status = "failed"
            item.error = f"gave up: started {item.attempts} times and never finished"
            await session.commit()
            return "failed"

        item.status = "running"
        item.attempts += 1
        attempt = item.attempts
        record = dict(item.record)
        await session.commit()
    pages = 0
    status = "failed"

    try:
        # Pass a detached copy of the item data; process opens its own sessions.
        item_data = IngestItem(id=item_id, record=record)
        status, pages = await process(ctx, item_data)

    except Permanent as error:
        status = "failed"
        reason = str(error)[:500]

    except asyncio.CancelledError:
        reason = "job cancelled, likely due to ARQ timeout"

        async def restore_item():
            async with ctx["sessionmaker"]() as session:
                item = await session.get(IngestItem, item_id)

                if item is None:
                    return

                if attempt >= max_tries:
                    item.status = "failed"
                    item.error = f"gave up after {attempt} tries: {reason}"
                else:
                    item.status = "queued"
                    item.error = reason

                await session.commit()

        await asyncio.shield(restore_item())
        logger.warning("item %s cancelled; database status restored", item_id)
        raise

    except Exception as error:
        reason = f"{type(error).__name__}: {error}"[:500]

        async with ctx["sessionmaker"]() as session:
            item = await session.get(IngestItem, item_id)

            if item is None:
                return "ignored"

            if attempt >= max_tries:
                item.status = "failed"
                item.error = f"gave up after {attempt} tries: {reason}"
                await session.commit()
            else:
                item.status = "queued"
                item.error = f"try {attempt} failed: {reason}"
                await session.commit()

                logger.warning(
                    "item %s will be retried: %s",
                    item_id,
                    reason,
                )

                raise Retry(defer=attempt * 30) from error

        return "failed"

    async with ctx["sessionmaker"]() as session:
        item = await session.get(IngestItem, item_id)

        if item is None:
            return "ignored"

        item.status = status
        item.error = "" if status != "failed" else reason
        item.pages = pages
        await session.commit()

    logger.info("item %s %s", item_id, status)
    return status

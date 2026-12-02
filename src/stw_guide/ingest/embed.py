"""Turn text into vectors: in batches, at a polite pace, and never twice for the same text.

ApiEmbedder    OpenAI-compatible embeddings endpoint
LocalEmbedder  Optional local model using fastembed
FakeEmbedder   For tests and CI without network or API costs
"""

import asyncio
import hashlib
import math
import re
import time
from collections.abc import Awaitable, Callable
from typing import Protocol

import httpx
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from stw_guide.config import Settings
from stw_guide.db.models import Chunk, EmbeddingCache

RETRYABLE = {408, 425, 429, 500, 502, 503, 504}
MAX_INPUT_CHARS = 8000

TEMPLATES = {
    "gemini-embedding-2": (
        "title: none | text: {text}",
        "task: search result | query: {text}",
    ),
}


class EmbeddingError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class Embedder(Protocol):
    model: str
    dims: int

    async def embed(
        self, texts: list[str], *, query: bool = False
    ) -> list[list[float]]: ...


def fit(vector: list[float], dims: int) -> list[float]:
    """Keep the first dims numbers and normalize the vector."""
    if len(vector) < dims:
        raise EmbeddingError(
            f"the model returned {len(vector)} numbers, EMBED_DIMS wants {dims}"
        )

    cut = [float(x) for x in vector[:dims]]
    norm = math.sqrt(math.sumprod(cut, cut)) or 1.0
    return [x / norm for x in cut]


def cosine(a: list[float], b: list[float]) -> float:
    """For normalized vectors, cosine similarity is the dot product."""
    return math.sumprod(a, b)


class ApiEmbedder:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        dims: int,
        *,
        batch: int = 16,
        timeout: float = 30.0,
        max_attempts: int = 4,
        client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.model, self.dims, self.batch = model, dims, max(1, batch)
        self.requests = 0
        self._max_attempts, self._sleep = max_attempts, sleep
        self._client = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )

    def _prepare(self, text: str, query: bool) -> str:
        document, question = TEMPLATES.get(self.model, ("{text}", "{text}"))
        return (question if query else document).format(text=text[:MAX_INPUT_CHARS])

    async def _post(self, inputs: list[str]) -> list[list[float]]:
        body = {
            "model": self.model,
            "input": inputs,
            "dimensions": self.dims,
        }

        for attempt in range(1, self._max_attempts + 1):
            self.requests += 1

            try:
                response = await self._client.post("/embeddings", json=body)
            except httpx.TransportError as exc:
                problem = f"network: {type(exc).__name__}"
                status, wait = None, 0.0
            else:
                if response.status_code == 200:
                    data = sorted(
                        response.json()["data"],
                        key=lambda item: item.get("index", 0),
                    )
                    return [item["embedding"] for item in data]

                status = response.status_code
                problem = f"HTTP {status}: {response.text[:200]}"
                wait = float(response.headers.get("retry-after") or 0)

            if attempt == self._max_attempts or (status and status not in RETRYABLE):
                raise EmbeddingError(problem, status)

            await self._sleep(min(30.0, wait or 2.0**attempt))

        raise EmbeddingError("unreachable")

    async def embed(
        self, texts: list[str], *, query: bool = False
    ) -> list[list[float]]:
        prepared = [self._prepare(text, query) for text in texts]
        vectors: list[list[float]] = []

        while len(vectors) < len(prepared):
            group = prepared[len(vectors) : len(vectors) + self.batch]

            try:
                found = await self._post(group)
            except EmbeddingError as error:
                if error.status == 400 and self.batch > 1:
                    self.batch = 1
                    continue
                raise

            if len(found) != len(group):
                if self.batch > 1:
                    self.batch = 1
                    continue
                raise EmbeddingError(
                    f"asked for {len(group)} vectors, got {len(found)}"
                )

            vectors += [fit(vector, self.dims) for vector in found]

        return vectors

    async def aclose(self) -> None:
        await self._client.aclose()


class LocalEmbedder:
    """Generate embeddings locally using FastEmbed."""

    def __init__(
        self,
        model: str,
        dims: int | None = None,
    ) -> None:
        from fastembed import TextEmbedding

        self.model = f"local:{model}"
        self.dims = dims
        self._model = TextEmbedding(model_name=model)

    async def embed(
        self,
        texts: list[str],
        *,
        query: bool = False,
    ) -> list[list[float]]:
        method = self._model.query_embed if query else self._model.embed
        vectors = await asyncio.to_thread(lambda: list(method(texts)))
        if self.dims is None and vectors:
            self.dims = len(vectors[0])
        return [fit(list(vector), self.dims) for vector in vectors]


class FakeEmbedder:
    """Deterministic embedder for tests."""

    def __init__(self, dims: int = 64, model: str = "fake-embed"):
        self.dims = dims
        self.model = model
        self.calls = 0
        self.texts: list[str] = []

    def _vector(self, text: str) -> list[float]:
        values = [0.0] * self.dims
        words = re.findall(r"\w+", text.lower())

        for word in words:
            digest = hashlib.blake2b(
                word.encode(),
                digest_size=8,
            ).digest()
            index = int.from_bytes(digest, "big") % self.dims
            values[index] += 1.0

        if not words:
            values[0] = 1.0

        return fit(values, self.dims)

    async def embed(
        self,
        texts: list[str],
        *,
        query: bool = False,
    ) -> list[list[float]]:
        self.calls += 1
        self.texts.extend(texts)
        return [self._vector(text) for text in texts]


def build_embedder(
    settings: Settings,
    model: str | None = None,
    dims: int | None = None,
) -> Embedder | None:
    """Build the configured embedding provider."""

    selected_model = model or settings.embed_model

    if selected_model.startswith("local:"):
        local_model = selected_model.removeprefix("local:")
        local_dims = dims or (384 if "bge-small-en-v1.5" in local_model else None)
        return LocalEmbedder(local_model, local_dims)

    selected_dims = dims or settings.embed_dims

    api_key = settings.embed_api_key or settings.gemini_api_key
    if not api_key:
        return None

    return ApiEmbedder(
        base_url=settings.embed_base_url,
        api_key=api_key,
        model=selected_model,
        dims=selected_dims,
        batch=settings.embed_batch,
    )


class TokenPace:
    """Limit embedding requests by estimated tokens per minute."""

    def __init__(
        self,
        per_minute: int,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.per_minute = per_minute
        self.clock = clock
        self.sleep = sleep
        self._next = 0.0

    async def wait(self, tokens: int) -> None:
        now = self.clock()
        delay = max(0.0, self._next - now)

        if delay:
            await self.sleep(delay)

        now = self.clock()
        self._next = max(now, self._next) + (tokens / self.per_minute * 60)


async def missing(
    session: AsyncSession,
    embedder: Embedder,
    strategy: str,
    document_id: int | None = None,
) -> list[tuple[str, str]]:
    """Find chunk texts this model has not embedded yet."""

    cached = select(EmbeddingCache.sha256).where(
        EmbeddingCache.model == embedder.model,
        EmbeddingCache.dims == embedder.dims,
    )

    stmt = (
        select(Chunk.sha256, func.min(Chunk.text))
        .where(
            Chunk.strategy == strategy,
            Chunk.kind != "parent",
            Chunk.sha256.not_in(cached),
        )
        .group_by(Chunk.sha256)
        .order_by(func.min(Chunk.id))
    )

    if document_id is not None:
        stmt = stmt.where(Chunk.document_id == document_id)

    return [(sha, text) for sha, text in await session.execute(stmt)]


async def embed_chunks(
    session: AsyncSession,
    embedder: Embedder,
    strategy: str,
    *,
    batch: int = 16,
    pace: TokenPace | None = None,
    limit: int = 0,
    document_id: int | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, int]:
    """Embed missing texts in batches and save each batch."""

    todo = await missing(session, embedder, strategy, document_id)
    todo = todo[:limit] if limit else todo

    counts = {"embedded": 0, "tokens": 0, "batches": 0}

    for start in range(0, len(todo), batch):
        group = todo[start : start + batch]

        size = sum(max(1, len(text) // 4) for _, text in group)

        if pace:
            await pace.wait(size)

        vectors = await embedder.embed([text for _, text in group])

        rows = [
            {
                "sha256": sha,
                "model": embedder.model,
                "dims": embedder.dims,
                "vector": vector,
            }
            for (sha, _), vector in zip(
                group,
                vectors,
                strict=True,
            )
        ]

        await session.execute(
            insert(EmbeddingCache).values(rows).on_conflict_do_nothing()
        )

        await session.commit()

        counts["embedded"] += len(group)
        counts["tokens"] += size
        counts["batches"] += 1

        if progress:
            progress(counts["embedded"], len(todo))

    return counts


async def cache_counts(
    session: AsyncSession,
    embedder: Embedder,
    strategy: str,
) -> dict[str, int]:
    """Count total, cached and missing chunk texts."""

    texts = await session.scalar(
        select(func.count(func.distinct(Chunk.sha256))).where(
            Chunk.strategy == strategy,
            Chunk.kind != "parent",
        )
    )

    todo = len(await missing(session, embedder, strategy))

    return {
        "texts": texts or 0,
        "cached": (texts or 0) - todo,
        "missing": todo,
    }

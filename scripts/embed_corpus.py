"""Embed corpus chunks and store vectors in the embedding cache.

Examples:
    uv run python scripts/embed_corpus.py --limit 32
    uv run python scripts/embed_corpus.py
"""

import argparse
import asyncio
import sys
import time

from stw_guide.config import get_settings
from stw_guide.db.session import make_engine, make_sessionmaker
from stw_guide.ingest.embed import (
    TokenPace,
    build_embedder,
    cache_counts,
    embed_chunks,
)


async def main_async(args: argparse.Namespace) -> int:
    settings = get_settings()
    embedder = build_embedder(settings)

    if embedder is None:
        print("ERROR: No embedding API key configured.")
        return 1

    engine = make_engine(settings)
    started = time.perf_counter()

    try:
        async with make_sessionmaker(engine)() as session:
            strategy = settings.chunk_strategy

            before = await cache_counts(session, embedder, strategy)
            print(f"Model: {embedder.model}")
            print(f"Dimensions: {embedder.dims}")
            print(f"Chunk strategy: {strategy}")
            print(f"Total unique texts: {before['texts']}")
            print(f"Already cached: {before['cached']}")
            print(f"Missing: {before['missing']}")

            pace = TokenPace(settings.embed_tpm)

            def progress(done: int, total: int) -> None:
                print(f"Progress: {done}/{total} texts embedded")

            counts = await embed_chunks(
                session,
                embedder,
                strategy,
                batch=settings.embed_batch,
                pace=pace,
                limit=args.limit,
                progress=progress,
            )

            after = await cache_counts(session, embedder, strategy)

            print("\nEmbedding summary")
            print(f"Embedded: {counts['embedded']}")
            print(f"Tokens estimated: {counts['tokens']}")
            print(f"Batches: {counts['batches']}")
            print(f"Cache hits: {after['cached']}")
            print(f"Still missing: {after['missing']}")
            print(f"Time: {time.perf_counter() - started:.1f} seconds")

    finally:
        if hasattr(embedder, "aclose"):
            await embedder.aclose()
        await engine.dispose()

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Maximum number of missing texts to embed; 0 means all",
    )
    return asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())

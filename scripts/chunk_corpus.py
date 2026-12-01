"""Cut every parsed document into chunks and store them in the chunks table.

uv run python scripts/chunk_corpus.py
uv run python scripts/chunk_corpus.py --strategy fixed
uv run python scripts/chunk_corpus.py --rebuild --tokens 300
"""

import argparse
import asyncio
import sys
import time

from stw_guide.config import get_settings
from stw_guide.db.chunks import ChunkRepository
from stw_guide.db.session import make_engine, make_sessionmaker
from stw_guide.ingest.chunk import STRATEGIES, chunk_pages


async def main_async(args: argparse.Namespace) -> int:
    settings = get_settings()
    strategy = args.strategy or settings.chunk_strategy
    size = args.tokens or settings.chunk_tokens
    overlap = settings.chunk_overlap if args.overlap is None else args.overlap

    engine = make_engine(settings)
    started, documents, chunks = time.perf_counter(), 0, 0

    try:
        async with make_sessionmaker(engine)() as session:
            repo = ChunkRepository(session)

            for document in await repo.todo(strategy, rebuild=args.rebuild):
                pieces = chunk_pages(
                    await repo.pages(document.id),
                    strategy,
                    size,
                    overlap,
                )
                chunks += await repo.replace(document, strategy, pieces)
                documents += 1
    finally:
        await engine.dispose()

    seconds = time.perf_counter() - started
    print(
        f"{strategy}: {documents} document(s) -> {chunks} chunk(s) in {seconds:.1f} s"
    )

    if not documents:
        print(
            "Nothing to do: every document has chunks of this strategy. "
            "--rebuild cuts again."
        )

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--strategy", choices=sorted(STRATEGIES))
    parser.add_argument(
        "--tokens",
        type=int,
        help="chunk size in tokens (default: CHUNK_TOKENS)",
    )
    parser.add_argument(
        "--overlap",
        type=int,
        help="overlap in tokens (fixed strategy)",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="cut every document again",
    )
    return asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())

"""Measure corpus size and estimate vector storage capacity."""

import argparse
import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import func, select

from stw_guide.config import get_settings
from stw_guide.db.models import Chunk, Document, EmbeddingCache, Page
from stw_guide.db.session import make_engine, make_sessionmaker

START = "<!-- vectors:start -->"
END = "<!-- vectors:end -->"

DIMENSIONS = (256, 384, 768, 3072)
PRICE_PER_MILLION = 0.15
USD_TO_INR = 95


def mb(value: float) -> float:
    return value / (1024 * 1024)


def build_report(stats: dict, full_files: int) -> str:
    files = stats["files"]
    scale = full_files / files if files else 0

    projected_chunks = round(stats["chunks"] * scale)
    projected_tokens = round(stats["tokens"] * scale)
    projected_unique = round(stats["unique_texts"] * scale)

    lines = [
        f"## Vector capacity estimate ({datetime.now(UTC):%Y-%m-%d %H:%M UTC})",
        "",
        "### Actual database measurements",
        "",
        "| Measurement | Value |",
        "|---|---:|",
        f"| Documents | {files:,} |",
        f"| Pages | {stats['pages']:,} |",
        f"| Chunk records | {stats['chunks']:,} |",
        f"| Unique chunk texts | {stats['unique_texts']:,} |",
        f"| Total chunk tokens | {stats['tokens']:,} |",
        f"| Cached embedding rows | {stats['cached_vectors']:,} |",
        "",
        f"### Projection for {full_files:,} documents",
        "",
        f"Scale factor: {scale:.2f}x",
        "",
        "| Measurement | Projected value |",
        "|---|---:|",
        f"| Documents | {full_files:,} |",
        f"| Chunks | {projected_chunks:,} |",
        f"| Unique chunk texts | {projected_unique:,} |",
        f"| Tokens | {projected_tokens:,} |",
        "",
        "### Vector storage estimates",
        "",
        "| Dimensions | Bytes per vector | Estimated storage |",
        "|---:|---:|---:|",
    ]

    for dims in DIMENSIONS:
        storage = projected_chunks * dims * 4
        lines.append(f"| {dims:,} | {dims * 4:,} | {mb(storage):.2f} MB |")

    estimated_cost = projected_tokens * 1.15 * PRICE_PER_MILLION / 1_000_000
    estimated_inr = estimated_cost * USD_TO_INR

    lines.extend(
        [
            "",
            "### Embedding cost estimate",
            "",
            (
                f"- Estimated tokens including 15% overhead: "
                f"{projected_tokens * 1.15:,.0f}"
            ),
            f"- Assumed price: ${PRICE_PER_MILLION} per 1M tokens",
            f"- Estimated one-time cost: ${estimated_cost:.4f}",
            f"- Estimated INR cost: Rs {estimated_inr:.2f}",
            "",
            (
                "Assumptions: 4 bytes per vector dimension (float32), "
                "linear scaling by document count, 15% token overhead, "
                f"and an assumed embedding price of ${PRICE_PER_MILLION} "
                "per million tokens. Storage excludes database indexes "
                "and other PostgreSQL overhead."
            ),
        ]
    )

    return "\n".join(lines)


def update_capacity_file(report: str, path: Path) -> None:
    content = path.read_text(encoding="utf-8")

    if START in content and END in content:
        before = content.split(START, 1)[0]
        after = content.split(END, 1)[1]
        content = before + START + "\n" + report + "\n" + END + after
    else:
        content = content.rstrip() + "\n\n" + START + "\n"
        content += report + "\n" + END + "\n"

    path.write_text(content, encoding="utf-8")


async def main_async(args: argparse.Namespace) -> int:
    settings = get_settings()
    engine = make_engine(settings)

    try:
        async with make_sessionmaker(engine)() as session:
            files = await session.scalar(select(func.count()).select_from(Document))
            pages = await session.scalar(select(func.count()).select_from(Page))
            chunks = await session.scalar(select(func.count()).select_from(Chunk))
            tokens = await session.scalar(
                select(func.coalesce(func.sum(Chunk.tokens), 0))
            )
            unique_texts = await session.scalar(
                select(func.count(func.distinct(Chunk.sha256)))
            )
            cached_vectors = await session.scalar(
                select(func.count()).select_from(EmbeddingCache)
            )

            stats = {
                "files": files or 0,
                "pages": pages or 0,
                "chunks": chunks or 0,
                "tokens": tokens or 0,
                "unique_texts": unique_texts or 0,
                "cached_vectors": cached_vectors or 0,
            }

        report = build_report(stats, args.full_files)
        output = Path(args.output)
        update_capacity_file(report, output)

        print("\nActual database measurements")
        for key, value in stats.items():
            print(f"{key.replace('_', ' ').title()}: {value:,}")

        print(f"\nTarget documents: {args.full_files:,}")
        print(f"Updated: {output}")
        print("\nVector capacity report generated successfully.")

    finally:
        await engine.dispose()

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--full-files",
        type=int,
        default=125,
        help="Target number of documents for capacity estimates",
    )
    parser.add_argument(
        "--output",
        default="docs/CAPACITY.md",
        help="Capacity report Markdown file",
    )
    args = parser.parse_args()

    if args.full_files < 1:
        parser.error("--full-files must be at least 1")

    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())

"""Generate docs/INGEST_REPORT.md using live database statistics.

Run:
    uv run python scripts/ingest_report.py

The generated section is replaced on every run.
Text outside the generated markers is preserved.
"""

import asyncio
from datetime import datetime
from pathlib import Path

from sqlalchemy import text

from stw_guide.config import get_settings
from stw_guide.db.session import make_engine

REPORT = Path("docs/INGEST_REPORT.md")
START = "<!-- generated:start -->"
END = "<!-- generated:end -->"

QUERIES = {
    "documents": """
        SELECT COUNT(*) FROM documents WHERE doc_type <> 'record'
    """,
    "pages": "SELECT COUNT(*) FROM pages",
    "characters": "SELECT COALESCE(SUM(LENGTH(text)), 0) FROM pages",
    "parse_failures": "SELECT COUNT(*) FROM parse_failures",
    "extracted": """
        SELECT COUNT(*) FROM documents
        WHERE metadata ? 'extract'
        AND NOT (metadata->'extract' ? 'error')
    """,
    "extract_failed": """
        SELECT COUNT(*) FROM documents
        WHERE metadata->'extract' ? 'error'
    """,
    "jobs": "SELECT COUNT(*) FROM ingest_jobs",
    "items_done": """
        SELECT COUNT(*) FROM ingest_items
        WHERE status IN ('done', 'skipped')
    """,
    "dead_letter": """
    SELECT COUNT(*)
    FROM ingest_items f
    WHERE f.status = 'failed'
    AND NOT EXISTS (
        SELECT 1
        FROM ingest_items s
        WHERE s.record->>'url' = f.record->>'url'
        AND s.status IN ('done', 'skipped')
        AND s.id > f.id
    )
""",
    "retried": """
        SELECT COUNT(*) FROM ingest_items WHERE attempts > 1
    """,
    "model_calls": """
        SELECT COUNT(*) FROM llm_calls WHERE purpose = 'extract'
    """,
    "tokens_in": """
        SELECT COALESCE(SUM(tokens_in), 0)
        FROM llm_calls WHERE purpose = 'extract'
    """,
    "tokens_out": """
        SELECT COALESCE(SUM(tokens_out), 0)
        FROM llm_calls WHERE purpose = 'extract'
    """,
    "cost_inr": """
        SELECT COALESCE(SUM(cost_inr), 0)
        FROM llm_calls WHERE purpose = 'extract'
    """,
}

LAST_JOB = """
    SELECT
        j.id,
        j.requested,
        EXTRACT(EPOCH FROM MAX(i.updated_at) - j.created_at) AS seconds,
        COUNT(*) FILTER (
            WHERE i.status IN ('done', 'skipped')
        ) AS ok,
        COUNT(*) FILTER (
            WHERE i.status = 'failed'
        ) AS failed
    FROM ingest_jobs j
    JOIN ingest_items i ON i.job_id = j.id
    WHERE j.id = (
        SELECT id FROM ingest_jobs ORDER BY created_at DESC LIMIT 1
    )
    GROUP BY j.id, j.requested, j.created_at
"""

REASONS = """
    SELECT SPLIT_PART(f.error, ':', 1) AS stage, COUNT(*)
    FROM ingest_items f
    WHERE f.status = 'failed'
    AND NOT EXISTS (
        SELECT 1
        FROM ingest_items s
        WHERE s.record->>'url' = f.record->>'url'
        AND s.status IN ('done', 'skipped')
        AND s.id > f.id
    )
    GROUP BY 1
    ORDER BY 2 DESC
"""


async def collect():
    engine = make_engine(get_settings())

    try:
        async with engine.connect() as conn:
            numbers = {
                name: (await conn.execute(text(sql))).scalar()
                for name, sql in QUERIES.items()
            }
            last = (await conn.execute(text(LAST_JOB))).first()
            reasons = (await conn.execute(text(REASONS))).all()

        return numbers, last, reasons
    finally:
        await engine.dispose()


def render(numbers, last, reasons):
    lines = [
        START,
        f"_Generated {datetime.now().astimezone():%d %b %Y %H:%M} from the database._",
        "",
        "| What | Count |",
        "|---|---:|",
        f"| Documents in the database | {numbers['documents']} |",
        f"| Pages | {numbers['pages']} |",
        f"| Tokens of text (characters ÷ 4) | {numbers['characters'] // 4:,} |",
        f"| Files the parser gave up on | {numbers['parse_failures']} |",
        f"| Documents with an extracted record | {numbers['extracted']} |",
        f"| Documents whose extraction failed | {numbers['extract_failed']} |",
        "",
        "| Queue | Count |",
        "|---|---:|",
        f"| Ingest jobs started | {numbers['jobs']} |",
        f"| Items finished (done or skipped) | {numbers['items_done']} |",
        f"| Items that needed more than one try | {numbers['retried']} |",
        f"| Items in the dead-letter list | {numbers['dead_letter']} |",
        "",
        (
            f"Model calls for extraction: {numbers['model_calls']} · "
            f"tokens in {numbers['tokens_in']:,} · "
            f"tokens out {numbers['tokens_out']:,} · "
            f"cost at list price Rs {float(numbers['cost_inr']):.2f}"
        ),
    ]

    if last:
        minutes = float(last.seconds or 0) / 60
        lines.extend(
            [
                "",
                (
                    f"Last job `{last.id}`: {last.requested} requested, "
                    f"{last.ok} ok, {last.failed} failed, {minutes:.1f} minutes."
                ),
            ]
        )

    if reasons:
        lines.extend(
            [
                "",
                "Dead-letter list by stage: "
                + ", ".join(f"{stage} {count}" for stage, count in reasons),
            ]
        )

    return "\n".join([*lines, END])


def main():
    numbers, last, reasons = asyncio.run(collect())
    block = render(numbers, last, reasons)

    if REPORT.exists():
        old = REPORT.read_text(encoding="utf-8")

        if START in old and END in old:
            new = old[: old.index(START)] + block + old[old.index(END) + len(END) :]
        else:
            new = old.rstrip() + "\n\n" + block + "\n"
    else:
        new = (
            "# Ingestion report\n\n"
            + block
            + "\n\n## What I learnt\n\n(three lines, yours)\n"
        )

    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text(new, encoding="utf-8")

    summary = f"documents={numbers['documents']} pages={numbers['pages']}"
    print(f"{summary} dead_letter={numbers['dead_letter']} -> {REPORT}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

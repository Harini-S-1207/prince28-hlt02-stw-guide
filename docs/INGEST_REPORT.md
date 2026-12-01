# Ingestion report

<!-- generated:start -->
_Generated 01 Dec 2026 13:58 from the database._

| What | Count |
|---|---:|
| Documents in the database | 40 |
| Pages | 40 |
| Tokens of text (characters ÷ 4) | 74,823 |
| Files the parser gave up on | 0 |
| Documents with an extracted record | 40 |
| Documents whose extraction failed | 0 |

| Queue | Count |
|---|---:|
| Ingest jobs started | 4 |
| Items finished (done or skipped) | 40 |
| Items that needed more than one try | 27 |
| Items in the dead-letter list | 0 |

Model calls for extraction: 253 · tokens in 199,379 · tokens out 29,058 · cost at list price Rs 0.25

Last job `2783ab7ca13c49c787fd3776ffd91dba`: 1 requested, 1 ok, 0 failed, 0.5 minutes.
<!-- generated:end -->

## What I learnt

1. I learned how Redis and ARQ workers process document ingestion in the background.
2. I learned how worker recovery and retry mechanisms prevent unfinished jobs from being lost.
3. I learned how to generate an ingestion report using live PostgreSQL data.

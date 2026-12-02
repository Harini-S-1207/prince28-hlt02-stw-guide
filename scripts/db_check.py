"""Check Neon connection and embedding cache."""

import asyncio

from sqlalchemy import text

from stw_guide.config import get_settings
from stw_guide.db.session import make_engine


async def main() -> None:
    settings = get_settings()
    engine = make_engine(settings)

    try:
        async with engine.connect() as connection:
            database = await connection.scalar(text("SELECT current_database()"))

            print(f"Connected to database: {database}")

            version = await connection.scalar(text("SELECT version()"))
            print(version)

            result = await connection.execute(
                text("""
                    SELECT model, dims, COUNT(*) AS cached_vectors
                    FROM embedding_cache
                    GROUP BY model, dims
                """)
            )

            print("\nEmbedding cache:")
            for row in result:
                print(
                    f"Model: {row.model} | "
                    f"Dimensions: {row.dims} | "
                    f"Cached vectors: {row.cached_vectors}"
                )

    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())

import asyncio

import asyncpg
from dotenv import load_dotenv

load_dotenv()

from config.catalog import close_catalog, get_catalog_database
from config.database import DATABASE_URL


async def migrate_catalog(conn, database):
    counts = {"categories": 0, "products": 0}
    categories = await conn.fetch("SELECT id, name, slug, image_url FROM evhive_categories ORDER BY id")
    for category in categories:
        document = dict(category)
        category_id = document.pop("id")
        result = await database.categories.update_one(
            {"_id": category_id}, {"$setOnInsert": document}, upsert=True,
        )
        counts["categories"] += int(result.upserted_id is not None)
    last_id = 0
    while True:
        rows = await conn.fetch(
            """SELECT p.id, p.name, p.slug, c.slug AS category,
                p.image_url, p.description, p.featured
            FROM evhive_products p LEFT JOIN evhive_categories c ON c.id = p.category_id
            WHERE p.id > $1 AND p.name <> '' AND p.slug IS NOT NULL ORDER BY p.id LIMIT 500""",
            last_id,
        )
        if not rows:
            break
        for row in rows:
            document = dict(row)
            product_id = document.pop("id")
            document["specifications"] = {}
            result = await database.products.update_one(
                {"_id": product_id}, {"$setOnInsert": document}, upsert=True,
            )
            counts["products"] += int(result.upserted_id is not None)
        last_id = rows[-1]["id"]
    return counts


async def main():
    conn = None
    try:
        database = get_catalog_database()
        await database.command("ping")
        conn = await asyncpg.connect(DATABASE_URL)
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            counts = await migrate_catalog(conn, database)
        print(f"Catalog migration complete: {counts['categories']} categories, {counts['products']} products inserted")
    finally:
        if conn is not None:
            await conn.close()
        await close_catalog()


if __name__ == "__main__":
    asyncio.run(main())
import argparse
import asyncio
import os
from decimal import Decimal

import asyncpg
from dotenv import load_dotenv

load_dotenv()

from config.catalog import close_catalog, get_catalog_database
from config.database import DATABASE_URL, ensure_wallet
from config.shop_schema import ensure_shop_tables


DEMO_PRODUCTS = (
    {"name": "Type 2 Charging Cable", "slug": "demo-evhive-type-2-cable", "category": "demo-evhive-accessories",
     "price": "2499", "discount_percent": "10", "stock": 25,
     "description": "Demo five-metre EV charging cable", "featured": True,
     "specifications": {"connector": "Type 2", "length_m": 5, "power_kw": 22}},
    {"name": "Portable EV Charger", "slug": "demo-evhive-portable-charger", "category": "demo-evhive-chargers",
     "price": "7999", "discount_percent": "5", "stock": 15,
     "description": "Demo portable charger", "featured": True,
     "specifications": {"power_kw": 3.3, "voltage": 230, "portable": True}},
    {"name": "EVHIVE T-Shirt - Medium", "slug": "demo-evhive-tshirt-medium", "category": "demo-evhive-merchandise",
     "price": "599", "discount_percent": "10", "stock": 40,
     "description": "Demo EVHIVE cotton T-shirt", "featured": True,
     "specifications": {"size": "M", "color": "Black", "material": "Cotton"}},
    {"name": "EVHIVE T-Shirt - Large", "slug": "demo-evhive-tshirt-large", "category": "demo-evhive-merchandise",
     "price": "599", "discount_percent": "10", "stock": 40,
     "description": "Demo EVHIVE cotton T-shirt", "featured": False,
     "specifications": {"size": "L", "color": "Black", "material": "Cotton"}},
    {"name": "EVHIVE Travel Bottle", "slug": "demo-evhive-travel-bottle", "category": "demo-evhive-merchandise",
     "price": "399", "discount_percent": "0", "stock": 50,
     "description": "Demo reusable travel bottle", "featured": False,
     "specifications": {"capacity_ml": 750, "material": "Stainless steel"}},
    {"name": "EVHIVE Keychain", "slug": "demo-evhive-keychain", "category": "demo-evhive-merchandise",
     "price": "149", "discount_percent": "0", "stock": 100,
     "description": "Demo EVHIVE keychain", "featured": False,
     "specifications": {"material": "Metal"}},
)


def require_demo_environment(confirmed):
    environments = (os.getenv("APP_ENV", ""), os.getenv("ENVIRONMENT", ""), os.getenv("PHONEPE_ENV", ""))
    if not confirmed or any(value.lower() in ("production", "prod") for value in environments):
        raise ValueError("Demo seeding requires --confirm-demo and is disabled in production")


async def seed_shop(conn, database, user_id=None):
    products = []
    categories = []
    documents = []
    async with conn.transaction():
        await ensure_shop_tables(conn)
        if user_id is not None and not await conn.fetchval("SELECT id FROM users WHERE id = $1", user_id):
            raise ValueError("Demo user ID does not exist; register a user first")
        category_ids = {}
        for slug, name in (
            ("demo-evhive-accessories", "Demo Accessories"),
            ("demo-evhive-chargers", "Demo Chargers"),
            ("demo-evhive-merchandise", "Demo EVHIVE Merchandise"),
        ):
            category_id = await conn.fetchval(
                """INSERT INTO evhive_categories (name, slug) VALUES ($1, $2)
                ON CONFLICT (slug) DO UPDATE SET slug = EXCLUDED.slug RETURNING id""", name, slug,
            )
            category_ids[slug] = category_id
            categories.append({"_id": category_id, "name": name, "slug": slug, "image_url": None})
        for product in DEMO_PRODUCTS:
            product_id = await conn.fetchval(
                """INSERT INTO evhive_products (category_id, name, slug, price, discount_percent, stock)
                VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT (slug) DO UPDATE SET slug = EXCLUDED.slug RETURNING id""",
                category_ids[product["category"]], product["name"], product["slug"],
                Decimal(product["price"]), Decimal(product["discount_percent"]), product["stock"],
            )
            document = {key: value for key, value in product.items() if key not in ("price", "discount_percent", "stock")}
            document["image_url"] = None
            documents.append({"_id": product_id, **document})
            products.append({"id": product_id, "slug": product["slug"]})
        await conn.execute(
            """INSERT INTO evhive_coupons (code, discount_percent, minimum_subtotal, max_discount)
            VALUES ('EVHIVEDEMO10', 10, 100, 500) ON CONFLICT (code) DO NOTHING""",
        )
    for collection, rows in ((database.categories, categories), (database.products, documents)):
        for row in rows:
            await collection.update_one(
                {"_id": row["_id"]}, {"$setOnInsert": {key: value for key, value in row.items() if key != "_id"}}, upsert=True,
            )
    if user_id is not None:
        async with conn.transaction():
            if not await conn.fetchval("SELECT id FROM users WHERE id = $1 FOR UPDATE", user_id):
                raise ValueError("Demo user ID does not exist; register a user first")
            await conn.execute(
                """INSERT INTO evhive_addresses
                (user_id, name, phone, line1, city, state, postal_code, is_default)
                SELECT $1, 'Demo Buyer', '9999999999', '100 EVHIVE Demo Street', 'Pune', 'Maharashtra', '411001',
                    NOT EXISTS (SELECT 1 FROM evhive_addresses WHERE user_id = $1 AND is_default)
                WHERE NOT EXISTS (SELECT 1 FROM evhive_addresses WHERE user_id = $1 AND line1 = '100 EVHIVE Demo Street')""",
                user_id,
            )
            wallet = await ensure_wallet(conn, user_id)
            already_credited = await conn.fetchval(
                "SELECT id FROM wallet_transactions WHERE user_id = $1 AND reference_type = 'demo_seed'", user_id,
            )
            if not already_credited:
                balance = await conn.fetchval(
                    "UPDATE wallets SET balance = balance + 5000, updated_at = NOW() WHERE id = $1 RETURNING balance", wallet["id"],
                )
                await conn.execute(
                    """INSERT INTO wallet_transactions
                    (wallet_id, user_id, type, amount, balance_after, reference_type, description)
                    VALUES ($1, $2, 'credit', 5000, $3, 'demo_seed', 'Demo-only shop credit')""",
                    wallet["id"], user_id, balance,
                )
    return products


async def main():
    parser = argparse.ArgumentParser(description="Seed demo products in MongoDB and PostgreSQL")
    parser.add_argument("--confirm-demo", action="store_true")
    parser.add_argument("--user-id", type=int, help="Existing demo user to receive an address and one-time INR 5000 credit")
    arguments = parser.parse_args()
    require_demo_environment(arguments.confirm_demo)
    conn = None
    try:
        database = get_catalog_database()
        await database.command("ping")
        conn = await asyncpg.connect(DATABASE_URL)
        products = await seed_shop(conn, database, arguments.user_id)
        print("Demo catalog ready (existing stock, prices, and metadata preserved):")
        for product in products:
            print(f"  {product['id']}: {product['slug']}")
        print("Coupon: EVHIVEDEMO10. Purchases use the normal cart, wallet/PhonePe checkout, and order APIs.")
    finally:
        if conn is not None:
            await conn.close()
        await close_catalog()


if __name__ == "__main__":
    asyncio.run(main())
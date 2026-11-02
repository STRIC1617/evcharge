import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from types import SimpleNamespace

from fastapi import HTTPException
from pymongo.errors import ConnectionFailure

from config import catalog
from config.migrate_catalog import migrate_catalog
from config.seed_shop import require_demo_environment


class CatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_postgres_overrides_document_money_and_identity(self):
        result = catalog.product_response(
            {"_id": 7, "id": "wrong", "name": "Cable", "price": 1, "stock": 999,
             "specifications": {"connector": "Type 2"}},
            {"id": 7, "price": 100, "stock": 3, "final_price": 90, "discount_percent": 10},
        )
        self.assertEqual(result["id"], 7)
        self.assertEqual(result["price"], 100)
        self.assertEqual(result["stock"], 3)
        self.assertEqual(result["specifications"], {"connector": "Type 2"})
        self.assertNotIn("_id", result)

    async def test_missing_configuration_is_explicit(self):
        with patch.dict("os.environ", {"MONGODB_URI": ""}):
            with self.assertRaises(HTTPException) as caught:
                await catalog.catalog_documents([1])
        self.assertEqual(caught.exception.status_code, 503)

    async def test_mongo_failure_is_service_unavailable(self):
        with patch.object(catalog, "get_catalog_database", side_effect=ConnectionFailure("unavailable")):
            with self.assertRaises(HTTPException) as caught:
                await catalog.catalog_documents([1])
        self.assertEqual(caught.exception.status_code, 503)

    async def test_search_is_literal_and_documents_are_batched(self):
        cursor = MagicMock()
        cursor.sort.return_value = cursor
        cursor.batch_size.return_value = cursor
        cursor.__aiter__.return_value = [{"_id": identifier} for identifier in range(101)]
        database = MagicMock()
        database.products.find.return_value = cursor
        with patch.object(catalog, "get_catalog_database", return_value=database):
            batches = [batch async for batch in catalog.catalog_batches("cables", "a.*", True)]
        self.assertEqual([len(batch) for batch in batches], [100, 1])
        database.products.find.assert_called_once_with({
            "category": "cables", "name": {"$regex": r"a\.\*", "$options": "i"}, "featured": True,
        })

    async def test_close_releases_client(self):
        fake_client = AsyncMock()
        with patch.object(catalog, "client", fake_client):
            await catalog.close_catalog()
            fake_client.close.assert_awaited_once()
            self.assertIsNone(catalog.client)

    async def test_migration_preserves_ids_and_excludes_financial_data(self):
        conn = AsyncMock()
        conn.fetch.side_effect = [
            [{"id": 3, "name": "Cables", "slug": "cables", "image_url": None}],
            [{"id": 7, "name": "Cable", "slug": "cable", "category": "cables",
              "image_url": None, "description": "Demo", "featured": True}],
            [],
        ]
        database = SimpleNamespace(
            categories=SimpleNamespace(update_one=AsyncMock(return_value=SimpleNamespace(upserted_id=3))),
            products=SimpleNamespace(update_one=AsyncMock(return_value=SimpleNamespace(upserted_id=7))),
        )
        counts = await migrate_catalog(conn, database)
        self.assertEqual(counts, {"categories": 1, "products": 1})
        arguments = database.products.update_one.call_args.args
        self.assertEqual(arguments[0], {"_id": 7})
        document = arguments[1]["$setOnInsert"]
        self.assertEqual(document["name"], "Cable")
        self.assertNotIn("price", document)
        self.assertNotIn("stock", document)
        self.assertEqual(conn.fetch.call_args.args[1], 7)

    async def test_demo_seed_requires_confirmation_and_rejects_production(self):
        with patch.dict("os.environ", {"APP_ENV": "development", "ENVIRONMENT": "", "PHONEPE_ENV": "sandbox"}):
            with self.assertRaises(ValueError):
                require_demo_environment(False)
            require_demo_environment(True)
        with patch.dict("os.environ", {"APP_ENV": "production"}):
            with self.assertRaises(ValueError):
                require_demo_environment(True)
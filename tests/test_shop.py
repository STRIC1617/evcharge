import os
import unittest
from contextlib import asynccontextmanager
from uuid import uuid4
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

import asyncpg
import httpx
from dotenv import load_dotenv

load_dotenv(".env")
os.environ.setdefault("JWT_SECRET", "shop-tests-only-secret-not-for-production")

from fastapi import FastAPI
from fastapi import HTTPException
from config.database import DATABASE_URL
from config.shop_schema import ensure_shop_tables
from config.seed_shop import seed_shop
from middleware.auth import get_current_user
from routes import billing, shop


class ConnectionPool:
    def __init__(self, conn):
        self.conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self.conn


class ShopAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.conn = await asyncpg.connect(DATABASE_URL)
        self.transaction = self.conn.transaction()
        await self.transaction.start()
        self.addAsyncCleanup(self.conn.close)
        self.addAsyncCleanup(self.rollback)
        await ensure_shop_tables(self.conn)
        suffix = uuid4().hex
        self.user_id = await self.conn.fetchval(
            "INSERT INTO users (email, password_hash, name) VALUES ($1, 'test-only', 'Shop Test') RETURNING id",
            f"shop-test-{suffix}@example.invalid",
        )
        self.other_user_id = await self.conn.fetchval(
            "INSERT INTO users (email, password_hash) VALUES ($1, 'test-only') RETURNING id",
            f"shop-other-{suffix}@example.invalid",
        )
        category_id = await self.conn.fetchval(
            "INSERT INTO evhive_categories (name, slug) VALUES ('Test Accessories', $1) RETURNING id", suffix,
        )
        self.category_slug = suffix
        self.product_id = await self.conn.fetchval(
            """INSERT INTO evhive_products (category_id, name, slug, price, discount_percent, stock, featured, image_url)
            VALUES ($1, 'Test Cable', $2, 100, 10, 10, TRUE, 'https://example.invalid/cable.png') RETURNING id""",
            category_id, suffix,
        )
        self.catalog_document = {
            "_id": self.product_id, "name": "Mongo Cable", "slug": suffix,
            "category": suffix, "description": "Flexible catalog description",
            "image_url": "https://example.invalid/mongo-cable.png", "featured": True,
            "specifications": {"connector": "Type 2", "power_kw": 22},
            "price": 1, "stock": 999,
        }
        async def documents(product_ids):
            return {self.product_id: self.catalog_document} if self.product_id in product_ids else {}

        async def batches(category=None, search=None, featured=None):
            if category is not None and category != self.category_slug:
                return
            if search is not None and search.lower() not in self.catalog_document["name"].lower():
                return
            if featured is not None and featured != self.catalog_document["featured"]:
                return
            yield [self.catalog_document]

        for symbol, replacement in (
            ("catalog_documents", documents), ("catalog_batches", batches),
            ("catalog_categories", AsyncMock(return_value=[{"id": category_id, "name": "Mongo Accessories", "slug": suffix}])),
        ):
            catalog_patch = patch.object(shop, symbol, replacement)
            catalog_patch.start()
            self.addCleanup(catalog_patch.stop)
        self.coupon = f"TEST{suffix[:12]}".upper()
        await self.conn.execute("INSERT INTO evhive_coupons (code, discount_percent) VALUES ($1, 20)", self.coupon)
        await self.conn.execute("INSERT INTO wallets (user_id, balance) VALUES ($1, 1000)", self.user_id)
        self.app = FastAPI()
        self.app.include_router(shop.router)
        self.app.include_router(billing.router)
        self.app.dependency_overrides[get_current_user] = lambda: {"id": self.user_id}
        self.pool_patch = patch.object(shop, "get_pool", AsyncMock(return_value=ConnectionPool(self.conn)))
        self.pool_patch.start()
        self.addCleanup(self.pool_patch.stop)
        self.billing_pool_patch = patch.object(billing, "get_pool", AsyncMock(return_value=ConnectionPool(self.conn)))
        self.billing_pool_patch.start()
        self.addCleanup(self.billing_pool_patch.stop)
        self.env_patch = patch.dict(os.environ, {"SHOP_DELIVERY_FEE": "25"})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)

    async def rollback(self):
        await self.transaction.rollback()

    async def address(self):
        response = await self.client.post("/api/addresses", json={
            "name": "Test Driver", "phone": "9999999999", "line1": "10 Test Road",
            "city": "Pune", "state": "Maharashtra", "postal_code": "411001", "is_default": True,
        })
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["id"]

    async def add_item(self, quantity=2):
        response = await self.client.post("/api/cart/items", json={"product_id": self.product_id, "quantity": quantity})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["id"]

    async def checkout(self, method="wallet"):
        address_id = await self.address()
        await self.add_item()
        response = await self.client.post("/api/orders/checkout", json={
            "address_id": address_id, "payment_method": method, "coupon_code": self.coupon,
        })
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    async def test_catalog_cart_and_validation(self):
        categories = await self.client.get("/api/shop/categories")
        self.assertEqual(categories.status_code, 200)
        products = await self.client.get("/api/shop/products", params={"category": self.category_slug, "featured": True})
        self.assertEqual(len(products.json()), 1)
        product = (await self.client.get(f"/api/shop/products/{self.product_id}")).json()
        self.assertTrue(set(("id", "name", "slug", "category", "price", "discount_percent", "final_price", "image_url", "stock", "description", "featured")).issubset(product))
        self.assertEqual(product["final_price"], 90)
        self.assertEqual(product["name"], "Mongo Cable")
        self.assertEqual(product["stock"], 10)
        self.assertEqual(product["price"], 100)
        self.assertEqual(product["specifications"]["power_kw"], 22)
        self.assertEqual((await self.client.get("/api/shop/products", params={"search": "Mongo"})).json()[0]["id"], self.product_id)
        self.assertEqual((await self.client.get("/api/shop/products", params={"offset": 1})).json(), [])
        item_id = await self.add_item()
        response = await self.client.patch(f"/api/cart/items/{item_id}", json={"quantity": 3})
        self.assertEqual(response.json()["quantity"], 3)
        cart = (await self.client.get("/api/cart")).json()
        self.assertEqual(cart["subtotal"], 270)
        self.assertEqual((await self.client.post("/api/cart/items", json={"product_id": self.product_id, "quantity": 8})).status_code, 409)
        self.assertEqual((await self.client.patch(f"/api/cart/items/{item_id}", json={"quantity": 0})).status_code, 422)
        self.assertEqual((await self.client.delete(f"/api/cart/items/{item_id}")).status_code, 204)
        await self.add_item()
        self.assertEqual((await self.client.delete("/api/cart")).status_code, 204)
        self.assertEqual((await self.client.get("/api/cart")).json()["items"], [])
        self.assertEqual((await self.client.get("/api/shop/products/0")).status_code, 404)

    async def test_wallet_checkout_and_idempotent_cancellation(self):
        order = await self.checkout()
        self.assertEqual(order["subtotal"], 180)
        self.assertEqual(order["discount"], 36)
        self.assertEqual(order["delivery_fee"], 25)
        self.assertEqual(order["total"], 169)
        self.assertEqual(order["status"], "paid")
        self.assertEqual(order["items"][0]["unit_price"], 90)
        self.assertEqual(order["items"][0]["name"], "Mongo Cable")
        self.assertEqual(order["items"][0]["specifications"]["connector"], "Type 2")
        self.catalog_document["name"] = "Changed after purchase"
        saved_order = (await self.client.get(f"/api/orders/{order['id']}")).json()
        self.assertEqual(saved_order["items"][0]["name"], "Mongo Cable")
        wallet = (await self.client.get("/api/wallet")).json()
        self.assertEqual(wallet["balance"], 831)
        self.assertIn("last_added_amount", wallet)
        self.assertIn("recent_transactions", wallet)
        self.assertEqual(await self.conn.fetchval("SELECT stock FROM evhive_products WHERE id = $1", self.product_id), 8)
        self.assertEqual((await self.client.get("/api/cart")).json()["items"], [])
        self.assertEqual(len((await self.client.get("/api/orders")).json()), 1)
        self.assertEqual((await self.client.get(f"/api/orders/{order['id']}")).status_code, 200)
        for unused in range(2):
            response = await self.client.patch(f"/api/orders/{order['id']}/cancel")
            self.assertEqual(response.json()["status"], "cancelled")
        self.assertEqual((await self.client.get("/api/wallet")).json()["balance"], 1000)
        self.assertEqual(await self.conn.fetchval("SELECT stock FROM evhive_products WHERE id = $1", self.product_id), 10)
        self.assertEqual(len((await self.client.get("/api/wallet/transactions")).json()), 2)

    async def test_failed_checkout_rolls_back(self):
        await self.conn.execute("UPDATE wallets SET balance = 0 WHERE user_id = $1", self.user_id)
        address_id = await self.address()
        await self.add_item()
        response = await self.client.post("/api/orders/checkout", json={"address_id": address_id})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(await self.conn.fetchval("SELECT COUNT(*) FROM evhive_orders WHERE user_id = $1", self.user_id), 0)
        self.assertEqual(await self.conn.fetchval("SELECT stock FROM evhive_products WHERE id = $1", self.product_id), 10)
        self.assertEqual(len((await self.client.get("/api/cart")).json()["items"]), 1)
        await self.conn.execute("UPDATE evhive_products SET stock = 1 WHERE id = $1", self.product_id)
        self.assertEqual((await self.client.post("/api/orders/checkout", json={"address_id": address_id})).status_code, 409)

    async def test_addresses_coupons_and_ownership(self):
        address_id = await self.address()
        second_address_id = await self.address()
        addresses = (await self.client.get("/api/addresses")).json()
        self.assertEqual(sum(address["is_default"] for address in addresses), 1)
        self.assertEqual((await self.client.patch(f"/api/addresses/{address_id}", json={"city": "Mumbai", "is_default": True})).status_code, 200)
        self.assertEqual((await self.client.patch(f"/api/addresses/{address_id}", json={"city": None})).status_code, 422)
        await self.add_item()
        coupon = await self.client.post("/api/coupons/validate", json={"code": self.coupon.lower()})
        self.assertEqual(coupon.json()["discount"], 36)
        self.assertEqual((await self.client.post("/api/coupons/validate", json={"code": "NOTREAL"})).status_code, 400)
        self.app.dependency_overrides[get_current_user] = lambda: {"id": self.other_user_id}
        self.assertEqual((await self.client.get("/api/addresses")).json(), [])
        self.assertEqual((await self.client.patch(f"/api/addresses/{address_id}", json={"city": "Other"})).status_code, 404)
        self.assertEqual((await self.client.delete(f"/api/addresses/{second_address_id}")).status_code, 404)
        self.assertEqual((await self.client.get("/api/cart")).json()["items"], [])
        self.app.dependency_overrides[get_current_user] = lambda: {"id": self.user_id}
        self.assertEqual((await self.client.delete(f"/api/addresses/{second_address_id}")).status_code, 204)

    async def payment(self, order):
        gateway_result = {"data": {"instrumentResponse": {"redirectInfo": {"url": "https://checkout.example.invalid"}}}}
        with patch.object(shop, "create_payment", AsyncMock(return_value=gateway_result)):
            response = await self.client.post("/api/payments/initiate", json={"purpose": "shop_order", "order_id": order["id"]})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["merchant_transaction_id"]

    async def verify(self, transaction_id, amount):
        status = {"code": "PAYMENT_SUCCESS", "data": {"merchantTransactionId": transaction_id, "amount": amount}}
        with patch.object(shop, "check_status", AsyncMock(return_value=status)):
            return await self.client.post("/api/payments/verify", json={"merchant_transaction_id": transaction_id})

    async def test_online_payment_and_late_payment_refund(self):
        order = await self.checkout("phonepe")
        self.assertEqual(order["status"], "pending_payment")
        transaction_id = await self.payment(order)
        with patch.object(shop, "create_payment", AsyncMock(side_effect=AssertionError("Must reuse checkout URL"))):
            repeated = await self.client.post("/api/payments/initiate", json={"purpose": "shop_order", "order_id": order["id"]})
        self.assertEqual(repeated.status_code, 201)
        self.assertEqual(repeated.json()["merchant_transaction_id"], transaction_id)
        self.assertEqual((await self.verify(transaction_id, 1)).status_code, 502)
        self.assertEqual((await self.verify(transaction_id, 16900)).json()["status"], "completed")
        self.assertEqual((await self.verify(transaction_id, 16900)).json()["status"], "completed")
        self.assertEqual((await self.client.get(f"/api/orders/{order['id']}")).json()["status"], "paid")
        self.assertEqual((await self.client.get("/api/wallet")).json()["balance"], 1000)
        await self.client.patch(f"/api/orders/{order['id']}/cancel")
        self.assertEqual((await self.client.get("/api/wallet")).json()["balance"], 1169)
        late_order = await self.checkout("phonepe")
        late_transaction = await self.payment(late_order)
        await self.client.patch(f"/api/orders/{late_order['id']}/cancel")
        self.assertEqual((await self.verify(late_transaction, 16900)).status_code, 200)
        self.assertEqual((await self.verify(late_transaction, 16900)).status_code, 200)
        self.assertEqual((await self.client.get("/api/wallet")).json()["balance"], 1338)
        self.assertEqual(await self.conn.fetchval("SELECT stock FROM evhive_products WHERE id = $1", self.product_id), 10)
        self.app.dependency_overrides[get_current_user] = lambda: {"id": self.other_user_id}
        self.assertEqual((await self.client.get(f"/api/orders/{order['id']}")).status_code, 404)
        self.assertEqual((await self.client.patch(f"/api/orders/{order['id']}/cancel")).status_code, 404)
        self.assertEqual((await self.verify(transaction_id, 16900)).status_code, 404)

    async def test_wallet_paid_invoice_reports_paid_status(self):
        invoice_id = await self.conn.fetchval(
            "INSERT INTO invoices (user_id, amount, total_amount, status) VALUES ($1, 100, 100, 'pending') RETURNING id",
            self.user_id,
        )
        response = await self.client.post(f"/api/billing/pay/{invoice_id}", json={"payment_method": "wallet"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.client.get(f"/api/billing/invoices/{invoice_id}/status")).json()["status"], "paid")
        self.assertEqual((await self.client.get(f"/api/billing/invoices/{invoice_id}")).json()["status"], "paid")

    async def test_topup_is_verified_once_and_no_unconfigured_credit(self):
        with patch.dict(os.environ, {"PHONEPE_MERCHANT_ID": "", "PHONEPE_SALT_KEY": "", "ALLOW_DEV_PAYMENT_CREDIT": "false"}):
            self.assertFalse(billing._allow_direct_credit_fallback())
        with patch.object(shop, "create_payment", AsyncMock(side_effect=RuntimeError("not configured"))):
            self.assertEqual((await self.client.post("/api/wallet/topup", json={"amount": 50})).status_code, 503)
        self.assertEqual((await self.client.get("/api/wallet")).json()["balance"], 1000)
        result = {"data": {"instrumentResponse": {"redirectInfo": {"url": "https://checkout.example.invalid"}}}}
        with patch.object(shop, "create_payment", AsyncMock(return_value=result)):
            response = await self.client.post("/api/wallet/topup", json={"amount": 50})
        self.assertEqual(response.status_code, 201)
        transaction_id = response.json()["merchant_transaction_id"]
        stale_order = dict(await self.conn.fetchrow("SELECT * FROM payment_orders WHERE gateway_order_id = $1", transaction_id))
        self.assertEqual((await self.verify(transaction_id, 5000)).status_code, 200)
        await billing._finalize_wallet_topup(self.conn, stale_order)
        self.assertEqual((await self.verify(transaction_id, 5000)).status_code, 200)
        wallet = (await self.client.get("/api/wallet")).json()
        self.assertEqual(wallet["balance"], 1050)
        self.assertEqual(wallet["last_added_amount"], 50)
        self.assertEqual(len(wallet["recent_transactions"]), 1)
        self.assertEqual((await self.client.post("/api/wallet/topup", json={"amount": -1})).status_code, 422)
        self.assertEqual((await self.client.post("/api/payments/initiate", json={"purpose": "shop_order", "amount": 10})).status_code, 422)

    async def test_shop_payment_webhook_and_redirect(self):
        order = await self.checkout("phonepe")
        transaction_id = await self.payment(order)
        payload = {"code": "PAYMENT_SUCCESS", "data": {"merchantTransactionId": transaction_id, "amount": 16900}}
        with patch.object(billing, "verify_callback_signature", return_value=True), patch.object(billing, "decode_callback_payload", return_value=payload):
            for unused in range(2):
                response = await self.client.post("/api/billing/webhook/phonepe", json={"response": "signed-test-payload"})
                self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.client.get(f"/api/orders/{order['id']}")).json()["status"], "paid")
        late_order = await self.checkout("phonepe")
        late_transaction = await self.payment(late_order)
        with patch.object(billing, "check_phonepe_status", AsyncMock(return_value={"code": "PAYMENT_SUCCESS", "data": {"merchantTransactionId": late_transaction, "amount": 16900}})):
            response = await self.client.get("/api/billing/callback/phonepe", params={"merchantTransactionId": late_transaction})
        self.assertEqual(response.status_code, 307)
        self.assertEqual((await self.client.get(f"/api/orders/{late_order['id']}")).json()["status"], "paid")

    async def test_authentication_is_required(self):
        self.app.dependency_overrides.clear()
        self.assertEqual((await self.client.get("/api/cart")).status_code, 401)
        self.assertEqual((await self.client.get("/api/wallet")).status_code, 401)
        self.assertEqual((await self.client.get("/api/addresses")).status_code, 401)

    async def test_demo_seed_merchandise_purchase_and_repeat_safety(self):
        documents = {}

        async def insert_document(query, update, upsert):
            documents.setdefault(query["_id"], {"_id": query["_id"], **update["$setOnInsert"]})
            return SimpleNamespace(upserted_id=query["_id"])

        database = SimpleNamespace(
            categories=SimpleNamespace(update_one=AsyncMock()),
            products=SimpleNamespace(update_one=AsyncMock(side_effect=insert_document)),
        )
        seeded = await seed_shop(self.conn, database, self.user_id)
        self.assertEqual(len(seeded), 6)
        tshirt = next(product for product in seeded if product["slug"] == "demo-evhive-tshirt-medium")
        self.product_id = tshirt["id"]
        self.catalog_document = documents[self.product_id]
        self.assertNotIn("price", self.catalog_document)
        self.assertNotIn("stock", self.catalog_document)
        address_id = (await self.client.get("/api/addresses")).json()[0]["id"]
        await self.add_item(1)
        response = await self.client.post("/api/orders/checkout", json={
            "address_id": address_id, "payment_method": "wallet", "coupon_code": "EVHIVEDEMO10",
        })
        self.assertEqual(response.status_code, 201, response.text)
        order = response.json()
        self.assertEqual(order["status"], "paid")
        self.assertEqual(order["items"][0]["specifications"]["size"], "M")
        self.assertEqual(order["total"], 510.19)
        self.assertEqual(await self.conn.fetchval("SELECT stock FROM evhive_products WHERE id = $1", self.product_id), 39)
        documents[self.product_id]["name"] = "Edited merchandise"
        seeded_again = await seed_shop(self.conn, database, self.user_id)
        self.assertEqual(seeded, seeded_again)
        self.assertEqual(documents[self.product_id]["name"], "Edited merchandise")
        self.assertEqual(await self.conn.fetchval("SELECT stock FROM evhive_products WHERE id = $1", self.product_id), 39)
        self.assertEqual((await self.client.get("/api/wallet")).json()["balance"], 5489.81)
        self.assertEqual(len((await self.client.get("/api/addresses")).json()), 1)
        self.assertEqual(await self.conn.fetchval("SELECT COUNT(*) FROM wallet_transactions WHERE user_id = $1 AND reference_type = 'demo_seed'", self.user_id), 1)
        await self.client.patch(f"/api/orders/{order['id']}/cancel")
        self.assertEqual((await self.client.get("/api/wallet")).json()["balance"], 6000)
        self.assertEqual(await self.conn.fetchval("SELECT stock FROM evhive_products WHERE id = $1", self.product_id), 40)

    async def test_catalog_outage_does_not_charge_checkout(self):
        address_id = await self.address()
        await self.add_item()
        with patch.object(shop, "catalog_documents", AsyncMock(side_effect=HTTPException(503, "Catalog unavailable"))):
            response = await self.client.post("/api/orders/checkout", json={"address_id": address_id})
        self.assertEqual(response.status_code, 503)
        self.assertEqual((await self.client.get("/api/wallet")).json()["balance"], 1000)
        self.assertEqual(await self.conn.fetchval("SELECT stock FROM evhive_products WHERE id = $1", self.product_id), 10)
        self.assertEqual(len((await self.client.get("/api/cart")).json()["items"]), 1)
        self.assertEqual((await self.client.get("/api/orders")).json(), [])

    async def test_interrupted_seed_reuses_postgres_ids(self):
        database = SimpleNamespace(
            categories=SimpleNamespace(update_one=AsyncMock(side_effect=RuntimeError("Mongo unavailable"))),
            products=SimpleNamespace(update_one=AsyncMock()),
        )
        with self.assertRaises(RuntimeError):
            await seed_shop(self.conn, database)
        first_rows = await self.conn.fetch("SELECT id, slug FROM evhive_products WHERE slug LIKE 'demo-evhive-%' ORDER BY id")
        self.assertEqual(len(first_rows), 6)
        database.categories.update_one.side_effect = None
        retried = await seed_shop(self.conn, database)
        self.assertEqual(retried, [dict(row) for row in first_rows])


if __name__ == "__main__":
    unittest.main()
import json
import os
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from config.catalog import catalog_batches, catalog_categories, catalog_documents, product_response
from config.database import ensure_wallet, get_pool
from config.phonepe_client import check_status, create_payment, new_merchant_transaction_id
from middleware.auth import get_current_user

router = APIRouter(prefix="/api", tags=["shop"])


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CartAdd(InputModel):
    product_id: int = Field(gt=0)
    quantity: int = Field(default=1, gt=0, le=999)


class CartUpdate(InputModel):
    quantity: int = Field(gt=0, le=999)


class AddressCreate(InputModel):
    name: str = Field(min_length=1, max_length=120)
    phone: str = Field(min_length=1, max_length=30)
    line1: str = Field(min_length=1, max_length=255)
    line2: str = Field(default="", max_length=255)
    city: str = Field(min_length=1, max_length=120)
    state: str = Field(min_length=1, max_length=120)
    postal_code: str = Field(min_length=1, max_length=20)
    country: str = Field(default="IN", pattern=r"^[A-Z]{2}$")
    is_default: bool = False


class AddressUpdate(InputModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    phone: str | None = Field(default=None, min_length=1, max_length=30)
    line1: str | None = Field(default=None, min_length=1, max_length=255)
    line2: str | None = Field(default=None, max_length=255)
    city: str | None = Field(default=None, min_length=1, max_length=120)
    state: str | None = Field(default=None, min_length=1, max_length=120)
    postal_code: str | None = Field(default=None, min_length=1, max_length=20)
    country: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    is_default: bool | None = None


class Checkout(InputModel):
    address_id: int = Field(gt=0)
    payment_method: Literal["wallet", "phonepe"] = "wallet"
    coupon_code: str | None = Field(default=None, min_length=1, max_length=50)


class Topup(InputModel):
    amount: Decimal = Field(gt=0, le=9999999, max_digits=10, decimal_places=2)


class PaymentInitiate(InputModel):
    purpose: Literal["shop_order", "wallet_topup"]
    order_id: int | None = Field(default=None, gt=0)
    amount: Decimal | None = Field(default=None, gt=0, le=9999999, max_digits=10, decimal_places=2)


class PaymentVerify(InputModel):
    merchant_transaction_id: str = Field(min_length=1, max_length=255)


class CouponValidate(InputModel):
    code: str = Field(min_length=1, max_length=50)


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


PRODUCT_SELECT = """
    SELECT p.id, p.price,
        p.discount_percent, ROUND(p.price * (1 - p.discount_percent / 100), 2) AS final_price,
        p.stock
    FROM evhive_products p
"""


async def lock_user(conn, user_id):
    await conn.fetchval("SELECT id FROM users WHERE id = $1 FOR UPDATE", user_id)


async def cart_items(conn, user_id, lock=False):
    rows = await conn.fetch(
        """
        SELECT ci.id, ci.product_id, ci.quantity,
            ROUND(p.price * (1 - p.discount_percent / 100), 2) AS unit_price,
            p.stock, p.active
        FROM evhive_cart_items ci JOIN evhive_products p ON p.id = ci.product_id
        WHERE ci.user_id = $1 ORDER BY p.id
        """ + (" FOR UPDATE OF p, ci" if lock else ""),
        user_id,
    )
    documents = await catalog_documents([row["product_id"] for row in rows])
    items = []
    for row in rows:
        document = documents.get(row["product_id"])
        if document is None:
            raise HTTPException(409, f"Product {row['product_id']} is missing from the catalog")
        items.append({**dict(row), "name": document["name"],
                      "image_url": document.get("image_url"),
                      "specifications": document.get("specifications", {})})
    return items


def public_items(items):
    return [{key: value for key, value in item.items() if key not in ("stock", "active")} for item in items]


async def coupon_discount(conn, code, subtotal):
    coupon = await conn.fetchrow(
        """SELECT * FROM evhive_coupons WHERE code = $1 AND active
        AND (expires_at IS NULL OR expires_at > NOW())""",
        code.strip().upper(),
    )
    if not coupon or subtotal < coupon["minimum_subtotal"]:
        raise HTTPException(400, "Coupon is invalid, expired, or minimum subtotal is not met")
    discount = money(subtotal * coupon["discount_percent"] / 100)
    if coupon["max_discount"] is not None:
        discount = min(discount, coupon["max_discount"])
    return coupon["code"], min(discount, subtotal)


async def change_wallet(conn, user_id, amount, reference_type, reference_id):
    await ensure_wallet(conn, user_id)
    wallet = await conn.fetchrow("SELECT * FROM wallets WHERE user_id = $1 FOR UPDATE", user_id)
    balance = money(wallet["balance"] + amount)
    if balance < 0:
        raise HTTPException(400, "Insufficient wallet balance")
    await conn.execute("UPDATE wallets SET balance = $1, updated_at = NOW() WHERE id = $2", balance, wallet["id"])
    await conn.execute(
        """INSERT INTO wallet_transactions
        (wallet_id, user_id, type, amount, balance_after, reference_type, reference_id, description)
        VALUES ($1, $2, $3, $4, $5, $6::text, $7, $6::text)""",
        wallet["id"], user_id, "credit" if amount >= 0 else "debit", abs(amount),
        balance, reference_type, reference_id,
    )
    return balance


def order_response(row):
    result = dict(row)
    for field in ("items", "address"):
        if isinstance(result[field], str):
            result[field] = json.loads(result[field])
    for item in result["items"]:
        item["unit_price"] = money(item["unit_price"])
    return result


@router.get("/shop/categories")
async def categories():
    return await catalog_categories()


@router.get("/shop/products")
async def products(
    category: str | None = None,
    search: str | None = Query(default=None, max_length=120),
    featured: bool | None = None,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    pool = await get_pool()
    result = []
    skipped = 0
    async with pool.acquire() as conn:
        async for documents in catalog_batches(category, search, featured):
            rows = await conn.fetch(
                PRODUCT_SELECT + " WHERE p.active AND p.id = ANY($1::integer[])",
                [document["_id"] for document in documents],
            )
            inventories = {row["id"]: row for row in rows}
            for document in documents:
                inventory = inventories.get(document["_id"])
                if inventory is None:
                    continue
                if skipped < offset:
                    skipped += 1
                    continue
                result.append(product_response(document, inventory))
                if len(result) == limit:
                    return result
    return result


@router.get("/shop/products/{product_id}")
async def product_detail(product_id: int):
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(PRODUCT_SELECT + " WHERE p.id = $1 AND p.active", product_id)
        if not row:
            raise HTTPException(404, "Product not found")
        document = (await catalog_documents([product_id])).get(product_id)
        if document is None:
            raise HTTPException(404, "Product not found in catalog")
        return product_response(document, row)


@router.get("/cart")
async def get_cart(current_user: dict = Depends(get_current_user)):
    pool = await get_pool()
    async with pool.acquire() as conn:
        items = await cart_items(conn, current_user["id"])
        return {"items": public_items(items), "subtotal": sum((item["unit_price"] * item["quantity"] for item in items), Decimal(0))}


async def mutate_cart(conn, user_id, product_id, quantity, item_id=None):
    product = await conn.fetchrow("SELECT stock, active FROM evhive_products WHERE id = $1 FOR UPDATE", product_id)
    if not product or not product["active"]:
        raise HTTPException(404, "Product not found")
    existing = await conn.fetchrow("SELECT * FROM evhive_cart_items WHERE user_id = $1 AND product_id = $2", user_id, product_id)
    total_quantity = quantity if item_id is not None else quantity + (existing["quantity"] if existing else 0)
    if total_quantity > min(product["stock"], 999):
        raise HTTPException(409, "Requested quantity exceeds available stock or cart limit")
    row = await conn.fetchrow(
        """INSERT INTO evhive_cart_items (user_id, product_id, quantity) VALUES ($1, $2, $3)
        ON CONFLICT (user_id, product_id) DO UPDATE SET quantity = EXCLUDED.quantity RETURNING id""",
        user_id, product_id, total_quantity,
    )
    return next(item for item in public_items(await cart_items(conn, user_id)) if item["id"] == row["id"])


@router.post("/cart/items", status_code=201)
async def add_cart_item(request: CartAdd, current_user: dict = Depends(get_current_user)):
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await lock_user(conn, current_user["id"])
        return await mutate_cart(conn, current_user["id"], request.product_id, request.quantity)


@router.patch("/cart/items/{item_id}")
async def update_cart_item(item_id: int, request: CartUpdate, current_user: dict = Depends(get_current_user)):
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await lock_user(conn, current_user["id"])
        product_id = await conn.fetchval("SELECT product_id FROM evhive_cart_items WHERE id = $1 AND user_id = $2", item_id, current_user["id"])
        if product_id is None:
            raise HTTPException(404, "Cart item not found")
        return await mutate_cart(conn, current_user["id"], product_id, request.quantity, item_id)


@router.delete("/cart/items/{item_id}", status_code=204)
async def delete_cart_item(item_id: int, current_user: dict = Depends(get_current_user)):
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await lock_user(conn, current_user["id"])
        removed = await conn.fetchval("DELETE FROM evhive_cart_items WHERE id = $1 AND user_id = $2 RETURNING id", item_id, current_user["id"])
        if removed is None:
            raise HTTPException(404, "Cart item not found")


@router.delete("/cart", status_code=204)
async def clear_cart(current_user: dict = Depends(get_current_user)):
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await lock_user(conn, current_user["id"])
        await conn.execute("DELETE FROM evhive_cart_items WHERE user_id = $1", current_user["id"])


@router.get("/addresses")
async def addresses(current_user: dict = Depends(get_current_user)):
    pool = await get_pool()
    async with pool.acquire() as conn:
        return [dict(row) for row in await conn.fetch("SELECT * FROM evhive_addresses WHERE user_id = $1 ORDER BY is_default DESC, id", current_user["id"])]


@router.post("/addresses", status_code=201)
async def create_address(request: AddressCreate, current_user: dict = Depends(get_current_user)):
    values = request.model_dump()
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await lock_user(conn, current_user["id"])
        if request.is_default:
            await conn.execute("UPDATE evhive_addresses SET is_default = FALSE WHERE user_id = $1", current_user["id"])
        columns = ", ".join(values)
        placeholders = ", ".join(f"${index}" for index in range(2, len(values) + 2))
        row = await conn.fetchrow(f"INSERT INTO evhive_addresses (user_id, {columns}) VALUES ($1, {placeholders}) RETURNING *", current_user["id"], *values.values())
        return dict(row)


@router.patch("/addresses/{address_id}")
async def update_address(address_id: int, request: AddressUpdate, current_user: dict = Depends(get_current_user)):
    values = request.model_dump(exclude_unset=True)
    if not values or any(value is None for value in values.values()):
        raise HTTPException(422, "Provide at least one non-null address field")
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await lock_user(conn, current_user["id"])
        if not await conn.fetchval("SELECT id FROM evhive_addresses WHERE id = $1 AND user_id = $2", address_id, current_user["id"]):
            raise HTTPException(404, "Address not found")
        if values.get("is_default"):
            await conn.execute("UPDATE evhive_addresses SET is_default = FALSE WHERE user_id = $1", current_user["id"])
        assignments = ", ".join(f"{field} = ${index}" for index, field in enumerate(values, 3))
        return dict(await conn.fetchrow(f"UPDATE evhive_addresses SET {assignments} WHERE id = $1 AND user_id = $2 RETURNING *", address_id, current_user["id"], *values.values()))


@router.delete("/addresses/{address_id}", status_code=204)
async def delete_address(address_id: int, current_user: dict = Depends(get_current_user)):
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await lock_user(conn, current_user["id"])
        if not await conn.fetchval("DELETE FROM evhive_addresses WHERE id = $1 AND user_id = $2 RETURNING id", address_id, current_user["id"]):
            raise HTTPException(404, "Address not found")


@router.post("/orders/checkout", status_code=201)
async def checkout(request: Checkout, current_user: dict = Depends(get_current_user)):
    user_id = current_user["id"]
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await lock_user(conn, user_id)
        address = await conn.fetchrow("SELECT * FROM evhive_addresses WHERE id = $1 AND user_id = $2", request.address_id, user_id)
        if not address:
            raise HTTPException(404, "Address not found")
        items = await cart_items(conn, user_id, lock=True)
        if not items:
            raise HTTPException(400, "Cart is empty")
        for item in items:
            if not item["active"] or item["stock"] < item["quantity"]:
                raise HTTPException(409, f"Product {item['product_id']} is unavailable or has insufficient stock")
        subtotal = money(sum(item["unit_price"] * item["quantity"] for item in items))
        code, discount = None, Decimal(0)
        if request.coupon_code:
            code, discount = await coupon_discount(conn, request.coupon_code, subtotal)
        delivery_fee = money(os.getenv("SHOP_DELIVERY_FEE", "0"))
        if not delivery_fee.is_finite() or delivery_fee < 0:
            raise HTTPException(503, "Invalid delivery fee configuration")
        total = money(subtotal - discount + delivery_fee)
        status = "paid" if request.payment_method == "wallet" or total == 0 else "pending_payment"
        snapshot = [{**item, "unit_price": str(item["unit_price"])} for item in public_items(items)]
        order = await conn.fetchrow(
            """INSERT INTO evhive_orders
            (user_id, status, payment_method, items, address, subtotal, discount, delivery_fee, total, coupon_code)
            VALUES ($1, $2, $3, $4::jsonb, $5::jsonb, $6, $7, $8, $9, $10) RETURNING *""",
            user_id, status, request.payment_method, json.dumps(snapshot), json.dumps(dict(address)),
            subtotal, discount, delivery_fee, total, code,
        )
        if request.payment_method == "wallet" and total > 0:
            await change_wallet(conn, user_id, -total, "shop_payment", order["id"])
        for item in items:
            await conn.execute("UPDATE evhive_products SET stock = stock - $1 WHERE id = $2", item["quantity"], item["product_id"])
        await conn.execute("DELETE FROM evhive_cart_items WHERE user_id = $1", user_id)
        return order_response(order)


@router.get("/orders")
async def orders(limit: int = Query(default=50, ge=1, le=100), offset: int = Query(default=0, ge=0), current_user: dict = Depends(get_current_user)):
    pool = await get_pool()
    async with pool.acquire() as conn:
        return [order_response(row) for row in await conn.fetch("SELECT * FROM evhive_orders WHERE user_id = $1 ORDER BY created_at DESC, id DESC LIMIT $2 OFFSET $3", current_user["id"], limit, offset)]


@router.get("/orders/{order_id}")
async def order_detail(order_id: int, current_user: dict = Depends(get_current_user)):
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM evhive_orders WHERE id = $1 AND user_id = $2", order_id, current_user["id"])
        if not row:
            raise HTTPException(404, "Order not found")
        return order_response(row)


@router.patch("/orders/{order_id}/cancel")
async def cancel_order(order_id: int, current_user: dict = Depends(get_current_user)):
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await lock_user(conn, current_user["id"])
        row = await conn.fetchrow("SELECT * FROM evhive_orders WHERE id = $1 AND user_id = $2 FOR UPDATE", order_id, current_user["id"])
        if not row:
            raise HTTPException(404, "Order not found")
        order = order_response(row)
        if order["status"] == "cancelled":
            return order
        if order["status"] not in ("paid", "pending_payment"):
            raise HTTPException(409, "Order can no longer be cancelled")
        for item in sorted(order["items"], key=lambda item: item["product_id"]):
            await conn.execute("UPDATE evhive_products SET stock = stock + $1 WHERE id = $2", item["quantity"], item["product_id"])
        if order["status"] == "paid" and order["total"] > 0:
            await change_wallet(conn, current_user["id"], order["total"], "shop_refund", order_id)
        await conn.execute("UPDATE evhive_orders SET status = 'cancelled', updated_at = NOW() WHERE id = $1", order_id)
        order["status"] = "cancelled"
        return order


@router.get("/wallet")
async def wallet_summary(current_user: dict = Depends(get_current_user)):
    pool = await get_pool()
    async with pool.acquire() as conn:
        wallet = await ensure_wallet(conn, current_user["id"])
        rows = await conn.fetch("SELECT * FROM wallet_transactions WHERE wallet_id = $1 ORDER BY created_at DESC, id DESC LIMIT 5", wallet["id"])
        last_added = await conn.fetchval("SELECT amount FROM wallet_transactions WHERE wallet_id = $1 AND reference_type = 'topup' AND status = 'completed' ORDER BY created_at DESC, id DESC LIMIT 1", wallet["id"])
        return {**wallet, "last_added_amount": last_added or Decimal(0), "recent_transactions": [dict(row) for row in rows]}


@router.get("/wallet/transactions")
async def wallet_transactions(limit: int = Query(default=50, ge=1, le=100), offset: int = Query(default=0, ge=0), current_user: dict = Depends(get_current_user)):
    pool = await get_pool()
    async with pool.acquire() as conn:
        return [dict(row) for row in await conn.fetch("SELECT * FROM wallet_transactions WHERE user_id = $1 ORDER BY created_at DESC, id DESC LIMIT $2 OFFSET $3", current_user["id"], limit, offset)]


async def initiate_payment(request, user_id):
    if request.purpose == "shop_order" and (request.order_id is None or request.amount is not None):
        raise HTTPException(422, "Shop payment requires order_id and must not include amount")
    if request.purpose == "wallet_topup" and (request.amount is None or request.order_id is not None):
        raise HTTPException(422, "Wallet top-up requires amount and must not include order_id")
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await lock_user(conn, user_id)
        amount = request.amount
        payment = None
        if request.purpose == "shop_order":
            order = await conn.fetchrow("SELECT * FROM evhive_orders WHERE id = $1 AND user_id = $2 FOR UPDATE", request.order_id, user_id)
            if not order:
                raise HTTPException(404, "Order not found")
            if order["status"] != "pending_payment" or order["payment_method"] != "phonepe":
                raise HTTPException(409, "Order is not awaiting PhonePe payment")
            amount = order["total"]
            payment = await conn.fetchrow("SELECT * FROM payment_orders WHERE shop_order_id = $1", request.order_id)
        transaction_id = payment["gateway_order_id"] if payment else new_merchant_transaction_id("SHOP" if request.order_id else "WAL")
        if payment:
            if payment["status"] in ("completed", "failed"):
                raise HTTPException(409, "Payment is completed or failed; cancel a failed order before checking out again")
            if payment["gateway_redirect_url"]:
                return {"payment": dict(payment), "merchant_transaction_id": transaction_id, "redirect_url": payment["gateway_redirect_url"]}
        try:
            result = await create_payment(float(amount), transaction_id, user_id, notes={"purpose": request.purpose})
        except (RuntimeError, httpx.HTTPError, ValueError) as exc:
            raise HTTPException(503, "Payment gateway unavailable or not configured") from exc
        redirect_url = result.get("data", {}).get("instrumentResponse", {}).get("redirectInfo", {}).get("url")
        if not redirect_url:
            raise HTTPException(502, "Payment gateway did not return a checkout URL")
        if not payment:
            payment = await conn.fetchrow(
                """INSERT INTO payment_orders (user_id, purpose, amount, gateway_order_id, shop_order_id, gateway_redirect_url)
                VALUES ($1, $2, $3, $4, $5, $6) RETURNING *""",
                user_id, request.purpose, amount, transaction_id, request.order_id, redirect_url,
            )
        return {"payment": dict(payment), "merchant_transaction_id": transaction_id, "redirect_url": redirect_url}


@router.post("/wallet/topup", status_code=201)
async def topup_wallet(request: Topup, current_user: dict = Depends(get_current_user)):
    return await initiate_payment(PaymentInitiate(purpose="wallet_topup", amount=request.amount), current_user["id"])


@router.post("/payments/initiate", status_code=201)
async def payment_initiate(request: PaymentInitiate, current_user: dict = Depends(get_current_user)):
    return await initiate_payment(request, current_user["id"])


async def finalize_shop_payment(conn, payment):
    async with conn.transaction():
        await lock_user(conn, payment["user_id"])
        current = await conn.fetchrow("SELECT * FROM payment_orders WHERE id = $1 FOR UPDATE", payment["id"])
        if current["status"] == "completed":
            return
        order = await conn.fetchrow("SELECT * FROM evhive_orders WHERE id = $1 FOR UPDATE", current["shop_order_id"])
        if not order or order["total"] != current["amount"]:
            raise HTTPException(409, "Payment does not match order")
        if order["status"] == "cancelled":
            await change_wallet(conn, current["user_id"], current["amount"], "shop_refund", order["id"])
        elif order["status"] == "pending_payment":
            await conn.execute("UPDATE evhive_orders SET status = 'paid', updated_at = NOW() WHERE id = $1", order["id"])
        else:
            raise HTTPException(409, "Order is not awaiting payment")
        await conn.execute("UPDATE payment_orders SET status = 'completed', updated_at = NOW() WHERE id = $1", current["id"])


@router.post("/payments/verify")
async def payment_verify(request: PaymentVerify, current_user: dict = Depends(get_current_user)):
    pool = await get_pool()
    async with pool.acquire() as conn:
        payment = await conn.fetchrow("SELECT * FROM payment_orders WHERE gateway_order_id = $1 AND user_id = $2 AND purpose IN ('shop_order', 'wallet_topup')", request.merchant_transaction_id, current_user["id"])
        if not payment:
            raise HTTPException(404, "Payment not found")
        if payment["status"] != "completed":
            try:
                result = await check_status(payment["gateway_order_id"])
            except (RuntimeError, httpx.HTTPError, ValueError) as exc:
                raise HTTPException(503, "Payment gateway unavailable or not configured") from exc
            if result.get("code") == "PAYMENT_SUCCESS":
                data = result.get("data", {})
                if data.get("merchantTransactionId") != payment["gateway_order_id"] or data.get("amount") != int(payment["amount"] * 100):
                    raise HTTPException(502, "Payment gateway returned mismatched transaction details")
                if payment["purpose"] == "shop_order":
                    await finalize_shop_payment(conn, dict(payment))
                else:
                    from routes.billing import _finalize_wallet_topup
                    await _finalize_wallet_topup(conn, dict(payment))
            elif result.get("code") in ("PAYMENT_ERROR", "PAYMENT_DECLINED"):
                await conn.execute("UPDATE payment_orders SET status = 'failed', updated_at = NOW() WHERE id = $1 AND status <> 'completed'", payment["id"])
        return dict(await conn.fetchrow("SELECT * FROM payment_orders WHERE id = $1", payment["id"]))


@router.post("/coupons/validate")
async def validate_coupon(request: CouponValidate, current_user: dict = Depends(get_current_user)):
    pool = await get_pool()
    async with pool.acquire() as conn:
        items = await cart_items(conn, current_user["id"])
        if not items:
            raise HTTPException(400, "Cart is empty")
        subtotal = money(sum(item["unit_price"] * item["quantity"] for item in items))
        code, discount = await coupon_discount(conn, request.code, subtotal)
        return {"valid": True, "code": code, "subtotal": subtotal, "discount": discount, "final_subtotal": subtotal - discount}
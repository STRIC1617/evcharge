# Hybrid shop catalog and demo purchases

## Storage

- MongoDB `products`: names, slugs, categories, descriptions, images, featured flags, and flexible `specifications` or other attributes.
- MongoDB `categories`: category names, slugs, and images.
- PostgreSQL `evhive_products`: authoritative product IDs, prices, discounts, stock, and active flags. Legacy metadata columns remain for safe migration but are no longer read by the API.
- PostgreSQL: carts, orders, purchased item/address snapshots, addresses, coupons, wallets, and payments. Shipment tracking APIs are not implemented by this change.

MongoDB product `_id` must equal the integer PostgreSQL product ID, not an ObjectId. MongoDB cannot override checkout pricing or inventory. Purchases retain the product name, image, and specifications at checkout, so later catalog edits do not change historical orders. Merchandise variants with independent stock, such as medium and large T-shirts, use separate product IDs.

## Configure MongoDB

Install dependencies from `requirements.txt`. Set these values in your local `.env`:

```env
MONGODB_URI=mongodb://127.0.0.1:27017
MONGODB_DATABASE=evhive
APP_ENV=development
```

For a local MongoDB instance using Docker:

```powershell
docker run --name evhive-mongo -p 127.0.0.1:27017:27017 -v evhive-mongo-data:/data/db -d mongo:8
```

For production, enter your MongoDB Atlas connection string directly into Render's `MONGODB_URI` environment setting. Keep credentials out of committed files. Restrict network access and database permissions. Render sets `APP_ENV=production` to prevent demo seeding.

## Migrate existing catalog data

Back up both databases and temporarily freeze legacy catalog edits. Before deploying/restarting the hybrid API, run:

```powershell
.\.venv\Scripts\python.exe -m config.migrate_catalog
```

This copies category/product metadata from PostgreSQL to MongoDB while retaining numeric IDs. It does not copy prices or stock, delete PostgreSQL data, or overwrite existing MongoDB documents. Interrupted runs can be repeated. Price-only PostgreSQL inventory rows without legacy names/slugs are skipped.

After migration, edit catalog metadata in MongoDB rather than the legacy PostgreSQL columns. Product filters use MongoDB metadata, while active inventory and prices come from PostgreSQL. Missing MongoDB configuration or connection failures return HTTP 503, rather than silently serving stale PostgreSQL metadata. Order history, cancellation, and wallets remain available without MongoDB.

## Insert demo data in both databases

Start the API once to initialize PostgreSQL tables, then run against development databases:

```powershell
.\.venv\Scripts\python.exe -m config.seed_shop --confirm-demo
```

This inserts three categories and six products: a charging cable, portable charger, medium/large EVHIVE T-shirts, travel bottle, and keychain. MongoDB stores flexible catalog details; PostgreSQL stores matching inventory and prices plus coupon `EVHIVEDEMO10` (10% off, minimum subtotal INR 100, maximum discount INR 500). Product IDs are printed for use in API requests. Demo image URLs are null; set your real product images in MongoDB.

Re-running preserves existing stock, prices, disabled products, edited documents, and coupon settings. PostgreSQL IDs are committed before MongoDB writes so a failed MongoDB write can be retried with the same IDs. The databases do not share a transaction; retry the command after an interruption. Partial products are not listed until matching catalog documents exist.

To prepare an existing test user for purchasing, register/login through the normal auth endpoints, obtain the user's numeric ID, and run (replace 123 with that ID):

```powershell
.\.venv\Scripts\python.exe -m config.seed_shop --confirm-demo --user-id 123
```

This also adds a demo shipping address and a one-time INR 5000 wallet credit with a ledger entry. It does not reset a user's balance or add duplicate credit on reruns. Use only disposable test accounts. The command requires explicit confirmation and rejects production environment settings. No dummy orders or fake successful gateway payments are created.

## Purchase merchandise and other products

Catalog endpoints are public; other requests below need `Authorization: Bearer <access_token>`.

1. `GET /api/shop/products?category=demo-evhive-merchandise` to choose a merchandise variant, or use the accessories/chargers categories.
2. `POST /api/cart/items` with `{"product_id": 123, "quantity": 1}` using an ID from the catalog.
3. `GET /api/addresses` to obtain the demo address ID, or `POST /api/addresses` to add a real address.
4. Optionally `POST /api/coupons/validate` with `{"code": "EVHIVEDEMO10"}`.
5. `POST /api/orders/checkout` with `{"address_id": 123, "payment_method": "wallet", "coupon_code": "EVHIVEDEMO10"}` using the correct address ID. Prices, discounts, delivery fees, wallet debits, and stock updates are calculated by the server.
6. `GET /api/orders` or `GET /api/orders/<id>` to view the purchase. `PATCH /api/orders/<id>/cancel` restores stock and refunds paid eligible orders to the wallet, once only.

For online payment, checkout with `payment_method=phonepe`, then `POST /api/payments/initiate` with `{"purpose": "shop_order", "order_id": 123}`. Follow the returned checkout URL and verify using `POST /api/payments/verify` with the returned `merchant_transaction_id`. PhonePe credentials and callback URLs must be configured; the app does not fake payment success. The expensive demo charger may require a real verified wallet top-up or PhonePe checkout.

## Publish products with different attributes

After startup applies schema changes, create inventory in PostgreSQL:

```sql
INSERT INTO evhive_products (price, discount_percent, stock, active)
VALUES (599, 10, 40, FALSE) RETURNING id;
```

Create a MongoDB product document using that returned ID:

```json
{
  "_id": 123,
  "name": "EVHIVE T-Shirt",
  "slug": "evhive-tshirt-medium",
  "category": "merchandise",
  "description": "EVHIVE cotton T-shirt",
  "image_url": "https://your-cdn.example/tshirt.jpg",
  "featured": true,
  "specifications": {"size": "M", "color": "Black", "material": "Cotton"}
}
```

Create its MongoDB category if needed, for example `{"_id": 123, "name": "Merchandise", "slug": "merchandise", "image_url": null}`. Category IDs are independent of product IDs. Keep slugs unique within each collection and supply the core product metadata fields shown above. Additional attributes can vary without adding SQL columns.

Publish with `UPDATE evhive_products SET active = TRUE WHERE id = 123;`. Withdraw products using `active = FALSE`, rather than deleting metadata needed by existing carts. There is no admin publishing API or automatic cross-database transaction in this change.

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p 'test_*.py' -v
```

Tests use rollback-isolated PostgreSQL transactions and mocked MongoDB operations. They cover merchandise purchases, immutable snapshots, stock/refund behavior, seed reruns, migration, gateway verification, and outage handling. Perform a live migration/seed and catalog smoke test with your configured MongoDB instance before rollout.
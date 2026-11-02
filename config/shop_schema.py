async def ensure_shop_tables(conn) -> None:
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS evhive_categories (
            id SERIAL PRIMARY KEY,
            name VARCHAR(120) NOT NULL,
            slug VARCHAR(120) UNIQUE NOT NULL,
            image_url TEXT
        );
        CREATE TABLE IF NOT EXISTS evhive_products (
            id SERIAL PRIMARY KEY,
            category_id INTEGER NOT NULL REFERENCES evhive_categories(id),
            name VARCHAR(255) NOT NULL,
            slug VARCHAR(255) UNIQUE NOT NULL,
            price NUMERIC(10,2) NOT NULL CHECK (price >= 0),
            discount_percent NUMERIC(5,2) NOT NULL DEFAULT 0 CHECK (discount_percent BETWEEN 0 AND 100),
            image_url TEXT,
            stock INTEGER NOT NULL DEFAULT 0 CHECK (stock >= 0),
            description TEXT NOT NULL DEFAULT '',
            featured BOOLEAN NOT NULL DEFAULT FALSE,
            active BOOLEAN NOT NULL DEFAULT TRUE
        );
        ALTER TABLE evhive_products ALTER COLUMN category_id DROP NOT NULL;
        ALTER TABLE evhive_products ALTER COLUMN name SET DEFAULT '';
        ALTER TABLE evhive_products ALTER COLUMN slug DROP NOT NULL;
        CREATE TABLE IF NOT EXISTS evhive_cart_items (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            product_id INTEGER NOT NULL REFERENCES evhive_products(id),
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            UNIQUE (user_id, product_id)
        );
        CREATE TABLE IF NOT EXISTS evhive_addresses (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name VARCHAR(120) NOT NULL,
            phone VARCHAR(30) NOT NULL,
            line1 VARCHAR(255) NOT NULL,
            line2 VARCHAR(255) NOT NULL DEFAULT '',
            city VARCHAR(120) NOT NULL,
            state VARCHAR(120) NOT NULL,
            postal_code VARCHAR(20) NOT NULL,
            country VARCHAR(2) NOT NULL DEFAULT 'IN',
            is_default BOOLEAN NOT NULL DEFAULT FALSE
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_evhive_default_address ON evhive_addresses(user_id) WHERE is_default;
        CREATE TABLE IF NOT EXISTS evhive_coupons (
            id SERIAL PRIMARY KEY,
            code VARCHAR(50) UNIQUE NOT NULL,
            discount_percent NUMERIC(5,2) NOT NULL CHECK (discount_percent > 0 AND discount_percent <= 100),
            minimum_subtotal NUMERIC(10,2) NOT NULL DEFAULT 0 CHECK (minimum_subtotal >= 0),
            max_discount NUMERIC(10,2) CHECK (max_discount >= 0),
            expires_at TIMESTAMP,
            active BOOLEAN NOT NULL DEFAULT TRUE
        );
        CREATE TABLE IF NOT EXISTS evhive_orders (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            status VARCHAR(30) NOT NULL,
            payment_method VARCHAR(20) NOT NULL,
            items JSONB NOT NULL,
            address JSONB NOT NULL,
            subtotal NUMERIC(10,2) NOT NULL,
            discount NUMERIC(10,2) NOT NULL DEFAULT 0,
            delivery_fee NUMERIC(10,2) NOT NULL,
            total NUMERIC(10,2) NOT NULL,
            coupon_code VARCHAR(50),
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE payment_orders ADD COLUMN IF NOT EXISTS shop_order_id INTEGER REFERENCES evhive_orders(id);
        ALTER TABLE payment_orders ADD COLUMN IF NOT EXISTS gateway_redirect_url TEXT;
        CREATE INDEX IF NOT EXISTS idx_evhive_orders_user ON evhive_orders(user_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_evhive_addresses_user ON evhive_addresses(user_id);
        CREATE INDEX IF NOT EXISTS idx_evhive_products_category ON evhive_products(category_id);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_evhive_order_payment ON payment_orders(shop_order_id) WHERE shop_order_id IS NOT NULL;
        """
    )
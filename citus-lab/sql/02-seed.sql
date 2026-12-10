-- 合成データの生成。コーディネータで INSERT すれば Citus が勝手にワーカへ分散する。
-- generate_series で大量のデータをサーバ側で作る（アプリを通さない）。

-- 商品のカタログ（参照テーブル — すべてのワーカに複製される）
INSERT INTO products (product_id, name, category, price)
SELECT
    g,
    'Product ' || g,
    (ARRAY['ELECTRONICS','BOOKS','CLOTHING','HOME','TOYS'])[1 + (g % 5)],
    round((5 + random() * 500)::numeric, 2)
FROM generate_series(1, 1000) g;

-- 顧客（分散テーブル）
INSERT INTO customers (customer_id, name, region, tier)
SELECT
    g,
    'Customer ' || g,
    (ARRAY['US','EU','APAC','LATAM','MEA'])[1 + (g % 5)],
    (ARRAY['STANDARD','STANDARD','STANDARD','PREMIUM','VIP'])[1 + (g % 5)]
FROM generate_series(1, 50000) g;

-- 注文（分散テーブル、customers と co-located）
-- 顧客あたり平均 4 件
INSERT INTO orders (order_id, customer_id, order_date, status, amount)
SELECT
    g,
    1 + (g % 50000),                                    -- customer_id
    DATE '2024-01-01' + (random() * 364)::int,
    (ARRAY['PENDING','PAID','SHIPPED','DELIVERED','CANCELLED'])[1 + (g % 5)],
    round((10 + random() * 2000)::numeric, 2)
FROM generate_series(1, 200000) g;

-- 注文の明細（分散テーブル、同じ co-location）
-- 注文あたり 1〜3 件
INSERT INTO order_items (order_id, customer_id, product_id, quantity, unit_price)
SELECT
    o.order_id,
    o.customer_id,
    1 + (floor(random() * 1000))::bigint,               -- product_id
    1 + (floor(random() * 5))::int,                     -- quantity
    round((5 + random() * 500)::numeric, 2)
FROM orders o,
     generate_series(1, 1 + (o.order_id % 3)) item;

-- 統計の更新（クエリプランナが正しく判断できるように）
ANALYZE customers;
ANALYZE orders;
ANALYZE order_items;
ANALYZE products;

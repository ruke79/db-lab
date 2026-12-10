-- ═══════════════════════════════════════════════════════════════════
--  Citus のテーブル設計 — この実習の核心
-- ═══════════════════════════════════════════════════════════════════
--
-- sharding-lab の手製の実装は「orders 一つ」だけを扱っていた。
-- 交差シャードの結合を避けるために、あえて単純に保っていたからだ。
--
-- ここでは現実的なスキーマを作る: customers, orders, order_items, products。
-- そして Citus の三つのテーブル型を、それぞれいつ使うのかを見せる。

-- ───────────────────────────────────────────────────────────────────
--  1) まず普通のテーブルとして作る（まだ分散しない）
-- ───────────────────────────────────────────────────────────────────
CREATE TABLE customers (
    customer_id  BIGINT NOT NULL,
    name         TEXT NOT NULL,
    region       TEXT NOT NULL,
    tier         TEXT NOT NULL DEFAULT 'STANDARD',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (customer_id)
);

CREATE TABLE orders (
    order_id     BIGINT NOT NULL,
    customer_id  BIGINT NOT NULL,
    order_date   DATE NOT NULL,
    status       TEXT NOT NULL,
    amount       NUMERIC(12,2) NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- 分散キー（customer_id）が PK に含まれていなければならない（Citus の制約）
    PRIMARY KEY (customer_id, order_id)
);

CREATE TABLE order_items (
    order_id     BIGINT NOT NULL,
    customer_id  BIGINT NOT NULL,      -- 分散キーをここにも置く（co-location のため）
    product_id   BIGINT NOT NULL,
    quantity     INT NOT NULL,
    unit_price   NUMERIC(12,2) NOT NULL,
    PRIMARY KEY (customer_id, order_id, product_id)
);

CREATE TABLE products (
    product_id   BIGINT NOT NULL,
    name         TEXT NOT NULL,
    category     TEXT NOT NULL,
    price        NUMERIC(12,2) NOT NULL,
    PRIMARY KEY (product_id)
);

-- ───────────────────────────────────────────────────────────────────
--  2) 分散テーブル（distributed table）— customer_id でシャーディング
-- ───────────────────────────────────────────────────────────────────
--
-- create_distributed_table(テーブル, 分散キー) を呼ぶと、Citus がこのテーブルを
-- 32（既定）のシャードに割ってワーカへ散らす。
--
-- ★ colocate_with = 'customers' が核心だ ★
--   同じ customer_id は必ず同じワーカの同じシャードに置かれる。
--   customers・orders・order_items の同じ顧客のデータが物理的に同じワーカに集まる。
--   => この三つのテーブル間の「同じ顧客の中での結合」はワーカのローカルで終わる。
--      ネットワークを越える交差シャードの結合が起きない。
--
--   これが、手製の実装では表現すらできなかったことを Citus がやってのける仕組みだ。
--   手製の実装は「orders だけ」をシャーディングしたので、orders と customers の
--   結合そのものができなかった。

SELECT create_distributed_table('customers', 'customer_id');
SELECT create_distributed_table('orders', 'customer_id', colocate_with => 'customers');
SELECT create_distributed_table('order_items', 'customer_id', colocate_with => 'customers');

-- ───────────────────────────────────────────────────────────────────
--  3) 参照テーブル（reference table）— すべてのワーカに複製する
-- ───────────────────────────────────────────────────────────────────
--
-- products は大きくなく（商品のカタログ）、どの顧客の注文にも結合される。
-- こういうテーブルを分散させると、order_items（顧客ごとに散っている）と結合するたびに
-- 交差シャードの結合が起きる。
--
-- 代わりに reference table にすると、products が「すべてのワーカへ丸ごと複製」される。
-- どのワーカにもローカルに products があるので、order_items との結合が
-- ワーカのローカルで終わる。
--
-- 引き換え: products への書き込みはすべてのワーカへ伝えなければならないので遅い。
--           読みが中心の、小さな参照データにだけ使う。
--
-- 考え方は「読み取りレプリカ」を手で用意するのと同じだ。
-- Citus はそれをテーブル型の一つとして提供する。

SELECT create_reference_table('products');

-- ───────────────────────────────────────────────────────────────────
--  4) 索引（分散テーブルにも普通に作れる — Postgres のまま）
-- ───────────────────────────────────────────────────────────────────
CREATE INDEX idx_orders_date ON orders (order_date);
CREATE INDEX idx_orders_status ON orders (status);
CREATE INDEX idx_items_product ON order_items (product_id);

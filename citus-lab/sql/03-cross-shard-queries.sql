-- ═══════════════════════════════════════════════════════════════════
--  交差シャードのクエリのデモ — 手製の実装では「表現できないか遅かった」もの
-- ═══════════════════════════════════════════════════════════════════
--
-- 各クエリの前に EXPLAIN を付けて、Citus がこれをどう実行するのかを見ること。
-- （スクリプト 03-query-demos.sh が EXPLAIN と一緒に実行してくれる）
--
-- 見るところ:
--   - "Custom Scan (Citus Adaptive)" の下で、いくつのワーカへ行ったか
--   - single-shard（ワーカ 1 台）なのか multi-shard（全部）なのか

-- ───────────────────────────────────────────────────────────────────
--  A. 単一顧客の照会 — 単一シャードへルーティング（手製の実装でもできたこと）
-- ───────────────────────────────────────────────────────────────────
-- customer_id で絞る -> co-location のおかげで一つのワーカですべての結合が終わる。
-- これは手製の実装の「customer_id からシャードを引く」と同じだ。結合が増えただけ。
-- @NAME single_customer_join
SELECT c.name, c.tier, o.order_id, o.amount, o.status
FROM customers c
JOIN orders o ON o.customer_id = c.customer_id
WHERE c.customer_id = 12345
ORDER BY o.order_date DESC
LIMIT 10;

-- ───────────────────────────────────────────────────────────────────
--  B. 顧客 + 注文 + 明細 + 商品の 4 重結合（単一顧客）
-- ───────────────────────────────────────────────────────────────────
-- ここでは products が参照テーブルなので、すべてのワーカにある。
-- customer_id で絞られるため、一つのワーカで 4 つのテーブルの結合が全部ローカルに終わる。
-- ★ 手製の実装ではこのクエリを作ること自体ができなかった（orders だけをシャーディングしたので）。★
-- @NAME four_way_join_single_customer
SELECT c.name, o.order_id, p.name AS product, oi.quantity, oi.unit_price
FROM customers c
JOIN orders o       ON o.customer_id = c.customer_id
JOIN order_items oi ON oi.customer_id = c.customer_id AND oi.order_id = o.order_id
JOIN products p     ON p.product_id = oi.product_id
WHERE c.customer_id = 12345
ORDER BY o.order_date DESC
LIMIT 20;

-- ───────────────────────────────────────────────────────────────────
--  C. 全件の集計 — すべてのシャードへ撒いて並列に実行し、足し合わせる（multi-shard）
-- ───────────────────────────────────────────────────────────────────
-- customer_id の絞りがない -> Citus が 32 のシャード全部で並列に数えてまとめる。
-- ミドルウェアの scatter-gather と同じ考えだが、
-- Citus はワーカで部分集計まで済ませ、コーディネータはまとめるだけだ（そのぶん効率がよい）。
-- @NAME global_aggregate
SELECT status, count(*) AS cnt, round(avg(amount), 2) AS avg_amount
FROM orders
GROUP BY status
ORDER BY cnt DESC;

-- ───────────────────────────────────────────────────────────────────
--  D. 地域ごとの売上の上位 — 分散した結合 + 集計（本物の分析クエリ）
-- ───────────────────────────────────────────────────────────────────
-- customers と orders を region でまとめて集計する。
-- どちらも customer_id で co-located なので、結合は各ワーカのローカルで起き、
-- コーディネータは部分の結果だけをまとめる。
-- @NAME revenue_by_region
SELECT c.region,
       count(DISTINCT o.order_id) AS orders,
       round(sum(o.amount), 2) AS revenue
FROM customers c
JOIN orders o ON o.customer_id = c.customer_id
WHERE o.status = 'DELIVERED'
GROUP BY c.region
ORDER BY revenue DESC;

-- ───────────────────────────────────────────────────────────────────
--  E. カテゴリごとのベストセラー — 参照テーブルの結合の効き
-- ───────────────────────────────────────────────────────────────────
-- order_items（分散）JOIN products（参照）。
-- products がすべてのワーカに複製されているので、この大きな結合がワーカのローカルで並列に走る。
-- products を分散テーブルにしていたら、ここで交差シャードの結合が起きていた。
-- @NAME bestsellers_by_category
SELECT p.category,
       p.name,
       sum(oi.quantity) AS units_sold
FROM order_items oi
JOIN products p ON p.product_id = oi.product_id
GROUP BY p.category, p.name
ORDER BY units_sold DESC
LIMIT 10;

-- Hash パーティショニング: customer_id を基準に 8 つのパーティションへ均等に散らす
CREATE TABLE orders_hash (
    id           BIGINT NOT NULL,
    customer_id  INT NOT NULL,
    order_date   DATE NOT NULL,
    region       VARCHAR(10) NOT NULL,
    amount       NUMERIC(10,2) NOT NULL,
    status       VARCHAR(20) NOT NULL,
    created_at   TIMESTAMP NOT NULL DEFAULT now(),
    PRIMARY KEY (id, customer_id)
) PARTITION BY HASH (customer_id);

DO $$
DECLARE
    i INT;
BEGIN
    FOR i IN 0..7 LOOP
        EXECUTE format(
            'CREATE TABLE orders_hash_%s PARTITION OF orders_hash FOR VALUES WITH (MODULUS 8, REMAINDER %s)',
            i, i
        );
    END LOOP;
END $$;

-- パーティションキーそのものに索引が要る。
-- PRIMARY KEY (id, customer_id) は先頭の列が id なので
-- WHERE customer_id = ? には使えない。これがないと、プルーニングで
-- パーティション 1 つまで絞っておいてもその中を全部なめる（250 万行の seq scan）。
-- 「プルーニングは索引の代わりにならない」 — README の比較の結果を参照。
CREATE INDEX idx_hash_customer_id ON orders_hash (customer_id);
CREATE INDEX idx_hash_order_date ON orders_hash (order_date);
CREATE INDEX idx_hash_region ON orders_hash (region);

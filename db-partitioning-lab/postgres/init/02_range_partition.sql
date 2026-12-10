-- Range パーティショニング: order_date を基準に月ごとのパーティション
CREATE TABLE orders_range (
    id           BIGINT NOT NULL,
    customer_id  INT NOT NULL,
    order_date   DATE NOT NULL,
    region       VARCHAR(10) NOT NULL,
    amount       NUMERIC(10,2) NOT NULL,
    status       VARCHAR(20) NOT NULL,
    created_at   TIMESTAMP NOT NULL DEFAULT now(),
    PRIMARY KEY (id, order_date)
) PARTITION BY RANGE (order_date);

-- 2024 年 1〜12 月のパーティションを繰り返しで作る
DO $$
DECLARE
    m INT;
    start_date DATE;
    end_date DATE;
    part_name TEXT;
BEGIN
    FOR m IN 1..12 LOOP
        start_date := make_date(2024, m, 1);
        end_date := (start_date + INTERVAL '1 month')::date;
        part_name := format('orders_range_2024_%02s', m);
        EXECUTE format(
            'CREATE TABLE %I PARTITION OF orders_range FOR VALUES FROM (%L) TO (%L)',
            part_name, start_date, end_date
        );
    END LOOP;
END $$;

-- 範囲から外れる値（過去・未来のデータ）を受けるための既定パーティション
CREATE TABLE orders_range_default PARTITION OF orders_range DEFAULT;

CREATE INDEX idx_range_customer_id ON orders_range (customer_id);
CREATE INDEX idx_range_region ON orders_range (region);

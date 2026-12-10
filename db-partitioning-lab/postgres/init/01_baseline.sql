-- 比較の基準になる「パーティショニングのない」テーブル
CREATE TABLE orders_baseline (
    id           BIGINT NOT NULL,
    customer_id  INT NOT NULL,
    order_date   DATE NOT NULL,
    region       VARCHAR(10) NOT NULL,
    amount       NUMERIC(10,2) NOT NULL,
    status       VARCHAR(20) NOT NULL,
    created_at   TIMESTAMP NOT NULL DEFAULT now(),
    PRIMARY KEY (id)
);

CREATE INDEX idx_baseline_order_date ON orders_baseline (order_date);
CREATE INDEX idx_baseline_customer_id ON orders_baseline (customer_id);
CREATE INDEX idx_baseline_region ON orders_baseline (region);

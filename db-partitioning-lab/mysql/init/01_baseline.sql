-- 比較の基準になる「パーティショニングのない」テーブル
CREATE TABLE orders_baseline (
    id           BIGINT NOT NULL,
    customer_id  INT NOT NULL,
    order_date   DATE NOT NULL,
    region       VARCHAR(10) NOT NULL,
    amount       DECIMAL(10,2) NOT NULL,
    status       VARCHAR(20) NOT NULL,
    created_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY idx_baseline_order_date (order_date),
    KEY idx_baseline_customer_id (customer_id),
    KEY idx_baseline_region (region)
) ENGINE=InnoDB;

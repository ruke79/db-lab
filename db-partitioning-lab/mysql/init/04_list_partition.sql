-- List パーティショニング: region を基準に
-- 注意: MySQL の LIST パーティショニングには、PostgreSQL と違って
-- 「残りの値を受ける DEFAULT パーティション」がない。
-- ここに並んでいない region の値で INSERT するとエラーになる。
-- （データ生成器は下の 5 つの値だけを使うようにしてある: US, EU, APAC, LATAM, MEA）
CREATE TABLE orders_list (
    id           BIGINT NOT NULL,
    customer_id  INT NOT NULL,
    order_date   DATE NOT NULL,
    region       VARCHAR(10) NOT NULL,
    amount       DECIMAL(10,2) NOT NULL,
    status       VARCHAR(20) NOT NULL,
    created_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id, region),
    KEY idx_list_order_date (order_date),
    KEY idx_list_customer_id (customer_id)
) ENGINE=InnoDB
PARTITION BY LIST COLUMNS (region) (
    PARTITION p_us    VALUES IN ('US'),
    PARTITION p_eu    VALUES IN ('EU'),
    PARTITION p_apac  VALUES IN ('APAC'),
    PARTITION p_latam VALUES IN ('LATAM'),
    PARTITION p_mea   VALUES IN ('MEA')
);

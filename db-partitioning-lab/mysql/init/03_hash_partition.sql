-- Hash パーティショニング: customer_id を基準に 8 分割（MySQL 内蔵の HASH。剰余は自動）
CREATE TABLE orders_hash (
    id           BIGINT NOT NULL,
    customer_id  INT NOT NULL,
    order_date   DATE NOT NULL,
    region       VARCHAR(10) NOT NULL,
    amount       DECIMAL(10,2) NOT NULL,
    status       VARCHAR(20) NOT NULL,
    created_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id, customer_id),
    -- パーティションキーの索引。PRIMARY KEY (id, customer_id) は先頭が id なので
    -- WHERE customer_id = ? には使えない。これがないとパーティション 1 つを丸ごとなめる。
    KEY idx_hash_customer_id (customer_id),
    KEY idx_hash_order_date (order_date),
    KEY idx_hash_region (region)
) ENGINE=InnoDB
PARTITION BY HASH (customer_id)
PARTITIONS 8;

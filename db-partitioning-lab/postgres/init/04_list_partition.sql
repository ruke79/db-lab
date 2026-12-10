-- List パーティショニング: region を基準に
CREATE TABLE orders_list (
    id           BIGINT NOT NULL,
    customer_id  INT NOT NULL,
    order_date   DATE NOT NULL,
    region       VARCHAR(10) NOT NULL,
    amount       NUMERIC(10,2) NOT NULL,
    status       VARCHAR(20) NOT NULL,
    created_at   TIMESTAMP NOT NULL DEFAULT now(),
    PRIMARY KEY (id, region)
) PARTITION BY LIST (region);

CREATE TABLE orders_list_us    PARTITION OF orders_list FOR VALUES IN ('US');
CREATE TABLE orders_list_eu    PARTITION OF orders_list FOR VALUES IN ('EU');
CREATE TABLE orders_list_apac  PARTITION OF orders_list FOR VALUES IN ('APAC');
CREATE TABLE orders_list_latam PARTITION OF orders_list FOR VALUES IN ('LATAM');
CREATE TABLE orders_list_mea   PARTITION OF orders_list FOR VALUES IN ('MEA');
-- PostgreSQL は MySQL と違って、残りの値をすべて受ける DEFAULT パーティションを持てる
CREATE TABLE orders_list_other PARTITION OF orders_list DEFAULT;

CREATE INDEX idx_list_order_date ON orders_list (order_date);
CREATE INDEX idx_list_customer_id ON orders_list (customer_id);

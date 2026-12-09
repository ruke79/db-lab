-- シャード 1 つにつき 1 つ作られる単純なテーブル。パーティショニングはなし（DB インスタンス自体が既にシャード）。
CREATE TABLE orders (
    id           BIGINT NOT NULL AUTO_INCREMENT,
    customer_id  INT NOT NULL,
    order_date   DATE NOT NULL,
    region       VARCHAR(10) NOT NULL,
    amount       DECIMAL(10,2) NOT NULL,
    status       VARCHAR(20) NOT NULL,
    created_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY idx_customer_id (customer_id)
) ENGINE=InnoDB;

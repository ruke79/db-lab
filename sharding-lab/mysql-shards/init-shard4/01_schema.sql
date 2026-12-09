-- shard4 専用のスキーマ。
-- 既存 4 シャードと同じだが、AUTO_INCREMENT の開始値を 10 億まで飛ばす。
--
-- 理由:
--  1) リシャーディングでこのシャードに移ってくる行は「元の id をそのまま保って」入る。
--     （バックフィルが id を保存しないと、アプリが握っていた id が壊れる）
--     その id は既存シャードで生成された値なので、だいたい小さな数になる。
--  2) shard4 が新しく生成する id がその範囲と重なれば PK 衝突が起きる。
--  3) increment=4 の体系では 5 番目のシャードに与える固有の offset がないため、
--     「開始値を大きく飛ばす」方式で衝突を回避する。
--
-- これはあくまで実習用の回避策。本番では Snowflake / ULID のような
-- シャード非依存の ID 生成器を使うのが正解。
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
) ENGINE=InnoDB AUTO_INCREMENT=1000000001;

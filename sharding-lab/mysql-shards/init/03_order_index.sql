-- グローバルセカンダリインデックス: order_id -> customer_id のマッピング。
--
-- このテーブルは order_id でシャーディングされる。つまりある order_index 行がどのシャードに
-- あるかは ring.resolve(str(order_id)) で決まる。
-- このシャードは、その注文の原本（orders 行）があるシャードと違うことがある — それが正常。
--
-- 参照の流れ:
--   order_id --[マッピングのリング]--> マッピングシャードで customer_id を得る
--            --[注文のリング]------> 注文シャードで実際の orders 行を得る
CREATE TABLE IF NOT EXISTS order_index (
    order_id     BIGINT NOT NULL,
    customer_id  INT NOT NULL,       -- これで原本の注文シャードを探す
    created_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (order_id)
) ENGINE=InnoDB;

-- マッピング書き込み失敗の復旧ログ。
--
-- 原本の注文は customer_id シャードへ、マッピングは order_id シャードへ書かれるので、
-- 1 つのローカルトランザクションにまとめられない。マッピングシャードが落ちていれば書けない。
--
-- 第 4 段の dual_write_repair_log と同じ解法:
--   注文は既に成功しているので、書けなかったマッピングをここに記録して後で再生する。
--   このログは「注文が成功したシャード」（= customer_id シャード）に残す。そのシャードは
--   生きていることが保証される（今まさに注文を書いたので）ため、障害点が増えない。
--
-- 復旧までは order_id 参照がその注文を見つけられないことがある（結果整合）。
CREATE TABLE IF NOT EXISTS index_repair_log (
    id            BIGINT NOT NULL AUTO_INCREMENT,
    order_id      BIGINT NOT NULL,
    customer_id   INT NOT NULL,
    target_shard  VARCHAR(32) NOT NULL,   -- マッピングがあるべきシャード（order_id リング基準）
    reason        VARCHAR(255) NULL,
    created_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    repaired_at   TIMESTAMP NULL DEFAULT NULL,
    PRIMARY KEY (id),
    KEY idx_pending (repaired_at, id),
    UNIQUE KEY uk_order (order_id)
) ENGINE=InnoDB;

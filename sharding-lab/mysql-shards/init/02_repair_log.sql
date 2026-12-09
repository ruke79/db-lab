-- dual-write 復旧ログ（第 4 段・障害実習）。
--
-- 問題の状況:
--   リシャーディングの DUAL_WRITE 区間では、1 リクエストが 2 シャードに書く。
--   主シャードは成功したが、副シャードが落ちていたらどうするか？
--
--   (A) リクエスト全体を失敗させる
--       -> データは安全だが、副シャードの障害がそのままサービス障害になる。
--          リシャーディング中という理由だけで可用性が半分に落ちることになる。
--
--   (B) 主シャードの書き込みは成功と認め、書けなかった事実を記録して後で復旧する
--       -> 可用性を守りながら、最終的に一貫性を回復する。
--
--   この実習は (B) を採り、その「記録」がまさにこのテーブル。
--   記録自体は主シャード（= 書き込みが成功したシャード）に残すので、障害点が増えない。
--
-- 注意: このテーブルに溜まった項目が復旧されるまで、2 つのリングのデータは一致しない。
--       したがって cutover の前に pending が必ず 0 でなければならない（verify で確認）。
CREATE TABLE IF NOT EXISTS dual_write_repair_log (
    id            BIGINT NOT NULL AUTO_INCREMENT,
    order_id      BIGINT NOT NULL,
    customer_id   INT NOT NULL,
    target_shard  VARCHAR(32) NOT NULL,
    reason        VARCHAR(255) NULL,
    created_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    repaired_at   TIMESTAMP NULL DEFAULT NULL,
    PRIMARY KEY (id),
    -- 未復旧の項目を速く見つけるためのインデックス
    KEY idx_pending (repaired_at, id),
    -- 同じ注文を同じ対象シャードへ重複して記録しない
    UNIQUE KEY uk_order_target (order_id, target_shard)
) ENGINE=InnoDB;

# シャーディング実習（第 2 段）— Spring Boot 実装

アプリケーションレベルのシャーディング: `customer_id` を Consistent Hashing で
独立した 4 つの MySQL インスタンス（= 物理シャード）のいずれかにルーティングする。

シャードキーを選んだ理由と、リシャーディングに備えた設計の根拠は `../SHARD_KEY_DESIGN.md` を参照。

## 構造

```
sharding-lab/
├── SHARD_KEY_DESIGN.md         # シャードキーの設計文書（必読）
├── docker-compose-shards.yml   # 独立した MySQL 4 台（shard0〜shard3）
├── mysql-shards/init/          # 各シャード共通のスキーマ（orders テーブル）
├── spring-app/                 # Spring Boot 実装
│   └── src/main/java/com/shardlab/
│       ├── config/             # シャード DataSource の設定
│       ├── routing/            # Consistent Hashing のリング + リクエストごとのルーティング
│       ├── domain/             # Order ドメイン
│       ├── repository/         # シャードを認識する JdbcTemplate repository
│       └── web/                # REST コントローラ
├── python-app/                 # FastAPI 実装
└── node-app/                   # Express 実装
```

## 動作の要点

1. リクエストが来たら `customer_id` を `ConsistentHashRing.resolve()` に入れ、
   どの物理シャード（shard0〜3）へ行くべきかを決める。
2. `ShardContext`（ThreadLocal）にそのシャード id を保存する。
3. `ShardRoutingDataSource`（Spring の `AbstractRoutingDataSource`）が、実際にクエリを
   実行する時点で `ShardContext` を読み、適切な物理 DataSource へ接続を渡す。
4. クエリが終わったら `ShardContext` を必ず clear する（スレッド再利用でシャードが混ざるのを防ぐ）。

## 実行

```bash
# 1. シャード 4 台を起動
docker compose -f docker-compose-shards.yml up -d
docker compose -f docker-compose-shards.yml ps   # healthy になるまで待つ

# 2. Spring アプリのビルド・実行（Java 17、Maven が必要 — mvnw ラッパは含めていない）
cd spring-app && mvn spring-boot:run
# あるいは: mvn clean package && java -jar target/sharding-lab-1.0.0.jar

# 3. （別ターミナルで）注文を作る
curl -X POST http://localhost:8080/api/orders \
  -H "Content-Type: application/json" \
  -d '{"customerId": 12345, "orderDate": "2024-06-15", "region": "US", "amount": 99.99, "status": "PAID"}'
# 応答例: {"id": 1, "shardId": "shard2"}   <- どのシャードへ行ったかがすぐ分かる

# 4. 参照
curl "http://localhost:8080/api/orders?customerId=12345"

# 5. 大量に作ってから分散を確認
curl http://localhost:8080/api/admin/distribution
```

`GET /api/admin/distribution` で各シャードに実際どれだけ積まれたかを見れば、
Consistent Hashing がどれほど均等に分散させるかを目で確かめられる。
仮想ノード数（`app.ring.virtual-nodes`、既定 150）を減らすと分散が均等でなくなることも、
自分で実験できる。

## 第 1 段（パーティショニング）と何が違うか

| | 第 1 段 パーティショニング | 第 2 段 シャーディング |
|---|---|---|
| 物理的な位置 | 同じ DB インスタンスの中 | 完全に独立した DB インスタンス 4 台 |
| 障害の隔離 | 1 つの DB が死ぬと全体に影響 | 1 シャードが死んでも残りは正常（第 4 段で検証） |
| ルーティングの主体 | DB エンジンが内部で処理 | **アプリケーション**が自ら行う（このコードがその役） |
| スキーマ変更 | ALTER TABLE 一度 | シャードの数だけ繰り返し適用する必要がある |

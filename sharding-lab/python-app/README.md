# シャーディング実習 — Python (FastAPI) 実装

Spring 実装と**完全に同じルーティング結果**を出す Python への移植。
シャード設定は `../config/shards.yml` を Node 実装と共有する。

## 実行

```bash
# シャード 4 台が起動している必要がある
docker compose -f ../docker-compose-shards.yml up -d

python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

uvicorn app.main:app --port 8081 --reload
```

Swagger UI: http://localhost:8081/docs

```bash
curl -X POST http://localhost:8081/api/orders \
  -H "Content-Type: application/json" \
  -d '{"customerId": 12345, "orderDate": "2024-06-15", "region": "US", "amount": 99.99, "status": "PAID"}'
# => {"id": 5, "shardId": "shard2"}
```

## Spring から移植するとき気をつけた点

### 1. Java の signed long オーバーフローの再現（最重要）

Java のハッシュ関数は MD5 digest の先頭 8 バイトを**符号つき 64 ビット long** として読む。
そのため半分ほどのキーが**負のハッシュ値**を持つ。

Python の `int` は任意精度なので、`int.from_bytes()` は常に正の値を返す。
これをそのままにすると、ハッシュリング上の並び順が Java と完全に変わり、
**同じ customer_id が Spring と Python で違うシャードにルーティングされる。**

`app/ring.py` の `_hash()` で、2^63 以上の値から 2^64 を引いてこの挙動を再現した。

### 2. `TreeMap.ceilingEntry` → `bisect.bisect_left`

Java の `ceilingEntry(h)` は「h 以上の最初のキー」を返す。
Python ではソート済みリスト + `bisect_left` で同じ意味を作り、
インデックスがリストの末尾を越えたら 0 に戻して wrap-around を処理する
（Java の `if (entry == null) entry = ring.firstEntry()` と同じ）。

### 3. ThreadLocal ではなく明示的なプール選択

Spring は `AbstractRoutingDataSource` + `ThreadLocal` で「1 つの DataSource に見えるが、
実際にはリクエストごとに違う DB へ繋がる」ようにしている。

Python（とくに async 環境）で ThreadLocal 方式は危険だ。コルーチンがスレッドをまたぐと
コンテキストが混ざり、**見当違いのシャードへの書き込みが起きる**可能性がある。
そこで `ShardPools.connection(shard_id)` でプールを明示的に選ぶ方式にした。
冗長に見えるが、ルーティングがコードに現れるのでデバッグしやすく、事故の余地がない。

## 検証

```bash
../scripts/verify_routing_parity.sh 20000
```

Java / Python / Node の 3 つのリングが同じ結果を出すかを、DB なしで即座に検証する。

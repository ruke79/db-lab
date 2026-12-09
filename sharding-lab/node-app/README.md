# シャーディング実習 — Node.js (Express) 実装

Spring 実装と**完全に同じルーティング結果**を出す Node への移植。
シャード設定は `../config/shards.yml` を Python 実装と共有する。

## 実行

```bash
# シャード 4 台が起動している必要がある
docker compose -f ../docker-compose-shards.yml up -d

npm install
npm start        # 既定ポート 8082
```

```bash
curl -X POST http://localhost:8082/api/orders \
  -H "Content-Type: application/json" \
  -d '{"customerId": 12345, "orderDate": "2024-06-15", "region": "US", "amount": 99.99, "status": "PAID"}'
# => {"id": 5, "shardId": "shard2"}
```

## Spring から移植するとき気をつけた点

### 1. Number では 64 ビットのハッシュを保てない（最重要）

JavaScript の `Number` は IEEE 754 double なので、整数を**53 ビットまでしか**正確に表せない。
64 ビットのハッシュ値を `Number` で扱うと下位ビットが音もなく切り落とされ、
別のキーが同じハッシュに潰れて**ルーティングが Spring とずれる。**
しかもこの誤差はエラーなしに静かに起きるので、見つけにくい。

`src/ring.js` で `BigInt.asIntN(64, ...)` を使い、Java の signed long を正確に再現した。
`asIntN` が符号の処理までやってくれるので、Java のオーバーフロー挙動とそのまま一致する。

ソートと比較もすべて BigInt で行う必要がある。`sort()` の既定の比較子は文字列基準なので、
必ず明示的な比較子を渡した。

### 2. `TreeMap.ceilingEntry` → 自分で書いた二分探索

JS にはソート済みのマップがないので、ソート済み BigInt 配列 + 二分探索で実装した。
「h 以上の最初の要素」を探し、末尾を越えたらインデックス 0 へ wrap-around する。

### 3. ThreadLocal という概念自体がない

Node は単一スレッドのイベントループなので、`ThreadLocal` に相当するものがない。
（`AsyncLocalStorage` が近いが、ここでは不要な複雑さだ。）
Python 実装と同じように `pools.pool(shardId)` でプールを明示的に選ぶ。

### 4. プリペアドステートメント

`mysql2` の `execute()` はプリペアドステートメントを使うので、ユーザ入力が入る
すべてのクエリでこれを用いた。パラメータの無い `count(*)` だけ `query()` を使っている。

## 検証

```bash
../scripts/verify_routing_parity.sh 20000
```

Java / Python / Node の 3 つのリングが同じ結果を出すかを、DB なしで即座に検証する。

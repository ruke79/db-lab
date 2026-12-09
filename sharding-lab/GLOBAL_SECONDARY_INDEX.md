# グローバルセカンダリインデックス（シャードキー以外での参照）

## 問題: order_id だけでは参照できない

ここまでの参照はすべて customer_id を必要としていた。

```
GET /api/orders/{id}?customerId=12345   ← customerId があって初めてシャードが分かる
```

ところが実務では order_id しか分からない場面のほうがずっと多い。

- 管理画面で注文番号から検索する
- CS が顧客の問い合わせを注文番号で引く
- 決済事業者の Webhook が order_id だけを持ってくる
- 精算・監査のシステム

customer_id が無ければ **どのシャードに居るのか分からない。** 全シャードを漁るか
（scatter-gather、遅い）、order_id からシャードを教えてくれる別の索引が必要になる。
後者がグローバルセカンダリインデックス（GSI）だ。

## 設計の決定: マッピングも order_id でシャーディングする

マッピングをどこに置くかが GSI の設計のすべてだ。選択肢は三つあった。

| 方式 | 長所 | 短所 |
|---|---|---|
| 専用のマッピング DB を 1 台 | 単純 | その DB が単一のボトルネックで単一の障害点 |
| 全シャードへ複製する | 読み取りが速い | 書き込みのたびに全シャードを更新。スケールしない |
| **マッピングも order_id でシャーディング** | スケールする、ボトルネックが無い | 循環した依存をほどく必要がある |

三番目を採った。もっともスケールし、実務の大規模なシャーディングが使っている方式だ。

### 循環した依存の問題と、その解き方

一見、矛盾しているように見える。

- 注文を見つけるにはマッピングが必要だ
- しかしマッピングもシャーディングされている → マッピングはどのシャードに居るのか？

解き方は **マッピングを order_id でルーティングする** ことだ。order_id は参照の時点で
すでに手に握っている値なので、循環が切れる。

```
                    order_id（参照の時点で分かっている値）
                         │
          ring.resolve(str(order_id))   ← マッピングのリング
                         │
                 マッピングのシャードが決まる（例: shard2）
                         │
         SELECT customer_id FROM order_index WHERE order_id=?
                         │
                  customer_id が手に入る
                         │
          ring.resolve(str(customer_id))  ← 注文のリング（従来のもの）
                         │
                 注文のシャードが決まる（例: shard0）
                         │
         SELECT * FROM orders WHERE order_id=? AND customer_id=?
```

**ルーティングが 2 回、クエリが 2 回** かかる。これがシャードキー以外での参照の
本質的な費用だ。customer_id が分かる参照は一度で終わるが、order_id しか分からない
参照にはこの往復が必要になる。

要点: マッピングのシャードと注文のシャードは **互いに違っていてよい。**
order_id をハッシュした結果と customer_id をハッシュした結果は違うからだ。
これは正常なことだ。

## マッピングのテーブル

各シャードに次のテーブルを置く（order_index）。

```sql
CREATE TABLE order_index (
    order_id     BIGINT NOT NULL,
    customer_id  INT NOT NULL,      -- これで元の注文のシャードを探す
    created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (order_id)
);
```

order_id でシャーディングされるので、ある order_index の行は `ring.resolve(order_id)`
が指すシャードに居る。このシャードは、その注文の元が居るシャードとは関係がない。

## 原子性: 注文を先に、マッピングを後に、失敗したら復旧ログへ

注文の INSERT とマッピングの INSERT は別々のシャードで起きうるので、一つのローカルな
トランザクションにまとめられない。第 4 段の dual-write と同じ問題だ。

だから同じ解き方を使う。

1. 元の注文を先に書く（customer_id のシャード）
2. マッピングを書く（order_id のシャード）
3. マッピングの書き込みが失敗したら → 復旧ログに残し、注文は成功として認める

```
注文の INSERT が成功
     │
マッピングの INSERT を試みる
     ├─ 成功 → 終わり
     └─ 失敗 → index_repair_log に記録
               （order_id, customer_id を保存）
               あとで repair が再生する
```

こうすればマッピングのシャードが一時的に死んでも注文の作成は続く（可用性を保つ）。
そのかわり、そのあいだ order_id での参照はその注文を見つけられないことがある
（マッピングがまだ無いので）。これがトレードオフだ — **最終的な一貫性**。
マッピングは「いずれ」作られる。

### なぜ注文を先に書くのか（順序が大事だ）

逆にマッピングを先に書くと、マッピングはあるのに注文が無い状態が生まれうる。
すると order_id での参照のときに「注文がある」とマッピングが告げるのに実際の注文は
無い、という、より悪い状況（dangling pointer）になる。

注文を先に書けば、最悪の場合が「注文はあるが order_id ではまだ見つからない」であり、
これは customer_id ではなお見つかるので、まだましだ。

## 対応しているシャードキー以外の参照

### 1. order_id による単件の参照（GSI を使う）

```
GET /api/orders/by-order-id/{orderId}
```

マッピングのリング → customer_id → 注文のリング → 注文。2 回往復するが、
触るのは **ちょうど 2 つのシャード** だけだ。

### 2. status による scatter-gather（GSI を使わない、比較のため）

```
GET /api/orders/by-status/{status}
```

status はマッピングできない（値が重複し、しかも変わり続ける）。だから
**全シャードに問い合わせて合わせる。** GSI では解けない種類の参照だ。

この二つを並べて置く理由は、**GSI が万能ではない** ことを見せるためだ。
order_id のような一意なキーは GSI で正確に見つかるが、status のような絞り込みの
条件は、やはり scatter-gather を避けられない。

## 性能の比較（scripts/compare_lookup.sh）

三つの参照の費用を測る。

| 参照 | 触るシャードの数 | クエリの数 |
|---|---|---|
| customer_id での参照（従来） | 1 | 1 |
| order_id での参照（GSI） | 2 | 2 |
| status での参照（scatter-gather） | 全部（N） | N |

シャードが増えると scatter-gather だけが線形に遅くなる。
GSI による参照はシャードの数と関係なく常に 2 だ。これが GSI の値打ちだ。

## 限界（正直に書く）

- **マッピングそれ自体がもう一つのシャーディングのシステム** だ。リシャーディングすれば
  order_index も一緒にリシャーディングしなければならない。複雑さが二倍になる。
- **最終的な一貫性の窓**: マッピングの復旧までは order_id での参照が失敗しうる。
- **マッピングのリングと注文のリングを独立にリシャーディング** すると、整合の管理は
  さらに難しくなる（この実習は二つのリングを同じ構成に保って単純化した）。
- この複雑さの相当な部分は、Citus のような分散 DB を使えば自動で面倒を見てもらえる。
  その対比は `citus-lab` で見ることになる。

## 検証のレベル（正直に書く）

**実際に実行して検証した（プールとルータはモック）:**

- 循環した依存の解消: order_id のリングと customer_id のリングが独立に計算されること
  （実際のリングで 20,000 キーを確認）
- order_id での参照がちょうど 2 つのシャードしか触らないこと（マッピングのシャード +
  注文のシャード）
- マッピングのシャードの障害時: 注文は成功し、復旧ログが注文のシャードへ記録される
- 未復旧のマッピングは参照のときに None を返す（dangling pointer の防止）
- 復旧の再生（repair）の冪等性

**三つの言語のルーティングの一致（実際に実行した）:**

- order_id / customer_id のルーティングが Python / Node / Spring で完全に一致
- Spring の GSI のリングが、元の一致確認用のファイルと 20,000 キーで一致

**未検証:**

- 実際の MySQL 上での挙動（プールのモックでしか検証していない）
- 大量のデータでの backfill_index の性能
- compare_lookup.sh の実際の応答時間（環境に依る）
- Node と Spring の実際のアプリの起動（Spring の JUnit もこの環境では未実行）

## 使う順序

```bash
# 1. マッピングのスキーマの適用（既存のシャードへ）
./scripts/apply_repair_log_schema.sh   # order_index + index_repair_log を含む

# 2. 既存の注文のマッピングのバックフィル（GSI を入れるときに 1 回）
python3 scripts/backfill_index.py

# 3. アプリを再起動してから order_id での参照を使う
curl http://localhost:8081/api/orders/by-order-id/12345

# 4. 性能の比較
./scripts/compare_lookup.sh 50

# 5. マッピングの復旧の状態の確認と実行
curl http://localhost:8081/api/admin/index-repairs
curl -X POST http://localhost:8081/api/admin/index-repairs/run
```

## リシャーディングへの対応（補強した）

マッピングの書き込みは `write_shards(order_id)` を使う — DUAL_WRITE の間、order_id の
v1 と v2 の位置が違えば **両方へ** 書く。過去のマッピングの移動は
`resharding/index_migrate.py` が担い、CLI の backfill / verify / cleanup に
つながっている。詳細は HARDENING.md の 2 節。

## 三つの言語すべてに実装した

GSI は Python / Node / Spring の **三つのアプリすべて** に移した。各言語の gsi の
モジュールは次のとおり。

- `python-app/app/gsi.py`
- `node-app/src/gsi.js`
- `spring-app/.../gsi/GlobalSecondaryIndex.java`

**ルーティングの一致を検証した**: order_id=200 → マッピングは shard2、
customer=12345 → 注文は shard3 が、三つの言語で完全に同じだ。20,000 キー全体の
一致も元と合っている。つまりどのアプリでマッピングを書いても同じシャードへ保存され、
どのアプリで参照しても同じ結果が返る。

三つのアプリのエンドポイントも同じだ。

```
GET  /api/orders/by-order-id/{orderId}    # GSI での参照（2 シャード）
GET  /api/orders/by-status/{status}       # scatter-gather（全シャード）
GET  /api/admin/index-repairs             # 未復旧のマッピングの数
POST /api/admin/index-repairs/run         # マッピングの復旧の実行
```

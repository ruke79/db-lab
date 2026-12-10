#!/usr/bin/env python3
"""
パーティショニングのベンチマーク用の、大量の合成データ生成器。
外部の依存なし（csv・random・datetime だけ）で動く。

使い方:
  python3 generate_data.py                 # 既定で 500 万行
  ROWS=1000000 python3 generate_data.py    # 行数を変える
  INCLUDE_UNKNOWN_REGION=1 python3 generate_data.py
      -> PostgreSQL の DEFAULT パーティションと、MySQL に（それが）ないことの差を
         見せるために、パーティションの一覧にない region の値を少し混ぜて作る。
         この指定を入れると MySQL への投入で orders_list テーブルがエラーになるのが
         「正しい」動き（学習のため）。
"""
import csv
import os
import random
from datetime import date, timedelta
from pathlib import Path

ROWS = int(os.environ.get("ROWS", 5_000_000))

# スクリプトの位置を基準に db-partitioning-lab/data/ へ書く。
# このパスは docker-compose.yml がコンテナの /data にマウントするディレクトリで、
# load_postgres.sh / load_mysql.sh が '/data/orders_data.csv' として読むファイルだ。
# （絶対パスを埋め込むと、ほかの人がクローンしたときに変な場所に作られる）
DEFAULT_OUT = Path(__file__).resolve().parent.parent / "data" / "orders_data.csv"
OUT_PATH = os.environ.get("OUT_PATH", str(DEFAULT_OUT))
INCLUDE_UNKNOWN_REGION = os.environ.get("INCLUDE_UNKNOWN_REGION", "0") == "1"
SEED = int(os.environ.get("SEED", 42))

random.seed(SEED)

REGIONS = ["US", "EU", "APAC", "LATAM", "MEA"]
REGION_WEIGHTS = [0.35, 0.25, 0.20, 0.12, 0.08]
STATUSES = ["PENDING", "PAID", "SHIPPED", "DELIVERED", "CANCELLED"]
STATUS_WEIGHTS = [0.1, 0.2, 0.2, 0.45, 0.05]

CUSTOMER_COUNT = int(os.environ.get("CUSTOMER_COUNT", 500_000))

START_DATE = date(2024, 1, 1)
DAY_SPAN = 365  # 2024-01-01 〜 2024-12-31


def pick_region():
    if INCLUDE_UNKNOWN_REGION and random.random() < 0.01:
        return "UNKNOWN"
    return random.choices(REGIONS, weights=REGION_WEIGHTS, k=1)[0]


def main():
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    print(f"[generate_data] {ROWS:,} rows -> {OUT_PATH}")
    with open(OUT_PATH, "w", newline="") as f:
        writer = csv.writer(f)
        for i in range(1, ROWS + 1):
            customer_id = random.randint(1, CUSTOMER_COUNT)
            order_date = START_DATE + timedelta(days=random.randint(0, DAY_SPAN - 1))
            region = pick_region()
            amount = round(random.uniform(5.0, 5000.0), 2)
            status = random.choices(STATUSES, weights=STATUS_WEIGHTS, k=1)[0]
            writer.writerow([i, customer_id, order_date.isoformat(), region, amount, status])

            if i % 500_000 == 0:
                print(f"  ... {i:,} / {ROWS:,}")

    print("[generate_data] done.")


if __name__ == "__main__":
    main()

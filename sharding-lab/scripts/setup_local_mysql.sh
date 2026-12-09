#!/usr/bin/env bash
# Docker なしで、apt の MySQL 1 台から 4 シャードの検証環境を作る。
#
# 用途: expand_contract_mysql.py など「実際の MySQL での検証」用の軽量な環境。
#       シャード 4 つを別インスタンスではなく 4 つのデータベース（shard0..3）で模す。
#       ルーティング・DDL・バックフィルの検証には十分だ。（本物の複数インスタンスの性質 —
#       シャードごとの GTID、個別の障害 — は docker-compose のトラックで扱う）
#
# 使い方: sudo ./setup_local_mysql.sh [--with-gtid]
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

if ! command -v mysqld >/dev/null 2>&1; then
  echo "[1/3] installing MySQL"
  apt-get update -qq || true
  apt-get install -y -qq mysql-server
fi

if [ "${1:-}" = "--with-gtid" ] && ! grep -q "^gtid_mode" /etc/mysql/mysql.conf.d/mysqld.cnf; then
  echo "[+] enabling GTID and the binlog (for verifying the fenced backup)"
  cat >> /etc/mysql/mysql.conf.d/mysqld.cnf <<'CNF'
gtid_mode = ON
enforce_gtid_consistency = ON
log_bin = /var/lib/mysql/binlog
server_id = 1
CNF
fi

echo "[2/3] starting it"
mkdir -p /var/run/mysqld && chown mysql /var/run/mysqld || true
service mysql restart || service mysql start
sleep 2
mysql -uroot -e "SELECT VERSION()"

echo "[3/3] creating the 4 shard databases and seeding orders (20,000 rows per shard)"
for i in 0 1 2 3; do
  mysql -uroot -e "CREATE DATABASE IF NOT EXISTS shard$i"
  mysql -uroot shard$i <<SQL
CREATE TABLE IF NOT EXISTS orders (
  id BIGINT PRIMARY KEY, customer_id BIGINT NOT NULL, order_date DATE NOT NULL,
  region VARCHAR(8) NOT NULL, amount DECIMAL(12,2) NOT NULL, status VARCHAR(16) NOT NULL,
  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, INDEX idx_customer_id (customer_id)
) ENGINE=InnoDB;
SET SESSION cte_max_recursion_depth = 100000;
INSERT IGNORE INTO orders (id, customer_id, order_date, region, amount, status)
WITH RECURSIVE seq AS (SELECT 1 AS n UNION ALL SELECT n+1 FROM seq WHERE n < 20000)
SELECT n + $i*100000, FLOOR(1+RAND(n)*50000),
       DATE_ADD('2024-01-01', INTERVAL MOD(n,364) DAY),
       ELT(1+MOD(n,4),'US','EU','APAC','JP'), ROUND(5+RAND(n+1)*1995,2),
       ELT(1+MOD(n,4),'PENDING','PAID','SHIPPED','DELIVERED')
FROM seq;
SQL
done
mysql -uroot -N -e "SELECT 'shard0',count(*) FROM shard0.orders UNION SELECT 'shard3',count(*) FROM shard3.orders"
echo
echo "next: python3 scripts/expand_contract_mysql.py"

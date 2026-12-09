"""
scale-lab のスクリプトが共有する DB 接続層（MySQL / PostgreSQL）。

各スクリプトは --db mysql|pg で対象を選び、エンジンごとの違いはここで吸収する。
  - cli(sql)      : コンテナ内の mysql / psql CLI で実行する（LOAD DATA や COPY のようなサーバ側の作業用）
  - connect()     : Python ドライバのコネクション（autocommit）
  - コンテナとポート : docker-compose.yml および PORTS.md の規約と揃える

  engine  measurement container (port)  fault-injection container (port)
  mysql  scalelab-mysql (13320)     scalelab-hw-mysql (13321)
  pg     scalelab-pg    (15420)     scalelab-hw-pg    (15421)
"""
import os
import subprocess

ENGINES = ("mysql", "pg")

_CFG = {
    "mysql": {
        "container": "scalelab-mysql", "hw_container": "scalelab-hw-mysql",
        "port_env": "SCALELAB_MYSQL_PORT", "port": 13320,
        "hw_port_env": "SCALELAB_HW_MYSQL_PORT", "hw_port": 13321,
        "db": "scalelab", "hw_db": "hwlab",
    },
    "pg": {
        "container": "scalelab-pg", "hw_container": "scalelab-hw-pg",
        "port_env": "SCALELAB_PG_PORT", "port": 15420,
        "hw_port_env": "SCALELAB_HW_PG_PORT", "hw_port": 15421,
        "db": "scalelab", "hw_db": "hwlab",
    },
}

_MYSQL_PW_WARNING = "mysql: [Warning] Using a password on the command line interface can be insecure.\n"


def container(engine, hw=False):
    return _CFG[engine]["hw_container" if hw else "container"]


def port(engine, hw=False):
    c = _CFG[engine]
    if hw:
        return int(os.environ.get(c["hw_port_env"], c["hw_port"]))
    return int(os.environ.get(c["port_env"], c["port"]))


def cli(engine, sql, db=None, hw=False, stdin=None):
    """コンテナ内の CLI で SQL を実行し、標準出力（タブ区切り、ヘッダなし）を返す。"""
    db = db or _CFG[engine]["hw_db" if hw else "db"]
    name = container(engine, hw)
    if engine == "mysql":
        cmd = ["docker", "exec", "-i", name, "mysql", "-uroot", "-proot_password", "-N", "-B", db]
    else:
        cmd = ["docker", "exec", "-i", name, "psql", "-U", "lab", "-d", db,
               "-X", "-q", "-A", "-t", "-F", "\t", "-v", "ON_ERROR_STOP=1"]
    if sql is not None:
        cmd += ["-e", sql] if engine == "mysql" else ["-c", sql]
    r = subprocess.run(cmd, input=stdin, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(r.stderr.replace(_MYSQL_PW_WARNING, "").strip())
    return r.stdout.strip()


def connect(engine, hw=False, timeout=10):
    """autocommit のコネクション。MySQL の計測用は root（ALTER / ANALYZE の権限）、障害注入用は lab。
    PG はどちらも lab（POSTGRES_USER なのでスーパーユーザ）。"""
    db = _CFG[engine]["hw_db" if hw else "db"]
    if engine == "mysql":
        import mysql.connector
        user, pw = ("lab", "lab_password") if hw else ("root", "root_password")
        return mysql.connector.connect(
            host=os.environ.get("SCALELAB_MYSQL_HOST", "127.0.0.1"), port=port(engine, hw),
            user=user, password=pw, database=db, autocommit=True,
            connection_timeout=timeout, use_pure=True)
    import psycopg2
    conn = psycopg2.connect(
        host=os.environ.get("SCALELAB_PG_HOST", "127.0.0.1"), port=port(engine, hw),
        user="lab", password="lab_password", dbname=db, connect_timeout=int(max(1, timeout)),
        # クエリの上限 = アプリのリクエストタイムアウトの役割（MySQL 側はソケットタイムアウトが代わりになる）
        options=f"-c statement_timeout={int(timeout * 1000)}" if hw else "")
    conn.autocommit = True
    return conn

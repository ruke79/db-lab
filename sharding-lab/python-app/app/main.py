"""
FastAPI 実装。Spring / Node 実装と同じエンドポイント・応答形式を提供する。
ポート: Spring 8080 / Python 8081 / Node 8082

第 3 段からリング構成は config/shards.yml ではなく config/migration_state.json から来る。
コーディネータが状態を変えれば、アプリは再起動なしでそれに追従する。
"""
from typing import Dict, List

from fastapi import FastAPI, HTTPException

from .circuit import CircuitBreakerRegistry
from .config import load_settings
from .migration import MigrationAwareRouter
from .models import Order, OrderCreateRequest, OrderCreateResult, ShardOf
from fastapi.responses import JSONResponse, PlainTextResponse

from .fence import FENCE, WriteFenced
from .gsi import GlobalSecondaryIndex
from .metrics import METRICS
from .repository import OrderRepository
from .shards import ShardPools

settings = load_settings()
all_shard_ids = [s.id for s in settings.shards]

# migration_state.json が無ければ shards.yml の一覧へフォールバック（第 2 段との互換）
router = MigrationAwareRouter(
    fallback_shards=all_shard_ids, fallback_vnodes=settings.virtual_nodes
)
# サーキットブレーカはシャードごとに独立でなければならない。
# 1 つのブレーカを共有すると、シャード 1 つの障害で全体が遮断される。
breakers = CircuitBreakerRegistry(failure_threshold=5, open_duration=10.0)
pools = ShardPools(settings.shards, breakers=breakers)
gsi = GlobalSecondaryIndex(pools, router)
repo = OrderRepository(pools, router, gsi=gsi)

app = FastAPI(title="sharding-lab (python)")


@app.post("/api/orders", response_model=OrderCreateResult)
def create_order(request: OrderCreateRequest):
    return repo.insert(request)


@app.get("/api/orders/{order_id}", response_model=Order)
def get_order(order_id: int, customerId: int):
    order = repo.find_by_id(customerId, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    return order


@app.get("/api/orders/by-order-id/{order_id}", response_model=Order)
def get_order_by_order_id(order_id: int):
    """非シャードキー参照: order_id だけで注文を引く（GSI、2 シャード参照）。"""
    order = repo.find_by_order_id(order_id)
    if order is None:
        raise HTTPException(status_code=404,
                            detail="order not found (mapping missing or not yet repaired)")
    return order


@app.get("/api/orders/by-status/{status}", response_model=List[Order])
def get_orders_by_status(status: str, limit: int = 50):
    """非シャードキー参照: status で引く（scatter-gather、全シャード）。"""
    return repo.find_by_status_scatter(status, limit)


@app.get("/api/orders/customer/{customer_id}", response_model=List[Order])
def get_orders_by_customer(customer_id: int):
    return repo.find_by_customer_id(customer_id)


@app.get("/api/orders/customer/{customer_id}/shard", response_model=ShardOf)
def shard_of(customer_id: int):
    return ShardOf(
        customerId=customer_id,
        shardId=repo.resolve_shard(customer_id),
        writeShards=repo.write_targets(customer_id),
    )


@app.get("/api/admin/distribution", response_model=Dict[str, int])
def distribution():
    """各シャードに実際どれだけのデータがあるか"""
    info = router.info()
    shards = info["ringV2"] or info["ringV1"]
    return {sid: repo.count_in_shard(sid) for sid in shards}


@app.get("/api/admin/migration")
def migration_info():
    """現在のリシャーディング状態（コーディネータが変えれば自動で反映される）"""
    return router.info()


@app.get("/api/admin/circuits")
def circuits():
    """シャードごとのサーキットブレーカの状態 — どのシャードが隔離されたかを確認する"""
    return breakers.snapshot()


@app.get("/api/admin/repairs")
def repairs():
    """シャードごとの未復旧 dual-write 項目数。cutover の前に 0 でなければならない。"""
    info = router.info()
    shards = info["ringV2"] or info["ringV1"]
    out = {}
    for sid in shards:
        try:
            out[sid] = repo.pending_repairs(sid)
        except Exception as exc:
            out[sid] = f"ERROR: {type(exc).__name__}"
    return out


@app.get("/api/admin/index-repairs")
def index_repairs():
    """シャードごとの未復旧マッピング数。"""
    info = router.info()
    shards = info["ringV2"] or info["ringV1"]
    out = {}
    for sid in shards:
        try:
            out[sid] = gsi.pending_repairs(sid)
        except Exception as exc:  # noqa: BLE001
            out[sid] = f"ERROR: {type(exc).__name__}"
    return out


@app.post("/api/admin/index-repairs/run")
def run_index_repairs():
    """未復旧のマッピングを再生する。"""
    info = router.info()
    shards = info["ringV2"] or info["ringV1"]
    return gsi.repair(shards)


@app.exception_handler(WriteFenced)
def _fenced_handler(request, exc: WriteFenced):
    """
    フェンスはエラーではなくバックプレッシャだ。503 + Retry-After で応答して
    クライアントに再試行させる（4xx を返すとクライアントは諦めてしまう）。
    """
    return JSONResponse(
        status_code=503,
        content={"error": "write_fenced", "message": str(exc), "fenceId": exc.fence_id},
        headers={"Retry-After": str(max(1, int(exc.retry_after + 0.5)))},
    )


@app.get("/api/admin/fence")
def fence_status():
    """現在の書き込みフェンスの状態。バックアップ中かどうかの確認用。"""
    return FENCE.info()


@app.get("/metrics", response_class=PlainTextResponse)
def metrics():
    """Prometheus テキストフォーマット。シャードごとのリクエスト・エラー・レイテンシ + サーキットの状態。"""
    extra = []
    for sid, snap in breakers.snapshot().items():
        st = {"CLOSED": 0, "HALF_OPEN": 1, "OPEN": 2}.get(snap["state"], -1)
        extra.append(f'circuit_state{{shard="{sid}"}} {st}')
    return METRICS.render("\n".join(extra))


@app.get("/actuator/health")
def health():
    """
    シャードごとの状態を個別に報告する。

    重要: シャードが 1 つ死んだからといって全体を DOWN と報告してはいけない。
    そうするとロードバランサが無事なアプリインスタンスまで全部外してしまい、
    残り 5 分の 4 の顧客までサービスを受けられなくなる。障害を自分で広げることになる。
    """
    info = router.info()
    shards = info["ringV2"] or info["ringV1"]
    per_shard = {}
    healthy = 0
    for sid in shards:
        try:
            repo.count_in_shard(sid)
            per_shard[sid] = "UP"
            healthy += 1
        except Exception as exc:
            per_shard[sid] = f"DOWN ({type(exc).__name__})"

    return {
        # アプリ自体は一部のシャードが死んでもサービスを続ける
        "status": "UP" if healthy > 0 else "DOWN",
        "degraded": healthy < len(shards),
        "healthyShards": f"{healthy}/{len(shards)}",
        "shards": per_shard,
    }

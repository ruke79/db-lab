from datetime import date, datetime
from decimal import Decimal
from typing import List, Optional

from pydantic import BaseModel


class OrderCreateRequest(BaseModel):
    customerId: int
    orderDate: date
    region: str
    amount: Decimal
    status: str


class OrderCreateResult(BaseModel):
    id: int
    shardId: str
    # dual-write 区間で一緒に記録された副シャード（無ければ空リスト）
    replicatedTo: List[str] = []
    # 副シャードの障害で記録できず、復旧が必要なシャード
    pendingRepair: List[str] = []
    # マッピング（GSI）の書き込み失敗で復旧が必要なシャード（無ければ None）
    indexPending: Optional[str] = None


class Order(BaseModel):
    id: int
    customerId: int
    orderDate: date
    region: str
    amount: Decimal
    status: str
    createdAt: Optional[datetime] = None


class ShardOf(BaseModel):
    customerId: int
    shardId: str
    # dual-write 区間なら 2 つ、そうでなければ 1 つ
    writeShards: List[str] = []

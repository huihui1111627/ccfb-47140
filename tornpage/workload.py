"""负载生成：频繁更新同一页（热点）+ 大批量写入（冷数据）混合。

负载先按确定性随机种子生成成一串操作，之后每个开关组合都重放同一
串操作，保证不同组合之间可比；每个试验只改变断电点。

行布局固定按 16K 页的槽位数规划（508 行/页）。实验里 64K 大页设备
槽位更多，不会越界；512B 扇区设备页大小仍是 16K，完全一致。
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from typing import List

from .page import slots_for

OP_BEGIN = "begin"
OP_INSERT = "insert"
OP_UPDATE = "update"
OP_COMMIT = "commit"
OP_ABORT = "abort"
OP_FLUSH = "flush"
OP_CHECKPOINT = "checkpoint"

LAYOUT_SLOTS = slots_for(16 * 1024)  # 行布局与设备解耦


@dataclass
class Op:
    kind: str
    txn: int = -1
    page: int = -1
    slot: int = -1
    value: int = 0


def generate_workload(seed: int, n_ops: int, hot_pages: int = 2,
                      checkpoint_every: int = 220) -> List[Op]:
    rng = random.Random(seed)
    ops: List[Op] = []
    next_txn = 1
    live_txns: List[int] = []
    next_page = 0
    next_slot = 0          # 下一个可插入的 (next_page, next_slot)
    inserted_rows = []     # 已插入的 (page, slot)

    def new_txn():
        nonlocal next_txn
        t = next_txn
        next_txn += 1
        live_txns.append(t)
        ops.append(Op(OP_BEGIN, txn=t))
        return t

    def insert(txn):
        nonlocal next_page, next_slot
        pid, slot = next_page, next_slot
        ops.append(Op(OP_INSERT, txn=txn, page=pid, slot=slot,
                      value=rng.randrange(1 << 30)))
        inserted_rows.append((pid, slot))
        next_slot += 1
        if next_slot >= LAYOUT_SLOTS:
            next_page += 1
            next_slot = 0

    for step in range(n_ops):
        if step > 0 and step % checkpoint_every == 0:
            ops.append(Op(OP_CHECKPOINT))
        if not live_txns:
            new_txn()
        txn = rng.choice(live_txns)
        roll = rng.random()
        if roll < 0.55 and inserted_rows:
            # 热点更新：80% 打在前 hot_pages 页，反复改同一行
            hot_limit = min(hot_pages, next_page + (1 if next_slot else 0))
            if rng.random() < 0.8 and hot_limit > 0:
                pid = rng.randrange(hot_limit)
                candidates = [s for p, s in inserted_rows if p == pid]
                slot = rng.choice(candidates) if candidates else 0
            else:
                pid, slot = rng.choice(inserted_rows)
            ops.append(Op(OP_UPDATE, txn=txn, page=pid, slot=slot,
                          value=rng.randrange(1 << 30)))
        elif roll < 0.85:
            insert(txn)  # 大批量顺序写入
        elif next_page > 0:
            ops.append(Op(OP_FLUSH,
                          page=rng.randrange(min(next_page, hot_pages + 4))))
        # 事务收尾：少量提交/回滚，保持多事务并发（含未提交事务）
        if rng.random() < 0.16:
            live_txns.remove(txn)
            ops.append(Op(OP_COMMIT, txn=txn))
        elif rng.random() < 0.03:
            live_txns.remove(txn)
            ops.append(Op(OP_ABORT, txn=txn))
    return ops

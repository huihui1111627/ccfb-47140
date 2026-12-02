"""断电试验框架与统计。

每个 (设备, 开关组合) 跑上千次试验，每次：

1. 重放同一份确定性负载，在第 k 次写事件随机断电（k 在 [1, 总事件数]
   均匀采样，另含少量“干净断电”：负载跑完后断电）；
2. 断电瞬间由块设备按扇区随机落一部分，并随机注入丢写；
3. 走完整恢复流程；
4. 用两份独立的“上帝视角”核对：
   - 逐页分类：好 / 全旧 / 新旧混合（指出哪些扇区是新的）/ 丢写；
   - 逐行核对：从磁盘上的 WAL 自行重放得到“应已提交”的行值，
     与恢复后的库逐行比较，统计修复、丢数据、误判。
"""
from __future__ import annotations

import random
import struct
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .config import Device, Switches
from .db import Database
from .disk import CrashPlan, Disk, PowerFailure
from .page import ChecksumError, Page
from .wal import (FPI_HEAD, T_ABORT, T_BEGIN, T_COMMIT, T_FPI, T_UPDATE,
                  UPDATE_BODY, WalRecord)
from .workload import (OP_ABORT, OP_BEGIN, OP_CHECKPOINT, OP_COMMIT,
                       OP_FLUSH, OP_INSERT, OP_UPDATE, Op)


@dataclass
class TrialResult:
    trial: int
    crash_event: int
    clean_shutdown: bool
    classification: List[dict]
    pages_good: int = 0
    pages_old: int = 0
    pages_mixed: int = 0
    pages_lost: int = 0
    pages_unwritten: int = 0
    mixed_sectors_new: List[Tuple[int, List[int]]] = field(default_factory=list)
    fpi_restored: int = 0
    dwb_restored: int = 0
    unrepairable: int = 0
    lost_write_detected: int = 0
    bad_wal_frames: int = 0
    rows_expected: int = 0
    rows_recovered: int = 0
    rows_correct: int = 0
    rows_wrong: int = 0
    rows_missing: int = 0
    rows_extra: int = 0
    rows_uncommitted_visible: int = 0
    misjudged: int = 0          # 坏/丢写页被当成好页
    repair_success: int = 0     # 存在异常页且全部恢复正确
    data_loss: int = 0
    steps: List[str] = field(default_factory=list)
    committed_txns: List[int] = field(default_factory=list)
    recovery_cost: dict = field(default_factory=dict)


def replay_ops(db: Database, ops: List[Op]) -> Dict[int, Tuple[int, int, int]]:
    """重放负载，维护行的 (value, upd_count, txn) 内存真相。"""
    truth: Dict[int, Tuple[int, int, int]] = {}  # row_id -> (value, upd, txn)
    txn_rows: Dict[int, List[int]] = {}
    for op in ops:
        if op.kind == OP_BEGIN:
            txn_rows[op.txn] = []
        elif op.kind == OP_INSERT:
            db.insert_row(op.txn, op.value)
            rid = db.next_row_id - 1
            truth[rid] = (op.value, 0, op.txn)
            txn_rows[op.txn].append(rid)
        elif op.kind == OP_UPDATE:
            db.update_row(op.txn, op.page, op.slot, op.value)
            # 槽位 -> row_id 从缓冲池取
            rid = db.buffer[op.page].rows[op.slot][0]
            val, upd, txn = truth[rid]
            truth[rid] = (op.value, upd + 1, op.txn)
        elif op.kind == OP_COMMIT:
            db.commit(op.txn)
        elif op.kind == OP_ABORT:
            db.abort(op.txn)
        elif op.kind == OP_FLUSH:
            if op.page in db.dirty:
                db.flush_page(op.page)
        elif op.kind == OP_CHECKPOINT:
            db.checkpoint()
    return truth


def expected_committed_from_disk(disk: Disk, db: Database) \
        -> Dict[int, Tuple[int, int]]:
    """独立于恢复代码的权威核对基准：扫描盘上 WAL，按 LSN 全序重放，
    只保留“最终已提交”事务的效果，未提交/中止事务的改动全部不出现。

    与恢复引擎用同一份物理日志但独立实现，避免共享 bug：
      - 先扫一遍确定 committed 事务集合（COMMIT 帧经 WAL CRC 验证）；
      - 再按 LSN 顺序应用这些事务的 INSERT/UPDATE；
      - INSERT 落行、UPDATE 改值并递增更新计数；
      - 未提交事务的行从不插入，因此它们对同一行的中间修改也不会污染结果。
    """
    records, _ = db.wal.read_all()
    committed = {rec.txn_id for rec in records
                 if rec.rtype == T_COMMIT}
    rows: Dict[int, Tuple[int, int]] = {}
    for rec in sorted(records, key=lambda r: r.lsn):
        if rec.rtype != T_UPDATE or rec.txn_id not in committed:
            continue
        _pid, slot, rid, old_val, new_val, old_upd, is_insert = \
            UPDATE_BODY.unpack(rec.payload)
        # 只要被某个已提交事务触碰（插入或更新），该行就应存在并可见。
        # 极端情况：行由未提交事务插入、随后被已提交事务更新——后者的
        # 提交确认了这一行的存在，取该已提交更新给出的值与计数。
        rows[rid] = (new_val, old_upd + 1)
    return rows


def expected_visible_rows(truth: Dict[int, Tuple[int, int, int]],
                          durable_committed: set) -> Dict[int, Tuple[int, int]]:
    """理论上恢复后应该看到的行：durable 已提交事务的最终行值。"""
    return {rid: (v, u) for rid, (v, u, t) in truth.items()
            if t in durable_committed}


def run_one_trial(trial_idx: int, device: Device, sw: Switches,
                  ops: List[Op], crash_event: Optional[int],
                  rng: random.Random,
                  lost_write_prob: float = 0.02) -> TrialResult:
    disk = Disk(device.page_size, device.sector_size, rng,
                device.seq_write_per_sector, device.rand_write_per_sector,
                device.fsync_cost)
    db = Database(disk, sw)

    clean = crash_event is None
    if not clean:
        disk.arm(CrashPlan(events_left=crash_event,
                           survive_prob=0.35,
                           lost_write_prob=lost_write_prob))
    crashed = False
    truth: Dict[int, Tuple[int, int, int]] = {}
    try:
        truth = replay_ops(db, ops)
        if clean:
            db.flush_all_pages()  # 干净关机：全部落盘
    except PowerFailure:
        crashed = True
    if not crashed and not clean:
        # 采样点超出实际事件数，按干净关机处理
        clean = True

    # 核对基准：直接扫描盘上 WAL 重放已提交事务，不依赖引擎内存状态，
    # 断电撕裂的帧由 WAL 帧 CRC 过滤。
    probe = Database(disk, sw)
    expected = expected_committed_from_disk(disk, probe)

    report = db.recover()
    actual = db.committed_row_snapshot()

    res = TrialResult(trial=trial_idx, crash_event=crash_event or -1,
                      clean_shutdown=clean,
                      classification=report.page_classification)
    for c in report.page_classification:
        setattr(res, "pages_" + c["state"],
                getattr(res, "pages_" + c["state"], 0) + 1)
        if c["state"] == "mixed":
            res.mixed_sectors_new.append((c["page_id"], c["new_sectors"]))
    res.fpi_restored = len(report.fpi_restores)
    res.dwb_restored = len(report.dwb_restores)
    res.unrepairable = len(report.unrepairable)
    res.lost_write_detected = len(report.lost_write_detected)
    res.bad_wal_frames = report.bad_wal_frames
    res.steps = report.steps
    res.committed_txns = report.committed_txns

    # 误判判定：上帝视角是 mixed/lost 的异常页，既没被修复又能通过校验和
    # （无校验和时任何页都“能读”，混合页必然被误判）
    repaired = set(report.fpi_restores) | set(report.dwb_restores)
    for c in report.page_classification:
        if c["state"] in ("mixed", "lost") and \
                c["page_id"] not in repaired:
            base = db._page_base_sector(c["page_id"])
            raw = disk.read_sectors(base, db.spp)
            try:
                Page.decode(raw, sw.checksum)
                res.misjudged += 1
            except ChecksumError:
                pass

    # 逐行核对
    res.rows_expected = len(expected)
    for rid, (val, upd) in expected.items():
        got = actual.get(rid)
        if got is None:
            res.rows_missing += 1
        elif got == (val, upd):
            res.rows_correct += 1
        else:
            res.rows_wrong += 1
    res.rows_extra = len(set(actual) - set(expected))
    res.rows_recovered = len(actual)

    # 未提交事务的行是否被错误地保留下来（undo 检查）
    durable_txn_rows: Dict[int, List[int]] = {}
    # expected 只含已提交；actual 多出的行若属于未提交事务即泄漏
    res.rows_uncommitted_visible = res.rows_extra

    anomaly_pages = res.pages_mixed + res.pages_lost + res.pages_old
    if res.rows_missing == 0 and res.rows_wrong == 0 and \
            res.rows_uncommitted_visible == 0:
        if anomaly_pages > 0 or crashed:
            res.repair_success = 1
    else:
        res.data_loss = 1
    res.recovery_cost = {
        "bytes_data": disk.bytes_written["data"],
        "bytes_wal": disk.bytes_written["wal"],
        "bytes_dwb": disk.bytes_written["dwb"],
        "fsyncs": sum(disk.fsyncs.values()),
        "time_units": disk.time_units,
    }
    return res


def measure_clean_run(device: Device, sw: Switches,
                      ops: List[Op]) -> dict:
    """无断电跑一遍，取写放大 / 日志量 / 时间代价的基准。"""
    disk = Disk(device.page_size, device.sector_size, random.Random(0),
                device.seq_write_per_sector, device.rand_write_per_sector,
                device.fsync_cost)
    db = Database(disk, sw)
    replay_ops(db, ops)
    db.flush_all_pages()
    page_events = [i + 1 for i, region in enumerate(disk.event_regions)
                   if region in ("data", "dwb")]
    return {
        "bytes_data": disk.bytes_written["data"],
        "bytes_wal": disk.bytes_written["wal"],
        "bytes_dwb": disk.bytes_written["dwb"],
        "fsyncs": sum(disk.fsyncs.values()),
        "time_units": disk.time_units,
        "logical_bytes": sum(1 for op in ops if op.kind in (
            OP_INSERT, OP_UPDATE)),
        "events": disk.event_index,
        "page_events": page_events,
    }


@dataclass
class ComboStats:
    sw: Switches
    trials: int = 0
    crashes: int = 0
    clean: int = 0
    pages_good: int = 0
    pages_old: int = 0
    pages_mixed: int = 0
    pages_lost: int = 0
    fpi_restored: int = 0
    dwb_restored: int = 0
    unrepairable: int = 0
    misjudged: int = 0
    repair_success: int = 0
    data_loss_trials: int = 0
    rows_correct: int = 0
    rows_wrong: int = 0
    rows_missing: int = 0
    bad_wal_frames: int = 0
    cost: dict = field(default_factory=dict)
    sample_trials: List[TrialResult] = field(default_factory=list)


def run_sweep(device: Device, switches_list: List[Switches],
              ops: List[Op], trials_per_combo: int,
              base_seed: int = 20261203,
              lost_write_prob: float = 0.02) -> Tuple[List[ComboStats], dict]:
    baseline_cost = measure_clean_run(
        device, Switches(False, False, False, False), ops)
    all_stats = []
    for ci, sw in enumerate(switches_list):
        cost = measure_clean_run(device, sw, ops)
        rng = random.Random(base_seed + ci * 7919)
        stats = ComboStats(sw=sw, cost=cost)
        # 断电点分层采样：约 65% 落在数据/DWB 页写事件（保证半截页高频出现），
        # 30% 全事件均匀采样（覆盖 WAL/fsync 中断），5% 干净关机。
        # 用本组合自己干净运行的事件轨迹（FPI/DWB 会改变事件序列）。
        total_events = cost["events"]
        page_events = cost["page_events"] or [1]
        crash_points = []
        for i in range(trials_per_combo):
            if i % 20 == 19:
                crash_points.append(None)  # 干净关机
            elif rng.random() < 0.68 and page_events:
                crash_points.append(rng.choice(page_events))
            else:
                crash_points.append(rng.randrange(1, max(total_events, 2)))
        for i in range(trials_per_combo):
            clean = crash_points[i] is None
            cp = crash_points[i]
            trial_rng = random.Random(base_seed * 31 + ci * 104729 + i)
            res = run_one_trial(i, device, sw, ops, cp, trial_rng,
                                lost_write_prob)
            stats.trials += 1
            stats.crashes += 0 if res.clean_shutdown else 1
            stats.clean += 1 if res.clean_shutdown else 0
            stats.pages_good += res.pages_good
            stats.pages_old += res.pages_old
            stats.pages_mixed += res.pages_mixed
            stats.pages_lost += res.pages_lost
            stats.fpi_restored += res.fpi_restored
            stats.dwb_restored += res.dwb_restored
            stats.unrepairable += res.unrepairable
            stats.misjudged += res.misjudged
            stats.repair_success += res.repair_success
            stats.data_loss_trials += res.data_loss
            stats.rows_correct += res.rows_correct
            stats.rows_wrong += res.rows_wrong
            stats.rows_missing += res.rows_missing
            stats.bad_wal_frames += res.bad_wal_frames
            # 留 3 个有代表性的样本（含混合页/丢写）供报告展示
            if len(stats.sample_trials) < 3 and (
                    res.pages_mixed or res.pages_lost) and not clean:
                stats.sample_trials.append(res)
        all_stats.append(stats)
    return all_stats, baseline_cost

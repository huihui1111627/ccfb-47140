"""数据库引擎：缓冲池、正常写路径与 ARIES-lite 故障恢复。

正常写路径（steal/no-force，允许把未提交事务的脏页提前刷盘）：

1. 事务 UPDATE 先写 WAL（含 undo 所需的旧值），再改内存页；
2. 页第一次在检查点后变脏且 FPI 开关打开时，整页镜像写入 WAL；
3. 提交只保证 WAL 落盘（no-force），脏页稍后按缓冲池策略刷；
4. 刷页：DWB 开则先整页写双写缓冲并 fsync，再写主区；
   原子写开则主区一次全落；否则按扇区写（可能半截）。

恢复：分析（事务表/脏页表）→ 处理 DWB → 从最后一个检查点 redo
（遇坏页用 FPI 建基线）→ undo 未提交事务 → 刷盘并写检查点。
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from .config import Switches
from .disk import Disk, PowerFailure
from .page import ChecksumError, Page, slots_for
from .wal import (CKPT_ENTRY, CKPT_HEAD, FPI_HEAD, T_ABORT, T_BEGIN,
                  T_CKPT, T_COMMIT, T_FPI, T_UPDATE, UPDATE_BODY,
                  WAL_MAX_SECTORS, Wal, WalRecord)

WAL_BASE = 0
DATA_BASE = WAL_BASE + WAL_MAX_SECTORS
DATA_RESERVED_PAGES = 64           # 主数据区预留页数
DWB_SLOTS = 16
DWB_MAGIC = b"DWB1"
DWB_HDR = 4096                     # 每个 DWB 槽的头部预留（至少 1 扇区）
DWB_HDR_STRUCT = struct.Struct(">4sIIQ")  # magic, page_id, version, lsn


@dataclass
class RecoveryReport:
    page_classification: List[dict] = field(default_factory=list)
    dwb_restores: List[int] = field(default_factory=list)
    fpi_restores: List[int] = field(default_factory=list)
    unrepairable: List[int] = field(default_factory=list)
    undone_txns: List[int] = field(default_factory=list)
    bad_wal_frames: int = 0
    records_redone: int = 0
    steps: List[str] = field(default_factory=list)
    lost_write_detected: List[int] = field(default_factory=list)
    misjudged_pages: List[int] = field(default_factory=list)
    committed_txns: List[int] = field(default_factory=list)


class Database:
    def __init__(self, disk: Disk, switches: Switches):
        self.disk = disk
        self.sw = switches
        self.page_size = disk.page_size
        self.sector_size = disk.sector_size
        self.spp = self.page_size // self.sector_size
        self.slots = slots_for(self.page_size)
        self.wal = Wal(disk, WAL_BASE, self.sector_size)
        self.buffer: Dict[int, Page] = {}
        self.dirty: Dict[int, int] = {}          # page_id -> 变脏时 LSN
        self.fpi_done: Set[int] = set()
        self.next_txn = 1
        self.next_row_id = 1
        self.next_page_id = 0
        self.next_lsn = 0
        self.dwb_round_robin = 0
        self.last_checkpoint_lsn = 0
        self.recovery_report: Optional[RecoveryReport] = None
        # 缓冲池容量：脏页超过上限就淘汰刷盘，模拟真实 buffer pool 压力，
        # 也让断电更常落在页写中途，产生半截页。
        self.buffer_capacity = 6

    def _evict_if_needed(self) -> None:
        if len(self.buffer) < self.buffer_capacity:
            return
        # 优先淘汰脏页（刷盘），挑 LSN 最老的
        dirty_sorted = sorted(self.dirty.items(), key=lambda kv: kv[1])
        if dirty_sorted:
            self.flush_page(dirty_sorted[0][0])
        else:
            # 全是干净页，直接淘汰一个
            victim = next(iter(self.buffer))
            self.buffer.pop(victim, None)

    # ------------------------------------------------------------------
    def _alloc_lsn(self) -> int:
        # LSN 单调递增，由 WAL 对象统一发放，检查点回收后也不撞号
        lsn = self.wal.lsn
        self.wal.lsn += 1
        self.next_lsn = self.wal.lsn
        return lsn

    def _page_base_sector(self, page_id: int) -> int:
        return DATA_BASE + page_id * self.spp

    def _dwb_base_sector(self, slot: int) -> int:
        sectors_per_slot = (DWB_HDR + self.page_size +
                            self.sector_size - 1) // self.sector_size
        dwb_start = DATA_BASE + DATA_RESERVED_PAGES * self.spp
        return dwb_start + slot * sectors_per_slot

    # ------------------------------------------------------------------
    # 正常运行路径
    # ------------------------------------------------------------------
    def begin(self) -> int:
        txn = self.next_txn
        self.next_txn += 1
        rec = WalRecord(T_BEGIN, self._alloc_lsn(), txn)
        self.wal.append(rec)
        return txn

    def _load_page(self, page_id: int) -> Page:
        if page_id in self.buffer:
            return self.buffer[page_id]
        self._evict_if_needed()
        raw = self.disk.read_sectors(self._page_base_sector(page_id), self.spp)
        page = Page.decode(raw, self.sw.checksum)
        self.buffer[page_id] = page
        return page

    def _new_page(self) -> Page:
        self._evict_if_needed()
        pid = self.next_page_id
        self.next_page_id += 1
        page = Page(pid)
        page.init_slots(self.page_size)
        self.buffer[pid] = page
        # 不在此处写 FPI：新空页尚未被修改，等它第一次真正变脏时
        # （insert_row/update_row）再把当时的完整内容写入 WAL，避免
        # 恢复时拿到一个不含后续行的过期镜像。
        return page

    def insert_row(self, txn: int, value: int) -> Tuple[int, int]:
        """在末尾页找空槽插入，返回 (page_id, slot)。"""
        page = None
        if self.next_page_id > 0:
            page = self.buffer.get(self.next_page_id - 1)
            if page is None:
                page = self._load_page(self.next_page_id - 1)
        if page is None or all(r is not None for r in page.rows):
            page = self._new_page()
        slot = next(i for i, r in enumerate(page.rows) if r is None)
        rid = self.next_row_id
        self.next_row_id += 1
        if self.sw.fpi and page.page_id not in self.fpi_done:
            payload = FPI_HEAD.pack(page.page_id, page.page_version) + \
                page.encode(self.sw.checksum, self.page_size)
            self.wal.append(WalRecord(T_FPI, self._alloc_lsn(), 0, payload))
            self.fpi_done.add(page.page_id)
        body = UPDATE_BODY.pack(page.page_id, slot, rid, 0, value, 0, 1)
        lsn = self.wal.append(WalRecord(T_UPDATE, self._alloc_lsn(),
                                        txn, body))
        page.rows[slot] = (rid, value, 1)  # 新插入行经历一次变更，upd=1
        page.page_lsn = lsn
        page.page_version += 1
        self.dirty.setdefault(page.page_id, lsn)
        return page.page_id, slot

    def update_row(self, txn: int, page_id: int, slot: int,
                   new_value: int) -> None:
        page = self._load_page(page_id)
        row = page.rows[slot]
        if row is None:
            raise RuntimeError("更新空槽 page=%s slot=%s" % (page_id, slot))
        rid, old_value, old_upd = row
        if self.sw.fpi and page_id not in self.fpi_done:
            payload = FPI_HEAD.pack(page_id, page.page_version) + \
                page.encode(self.sw.checksum, self.page_size)
            self.wal.append(WalRecord(T_FPI, self._alloc_lsn(), 0, payload))
            self.fpi_done.add(page_id)
        body = UPDATE_BODY.pack(page_id, slot, rid, old_value, new_value,
                                old_upd, 0)
        lsn = self.wal.append(WalRecord(T_UPDATE, self._alloc_lsn(),
                                        txn, body))
        page.rows[slot] = (rid, new_value, old_upd + 1)
        page.page_lsn = lsn
        page.page_version += 1
        self.dirty.setdefault(page_id, lsn)

    def commit(self, txn: int) -> None:
        self.wal.append(WalRecord(T_COMMIT, self._alloc_lsn(), txn),
                        fsync=True)

    def abort(self, txn: int) -> None:
        self.wal.append(WalRecord(T_ABORT, self._alloc_lsn(), txn),
                        fsync=True)

    # ------------------------------------------------------------------
    def flush_page(self, page_id: int) -> None:
        page = self.buffer[page_id]
        # WAL-before-page 规则（steal/no-force 正确性的前提）：页落盘前，
        # 它所包含的全部修改对应的日志必须先持久化，否则崩溃后无法 undo
        # 未提交事务、也无法 redo。flush_all 把缓冲的日志扇区落盘并 fsync。
        self.wal.flush_all()
        image = page.encode(self.sw.checksum, self.page_size)
        base = self._page_base_sector(page_id)
        self.disk.begin_page_write(page_id, base, image)
        if self.sw.dwb:
            slot = self.dwb_round_robin % DWB_SLOTS
            self.dwb_round_robin += 1
            dwb_base = self._dwb_base_sector(slot)
            hdr = DWB_HDR_STRUCT.pack(DWB_MAGIC, page.page_id,
                                      page.page_version, page.page_lsn)
            hdr = hdr + b"\x00" * (DWB_HDR - len(hdr))
            self.disk.write_sectors(dwb_base, hdr, "dwb", sequential=True)
            self.disk.write_sectors(dwb_base + DWB_HDR // self.sector_size,
                                    image, "dwb", sequential=True,
                                    atomic=self.sw.atomic)
            self.disk.fsync("dwb")
        self.disk.write_sectors(base, image, "data",
                                sequential=False, atomic=self.sw.atomic)
        self.dirty.pop(page_id, None)

    def flush_all_pages(self) -> None:
        for pid in sorted(self.dirty):
            self.flush_page(pid)
        if self.dirty:  # flush_page 会清空 dirty，正常为空，防御性检查
            self.dirty.clear()
        self.disk.fsync("data")

    def checkpoint(self) -> None:
        self.flush_all_pages()
        redo_lsn = self.next_lsn
        dirty_items = sorted(self.dirty.items())
        body = CKPT_HEAD.pack(redo_lsn, len(dirty_items))
        for pid, lsn in dirty_items:
            body += CKPT_ENTRY.pack(pid, lsn)
        self.wal.append(WalRecord(T_CKPT, self._alloc_lsn(), 0, body),
                        fsync=True)
        self.last_checkpoint_lsn = redo_lsn
        self.wal.recycle(redo_lsn, self.wal.read_all()[0])
        self.fpi_done.clear()

    # ------------------------------------------------------------------
    # 故障恢复
    # ------------------------------------------------------------------
    def recover(self) -> RecoveryReport:
        report = RecoveryReport()
        self.recovery_report = report
        self.disk.power_cycle()
        self.buffer = {}
        self.dirty = {}
        self.fpi_done = set()

        # 断电瞬间所有页的上帝视角分类（需求 1）
        report.page_classification = [
            self.disk.classify_page(pid, self._page_base_sector(pid),
                                    atomic_writes=self.sw.atomic)
            for pid in sorted(self.disk.page_last)]

        records, bad = self.wal.read_all()
        report.bad_wal_frames = bad
        report.steps.append("扫描 WAL：读出 %d 条完整记录，%d 个损坏帧被拒绝"
                            % (len(records), bad))

        # ---- 分析阶段：最后一个检查点、事务表、redo 起点 ----
        # 事务表对任何记录里出现的 txn_id 建档，默认 active；只有见到
        # COMMIT/ABORT 才改状态。这样即使 BEGIN 帧在撕裂扇区里丢失，
        # 未提交事务的 UPDATE 仍会被识别并在 undo 阶段回滚。
        redo_from = 0
        last_ckpt_idx = -1
        txn_state: Dict[int, str] = {}
        for idx, rec in enumerate(records):
            if rec.rtype == T_CKPT:
                last_ckpt_idx = idx
                redo_from, _ = CKPT_HEAD.unpack(rec.payload[:CKPT_HEAD.size])
            if rec.txn_id > 0:
                txn_state.setdefault(rec.txn_id, "active")
            if rec.rtype == T_COMMIT:
                txn_state[rec.txn_id] = "committed"
                report.committed_txns.append(rec.txn_id)
            elif rec.rtype == T_ABORT:
                txn_state[rec.txn_id] = "aborted"
        if last_ckpt_idx >= 0:
            report.steps.append("分析：找到检查点，从 LSN=%d 开始 redo"
                                % redo_from)
        else:
            report.steps.append("分析：无检查点，从头 redo")

        # 重建内存分配器状态（断电后这些易失计数器归零，必须从日志重放出来）
        max_txn, max_row, max_page, max_lsn = 0, 0, 0, 0
        for rec in records:
            max_txn = max(max_txn, rec.txn_id)
            max_lsn = max(max_lsn, rec.lsn)
            if rec.rtype == T_UPDATE:
                pid, slot, rid, _, _, _, _ = UPDATE_BODY.unpack(rec.payload)
                max_row = max(max_row, rid)
                max_page = max(max_page, pid)
            elif rec.rtype == T_FPI:
                pid, _ = FPI_HEAD.unpack(rec.payload[:FPI_HEAD.size])
                max_page = max(max_page, pid)
        self.next_txn = max_txn + 1
        self.next_row_id = max_row + 1
        self.next_page_id = max_page + 1
        # WAL 的 LSN 必须推进到磁盘上见过的最大值之后，避免新帧撞号
        self.wal.lsn = max(max_lsn + 1, self.wal.lsn)
        self.next_lsn = self.wal.lsn

        # ---- DWB 阶段：主区损坏/陈旧时用双写缓冲恢复 ----
        if self.sw.dwb:
            self._apply_dwb(records, report)

        # ---- Redo：物理重放所有 LSN >= redo_from 的记录 ----
        corrupt: Set[int] = set()
        for rec in records:
            if rec.lsn < redo_from:
                continue
            if rec.rtype == T_FPI:
                pid, ver = FPI_HEAD.unpack(rec.payload[:FPI_HEAD.size])
                img = rec.payload[FPI_HEAD.size:]
                raw = self.disk.read_sectors(self._page_base_sector(pid),
                                             self.spp)
                need_restore = False
                if raw == b"\x00" * self.page_size:
                    need_restore = True
                else:
                    try:
                        cur = Page.decode(raw, self.sw.checksum)
                        if cur.page_lsn < rec.lsn:
                            need_restore = True
                    except ChecksumError:
                        need_restore = True
                if need_restore:
                    base = self._page_base_sector(pid)
                    self.disk.write_sectors(base, img, "data",
                                            atomic=self.sw.atomic)
                    self.buffer[pid] = Page.decode(img, self.sw.checksum)
                    corrupt.discard(pid)
                    report.fpi_restores.append(pid)
                    report.steps.append(
                        "redo FPI：页 %d 损坏/陈旧，用日志全页镜像重建" % pid)
                continue
            if rec.rtype != T_UPDATE:
                continue
            pid, slot, rid, old_val, new_val, old_upd, is_insert = \
                UPDATE_BODY.unpack(rec.payload)
            if pid in corrupt:
                report.steps.append(
                    "redo UPDATE LSN=%d：页 %d 已损坏且无基线，跳过"
                    % (rec.lsn, pid))
                continue
            raw = self.disk.read_sectors(self._page_base_sector(pid),
                                         self.spp)
            try:
                page = self.buffer.get(pid) or Page.decode(
                    raw, self.sw.checksum)
            except ChecksumError:
                if pid not in corrupt:
                    corrupt.add(pid)
                    report.unrepairable.append(pid)
                report.steps.append(
                    "redo UPDATE LSN=%d：页 %d 校验失败且没有 FPI/DWB 基线，"
                    "该页无法修复" % (rec.lsn, pid))
                continue
            self.buffer[pid] = page
            if page.page_lsn >= rec.lsn:
                continue  # 该更新已在盘上（含 DWB/FPI 恢复出的高 LSN 页）
            if is_insert:
                page.rows[slot] = (rid, new_val, old_upd + 1)
            else:
                row = page.rows[slot]
                if row is None or row[0] != rid:
                    page.rows[slot] = (rid, new_val, old_upd + 1)
                else:
                    _, cur_val, cur_upd = row
                    page.rows[slot] = (rid, new_val,
                                       max(cur_upd, old_upd + 1))
            page.page_lsn = rec.lsn
            page.page_version += 1
            self.dirty[pid] = rec.lsn
            report.records_redone += 1

        if corrupt:
            report.steps.append("redo 结束：无法修复的页 %s" % sorted(corrupt))

        # ---- Undo：未提交（active）与显式回滚（aborted）事务都要撤销 ----
        winner = {t for t, s in txn_state.items() if s == "committed"}
        losers = [t for t, s in txn_state.items()
                  if s in ("active", "aborted")]
        # 每个 rid 上“已提交事务”留下的最高 LSN。若某条未提交 UPDATE 的
        # LSN 低于此水位，说明该行此后又被已提交事务改过，最终状态归已提交
        # 事务所有，不能再被这条更早的未提交更新回滚覆盖。
        committed_high: Dict[int, int] = {}
        for rec in records:
            if rec.rtype == T_UPDATE and rec.txn_id in winner:
                _p, _s, rid, _o, _n, _u, _i = UPDATE_BODY.unpack(rec.payload)
                committed_high[rid] = max(committed_high.get(rid, -1),
                                          rec.lsn)
        if losers:
            report.steps.append("undo：回滚未提交/已中止事务 %s" % losers)
        for rec in reversed(records):
            if rec.rtype != T_UPDATE or rec.txn_id not in losers:
                continue
            pid, slot, rid, old_val, _, old_upd, is_insert = \
                UPDATE_BODY.unpack(rec.payload)
            if pid in corrupt:
                continue
            if rec.lsn < committed_high.get(rid, -1):
                continue  # 该行已有更高 LSN 的已提交状态，跳过
            page = self.buffer.get(pid)
            if page is None:
                raw = self.disk.read_sectors(self._page_base_sector(pid),
                                             self.spp)
                try:
                    page = Page.decode(raw, self.sw.checksum)
                except ChecksumError:
                    continue
                self.buffer[pid] = page
            if page.rows[slot] is None or page.rows[slot][0] != rid:
                continue
            if is_insert:
                page.rows[slot] = None          # 插入回滚：槽位清空
            else:
                page.rows[slot] = (rid, old_val, old_upd)  # 更新回滚：还原旧值
            page.page_version += 1
            self.dirty[pid] = rec.lsn
        report.undone_txns = losers

        # ---- 收尾：全部刷盘并写检查点 ----
        self.flush_all_pages()
        redo_lsn = self.next_lsn
        body = CKPT_HEAD.pack(redo_lsn, 0)
        self.wal.append(WalRecord(T_CKPT, self._alloc_lsn(), 0, body),
                        fsync=True)
        self.last_checkpoint_lsn = redo_lsn
        report.steps.append("恢复完成：脏页刷盘并写入新检查点；已提交事务 %s"
                            % sorted(winner))
        return report

    def _apply_dwb(self, records: List[WalRecord],
                   report: RecoveryReport) -> None:
        """扫描双写缓冲槽，主区页损坏或比 DWB 陈旧时拷贝恢复。"""
        for slot in range(DWB_SLOTS):
            base = self._dwb_base_sector(slot)
            hdr_sectors = DWB_HDR // self.sector_size
            raw_hdr = self.disk.read_sectors(base, hdr_sectors)
            if raw_hdr[:4] != DWB_MAGIC:
                continue  # 空槽或槽头撕裂（含魔数所在扇区没写好）
            magic, pid, ver, hdr_lsn = DWB_HDR_STRUCT.unpack(
                raw_hdr[:DWB_HDR_STRUCT.size])
            img = self.disk.read_sectors(
                base + hdr_sectors, self.spp)[:self.page_size]
            if img == b"\x00" * self.page_size:
                continue  # DWB 槽自身在断电时撕裂，丢弃
            try:
                dwb_page = Page.decode(img, self.sw.checksum)
            except ChecksumError:
                report.steps.append(
                    "DWB 槽 %d 镜像校验失败（槽本身撕裂），放弃该副本" % slot)
                continue
            main_raw = self.disk.read_sectors(
                self._page_base_sector(pid), self.spp)
            reason = None
            if main_raw == b"\x00" * self.page_size:
                reason = "主区页未写过"
            else:
                try:
                    main_page = Page.decode(main_raw, self.sw.checksum)
                    if main_page.page_lsn < hdr_lsn:
                        reason = "主区页 LSN 陈旧（疑似丢写）"
                except ChecksumError:
                    reason = "主区页校验失败（半截页）"
            if reason:
                self.disk.write_sectors(self._page_base_sector(pid), img,
                                        "data", atomic=self.sw.atomic)
                self.buffer[pid] = dwb_page
                report.dwb_restores.append(pid)
                if "丢写" in reason:
                    report.lost_write_detected.append(pid)
                report.steps.append("DWB：页 %d %s，从双写缓冲副本恢复"
                                    % (pid, reason))

    # ------------------------------------------------------------------
    def committed_row_snapshot(self) -> Dict[int, Tuple[int, int]]:
        """当前缓冲池里所有行的 row_id -> (value, upd_count)。

        无法修复的坏页不在缓冲池中，其行自然缺席，由实验侧统计为丢失。
        """
        out: Dict[int, Tuple[int, int]] = {}
        for pid in range(self.next_page_id):
            page = self.buffer.get(pid)
            if page is None:
                raw = self.disk.read_sectors(self._page_base_sector(pid),
                                             self.spp)
                if raw == b"\x00" * self.page_size:
                    continue
                try:
                    page = Page.decode(raw, self.sw.checksum)
                except ChecksumError:
                    continue  # 不可修复页：行丢失
            for row in page.rows:
                if row is not None:
                    out[row[0]] = (row[1], row[2])
        return out

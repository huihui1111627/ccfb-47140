"""块设备仿真：扇区是原子写单位，可在任意一次写事件中断电。

真实磁盘的语义建模：

1. 一次扇区写要么完整落盘、要么完全没落（扇区原子性）；但一个页由
   多个扇区组成，断电瞬间正在写的页只有一部分扇区落盘，且哪些落盘
   是随机的（电容余电、写电路时序都不确定）。
2. “丢写”(lost write)：盘对上层报了写成功，断电后内容却回到旧版本。
3. 校验和存放在页头扇区里，页头扇区没写好时校验值会和数据一起坏。
4. fsync 本身也可能在完成前断电。

磁盘不理解页语义，只记录每个扇区的字节与版本号；页级的新旧判定
由 classify_page 结合每次整页写的镜像完成（这是仿真的“上帝视角”，
真实系统没有，只用于实验核对）。
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple


class PowerFailure(Exception):
    """模拟断电：抛出时缓冲池等易失状态全部丢失，磁盘字节保留。"""


@dataclass
class CrashPlan:
    """一次断电计划。

    events_left      再发生多少次写事件（扇区写 / fsync）后断电
    survive_prob     断电瞬间，本次页写中尚未落盘的扇区随机落下的概率
    lost_write_prob  断电时，每个“曾报成功但可回退”的扇区真正丢写的概率
    lost_write_max   单次断电最多丢写的扇区数
    """

    events_left: int
    survive_prob: float = 0.35
    lost_write_prob: float = 0.02
    lost_write_max: int = 3


class Disk:
    def __init__(self, page_size: int, sector_size: int,
                 rng: random.Random, seq_cost: float, rand_cost: float,
                 fsync_cost: float):
        self.page_size = page_size
        self.sector_size = sector_size
        self.rng = rng
        self.seq_cost = seq_cost
        self.rand_cost = rand_cost
        self.fsync_cost = fsync_cost

        self.buf = bytearray()          # 持久介质内容
        self.versions: List[int] = []   # 每个扇区的版本号
        self.lost_sectors = set()       # 当前内容为“丢写回退”的扇区
        self._prev: Dict[int, bytes] = {}  # 每个扇区上一版字节（丢写回退用）
        self._version_counter = 0

        # 上帝视角：每个页的全部历史镜像（最新在末尾），用于断电后逐扇区
        # 判定新旧；只留最近若干版即可覆盖跨版本丢写/撕裂。
        self.page_history: Dict[int, List[bytes]] = {}
        self.page_base: Dict[int, int] = {}

        self.alive = True
        self.plan: Optional[CrashPlan] = None
        self._last_survive_prob = 0.35
        self.event_index = 0  # 全局写事件序号（断电点编号）
        self.event_regions: List[str] = []  # 每个事件所属区域，用于采样

        # 代价统计
        self.bytes_written = {"data": 0, "wal": 0, "dwb": 0}
        self.fsyncs = {"data": 0, "wal": 0, "dwb": 0}
        self.time_units = 0.0
        self.power_failures = 0
        # 每个区已 fsync 确认的最高“写序号”。fsync 确认过的扇区在断电时
        # 不参与丢写回退——真实盘对 fsync 成功的数据负有持久化责任，
        # lost write 只可能发生在“报成功但尚未 fsync”的写上。
        self.fsynced_version = {"data": 0, "wal": 0, "dwb": 0}
        self._sector_write_version: Dict[int, int] = {}
        self._sector_region: Dict[int, str] = {}

    # ------------------------------------------------------------------
    def _ensure(self, sector: int) -> None:
        need = (sector + 1) * self.sector_size
        if len(self.buf) < need:
            extra = need - len(self.buf)
            self.buf.extend(b"\x00" * extra)
            self.versions.extend([0] * (extra // self.sector_size))

    def _write_one_sector(self, sector: int, chunk: bytes,
                          region: str = "data") -> None:
        self._ensure(sector)
        old = bytes(self.buf[sector * self.sector_size:
                             (sector + 1) * self.sector_size])
        self._prev[sector] = old
        off = sector * self.sector_size
        self.buf[off:off + self.sector_size] = chunk
        self._version_counter += 1
        self.versions[sector] = self._version_counter
        self._sector_write_version[sector] = self._version_counter
        self._sector_region[sector] = region
        self.lost_sectors.discard(sector)  # 新的成功写覆盖丢写标记

    def _tick(self, region: str, sequential: bool) -> None:
        """一次写事件。返回前若到了断电点则触发断电。"""
        self.event_index += 1
        self.event_regions.append(region)
        self.time_units += self.seq_cost if sequential else self.rand_cost
        if self.plan is None:
            return
        self.plan.events_left -= 1
        if self.plan.events_left > 0:
            return
        self._crash()

    def _crash(self) -> None:
        self.power_failures += 1
        # 断电瞬间本次页写残留扇区的随机落盘概率（plan 马上要清空，先存下）
        self._last_survive_prob = self.plan.survive_prob
        # 丢写：只在“报成功但尚未 fsync”的扇区里随机回退到旧版本。
        # 已 fsync 确认的扇区受持久化保证保护，不参与回退。
        if self.plan is not None and self._prev:
            candidates = [
                sec for sec in self._prev
                if self._sector_write_version.get(sec, 0)
                > self._sector_fsync_watermark(sec)]
            self.rng.shuffle(candidates)
            taken = 0
            for sec in candidates:
                if taken >= self.plan.lost_write_max:
                    break
                if self.rng.random() < self.plan.lost_write_prob:
                    off = sec * self.sector_size
                    self.buf[off:off + self.sector_size] = self._prev[sec]
                    self.lost_sectors.add(sec)
                    taken += 1
        self.alive = False
        self.plan = None
        raise PowerFailure("意外断电")

    def _sector_fsync_watermark(self, sector: int) -> int:
        """返回扇区所属区当前的 fsync 水位（写序号）。"""
        region = self._sector_region.get(sector, "data")
        return self.fsynced_version.get(region, 0)

    # ------------------------------------------------------------------
    def begin_page_write(self, page_id: int, base_sector: int,
                         image: bytes) -> None:
        """引擎写整页前登记镜像（上帝视角用）。"""
        hist = self.page_history.setdefault(page_id, [])
        hist.append(image)
        # 只保留最近 8 个版本，控制内存；足够覆盖跨版本丢写判定
        if len(hist) > 8:
            del hist[:-8]
        self.page_base[page_id] = base_sector

    @property
    def page_last(self) -> Dict[int, bytes]:
        return {pid: hist[-1] for pid, hist in self.page_history.items()
                if hist}

    @property
    def page_prev(self) -> Dict[int, bytes]:
        return {pid: hist[-2] for pid, hist in self.page_history.items()
                if len(hist) >= 2}

    def write_sectors(self, base_sector: int, data: bytes, region: str,
                      sequential: bool = False, atomic: bool = False,
                      torn_survive: bool = True) -> None:
        """把 data 按扇区写入。

        atomic=True      整批要么全落要么全不落（原子写开关）。
        torn_survive=False 断电时未写到的扇区不随机补落（WAL 顺序追加，
                         撕裂的只是最后一个帧，交给帧 CRC 识别）。
        """
        assert len(data) % self.sector_size == 0
        n = len(data) // self.sector_size
        chunks = [(base_sector + i, data[i * self.sector_size:
                                         (i + 1) * self.sector_size])
                  for i in range(n)]
        if atomic:
            # 原子写：整页一次事件，断电时完全不落
            self.bytes_written[region] += len(data)
            try:
                self._tick(region, sequential)
            except PowerFailure:
                raise
            for sec, chunk in chunks:
                self._write_one_sector(sec, chunk, region)
            return

        written = 0
        try:
            for sec, chunk in chunks:
                self.bytes_written[region] += self.sector_size
                self._tick(region, sequential)
                self._write_one_sector(sec, chunk, region)
                written += 1
        except PowerFailure:
            # 断电瞬间：本次页写剩余扇区随机落下一部分（WAL 不补落）
            if torn_survive:
                for sec, chunk in chunks[written:]:
                    if self.rng.random() < self._last_survive_prob:
                        self._write_one_sector(sec, chunk, region)
            raise

    def fsync(self, region: str) -> None:
        # fsync 也是一个可断电事件，纳入统一的事件计数与区域轨迹，
        # 这样断电点编号在不同运行之间保持一致、可复现。
        self.event_index += 1
        self.event_regions.append("fsync:" + region)
        self.time_units += self.fsync_cost
        if self.plan is not None:
            self.plan.events_left -= 1
            if self.plan.events_left <= 0:
                self._crash()
        self.fsyncs[region] += 1
        # fsync 成功：该区当前所有写都已持久化，记下写序号水位
        self.fsynced_version[region] = self._version_counter

    def power_cycle(self) -> None:
        """重启：介质内容保留，易失状态清空。"""
        self.alive = True
        self.plan = None

    def arm(self, plan: CrashPlan) -> None:
        self.plan = plan

    def disarm(self) -> None:
        self.plan = None

    # ------------------------------------------------------------------
    def read_sectors(self, base_sector: int, count: int) -> bytes:
        self._ensure(base_sector + count - 1)
        start = base_sector * self.sector_size
        return bytes(self.buf[start:start + count * self.sector_size])

    def classify_page(self, page_id: int, base_sector: int,
                      atomic_writes: bool = False) -> Dict:
        """上帝视角：断电后判定一页的每个扇区新旧。

        atomic_writes=True 时不会有“单次写撕裂”，因此跨版本的扇区混合
        只可能由丢写（早前原子写被回退）造成，归为 lost 而非 mixed。
        """
        spp = self.page_size // self.sector_size
        cur = self.read_sectors(base_sector, spp)
        if cur == b"\x00" * self.page_size:
            return {"page_id": page_id, "state": "unwritten",
                    "new_sectors": [], "old_sectors": list(range(spp)),
                    "lost_sectors": []}
        hist = self.page_history.get(page_id, [])
        if not hist:
            return {"page_id": page_id, "state": "unwritten",
                    "new_sectors": [], "old_sectors": list(range(spp)),
                    "lost_sectors": []}
        last = hist[-1]
        older = hist[:-1]

        def seg(img: bytes, i: int) -> bytes:
            return img[i * self.sector_size:(i + 1) * self.sector_size]

        new_idx, old_idx, lost_idx, torn_idx = [], [], [], []
        for i in range(spp):
            sec = base_sector + i
            chunk = cur[i * self.sector_size:(i + 1) * self.sector_size]
            if chunk == seg(last, i):
                new_idx.append(i)
                continue
            # 不属于最新版：判定它来自某个历史版本还是彻底撕裂
            in_history = any(chunk == seg(h, i) for h in older)
            old_idx.append(i)
            if in_history:
                # 停留在旧版本。原子写不会单扇区撕裂，所以这是丢写回退；
                # 普通写下可能是正常的“半截页”旧扇区。
                if atomic_writes:
                    lost_idx.append(i)
            else:
                torn_idx.append(i)  # 任何历史版本都对不上：撕裂
            if sec in self.lost_sectors:
                lost_idx.append(i)
        lost_idx = sorted(set(lost_idx))
        if not new_idx:
            state = "old"            # 整页停留在旧版（含原子写整页未落）
        elif len(new_idx) == spp and not lost_idx and not torn_idx:
            state = "good"
        elif lost_idx:
            state = "lost"
        else:
            state = "mixed"          # 一部分新、一部分旧/撕裂
        return {"page_id": page_id, "state": state,
                "new_sectors": new_idx, "old_sectors": old_idx,
                "lost_sectors": lost_idx,
                "note": ("新扇区 %s，旧/撕裂扇区 %s" % (new_idx, old_idx)
                         if state == "mixed" else "")}

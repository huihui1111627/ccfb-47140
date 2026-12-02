"""配置：防护开关组合与设备参数。"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Switches:
    """四种防半截页手段的开关组合。

    checksum  页校验和（页头 crc32，校验值本身也可能落在损坏扇区里）
    fpi       WAL 全页镜像 (full-page image，对应 full_page_writes)：
              检查点后页第一次变脏，整页写入 WAL，恢复时用它做页的基线
    dwb       双写缓冲 (doublewrite buffer)：页先整页顺序写入 DWB 并
              fsync，再写主区；恢复时主区损坏/陈旧可从 DWB 拷贝
    atomic    扇区原子写（或更大的原子写单元能一次写完整页，模拟
              NVMe atomic-write / 写时复制文件系统）：一次页写要么全落
              要么全不落，不会出现新旧混合
    """

    checksum: bool = False
    fpi: bool = False
    dwb: bool = False
    atomic: bool = False

    @property
    def name(self) -> str:
        parts = []
        parts.append("crc" if self.checksum else "nocrc")
        parts.append("fpi" if self.fpi else "nofpi")
        parts.append("dwb" if self.dwb else "nodwb")
        parts.append("atom" if self.atomic else "sector")
        return "+".join(parts)

    @property
    def label(self) -> str:
        on = [n for n in ("checksum", "FPI", "DWB", "atomic") if getattr(
            self, {"checksum": "checksum", "FPI": "fpi",
                   "DWB": "dwb", "atomic": "atomic"}[n])]
        return "WAL + " + ("+".join(on) if on else "无任何防护")

    @property
    def note(self) -> str:
        """该组合的语义说明（包括开关失效的情况）。"""
        notes = []
        if not self.checksum:
            notes.append("无校验和：新旧混合页无法被识别")
        if self.fpi and not self.checksum:
            notes.append("FPI 已开但无校验和：恢复时无法判断页是否损坏，"
                         "FPI 基线不会被触发，等同于关闭")
        if self.dwb and not self.checksum:
            notes.append("DWB 已开但无校验和：混合页识别不出来，"
                         "DWB 只对丢写（陈旧好页）有效")
        if self.atomic and (self.fpi or self.dwb):
            notes.append("原子写下不会产生混合页，FPI/DWB 属于冗余开销")
        return "；".join(notes)


# 实验矩阵：从“什么都不开”到全开，外加几组有代表性的组合。
SWITCH_MATRIX = [
    Switches(False, False, False, False),   # 基线：只靠 WAL 回放
    Switches(True,  False, False, False),   # 只开校验和：能发现，修不了
    Switches(True,  True,  False, False),   # 经典 PostgreSQL 方案
    Switches(True,  False, True,  False),   # 经典 MySQL InnoDB 方案
    Switches(True,  True,  True,  False),   # FPI+DWB 双保险
    Switches(False, True,  False, False),   # FPI 但无校验和（失效演示）
    Switches(False, False, True,  False),   # DWB 但无校验和（半失效演示）
    Switches(False, False, False, True),    # 纯原子写
    Switches(True,  False, False, True),    # 原子写 + 校验和（还能抓丢写）
]


@dataclass(frozen=True)
class Device:
    """一种页大小 / 扇区大小的盘。"""

    name: str
    page_size: int
    sector_size: int
    # 代价模型参数（相对值，单位为抽象“写时间单位”）
    seq_write_per_sector: float   # 顺序写一个扇区
    rand_write_per_sector: float  # 随机写一个扇区
    fsync_cost: float             # 一次 fsync 的刷盘等待

    @property
    def sectors_per_page(self) -> int:
        assert self.page_size % self.sector_size == 0
        return self.page_size // self.sector_size


DEVICES = [
    Device("传统 SATA SSD（4K 扇区 / 16K 页）", 16 * 1024, 4096,
           seq_write_per_sector=1.0, rand_write_per_sector=2.2,
           fsync_cost=6.0),
    Device("512e 磁盘（512B 扇区 / 16K 页）", 16 * 1024, 512,
           seq_write_per_sector=0.55, rand_write_per_sector=1.4,
           fsync_cost=9.0),
    Device("大页盘（4K 扇区 / 64K 页）", 64 * 1024, 4096,
           seq_write_per_sector=1.0, rand_write_per_sector=2.2,
           fsync_cost=6.0),
]

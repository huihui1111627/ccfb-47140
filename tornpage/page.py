"""数据页格式与校验和。

页布局（页大小 16K 或 64K）::

    +----------------- 头部 40 字节 -----------------+
    | magic(4) page_id(4) page_lsn(8) checksum(4)   |
    | row_count(4) page_version(4) reserved(12)     |
    +-----------------------------------------------+
    | 定长行槽位，每行 32 字节，槽位首 4 字节为      |
    | 0xFFFFFFFF 表示空槽                            |
    +-----------------------------------------------+

校验和为整页 crc32（计算时 checksum 字段清零）。注意校验和本身
存放在页头里——如果包含页头的扇区没写好，校验值会和数据一起损坏，
这正是需求里要求处理的情况。
"""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from typing import List, Optional, Tuple

MAGIC = b"TPG1"
HEADER_SIZE = 40
ROW_SIZE = 32
EMPTY_ROW = 0xFFFFFFFF
HEADER_STRUCT = struct.Struct(">4sIIQII12x")  # >: 魔数,page_id,checksum,lsn,row_count,version
assert HEADER_STRUCT.size == HEADER_SIZE
ROW_STRUCT = struct.Struct(">IIQ16x")  # row_id, upd_count, value + 保留
assert ROW_STRUCT.size == ROW_SIZE


def slots_for(page_size: int) -> int:
    return (page_size - HEADER_SIZE) // ROW_SIZE


@dataclass
class Page:
    page_id: int
    page_lsn: int = 0
    page_version: int = 0
    rows: Optional[List[Optional[Tuple[int, int, int]]]] = None  # (row_id, value, upd_count)

    def init_slots(self, page_size: int) -> None:
        self.rows = [None] * slots_for(page_size)

    def encode(self, checksum_enabled: bool, page_size: int = None) -> bytes:
        # 调用方必须保证 rows 已填满定长槽位
        body = bytearray()
        row_count = 0
        for row in self.rows:
            if row is None:
                body.append(0xFF)
                body.extend(b"\xff" * (ROW_SIZE - 1))
            else:
                row_count += 1
                rid, value, upd = row
                body.extend(ROW_STRUCT.pack(rid, upd, value))
        header = HEADER_STRUCT.pack(MAGIC, self.page_id, 0,
                                    self.page_lsn, row_count, self.page_version)
        raw = bytes(header) + bytes(body)
        if page_size is not None and len(raw) < page_size:
            raw += b"\x00" * (page_size - len(raw))  # 先补齐再算 CRC
        if checksum_enabled:
            crc = zlib.crc32(raw) & 0xFFFFFFFF
            header = HEADER_STRUCT.pack(MAGIC, self.page_id, crc,
                                        self.page_lsn, row_count, self.page_version)
            raw = bytes(header) + raw[HEADER_SIZE:]
        return raw

    @staticmethod
    def decode(raw: bytes, checksum_enabled: bool) -> "Page":
        """解析一页。checksum_enabled 时校验失败抛 ChecksumError。"""
        if len(raw) < HEADER_SIZE or raw[:4] != MAGIC:
            raise ChecksumError("页头魔数损坏（页头扇区未写好或整页陈旧）")
        magic, pid, crc, lsn, row_count, version = HEADER_STRUCT.unpack(raw[:HEADER_SIZE])
        if checksum_enabled:
            # CRC 字段在页头偏移 8:12（magic4 + page_id4 之后）；
            # 把该槽清零后重算，才能和 encode 时的基线一致
            zeroed = raw[:8] + struct.pack(">I", 0) + raw[12:]
            actual = zlib.crc32(zeroed) & 0xFFFFFFFF
            if actual != crc:
                raise ChecksumError(
                    "crc32 校验失败：页内容新旧混合，或校验值所在扇区损坏")
        page = Page(pid, lsn, version)
        slots = slots_for(len(raw))
        rows: List[Optional[Tuple[int, int, int]]] = [None] * slots
        off = HEADER_SIZE
        for i in range(slots):
            rid, upd, value = ROW_STRUCT.unpack(raw[off:off + ROW_SIZE])
            if rid != EMPTY_ROW:
                rows[i] = (rid, value, upd)
            off += ROW_SIZE
        page.rows = rows
        return page


class ChecksumError(Exception):
    """页校验失败。"""

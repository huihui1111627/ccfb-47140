"""预写日志 (WAL)，扇区分组 + 大帧分片格式。

磁盘上的日志按扇区分组，每个扇区是一个自描述、自校验的独立单元::

    +---------------- 扇区头 16 字节 ----------------+
    | SMAG(4) sector_seq(4) payload_len(4) sec_crc(4)|
    +------------------------------------------------+
    | 帧 / 帧分片负载（见下），不足处补零            |
    +------------------------------------------------+

普通小帧（UPDATE/COMMIT 等）::

    FMAG(4) type(1) lsn(8) length(4) body... frame_crc(4)

大帧（FPI 全页镜像，可能超过一个扇区）拆成分片::

    FMAG(4) FRAG_BEGIN(1) lsn(8) frag_idx(4) len(4) chunk...
    FMAG(4) FRAG_MORE (1) lsn(8) frag_idx(4) len(4) chunk...
    FMAG(4) FRAG_END  (1) lsn(8) frag_idx(4) len(4) chunk... total_crc(4)

设计原因：扇区是磁盘原子写单位，断电最多撕裂“正在写的那一个扇区”。
扇区级 CRC 让恢复逐扇区独立判好坏——单个扇区损坏（连它自己的 CRC
字段所在扇区没写好也一样）只影响落在该扇区的帧，其他扇区日志完好，
不会因一条坏帧导致整段日志错位、全部失效。FPI 跨多扇区，其中任一
扇区损坏则整帧丢弃，页基线缺失交给 DWB / 后续 redo 兜底。

记录类型（普通帧 type 字段）：
  BEGIN/UPDATE/FPI/COMMIT/ABORT/CKPT
注意 FPI 逻辑记录在落盘时被拆成分片，读回时重组还原。
"""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from typing import List, Tuple

from .disk import Disk

SECTOR_MAGIC = b"WALS"
FRAME_MAGIC = b"WAL1"
SECTOR_HEADER = struct.Struct(">4sIII")           # magic, seq, payload_len, crc
SECTOR_HDR_LEN = SECTOR_HEADER.size
FRAME_HEADER = struct.Struct(">4sBQI")            # magic, type, lsn, length
HEADER_LEN = FRAME_HEADER.size
FRAG_HEADER = struct.Struct(">4sBQII")            # magic, flag, lsn, frag_idx, len
FRAG_HDR_LEN = FRAG_HEADER.size
FRAG_BEGIN, FRAG_MORE, FRAG_END = 10, 11, 12

T_BEGIN, T_UPDATE, T_FPI, T_COMMIT, T_ABORT, T_CKPT = range(6)
TYPE_NAME = {T_BEGIN: "BEGIN", T_UPDATE: "UPDATE", T_FPI: "FPI",
             T_COMMIT: "COMMIT", T_ABORT: "ABORT", T_CKPT: "CKPT"}

WAL_MAX_SECTORS = 1 << 16  # 日志区上限，db.py 从此处导入，避免循环依赖

# page, slot, row, old, new, old_upd, is_insert
UPDATE_BODY = struct.Struct(">IIIQQII")
FPI_HEAD = struct.Struct(">II")                   # page_id, page_version
CKPT_HEAD = struct.Struct(">QI")                  # redo_lsn, dirty count
CKPT_ENTRY = struct.Struct(">II")                 # page_id, lsn


@dataclass
class WalRecord:
    rtype: int
    lsn: int
    txn_id: int
    payload: bytes = b""


class Wal:
    def __init__(self, disk: Disk, base_sector: int, sector_size: int):
        self.disk = disk
        self.base_sector = base_sector
        self.sector_size = sector_size
        # 每扇区 = 16B 头 + payload + 4B 尾 CRC
        self.payload_cap = sector_size - SECTOR_HDR_LEN - 4
        self.lsn = 0
        self._cur = bytearray()        # 当前扇区累积的负载
        self._next_seq = 0
        self._persisted_sectors = 0
        self.max_lsn_seen = 0
        self.records_emitted = 0

    # ------------------------------------------------------------------
    def _emit_sector(self) -> None:
        if not self._cur:
            return
        payload = bytes(self._cur)
        # 布局：[16B 头][payload][补零][4B CRC]，头+负载+补零 = sector_size-4
        head = SECTOR_MAGIC + struct.pack(
            ">II", self._next_seq, len(payload)) + b"\x00\x00\x00\x00"
        assert len(head) == SECTOR_HDR_LEN
        body_len = self.sector_size - 4
        padding = body_len - SECTOR_HDR_LEN - len(payload)
        assert padding >= 0
        body = head + payload + b"\x00" * padding
        sector = body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        assert len(sector) == self.sector_size
        start = self.base_sector + self._persisted_sectors
        self.disk.write_sectors(start, sector, "wal", sequential=True,
                                torn_survive=False)
        self._persisted_sectors += 1
        self._next_seq += 1
        self._cur = bytearray()

    def _room(self) -> int:
        return self.payload_cap - len(self._cur)

    def _append_bytes(self, data: bytes) -> None:
        """把一段字节放进扇区缓冲，放不下就封盘开新扇区（不跨扇区拆片）。"""
        if len(data) > self.payload_cap:
            raise AssertionError(
                "单个分片 %d 超过扇区 payload 容量 %d"
                % (len(data), self.payload_cap))
        if self._room() < len(data):
            self._emit_sector()
        self._cur.extend(data)

    def append(self, rec: WalRecord, fsync: bool = False) -> int:
        body = struct.pack(">I", rec.txn_id) + rec.payload
        frame_no_crc = FRAME_MAGIC + struct.pack(
            ">BQI", rec.rtype, rec.lsn, len(body)) + body
        whole = frame_no_crc + struct.pack(
            ">I", zlib.crc32(frame_no_crc) & 0xFFFFFFFF)
        # 小帧整体放；大帧（FPI）切成等长分片，每片自带独立 CRC
        if len(whole) <= self.payload_cap:
            self._append_bytes(whole)
        else:
            idx = 0
            chunk_cap = self.payload_cap - FRAG_HDR_LEN - 4
            pos = 0
            total = len(body)
            while pos < total:
                chunk = body[pos:pos + chunk_cap]
                last = pos + len(chunk) >= total
                if idx == 0 and not last:
                    flag = FRAG_BEGIN
                elif last:
                    flag = FRAG_END
                else:
                    flag = FRAG_MORE
                head = FRAG_HEADER.pack(FRAME_MAGIC, flag, rec.lsn,
                                        idx, len(chunk))
                frag = head + chunk + struct.pack(
                    ">I", zlib.crc32(head + chunk) & 0xFFFFFFFF)
                self._append_bytes(frag)
                pos += len(chunk)
                idx += 1
        self.records_emitted += 1
        if fsync:
            self._emit_sector()
            self.disk.fsync("wal")
        self.max_lsn_seen = max(self.max_lsn_seen, rec.lsn)
        return rec.lsn

    def flush_all(self) -> None:
        if self._cur:
            self._emit_sector()
        self.disk.fsync("wal")

    # ------------------------------------------------------------------
    def read_all(self) -> Tuple[List[WalRecord], int]:
        """逐扇区独立校验扫描，返回 (完整记录, 损坏扇区数)。"""
        disk_sectors = len(self.disk.versions)
        wal_end = min(WAL_MAX_SECTORS,
                      max(disk_sectors - self.base_sector, 0))
        hwm = 0
        if wal_end > 0:
            region = self.disk.versions[self.base_sector:
                                        self.base_sector + wal_end]
            for sec in range(wal_end - 1, -1, -1):
                if region[sec] > 0:
                    hwm = sec + 1
                    break
        bad_sectors = 0
        expected_seq = 0
        # lsn -> 重组缓冲 [frag_idx] = chunk；以及收集到的普通帧
        frag_buf: dict = {}
        records: List[WalRecord] = []
        for sec in range(hwm):
            raw = self.disk.read_sectors(self.base_sector + sec, 1)
            if raw[:4] == b"\x00\x00\x00\x00":
                continue
            body, crc = raw[:-4], struct.unpack(">I", raw[-4:])[0]
            if zlib.crc32(body) & 0xFFFFFFFF != crc:
                bad_sectors += 1
                expected_seq += 1
                continue  # 整个扇区（含其 CRC 字段）损坏，只丢这一个
            magic, seq, payload_len, _h = SECTOR_HEADER.unpack(
                raw[:SECTOR_HDR_LEN])
            if magic != SECTOR_MAGIC or seq != expected_seq \
                    or payload_len > self.payload_cap:
                bad_sectors += 1
                expected_seq += 1
                continue
            expected_seq += 1
            payload = raw[SECTOR_HDR_LEN:SECTOR_HDR_LEN + payload_len]
            self._parse_payload(payload, records, frag_buf)
        # 帧级去重（同 LSN 保序）
        deduped, seen = [], set()
        for rec in records:
            if rec.lsn in seen:
                continue
            seen.add(rec.lsn)
            deduped.append(rec)
        return deduped, bad_sectors

    def _parse_payload(self, payload: bytes, records: List[WalRecord],
                       frag_buf: dict) -> None:
        off, n = 0, len(payload)
        while off + FRAME_HEADER.size <= n:
            if payload[off:off + 4] != FRAME_MAGIC:
                break
            kind = payload[off + 4]
            if kind in (FRAG_BEGIN, FRAG_MORE, FRAG_END):
                if off + FRAG_HDR_LEN + 4 > n:
                    break
                _, flag, lsn, idx, clen = FRAG_HEADER.unpack(
                    payload[off:off + FRAG_HDR_LEN])
                chunk_start = off + FRAG_HDR_LEN
                chunk = payload[chunk_start:chunk_start + clen]
                crc_at = chunk_start + clen
                if len(chunk) != clen or crc_at + 4 > n:
                    break
                head = payload[off:off + FRAG_HDR_LEN]
                stored_crc = struct.unpack(
                    ">I", payload[crc_at:crc_at + 4])[0]
                if zlib.crc32(head + chunk) & 0xFFFFFFFF != stored_crc:
                    break  # 本片损坏，停止本扇区解析
                entry = frag_buf.setdefault(lsn, {})
                entry[idx] = chunk
                off = crc_at + 4
                if flag == FRAG_END:
                    self._assemble_fpi(lsn, entry, records, frag_buf)
                continue
            # 普通帧
            if off + HEADER_LEN > n:
                break
            _, rtype, lsn, length = FRAME_HEADER.unpack(
                payload[off:off + HEADER_LEN])
            end = off + HEADER_LEN + length + 4
            if end > n:
                break
            fw = payload[off + HEADER_LEN:end]
            fbody, crc = fw[:-4], struct.unpack(">I", fw[-4:])[0]
            if zlib.crc32(payload[off:off + HEADER_LEN] + fbody) \
                    & 0xFFFFFFFF != crc:
                break
            txn_id = struct.unpack(">I", fbody[:4])[0]
            records.append(WalRecord(rtype, lsn, txn_id, fbody[4:]))
            off = end

    def _assemble_fpi(self, lsn: int, entry: dict,
                      records: List[WalRecord], frag_buf: dict) -> None:
        frag_buf.pop(lsn, None)
        idxs = sorted(entry)
        if idxs != list(range(len(idxs))):
            return  # 分片有缺口（某扇区损坏），整帧丢弃
        body = b"".join(entry[i] for i in idxs)
        txn_id = struct.unpack(">I", body[:4])[0]
        records.append(WalRecord(T_FPI, lsn, txn_id, body[4:]))

    def recycle(self, keep_from_lsn: int,
                records: List[WalRecord]) -> None:
        """检查点回收：只推进逻辑起点，物理日志字节保留。

        真实数据库从不在检查点清零日志（清零是大写且断电会抹光日志）；
        旧扇区留在盘上，恢复时靠检查点里的 redo_lsn 跳过。
        """
        self.recycled_lsn = keep_from_lsn

    recycled_lsn = 0

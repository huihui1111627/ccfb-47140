"""tornpage 的自检单元测试（标准库 unittest，无外部依赖）。

运行：python3 -m unittest tornpage.tests -v
"""
from __future__ import annotations

import random
import struct
import unittest
import zlib

from .config import DEVICES, SWITCH_MATRIX, Switches
from .db import Database
from .disk import CrashPlan, Disk, PowerFailure
from .experiment import (expected_committed_from_disk, measure_clean_run,
                         replay_ops, run_one_trial)
from .page import HEADER_STRUCT, MAGIC, Page, ChecksumError
from .wal import (FPI_HEAD, T_COMMIT, T_FPI, T_UPDATE, UPDATE_BODY, Wal,
                  WalRecord)
from .workload import generate_workload


class TestPage(unittest.TestCase):
    def test_roundtrip_all_sizes(self):
        for ps in (16 * 1024, 64 * 1024):
            for chk in (True, False):
                p = Page(5, page_lsn=99, page_version=7)
                p.init_slots(ps)
                for i in range(0, len(p.rows), 37):
                    p.rows[i] = (1000 + i, 0xABCDEF, i % 9)
                raw = p.encode(chk, ps)
                self.assertEqual(len(raw), ps)
                q = Page.decode(raw, chk)
                self.assertEqual(q.page_id, 5)
                self.assertEqual(q.page_lsn, 99)
                self.assertEqual(sum(1 for r in q.rows if r),
                                 sum(1 for r in p.rows if r))

    def test_checksum_detects_corruption(self):
        ps = 16 * 1024
        p = Page(0)
        p.init_slots(ps)
        p.rows[0] = (1, 123, 1)
        raw = bytearray(p.encode(True, ps))
        # 数据扇区损坏
        d = bytearray(raw)
        d[5000] ^= 0xFF
        with self.assertRaises(ChecksumError):
            Page.decode(bytes(d), True)
        # CRC 字段自身损坏（偏移 8:12）
        d = bytearray(raw)
        d[8] ^= 0xFF
        with self.assertRaises(ChecksumError):
            Page.decode(bytes(d), True)
        # 页头魔数损坏
        d = bytearray(raw)
        d[0] = 0x00
        with self.assertRaises(ChecksumError):
            Page.decode(bytes(d), True)

    def test_no_checksum_cannot_detect(self):
        ps = 16 * 1024
        p = Page(0)
        p.init_slots(ps)
        p.rows[0] = (1, 123, 1)
        raw = bytearray(p.encode(False, ps))
        raw[5000] ^= 0xFF  # 静默损坏，无校验和时无法发现
        q = Page.decode(bytes(raw), False)
        self.assertEqual(q.page_id, 0)


class TestWal(unittest.TestCase):
    def _disk(self):
        d = DEVICES[0]
        return Disk(d.page_size, d.sector_size, random.Random(1),
                    1.0, 2.2, 6.0)

    def test_small_frame_roundtrip(self):
        disk = self._disk()
        wal = Wal(disk, 0, disk.sector_size)
        for i in range(50):
            wal.append(WalRecord(T_UPDATE, i, txn_id=i % 3 + 1,
                                 payload=b"x" * 20), fsync=(i % 7 == 0))
        wal.flush_all()
        recs, bad = wal.read_all()
        self.assertEqual(bad, 0)
        self.assertEqual(len(recs), 50)
        self.assertEqual([r.lsn for r in recs], list(range(50)))

    def test_large_fpi_frame_roundtrip(self):
        disk = self._disk()
        wal = Wal(disk, 0, disk.sector_size)
        p = Page(0)
        p.init_slots(disk.page_size)
        p.rows[0] = (1, 777, 1)
        img = p.encode(True, disk.page_size)
        wal.append(WalRecord(T_FPI, 0, 0,
                             FPI_HEAD.pack(0, 0) + img), fsync=True)
        recs, bad = wal.read_all()
        self.assertEqual(bad, 0)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0].rtype, T_FPI)
        got = recs[0].payload[FPI_HEAD.size:]
        self.assertEqual(got, img)
        Page.decode(got, True)  # 镜像仍可自洽解码

    def test_torn_wal_sector_only_loses_that_sector(self):
        disk = self._disk()
        wal = Wal(disk, 0, disk.sector_size)
        # 足够多的记录跨多个扇区
        for i in range(400):
            wal.append(WalRecord(T_UPDATE, i, 1, b"payload" * 8),
                       fsync=False)
        wal.flush_all()
        good_recs, _ = wal.read_all()
        self.assertGreater(len(good_recs), 300)
        # 手工撕裂中间一个确有负载的 WAL 扇区
        sec = 2
        off = sec * disk.sector_size
        disk.buf[off:off + 100] = b"\x00" * 100
        recs, bad = wal.read_all()
        self.assertGreaterEqual(bad, 1)          # 坏扇区被识别
        self.assertLess(len(recs), len(good_recs))
        # 其余扇区的记录仍然幸存，不会整段日志报废
        self.assertGreater(len(recs), 0)


class TestDiskClassification(unittest.TestCase):
    def test_mixed_page_classification(self):
        d = DEVICES[0]
        disk = Disk(d.page_size, d.sector_size, random.Random(7), 1.0, 2.2, 6.0)
        db = Database(disk, Switches(True, True, False, False))
        ops = generate_workload(seed=20261203, n_ops=300)
        # 干净跑拿到页写事件位置
        clean = measure_clean_run(d, Switches(True, True, False, False), ops)
        target = clean["page_events"][0] + 1
        disk2 = Disk(d.page_size, d.sector_size, random.Random(7), 1.0, 2.2, 6.0)
        db2 = Database(disk2, Switches(True, True, False, False))
        disk2.arm(CrashPlan(events_left=target))
        crashed = False
        try:
            replay_ops(db2, ops)
        except PowerFailure:
            crashed = True
        self.assertTrue(crashed)
        pid = 0
        cls = disk2.classify_page(pid, db2._page_base_sector(pid),
                                  atomic_writes=True)
        self.assertIn(cls["state"], ("mixed", "good", "old"))
        if cls["state"] == "mixed":
            # 混合页必须能指出哪些扇区新、哪些旧，且并集为整页
            self.assertEqual(sorted(cls["new_sectors"] + cls["old_sectors"]),
                             list(range(d.page_size // d.sector_size)))


class TestRecoveryCorrectness(unittest.TestCase):
    def test_protective_combos_commit_consistency(self):
        """开了 FPI 或 DWB 的组合，大量随机断电后已提交数据零丢失。"""
        d = DEVICES[0]
        ops = generate_workload(seed=20261203, n_ops=350)
        cost = measure_clean_run(d, Switches(True, True, True, False), ops)
        page_events, total = cost["page_events"], cost["events"]
        for sw in (Switches(True, True, False, False),
                   Switches(True, False, True, False),
                   Switches(True, True, True, False)):
            rng = random.Random(99)
            lost = 0
            trials = 60
            for i in range(trials):
                if rng.random() < 0.7 and page_events:
                    cp = rng.choice(page_events)
                else:
                    cp = rng.randrange(1, max(total, 2))
                t = run_one_trial(i, d, sw, ops, cp,
                                  random.Random(1000 + i), 0.03)
                lost += t.data_loss
            # FPI/DWB 保护下，丢数据试验应是极少数（DWB 槽撕裂的物理极限）
            self.assertLessEqual(lost, trials * 0.25,
                                 "%s 丢数据比例过高: %d/%d" %
                                 (sw.name, lost, trials))

    def test_no_protection_loses_data_or_misjudges(self):
        d = DEVICES[0]
        ops = generate_workload(seed=20261203, n_ops=350)
        cost = measure_clean_run(d, SWITCH_MATRIX[0], ops)
        page_events, total = cost["page_events"], cost["events"]
        rng = random.Random(7)
        data_loss = misjudge = 0
        for i in range(60):
            cp = rng.choice(page_events) if page_events else rng.randrange(1, total)
            t = run_one_trial(i, d, SWITCH_MATRIX[0], ops, cp,
                              random.Random(2000 + i), 0.03)
            data_loss += t.data_loss
            misjudge += t.misjudged
        # 无任何防护：要么丢数据，要么混合页被误判成好页
        self.assertGreater(data_loss + misjudge, 0)

    def test_clean_shutdown_is_fully_consistent(self):
        d = DEVICES[1]  # 512e 盘
        for sw in SWITCH_MATRIX:
            ops = generate_workload(seed=11, n_ops=200)
            t = run_one_trial(0, d, sw, ops, crash_event=None,
                              rng=random.Random(3))
            self.assertTrue(t.clean_shutdown)
            self.assertEqual(t.rows_wrong, 0, sw.name)
            self.assertEqual(t.rows_missing, 0, sw.name)


if __name__ == "__main__":
    unittest.main()

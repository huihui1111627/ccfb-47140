"""命令行入口。

用法：
  python3 -m tornpage demo     # 单次断电的详细演示（扇区新旧 + 恢复步骤）
  python3 -m tornpage smoke    # 小规模快速自检
  python3 -m tornpage sweep    # 完整扫描（默认每组合 600 次断电 × 3 种盘）
  python3 -m tornpage sweep --trials 2000
"""
from __future__ import annotations

import argparse
import random
import sys
import time

from .config import DEVICES, SWITCH_MATRIX, Device, Switches
from .experiment import measure_clean_run, run_one_trial, run_sweep
from .report import STATE_TEXT, console_report, html_report
from .workload import generate_workload


def _print_trial_detail(device: Device, sw: Switches, trial, spp: int) -> None:
    print("=" * 90)
    print("设备：%s | 组合：%s（%s）| 断电点 #%d"
          % (device.name, sw.name, sw.label, trial.crash_event))
    print("-" * 90)
    print("断电瞬间逐页判定（上帝视角）：")
    for c in trial.classification:
        line = "  页 %-3d %s" % (c["page_id"], STATE_TEXT[c["state"]])
        if c["state"] == "mixed":
            line += "  新扇区=%s 旧扇区=%s" % (c["new_sectors"],
                                                c["old_sectors"])
        if c.get("lost_sectors"):
            line += "  丢写扇区=%s" % c["lost_sectors"]
        print(line)
    print("-" * 90)
    print("恢复步骤：")
    for step in trial.steps:
        print("  ·", step)
    print("-" * 90)
    print("逐行核对：期望 %d 行，正确 %d，错误 %d，丢失 %d，多余 %d；"
          "误判坏页 %d 个"
          % (trial.rows_expected, trial.rows_correct, trial.rows_wrong,
             trial.rows_missing, trial.rows_extra, trial.misjudged))


def _find_mixed_trial(device, sw, ops):
    """在不同断电点上尝试，挑一个产生新旧混合页的试验用于演示。"""
    total = measure_clean_run(device, sw, ops)["events"]
    for frac in (0.35, 0.5, 0.65, 0.8, 0.25, 0.45, 0.75, 0.9):
        rng = random.Random(int(frac * 1000) + 3)
        trial = run_one_trial(0, device, sw, ops,
                              crash_event=max(int(total * frac), 1), rng=rng)
        if trial.pages_mixed or trial.pages_lost:
            return trial
    return trial


def cmd_demo(args) -> None:
    device = DEVICES[0]
    ops = generate_workload(seed=42, n_ops=400)
    # 挑两个有代表性的组合各演示一次：无防护 vs 经典 FPI
    for sw in (Switches(False, False, False, False),
               Switches(True, True, False, False),
               Switches(True, False, True, False)):
        trial = _find_mixed_trial(device, sw, ops)
        _print_trial_detail(device, sw, trial, device.page_size //
                            device.sector_size)


def cmd_smoke(args) -> None:
    device = DEVICES[0]
    ops = generate_workload(seed=1, n_ops=180)
    for sw in SWITCH_MATRIX:
        rng = random.Random(11)
        trial = run_one_trial(0, device, sw, ops, crash_event=40, rng=rng)
        status = "OK" if trial.rows_wrong == 0 and \
            trial.rows_missing == 0 else "DATALOSS"
        print("%-28s 混合页=%-2d 丢写=%-2d 误判=%-2d FPI=%-2d DWB=%-2d "
              "不可修=%-2d 行(对/错/丢)=%d/%d/%d [%s]"
              % (sw.name, trial.pages_mixed, trial.pages_lost,
                 trial.misjudged, trial.fpi_restored, trial.dwb_restored,
                 trial.unrepairable, trial.rows_correct, trial.rows_wrong,
                 trial.rows_missing, status))


def cmd_sweep(args) -> None:
    t0 = time.time()
    ops = generate_workload(seed=20261203, n_ops=args.ops)
    all_results = []
    for device in DEVICES:
        stats, baseline = run_sweep(device, SWITCH_MATRIX, ops,
                                    trials_per_combo=args.trials)
        all_results.append((device, stats, baseline))
        print(console_report(device, stats, baseline))
        print()
    out = args.out
    html_report(DEVICES, all_results, len(ops), args.trials, out)
    print("HTML 报告已写入：%s" % out)
    print("总耗时 %.1f 秒" % (time.time() - t0))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="tornpage")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo")
    sub.add_parser("smoke")
    p_sweep = sub.add_parser("sweep")
    p_sweep.add_argument("--trials", type=int, default=600)
    p_sweep.add_argument("--ops", type=int, default=500)
    p_sweep.add_argument("--out", default="tornpage_report.html")
    args = parser.parse_args(argv)
    {"demo": cmd_demo, "smoke": cmd_smoke,
     "sweep": cmd_sweep}[args.cmd](args)
    return 0


if __name__ == "__main__":
    sys.exit(main())

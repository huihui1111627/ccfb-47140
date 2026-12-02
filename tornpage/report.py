"""结果报告：控制台汇总表 + 自包含单文件 HTML（内联 SVG）。"""
from __future__ import annotations

import html
from typing import List, Tuple

from .config import Device, Switches
from .experiment import ComboStats

STATE_COLORS = {
    "good": "#2e7d32",      # 新且完整：绿
    "old": "#9e9e9e",       # 全旧：灰
    "mixed": "#ef6c00",     # 新旧混合：橙
    "lost": "#c62828",      # 丢写：红
    "unwritten": "#cfd8dc",
}
STATE_TEXT = {"good": "完整新页", "old": "整页旧版", "mixed": "新旧混合",
              "lost": "丢写回退", "unwritten": "未写过"}


def _pct(n: int, d: int) -> str:
    return "%.2f%%" % (100.0 * n / d) if d else "0.00%"


def console_report(device: Device, stats_list: List[ComboStats],
                   baseline: dict) -> str:
    lines = []
    lines.append("=" * 118)
    lines.append("设备：%s   页 %d 字节 / 扇区 %d 字节 / 每 %d 扇区一页"
                 % (device.name, device.page_size, device.sector_size,
                    device.page_size // device.sector_size))
    lines.append("=" * 118)
    header = ("%-26s %6s %6s %6s %6s %7s %7s %7s %7s %7s %9s %9s" % (
        "开关组合", "试验", "混合页", "丢写页", "误判", "FPI修复",
        "DWB修复", "不可修", "修复成功", "丢数据", "写放大", "吞吐降"))
    lines.append(header)
    lines.append("-" * 118)
    for s in stats_list:
        amp = s.cost["bytes_data"] + s.cost["bytes_wal"] + s.cost["bytes_dwb"]
        base_total = baseline["bytes_data"] + baseline["bytes_wal"]
        wa = amp / base_total if base_total else 1.0
        # 吞吐下降 = 写时间相对基线的增幅（防护越重，写时间越长，正值）
        tput = ((s.cost["time_units"] - baseline["time_units"])
                / baseline["time_units"]) \
            if baseline["time_units"] else 0.0
        # 负值表示原子写等路径写事件更少、耗时低于基线，即吞吐提升
        tput_pct = tput * 100
        tput_str = ("提升%.1f%%" % -tput_pct) if tput_pct < 0 \
            else ("%.1f%%" % tput_pct)
        lines.append("%-26s %6d %6d %6d %6d %7d %7d %7d %7d %7d %8.2fx %8s" % (
            s.sw.name, s.trials, s.pages_mixed, s.pages_lost, s.misjudged,
            s.fpi_restored, s.dwb_restored, s.unrepairable,
            s.repair_success, s.data_loss_trials, wa, tput_str))
    lines.append("-" * 118)
    for s in stats_list:
        wal_grow = (s.cost["bytes_wal"] / baseline["bytes_wal"]
                    if baseline["bytes_wal"] else 1.0)
        lines.append("  %-24s WAL %8d 字节 (%.2fx)  数据区 %8d  DWB %8d  "
                     "fsync %4d 次  写时间 %8.0f" % (
                         s.sw.name, s.cost["bytes_wal"], wal_grow,
                         s.cost["bytes_data"], s.cost["bytes_dwb"],
                         s.cost["fsyncs"], s.cost["time_units"]))
        if s.sw.note:
            lines.append("    └ %s" % s.sw.note)
    return "\n".join(lines)


# ----------------------------------------------------------------------
# HTML 报告
# ----------------------------------------------------------------------
def _bar_chart(title: str, rows: List[Tuple[str, float, str]],
                unit: str = "", max_value: float = None) -> str:
    width = 560
    bar_h = 22
    gap = 10
    m = max_value or max((v for _, v, _ in rows), default=1) or 1
    parts = ['<div class="chart"><h4>%s</h4><svg width="%d" height="%d">'
             % (html.escape(title), width + 260, len(rows) * (bar_h + gap) + 10)]
    for i, (label, value, color) in enumerate(rows):
        y = i * (bar_h + gap) + 5
        w = width * value / m
        parts.append('<text x="0" y="%d" class="axis">%s</text>'
                     % (y + 15, html.escape(label[:30])))
        parts.append('<rect x="170" y="%d" width="%.1f" height="%d" fill="%s" rx="3"/>'
                     % (y, w, bar_h, color))
        parts.append('<text x="%.1f" y="%d" class="val">%.2f%s</text>'
                     % (178 + w, y + 15, value, unit))
    parts.append("</svg></div>")
    return "".join(parts)


def _sector_grid(classification: List[dict], spp: int) -> str:
    if not classification:
        return "<p>无页参与断电。</p>"
    cell = 26
    parts = ['<div class="grid-wrap">']
    for c in classification[:24]:
        parts.append('<div class="page-row"><span class="pid">页 %d</span>'
                     % c["page_id"])
        for i in range(spp):
            if i in c.get("lost_sectors", []):
                fill, mark = STATE_COLORS["lost"], "丢"
            elif i in c["new_sectors"]:
                fill, mark = STATE_COLORS["good"], "新"
            else:
                fill, mark = STATE_COLORS["old"], "旧"
            parts.append(
                '<span class="sector" style="background:%s" title="扇区%d">%s</span>'
                % (fill, i, mark))
        parts.append('<span class="state-tag" style="color:%s">%s</span>'
                     % (STATE_COLORS[c["state"]], STATE_TEXT[c["state"]]))
        if c["state"] == "mixed":
            parts.append('<span class="note">新扇区下标: %s</span>'
                         % html.escape(str(c["new_sectors"])))
        parts.append("</div>")
    parts.append("</div>")
    return "".join(parts)


def _combo_card(device: Device, s: ComboStats, baseline: dict) -> str:
    total = baseline["bytes_data"] + baseline["bytes_wal"]
    amp = (s.cost["bytes_data"] + s.cost["bytes_wal"] +
           s.cost["bytes_dwb"]) / total
    wal_grow = s.cost["bytes_wal"] / max(baseline["bytes_wal"], 1)
    tput_drop = ((s.cost["time_units"] - baseline["time_units"])
                 / baseline["time_units"]) * 100
    sample_html = ""
    for t in s.sample_trials[:2]:
        sample_html += (
            '<div class="trial"><b>试验 #%d</b>（断电点 #%d）'
            '<div class="steps">%s</div>%s</div>' % (
                t.trial, t.crash_event,
                "<br>".join("· " + html.escape(x) for x in t.steps[:8]),
                _sector_grid(t.classification,
                             device.page_size // device.sector_size)))
    metrics = [
        ("发生断电", "%d 次" % s.crashes),
        ("新旧混合页", "%d" % s.pages_mixed),
        ("丢写页", "%d" % s.pages_lost),
        ("误判为好页", "%d" % s.misjudged),
        ("FPI 修复", "%d" % s.fpi_restored),
        ("DWB 修复", "%d" % s.dwb_restored),
        ("不可修复页", "%d" % s.unrepairable),
        ("恢复成功试验", "%d / %d" % (s.repair_success, s.crashes)),
        ("丢数据试验", "%d" % s.data_loss_trials),
        ("行核对 正确/错/丢", "%d / %d / %d" % (
            s.rows_correct, s.rows_wrong, s.rows_missing)),
        ("写放大", "%.2fx" % amp),
        ("WAL 膨胀", "%.2fx" % wal_grow),
        ("吞吐下降", "%.1f%%" % tput_drop),
    ]
    chips = "".join('<div class="metric"><span>%s</span><b>%s</b></div>'
                    % (html.escape(k), html.escape(v)) for k, v in metrics)
    note = ('<p class="warn">%s</p>' % html.escape(s.sw.note)
            if s.sw.note else "")
    return """
    <div class="card">
      <h3>%s <small>%s</small></h3>
      %s
      <div class="metrics">%s</div>
      <h4>恢复过程与扇区新旧样本</h4>
      %s
    </div>""" % (html.escape(s.sw.label), html.escape(s.sw.name),
                 note, chips, sample_html or "<p>本批试验未采样到异常页。</p>")


def html_report(devices: List[Device],
                all_results: List[Tuple[Device, List[ComboStats], dict]],
                ops_count: int, trials: int,
                out_path: str) -> None:
    style = """
    body{font-family:-apple-system,'PingFang SC','Segoe UI',sans-serif;margin:0;
      background:#f5f6f8;color:#1f2933;}
    .wrap{max-width:1180px;margin:0 auto;padding:28px;}
    h1{font-size:26px;} h2{margin-top:36px;border-left:5px solid #1565c0;
      padding-left:10px;} h3{margin:0 0 8px;} h4{margin:16px 0 8px;}
    .card{background:#fff;border-radius:10px;padding:20px;margin:16px 0;
      box-shadow:0 1px 4px rgba(0,0,0,.08);}
    .metrics{display:flex;flex-wrap:wrap;gap:10px;}
    .metric{background:#eef3fb;border-radius:8px;padding:8px 12px;min-width:130px;}
    .metric span{display:block;font-size:12px;color:#5b6b7c;}
    .metric b{font-size:16px;}
    .chart{background:#fff;border-radius:10px;padding:14px;margin:12px 0;}
    .axis{font-size:12px;fill:#334;} .val{font-size:12px;fill:#111;}
    .grid-wrap{margin:8px 0;}
    .page-row{display:flex;align-items:center;gap:4px;margin:4px 0;flex-wrap:wrap;}
    .pid{width:56px;font-size:12px;color:#555;}
    .sector{display:inline-flex;align-items:center;justify-content:center;
      width:26px;height:26px;border-radius:4px;color:#fff;font-size:11px;}
    .state-tag{margin-left:10px;font-weight:600;font-size:13px;}
    .note{font-size:12px;color:#8a5a00;}
    .steps{font-size:12px;color:#445;background:#fafafa;border-radius:6px;
      padding:8px;margin:6px 0;}
    .trial{border-top:1px dashed #ccd;padding-top:8px;margin-top:8px;}
    .warn{color:#b26a00;background:#fff6e0;padding:6px 10px;border-radius:6px;
      font-size:13px;}
    table{border-collapse:collapse;width:100%;background:#fff;font-size:13px;}
    th,td{border:1px solid #dde2e8;padding:7px 9px;text-align:right;}
    th:first-child,td:first-child{text-align:left;}
    th{background:#1565c0;color:#fff;}
    .legend span{display:inline-block;margin-right:14px;font-size:13px;}
    .legend i{display:inline-block;width:14px;height:14px;border-radius:3px;
      margin-right:5px;vertical-align:middle;}
    code{background:#eef;padding:1px 5px;border-radius:4px;}
    """
    parts = ["<html><head><meta charset='utf-8'><title>数据库半截页防护仿真报告</title>",
             "<style>", style, "</style></head><body><div class='wrap'>"]
    parts.append("<h1>数据库半截页（torn page）防护手段仿真报告</h1>")
    parts.append(
        "<p>负载操作 %d 个（热点更新 + 批量写入混合），每种开关组合随机断电 "
        "%d 次；断电时正在写的页按扇区随机落下一部分，并以 2%% 概率注入"
        "“盘报成功实际没落”的丢写。恢复后与盘上 WAL 重放出的已提交数据逐行核对。</p>"
        % (ops_count, trials))
    parts.append(
        '<div class="legend"><span><i style="background:%s"></i>完整新页</span>'
        '<span><i style="background:%s"></i>整页旧版</span>'
        '<span><i style="background:%s"></i>新旧混合</span>'
        '<span><i style="background:%s"></i>丢写回退</span></div>'
        % (STATE_COLORS["good"], STATE_COLORS["old"],
           STATE_COLORS["mixed"], STATE_COLORS["lost"]))

    # 跨设备汇总表
    parts.append("<h2>一、跨设备汇总</h2>")
    parts.append("<table><tr><th>设备</th><th>组合</th><th>混合页</th>"
                 "<th>丢写</th><th>误判</th><th>FPI修复</th><th>DWB修复</th>"
                 "<th>不可修</th><th>丢数据试验</th><th>写放大</th>"
                 "<th>WAL膨胀</th><th>吞吐降</th></tr>")
    for device, stats_list, baseline in all_results:
        for s in stats_list:
            total = baseline["bytes_data"] + baseline["bytes_wal"]
            amp = (s.cost["bytes_data"] + s.cost["bytes_wal"] +
                   s.cost["bytes_dwb"]) / total
            wal_grow = s.cost["bytes_wal"] / max(baseline["bytes_wal"], 1)
            tput = ((s.cost["time_units"] - baseline["time_units"]) /
                    baseline["time_units"]) * 100
            parts.append(
                "<tr><td>%s</td><td>%s</td><td>%d</td><td>%d</td>"
                "<td>%d</td><td>%d</td><td>%d</td><td>%d</td><td>%d</td>"
                '<td>%.2fx</td><td>%.2fx</td><td>%.1f%%</td></tr>' % (
                    html.escape(device.name), html.escape(s.sw.name),
                    s.pages_mixed, s.pages_lost, s.misjudged,
                    s.fpi_restored, s.dwb_restored, s.unrepairable,
                    s.data_loss_trials, amp, wal_grow, tput))
    parts.append("</table>")

    # 每设备图表 + 卡片
    for device, stats_list, baseline in all_results:
        parts.append("<h2>设备：%s（%d 字节/页，%d 字节/扇区，%d 扇区/页）</h2>"
                     % (html.escape(device.name), device.page_size,
                        device.sector_size,
                        device.page_size // device.sector_size))
        wa_rows, tput_rows, fail_rows = [], [], []
        for s in stats_list:
            total = baseline["bytes_data"] + baseline["bytes_wal"]
            amp = (s.cost["bytes_data"] + s.cost["bytes_wal"] +
                   s.cost["bytes_dwb"]) / total
            tput = ((s.cost["time_units"] - baseline["time_units"]) /
                    baseline["time_units"]) * 100
            color = "#c62828" if s.data_loss_trials else "#1565c0"
            wa_rows.append((s.sw.label, amp, color))
            tput_rows.append((s.sw.label, max(tput, 0.01), color))
            fail_rows.append((s.sw.label, s.data_loss_trials, color))
        parts.append(_bar_chart("写放大（含 WAL/DWB 的总写入 / 基线总写入）",
                                wa_rows, "x"))
        parts.append(_bar_chart("吞吐下降（写时间代价模型，%）", tput_rows))
        parts.append(_bar_chart("发生数据丢失的断电试验次数", fail_rows))
        for s in stats_list:
            parts.append(_combo_card(device, s, baseline))
    parts.append("</div></body></html>")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("".join(parts))

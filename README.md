# tornpage —— 数据库半截页（torn page）存储 / WAL 日志 / 断电恢复仿真

纯 Python 标准库实现，无外部依赖。模拟 16KB（或 64KB）数据库页落在 4KB / 512B
扇区的盘上，在**任意一次写事件**中断电，断电瞬间正在写的页按扇区随机落下
一部分（新旧混合的半截页），并可注入“盘报写成功其实没落盘”的丢写，
然后走完整的 ARIES-lite 故障恢复，逐行核对已提交数据。

## 背景：为什么会有半截页

数据库一页是 16KB，而磁盘一次只保证 **一个扇区**（4KB 或 512B）原子写。
断电时一个页可能只写了一部分扇区：前半截是新版本、后半截还是旧版本。
机房那两台机器分别对应两种损坏：

- 一台：页 CRC 校验不过 → 页直接读不出来；
- 另一台：页前半截新、后半截旧（torn page），若没有校验和会被当成好页，
  查出逻辑错误。

## 四个防护开关（`tornpage/config.py`）

| 开关 | 含义 | 对应真实机制 |
|------|------|--------------|
| `checksum` | 页头 crc32，能发现混合页/丢写/CRC 自身损坏 | PostgreSQL/InnoDB 页校验 |
| `fpi` | 检查点后页首次变脏，整页写入 WAL，恢复时做基线 | PostgreSQL `full_page_writes` |
| `dwb` | 页先整页写双写缓冲并 fsync，再写主区 | MySQL InnoDB doublewrite buffer |
| `atomic` | 整页一次原子落盘，不产生混合页 | NVMe atomic-write / CoW 文件系统 |

实验矩阵共 9 种组合，从“什么都不开”到全开，含几组故意缺校验和的组合，
用来演示 FPI/DWB 在没有校验和时为何会失效或半失效。

## 运行

```bash
python3 -m tornpage demo     # 单次断电的详细演示：扇区新旧 + 恢复步骤
python3 -m tornpage smoke    # 9 种组合快速自检
python3 -m unittest tornpage.tests -v   # 单元测试
python3 -m tornpage sweep --trials 1000 --ops 500 \
        --out tornpage_report.html      # 完整扫描，生成单文件 HTML 报告
```

三种盘（`config.py: DEVICES`）：

1. 传统 SATA SSD：16KB 页 / 4KB 扇区（4 扇区一页）
2. 512e 磁盘：16KB 页 / 512B 扇区（32 扇区一页，撕裂概率高得多）
3. 大页盘：64KB 页 / 4KB 扇区（16 扇区一页，FPI/DWB 写放大更高）

## 模块

- `page.py`：定长槽位页格式、页校验和（CRC 在页头，随页头扇区一起损坏也能识别）
- `disk.py`：扇区原子块设备。按扇区落盘、随机断电、丢写注入、fsync 水位、
  上帝视角的逐页分类（good / old / mixed 并指出新扇区 / lost / unwritten）
- `wal.py`：扇区分组 + 大帧分片 WAL。每个扇区独立 CRC，单扇区撕裂只丢
  该扇区的帧，不连累整段日志；FPI 全页镜像自动分片/重组
- `db.py`：缓冲池（带淘汰刷盘）、steal/no-force 写路径、WAL-before-page、
  DWB/FPI、分析→redo→undo 恢复
- `workload.py`：热点页频繁更新 + 大批量顺序写入 + 多事务并发（含未提交/回滚）
- `experiment.py`：上万次随机断电试验，独立重放盘上 WAL 做逐行核对
- `report.py`：控制台汇总表 + 自包含 HTML（扇区新旧图、恢复步骤、代价对比）

## 关键设计与仿真结论

- **WAL-before-page 是正确性前提**：页落盘前其日志必须先 fsync，否则崩溃后
  无法 undo 未提交事务。`flush_page` 里强制先 `wal.flush_all()`。
- **fsync 过的数据不参与丢写回退**：真实盘对 fsync 成功的扇区负持久化责任，
  lost write 只发生在“报成功但尚未 fsync”的写上（`disk.py` 按区维护 fsync 水位）。
- **只开校验和**：能发现坏页（含 CRC 字段自身损坏），但没有基线就修不了。
- **FPI**：从日志全页镜像重建基线再 redo，实验中已提交数据可做到零丢失，
  代价是 WAL 膨胀（512e 盘上接近 1.7~2x）。
- **DWB**：从双写缓冲拷贝恢复，对丢写（陈旧好页）特别有效；单副本 DWB 槽
  自身在断电撕裂时会失效，这是它相对 FPI 保护略弱的物理原因。
- **无校验和**：混合页识别不出来 → FPI 不触发、DWB 只能救陈旧页，统计里
  表现为大量“误判为好页”。
- **原子写**：从根上消除混合页（mixed 计数为 0），且写事件更少、吞吐略升，
  但对“盘静默丢写”无效，仍需校验和兜底。
- 扇区越小（512B），一页跨越的扇区越多，半截页概率和 FPI/DWB 写放大都越高。

## 代价模型

`config.py: Device` 用相对写时间单位建模：顺序/随机写每扇区成本 + 每次 fsync
成本。报告给出每种组合相对基线的**总写放大**（数据+WAL+DWB）、**WAL 膨胀倍数**
和**吞吐变化**。这是相对量级模型，用于横向对比开关代价，不是绝对性能基准。

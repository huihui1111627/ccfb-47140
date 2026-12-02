"""tornpage —— 数据库页存储 / WAL 日志 / 断电恢复仿真。

只使用 Python 标准库。模块划分：

- config:   开关组合、设备（页大小/扇区大小）定义
- page:     页格式、校验和
- disk:     按扇区原子落盘的块设备，可在任意一次写事件中断电
- wal:      预写日志（帧结构、FPI 全页镜像、崩溃后尾部扫描）
- db:       缓冲池、写路径、ARIES-lite 故障恢复
- workload: 热点更新 / 大批量写负载
- experiment: 上万次随机断电试验与逐行核对
- report:   控制台汇总 + 单文件 HTML 报告
"""

__version__ = "1.0.0"

# tplink-smbcloud

[![CI](https://github.com/sqkkyzx/tplink-smbcloud/actions/workflows/ci.yml/badge.svg)](https://github.com/sqkkyzx/tplink-smbcloud/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/tplink-smbcloud)](https://pypi.org/project/tplink-smbcloud/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](https://github.com/sqkkyzx/tplink-smbcloud/blob/main/LICENSE)

用 Python 管理 TP-Link 商云。可以跨项目查离线设备和告警，读取交换机端口功耗、速率、VLAN 和链路聚合配置，设置端口启停、PoE、限速和备注，修改设备名称，或对指定端口执行 PoE 重新上电。提供同步 `httpx` SDK 和 JSON 命令行工具。

Unofficial Python client for TP-Link 商云 in mainland China. **Agents start with [AGENTS.md](https://github.com/sqkkyzx/tplink-smbcloud/blob/main/AGENTS.md)** for command selection, output, exit codes and safe write handling.

适用于[国内商云控制台](https://smbcloud.tp-link.com.cn/login.html)的账号密码登录，无需开放平台密钥。使用非公开网页接口，可能随网站、机型或固件改变。当前范围不含 Omada、Kasa、Tapo 和路由器 PoE。

## 安装和离线试用

使用 Python 3.10+，从 [PyPI](https://pypi.org/project/tplink-smbcloud/) 安装。

```sh
python -m pip install -U tplink-smbcloud
tplink-smbcloud demo
tplink-smbcloud repower --project-id demo-project --device-id demo-switch --port 3
```

后两条命令都不联网，无需账号。最后一条只检查参数，输出如下。

```json
{"ok": true, "command": "repower", "data": {"project_id": "demo-project", "device_id": "demo-switch", "ports": [3], "execute": false}}
```

## 只用设备 ID 查在线状态

通过密钥管理器或运行环境注入 `TPLINK_USERNAME` 和 `TPLINK_PASSWORD`。需要区分同名账号时，另设 `TPLINK_ACCOUNT_TYPE` 为 `0`（主账号）或 `1`（子账号）。客户端不会自动加载 `.env`。不要把密码写进命令行、脚本、日志或对话。

```python
import os
from tplink_smbcloud import SMBCloud

with SMBCloud.from_env() as cloud:
    device = cloud.device(os.environ["DEVICE_ID"])
    print(device.online, device.device_status)
```

`DEVICE_ID` 对应商云的 `deviceIndex`（已有的 `tplink_device_id`）。用字符串保留原值。调用 `cloud.device(...)` 会取一次新快照，读取 `.online` 或调用 `.is_online()` 只看该快照。

| 商云状态码 | Python | JSON | 含义 |
| --- | --- | --- | --- |
| 1 | `True` | `true` | 在线 |
| 0 | `False` | `false` | 离线 |
| 其他整数 | `None` | `null` | 过渡或未知状态，保留原始码 |

## 找到交换机和端口

已知 ID 时可跳过清单查询。下表中的 `PROJECT_ID`、`DEVICE_ID` 是调用方选定的值。

| 任务 | 命令 |
| --- | --- |
| 列出企业 | `tplink-smbcloud enterprises` |
| 列出项目 | `tplink-smbcloud projects` |
| 列出项目设备 | `tplink-smbcloud devices --project-id "$PROJECT_ID"` |
| 查一台设备 | `tplink-smbcloud status --device-id "$DEVICE_ID"` |
| 查全部端口 | `tplink-smbcloud ports --project-id "$PROJECT_ID" --device-id "$DEVICE_ID"` |
| 查一个端口 | `tplink-smbcloud ports --project-id "$PROJECT_ID" --device-id "$DEVICE_ID" --port 12` |

`projects` 和 `devices` 都接受 `--enterprise-id`。SDK 会自动翻页。每次 CLI 调用独立登录，连续查询建议复用同一个 Python 客户端。

```python
import os
from tplink_smbcloud import SMBCloud, plan_repower

project_id = os.environ["PROJECT_ID"]
device_id = os.environ["DEVICE_ID"]

with SMBCloud.from_env() as cloud:
    switch = cloud.switch(project_id, device_id)
    port = switch.get_poe_status(12)
    print(port.poe_state, port.power_w, port.link)

print(plan_repower(project_id, device_id, [12, 13]))  # 离线预览
```

`poe_state` 可为 `on`、`off`、`unsupported`、`unknown`。它表示供电配置，`link` 表示网络链路。功耗 `power_w` 以瓦为单位，`null` 表示缺少读数。即使 PoE 已开启，端口也可能没有负载。

## 常用查询

以下命令均为只读。完整参数和返回字段见 [API 参考](https://github.com/sqkkyzx/tplink-smbcloud/blob/main/docs/api.md)。

```sh
tplink-smbcloud find --offline
tplink-smbcloud find --project-id "$PROJECT_ID" --name "交换机"
tplink-smbcloud alarms --enterprise-id "$ENTERPRISE_ID" --unread --limit 10
tplink-smbcloud ports --project-id "$PROJECT_ID" --device-id "$DEVICE_ID" --port 12 --detailed
tplink-smbcloud port-history --project-id "$PROJECT_ID" --device-id "$DEVICE_ID" --port 12 --mode day
tplink-smbcloud poe-summary --project-id "$PROJECT_ID" --device-id "$DEVICE_ID"
tplink-smbcloud vlans --project-id "$PROJECT_ID" --device-id "$DEVICE_ID" --vid 10
```

`find` 会遍历所选范围的设备清单，本地组合筛选名称、IP、MAC、设备 ID 和在线状态。无参数时查询所有可见项目。只关心单台设备在线状态时，用 `status` 更快。`alarms` 一次返回一页，不会标记已读。

在一次登录里查交换机详情、端口和总功耗，可以复用同一批测量值。

```python
import os
from tplink_smbcloud import SMBCloud, summarize_poe

with SMBCloud.from_env() as cloud:
    switch = cloud.switch(os.environ["PROJECT_ID"], os.environ["DEVICE_ID"])
    print(switch.get_details()["model"])
    ports = switch.get_ports(detailed=True)
    for port in ports:
        print(port.port_id, port.comment, port.power_w, port.up_mbps, port.down_mbps)
    summary = summarize_poe(ports)
    print(summary.total_power_w, summary.complete, summary.missing_ports)
```

- `detailed=True` 会额外查询面板、实时速率和备注。实时速率单位为 Mb/s，历史速率单位为 KB/s。机型不支持扩展查询时可用 `get_ports()`。
- 汇总只计算端口已测得的输出功率。若 `complete=False`，先检查缺读数或状态未知的端口。`power_limit_w` 沿用旧字段名，表示功率告警阈值，推荐改读 `power_alert_w`。
- 还可查询项目概览、根区域、设备能力、固件更新提示、LAG、DHCP Snooping、环路检测和管理 IPv4 接口。项目级 PoE 看板的四个接口依据网页实现和模拟数据开发，暂未用真实看板响应验证。

## 0.4.0 配置变更

以下命令都是**离线预览**，无需账号。确认项目、设备、物理端口和变更授权后，才可在选定的命令末尾加 `--execute`。每条命令只操作一个目标。

```sh
tplink-smbcloud set-poe --project-id demo --device-id sw1 --port 12 --state off
tplink-smbcloud set-port-enabled --project-id demo --device-id sw1 --port 12 --state on
tplink-smbcloud set-rate-limit --project-id demo --device-id sw1 --port 12 --ingress-mbps 50.125
tplink-smbcloud clear-rate-limit --project-id demo --device-id sw1 --port 12
tplink-smbcloud set-port-comment --project-id demo --device-id sw1 --port 12 --comment "会议室 AP"
tplink-smbcloud rename-device --project-id demo --device-id sw1 --name "二楼交换机"
```

**关闭 PoE 会持续断电**，需要显式开启才恢复供电。若只想让端口断电再上电，请用下节的 `repower`。关闭物理端口可能中断网络。限速单位为 Mb/s，省略某方向会保留其原值，传 0 单独解除该方向限速。

Python 可用 `plan_change` 预览并打印目标，确认后在绑定同一目标的交换机上调用 `switch.apply(plan)`。**直接调用 `switch.set_poe(12, False)` 等配置方法会执行写入。**

```python
from tplink_smbcloud import plan_change

plan = plan_change("demo", "sw1", "set-rate-limit", port_id=12, ingress_mbps=50.125)
print(plan.to_dict())
```

执行时先读当前配置。相同则返回 `changed=False`，无需下发。有变化时最多写一次，再读回核对。结果含 `before`、`after` 和 `verified`。**结果未知时不要自动重试**。端口硬件配置会拦截已识别的上联口、聚合成员及聚合状态不明的端口。

新写操作已用模拟 HTTP 测试，部分请求字段已用历史数据比对，尚未在真实设备上验证变更。不同型号对单字段写入的支持可能不同。详见 [配置接口与验证范围](https://github.com/sqkkyzx/tplink-smbcloud/blob/main/docs/api.md#配置变更)。

## 重新上电会中断下游设备供电

**确认目标交换机、物理端口和中断授权后再执行。** CLI 默认离线预览。只有加上完整的 `--execute` 才提交。可以重复 `--port` 选择多个端口。

```sh
tplink-smbcloud repower --project-id "$PROJECT_ID" --device-id "$DEVICE_ID" --port 12 --execute
```

**Python 的 `switch.repower(12)` 直接执行。** 多口可传 `[12, 13]`。SDK 会先读取完整端口表。只要有一个目标不存在或 PoE 状态不是 `on`，整批停止。预检通过后一次下发全部目标。

- `accepted=true` 只表示商云和交换机均确认接收。随后应重新查端口功耗、链路和下游设备可用性。
- 写请求没有自动重试。遇到 `WriteOutcomeUnknown` 或退出码 5 时，设备可能已执行。先读回状态并报告不确定性，避免再次断电。
- 登录遇到图形或短信验证时会停止。请在官方控制台处理验证。客户端不会尝试绕过验证。

## 其他文档

- [API、JSON 格式、错误和兼容范围](https://github.com/sqkkyzx/tplink-smbcloud/blob/main/docs/api.md)
- [Agent 操作指南](https://github.com/sqkkyzx/tplink-smbcloud/blob/main/AGENTS.md)
- [Apache-2.0 许可证](https://github.com/sqkkyzx/tplink-smbcloud/blob/main/LICENSE)

开发环境使用 `uv sync --locked`。运行 `uv run pytest`、`uv run ruff check .`、`uv run ruff format --check .`、`uv run ruff check --select C90,PLR0912,PLR0915,S src` 和 `uv run mypy --strict src tests`。测试使用合成数据和模拟 HTTP，不需要真实账号或交换机。

协议对照参考了 [tplink-port-scheduler-lite](https://github.com/pppyl/tplink-port-scheduler-lite) 的 Node.js 客户端和[商云控制台](https://smbcloud.tp-link.com.cn/login.html)的网页行为。[官方开放平台](https://open.tp-link.com.cn/tums/?item=-6)使用另一套认证和接口。本项目独立维护，与 TP-Link 无隶属关系。

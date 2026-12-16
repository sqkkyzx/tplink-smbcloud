# SDK 和 CLI 契约

## 登录与会话

从 `tplink_smbcloud` 导入公开类型、异常和 `plan_repower`。推荐用 `with SMBCloud.from_env() as cloud`。也可直接传 `SMBCloud(username, password, account_type=None, timeout=60.0)`。构造和绑定交换机不联网，首次远程调用时自动登录。需要单独验证登录可调用 `cloud.login()`。

- 只向 `https://smbcloud.tp-link.com.cn` 发请求。TLS 校验开启，不跟随重定向，默认不读取环境代理。Cookie 仅在内存中保留，退出上下文时清空并关闭连接池。
- `timeout` 是 HTTPX 各网络阶段的超时秒数。带 `WithTimeout` 的交换机透传请求设置 10 秒业务超时。分页和重试会增加总耗时。
- 读操作遇到网络传输异常或 HTTP 502、503、504 时，每个会话最多再尝试一次。遇到 HTTP 401、商云 `-82402` 或 `-80125` 时，允许重新登录一次并重新读取。登录请求本身不重试。
- 多次调用复用同一客户端。每次查询返回一个新快照。避免多个进程对同一端口并发下发操作。客户端不会跨进程去重。

## 选择命令和方法

以下示例用 `E`、`P`、`D`、`G` 分别表示企业、项目、设备和分组 ID。均传非空且无空白的字符串，保留前导零。用 `switch = cloud.switch(P, D)` 绑定交换机。端口号 `N` 和 VLAN ID `vid` 传整数。

### 找到设备

| CLI 子命令及参数 | Python 方法 | 结果 |
| --- | --- | --- |
| `enterprises` | `cloud.get_enterprises()` | `list[Enterprise]`，企业 ID 和名称 |
| `projects [--enterprise-id E]` | `cloud.get_projects(enterprise_id=None)` | `list[Project]`，含可用的设备数、离线数、创建时间等 |
| `project --project-id P` | `cloud.get_project_details(P)` | 字典，项目属性、设备总数和在线数 |
| `regions --project-id P` | `cloud.get_regions(P)` | 字典列表，仅根区域，含 `has_children` 和设备计数 |
| `overview --project-id P [--enterprise-id E]` | `cloud.get_device_overview(P, enterprise_id=None)` | 字典，`total_count`、`offline_count`、`abnormal_count` 和 `by_type` |
| `devices --project-id P [--enterprise-id E]` | `cloud.get_devices(P, enterprise_id=None)` | `list[Device]`，省略企业时查找项目的唯一归属 |
| `find [--enterprise-id E]` | `cloud.get_all_devices(enterprise_id=None)` | `list[Device]`，逐项目读取 |
| `find --offline [--project-id P]` | `cloud.get_offline_devices(project_id=None, enterprise_id=None)` | `list[Device]`，只含明确离线的设备 |
| `find` 加筛选条件 | `cloud.find_devices(project_id=P, name="交换机", online=True)` | `list[Device]`，保留全部匹配项 |
| `status --device-id D` | `cloud.device(D)` | 单个 `Device`，直接查询，不扫描清单 |

`find` 的筛选参数都是可选的。范围由 `--project-id` 和 `--enterprise-id` 指定。名称 `--name` 忽略大小写做子串匹配，`--device-id` 精确匹配，`--ip` 和 `--mac` 规范化后精确匹配。可选 `--online` 或 `--offline`。Python 对应关键字为 `project_id`、`enterprise_id`、`name`、`device_id`、`ip`、`mac` 和 `online`。所有条件同时满足才返回。过滤在本地完成，建议尽量限定范围。

`Device.online` 和 `Device.is_online()` 读取同一快照。原始 `device_status` 为 1 时在线，0 时离线，其他整数保留且 `online=None`。不同接口可提供不同字段，包括 IP、MAC、型号、硬件和固件版本、位置、区域、分组、上级设备。缺失值为 `None`。`continuous_online_time`、`continuous_offline_time`、`running_time` 保留云端数值，未换算单位。项目、设备和端口自动分页，数量变化、重复 ID 或意外空页会报错。

### 设备详情和告警

| CLI 子命令及参数 | Python 方法 | 结果 |
| --- | --- | --- |
| `details --project-id P --device-id D` | `cloud.get_device_details(P, D)` 或 `switch.get_details()` | 设备字段和可用的 `supports_*` 管理能力标记 |
| `capabilities --project-id P --device-id D` | `cloud.get_capabilities(P, D)` 或 `switch.get_capabilities()` | 模块字典，保留原始 `support`、`version` 字符串和新模块清单 |
| `check-update --project-id P --device-id D` | `cloud.check_update(P, D)` 或 `switch.check_update()` | `available` 布尔值和可空的 `version`，不会安装固件 |
| `unread-count --enterprise-id E` | `cloud.get_unread_count(E)` | 整数，企业未读消息数 |
| `alarms --enterprise-id E` | `cloud.get_alarms(E, device_id=None, unread_only=False, start=0, limit=10)` | 一页告警，时间倒序 |
| `alarms --enterprise-id E --unread` | `cloud.get_unread_alarms(E, device_id=None, start=0, limit=10)` | 一页未读告警，不标记已读 |

`alarms` 支持 `--device-id D`、`--start N`、`--limit N`。返回字典含 `total`、`start`、`limit` 和 `list`。每项包括 `log_id`、`device_id`、`alarm_type`、`alarm_level`、`content`、`log_time`、`read_mark` 等。时间字段沿用云端值，未读为 `read_mark=0`。下一页从 `start + len(page["list"])` 开始。到达总数、空页或跨页重复的 `log_id` 时停止。分页期间告警可能变化，调用方应按 ID 去重。请勿公开告警内容。

### 交换机端口和配置

本表 CLI 均需附上 `--project-id P --device-id D`。配置查询只读。

| CLI 子命令 | Python 方法 | 结果 |
| --- | --- | --- |
| `ports [--detailed]` | `switch.get_ports(detailed=False)` | `list[Port]`，按物理端口 ID 排序 |
| `ports --port N [--detailed]` | `switch.get_poe_status(N, detailed=False)` | `Port`，查询整表后按 ID 选取 |
| `port-history --port N [--mode day]` | `switch.get_port_history(N, mode="day")` | `PortHistory`，含 `points` 和 `end_ts` |
| `poe-summary` | `switch.get_poe_summary()` | `PoeSummary`，当前端口输出功率汇总 |
| `vlan-mode` | `switch.get_vlan_mode()` | `VLANMode.mode` 为 `802.1q_vlan`、`port_vlan` 或 `mtu_vlan` |
| `vlans` | `switch.get_vlans()` | `list[VLAN]`，已存储的 802.1Q 表，是否生效需另查模式 |
| `vlans --vid 10` | `switch.get_vlan(10)` | `VLAN`，VID 取 1 至 4094，按物理口列出 `tagged_ports` 和 `untagged_ports` |
| `lags` | `switch.get_lags()` | `list[LAG]`，`lag_id` 和 `ports`，含空组 |
| `lag-capacity` | `switch.get_lag_capacity()` | `LAGCapacity.max_lag_num`，最大聚合组数 |
| `dhcp-snooping` | `switch.get_dhcp_snooping()` | `DHCPSnooping`，全局开关及端口和聚合组的信任列表 |
| `loop-detection` | `switch.get_loop_detection()` | `LoopDetection.enabled`，全局环路检测开关 |
| `interfaces` | `switch.get_interfaces()` | `list[NetworkInterface]`，当前仅包含单个管理 IPv4 接口及其 VLAN |

**基础端口表**包含 `port_id`、管理开关 `enabled`、链路 `link`（`up`、`down`、`blocked`）、协商速率 `speed`、`pvid`、`lag_id`（0 表示未聚合）、双工、介质、环路标记和进出限速（Mb/s，0 表示不限速）。端口号从 1 开始，以 `port_id` 为准。`poe_state` 可取 `on`、`off`、`unknown`、`unsupported`。功耗 `power_w` 单位为瓦，缺读数时为 `null`。`power_limit_w` 与 `power_alert_w` 均为告警阈值，`power_alert_max_w` 是阈值可配置上限。请勿用这些字段推算整机供电预算。

**详细端口表**用物理端口 ID 合并额外查询。Python 的 `get_ports()` 支持按需传以下关键字，`detailed=True` 启用全部三项。数据来自相邻时刻，任何已请求的附加表缺行或出现重复端口都会报错。

| 关键字 | 额外字段 |
| --- | --- |
| `overview=True` | `is_uplink`、`poe_abnormal`，无适用告警状态时为 `None` |
| `traffic=True` | `up_mbps`、`down_mbps`，实时速率单位为 Mb/s |
| `comments=True` | `comment`、`connected_device_type`，后者是手工配置的类型，不能据此确定真实下游设备 |

**功耗汇总**可直接用 `from tplink_smbcloud import summarize_poe` 后调用 `summarize_poe(ports)`，无需重复查询。`enabled_ports` 统计已开 PoE 的端口数，`powered_ports` 统计实际读数大于零的端口数。`total_power_w` 仅合计测得的输出功率，不含交换机自身耗电。没有任何读数时返回 `None`。若 `complete=False`，检查 `missing_ports` 和 `unknown_ports`。

**历史数据**的 `mode` 取 `hour`、`halfday`、`day`（默认）或 `week`。`ts` 和 `end_ts` 为 Unix 秒，点按时间升序排列。端口每个 `SpeedPoint` 的 `up_kbytes_s`、`down_kbytes_s` 单位为 **KB/s**，空值不能当成零。

### 项目 PoE 看板

以下四项依据网页客户端实现，仅做模拟测试。CLI 需 `--project-id P`，可加 `--group-id G`。SDK 对应可选关键字 `group_id`。历史命令的 `--mode` 同端口历史。

| CLI 子命令 | Python 方法 | 结果 |
| --- | --- | --- |
| `poe-switches` | `cloud.get_poe_switches(P)` | 字典列表，含设备 ID 或 MAC、状态和功率 `power_w` |
| `poe-count` | `cloud.get_poe_switch_count(P)` | 字典，`online_count` 和 `offline_count` |
| `poe-power-history` | `cloud.get_poe_power_history(P, mode="day")` | 字典，`mode`、`end_ts` 和 `points`，每点含 `ts`、`power_w` |
| `poe-count-history` | `cloud.get_poe_count_history(P, mode="day")` | 同上，每点含 `ts`、`normal_count`、`high_count` |

### 重新上电

`repower --project-id P --device-id D --port N` 和 `plan_repower(P, D, N)` 均只做本地预览，不验证设备是否存在。多口可重复传 `--port`，SDK 接受整数或整数迭代对象，自动去重、排序。

**加上完整的 `--execute` 或直接调用 `switch.repower(N)` 会中断供电**。先确认目标和授权。SDK 仅用基础端口表预检，所有目标必须存在且 PoE 状态为 `on`。一次提交全部端口，不自动重发。`RepowerResult.accepted=True` 表示收到成功回执，恢复情况需要另行检查。

## JSON 契约

除 `--help` 和 `--version` 外，每次调用输出一个 JSON 对象和换行。成功时退出码为 0，结果在 stdout。下例为虚构的离线预览。

```json
{"ok":true,"command":"repower","data":{"project_id":"demo-project","device_id":"demo-switch","ports":[3],"execute":false}}
```

`data` 对应上表的返回值。数据类为对象，元组和列表为数组，缺失值可为 `null`。`status`、`devices` 和 `find` 额外包含计算出的 `online`。执行成功的 `repower` 含 `execute=true` 和 `accepted=true`。`demo` 输出合成的 `port`、`poe_summary` 和 `repower` 预览。为兼容后续版本，按字段名读取，允许出现新字段。

## 失败处理

失败时 stdout 为空，stderr 输出错误对象。机器判断优先使用退出码、`type` 和可选的数字 `code`。消息文本可随版本调整。

```json
{"ok":false,"error":{"type":"WriteOutcomeUnknown","message":"Missing switch acknowledgement. Check the device before any further action","code":null}}
```

| 退出码 | 异常 | 调用方处理 |
| --- | --- | --- |
| 2 | `UsageError`、`ValueError` | 检查命令行、配置、项目归属和参数 |
| 3 | `AuthenticationError`、`VerificationRequired` | 核对账号类型、处理验证或密码重置。避免循环登录 |
| 4 | `CloudError`、`DeviceError` | 检查权限、目标、PoE 开关和服务端错误码 |
| 4 | `RequestError`、`ProtocolError` | 检查连接或接口格式。响应异常不能推断设备离线 |
| 5 | `WriteOutcomeUnknown` | **禁止自动重发**。记录本次结果未知，读回端口并核对下游设备 |

SDK 远程异常均继承 `SMBCloudError`，均有 `.code` 属性。处理 `WriteOutcomeUnknown` 时应先于基类捕获。调用方主动中止、进程崩溃或超时也可能丢失写回执，不能据此推断未执行。

## 协议与核验范围

| 功能 | 网页接口 |
| --- | --- |
| 登录 | `/tums/account/v1/login` |
| 企业和项目 | `/tums/resource/v2/getEnterpriseList`、`/tums/resource/v3/getAllProjectInfo` |
| 设备清单 | `/tums/deviceManager/v2/getDeviceList` |
| 单设备状态 | `/tums/deviceManager/v1/getDeviceLocation`，传 `deviceIndex` |
| 端口查询和重新上电 | `/tums/devConfig/v1/passthroughWithTimeout`，传 `projectId` 和 `devId` |

清单中的 `deviceIndex` 和交换机透传的 `devId` 使用同一设备 ID。查询走 `port.pl` 表，重上电走 `port.port_poe_reload`。仅透传请求递归编码字符串值。商云外层和设备内层均须返回整数 0 才认定成功。缺少回执、错误码类型不符和重复 JSON 键均视作异常。

部分配置查询用不带超时参数的 `/tums/devConfig/v1/passthrough`。端口备注取自 `getPortInfoList`，实时速率和面板状态分别来自 `port.ps` 和 `port.pv`，端口速率历史来自 `getDeviceInterfaceSpeedSequence`。遇到冲突的错误码、透传目标不一致时，预检会停止，写入后的异常回执会触发 `WriteOutcomeUnknown`。

0.3.0 用历史网页响应离线核对项目、设备、告警、TL-SG2024MP 的 24 口数据和配置，以及单口重新上电请求体和回执。登录、异常和多口操作用模拟 HTTP 测试。项目级 PoE 看板、告警 v3 的额外筛选和翻页组合、有新固件时的版本提取仅做模拟测试。未登录生产环境或对真实设备断电。其他型号和固件需要单独核验。请勿把账号、会话、HAR、原始响应或真实设备清单附在公开问题中。

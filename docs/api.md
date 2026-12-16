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

本表 CLI 均需附上 `--project-id P --device-id D`。下表均为只读。

| CLI 子命令 | Python 方法 | 结果 |
| --- | --- | --- |
| `ports [--detailed]` | `switch.get_ports(detailed=False)` | `list[Port]`，按物理端口 ID 排序 |
| `ports --port N [--detailed]` | `switch.get_poe_status(N, detailed=False)` | `Port`，默认只读目标范围，详细模式合并全表后按 ID 选取 |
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

**单口读取**使用 `port.pl` 的范围 `start=N-1, end=N`。端口号输入范围为 1 到 65535，设备报告的总数必须覆盖目标。响应可含空占位或返回多行，SDK 通过 `pl_N` 和行内物理 ID 匹配目标。缺失目标、重复键或回显冲突都会让操作停止。对编号不连续的机型，请先用 `get_ports()` 确认映射，切勿根据数组位置选择写入目标。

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

### 配置变更

0.4.0 新增以下六个命令。CLI 均需 `--project-id P --device-id D`。省略 `--execute` 时只检查参数，输出离线预览，不会登录或核验设备。端口变更只能选择一个物理口。**表中 Python 方法均会执行真实变更**，使用前先确认目标、期望值和操作授权。

| 任务 | CLI 子命令及示例 | Python 方法 |
| --- | --- | --- |
| 控制供电 | `set-poe --port 12 --state on` | `switch.set_poe(12, True)` |
| 端口启停 | `set-port-enabled --port 12 --state off` | `switch.set_port_enabled(12, False)` |
| 进出限速 | `set-rate-limit --port 12 --ingress-mbps 10.125 --egress-mbps 20` | `switch.set_rate_limit(12, ingress_mbps=10.125, egress_mbps=20)` |
| 解除双向限速 | `clear-rate-limit --port 12` | `switch.clear_rate_limit(12)` |
| 端口云端备注 | `set-port-comment --port 12 --comment "北门 AP"` | `switch.set_port_comment(12, "北门 AP")` |
| 设备改名 | `rename-device --name "北楼交换机"` | `cloud.rename_device(P, D, "北楼交换机")` 或 `switch.rename("北楼交换机")` |

**从预览到执行**。SDK 的 `plan_change(P, D, action, ...)` 使用 CLI 子命令名作为第三个参数。开关传 `enabled=True` 或 `False`，端口传 `port_id=N`，其余关键字同表中方法。返回的 `ChangePlan` 只存储目标和期望值，不缓存设备状态。用 `plan.to_dict()` 查看预览，`switch.apply(plan)` 只接受与当前项目和设备一致的计划。

```python
from tplink_smbcloud import plan_change

plan = plan_change("demo", "sw1", "set-poe", port_id=12, enabled=False)
print(plan.to_dict())
```

对应 CLI 的离线预览为

```json
{"ok":true,"command":"set-poe","data":{"project_id":"demo","device_id":"sw1","action":"set-poe","port_id":12,"changes":{"poe_state":"off"},"execute":false}}
```

**输入和影响**

- 开关只接受 `on` 或 `off`。关闭 PoE 会持续断电。重新上电请用下节的 `repower`。关闭物理端口可能断网。开启被检测到环路阻塞的端口会被拒绝。
- 入口为流入交换机的方向，出口为流出交换机的方向。至少指定一个方向，省略的方向保持原状，0 表示解除。单位 Mb/s，传十进制数或字符串，最多三位小数，离线范围 0 至 10000。执行时正值不能超过端口最大速率，无法确定最大速率时拒绝设置正值。编码为整数 kb/s 的小写十六进制字符串。
- 备注最多 32 个字符，可传 `--clear` 或 `switch.set_port_comment(12, "")` 清空。设备名不允许首尾空格。两者都拒绝控制字符、表情和纯空白。设备名预览按 40 个长度单位检查，中文通常计 2。执行时按机型收紧，智能交换机上限 32，中文计 3，允许常用汉字、英文字母、数字、空格、连字符和下划线。

**预检、写入和回读**

1. 读取最新配置。若目标值一致，跳过写入，返回 `changed=False`、`verified=True`。同一客户端将预检、写入和读回串行执行，无法阻止其他会话并发改动。
2. 修改硬件配置时先读取 `port.pl` 的目标端口，需要写入时再读取完整的 `port.pv`，核对总数和目标 ID。上联、聚合成员、聚合状态未知、聚合阻塞、端口管理状态冲突时停止。PoE 配置以 `pl` 为准，面板仅用于确认支持情况。空载端口可配置为开启而当前功耗为零。实际变更 PoE 开关要求写前功耗有效，读数缺失时抛出 `DeviceError`。
3. 通过 `passthroughWithTimeout` 的 `method=set`、`port.table=pl` 和单口过滤条件，只提交变化的 `enable`、`poe_state` 或限速字段。拒绝或超时均不会改发整张表单。读回核对目标字段以及端口启停、PoE、PVID、聚合、协商、环路检测开关、功率阈值、限速等可解码配置，排除功耗和链路速率等瞬时值。
4. 改备注先验证端口存在，然后用 `getPortInfoList` 读取单口，提交 `/tums/devConfig/v1/batchSetPortInfo` 并保留原连接设备类型。自定义类型使用 ID，内置类型使用名称。改名从 `getNmsDeviceDetails` 核对权限和堆叠角色，向 `/tums/deviceManager/v1/setDeviceInfo` 提交名称并保留位置和分组。两种操作均重新查询相应元数据，核对保留字段。
5. 成功的 `ChangeResult` 包含 `action`、`project_id`、`device_id`、`port_id`（改名为 `None`）、`before`、`after`、`changed` 和 `verified`。前后值只列请求字段。配置确认成功后仍需另查下游设备可用性。未收到可信回执、读回失败或配置不符时抛出 `WriteOutcomeUnknown`，CLI 退出码为 5。即使是商云缓存延迟，也请先另行读回，禁止自动重发或回滚。

### 重新上电

`repower --project-id P --device-id D --port N` 和 `plan_repower(P, D, N)` 均只做本地预览，不验证设备是否存在。多口可重复传 `--port`，SDK 接受整数或整数迭代对象，自动去重、排序。

**加上完整的 `--execute` 或直接调用 `switch.repower(N)` 会中断供电**。先确认目标和授权。单口读取目标范围，多口分页读取完整端口表。所有目标必须存在、PoE 为 `on`、读数有效且不低于 `min_power_w`（CLI `--min-power-w`，默认 0 W）。缺测或低于阈值时抛出 `DeviceError`。写前按物理 ID 校验面板，沿用 PoE 配置的上联和聚合保护。整批通过才一次提交，不自动重发。`RepowerResult.accepted=True` 表示收到成功回执，恢复情况需要另行检查。

### 按状态恢复单口 PoE

`recover-poe --project-id P --device-id D --port N [--min-power-w W]` 默认离线预览。仅当已授权两种动作时使用 `--execute` 或直接调用 `switch.recover_poe(N, min_power_w=1.0)`。阈值须为非负且有限的数字，两种接口均接受 0。只允许断电重启时用 `repower`，只允许开启时用 `set-poe --state on`。

返回 `PoeRecoveryResult`，含目标标识 `project_id`、`device_id`、`port_id`，写前读数 `poe_state` 和 `power_w`，以及以下字段。CLI 还返回 `execute=true`。跳过也以退出码 0 结束，自动化应检查 `action`。从包顶层导入 `PoeRecoveryReason` 可对四种跳过原因做静态类型检查。`reason` 在执行成功时为 `None`，在 JSON 中为 `null`。

| 判断 | `action` | `accepted` | `verified` | `reason` | 透传顺序 |
| --- | --- | --- | --- | --- | --- |
| 明确不支持 PoE | `skipped` | false | false | `unsupported` | `pl` |
| 已解析为未知状态，功耗可有可无 | `skipped` | false | false | `unknown` | `pl` |
| 开启且达到阈值 | `repower` | true | false | null | `pl → pv → do` |
| 关闭且读数有效，包括 0 W | `enable` | true | true | null | `pl → pv → set → pl` |
| 开启且低于阈值 | `skipped` | false | false | `below_threshold` | `pl` |
| 已知开启或关闭，功耗缺失 | `skipped` | false | false | `missing_power` | `pl` |

**0.5.0 兼容性变化**。0.4.1 在前两种状态下抛出 `DeviceError`，CLI 退出码为 4。现在优先按 `poe_state` 分类，随后才检查功耗。即使读不到功耗，`unsupported` 仍表示端口不支持 PoE。`unknown` 会保留可用的功耗值，调用方可单独记录并按需告警。示例输出如下。

```json
{"ok":true,"command":"recover-poe","data":{"project_id":"demo","device_id":"sw1","port_id":12,"poe_state":"unknown","power_w":5.0,"action":"skipped","accepted":false,"verified":false,"reason":"unknown","execute":true}}
```

`unknown` 只适用于成功解码的未知状态。端口缺失、ID 不符、重复行、协议错误、网络异常、上联或聚合保护、设备拒绝等仍抛出原异常。直接调用 `set_poe()` 和 `repower()` 对不支持或未知的端口仍抛出 `DeviceError`。[升级说明](releases.md#050)列出了调用方需要调整的判断。

独立调用总会重新取数，不复用上次查询的读数。同一次恢复只查一次写前功耗。面板提供上联标记，不能由基础表推断。上述顺序不含登录、读取重试、状态查询或事后检查。`enable` 只验证配置读回，不再发重新上电命令。`repower` 仅有回执。两种结果都需要调用方独立确认下游恢复。写入结果未知时不重发、不切换动作。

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

**单口恢复异常上下文**。Python 的 `recover_poe()` 在写入或写后回读发生异常时，会在原异常的 `exc.context` 附上 `PoeRecoveryContext` 字典。仅包含计划动作和写前读数，例如 `{"action": "enable", "port_id": 12, "poe_state": "off", "power_w": 0.0}`。该字段不会触发额外查询，也不能证明写入成功。读端口失败、面板校验失败等写前异常的 `context` 为 `None`。CLI 错误 JSON 仍只含类型、消息和错误码。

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

0.5.0 用模拟 HTTP 核对四种跳过原因、功耗优先级、写入前后异常和 CLI 退出码。新状态分支依据协议位生成测试数据，没有新增实机验证。

0.4.1 用历史多口响应截取单口数据做离线回放，核对面板、重新上电请求体和回执。单口范围请求、功耗分支和异常路径通过模拟 HTTP 验证。历史记录中没有单字段 PoE 写入的实机回执，`set_poe()` 和 `recover_poe()` 的开启分支仍需在相应型号、固件上验证。

0.4.0 依据商云网页实现和历史端口保存记录开发。端口启停有网页单字段请求依据。PoE 和限速复用同一表的字段，历史记录只覆盖完整表单提交。离线比对了生成的端口字段和备注请求，设备名称修改根据网页实现构造。所有新增变更通过模拟 HTTP 验证，未在生产设备实测，具体固件是否接受部分字段仍需核实。

0.3.0 用历史网页响应离线核对项目、设备、告警、TL-SG2024MP 的 24 口数据和配置，以及单口重新上电请求体和回执。登录、异常和多口操作用模拟 HTTP 测试。项目级 PoE 看板、告警 v3 的额外筛选和翻页组合、有新固件时的版本提取仅做模拟测试。未登录生产环境或对真实设备断电。其他型号和固件需要单独核验。请勿把账号、会话、HAR、原始响应或真实设备清单附在公开问题中。

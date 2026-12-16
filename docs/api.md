# SDK 和 CLI 契约

## 登录与会话

从 `tplink_smbcloud` 导入公开类型、异常和 `plan_repower`。推荐用 `with SMBCloud.from_env() as cloud`。也可直接传 `SMBCloud(username, password, account_type=None, timeout=60.0)`。构造和绑定交换机不联网，首次远程调用时自动登录。需要单独验证登录可调用 `cloud.login()`。

- 只向 `https://smbcloud.tp-link.com.cn` 发请求。TLS 校验开启，不跟随重定向，默认不读取环境代理。Cookie 仅在内存中保留，退出上下文时清空并关闭连接池。
- `timeout` 是 HTTPX 各网络阶段的超时秒数。交换机透传的业务超时为 10 秒。分页和重试会增加总耗时。
- 读操作遇到网络传输异常或 HTTP 502、503、504 时，每个会话最多再尝试一次。遇到 HTTP 401、商云 `-82402` 或 `-80125` 时，允许重新登录一次并重新读取。登录请求本身不重试。
- 多次调用复用同一客户端。每次查询返回一个新快照。避免多个进程对同一端口并发下发操作。客户端不会跨进程去重。

## 方法

| Python 调用 | 返回值 | 说明 |
| --- | --- | --- |
| `cloud.get_enterprises()` | `list[Enterprise]` | 企业 ID 和名称 |
| `cloud.get_projects(enterprise_id=None)` | `list[Project]` | 省略企业时遍历可见企业 |
| `cloud.get_devices(project_id, enterprise_id=None)` | `list[Device]` | 省略企业时查找项目唯一归属 |
| `cloud.device(device_id)` | `Device` | 仅用设备 ID 读取云端状态 |
| `cloud.switch(project_id, device_id)` | `Switch` | 创建操作对象 |
| `switch.get_ports()` | `list[Port]` | 按物理端口 ID 排序 |
| `switch.get_poe_status(port_id)` | `Port` | 读取端口表后按 ID 选取 |
| `plan_repower(project_id, device_id, ports)` | `RepowerPlan` | 离线检查 ID 和端口参数 |
| `switch.repower(ports)` | `RepowerResult` | **实际执行**，全量预检后只下发一次 |

所有 ID 均为非空、无空白的字符串。端口号为正整数。多口参数接受整数迭代器，自动排序、去重，拒绝字符串。预览不会检查设备是否存在。项目、设备和端口列表在分页过程中出现数量变化、重复 ID 或意外空页时会报错，避免把不完整的清单当作完整结果。

## JSON 契约

命令名与参数见 [AGENTS.md](../AGENTS.md)。除 `--help` 和 `--version` 外，CLI 每次输出一个 JSON 对象和换行。成功退出码为 0，结果在 stdout。示例中的值都是虚构的。

```json
{"ok":true,"command":"status","data":{"device_id":"D1","name":"示例交换机","device_type":"SMARTSWITCH","device_status":1,"project_id":null,"model":null,"online":true}}
```

| 命令 | `data` 内容 |
| --- | --- |
| `enterprises` | 对象数组，每项有 `enterprise_id`、`name` |
| `projects` | 对象数组，每项有 `project_id`、`enterprise_id`、`name` |
| `devices` | 设备数组，字段同 `status`，项目和型号以服务端返回为准 |
| `status` | 单个设备。仅 0、1 映射成布尔值，其余整数保留为 `device_status` 且 `online=null` |
| `ports` | 端口数组。指定 `--port` 时返回单个端口 |
| `repower` | `project_id`、`device_id`、`ports`、`execute`。仅执行成功时另含 `accepted=true` |
| `demo` | `demo=true`、合成的 `port` 和离线预览 `repower` |

```json
{"port_id":3,"enabled":true,"link":"up","poe_state":"on","power_w":6.4,"power_limit_w":30.0,"speed":"1000M"}
```

`enabled` 表示端口管理开关。`link` 取 `up`、`down` 或 `blocked`。`poe_state` 为 `on`、`off`、`unknown` 或 `unsupported`。功耗和上限单位为瓦，未知为 `null`。速率 `speed` 为字符串或 `null`。端口 ID 以设备上报为准，不能拿数组下标代替。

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

首版根据 TL-SG2024MP 的历史网页响应离线核对端口表、单口请求体及成功回执。登录、异常分支和多口操作使用模拟 HTTP 测试。未用该 Python 版本在生产设备上执行断电。其他型号、固件和网页版本需要单独核验。请勿把账号、会话、HAR、原始响应或真实设备清单附在公开问题中。

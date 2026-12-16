# 版本说明

## 0.5.0

### 单口 PoE 恢复的兼容性变化

**升级前请检查告警条件。** 0.4.1 的 `recover_poe()` 遇到不支持 PoE 或状态未知的端口会抛出 `DeviceError`，`recover-poe --execute` 会以退出码 4 结束。0.5.0 对这两种情况返回 `action="skipped"`，CLI 在 stdout 输出成功 JSON 并以 0 退出。依赖非零退出码的监控需要改为检查 `data.action` 和 `data.reason`。

| `reason` | 含义 | 调用方建议 |
| --- | --- | --- |
| `unsupported` | 明确不支持 PoE | 正常跳过 |
| `unknown` | PoE 状态无法确定，可能仍有功耗读数 | 保留读数并提示检查 |
| `missing_power` | 已开启或关闭，但功耗缺失 | 记录缺测，避免当作 0 W |
| `below_threshold` | PoE 已开启，功耗低于阈值 | 跳过重新上电 |

四种跳过都只查一次目标端口，不读面板、不写入，`accepted` 和 `verified` 均为 false。先判断支持状态，再判断功耗。SDK 不发送通知。

- 新增公开类型 `PoeRecoveryReason`。返回值字段和方法参数保持不变。
- Python 在恢复写入或回读失败时提供可选的 `exc.context`，类型为 `PoeRecoveryContext`，包含动作、端口号、写前 PoE 状态和功耗。异常类型和错误码保留，CLI 错误格式不变。
- 解析端口表时也会检查空占位的键名和不支持 PoE 端口的基础功耗字段。格式错误抛出 `ProtocolError`。设备拒绝和上联或聚合保护仍会报错。直接调用 `repower()` 和 `set_poe()` 的行为不变。遇到 `WriteOutcomeUnknown` 或退出码 5 时，切勿自动重发或改用另一种写操作。
- 单口重新上电和开启并回读仍分别需要 3 次和 4 次透传请求，不含登录或读取重试。状态分类和写入分支经离线验证。单口范围查询和单字段开启 PoE 仍待实机确认。

详见 [API 参考](api.md#按状态恢复单口-poe)。

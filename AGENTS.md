# Working with TP-Link 商云

This unofficial client uses the Chinese SMBCloud web console. Install with
`python -m pip install tplink-smbcloud` and try `tplink-smbcloud demo` offline.
From a checkout, run `uv sync --locked` and use the commands below.
With a pip install, omit the `uv run` prefix.
Live calls read `TPLINK_USERNAME` and `TPLINK_PASSWORD` from the environment.
`TPLINK_ACCOUNT_TYPE` is optional (`0` for main, `1` for subaccount).
Keep credentials, captures, real IDs and inventory out of logs, fixtures and commits.

## Start with a read

With a known device ID, skip discovery and run the first command alone.
Otherwise use `find` or `projects` then `devices` to select the intended switch.
Multiple matches require disambiguation. Never select the first match by default.
Keep IDs as opaque strings, including long numeric IDs and leading zeros.

```sh
uv run tplink-smbcloud status --device-id "$DEVICE_ID"
uv run tplink-smbcloud enterprises
uv run tplink-smbcloud projects
uv run tplink-smbcloud devices --project-id "$PROJECT_ID"
uv run tplink-smbcloud ports --project-id "$PROJECT_ID" --device-id "$DEVICE_ID" --port 12
```

- `projects` and `devices` accept `--enterprise-id ID` to scope the lookup.
- `status` reports cloud visibility. `online` is true for `device_status` 1,
  false for 0 and null for unknown or transitional states.
- `ports` returns one port with `--port N` or an array without it. Check
  `poe_state` separately from `link`. A null `power_w` means no reading.

## Choose a read

See [docs/api.md](docs/api.md) for the SDK mapping. All commands below are
read-only. CLI flags are explicit. Use `tplink-smbcloud COMMAND --help`.

| Task | Commands | Scope and options |
| --- | --- | --- |
| Inventory | `find` | Optional `--enterprise-id`, `--project-id`, `--name`, `--ip`, `--mac`, `--device-id`, `--offline` or `--online` |
| Project, root regions, counts | `project`, `regions`, `overview` | `--project-id P`, optional `--enterprise-id E` on `overview` |
| Messages | `unread-count`, `alarms` | `--enterprise-id E`, optional `--device-id D --unread --start 0 --limit 10` on `alarms` |
| Device | `details`, `capabilities`, `check-update` | `--project-id P --device-id D` |
| Ports | `ports`, `poe-summary`, `port-history` | `--project-id P --device-id D`. Optional `--detailed` or `--port N` on `ports`. History requires `--port N` |
| Switching | `vlan-mode`, `vlans`, `lags`, `lag-capacity`, `dhcp-snooping`, `loop-detection`, `interfaces` | `--project-id P --device-id D`, optional `--vid N` on `vlans` |
| Project PoE dashboard | `poe-switches`, `poe-count`, `poe-power-history`, `poe-count-history` | `--project-id P`, optional `--group-id G`. These four commands have mock coverage only |

- `find` filters locally and reads all visible inventories unless scoped.
  `--offline` excludes unknown states. Use `status` for a single known ID.
- `alarms` returns one page and keeps messages unread. Advance `start` by the
  actual list length. Stop at `total`, an empty page or repeated log IDs.
- `ports --detailed` adds three reads. Rates are Mb/s live and KB/s in history.
  History accepts `--mode hour`, `halfday`, `day` (default) or `week`.
  `power_alert_w` and its old name `power_limit_w` are warning thresholds.
  Check `poe-summary.complete` before quoting total measured watts.
- Check `vlan-mode` before treating stored 802.1Q VLANs as active.
  A port's configured device type cannot establish the identity of a load.

## Change one setting in 0.4.0

All six commands below use `--project-id P --device-id D`. They preview offline
unless the exact `--execute` flag is present. Port changes require a single
physical port. Confirm the user's authorization for the exact target and
requested change before execution. Do not infer permission from a read.

| Goal | CLI subcommand and example options | Python method that executes |
| --- | --- | --- |
| Persistent PoE setting | `set-poe --port 12 --state off` | `switch.set_poe(12, False)` |
| Administrative state | `set-port-enabled --port 12 --state on` | `switch.set_port_enabled(12, True)` |
| Limit one or both directions | `set-rate-limit --port 12 --ingress-mbps 50.125` | `switch.set_rate_limit(12, ingress_mbps=50.125)` |
| Remove both limits | `clear-rate-limit --port 12` | `switch.clear_rate_limit(12)` |
| Cloud comment | `set-port-comment --port 12 --comment "Office AP"` | `switch.set_port_comment(12, "Office AP")` |
| Rename device | `rename-device --name "Switch A"` | `switch.rename("Switch A")` |

- Both state commands accept `--state on` or `--state off`. PoE off persists. For a
  power cycle, use `repower`. Disabling a port can disconnect users.
- For rates, 0 clears that direction. Omit a direction to keep its current
  setting. Use `--egress-mbps` for traffic leaving the switch. To remove a
  comment, pass `--clear` instead of `--comment` or use the empty Python string.
- In Python, `plan_change("demo", "sw1", "set-poe", port_id=12, enabled=False)`
  is offline. `switch.apply(plan)` executes only on the matching target.
- Preview checks arguments only. Read `ports --detailed` or `details` first.
  Live mutations skip unchanged settings and verify configuration by readback.
  Inspect `changed`, `verified`, `before`, and `after`. A successful readback
  does not prove downstream connectivity or power delivery.
- Hardware changes guard uplinks and aggregate members. Treat missing evidence
  or a refused preflight as a stop. Never retry automatically or fall back to
  a full port form. New writes have offline test coverage only.

## Choose the authorized PoE action

- For a single basic read, use `switch.get_poe_status(12)`. This requests one
  window. Detailed mode still joins full tables. Never infer a physical ID
  from the row index. Use positive port numbers up to 65535.
- Use `set-poe --state on` for enable-only authorization and `repower` for
  cycle-only authorization. Both require a valid power reading before a write.
  Repower checks the whole selection and its panel before one dispatch.
  Its optional `--min-power-w` or Python `min_power_w` defaults to 0 W.
- Only when both actions are authorized, use the following offline preview.
  Add `--execute` to run it. **Python executes directly** with
  `switch.recover_poe(12, min_power_w=1.0)`. There is no need for a
  separate power check. The method obtains a fresh reading on each call.

```sh
uv run tplink-smbcloud recover-poe --project-id "$PROJECT_ID" --device-id "$DEVICE_ID" --port 12 --min-power-w 1
```

Read `action` even after exit 0. The default threshold is 1 W for recovery.
An enabled port at or above threshold returns `repower` after acknowledgement.
A disabled port with a reading, including 0 W, returns `enable` after a
verified configuration readback. Neither confirms downstream availability.
Starting with 0.5.0, inspect `reason` on every `skipped` result. The first
two cases formerly raised `DeviceError` (CLI exit 4). All four exit 0 with
`accepted=false` and `verified=false`, after one port read and no write.

| `reason` | Interpretation |
| --- | --- |
| `unsupported` | The port has no PoE capability. Stop normally. |
| `unknown` | The device reported an indeterminate PoE state. Flag for review even with a power reading. |
| `missing_power` | PoE is on or off but power is unavailable. Never substitute zero. |
| `below_threshold` | PoE is on and measured consumption is below the threshold. |

These changes apply only to recovery. Explicit writes still reject unsupported
or unknown PoE. Do not retry, switch actions or assume recovery from exit 0.
The minimal PoE setting write has only been exercised offline.

## Repower interrupts downstream power

```sh
uv run tplink-smbcloud repower --project-id "$PROJECT_ID" --device-id "$DEVICE_ID" --port 12
```

This is an offline preview. Repeat `--port N` for additional physical ports.
Verify the switch and ports with live reads. Append `--execute` only when the
user has authorized interrupting power on those exact ports. After acceptance,
read the ports again and verify downstream recovery separately.

Python has the same reads. **`switch.repower(12)` performs a live write.**

```python
from tplink_smbcloud import SMBCloud

with SMBCloud.from_env() as cloud:
    online = cloud.device(device_id).online
    switch = cloud.switch(project_id, device_id)
    port = switch.get_poe_status(12)
```

## Parse CLI results

Success exits 0 with one JSON object on stdout (`ok`, `command`, `data`).
Errors emit JSON on stderr with `ok=false` and `error.{type,message,code}`.
Exit 2 means invalid input or configuration, 3 authentication, 4 cloud,
device, protocol or network failure, and 5 `WriteOutcomeUnknown`.
For recovery write and readback errors, Python exposes the attempted action,
port number, PoE state and power before the write in `exc.context`. This field
is optional. Its presence cannot establish that the device applied the change.
Never automatically retry a write. For exit 5, read back the state and
report the uncertainty. On `VerificationRequired`, stop for interactive
verification in the web console. `--help` and `--version` emit plain text.

## Development

Use synthetic data and offline tests. Run `uv run pytest`, `uv run ruff check .`,
`uv run ruff format --check .`, `uv run ruff check --select C90,PLR0912,PLR0915,S src`
and `uv run mypy --strict src tests` before pushing.
Never open a PR, including a draft, unless the user explicitly requests one
and then confirms the specific branch to submit. A push does not authorize a PR.

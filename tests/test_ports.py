from typing import Any

import pytest

from tplink_smbcloud.errors import ProtocolError
from tplink_smbcloud.ports import Port, format_ports, normalize_ports, parse_port_table


def table(rows: list[dict[str, str]], total: int | str = 1) -> dict[str, object]:
    return {"port": {"pl": rows, "count": {"pl": total}}}


def test_paged_table_skips_empty_slots_and_preserves_zero_watts() -> None:
    device = table(
        [
            {"pl_1": ""},
            {"pl_3": "3;7;0;154;0;0;0;317441"},
            {"pl_2": "2;7;0;300;45;0;0;449153;1;0;300;-1"},
            {"pl_4": ""},
        ],
        "4",
    )
    count, ports = parse_port_table(device)
    assert count == 4
    assert [p.port_id for p in ports] == [2, 3]
    assert all(p.enabled and p.poe_state == "on" and p.pvid == 7 for p in ports)
    assert [(p.link, p.power_w, p.power_limit_w, p.speed) for p in ports] == [
        ("up", 4.5, 30.0, "100M"),
        ("down", 0.0, 15.4, None),
    ]
    assert ports[0].power_alert_max_w == 30.0
    assert ports[1].permanent_poe is None
    assert ports[1].max_speed == "1000M"
    assert ports[1].duplex is None


def test_power_off_and_unsupported_are_distinct_from_no_sample() -> None:
    _, ports = parse_port_table(
        table(
            [
                {"pl_1": "1;1;0;0;0;0;0;0"},
                {"pl_2": "2;1;0;300;-1;0;0;294912"},
                {"pl_3": "3;1;0;;;0;0;278528"},
            ],
            3,
        )
    )
    assert all(p.power_w is None and p.speed is None and p.link == "down" for p in ports)
    assert [(p.port_id, p.enabled, p.poe_state, p.power_limit_w) for p in ports] == [
        (1, False, "unsupported", None),
        (2, True, "off", 30.0),
        (3, True, "unknown", None),
    ]


def test_extended_port_fields_preserve_legacy_constructor() -> None:
    old = Port(2, True, "up", "on", 4.5, 30.0, "100M")
    assert old.pvid is None and old.comment is None and old.up_mbps is None
    word = (1 << 18) | (2 << 16) | (3 << 14) | (6 << 11) | (3 << 8) | 128 | (6 << 3) | 3
    row = f"2;17;4;154;52;3e8;0x7D0;{word};46;3;300;-1"
    _, (port,) = parse_port_table(table([{"pl_2": row}]))
    assert (port.pvid, port.lag_id, port.media) == (17, 4, "SFP+")
    assert (port.ingress_limit_mbps, port.egress_limit_mbps) == (1.0, 2.0)
    assert (port.max_speed, port.speed, port.duplex) == ("10G", "1000M", "full")
    assert port.negotiation == "1000MF"
    assert port.power_alert_w == port.power_limit_w == 15.4
    assert port.power_alert_max_w == 30.0
    assert port.loop_enabled is True and port.loop_blocked is False
    assert port.permanent_poe is True and port.fast_poe is False
    assert port.terminal_detection == "auto"


@pytest.mark.parametrize("value", ["unknown", "-", "99"])
def test_unrecognized_optional_features_preserve_basic_port_state(value: str) -> None:
    _, (port,) = parse_port_table(table([{"pl_1": f"1;1;0;300;12;0;0;449153;{value}"}]))
    assert (port.poe_state, port.power_w) == ("on", 1.2)
    assert port.terminal_detection is None
    assert port.permanent_poe is None and port.fast_poe is None


def test_legacy_fields_and_missing_values() -> None:
    word = (3 << 16) | (3 << 14) | (1 << 8) | 2
    _, (port,) = parse_port_table(table([{"pl_4": f"4;;-1;;0;;-1;{word}"}]))
    assert port.link == "blocked" and port.loop_blocked is True
    assert port.loop_enabled is False
    assert (port.duplex, port.media) == ("half", "SFP")
    assert port.pvid is None and port.lag_id is None
    assert port.ingress_limit_mbps is None and port.egress_limit_mbps is None
    assert port.terminal_detection is None
    assert port.fast_poe is None and port.power_alert_max_w is None


@pytest.mark.parametrize("rate", ["not-hex", "0x", "1_2", "-2", "f" * 300])
def test_bad_limit_rejected(rate: str) -> None:
    with pytest.raises(ProtocolError):
        parse_port_table(table([{"pl_2": f"2;17;0;154;52;{rate};0;0"}]))


@pytest.mark.parametrize(
    "device",
    [
        {},
        {"port": {"count": {}, "pl": []}},
        {"port": {"count": {"pl": True}, "pl": []}},
        {"port": {"count": {"pl": 1}, "pl": {}}},
        table([{"pl_1": "1;7"}]),
        table([{"pl_1": "1;1;0;bad;0;0;0;0"}]),
        table([{"pl_0": ""}]),
        table([{"pl_01": ""}]),
        table([{"pl_1": "2;1;0;300;1;0;0;449153"}]),
        table([{"pl_1": "1;1;0;300;1;0;0;524288"}]),
        table([{"pl_1": "1;1;0;300;1;0;0;bad"}]),
        table([{"pl_1": "1;1;0;300;NaN;0;0;449153"}]),
        table([{"pl_1": "1;1;0;300;1;0;0;449153"}], 0),
        table([{"pl_1": "1;1;0;300;0;0;0;449153"}] * 2, 2),
    ],
)
def test_rejects_inconsistent_or_unreadable_table(device: dict[str, object]) -> None:
    with pytest.raises(ProtocolError):
        parse_port_table(device)


def test_compaction_never_expands_gaps_or_repeats_a_port() -> None:
    assert format_ports(4) == "4"
    assert format_ports(iter([10, 3, 1, 7, 8, 2, 8, 12, 1])) == "1-3,7-8,10,12"
    assert normalize_ports([3, 1, 2, 3]) == (1, 2, 3)


@pytest.mark.parametrize(
    "ports", [True, "12", b"12", 1.5, None, [], {}, [False], [0], [1, -2], [1, "3"], [1, 2.0]]
)
def test_invalid_selection_cannot_reach_the_switch(ports: Any) -> None:
    with pytest.raises(ValueError):
        format_ports(ports)

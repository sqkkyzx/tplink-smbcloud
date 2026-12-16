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
    assert parse_port_table(device) == (
        4,
        [
            Port(2, True, "up", "on", 4.5, 30.0, "100M"),
            Port(3, True, "down", "on", 0.0, 15.4, None),
        ],
    )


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
    assert ports == [
        Port(1, False, "down", "unsupported", None, None, None),
        Port(2, True, "down", "off", None, 30.0, None),
        Port(3, True, "down", "unknown", None, None, None),
    ]


@pytest.mark.parametrize(
    "device",
    [
        {},
        {"port": {"count": {}, "pl": []}},
        {"port": {"count": {"pl": True}, "pl": []}},
        {"port": {"count": {"pl": 1}, "pl": {}}},
        table([{"pl_1": "1;7"}]),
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

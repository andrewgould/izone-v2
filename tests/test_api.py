"""Protocol tests for the iZone V2 API client, run against a mock bridge."""

from __future__ import annotations

import asyncio
import json

import izone_api as api
import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer


@pytest.fixture(autouse=True)
def _no_command_settle(monkeypatch):
    """Zero the command pacing and retry delays so the suite doesn't sleep."""
    monkeypatch.setattr(api, "COMMAND_SETTLE_DELAY", 0)
    monkeypatch.setattr(api, "COMMAND_ERROR_DELAYS", (0, 0, 0))


# --- pure helpers ----------------------------------------------------------


def test_parse_firmware_real_hub() -> None:
    # Verbatim from a COCBH-4F5 4.36 hub, Type 6 request (Oct 2026)
    assert api.parse_firmware(
        "COCBH-4F5 4.36 (000104158),CR 3.23,C225-1P9 3.80,CEXT 1.5,C325 1.4"
    ) == {"COCBH-4F5": "4.36", "CR": "3.23", "C225-1P9": "3.80", "CEXT": "1.5", "C325": "1.4"}


@pytest.mark.parametrize("raw", [None, "", "\x00\xff\xff", "garbage"])
def test_parse_firmware_empty_or_malformed(raw) -> None:
    assert api.parse_firmware(raw) == {}


def test_describe_firmware_changes() -> None:
    old = {"COCBH-4F5": "4.36", "CR": "3.23", "CEXT": "1.5"}
    new = {"COCBH-4F5": "4.39", "CR": "3.23", "C325": "1.4"}
    assert api.describe_firmware_changes(old, new) == [
        "COCBH-4F5: 4.36 -> 4.39",
        "CEXT: no longer reported (was 1.5)",
        "C325: new, 1.4",
    ]
    assert api.describe_firmware_changes(old, old) == []


def test_parse_firmware_skips_malformed_entries() -> None:
    assert api.parse_firmware("COCBH-4F5 4.36 (1),,CR,CEXT 1.5\x00\xff") == {
        "COCBH-4F5": "4.36", "CEXT": "1.5"}


def test_parse_discovery_v2() -> None:
    result = api.parse_discovery_response(
        b"ASPort_12107,Mac_000013170,IP_192.168.1.5,iZoneV2,iLight,X,iPower,Split"
    )
    assert result is not None
    assert result.uid == "000013170"
    assert result.host == "192.168.1.5"
    assert result.supports_v2


def test_parse_discovery_v1_only() -> None:
    result = api.parse_discovery_response(
        b"ASPort_12107,Mac_000099999,IP_10.0.0.2,iZone"
    )
    assert result is not None
    assert not result.supports_v2


@pytest.mark.parametrize(
    "data",
    [b"garbage", b"ASPort_12107,Mac_000013170", b"", b"\xff\xfe\x00"],
)
def test_parse_discovery_rejects_invalid(data: bytes) -> None:
    assert api.parse_discovery_response(data) is None


def test_clean_string_strips_firmware_padding() -> None:
    # NUL terminator followed by 0xFF padding, decoded via latin-1
    assert api.clean_string("Living\x00\xff\xff\xff\xff") == "Living"
    assert api.clean_string("  Bedroom 1 ") == "Bedroom 1"
    assert api.clean_string(None) == ""
    assert api.clean_string("\x00\xff\xff") == ""


def test_temp_from_wire() -> None:
    assert api.temp_from_wire(2250) == 22.5
    assert api.temp_from_wire(0) is None  # no sensor
    assert api.temp_from_wire(None) is None
    assert api.temp_from_wire("bogus") is None
    assert api.temp_from_wire(9900) is None  # implausible


def _fav(*zones: tuple[int, int]) -> dict:
    return {"Zones": [{"Mode": m, "Setpoint": s} for m, s in zones]}


def _zone(mode: int, setpoint: int, *, ztype: int = 3, fault: int = 0) -> dict:
    return {"Mode": mode, "Setpoint": setpoint, "ZoneType": ztype, "SensorFault": fault}


def test_favourite_target_reached_all_match() -> None:
    fav = _fav((3, 2100), (2, 2300), (3, 1800))
    zones = [_zone(3, 2100), _zone(2, 2300), _zone(3, 1800)]
    assert api.favourite_target_reached(fav, zones)


def test_favourite_target_reached_auto_setpoint_mismatch() -> None:
    assert not api.favourite_target_reached(_fav((3, 2100)), [_zone(3, 2000)])


def test_favourite_target_reached_mode_mismatch() -> None:
    assert not api.favourite_target_reached(_fav((3, 2100)), [_zone(2, 2100)])


def test_favourite_target_reached_closed_zone_ignores_setpoint() -> None:
    # Mode matches (close); setpoint differs but is not meaningful when closed.
    assert api.favourite_target_reached(_fav((2, 2300)), [_zone(2, 2100)])


def test_favourite_target_reached_skips_constant_and_faulted() -> None:
    fav = _fav((3, 2100), (3, 2100))
    zones = [_zone(2, 999, ztype=api.ZoneType.CONSTANT), _zone(2, 999, fault=1)]
    assert api.favourite_target_reached(fav, zones)


def test_favourite_target_reached_ignores_zones_beyond_favourite() -> None:
    # System has more zones than the favourite defines - don't over-compare.
    assert api.favourite_target_reached(_fav((3, 2100)), [_zone(3, 2100), _zone(2, 0)])


def _named(name: str, mode: int = 3, ztype: int = 3) -> dict:
    return {"Name": name, "Mode": mode, "Setpoint": 2000, "ZoneType": ztype}


def test_favourite_zones_with_changes_one_zone_and_pads_to_14() -> None:
    fav = _fav((3, 2000), (2, 2300), (3, 1900))
    zones = api.favourite_zones_with(fav, 2, api.ZoneMode.CLOSE, None)
    assert len(zones) == api.FAVOURITE_ZONE_SLOTS
    assert zones[:3] == [
        {"Mode": 3, "Setpoint": 2000},
        {"Mode": 2, "Setpoint": 2300},
        {"Mode": 2, "Setpoint": 1900},  # setpoint kept when not given
    ]
    assert zones[3] == {"Mode": 2, "Setpoint": 2300}


def test_favourite_zones_with_sets_setpoint() -> None:
    zones = api.favourite_zones_with(_fav((2, 2300)), 0, api.ZoneMode.AUTO, 2150)
    assert zones[0] == {"Mode": 3, "Setpoint": 2150}


@pytest.mark.parametrize(
    ("mode", "setpoint", "index"),
    [
        (api.ZoneMode.OVERRIDE, None, 0),  # not a favourite zone mode
        (api.ZoneMode.AUTO, 1400, 0),  # below 15.0
        (api.ZoneMode.AUTO, 3050, 0),  # above 30.0
        (api.ZoneMode.AUTO, 2025, 0),  # not a 0.5 step
        (api.ZoneMode.OPEN, None, 14),  # beyond the 14 slots
    ],
)
def test_favourite_zones_with_rejects_invalid(mode, setpoint, index) -> None:
    with pytest.raises(ValueError):
        api.favourite_zones_with(_fav((3, 2000)), index, mode, setpoint)


def test_favourite_zones_with_leaves_the_stored_favourite_alone() -> None:
    fav = _fav((3, 2000))
    api.favourite_zones_with(fav, 0, api.ZoneMode.CLOSE, None)
    assert fav == _fav((3, 2000))


def test_describe_favourite_zones() -> None:
    fav = _fav((3, 2000), (2, 2300), (1, 2300), (2, 2300), (0, 2300))
    zones = [
        _named("Living\x00\xff"),
        _named("Rumpus"),
        _named("Laundry", ztype=1),
        _named("Bypass", ztype=2),
        _named(""),
    ]
    assert api.describe_favourite_zones(fav, zones) == {
        "Living": "auto 20.0",
        "Rumpus": "close",
        "Laundry": "open",
        "Zone 5": "unset",
    }


def test_plan_favourite_zones_applies_healthy() -> None:
    plan = api.plan_favourite_zones(_fav((3, 2100), (2, 2300)), [_zone(2, 0), _zone(3, 0)])
    assert plan == [
        api.ZoneApply(index=0, mode=3, setpoint=2100, defer=False),
        api.ZoneApply(index=1, mode=2, setpoint=None, defer=False),
    ]


def test_plan_favourite_zones_defers_faulted_climate_zone() -> None:
    # An Auto target needs the sensor - a faulted sensor means defer it.
    plan = api.plan_favourite_zones(_fav((3, 2100)), [_zone(2, 0, fault=1)])
    assert plan == [api.ZoneApply(index=0, mode=3, setpoint=2100, defer=True)]


def test_plan_favourite_zones_applies_faulted_zone_when_target_needs_no_sensor() -> None:
    # Close/Open targets don't need the sensor, so still apply a faulted zone.
    plan = api.plan_favourite_zones(_fav((2, 2300)), [_zone(3, 0, fault=1)])
    assert plan == [api.ZoneApply(index=0, mode=2, setpoint=None, defer=False)]


def test_plan_favourite_zones_skips_constant() -> None:
    zones = [_zone(3, 0, ztype=api.ZoneType.CONSTANT), _zone(3, 0)]
    plan = api.plan_favourite_zones(_fav((3, 2100), (3, 2100)), zones)
    assert [p.index for p in plan] == [1]


def test_favourite_mismatches_reports_reasons() -> None:
    fav = _fav((3, 2100), (3, 2100), (2, 2300), (3, 2100))
    zones = [
        _zone(3, 2100),  # match
        _zone(2, 2100),  # mode mismatch
        _zone(1, 999),  # close target but open -> mode mismatch (setpoint n/a)
        _zone(3, 2000, fault=1),  # faulted -> can't verify
    ]
    assert api.favourite_mismatches(fav, zones) == [
        {"zone": 1, "reason": "mode", "want": 3, "got": 2},
        {"zone": 2, "reason": "mode", "want": 2, "got": 1},
        {"zone": 3, "reason": "sensor_fault"},
    ]


def test_favourite_mismatches_reports_setpoint() -> None:
    assert api.favourite_mismatches(_fav((3, 2100)), [_zone(3, 2000)]) == [
        {"zone": 0, "reason": "setpoint", "want": 2100, "got": 2000}
    ]


def test_favourite_mismatches_empty_when_applied() -> None:
    assert api.favourite_mismatches(_fav((3, 2100)), [_zone(3, 2100)]) == []


def _target(mode: int, setpoint: int | None, **kw) -> api.ZoneTarget:
    return api.ZoneTarget(mode=mode, setpoint=setpoint, expires=10_000, **kw)


def _step(target: api.ZoneTarget, zone: dict, now: float = 100) -> api.TargetStep:
    return api.next_target_step(target, zone, now, resend_after=60, max_sends=3)


AUTO, CLOSE, OPEN = api.ZoneMode.AUTO, api.ZoneMode.CLOSE, api.ZoneMode.OPEN
S = api.TargetStep


def test_target_setpoint_waits_for_climate_mode() -> None:
    # 28 Sep 2026: Overnight opened the closed rear bedroom (stored 22C) to
    # Auto 16.5C. The setpoint sent straight after the mode was discarded, and
    # the room heated to 22 all night. The setpoint must follow the mode.
    target = _target(AUTO, 1650, mode_sent=100)
    assert _step(target, _zone(CLOSE, 2200), now=102) is S.WAIT  # still switching
    assert _step(target, _zone(AUTO, 2200), now=130) is S.SEND_SETPOINT
    target.setpoint_sent = 130
    assert _step(target, _zone(AUTO, 2200), now=140) is S.WAIT
    assert _step(target, _zone(AUTO, 1650), now=160) is S.REACHED


def test_target_never_sends_a_setpoint_to_a_closed_zone() -> None:
    # A setpoint sent to a closed zone opens it at its OLD setpoint.
    target = _target(AUTO, 1650)
    assert _step(target, _zone(CLOSE, 2200)) is S.SEND_MODE


def test_target_waits_out_a_sensor_fault_then_finishes() -> None:
    # The controller reports a faulted zone as closed; on recovery it resumes
    # its own remembered setpoint, which we then correct.
    target = _target(AUTO, 1700)
    assert _step(target, _zone(CLOSE, 1900, fault=1), now=100) is S.WAIT
    assert _step(target, _zone(CLOSE, 1900, fault=1), now=5000) is S.WAIT
    assert target.waited_for_sensor
    assert _step(target, _zone(AUTO, 1900), now=5030) is S.SEND_SETPOINT


def test_target_not_confirmed_while_sensor_faulted() -> None:
    # A faulted zone reads closed even when the controller will reopen it on
    # recovery - so a close target isn't confirmed until the sensor is back.
    target = _target(CLOSE, None)
    assert _step(target, _zone(CLOSE, 2300, fault=1)) is S.WAIT
    assert _step(target, _zone(CLOSE, 2300)) is S.REACHED


def test_target_close_ignores_setpoint() -> None:
    assert _step(_target(CLOSE, None), _zone(CLOSE, 2200)) is S.REACHED


def test_target_abandoned_when_zone_changed_elsewhere() -> None:
    # Someone closes the zone from the app / wall controller: their call wins.
    target = _target(AUTO, 1650, mode_sent=100, setpoint_sent=100)
    assert _step(target, _zone(AUTO, 2200), now=110) is S.WAIT
    assert _step(target, _zone(CLOSE, 2200), now=140) is S.OVERRIDDEN

    # ...or sets a different temperature.
    target = _target(AUTO, 1650, mode_sent=100, setpoint_sent=100)
    assert _step(target, _zone(AUTO, 2200), now=110) is S.WAIT
    assert _step(target, _zone(AUTO, 2000), now=140) is S.OVERRIDDEN


def test_target_progress_is_not_an_override() -> None:
    # The mode moving onto the target is progress, not someone else's change.
    target = _target(AUTO, 1650, mode_sent=100)
    assert _step(target, _zone(CLOSE, 2200), now=110) is S.WAIT
    assert _step(target, _zone(AUTO, 2200), now=140) is S.SEND_SETPOINT


def test_target_no_override_check_across_a_sensor_fault() -> None:
    # Fault forces the zone closed and recovery reopens it - neither is a
    # human change.
    target = _target(AUTO, 1650, mode_sent=100, setpoint_sent=100)
    assert _step(target, _zone(AUTO, 2200), now=110) is S.WAIT
    assert _step(target, _zone(CLOSE, 2200, fault=1), now=140) is S.WAIT
    assert _step(target, _zone(OPEN, 2200), now=170) is S.SEND_MODE


def test_target_resend_is_spaced() -> None:
    target = _target(OPEN, None, mode_sent=100)
    assert _step(target, _zone(CLOSE, 0), now=130) is S.WAIT
    assert _step(target, _zone(CLOSE, 0), now=160) is S.SEND_MODE


def test_target_gives_up_after_max_sends() -> None:
    target = _target(OPEN, None, sends=3)
    assert _step(target, _zone(CLOSE, 0)) is S.EXHAUSTED


def test_target_expires() -> None:
    target = _target(AUTO, 1650)
    assert _step(target, _zone(CLOSE, 2200, fault=1), now=10_000) is S.EXPIRED


def test_enums_match_official_spec() -> None:
    assert int(api.SysMode.COOL) == 1
    assert int(api.SysMode.AUTO) == 5
    assert int(api.SysFan.AUTO) == 4
    assert int(api.SysFan.TOP) == 5
    assert int(api.ZoneMode.OPEN) == 1
    assert int(api.ZoneMode.CLOSE) == 2
    assert int(api.ZoneMode.AUTO) == 3
    assert int(api.ZoneType.AUTO) == 3


# --- mock bridge -----------------------------------------------------------

UID = "000013170"

# Real firmware pads fixed-size string buffers with NUL + 0xFF bytes and the
# body is not valid UTF-8 - this reproduces the decode bug found in the field.
SYSTEM_BODY = (
    b'{"AirStreamDeviceUId":"000013170","DeviceType":"ASH",'
    b'"SystemV2":{"SysOn":1,"SysMode":1,"SysFan":2,"Setpoint":2250,'
    b'"Temp":2380,"Supply":1520,"NoOfZones":2,"SleepTimer":0,'
    b'"Tag1":"My House\x00\xff\xff\xff\xff"}}'
)
ZONE_BODIES = [
    (
        b'{"AirStreamDeviceUId":"000013170","DeviceType":"ASH",'
        b'"ZonesV2":{"Index":0,"Name":"Living\x00\xff\xff\xff\xff\xff\xff",'
        b'"ZoneType":3,"Mode":3,"Setpoint":2200,"Temp":2310,"SensorFault":0}}'
    ),
    (
        b'{"AirStreamDeviceUId":"000013170","DeviceType":"ASH",'
        b'"ZonesV2":{"Index":1,"Name":"Garage\x00\xff\xff\xff\xff\xff\xff",'
        b'"ZoneType":1,"Mode":2,"Setpoint":0,"Temp":0,"SensorFault":0}}'
    ),
]
# Favourite 0 is a configured scene; favourite 1 is an unused slot (empty
# name, per the official Schedule reference datagram).
FAVOURITE_BODIES = [
    (
        b'{"AirStreamDeviceUId":"000013170","DeviceType":"ASH",'
        b'"SchedulesV2":{"Index":0,"Name":"Movie Night\x00\xff\xff\xff",'
        b'"Enabled":0,"Mode":1,"Fan":2,"StartH":31,"StartM":63,'
        b'"StopH":31,"StopM":63}}'
    ),
    (
        b'{"AirStreamDeviceUId":"000013170","DeviceType":"ASH",'
        b'"SchedulesV2":{"Index":1,"Name":"\x00\xff\xff\xff\xff\xff\xff\xff",'
        b'"Enabled":0,"Mode":0,"Fan":0,"StartH":31,"StartM":63,'
        b'"StopH":31,"StopM":63}}'
    ),
]


FIRMWARE_BODY = (
    b'{"AirStreamDeviceUId":"000013170","DeviceType":"ASH",'
    b'"Fmw":"COCBH-4F5 4.36 (000013170),CR 3.23,C225-1P9 3.80,CEXT 1.5,C325 1.4"}'
)


class MockBridge:
    """A fake iZone bridge with firmware-realistic quirks."""

    def __init__(
        self,
        command_reply: bytes | list[bytes] = b"{OK}",
        command_fail_times: int = 0,
        system_bodies: list[bytes] | None = None,
    ) -> None:
        # System replies, consumed one per request, holding the last entry.
        self._system_bodies = list(system_bodies) if system_bodies else None
        # Real bridges reply '{OK}', not the documented bare 'OK'. A list
        # is consumed one reply per command call, holding the last entry
        # once exhausted (for simulating BUSY-then-OK sequences).
        self._replies = (
            list(command_reply) if isinstance(command_reply, list) else None
        )
        self.command_reply = command_reply
        # Return HTTP 503 for the first N command calls, to simulate the
        # bridge transiently dropping requests.
        self._command_fail_times = command_fail_times
        self.commands: list[dict] = []
        self.command_calls = 0
        app = web.Application()
        app.router.add_post("/iZoneRequestV2", self._request)
        app.router.add_post("/iZoneCommandV2", self._command)
        self.server = TestServer(app)

    async def _request(self, request: web.Request) -> web.Response:
        query = (await request.json())["iZoneV2Request"]
        if query["Type"] == api.REQUEST_SYSTEM and self._system_bodies:
            bodies = self._system_bodies
            body = bodies.pop(0) if len(bodies) > 1 else bodies[0]
        elif query["Type"] == api.REQUEST_SYSTEM:
            body = SYSTEM_BODY
        elif query["Type"] == api.REQUEST_ZONE:
            body = ZONE_BODIES[query["No"]]
        elif query["Type"] == api.REQUEST_SCHEDULE:
            body = FAVOURITE_BODIES[query["No"]]
        elif query["Type"] == api.REQUEST_FIRMWARE:
            body = FIRMWARE_BODY
        else:
            return web.Response(text="InvalidRequest")
        return web.Response(body=body, content_type="application/json")

    async def _command(self, request: web.Request) -> web.Response:
        self.command_calls += 1
        if self._command_fail_times > 0:
            self._command_fail_times -= 1
            return web.Response(status=503)
        assert request.content_type == "application/json"
        self.commands.append(await request.json())
        if self._replies is not None:
            reply = self._replies.pop(0) if len(self._replies) > 1 else self._replies[0]
            return web.Response(body=reply)
        return web.Response(body=self.command_reply)

    @property
    def host(self) -> str:
        return f"{self.server.host}:{self.server.port}"


@pytest.fixture
async def bridge():
    mock = MockBridge()
    await mock.server.start_server()
    yield mock
    await mock.server.close()


async def test_get_firmware(bridge: MockBridge) -> None:
    async with ClientSession() as session:
        client = api.IZoneApi(session, bridge.host)
        assert await client.async_get_firmware() == {
            "COCBH-4F5": "4.36", "CR": "3.23", "C225-1P9": "3.80", "CEXT": "1.5", "C325": "1.4"}


async def test_query_decodes_non_utf8_body(bridge: MockBridge) -> None:
    async with ClientSession() as session:
        client = api.IZoneApi(session, bridge.host)
        system = await client.async_get_system()
        assert system["AirStreamDeviceUId"] == UID
        assert system["SystemV2"]["Setpoint"] == 2250

        zone = await client.async_get_zone(0)
        assert api.clean_string(zone["Name"]) == "Living"
        assert zone["ZoneType"] == api.ZoneType.AUTO

        favourite = await client.async_get_favourite(0)
        assert api.clean_string(favourite["Name"]) == "Movie Night"
        empty_slot = await client.async_get_favourite(1)
        assert api.clean_string(empty_slot["Name"]) == ""


async def test_execute_favourite_sends_one_based_index(bridge: MockBridge) -> None:
    async with ClientSession() as session:
        client = api.IZoneApi(session, bridge.host)
        await client.async_execute_favourite(0)
        await client.async_execute_favourite(8)
    assert bridge.commands == [{"FavouriteSet": 1}, {"FavouriteSet": 9}]


async def test_commands_match_official_spec(bridge: MockBridge) -> None:
    async with ClientSession() as session:
        client = api.IZoneApi(session, bridge.host)
        await client.async_set_system_on(True)
        await client.async_set_system_mode(api.SysMode.COOL)
        await client.async_set_system_fan(api.SysFan.AUTO)
        await client.async_set_system_setpoint(22.5)
        await client.async_set_zone_mode(1, api.ZoneMode.OPEN)
        await client.async_set_zone_setpoint(0, 21.0)
        await client.async_set_sleep_timer(60)
        await client.async_set_isave(True)
        await client.async_set_zone_min_air(0, 20)
        await client.async_set_zone_max_air(0, 90)
    assert bridge.commands == [
        {"SysOn": 1},
        {"SysMode": 1},
        {"SysFan": 4},
        {"SysSetpoint": 2250},
        {"ZoneMode": {"Index": 1, "Mode": 1}},
        {"ZoneSetpoint": {"Index": 0, "Setpoint": 2100}},
        {"SysSleepTimer": 60},
        {"iSaveOn": 1},
        {"ZoneMinAir": {"Index": 0, "MinAir": 20}},
        {"ZoneMaxAir": {"Index": 0, "MaxAir": 90}},
    ]

@pytest.mark.parametrize("reply", [b"{ERROR}", b""])
async def test_favourite_edit_failures_stay_out_of_bridge_health(reply: bytes) -> None:
    mock = MockBridge(command_reply=reply)
    await mock.server.start_server()
    results: list[bool] = []
    try:
        async with ClientSession() as session:
            client = api.IZoneApi(session, mock.host)
            client.on_command_result = results.append
            with pytest.raises(api.IZoneError):
                await client.async_set_favourite_fan(1, api.SysFan.HIGH)
            with pytest.raises(api.IZoneError):
                await client.async_set_favourite_mode(1, api.SysMode.HEAT)
            with pytest.raises(api.IZoneError):
                await client.async_set_favourite_zones(1, [])
    finally:
        await mock.server.close()
    assert results == []


async def test_favourite_edit_commands_match_official_spec(bridge: MockBridge) -> None:
    zones = api.favourite_zones_with(_fav((3, 2000)), 0, api.ZoneMode.CLOSE, None)
    async with ClientSession() as session:
        client = api.IZoneApi(session, bridge.host)
        await client.async_set_favourite_zones(1, zones)
        await client.async_set_favourite_fan(1, api.SysFan.HIGH)
        await client.async_set_favourite_fan(1, 0)
        await client.async_set_favourite_mode(8, api.SysMode.HEAT)
    assert bridge.commands == [
        {"SchedZones": {"Index": 1, "Zones": zones}},
        {"SchedAcFan": {"Index": 1, "Fan": 3}},
        {"SchedAcFan": {"Index": 1, "Fan": 0}},
        {"SchedAcMode": {"Index": 8, "Mode": 2}},
    ]



@pytest.mark.parametrize("reply", [b"OK", b"{OK}", b'"OK"', b" OK \r\n"])
async def test_command_accepts_ok_variants(reply: bytes) -> None:
    mock = MockBridge(command_reply=reply)
    await mock.server.start_server()
    try:
        async with ClientSession() as session:
            client = api.IZoneApi(session, mock.host)
            await client.async_command({"SysOn": 1})  # must not raise
    finally:
        await mock.server.close()


@pytest.mark.parametrize(
    "reply", [b"InvalidRequest", b"Error", b"UserNotAllowed", b""]
)
async def test_command_rejects_errors(reply: bytes) -> None:
    mock = MockBridge(command_reply=reply)
    await mock.server.start_server()
    try:
        async with ClientSession() as session:
            client = api.IZoneApi(session, mock.host)
            with pytest.raises(api.IZoneCommandError):
                await client.async_command({"SysOn": 1})
    finally:
        await mock.server.close()


async def test_command_retries_through_busy_then_succeeds(monkeypatch) -> None:
    monkeypatch.setattr(api, "COMMAND_BUSY_DELAYS", (0, 0, 0, 0, 0))
    mock = MockBridge(command_reply=[b"{BUSY}", b"{BUSY}", b"{OK}"])
    await mock.server.start_server()
    try:
        async with ClientSession() as session:
            client = api.IZoneApi(session, mock.host)
            await client.async_command({"ZoneMode": {"Index": 1, "Mode": 3}})
        assert len(mock.commands) == 3
    finally:
        await mock.server.close()


async def test_command_raises_busy_error_after_exhausting_retries(monkeypatch) -> None:
    monkeypatch.setattr(api, "COMMAND_BUSY_DELAYS", (0,) * api.COMMAND_BUSY_RETRIES)
    mock = MockBridge(command_reply=b"{BUSY}")
    await mock.server.start_server()
    try:
        async with ClientSession() as session:
            client = api.IZoneApi(session, mock.host)
            with pytest.raises(api.IZoneBusyError):
                await client.async_command({"ZoneMode": {"Index": 1, "Mode": 3}})
        assert isinstance(api.IZoneBusyError("x"), api.IZoneCommandError)
        assert len(mock.commands) == api.COMMAND_BUSY_RETRIES + 1
    finally:
        await mock.server.close()


async def test_command_result_callback_reports_success(bridge: MockBridge) -> None:
    results: list[bool] = []
    async with ClientSession() as session:
        client = api.IZoneApi(session, bridge.host)
        client.on_command_result = results.append
        await client.async_command({"SysOn": 1})
    assert results == [True]


async def test_command_result_callback_reports_busy_failure(monkeypatch) -> None:
    monkeypatch.setattr(api, "COMMAND_BUSY_DELAYS", (0,) * api.COMMAND_BUSY_RETRIES)
    results: list[bool] = []
    mock = MockBridge(command_reply=b"{BUSY}")
    await mock.server.start_server()
    try:
        async with ClientSession() as session:
            client = api.IZoneApi(session, mock.host)
            client.on_command_result = results.append
            with pytest.raises(api.IZoneBusyError):
                await client.async_command({"SysOn": 1})
    finally:
        await mock.server.close()
    assert results == [False]


async def test_command_result_callback_reports_connection_failure(monkeypatch) -> None:
    monkeypatch.setattr(api, "CONNECT_RETRY_DELAYS", (0, 0))
    results: list[bool] = []
    async with ClientSession() as session:
        client = api.IZoneApi(session, "127.0.0.1:1")  # nothing listening
        client.on_command_result = results.append
        with pytest.raises(api.IZoneConnectionError):
            await client.async_command({"SysOn": 1})
    assert results == [False]


async def test_post_retries_transient_connection_failure(monkeypatch) -> None:
    monkeypatch.setattr(api, "CONNECT_RETRY_DELAYS", (0, 0))
    # Bridge drops the first request (503), then answers - the retry should
    # ride over it so a single blip doesn't fail the call.
    mock = MockBridge(command_fail_times=1)
    await mock.server.start_server()
    try:
        async with ClientSession() as session:
            client = api.IZoneApi(session, mock.host)
            await client.async_command({"SysOn": 1})  # must not raise
        assert mock.command_calls == 2  # one failure + one success
    finally:
        await mock.server.close()


async def test_connection_error_raises(monkeypatch) -> None:
    monkeypatch.setattr(api, "CONNECT_RETRY_DELAYS", (0, 0))
    async with ClientSession() as session:
        client = api.IZoneApi(session, "127.0.0.1:1")  # nothing listening
        with pytest.raises(api.IZoneConnectionError):
            await client.async_get_system()


def test_err_str_falls_back_to_type_name() -> None:
    # asyncio.TimeoutError stringifies to '' - the cause of the empty
    # "Error talking to iZone bridge:" log lines seen in the field.
    assert api._err_str(TimeoutError()) == "TimeoutError"
    assert api._err_str(ValueError("boom")) == "boom"
    assert api._err_str(None) == "unknown error"


async def test_commands_are_paced_but_reads_are_not(
    bridge: MockBridge, monkeypatch
) -> None:
    monkeypatch.setattr(api, "COMMAND_SETTLE_DELAY", 0.05)
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(api.asyncio, "sleep", fake_sleep)
    async with ClientSession() as session:
        client = api.IZoneApi(session, bridge.host)
        await client.async_get_system()  # a read - must not be paced
        assert 0.05 not in sleeps
        await client.async_command({"SysOn": 1})  # a command - must be paced
        assert 0.05 in sleeps


# --- zeroed snapshots and fan speeds ---------------------------------------

# A COCBH-4F5 4.36 bridge (Oct 2026): a paced read while cooling, and the
# zeroed reply it sometimes gives instead, a minute apart.
REAL_SYSTEM = {"SysOn": 1, "SysMode": 1, "SysFan": 4, "Supply": 884, "Setpoint": 2000,
               "Temp": 1454, "NoOfZones": 9, "FanAutoEn": 1, "FanAutoType": 1}
ZEROED_SYSTEM = {"SysOn": 0, "SysMode": 0, "SysFan": 0, "Supply": 0, "Setpoint": 0,
                 "Temp": 0, "NoOfZones": 9, "FanAutoEn": 1, "FanAutoType": 1}


def test_system_snapshot_valid() -> None:
    assert api.system_snapshot_valid(REAL_SYSTEM)
    assert not api.system_snapshot_valid(ZEROED_SYSTEM)
    # A real "off" keeps its mode and fan, so it still counts as real data
    assert api.system_snapshot_valid({**REAL_SYSTEM, "SysOn": 0})
    assert not api.system_snapshot_valid({**REAL_SYSTEM, "SysFan": 0})
    assert not api.system_snapshot_valid({})


def test_favourite_valid() -> None:
    assert api.favourite_valid(_fav((3, 2200), (2, 2300), (3, 1650)))
    assert api.favourite_valid(_fav((2, 2300), (2, 2300)))
    # Just after a bridge restart: every zone in Auto at setpoint 0
    assert not api.favourite_valid(_fav(*[(3, 0)] * 14))
    assert not api.favourite_valid(_fav(*[(0, 0)] * 14))
    # One blank climate zone is enough to distrust the reply
    assert not api.favourite_valid(_fav((3, 2200), (3, 0)))
    # A closed zone's setpoint isn't used, so it doesn't matter
    assert api.favourite_valid(_fav((3, 2200), (2, 0)))


def test_zone_snapshot_valid() -> None:
    assert api.zone_snapshot_valid({"Index": 0, "Mode": 3, "Setpoint": 2200})
    assert api.zone_snapshot_valid({"Index": 6, "Mode": 2, "Setpoint": 2200})
    assert not api.zone_snapshot_valid({"Index": 0, "Mode": 0, "Setpoint": 2200, "Temp": 0})
    assert not api.zone_snapshot_valid({"Index": 0})


@pytest.mark.parametrize(
    ("zone", "expected"),
    [
        ({"ZoneType": 3, "ConstClimate": 0}, True),  # temperature-controlled
        # Verbatim fields from a constant "Kitchen" zone set up with climate
        # control: the iZone app shows it a setpoint like any other zone (Oct 2026)
        ({"ZoneType": 2, "SensType": 3, "Mode": 3, "Setpoint": 2200, "Const": 0,
          "ConstA": 1, "ConstClimate": 1}, True),
        ({"ZoneType": 2, "ConstClimate": 0}, False),  # plain constant (bypass) zone
        ({"ZoneType": 2}, False),
        ({"ZoneType": 1, "ConstClimate": 1}, False),  # open/close
        ({}, False),
    ],
)
def test_is_climate_zone(zone, expected) -> None:
    assert api.is_climate_zone(zone) is expected



def test_constant_zone_attributes() -> None:
    assert api.constant_zone_attributes({"ZoneType": 2, "ConstA": 1}) == {
        "constant_zone": True,
        "constant_active": True,
    }
    assert api.constant_zone_attributes({"ZoneType": 2, "ConstA": 0}) == {
        "constant_zone": True,
        "constant_active": False,
    }
    assert api.constant_zone_attributes({"ZoneType": 2}) == {
        "constant_zone": True,
        "constant_active": False,
    }
    assert api.constant_zone_attributes({"ZoneType": 3, "ConstA": 1}) == {}
    assert api.constant_zone_attributes({}) == {}


F = api.SysFan


@pytest.mark.parametrize(
    ("auto_en", "auto_type", "expected"),
    [
        (1, 1, [F.LOW, F.MED, F.HIGH, F.AUTO]),  # 3-speed, as on the bridge above
        (1, 0, [F.LOW, F.HIGH, F.AUTO]),  # 2-speed
        (1, 2, [F.LOW, F.MED, F.HIGH, F.AUTO]),  # variable speed
        (1, 3, [F.LOW, F.MED, F.HIGH, F.TOP, F.AUTO]),  # 4-speed
        (1, 9, list(F)),  # unknown type: every speed
        (0, 3, [F.LOW, F.MED, F.HIGH]),  # fan auto disabled
        (None, None, [F.LOW, F.MED, F.HIGH]),
    ],
)
def test_allowed_fans(auto_en, auto_type, expected) -> None:
    system = {"FanAutoEn": auto_en, "FanAutoType": auto_type}
    assert api.allowed_fans(system) == expected


def _system_with(warnings: str, mode: int = 1, fan: int = 2) -> bytes:
    return json.dumps(
        {
            "AirStreamDeviceUId": "000013170",
            "SystemV2": {"SysMode": mode, "SysFan": fan, "Warnings": warnings},
        }
    ).encode()


async def _reset_filter(mock: MockBridge, monkeypatch) -> tuple[bool, list[bool]]:
    monkeypatch.setattr(api, "FILTER_RESET_SETTLE", 0)
    results: list[bool] = []
    await mock.server.start_server()
    try:
        async with ClientSession() as session:
            client = api.IZoneApi(session, mock.host)
            client.on_command_result = results.append
            cleared = await client.async_reset_filter_warning()
    finally:
        await mock.server.close()
    return cleared, results


async def test_filter_reset_judged_by_read_back_not_reply(monkeypatch) -> None:
    # The real controller clears the warning but replies with nothing.
    mock = MockBridge(command_reply=b"", system_bodies=[_system_with("none")])
    cleared, results = await _reset_filter(mock, monkeypatch)
    assert cleared
    assert mock.commands == [{"WarningReset": "filter"}]
    assert results == []  # not counted against bridge health


async def test_filter_reset_reports_warning_still_on(monkeypatch) -> None:
    mock = MockBridge(command_reply=b"{OK}", system_bodies=[_system_with("filter")])
    cleared, _ = await _reset_filter(mock, monkeypatch)
    assert not cleared


async def test_filter_reset_skips_zeroed_snapshots(monkeypatch) -> None:
    mock = MockBridge(
        command_reply=b"{ERROR}",
        system_bodies=[_system_with("", mode=0, fan=0), _system_with("filter")],
    )
    cleared, _ = await _reset_filter(mock, monkeypatch)
    assert not cleared


async def test_filter_reset_gives_up_on_only_zeroed_snapshots(monkeypatch) -> None:
    mock = MockBridge(system_bodies=[_system_with("", mode=0, fan=0)])
    with pytest.raises(api.IZoneError):
        await _reset_filter(mock, monkeypatch)


async def test_command_retries_through_error_then_succeeds() -> None:
    mock = MockBridge(command_reply=[b"{ERROR}", b"{ERROR}", b"{OK}"])
    await mock.server.start_server()
    results: list[bool] = []
    try:
        async with ClientSession() as session:
            client = api.IZoneApi(session, mock.host)
            client.on_command_result = results.append
            await client.async_set_zone_setpoint(1, 21.0)
        assert len(mock.commands) == 3
    finally:
        await mock.server.close()
    # Recovered within its retries, so it isn't a failure for bridge health.
    assert results == [True]


async def test_command_gives_up_after_error_retries() -> None:
    mock = MockBridge(command_reply=b"{ERROR}")
    await mock.server.start_server()
    results: list[bool] = []
    try:
        async with ClientSession() as session:
            client = api.IZoneApi(session, mock.host)
            client.on_command_result = results.append
            with pytest.raises(api.IZoneCommandError):
                await client.async_command({"SysOn": 1})
        assert len(mock.commands) == 1 + api.COMMAND_ERROR_RETRIES
    finally:
        await mock.server.close()
    assert results == [False]


async def test_favourite_edits_do_not_retry_error() -> None:
    mock = MockBridge(command_reply=b"{ERROR}")
    await mock.server.start_server()
    try:
        async with ClientSession() as session:
            client = api.IZoneApi(session, mock.host)
            with pytest.raises(api.IZoneCommandError):
                await client.async_set_favourite_fan(1, api.SysFan.HIGH)
        assert len(mock.commands) == 1
    finally:
        await mock.server.close()


async def test_busy_and_error_retries_are_counted_separately(monkeypatch) -> None:
    monkeypatch.setattr(api, "COMMAND_BUSY_DELAYS", (0, 0, 0, 0, 0, 0))
    mock = MockBridge(
        command_reply=[b"{BUSY}", b"{ERROR}", b"{BUSY}", b"{ERROR}", b"{OK}"]
    )
    await mock.server.start_server()
    try:
        async with ClientSession() as session:
            client = api.IZoneApi(session, mock.host)
            await client.async_command({"ZoneMode": {"Index": 1, "Mode": 3}})
        assert len(mock.commands) == 5
    finally:
        await mock.server.close()

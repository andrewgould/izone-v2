"""Local API client for iZone bridges speaking the V2 JSON API.

Implements the API documented on the iZone Developer Portal
(https://developer.izone.com.au/) and in iZone_JSON_datastrings.h v1.41:

- Discovery:     UDP broadcast ``IASD`` to 255.255.255.255:12107.
                 Bridges reply ``ASPort_12107,Mac_<uid>,IP_<addr>,iZoneV2,...``
- Query:         ``POST http://<bridge>/iZoneRequestV2`` with
                 ``{"iZoneV2Request": {"Type": t, "No": n, "No1": 0}}``
- Control:       ``POST http://<bridge>/iZoneCommandV2`` with the command
                 object, e.g. ``{"SysOn": 1}``. The bridge replies ``OK``.
- Notifications: the bridge broadcasts content-free ``iZoneChanged_System`` /
                 ``iZoneChanged_Zones`` / ``iZoneChanged_Schedules`` strings on
                 UDP port 7005. In a controlled test a real state change
                 triggered an (all-category) broadcast ~2-3s later while a no-op
                 command triggered none - i.e. change-driven, though routine
                 sensor-reading updates make them arrive roughly every ~60s in
                 passive capture. Treated as a debounced "poll now" nudge; the
                 HTTP poll is the fallback source of truth.

All temperatures on the wire are degrees Celsius multiplied by 100.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

DISCOVERY_MSG = b"IASD"
DISCOVERY_PORT = 12107
NOTIFICATION_PORT = 7005
NOTIFICATION_PREFIX = b"iZoneChanged"

REQUEST_TIMEOUT = 10.0

# Retry behaviour for '{BUSY}' command replies (bridge still actuating a
# previous command, e.g. a damper motor). Delays are spaced out rather than
# tight-looped since BUSY tends to clear after the physical actuation
# finishes, not immediately.
COMMAND_BUSY_RETRIES = 6
COMMAND_BUSY_DELAYS = (0.5, 1.0, 2.0, 3.0, 5.0, 8.0)

# Retry behaviour for '{ERROR}' command replies. The controller sometimes
# answers {ERROR} to an ordinary, valid zone command and accepts the identical
# command a little later (seen on a COCBH-4F5 hub, firmware 4.39). So {ERROR}
# is retried a few times, further apart than BUSY, before the command counts
# as failed. Favourite edits and the filter reset opt out:
# {ERROR} there is expected and handled by their own read-back.
COMMAND_ERROR_RETRIES = 3
COMMAND_ERROR_DELAYS = (2.0, 5.0, 10.0)

# Retry behaviour for transient connection failures (timeout / reset /
# refused). The bridge is a single-connection embedded server that
# intermittently drops requests, especially right after a command while it
# is actuating dampers - a single dropped poll shouldn't knock every entity
# offline, so give it a couple of quick retries first.
CONNECT_RETRIES = 2
CONNECT_RETRY_DELAYS = (0.5, 1.5)

# HTTP endpoints.
REQUEST_ENDPOINT = "iZoneRequestV2"
COMMAND_ENDPOINT = "iZoneCommandV2"

# Settle time held (with the request lock) after each command, so a burst of
# commands - e.g. an HA scene setting every zone at once - is paced instead of
# hammering the single-connection controller into a {BUSY} cascade. Reads
# (polls) are not paced.
COMMAND_SETTLE_DELAY = 0.3

# Filter warning reset: wait this long before reading the system back to check
# the warning cleared, and try this many reads (a zeroed reply doesn't count).
FILTER_RESET_SETTLE = 2.0
FILTER_RESET_READS = 3

# iZoneV2Request "Type" values (iZone_JSON_datastrings.h v1.41)
REQUEST_SYSTEM = 1  # -> {"SystemV2": {...}}
REQUEST_ZONE = 2  # "No" = zone index -> {"ZonesV2": {...}}
REQUEST_SCHEDULE = 3  # "No" = favourite index -> {"SchedulesV2": {...}}
# Not in the published spec. Answered by a COCBH-4F5 4.36 hub (Oct 2026):
# {"Fmw": "COCBH-4F5 4.36 (000104158),CR 3.23,C225-1P9 3.80,CEXT 1.5,C325 1.4"}
REQUEST_FIRMWARE = 6

# FavouriteSet accepts 1-9 (wire value = 0-based index + 1); documented on
# https://developer.izone.com.au/docs/reference/schedule/
FAVOURITE_COUNT = 9


class SysMode(IntEnum):
    """SysMode_e - AC unit mode."""

    COOL = 1
    HEAT = 2
    VENT = 3
    DRY = 4
    AUTO = 5
    EXHAUST = 6  # Coolbreeze only (== GasHeat on gas systems)
    PUMP_ONLY = 7  # Coolbreeze only (== ElectricHeat on gas systems)


class SysFan(IntEnum):
    """SysFan_e - AC unit fan speed."""

    LOW = 1
    MED = 2
    HIGH = 3
    AUTO = 4
    TOP = 5


class ZoneType(IntEnum):
    """ZoneType_e - zone configuration."""

    OPEN_CLOSE = 1
    CONSTANT = 2
    AUTO = 3  # temperature (climate) controlled


class ZoneMode(IntEnum):
    """ZoneMode_e - current/commanded zone mode."""

    OPEN = 1
    CLOSE = 2
    AUTO = 3  # climate control
    OVERRIDE = 4
    CONSTANT = 5


# Room sensor types (RoomSensorType_t) we care about
ROOM_SENSOR_WIRELESS = 3  # RoomSensorCRFS - battery powered
ROOM_SENSOR_NONE = 255


def _err_str(err: Exception | None) -> str:
    """A human-readable message for an exception.

    Several exceptions we catch (notably asyncio.TimeoutError) stringify to
    an empty string, which produced useless "Error talking to bridge: "
    log lines - fall back to the class name so the cause is visible.
    """
    if err is None:
        return "unknown error"
    return str(err) or type(err).__name__


def favourite_target_reached(
    favourite: dict[str, Any], zones: list[dict[str, Any]]
) -> bool:
    """True if live zones match a favourite's stored per-zone config.

    Used to confirm a favourite ("scene") actually applied. Compares zone
    Mode for every real zone, plus Setpoint for zones the favourite drives
    in climate (Auto) mode - a closed zone keeps its own setpoint, so
    comparing it there would give false mismatches. Constant/bypass zones
    (controller-managed) and zones reporting a sensor fault (can't be
    verified) are skipped.
    """
    fav_zones = favourite.get("Zones") or []
    for index, zone in enumerate(zones):
        if index >= len(fav_zones):
            break
        if int(zone.get("ZoneType", 0)) == ZoneType.CONSTANT:
            continue
        if zone.get("SensorFault"):
            continue
        target = fav_zones[index]
        target_mode = int(target.get("Mode", -2))
        if int(zone.get("Mode", -1)) != target_mode:
            return False
        if target_mode == ZoneMode.AUTO and int(zone.get("Setpoint", -1)) != int(
            target.get("Setpoint", -2)
        ):
            return False
    return True


@dataclass(frozen=True)
class ZoneApply:
    """One zone's target when applying a favourite ("scene") zone-by-zone.

    `setpoint` is a wire temperature (Celsius x100) and is only meaningful
    for climate (Auto) targets; it is None otherwise. `defer` is True when
    the target needs the zone's sensor (Auto mode) but that sensor is
    currently faulted - such a zone can't be driven now and must be applied
    later, once the sensor recovers.
    """

    index: int
    mode: int
    setpoint: int | None
    defer: bool


def plan_favourite_zones(
    favourite: dict[str, Any], zones: list[dict[str, Any]]
) -> list[ZoneApply]:
    """Per-zone actions that reproduce a favourite without ``FavouriteSet``.

    Used as a fallback when the controller won't apply a favourite as a unit
    because one of its climate zones has a faulted sensor. Constant/bypass
    zones are controller-managed and skipped. Open/Close targets never need a
    sensor, so a faulted zone is still applied for those; only an Auto target
    on a faulted zone is deferred.
    """
    fav_zones = favourite.get("Zones") or []
    plan: list[ZoneApply] = []
    for index, zone in enumerate(zones):
        if index >= len(fav_zones):
            break
        if int(zone.get("ZoneType", 0)) == ZoneType.CONSTANT:
            continue
        mode = int(fav_zones[index].get("Mode", 0))
        if mode not in (ZoneMode.OPEN, ZoneMode.CLOSE, ZoneMode.AUTO):
            continue  # unset / unknown target, leave the zone alone
        is_auto = mode == ZoneMode.AUTO
        setpoint = int(fav_zones[index].get("Setpoint", 0)) if is_auto else None
        defer = is_auto and bool(zone.get("SensorFault"))
        plan.append(ZoneApply(index=index, mode=mode, setpoint=setpoint, defer=defer))
    return plan


# A favourite always carries 14 zone slots on the wire, whatever NoOfZones is.
FAVOURITE_ZONE_SLOTS = 14
# Zone setpoint limits for a favourite (wire units, Celsius x100), per the
# "Set Schedule Zone Settings" spec: 1500-3000 in steps of 50.
FAVOURITE_SETPOINT_MIN = 1500
FAVOURITE_SETPOINT_MAX = 3000
FAVOURITE_SETPOINT_STEP = 50


def favourite_zones_with(
    favourite: dict[str, Any], index: int, mode: int, setpoint: int | None
) -> list[dict[str, int]]:
    """The full 14-zone ``SchedZones`` list with one zone changed.

    ``SchedZones`` replaces every zone of the favourite at once, so the other
    zones are copied from the favourite as stored. ``setpoint`` is a wire
    temperature; None keeps the zone's stored setpoint.
    """
    if mode not in (ZoneMode.OPEN, ZoneMode.CLOSE, ZoneMode.AUTO):
        raise ValueError(f"Favourite zone mode must be open, close or auto, not {mode}")
    stored = favourite.get("Zones") or []
    zones = [
        {
            "Mode": int(z.get("Mode", ZoneMode.CLOSE)),
            "Setpoint": int(z.get("Setpoint", 2300)),
        }
        for z in stored[:FAVOURITE_ZONE_SLOTS]
    ]
    while len(zones) < FAVOURITE_ZONE_SLOTS:
        zones.append({"Mode": int(ZoneMode.CLOSE), "Setpoint": 2300})
    if not 0 <= index < FAVOURITE_ZONE_SLOTS:
        raise ValueError(f"Zone index {index} is outside the favourite's 14 zones")
    if setpoint is None:
        setpoint = zones[index]["Setpoint"]
    if (
        not FAVOURITE_SETPOINT_MIN <= setpoint <= FAVOURITE_SETPOINT_MAX
        or setpoint % FAVOURITE_SETPOINT_STEP
    ):
        raise ValueError(
            f"Favourite zone setpoint must be 15-30° in 0.5° steps, not {setpoint / 100}"
        )
    zones[index] = {"Mode": int(mode), "Setpoint": int(setpoint)}
    return zones


def describe_favourite_zones(
    favourite: dict[str, Any], zones: list[dict[str, Any]]
) -> dict[str, str]:
    """What a favourite does to each real zone, keyed by zone name.

    For the scene's attributes, e.g. ``{"Living": "auto 20.0", "Rumpus":
    "close"}``. Constant/bypass zones are controller-managed and left out.
    """
    fav_zones = favourite.get("Zones") or []
    out: dict[str, str] = {}
    for index, zone in enumerate(zones):
        if index >= len(fav_zones):
            break
        if int(zone.get("ZoneType", 0)) == ZoneType.CONSTANT:
            continue
        name = clean_string(zone.get("Name")) or f"Zone {index + 1}"
        target = fav_zones[index]
        try:
            mode = ZoneMode(int(target.get("Mode", 0)))
        except ValueError:
            out[name] = "unset"
            continue
        if mode == ZoneMode.AUTO:
            out[name] = f"auto {int(target.get('Setpoint', 0)) / 100:.1f}"
        else:
            out[name] = mode.name.lower()
    return out


def favourite_mismatches(
    favourite: dict[str, Any], zones: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Human-readable list of why a favourite isn't (fully) applied.

    A diagnostic companion to :func:`favourite_target_reached`: instead of a
    bare True/False it names each zone that doesn't match and why, so an
    unconfirmed scene can be logged as e.g. "zone 2 sensor_fault, zone 7 mode
    want 3 got 2" rather than a generic warning. Constant zones are skipped.
    """
    fav_zones = favourite.get("Zones") or []
    out: list[dict[str, Any]] = []
    for index, zone in enumerate(zones):
        if index >= len(fav_zones):
            break
        if int(zone.get("ZoneType", 0)) == ZoneType.CONSTANT:
            continue
        if zone.get("SensorFault"):
            out.append({"zone": index, "reason": "sensor_fault"})
            continue
        target = fav_zones[index]
        want_mode = int(target.get("Mode", -2))
        got_mode = int(zone.get("Mode", -1))
        if got_mode != want_mode:
            out.append(
                {"zone": index, "reason": "mode", "want": want_mode, "got": got_mode}
            )
            continue
        if want_mode == ZoneMode.AUTO:
            want_sp = int(target.get("Setpoint", -2))
            got_sp = int(zone.get("Setpoint", -1))
            if got_sp != want_sp:
                out.append(
                    {"zone": index, "reason": "setpoint", "want": want_sp, "got": got_sp}
                )
    return out


class TargetStep(StrEnum):
    """What to do next for one pending zone target (see :func:`next_target_step`)."""

    WAIT = "wait"
    SEND_MODE = "send_mode"
    SEND_SETPOINT = "send_setpoint"
    REACHED = "reached"
    OVERRIDDEN = "overridden"
    EXPIRED = "expired"
    EXHAUSTED = "exhausted"


@dataclass
class ZoneTarget:
    """A zone state we asked for and keep working towards until it's confirmed.

    The controller regularly accepts a command with ``{OK}`` and then doesn't
    act on it, and a zone whose wireless sensor has dropped out can't take a
    climate target at all until the sensor comes back. So a target outlives
    the command that set it: every poll compares it with the zone and re-sends
    whatever part is still missing.

    `setpoint` is a wire temperature (Celsius x100) and only meaningful for an
    Auto target. `mode_sent` / `setpoint_sent` are monotonic times of the last
    send of each part (None = never), `sends` counts re-sends, and `last_seen`
    is the zone's (mode, setpoint) at the previous fault-free poll - used to
    notice someone else changing the zone.
    """

    mode: int
    setpoint: int | None
    expires: float
    source: str = ""
    mode_sent: float | None = None
    setpoint_sent: float | None = None
    sends: int = 0
    last_seen: tuple[int, int] | None = None
    waited_for_sensor: bool = False


def next_target_step(
    target: ZoneTarget,
    zone: dict[str, Any],
    now: float,
    *,
    resend_after: float,
    max_sends: int,
) -> TargetStep:
    """Decide the next step towards a pending zone target.

    Updates ``target.last_seen`` / ``target.waited_for_sensor`` as a side
    effect; the caller performs any send and records it on the target.

    Rules, learned on real hardware:

    - A zone with a faulted sensor is reported as Close by the controller and
      resumes its *own* remembered mode/setpoint once the sensor comes back -
      so while faulted, neither confirm nor send; judge it after recovery.
    - A setpoint sent to a zone that isn't under climate control is thrown
      away (the controller just switches the zone to Auto at its old
      setpoint). So the mode always goes first, and the setpoint is only sent
      once the zone reads back as Auto.
    - A field that changes to something other than the target means someone
      else (the app, the wall controller) changed the zone: their newer intent
      wins and the target is abandoned.
    """
    if now >= target.expires:
        return TargetStep.EXPIRED
    if zone.get("SensorFault"):
        target.last_seen = None
        target.waited_for_sensor = True
        return TargetStep.WAIT

    mode = int(zone.get("Mode", -1))
    setpoint = int(zone.get("Setpoint", -1))
    auto = target.mode == ZoneMode.AUTO
    if mode == target.mode and (not auto or setpoint == target.setpoint):
        return TargetStep.REACHED

    seen, target.last_seen = target.last_seen, (mode, setpoint)
    if seen is not None:
        mode_moved_away = mode != seen[0] and mode != target.mode
        setpoint_moved_away = (
            auto
            and mode == seen[0] == ZoneMode.AUTO
            and setpoint != seen[1]
            and setpoint != target.setpoint
        )
        if mode_moved_away or setpoint_moved_away:
            return TargetStep.OVERRIDDEN

    if mode != target.mode:
        step, last_sent = TargetStep.SEND_MODE, target.mode_sent
    else:  # right mode, wrong setpoint - only possible for an Auto target
        step, last_sent = TargetStep.SEND_SETPOINT, target.setpoint_sent
    if last_sent is not None and now - last_sent < resend_after:
        return TargetStep.WAIT  # give the last send time to land
    if target.sends >= max_sends:
        return TargetStep.EXHAUSTED
    return step


def parse_firmware(fmw: str | None) -> dict[str, str]:
    """Split the Type 6 ``Fmw`` string into ``{module: version}``.

    ``"COCBH-4F5 4.36 (000104158),CR 3.23,C225-1P9 3.80"`` ->
    ``{"COCBH-4F5": "4.36", "CR": "3.23", "C225-1P9": "3.80"}``. The hub's
    entry carries its UID in brackets, which is dropped. Entries that don't
    look like ``MODULE VERSION`` are skipped.
    """
    modules: dict[str, str] = {}
    for part in clean_string(fmw).split(","):
        words = re.sub(r"\(.*?\)", "", part).split()
        if len(words) >= 2:
            modules[words[0]] = words[1]
    return modules


def describe_firmware_changes(old: dict[str, str], new: dict[str, str]) -> list[str]:
    """Human-readable lines for modules whose firmware changed, appeared or went.

    ``{"COCBH-4F5": "4.36"}`` -> ``{"COCBH-4F5": "4.39"}`` gives
    ``["COCBH-4F5: 4.36 -> 4.39"]``. Unchanged modules are left out.
    """
    lines = []
    for module in [*old, *(m for m in new if m not in old)]:
        before, after = old.get(module), new.get(module)
        if before == after:
            continue
        if before is None:
            lines.append(f"{module}: new, {after}")
        elif after is None:
            lines.append(f"{module}: no longer reported (was {before})")
        else:
            lines.append(f"{module}: {before} -> {after}")
    return lines


def clean_string(value: Any) -> str:
    """Strip firmware padding (NUL / 0xFF bytes) from a wire string."""
    if value is None:
        return ""
    # Names are fixed-size buffers; content ends at the first NUL and any
    # remaining bytes are 0xFF padding (decoded as 'ÿ' via latin-1).
    return str(value).split("\x00", 1)[0].strip("\xff \t\r\n")


def temp_from_wire(value: Any) -> float | None:
    """Convert a wire temperature (Celsius x100) to degrees, if plausible."""
    try:
        temp = int(value) / 100
    except (TypeError, ValueError):
        return None
    # Zones without a sensor report 0 / garbage.
    if temp < -20 or temp > 60 or temp == 0:
        return None
    return temp


def _wire_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def system_snapshot_valid(system: dict[str, Any]) -> bool:
    """Whether a SystemV2 datagram carries real controller data.

    Now and then the bridge answers HTTP 200 with every live field zeroed
    (SysOn, SysMode, SysFan, Supply, Setpoint and Temp all 0) while the unit is
    running; taken at face value that's a ~1 minute "off" blip (Oct 2026).
    0 is the ``_Na`` member of SysMode_e and SysFan_e, never a real setting.
    """
    return _wire_int(system.get("SysMode")) != 0 and _wire_int(system.get("SysFan")) != 0


def zone_snapshot_valid(zone: dict[str, Any]) -> bool:
    """Whether a ZonesV2 datagram carries real data (Mode 0 is ``ZoneMode_Na``)."""
    return _wire_int(zone.get("Mode")) != 0


def favourite_valid(favourite: dict[str, Any]) -> bool:
    """Whether a SchedulesV2 datagram carries the favourite as really stored.

    While a restarted bridge hasn't heard from the controller yet, it answers
    with the name in place but every zone in Auto at setpoint 0 (Dec 2026).
    A stored climate setpoint is always 1500-3000, so anything else in an Auto
    zone isn't real. Applied, it drives every zone to the minimum setpoint.
    """
    zones = favourite.get("Zones") or []
    if zones and not any(_wire_int(zone.get("Setpoint")) for zone in zones):
        return False
    return all(
        FAVOURITE_SETPOINT_MIN
        <= _wire_int(zone.get("Setpoint"))
        <= FAVOURITE_SETPOINT_MAX
        for zone in zones
        if _wire_int(zone.get("Mode")) == ZoneMode.AUTO
    )


def is_climate_zone(zone: dict[str, Any]) -> bool:
    """Whether a zone holds its own setpoint, and so gets a climate entity.

    Temperature-controlled zones always do. So does a constant zone with
    climate control turned on (``ConstClimate``): it runs to its own setpoint
    like any other, and the controller still opens it to spill air when other
    zones close.
    """
    zone_type = _wire_int(zone.get("ZoneType"))
    return zone_type == ZoneType.AUTO or (
        zone_type == ZoneType.CONSTANT and _wire_int(zone.get("ConstClimate")) != 0
    )


def constant_zone_attributes(zone: dict[str, Any]) -> dict[str, Any]:
    """State attributes for a constant zone, empty for any other.

    ``constant_active`` (``ConstA``) says whether the controller is holding the
    zone open right now to spill air from zones that have closed.
    """
    if _wire_int(zone.get("ZoneType")) != ZoneType.CONSTANT:
        return {}
    return {
        "constant_zone": True,
        "constant_active": _wire_int(zone.get("ConstA")) != 0,
    }


# FanAutoType_e (iZone_JSON_datastrings.h v1.41) -> the speeds that fan has.
# Same reading as python-izone: auto disabled means low/med/high only, and an
# unknown type gets every speed.
_FAN_SPEEDS = {
    0: (SysFan.LOW, SysFan.HIGH, SysFan.AUTO),  # 2-speed
    1: (SysFan.LOW, SysFan.MED, SysFan.HIGH, SysFan.AUTO),  # 3-speed
    2: (SysFan.LOW, SysFan.MED, SysFan.HIGH, SysFan.AUTO),  # variable speed
    3: (SysFan.LOW, SysFan.MED, SysFan.HIGH, SysFan.TOP, SysFan.AUTO),  # 4-speed
}


def allowed_fans(system: dict[str, Any]) -> list[SysFan]:
    """Fan speeds the unit offers, from SystemV2 ``FanAutoEn``/``FanAutoType``."""
    if not _wire_int(system.get("FanAutoEn")):
        return [SysFan.LOW, SysFan.MED, SysFan.HIGH]
    speeds = _FAN_SPEEDS.get(_wire_int(system.get("FanAutoType")), tuple(SysFan))
    return list(speeds)


class IZoneError(Exception):
    """Base error for the iZone API."""


class IZoneConnectionError(IZoneError):
    """Could not reach the bridge."""


class IZoneCommandError(IZoneError):
    """The bridge rejected a command (non-OK result)."""


class IZoneBusyError(IZoneCommandError):
    """The bridge stayed busy through every retry."""


@dataclass(frozen=True)
class DiscoveredBridge:
    """A bridge found via UDP discovery."""

    uid: str
    host: str
    supports_v2: bool


def parse_discovery_response(data: bytes) -> DiscoveredBridge | None:
    """Parse an ``ASPort_12107,Mac_...,IP_...`` discovery response."""
    try:
        fields = data.decode("ascii", errors="replace").strip().split(",")
    except UnicodeDecodeError:
        return None
    if (
        len(fields) < 3
        or fields[0] != f"ASPort_{DISCOVERY_PORT}"
        or not fields[1].startswith("Mac_")
        or not fields[2].startswith("IP_")
    ):
        return None
    return DiscoveredBridge(
        uid=fields[1][len("Mac_") :],
        host=fields[2][len("IP_") :],
        supports_v2="iZoneV2" in fields[3:],
    )


async def async_discover(timeout: float = 3.0) -> list[DiscoveredBridge]:
    """Broadcast IASD and collect bridge responses."""
    loop = asyncio.get_running_loop()
    found: dict[str, DiscoveredBridge] = {}

    class _DiscoveryProtocol(asyncio.DatagramProtocol):
        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            assert isinstance(transport, asyncio.DatagramTransport)
            transport.sendto(DISCOVERY_MSG, ("255.255.255.255", DISCOVERY_PORT))

        def datagram_received(self, data: bytes, addr: Any) -> None:
            bridge = parse_discovery_response(data)
            if bridge:
                found[bridge.uid] = bridge

        def error_received(self, exc: Exception) -> None:
            _LOGGER.debug("Discovery socket error: %s", exc)

    try:
        transport, _ = await loop.create_datagram_endpoint(
            _DiscoveryProtocol,
            local_addr=("0.0.0.0", 0),
            allow_broadcast=True,
        )
    except OSError as err:
        raise IZoneConnectionError(f"Cannot open discovery socket: {err}") from err
    try:
        await asyncio.sleep(timeout)
    finally:
        transport.close()
    return list(found.values())


class IZoneApi:
    """Minimal client for the iZone local V2 HTTP API."""

    def __init__(self, session: aiohttp.ClientSession, host: str) -> None:
        self._session = session
        self.host = host
        # The bridge is a small embedded HTTP server and does not tolerate
        # concurrent requests - serialise everything.
        self._lock = asyncio.Lock()
        # Optional hook, invoked with True after a command succeeds and False
        # after one fails (busy-exhaustion or connection error). The
        # coordinator uses this to track bridge-overload health.
        self.on_command_result: Callable[[bool], None] | None = None

    async def _post(self, path: str, payload: dict[str, Any]) -> str:
        url = f"http://{self.host}/{path}"
        async with self._lock:
            raw = await self._request_raw(url, payload)
            # Pace commands: keep the lock a moment after a write so queued
            # commands (an HA scene setting every zone) are spaced out rather
            # than hammering the controller into a {BUSY} cascade.
            if path == COMMAND_ENDPOINT and COMMAND_SETTLE_DELAY:
                await asyncio.sleep(COMMAND_SETTLE_DELAY)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            # The firmware pads string fields (zone names, tags) with raw
            # 0xFF/0x00 bytes, which is not valid UTF-8. latin-1 maps every
            # byte, so decoding can't fail; padding is stripped later.
            return raw.decode("latin-1")

    async def _request_raw(self, url: str, payload: dict[str, Any]) -> bytes:
        """POST with retries for transient connection failures.

        The lock is held by the caller, so retries stay serialised. All the
        commands we send are idempotent (SysOn/SysMode/ZoneMode/FavouriteSet
        set an absolute target), so re-sending after a timeout can't cause a
        double-toggle.
        """
        last_err: Exception | None = None
        for attempt in range(CONNECT_RETRIES + 1):
            try:
                async with asyncio.timeout(REQUEST_TIMEOUT):
                    async with self._session.post(url, json=payload) as resp:
                        resp.raise_for_status()
                        return await resp.read()
            except (aiohttp.ClientError, TimeoutError, OSError) as err:
                last_err = err
                if attempt < CONNECT_RETRIES:
                    _LOGGER.debug(
                        "Request to %s failed (%s), retry %d/%d",
                        url,
                        _err_str(err),
                        attempt + 1,
                        CONNECT_RETRIES,
                    )
                    await asyncio.sleep(CONNECT_RETRY_DELAYS[attempt])
        raise IZoneConnectionError(
            f"Error talking to iZone bridge at {self.host}: {_err_str(last_err)}"
        ) from last_err

    async def async_request(self, req_type: int, no: int = 0) -> dict[str, Any]:
        """POST /iZoneRequestV2 and return the parsed JSON response."""
        text = await self._post(
            REQUEST_ENDPOINT,
            {"iZoneV2Request": {"Type": req_type, "No": no, "No1": 0}},
        )
        try:
            # strict=False tolerates raw control characters (e.g. NUL padding
            # inside name strings) that the firmware emits.
            return json.loads(text, strict=False)
        except json.JSONDecodeError as err:
            raise IZoneError(
                f"Invalid JSON from bridge {self.host}: {text[:200]!r}"
            ) from err

    async def async_get_system(self) -> dict[str, Any]:
        """Return the full system response (incl. AirStreamDeviceUId)."""
        data = await self.async_request(REQUEST_SYSTEM)
        if "SystemV2" not in data:
            raise IZoneError(
                f"Bridge {self.host} did not return SystemV2 - "
                "it may only support the legacy v1 API"
            )
        return data

    async def async_get_zone(self, index: int) -> dict[str, Any]:
        """Return the ZonesV2 datagram for a zone (0-based index)."""
        data = await self.async_request(REQUEST_ZONE, index)
        try:
            return data["ZonesV2"]
        except KeyError as err:
            raise IZoneError(
                f"Bridge {self.host} returned no ZonesV2 for zone {index}"
            ) from err

    async def async_get_firmware(self) -> dict[str, str]:
        """Return ``{module: version}`` for the hub, controller and boards."""
        data = await self.async_request(REQUEST_FIRMWARE)
        firmware = parse_firmware(data.get("Fmw"))
        if not firmware:
            raise IZoneError(f"Bridge {self.host} returned no firmware list")
        return firmware

    async def async_get_favourite(self, index: int) -> dict[str, Any]:
        """Return the Schedule/Favourite datagram for a saved favourite.

        0-based index (0-8); a favourite with an empty Name is an unused
        slot.
        """
        data = await self.async_request(REQUEST_SCHEDULE, index)
        try:
            return data["SchedulesV2"]
        except KeyError as err:
            raise IZoneError(
                f"Bridge {self.host} returned no SchedulesV2 for favourite {index}"
            ) from err

    async def async_command(
        self, payload: dict[str, Any], *, report: bool = True
    ) -> None:
        """Send a command, reporting success/failure for health tracking.

        ``report=False`` keeps a command out of the bridge-health count, for
        commands whose replies aren't a health signal (see the favourite
        editing wrappers). Those commands also skip the {ERROR} retries:
        their callers check the result by reading it back.
        """
        try:
            await self._send_command(payload, retry_error=report)
        except IZoneError:
            if report:
                self._report_command_result(ok=False)
            raise
        if report:
            self._report_command_result(ok=True)

    def _report_command_result(self, ok: bool) -> None:
        if self.on_command_result is not None:
            self.on_command_result(ok)

    async def async_reset_filter_warning(self) -> bool:
        """Clear the filter warning after a clean; True once it reads back clear.

        The command is ``{"WarningReset": "filter"}``. It's missing from the
        HTML reference; iZone_JSON_datastrings.h names it twice, as
        "WarningReset" (changelog 1.13) and "ResetWarning" (the command block).
        On the real controller "ResetWarning" gets {ERROR} and changes nothing,
        while "WarningReset" clears the warning with an empty reply (22 Nov
        2026). So the reply proves nothing either way: the system is read back,
        skipping zeroed snapshots, and the warning judged from that. Kept out
        of the bridge-health count like the favourite edits.
        """
        try:
            await self.async_command({"WarningReset": "filter"}, report=False)
        except IZoneCommandError as err:
            _LOGGER.debug("Filter reset reply from %s: %s", self.host, err)
        for _ in range(FILTER_RESET_READS):
            await asyncio.sleep(FILTER_RESET_SETTLE)
            system = (await self.async_get_system())["SystemV2"]
            if system_snapshot_valid(system):
                return clean_string(system.get("Warnings")).lower() != "filter"
        raise IZoneError(
            f"Bridge {self.host} gave no usable system status after the filter reset"
        )

    async def _send_command(
        self, payload: dict[str, Any], *, retry_error: bool = True
    ) -> None:
        """POST a command to /iZoneCommandV2 and verify the OK result.

        Documented results: OK, InvalidRequest, InvalidUser, UserNotAllowed,
        Error. Real bridges reply with v1-style bracing/quoting variants
        ('{OK}', '"OK"'), so normalise before comparing. Bridges also reply
        '{BUSY}' while still actuating a previous command (e.g. a damper
        motor mid-travel) - this is transient, not a rejection, so retry
        with backoff instead of failing the whole action (scenes commonly
        trigger several zone commands back-to-back and hit this). '{ERROR}'
        is often transient too (see COMMAND_ERROR_DELAYS), so it gets a few
        slower retries unless ``retry_error`` is False.
        """
        busy_tries = error_tries = 0
        while True:
            text = (await self._post(COMMAND_ENDPOINT, payload)).strip()
            _LOGGER.debug("Bridge %s command %s -> %r", self.host, payload, text)
            normalised = text.strip('{}" \t\r\n').upper()
            if normalised == "OK":
                return
            if normalised == "BUSY":
                if busy_tries >= COMMAND_BUSY_RETRIES:
                    raise IZoneBusyError(
                        f"Bridge {self.host} still busy after {COMMAND_BUSY_RETRIES} "
                        f"retries for command {payload}: {text[:200]!r}"
                    )
                delay = COMMAND_BUSY_DELAYS[busy_tries]
                busy_tries += 1
                kind, tries, limit = "busy", busy_tries, COMMAND_BUSY_RETRIES
            elif (
                normalised == "ERROR"
                and retry_error
                and error_tries < COMMAND_ERROR_RETRIES
            ):
                delay = COMMAND_ERROR_DELAYS[error_tries]
                error_tries += 1
                kind, tries, limit = "answered {ERROR}", error_tries, COMMAND_ERROR_RETRIES
            else:
                raise IZoneCommandError(
                    f"Bridge {self.host} rejected command {payload}: {text[:200]!r}"
                )
            _LOGGER.debug(
                "Bridge %s %s, retrying command %s in %.1fs (attempt %d/%d)",
                self.host,
                kind,
                payload,
                delay,
                tries,
                limit,
            )
            await asyncio.sleep(delay)

    # -- convenience command wrappers -------------------------------------

    async def async_set_system_on(self, on: bool) -> None:
        await self.async_command({"SysOn": 1 if on else 0})

    async def async_set_system_mode(self, mode: SysMode) -> None:
        await self.async_command({"SysMode": int(mode)})

    async def async_set_system_fan(self, fan: SysFan) -> None:
        await self.async_command({"SysFan": int(fan)})

    async def async_set_system_setpoint(self, temp_c: float) -> None:
        # Wire format is degrees x100, limits 1500-3000 per the spec; the
        # caller is expected to clamp to the system's Eco limits.
        await self.async_command({"SysSetpoint": round(temp_c * 100)})

    async def async_set_zone_mode(self, index: int, mode: ZoneMode) -> None:
        await self.async_command({"ZoneMode": {"Index": index, "Mode": int(mode)}})

    async def async_set_zone_setpoint(self, index: int, temp_c: float) -> None:
        await self.async_command(
            {"ZoneSetpoint": {"Index": index, "Setpoint": round(temp_c * 100)}}
        )

    async def async_set_sleep_timer(self, minutes: int) -> None:
        """Set the sleep timer in minutes; 0 turns it off."""
        await self.async_command({"SysSleepTimer": int(minutes)})

    async def async_set_isave(self, on: bool) -> None:
        await self.async_command({"iSaveOn": 1 if on else 0})

    async def async_set_zone_min_air(self, index: int, percent: int) -> None:
        """Zone minimum damper opening, 0-100 in steps of 5."""
        await self.async_command({"ZoneMinAir": {"Index": index, "MinAir": percent}})

    async def async_set_zone_max_air(self, index: int, percent: int) -> None:
        """Zone maximum damper opening, 0-100 in steps of 5."""
        await self.async_command({"ZoneMaxAir": {"Index": index, "MaxAir": percent}})

    async def async_execute_favourite(self, index: int) -> None:
        """Trigger a saved favourite (a "scene" in the iZone app) to apply.

        0-based index (0-8); the documented "Start Schedule Manually"
        command takes a 1-based value (1-9).
        """
        await self.async_command({"FavouriteSet": index + 1})

    # Favourite edits: the controller's replies to these are unreliable. It
    # answers {ERROR} to one sent ~0.3s after the previous command, and has been
    # seen answering {ERROR} or nothing to edits it did keep (15 Oct 2026). The
    # caller judges them by reading the favourite back, so they are kept out of
    # the bridge-health count; otherwise one edit could trip "Bridge
    # overloaded" and whatever power-cycles the hub on it.

    async def async_set_favourite_zones(
        self, index: int, zones: list[dict[str, int]]
    ) -> None:
        """Replace a favourite's zone settings ("Set Schedule Zone Settings").

        0-based favourite index; ``zones`` is the full 14-zone list, as built
        by :func:`favourite_zones_with`.
        """
        await self.async_command(
            {"SchedZones": {"Index": index, "Zones": zones}}, report=False
        )

    async def async_set_favourite_fan(self, index: int, fan: int) -> None:
        """Set the fan a favourite applies; 0 = leave the fan alone."""
        await self.async_command(
            {"SchedAcFan": {"Index": index, "Fan": int(fan)}}, report=False
        )

    async def async_set_favourite_mode(self, index: int, mode: int) -> None:
        """Set the AC mode a favourite applies; 0 = leave the mode alone."""
        await self.async_command(
            {"SchedAcMode": {"Index": index, "Mode": int(mode)}}, report=False
        )

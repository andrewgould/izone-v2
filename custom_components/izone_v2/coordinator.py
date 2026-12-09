"""Data update coordinator for the iZone V2 integration."""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    IZoneApi,
    IZoneError,
    TargetStep,
    ZoneMode,
    ZoneTarget,
    clean_string,
    describe_firmware_changes,
    next_target_step,
    system_snapshot_valid,
    zone_snapshot_valid,
)
from .const import (
    COMMAND_FAILURE_WINDOW,
    CONF_NOTIFICATIONS,
    DEFAULT_NOTIFICATIONS,
    DOMAIN,
    EMPTY_SNAPSHOT_GRACE,
    FIRMWARE_INTERVAL,
    FIRMWARE_RETRY,
    OVERLOAD_THRESHOLD,
    POLL_INTERVAL,
    ZONE_TARGET_EXPIRY,
    ZONE_TARGET_MAX_SENDS,
    ZONE_TARGET_RESEND,
)

_LOGGER = logging.getLogger(__name__)

type IZoneConfigEntry = ConfigEntry[IZoneCoordinator]


@dataclass
class IZoneData:
    """State snapshot of an iZone system."""

    uid: str
    system: dict[str, Any]  # SystemV2 datagram
    zones: list[dict[str, Any]]  # ZonesV2 datagrams, index == zone index


class IZoneCoordinator(DataUpdateCoordinator[IZoneData]):
    """Polls the bridge over the V2 local API."""

    config_entry: IZoneConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: IZoneConfigEntry, api: IZoneApi
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{entry.unique_id}",
            update_interval=timedelta(seconds=POLL_INTERVAL),
        )
        self.api = api
        # Registry id of the bridge device, set by async_setup_entry once the
        # device is registered; zone devices link to it via via_device_id.
        self.bridge_device_id: str | None = None
        # Monotonic timestamps of recent failed commands, for the
        # bridge-overload signal. Bounded so a runaway can't grow unbounded.
        self._command_failures: deque[float] = deque(maxlen=64)
        api.on_command_result = self._note_command_result
        # Zone states we've asked for but haven't seen yet, keyed by zone
        # index. Checked and nudged along on every poll until confirmed (see
        # _reconcile_zone_targets).
        self._zone_targets: dict[int, ZoneTarget] = {}
        # {module: version} from the Type 6 request, read every
        # FIRMWARE_INTERVAL (see _refresh_firmware). Empty until the first
        # successful read.
        self.firmware: dict[str, str] = {}
        self._firmware_due = 0.0
        # When the bridge started answering with zeroed data, or None while
        # its answers are real (see _keep_last_snapshot).
        self._empty_since: float | None = None
        # Whether the filter notification has been raised for the current
        # warning, so a dismissed notification isn't recreated every poll.
        self._filter_notified = False

    @callback
    def _note_command_result(self, ok: bool) -> None:
        """Record a command outcome and push the health state to listeners."""
        now = self.hass.loop.time()
        if ok:
            # A command that gets through means the bridge isn't wedged, so
            # earlier failures no longer count towards "Bridge overloaded".
            self._command_failures.clear()
        else:
            self._command_failures.append(now)
        self._prune_failures(now)
        self.async_update_listeners()

    def _prune_failures(self, now: float) -> None:
        while self._command_failures and (
            now - self._command_failures[0] > COMMAND_FAILURE_WINDOW
        ):
            self._command_failures.popleft()

    @callback
    def _forget_failures_after_outage(self) -> None:
        """Clear the failure count once the bridge answers again after an outage.

        The usual reason the bridge was unreachable is that something (often
        an automation acting on "Bridge overloaded") power-cycled it. The
        failures from before describe hardware that has since restarted, and
        keeping them would turn "Bridge overloaded" straight back on as the
        entities come back - which set off a second power cycle on 10 Dec 2026.
        """
        if self._command_failures:
            _LOGGER.debug(
                "Bridge is answering again; forgetting %d earlier command failures",
                len(self._command_failures),
            )
            self._command_failures.clear()

    @property
    def recent_command_failures(self) -> int:
        """Number of failed commands within the recent window."""
        self._prune_failures(self.hass.loop.time())
        return len(self._command_failures)

    @property
    def bridge_overloaded(self) -> bool:
        """True when commands are failing often enough to warrant action."""
        return self.recent_command_failures >= OVERLOAD_THRESHOLD

    # -- pending zone targets ----------------------------------------------

    def new_zone_target(
        self,
        mode: int,
        setpoint: int | None,
        *,
        source: str,
        mode_sent: bool = False,
        setpoint_sent: bool = False,
    ) -> ZoneTarget:
        """A target starting now; `*_sent` = that part was just commanded."""
        now = self.hass.loop.time()
        return ZoneTarget(
            mode=mode,
            setpoint=setpoint,
            expires=now + ZONE_TARGET_EXPIRY,
            source=source,
            mode_sent=now if mode_sent else None,
            setpoint_sent=now if setpoint_sent else None,
        )

    def replace_zone_targets(self, targets: dict[int, ZoneTarget]) -> None:
        """Swap in a new set of targets - a newer scene supersedes an older one."""
        self._zone_targets = dict(targets)
        self.async_update_listeners()

    def set_zone_target(self, index: int, target: ZoneTarget) -> None:
        """Track a target for a single zone."""
        self._zone_targets[index] = target
        self.async_update_listeners()

    def cancel_zone_target(self, index: int) -> None:
        """Stop working towards a zone's target (a newer command supersedes it)."""
        if self._zone_targets.pop(index, None) is not None:
            self.async_update_listeners()

    @property
    def zone_targets(self) -> dict[int, ZoneTarget]:
        """Pending zone targets, keyed by zone index (read-only view)."""
        return dict(self._zone_targets)

    async def _reconcile_zone_targets(self, zones: list[dict[str, Any]]) -> None:
        """Nudge each pending zone target along, and retire finished ones.

        Runs inside the poll (so it's serialised with reads). A failed send is
        just logged - the target stays pending and is retried after the resend
        interval, rather than failing the poll.
        """
        if not self._zone_targets:
            return
        now = self.hass.loop.time()
        by_index = {int(z.get("Index", -1)): z for z in zones}
        for index, target in list(self._zone_targets.items()):
            zone = by_index.get(index)
            if zone is None:
                continue
            step = next_target_step(
                target,
                zone,
                now,
                resend_after=ZONE_TARGET_RESEND,
                max_sends=ZONE_TARGET_MAX_SENDS,
            )
            if step is TargetStep.WAIT:
                continue
            name = f"{clean_string(zone.get('Name')) or 'Zone'} (zone {index})"
            if step in (TargetStep.SEND_MODE, TargetStep.SEND_SETPOINT):
                await self._send_zone_target(name, index, target, step, now)
                continue

            del self._zone_targets[index]
            if step is TargetStep.REACHED:
                how = [
                    *(["once its sensor recovered"] if target.waited_for_sensor else []),
                    *([f"after {target.sends} follow-up command(s)"] if target.sends else []),
                ]
                if how:
                    _LOGGER.info(
                        "%s reached its '%s' target %s",
                        name,
                        target.source,
                        ", ".join(how),
                    )
            elif step is TargetStep.OVERRIDDEN:
                _LOGGER.info(
                    "%s was changed outside '%s' (now mode %s, setpoint %s) - "
                    "leaving it as set",
                    name,
                    target.source,
                    zone.get("Mode"),
                    zone.get("Setpoint"),
                )
            elif step is TargetStep.EXPIRED:
                _LOGGER.info(
                    "Stopped waiting for %s to take its '%s' target (%s)",
                    name,
                    target.source,
                    "its sensor never recovered"
                    if zone.get("SensorFault")
                    else "timed out",
                )
            else:  # EXHAUSTED
                _LOGGER.warning(
                    "%s still hasn't taken its '%s' target (mode %s, setpoint %s) "
                    "after %d follow-up commands - giving up; it reads mode %s, setpoint %s",
                    name,
                    target.source,
                    target.mode,
                    target.setpoint,
                    target.sends,
                    zone.get("Mode"),
                    zone.get("Setpoint"),
                )

    async def _send_zone_target(
        self, name: str, index: int, target: ZoneTarget, step: TargetStep, now: float
    ) -> None:
        """Send the missing part of a zone target, recording the attempt."""
        target.sends += 1
        try:
            if step is TargetStep.SEND_MODE:
                target.mode_sent = now
                await self.api.async_set_zone_mode(index, ZoneMode(target.mode))
            else:
                target.setpoint_sent = now
                await self.api.async_set_zone_setpoint(
                    index, (target.setpoint or 0) / 100
                )
        except IZoneError as err:
            _LOGGER.debug(
                "Sending %s's '%s' target failed, will retry: %s",
                name,
                target.source,
                err,
            )
            return
        _LOGGER.debug(
            "%s: sent %s for its '%s' target (follow-up %d)",
            name,
            "mode" if step is TargetStep.SEND_MODE else "setpoint",
            target.source,
            target.sends,
        )

    @property
    def hub_firmware(self) -> str | None:
        """Version of the hub/bridge module (COCBH-...), if known."""
        for module, version in self.firmware.items():
            if module.startswith("COCBH"):
                return version
        return next(iter(self.firmware.values()), None)

    async def _refresh_firmware(self) -> None:
        """Re-read the firmware list when it's due. Never fails the poll.

        It only changes when someone updates the system from the iZone app, so
        it's read at the first poll and then every FIRMWARE_INTERVAL; a failed
        read keeps the last known versions and retries after FIRMWARE_RETRY.
        """
        now = self.hass.loop.time()
        if now < self._firmware_due:
            return
        try:
            firmware = await self.api.async_get_firmware()
        except IZoneError as err:
            _LOGGER.debug("Firmware read failed, keeping %s: %s", self.firmware, err)
            self._firmware_due = now + FIRMWARE_RETRY
            return
        self._firmware_due = now + FIRMWARE_INTERVAL
        if firmware != self.firmware:
            if self.firmware:
                _LOGGER.info("iZone firmware changed: %s -> %s", self.firmware, firmware)
                changes = describe_firmware_changes(self.firmware, firmware)
                self._notify(
                    "firmware",
                    "iZone firmware updated",
                    "\n".join(f"- {line}" for line in changes),
                )
            self.firmware = firmware
            if self.bridge_device_id and self.hub_firmware:
                dr.async_get(self.hass).async_update_device(
                    self.bridge_device_id, sw_version=self.hub_firmware
                )

    def _keep_last_snapshot(self) -> IZoneData:
        """Ride out a poll the bridge answered with zeroed data.

        The last good state is kept (all of it - a zeroed system and real zones
        aren't merged) for up to EMPTY_SNAPSHOT_GRACE, then the update fails.
        """
        now = self.hass.loop.time()
        if self._empty_since is None:
            self._empty_since = now
            _LOGGER.debug("Bridge answered with zeroed data, keeping the last state")
        if self.data is None or now - self._empty_since > EMPTY_SNAPSHOT_GRACE:
            raise UpdateFailed(
                "Bridge is answering with zeroed data - the controller may not "
                "be talking to it"
            )
        return self.data

    @property
    def notifications_enabled(self) -> bool:
        """Whether to raise persistent notifications (integration option)."""
        return self.config_entry.options.get(CONF_NOTIFICATIONS, DEFAULT_NOTIFICATIONS)

    def _notification_id(self, kind: str) -> str:
        return f"{DOMAIN}_{self.config_entry.unique_id}_{kind}"

    @callback
    def _notify(self, kind: str, title: str, message: str) -> None:
        if self.notifications_enabled:
            persistent_notification.async_create(
                self.hass,
                message,
                title=title,
                notification_id=self._notification_id(kind),
            )

    @callback
    def dismiss_notifications(self) -> None:
        """Remove this integration's notifications (option turned off)."""
        for kind in ("filter", "firmware"):
            persistent_notification.async_dismiss(self.hass, self._notification_id(kind))

    @callback
    def _update_filter_notification(self, system: dict[str, Any]) -> None:
        """Raise the filter notification once per warning; clear it when it goes."""
        due = clean_string(system.get("Warnings")).lower() == "filter"
        if due and not self._filter_notified:
            months = system.get("FilterWarn")
            interval = f" (its reminder is set to every {months} months)" if months else ""
            self._notify(
                "filter",
                "iZone: filter due for a clean",
                "The iZone controller says the ducted return-air filter is due a clean"
                f"{interval}. It's a reminder timer, not a measurement. After cleaning, "
                "press the iZone \"Reset filter warning\" button (or reset it on the "
                "wall controller or in the iZone app); this notification clears "
                "itself when the warning does.",
            )
        elif not due and self._filter_notified:
            persistent_notification.async_dismiss(self.hass, self._notification_id("filter"))
        self._filter_notified = due

    async def _async_update_data(self) -> IZoneData:
        try:
            response = await self.api.async_get_system()
            if not self.last_update_success:
                self._forget_failures_after_outage()
            system = response["SystemV2"]
            if not system_snapshot_valid(system):
                return self._keep_last_snapshot()
            # Zones must be fetched one at a time (Type 2, No = index) and
            # sequentially - the bridge can't handle concurrent requests.
            zones = [
                await self.api.async_get_zone(index)
                for index in range(int(system.get("NoOfZones", 0)))
            ]
            # Checked before reconciling, so a zeroed zone can't look like one
            # that needs its target re-sent.
            if not all(zone_snapshot_valid(zone) for zone in zones):
                return self._keep_last_snapshot()
            await self._reconcile_zone_targets(zones)
        except IZoneError as err:
            raise UpdateFailed(str(err)) from err
        self._empty_since = None
        await self._refresh_firmware()
        self._update_filter_notification(system)
        return IZoneData(
            uid=str(response.get("AirStreamDeviceUId", "")), system=system, zones=zones
        )

"""Sensor entities for the iZone V2 integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import (
    ROOM_SENSOR_NONE,
    ROOM_SENSOR_WIRELESS,
    ZoneMode,
    clean_string,
    temp_from_wire,
)
from .coordinator import IZoneConfigEntry, IZoneCoordinator
from .entity import IZoneEntity, IZoneZoneEntity, zone_display_name

# BatteryLevel_e
BATTERY_LEVELS = {0: "full", 1: "half", 2: "empty"}

# RfSignalLevel_e
RF_SIGNAL_LEVELS = {0: "full", 1: "half", 2: "quarter", 3: "none"}

# Zone balance fields (installer airflow balancing, % in steps of 5)
# -> (unique_id suffix, entity name)
BALANCE_KEYS = {
    "BalanceMax": ("balance_max", "Balance maximum"),
    "BalanceMin": ("balance_min", "Balance minimum"),
}

# "CtrlZone" value meaning the unit runs to its own setpoint, not a zone's
CTRL_ZONE_UNIT = 15


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IZoneConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up bridge and per-zone sensors."""
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = [
        IZoneSupplyTempSensor(coordinator),
        IZoneReturnTempSensor(coordinator),
        IZoneControlZoneSensor(coordinator),
        IZoneAcErrorSensor(coordinator),
        IZoneSleepRemainingSensor(coordinator),
        IZoneCommandFailuresSensor(coordinator),
        IZonePendingZoneTargetsSensor(coordinator),
    ]
    if "AcRunH" in coordinator.data.system:
        entities.append(IZoneRunHoursSensor(coordinator))
    entities.extend(
        IZoneFirmwareSensor(coordinator, module) for module in coordinator.firmware
    )
    for zone in coordinator.data.zones:
        index = zone["Index"]
        entities.append(IZoneDamperPositionSensor(coordinator, index))
        entities.extend(
            IZoneZoneBalanceSensor(coordinator, index, key)
            for key in BALANCE_KEYS
            if key in zone
        )
        if zone.get("SensType", ROOM_SENSOR_NONE) != ROOM_SENSOR_NONE:
            entities.append(IZoneZoneTempSensor(coordinator, index))
        if zone.get("SensType") == ROOM_SENSOR_WIRELESS and "BattVolt" in zone:
            entities.append(IZoneZoneBatterySensor(coordinator, index))
        if zone.get("SensType") == ROOM_SENSOR_WIRELESS and "RfSignal" in zone:
            entities.append(IZoneZoneRfSignalSensor(coordinator, index))
    async_add_entities(entities)


class IZoneSupplyTempSensor(IZoneEntity, SensorEntity):
    """Supply (in-duct) air temperature."""

    _attr_name = "Supply air temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    def __init__(self, coordinator: IZoneCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.data.uid}_supply_temp"

    @property
    def native_value(self) -> float | None:
        return temp_from_wire(self.system.get("Supply"))


class IZoneReturnTempSensor(IZoneEntity, SensorEntity):
    """The temperature the AC unit is being controlled from.

    The spec calls the system "Temp" field the return air temperature. On a
    system controlled by its zones it is the control zone's own temperature:
    on a real system it matched the zone named by "CtrlZone" exactly in five
    snapshots out of five, while CtrlZone moved between zones. Named for what
    it is, keeping the original unique_id (and so the entity_id).
    """

    _attr_name = "Control temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    def __init__(self, coordinator: IZoneCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.data.uid}_return_temp"

    @property
    def native_value(self) -> float | None:
        return temp_from_wire(self.system.get("Temp"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"control_zone": control_zone_name(self.coordinator)}


def control_zone_name(coordinator: IZoneCoordinator) -> str | None:
    """Name of the zone the unit is controlled from ("CtrlZone").

    15 means the unit's own setpoint rather than a zone.
    """
    try:
        index = int(coordinator.data.system.get("CtrlZone"))
    except (TypeError, ValueError):
        return None
    if index == CTRL_ZONE_UNIT:
        return "Unit setpoint"
    for zone in coordinator.data.zones:
        if zone.get("Index") == index:
            return clean_string(zone.get("Name")) or f"Zone {index + 1}"
    return f"Zone {index + 1}"


class IZoneControlZoneSensor(IZoneEntity, SensorEntity):
    """Which zone the AC unit is following right now.

    The controller moves this between zones as their demand changes, and
    the unit throttles back as that zone nears its setpoint, so it explains
    the unit easing off while other zones still want air.
    """

    _attr_name = "Control zone"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:home-thermometer-outline"

    def __init__(self, coordinator: IZoneCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.data.uid}_control_zone"

    @property
    def native_value(self) -> str | None:
        return control_zone_name(self.coordinator)


class IZoneRunHoursSensor(IZoneEntity, SensorEntity):
    """The controller's AC run-hours counter ("AcRunH").

    Not in the published spec, but present on real bridges and counting up
    (1717 h in July 2026, 3676 h in October on one system).
    """

    _attr_name = "AC run hours"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:timer-outline"

    def __init__(self, coordinator: IZoneCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.data.uid}_ac_run_hours"

    @property
    def native_value(self) -> int | None:
        try:
            return int(self.system["AcRunH"])
        except (KeyError, TypeError, ValueError):
            return None


def firmware_label(module: str) -> tuple[str, str]:
    """(entity name suffix, stable unique-id key) for a firmware module.

    The hub (COCBH-...) and wall controller (CR) get plain names; boards keep
    their part code, which is what the iZone app's device list shows.
    """
    if module.startswith("COCBH"):
        return "hub", "hub"
    if module == "CR":
        return "wall controller", "controller"
    return module, module.lower()


class IZoneFirmwareSensor(IZoneEntity, SensorEntity):
    """Installed firmware version of one module (hub, wall controller, board).

    Read from the bridge every few hours. Updates themselves can only be
    installed from the iZone app; this shows what's installed and when it
    changes.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:chip"

    def __init__(self, coordinator: IZoneCoordinator, module: str) -> None:
        super().__init__(coordinator)
        self._module = module
        label, key = firmware_label(module)
        self._attr_name = f"Firmware {label}"
        self._attr_unique_id = f"{coordinator.data.uid}_firmware_{key}"

    @property
    def available(self) -> bool:
        return self._module in self.coordinator.firmware

    @property
    def native_value(self) -> str | None:
        return self.coordinator.firmware.get(self._module)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"module": self._module}


class IZoneAcErrorSensor(IZoneEntity, SensorEntity):
    """AC unit error code (' OK' means no error)."""

    _attr_name = "AC error code"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:alert-circle-outline"

    def __init__(self, coordinator: IZoneCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.data.uid}_ac_error"

    @property
    def native_value(self) -> str:
        return clean_string(self.system.get("ACError")) or "OK"


class IZoneSleepRemainingSensor(IZoneEntity, SensorEntity):
    """Minutes left on the sleep timer."""

    _attr_name = "Sleep timer remaining"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES

    def __init__(self, coordinator: IZoneCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.data.uid}_sleep_remaining"

    @property
    def native_value(self) -> int:
        try:
            return int(self.system.get("SleepTimerM", 0))
        except (TypeError, ValueError):
            return 0


class IZoneCommandFailuresSensor(IZoneEntity, SensorEntity):
    """Count of failed commands in the recent window since the last success.

    A numeric companion to the "Bridge overloaded" binary sensor, for
    dashboards and numeric-threshold automations.
    """

    _attr_name = "Command failures"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:alert-octagon-outline"

    def __init__(self, coordinator: IZoneCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.data.uid}_command_failures"

    @property
    def native_value(self) -> int:
        return self.coordinator.recent_command_failures


class IZonePendingZoneTargetsSensor(IZoneEntity, SensorEntity):
    """How many zones are still being brought to a scene's target.

    Non-zero for a few seconds after most scenes; one that stays up means a
    zone is waiting for its sensor to come back, or the controller keeps
    ignoring a command. The attributes say which zone, what it's waiting
    for, and which scene asked for it.
    """

    _attr_name = "Pending zone changes"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:timer-sand"

    def __init__(self, coordinator: IZoneCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.data.uid}_pending_zone_targets"

    @property
    def native_value(self) -> int:
        return len(self.coordinator.zone_targets)

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        zones = self.coordinator.data.zones
        attrs: dict[str, str] = {}
        for index, target in sorted(self.coordinator.zone_targets.items()):
            zone = zones[index] if index < len(zones) else {"Index": index}
            want = _ZONE_MODE_NAMES.get(target.mode, str(target.mode))
            if target.mode == ZoneMode.AUTO and target.setpoint is not None:
                want += f" {target.setpoint / 100:g}°C"
            status = "waiting for sensor" if zone.get("SensorFault") else "settling"
            if target.sends:
                status += f", {target.sends} follow-up command(s)"
            attrs[zone_display_name(zone)] = f"{want} ({target.source}; {status})"
        return attrs


_ZONE_MODE_NAMES = {
    ZoneMode.OPEN: "open",
    ZoneMode.CLOSE: "closed",
    ZoneMode.AUTO: "climate",
}


class IZoneZoneTempSensor(IZoneZoneEntity, SensorEntity):
    """Zone temperature (for zones with a sensor)."""

    _attr_name = None  # device-class name: "<Zone> Temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    def __init__(self, coordinator: IZoneCoordinator, index: int) -> None:
        super().__init__(coordinator, index)
        self._attr_unique_id = f"{coordinator.data.uid}_zone{self._index}_temp"

    @property
    def native_value(self) -> float | None:
        if self.zone.get("SensorFault"):
            return None
        return temp_from_wire(self.zone.get("Temp"))


class IZoneDamperPositionSensor(IZoneZoneEntity, SensorEntity):
    """Current damper position of a zone."""

    _attr_name = "Damper position"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_icon = "mdi:valve"

    def __init__(self, coordinator: IZoneCoordinator, index: int) -> None:
        super().__init__(coordinator, index)
        self._attr_unique_id = f"{coordinator.data.uid}_zone{self._index}_damper"

    @property
    def native_value(self) -> int | None:
        try:
            return int(self.zone["DmpPos"])
        except (KeyError, TypeError, ValueError):
            return None


class IZoneZoneBalanceSensor(IZoneZoneEntity, SensorEntity):
    """A zone's airflow balance limit, as set by the installer.

    ``BalanceMax`` caps how far the controller opens the zone's damper and
    ``BalanceMin`` is the least it leaves it open, so they set the zone's
    share of the air. Read-only here: they're commissioning settings, and the
    point is to notice when someone changes them.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_icon = "mdi:tune-variant"

    def __init__(self, coordinator: IZoneCoordinator, index: int, key: str) -> None:
        super().__init__(coordinator, index)
        self._key = key
        suffix, name = BALANCE_KEYS[key]
        self._attr_name = name
        self._attr_unique_id = f"{coordinator.data.uid}_zone{self._index}_{suffix}"

    @property
    def native_value(self) -> int | None:
        try:
            return int(self.zone[self._key])
        except (KeyError, TypeError, ValueError):
            return None


class IZoneZoneBatterySensor(IZoneZoneEntity, SensorEntity):
    """Battery level of a wireless zone sensor (full/half/empty)."""

    _attr_name = "Sensor battery"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_options = list(BATTERY_LEVELS.values())
    _attr_icon = "mdi:battery"

    def __init__(self, coordinator: IZoneCoordinator, index: int) -> None:
        super().__init__(coordinator, index)
        self._attr_unique_id = f"{coordinator.data.uid}_zone{self._index}_battery"

    @property
    def native_value(self) -> str | None:
        return BATTERY_LEVELS.get(self.zone.get("BattVolt"))


class IZoneZoneRfSignalSensor(IZoneZoneEntity, SensorEntity):
    """RF signal strength of a wireless zone sensor.

    Tends to degrade before a sensor drops out entirely (goes "unknown" on
    its temperature sensor) - watching this can give earlier warning than
    waiting for the fault binary sensor to trip.
    """

    _attr_name = "Sensor signal"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_options = list(RF_SIGNAL_LEVELS.values())
    _attr_icon = "mdi:signal"

    def __init__(self, coordinator: IZoneCoordinator, index: int) -> None:
        super().__init__(coordinator, index)
        self._attr_unique_id = f"{coordinator.data.uid}_zone{self._index}_rf_signal"

    @property
    def native_value(self) -> str | None:
        return RF_SIGNAL_LEVELS.get(self.zone.get("RfSignal"))

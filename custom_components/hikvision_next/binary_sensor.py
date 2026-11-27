"""Platform for binary sensor integration."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.binary_sensor import (
    ENTITY_ID_FORMAT,
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util, slugify

from . import HikvisionConfigEntry
from .const import ACTIVITY_EVENT_IDS, EVENTS
from .hikvision_device import HikvisionDevice
from .isapi import AlertInfo, AnalogCamera, EventInfo, IPCamera
from .isapi.const import EVENT_IO


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HikvisionConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add binary sensors for hikvision events states."""

    device = entry.runtime_data

    entities: list[BinarySensorEntity] = []

    # Video Events & unified per-camera Activity sensor
    for camera in device.cameras:
        for event in camera.events_info:
            entities.append(EventBinarySensor(device, camera.id, event))
        entities.append(CameraActivityBinarySensor(device, camera))

    # General Events
    for event in device.events_info:
        entities.append(EventBinarySensor(device, 0, event))

    async_add_entities(entities)


class EventBinarySensor(BinarySensorEntity):
    """Event detection sensor."""

    _attr_has_entity_name = True
    _attr_is_on = False
    _attr_should_poll = False

    def __init__(self, device: HikvisionDevice, device_id: int, event: EventInfo) -> None:
        """Initialize."""
        self.device = device
        self.entity_id = ENTITY_ID_FORMAT.format(event.unique_id)
        self._attr_unique_id = self.entity_id
        self._attr_translation_key = event.id
        if event.id == EVENT_IO:
            self._attr_translation_placeholders = {"io_port_id": event.io_port_id}
        self._attr_device_class = EVENTS[event.id]["device_class"]
        self._attr_device_info = device.hass_device_info(device_id)
        self._attr_entity_registry_enabled_default = not event.disabled

        self._unsub_off_timer: CALLBACK_TYPE | None = None
        self._event_started_at: str | None = None
        self._last_event_at: str | None = None
        self._detection_target: str | None = None
        self._region_id: int | None = None
        self._pulse_count: int = 0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes for the event sensor."""
        return {
            "event_started_at": self._event_started_at,
            "last_event_at": self._last_event_at,
            "detection_target": self._detection_target,
            "region_id": self._region_id,
            "pulse_count": self._pulse_count,
        }

    async def async_added_to_hass(self) -> None:
        """Register entity in live device lookup map."""
        await super().async_added_to_hass()
        self.device.event_sensors[self._attr_unique_id] = self

    async def async_will_remove_from_hass(self) -> None:
        """Unregister entity and cancel active hold timer."""
        self._cancel_off_timer()
        if self.device.event_sensors.get(self._attr_unique_id) is self:
            self.device.event_sensors.pop(self._attr_unique_id, None)
        await super().async_will_remove_from_hass()

    @callback
    def _cancel_off_timer(self) -> None:
        """Cancel any pending off timer."""
        if self._unsub_off_timer is not None:
            self._unsub_off_timer()
            self._unsub_off_timer = None

    @callback
    def async_handle_alert(self, alert: AlertInfo) -> None:
        """Handle incoming ISAPI alert and reset hold timer."""
        if alert.event_state == "inactive":
            return

        now_iso = dt_util.utcnow().isoformat()
        if not self._attr_is_on:
            self._event_started_at = now_iso
            self._pulse_count = 0
            self._detection_target = None
            self._region_id = None

        self._attr_is_on = True
        self._pulse_count += 1
        self._last_event_at = now_iso
        if alert.detection_target is not None:
            self._detection_target = alert.detection_target
        if alert.region_id:
            self._region_id = alert.region_id

        self._cancel_off_timer()
        if self.hass is not None:
            self._unsub_off_timer = async_call_later(
                self.hass,
                self.device.event_hold_seconds,
                self._async_turn_off,
            )
            self.async_write_ha_state()

    @callback
    def _async_turn_off(self, _now: datetime) -> None:
        """Turn sensor off when hold window expires."""
        self._unsub_off_timer = None
        self._attr_is_on = False
        if self.hass is not None:
            self.async_write_ha_state()


class CameraActivityBinarySensor(BinarySensorEntity):
    """Unified per-camera activity binary sensor."""

    _attr_has_entity_name = True
    _attr_is_on = False
    _attr_should_poll = False
    _attr_entity_registry_enabled_default = True
    _attr_device_class = BinarySensorDeviceClass.MOTION
    _attr_translation_key = "activity"

    def __init__(self, device: HikvisionDevice, camera: AnalogCamera | IPCamera) -> None:
        """Initialize."""
        self.device = device
        self.camera_id = camera.id
        object_id = f"{slugify(device.device_info.serial_no.lower())}_{camera.id}_activity"
        self.entity_id = ENTITY_ID_FORMAT.format(object_id)
        self._attr_unique_id = self.entity_id
        self._attr_device_info = device.hass_device_info(camera.id)

        self._unsub_off_timer: CALLBACK_TYPE | None = None
        self._event_started_at: str | None = None
        self._last_event_at: str | None = None
        self._event_types_seen: list[str] = []
        self._detection_targets: set[str] = set()
        self._pulse_count: int = 0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes for the unified activity sensor."""
        return {
            "event_started_at": self._event_started_at,
            "last_event_at": self._last_event_at,
            "event_types_seen": list(self._event_types_seen),
            "has_line_crossing": "linedetection" in self._event_types_seen,
            "detection_targets": sorted(self._detection_targets),
            "pulse_count": self._pulse_count,
        }

    async def async_added_to_hass(self) -> None:
        """Register entity in live device activity lookup map."""
        await super().async_added_to_hass()
        self.device.activity_sensors[self.camera_id] = self

    async def async_will_remove_from_hass(self) -> None:
        """Unregister entity and cancel active hold timer."""
        self._cancel_off_timer()
        if self.device.activity_sensors.get(self.camera_id) is self:
            self.device.activity_sensors.pop(self.camera_id, None)
        await super().async_will_remove_from_hass()

    @callback
    def _cancel_off_timer(self) -> None:
        """Cancel any pending off timer."""
        if self._unsub_off_timer is not None:
            self._unsub_off_timer()
            self._unsub_off_timer = None

    @callback
    def async_handle_alert(self, alert: AlertInfo) -> None:
        """Handle incoming ISAPI activity alert and reset hold timer."""
        if alert.event_state == "inactive" or alert.event_id not in ACTIVITY_EVENT_IDS:
            return

        now_iso = dt_util.utcnow().isoformat()
        if not self._attr_is_on:
            self._event_started_at = now_iso
            self._event_types_seen = []
            self._detection_targets = set()
            self._pulse_count = 0

        self._attr_is_on = True
        self._pulse_count += 1
        self._last_event_at = now_iso
        if alert.event_id not in self._event_types_seen:
            self._event_types_seen.append(alert.event_id)
        if alert.detection_target:
            self._detection_targets.add(alert.detection_target)

        self._cancel_off_timer()
        if self.hass is not None:
            self._unsub_off_timer = async_call_later(
                self.hass,
                self.device.event_hold_seconds,
                self._async_turn_off,
            )
            self.async_write_ha_state()

    @callback
    def _async_turn_off(self, _now: datetime) -> None:
        """Turn sensor off when hold window expires."""
        self._unsub_off_timer = None
        self._attr_is_on = False
        if self.hass is not None:
            self.async_write_ha_state()

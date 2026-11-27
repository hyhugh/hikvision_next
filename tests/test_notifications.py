"""Test event notifications."""

import pytest
from http import HTTPStatus
from homeassistant.core import HomeAssistant, Event
from custom_components.hikvision_next.notifications import EventNotificationsView
from custom_components.hikvision_next.const import HIKVISION_EVENT, RTSP_PORT_FORCED
from pytest_homeassistant_custom_component.common import MockConfigEntry
from unittest.mock import MagicMock
from tests.conftest import load_fixture, TEST_HOST_IP, TEST_CONFIG, TEST_CONFIG_OUTSIDE_NETWORK
from homeassistant.const import (
    STATE_ON,
    STATE_OFF
)


def mock_event_notification(file) -> MagicMock:
    """Mock incoming event notification request."""

    mock_request = MagicMock()
    mock_request.headers = {
        'Content-Type': 'application/xml; charset="UTF-8"',
    }
    mock_request.remote = TEST_HOST_IP
    async def read():
        payload = load_fixture("ISAPI/EventNotificationAlert", file)
        return payload.encode()
    mock_request.read = read
    return mock_request


@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_nvr_intrusion_detection_alert(
    hass: HomeAssistant, init_integration: MockConfigEntry,
) -> None:
    """Test incoming intrusion detection event alert from nvr."""

    entity_id = "binary_sensor.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_2_fielddetection"
    bus_events = []
    def bus_event_listener(event: Event) -> None:
        bus_events.append(event)
    hass.bus.async_listen(HIKVISION_EVENT, bus_event_listener)

    assert (sensor := hass.states.get(entity_id))
    assert sensor.state == STATE_OFF

    view = EventNotificationsView(hass)
    mock_request = mock_event_notification("nvr_2_fielddetection")
    response = await view.post(mock_request)

    assert response.status == HTTPStatus.OK
    assert (sensor := hass.states.get(entity_id))
    assert sensor.state == STATE_ON

    await hass.async_block_till_done()
    assert len(bus_events) == 1
    data = bus_events[0].data
    assert data["channel_id"] == 2
    assert data["event_id"] == "fielddetection"
    assert data["camera_name"] == "home"


@pytest.mark.parametrize("init_integration", ["DS-2CD2386G2-IU"], indirect=True)
async def test_ipc_intrusion_detection_alert(
    hass: HomeAssistant, init_integration: MockConfigEntry,
) -> None:
    """Test incoming intrusion detection event alert from ip camera."""

    entity_id = "binary_sensor.ds_2cd2386g2_iu00000000aawrj00000000_1_fielddetection"

    assert (sensor := hass.states.get(entity_id))
    assert sensor.state == STATE_OFF

    view = EventNotificationsView(hass)
    mock_request = mock_event_notification("ipc_1_fielddetection")
    response = await view.post(mock_request)

    assert response.status == HTTPStatus.OK
    assert (sensor := hass.states.get(entity_id))
    assert sensor.state == STATE_ON


@pytest.mark.parametrize("init_integration", ["DS-2TD1228-2-QA"], indirect=True)
async def test_ipc_motion_detection_on_thermometry_channel_alert(
    hass: HomeAssistant, init_integration: MockConfigEntry,
) -> None:
    """Test incoming motion detection event alert on thermometry channel from ip multi channel camera."""

    entity_id = "binary_sensor.ds_2td1228_2_qa_xxxxxxxxxxxxxxxxxx_2_motiondetection"

    assert (sensor := hass.states.get(entity_id))
    assert sensor.state == STATE_OFF

    view = EventNotificationsView(hass)
    mock_request = mock_event_notification("ipc_thermometry_motiondetection")
    response = await view.post(mock_request)

    assert response.status == HTTPStatus.OK
    assert (sensor := hass.states.get(entity_id))
    assert sensor.state == STATE_ON


@pytest.mark.parametrize("init_integration", ["DS-2CD2146G2-ISU"], indirect=True)
async def test_field_detection_alert(
    hass: HomeAssistant, init_integration: MockConfigEntry,
) -> None:
    """Test incoming field detection event with detection target."""

    entity_id = "binary_sensor.ds_2cd2146g2_isu00000000aawrg00000000_1_fielddetection"
    bus_events = []
    def bus_event_listener(event: Event) -> None:
        bus_events.append(event)
    hass.bus.async_listen(HIKVISION_EVENT, bus_event_listener)

    view = EventNotificationsView(hass)
    mock_request = mock_event_notification("fielddetection_human")
    response = await view.post(mock_request)

    assert response.status == HTTPStatus.OK
    assert (sensor := hass.states.get(entity_id))
    assert sensor.state == STATE_ON

    await hass.async_block_till_done()
    assert len(bus_events) == 1
    data = bus_events[0].data
    assert data["channel_id"] == 1
    assert data["event_id"] == "fielddetection"
    assert data["detection_target"] == "human"
    assert data["region_id"] == 3

    mock_request = mock_event_notification("fielddetection_vehicle")
    response = await view.post(mock_request)

    assert response.status == HTTPStatus.OK
    assert (sensor := hass.states.get(entity_id))
    assert sensor.state == STATE_ON

    await hass.async_block_till_done()
    assert len(bus_events) == 2
    data = bus_events[1].data
    assert data["channel_id"] == 1
    assert data["event_id"] == "fielddetection"
    assert data["detection_target"] == "vehicle"
    assert data["region_id"] == 2


@pytest.mark.parametrize(
    "init_multi_device_integration",
    [
        [
            {"model": "DS-7608NXI-I2", "config": TEST_CONFIG},
            {"model": "DS-2CD2T46G2-ISU", "config": TEST_CONFIG_OUTSIDE_NETWORK},
            {"model": "DS-2CD2346G2-ISU", "config": {**TEST_CONFIG_OUTSIDE_NETWORK, RTSP_PORT_FORCED: 5152}},
            {"model": "DS-2CD2T86G2-ISU", "config": {**TEST_CONFIG_OUTSIDE_NETWORK, RTSP_PORT_FORCED: 5153}},
        ]
    ],
    indirect=True,
)
async def test_nvr_and_cam_notification_alert(
    hass: HomeAssistant,
    init_multi_device_integration: list[MockConfigEntry],
) -> None:
    """Test incoming multiple notifications with 1 NVR in the same network et 3 cameras outside."""

    """A NVR IN THE SAME NETWORK without macAddress in notification"""
    entity_nvr_1_id = "binary_sensor.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_2_fielddetection"

    """ANOTHER CAMERAS OUTSIDE THE NETWORK with macAddress in notification"""
    entity_cam_1_id = "binary_sensor.ds_2cd2t46g2_isu_sl00000000aawrg00000000_1_io"
    entity_cam_2_id = "binary_sensor.ds_2cd2346g2_isu_sl00000000aawrj00000000_1_io"
    entity_cam_3_id = "binary_sensor.ds_2cd2t86g2_isu_sl00000000aawrae0000000_1_io"

    bus_events = []

    def bus_event_listener(event: Event) -> None:
        bus_events.append(event)

    hass.bus.async_listen(HIKVISION_EVENT, bus_event_listener)

    assert (sensor_cam_1 := hass.states.get(entity_cam_1_id))
    assert (sensor_cam_2 := hass.states.get(entity_cam_2_id))
    assert (sensor_cam_3 := hass.states.get(entity_cam_3_id))
    assert (sensor_nvr_1 := hass.states.get(entity_nvr_1_id))
    assert sensor_cam_1.state == STATE_OFF
    assert sensor_cam_2.state == STATE_OFF
    assert sensor_cam_3.state == STATE_OFF
    assert sensor_nvr_1.state == STATE_OFF

    """NOTIFICATION ON CAM 3 SENSOR"""
    view = EventNotificationsView(hass)
    mock_request = mock_event_notification("cam3_DS-2CD2T86G2-ISU_io_notification")
    response = await view.post(mock_request)

    assert response.status == HTTPStatus.OK

    assert (sensor_cam_1 := hass.states.get(entity_cam_1_id))
    assert (sensor_cam_2 := hass.states.get(entity_cam_2_id))
    assert (sensor_cam_3 := hass.states.get(entity_cam_3_id))
    assert (sensor_nvr_1 := hass.states.get(entity_nvr_1_id))
    assert sensor_cam_1.state == STATE_OFF
    assert sensor_cam_2.state == STATE_OFF
    assert sensor_cam_3.state == STATE_ON
    assert sensor_nvr_1.state == STATE_OFF

    """NOTIFICATION ON CAM 1 SENSOR"""
    view = EventNotificationsView(hass)
    mock_request = mock_event_notification("cam1_DS-2CD2T46G2-ISU_io_notification")
    response = await view.post(mock_request)

    assert response.status == HTTPStatus.OK

    assert (sensor_cam_1 := hass.states.get(entity_cam_1_id))
    assert (sensor_cam_2 := hass.states.get(entity_cam_2_id))
    assert (sensor_cam_3 := hass.states.get(entity_cam_3_id))
    assert (sensor_nvr_1 := hass.states.get(entity_nvr_1_id))
    assert sensor_cam_1.state == STATE_ON
    assert sensor_cam_2.state == STATE_OFF
    assert sensor_cam_3.state == STATE_ON
    assert sensor_nvr_1.state == STATE_OFF

    """NOTIFICATION WITHOUT MAC ADDRESS ON NVR"""
    view = EventNotificationsView(hass)
    mock_request = mock_event_notification("nvr_2_fielddetection")
    response = await view.post(mock_request)

    assert response.status == HTTPStatus.OK


    assert (sensor_cam_1 := hass.states.get(entity_cam_1_id))
    assert (sensor_cam_2 := hass.states.get(entity_cam_2_id))
    assert (sensor_cam_3 := hass.states.get(entity_cam_3_id))
    assert (sensor_nvr_1 := hass.states.get(entity_nvr_1_id))
    assert sensor_cam_1.state == STATE_ON
    assert sensor_cam_2.state == STATE_OFF
    assert sensor_cam_3.state == STATE_ON
    assert sensor_nvr_1.state == STATE_ON


def _mock_xml_request(xml: str, remote: str = TEST_HOST_IP) -> MagicMock:
    """Build a mocked aiohttp request with raw XML payload."""
    mock_request = MagicMock()
    mock_request.headers = {
        'Content-Type': 'application/xml; charset="UTF-8"',
    }
    mock_request.remote = remote

    async def read():
        return xml.encode("utf-8")

    mock_request.read = read
    return mock_request


@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_event_sensor_hold_timer_reset_and_auto_off(
    hass: HomeAssistant, init_integration: MockConfigEntry, freezer
) -> None:
    """Test EventBinarySensor push-driven resettable hold timer and dynamic options."""
    from datetime import timedelta
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed
    from custom_components.hikvision_next.const import CONF_EVENT_HOLD_SECONDS

    entry = init_integration
    device = entry.runtime_data
    entity_id = "binary_sensor.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_2_fielddetection"

    sensor_obj = device.event_sensors[entity_id]
    assert sensor_obj.should_poll is False

    view = EventNotificationsView(hass)
    response = await view.post(mock_event_notification("nvr_2_fielddetection"))
    assert response.status == HTTPStatus.OK

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == STATE_ON
    assert state.attributes["pulse_count"] == 1
    first_started = state.attributes["event_started_at"]
    assert first_started is not None

    # Advance 10s (less than default 15s hold) -> still ON
    freezer.tick(timedelta(seconds=10))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == STATE_ON

    # Second alert extends the hold timer by another 15s from now (t=10s -> expires at t=25s)
    await view.post(mock_event_notification("nvr_2_fielddetection"))
    state = hass.states.get(entity_id)
    assert state.state == STATE_ON
    assert state.attributes["pulse_count"] == 2
    assert state.attributes["event_started_at"] == first_started
    assert state.attributes["last_event_at"] > first_started

    # Advance another 10s (t=20s: past original 15s, but only 10s from second alert) -> still ON
    freezer.tick(timedelta(seconds=10))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == STATE_ON

    # Advance another 6s (t=26s: 16s after second alert) -> turns OFF automatically
    freezer.tick(timedelta(seconds=6))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state.state == STATE_OFF
    # Metadata remains readable after on -> off
    assert state.attributes["event_started_at"] == first_started
    assert state.attributes["pulse_count"] == 2

    # Dynamically update event_hold_seconds to 5s without reload
    hass.config_entries.async_update_entry(entry, options={CONF_EVENT_HOLD_SECONDS: 5})
    assert device.event_hold_seconds == 5

    await view.post(mock_event_notification("nvr_2_fielddetection"))
    assert hass.states.get(entity_id).state == STATE_ON
    freezer.tick(timedelta(seconds=6))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == STATE_OFF


@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_inactive_event_does_not_trigger_or_extend(
    hass: HomeAssistant, init_integration: MockConfigEntry, freezer
) -> None:
    """Test eventState=inactive does not turn on sensors, extend timers, or fire bus events."""
    from datetime import timedelta
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    entity_id = "binary_sensor.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_2_fielddetection"
    activity_id = "binary_sensor.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_2_activity"

    bus_events = []
    hass.bus.async_listen(HIKVISION_EVENT, bus_events.append)

    inactive_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <EventNotificationAlert version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
      <channelID>34</channelID>
      <eventType>fielddetection</eventType>
      <eventState>inactive</eventState>
    </EventNotificationAlert>
    """

    view = EventNotificationsView(hass)
    response = await view.post(_mock_xml_request(inactive_xml))
    assert response.status == HTTPStatus.OK
    await hass.async_block_till_done()

    assert hass.states.get(entity_id).state == STATE_OFF
    assert hass.states.get(activity_id).state == STATE_OFF
    assert len(bus_events) == 0

    # Turn ON with active alert
    await view.post(mock_event_notification("nvr_2_fielddetection"))
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == STATE_ON
    assert hass.states.get(activity_id).state == STATE_ON
    assert len(bus_events) == 1
    assert bus_events[0].data["event_state"] == "active"

    # Wait 10s, send inactive alert -> must NOT extend timer or increment pulse_count
    freezer.tick(timedelta(seconds=10))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    await view.post(_mock_xml_request(inactive_xml))
    await hass.async_block_till_done()

    assert hass.states.get(entity_id).state == STATE_ON
    assert hass.states.get(entity_id).attributes["pulse_count"] == 1
    assert hass.states.get(activity_id).attributes["pulse_count"] == 1
    assert len(bus_events) == 1

    # Advance 6s (total 16s from original active alert) -> should turn OFF (not extended by inactive)
    freezer.tick(timedelta(seconds=6))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == STATE_OFF
    assert hass.states.get(activity_id).state == STATE_OFF


@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_camera_activity_sensor_merges_events_and_ignores_faults(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test CameraActivityBinarySensor coalescing, metadata, and fault exclusion."""
    from datetime import timedelta
    from homeassistant.components.binary_sensor import BinarySensorDeviceClass
    import homeassistant.helpers.entity_registry as er
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    device = init_integration.runtime_data
    entity_registry = er.async_get(hass)

    # All 4 NVR cameras get an enabled-by-default Activity binary sensor
    for cam_id in (1, 2, 3, 4):
        act_id = f"binary_sensor.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_{cam_id}_activity"
        reg_entry = entity_registry.async_get(act_id)
        assert reg_entry is not None
        assert not reg_entry.disabled
        assert reg_entry.translation_key == "activity"
        state = hass.states.get(act_id)
        assert state is not None
        assert state.state == STATE_OFF
        assert state.attributes.get("device_class") == BinarySensorDeviceClass.MOTION
        assert device.activity_sensors[cam_id].should_poll is False

    view = EventNotificationsView(hass)
    cam2_activity = "binary_sensor.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_2_activity"
    cam2_videoloss = "binary_sensor.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_2_videoloss"

    # Non-activity event (videoloss) triggers its EventBinarySensor but NOT Activity
    videoloss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <EventNotificationAlert version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
      <channelID>34</channelID>
      <eventType>videoloss</eventType>
      <eventState>active</eventState>
    </EventNotificationAlert>
    """
    await view.post(_mock_xml_request(videoloss_xml))
    assert hass.states.get(cam2_videoloss).state == STATE_ON
    assert hass.states.get(cam2_activity).state == STATE_OFF

    # Activity event 1: motiondetection with human target
    motion_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <EventNotificationAlert version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
      <channelID>34</channelID>
      <eventType>VMD</eventType>
      <eventState>active</eventState>
      <DetectionRegionList>
        <DetectionRegionEntry>
          <regionID>1</regionID>
          <detectionTarget>human</detectionTarget>
        </DetectionRegionEntry>
      </DetectionRegionList>
    </EventNotificationAlert>
    """
    await view.post(_mock_xml_request(motion_xml))
    act_state = hass.states.get(cam2_activity)
    assert act_state.state == STATE_ON
    assert act_state.attributes["event_types_seen"] == ["motiondetection"]
    assert act_state.attributes["has_line_crossing"] is False
    assert act_state.attributes["detection_targets"] == ["human"]
    assert act_state.attributes["pulse_count"] == 1
    started_at = act_state.attributes["event_started_at"]

    # Activity event 2: linedetection with vehicle target
    line_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <EventNotificationAlert version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
      <channelID>34</channelID>
      <eventType>linedetection</eventType>
      <eventState>active</eventState>
      <DetectionRegionList>
        <DetectionRegionEntry>
          <regionID>2</regionID>
          <detectionTarget>vehicle</detectionTarget>
        </DetectionRegionEntry>
      </DetectionRegionList>
    </EventNotificationAlert>
    """
    await view.post(_mock_xml_request(line_xml))
    act_state = hass.states.get(cam2_activity)
    assert act_state.state == STATE_ON
    assert act_state.attributes["event_started_at"] == started_at
    assert act_state.attributes["event_types_seen"] == ["motiondetection", "linedetection"]
    assert act_state.attributes["has_line_crossing"] is True
    assert act_state.attributes["detection_targets"] == ["human", "vehicle"]
    assert act_state.attributes["pulse_count"] == 2

    # Hold timer expires -> turns OFF while retaining metadata
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=16))
    await hass.async_block_till_done()
    act_state = hass.states.get(cam2_activity)
    assert act_state.state == STATE_OFF
    assert act_state.attributes["has_line_crossing"] is True
    assert act_state.attributes["detection_targets"] == ["human", "vehicle"]
    assert act_state.attributes["pulse_count"] == 2


@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_unload_cancels_active_timers(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test unloading config entry cancels active hold timers cleanly."""
    from datetime import timedelta
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    entry = init_integration
    device = entry.runtime_data
    entity_id = "binary_sensor.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_2_fielddetection"
    activity_id = "binary_sensor.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_2_activity"

    view = EventNotificationsView(hass)
    await view.post(mock_event_notification("nvr_2_fielddetection"))
    assert hass.states.get(entity_id).state == STATE_ON
    assert hass.states.get(activity_id).state == STATE_ON
    assert device.event_sensors[entity_id]._unsub_off_timer is not None
    assert device.activity_sensors[2]._unsub_off_timer is not None

    event_sensor = device.event_sensors[entity_id]
    activity_sensor = device.activity_sensors[2]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert event_sensor._unsub_off_timer is None
    assert activity_sensor._unsub_off_timer is None
    assert device.event_sensors == {}
    assert device.activity_sensors == {}

    # Advancing time after unload should not raise or mutate anything
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
    await hass.async_block_till_done()


@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_disabled_or_missing_event_sensor_still_triggers_activity(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test disabled or missing EventBinarySensor still updates CameraActivityBinarySensor and fires bus event."""
    import homeassistant.helpers.entity_registry as er

    device = init_integration.runtime_data
    entity_registry = er.async_get(hass)
    cam3_motion = "binary_sensor.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_3_motiondetection"
    cam3_activity = "binary_sensor.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_3_activity"

    # Confirm cam3 motiondetection is disabled by integration in this fixture
    reg_entry = entity_registry.async_get(cam3_motion)
    assert reg_entry is not None
    assert reg_entry.disabled
    assert cam3_motion not in device.event_sensors

    bus_events = []
    hass.bus.async_listen(HIKVISION_EVENT, bus_events.append)

    view = EventNotificationsView(hass)
    # Channel 35 -> camera 3 (35 - 32 = 3)
    cam3_motion_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <EventNotificationAlert version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
      <channelID>35</channelID>
      <eventType>VMD</eventType>
      <eventState>active</eventState>
    </EventNotificationAlert>
    """
    resp = await view.post(_mock_xml_request(cam3_motion_xml))
    assert resp.status == HTTPStatus.OK
    await hass.async_block_till_done()

    assert hass.states.get(cam3_activity).state == STATE_ON
    assert hass.states.get(cam3_activity).attributes["event_types_seen"] == ["motiondetection"]
    assert len(bus_events) == 1
    assert bus_events[0].data["channel_id"] == 3
    assert bus_events[0].data["event_id"] == "motiondetection"

    # Now remove cam3_motion from entity registry completely -> Activity still fires cleanly
    entity_registry.async_remove(cam3_motion)
    resp = await view.post(_mock_xml_request(cam3_motion_xml))
    assert resp.status == HTTPStatus.OK
    await hass.async_block_till_done()

    assert hass.states.get(cam3_activity).state == STATE_ON
    assert hass.states.get(cam3_activity).attributes["pulse_count"] == 2
    assert len(bus_events) == 2

    # Non-existent camera channel with neither event sensor nor activity sensor -> raises ValueError inside trigger_sensor
    from custom_components.hikvision_next.isapi import AlertInfo

    view.device = device
    with pytest.raises(ValueError, match="Entity not found"):
        view.trigger_sensor(AlertInfo(channel_id=99, io_port_id=0, event_id="motiondetection"))

"""Tests for specific ISAPI responses."""

import respx
import httpx
from contextlib import suppress
from custom_components.hikvision_next.isapi import StorageInfo
from tests.conftest import mock_endpoint, load_fixture


@respx.mock
async def test_storage(mock_isapi):
    isapi = mock_isapi

    mock_endpoint("ContentMgmt/Storage", "hdd1")
    storage_list = await isapi.get_storage_devices()
    assert len(storage_list) == 1
    assert storage_list[0] == StorageInfo(
        id=1,
        name="hdd1",
        type="SATA",
        status="ok",
        capacity=1907729,
        freespace=0,
        property="RW",
        ip="",
    )

    mock_endpoint("ContentMgmt/Storage", "hdd1_nas1")
    storage_list = await isapi.get_storage_devices()
    assert len(storage_list) == 2
    assert storage_list[0].type == "SATA"
    assert storage_list[1].type == "NFS"
    assert storage_list[1].ip != ""

    mock_endpoint("ContentMgmt/Storage", status_code=500)
    with suppress(Exception):
        storage_list = await isapi.get_storage_devices()
        assert len(storage_list) == 0


@respx.mock
async def test_notification_hosts(mock_isapi):
    isapi = mock_isapi

    mock_endpoint("Event/notification/httpHosts", "nvr_single_item")
    host_nvr = await isapi.get_alarm_server()

    mock_endpoint("Event/notification/httpHosts", "ipc_list")
    host_ipc = await isapi.get_alarm_server()

    assert host_nvr == host_ipc


@respx.mock
async def test_update_notification_hosts(mock_isapi):
    isapi = mock_isapi

    def update_side_effect(request, route):
        payload = load_fixture("ISAPI/Event.notification.httpHosts", "set_alarm_server_payload")
        if request.content.decode("utf-8") != payload:
            raise AssertionError("Request content does not match expected payload")
        return httpx.Response(200)

    mock_endpoint("Event/notification/httpHosts", "nvr_single_item")
    url = f"{isapi.host}/ISAPI/Event/notification/httpHosts"
    endpoint = respx.put(url).mock(side_effect=update_side_effect)
    await isapi.set_alarm_server("http://1.0.0.11:8123", "/api/hikvision")

    assert endpoint.called


@respx.mock
async def test_update_notification_hosts_from_ipaddress_to_hostname(mock_isapi):
    isapi = mock_isapi

    def update_side_effect(request, route):
        payload = load_fixture("ISAPI/Event.notification.httpHosts", "set_alarm_server_outside_network_payload")
        if request.content.decode("utf-8") != payload:
            raise AssertionError("Request content does not match expected payload")
        return httpx.Response(200)

    mock_endpoint("Event/notification/httpHosts", "nvr_single_item")
    url = f"{isapi.host}/ISAPI/Event/notification/httpHosts"
    endpoint = respx.put(url).mock(side_effect=update_side_effect)
    await isapi.set_alarm_server("https://ha.hostname.domain", "/api/hikvision")

    assert endpoint.called


def test_parse_event_notification_event_state_and_backward_compat():
    """Test eventState parsing and AlertInfo default backward compatibility."""
    from custom_components.hikvision_next.isapi import AlertInfo, ISAPIClient

    # AlertInfo backward compatibility (default event_state="active")
    legacy_alert = AlertInfo(1, 0, "motiondetection")
    assert legacy_alert.event_state == "active"

    # Case-insensitive eventState parsing
    for raw_state, expected in [
        ("active", "active"),
        ("Active", "active"),
        ("INACTIVE", "inactive"),
        ("  inactive  ", "inactive"),
    ]:
        xml = f"""
        <EventNotificationAlert version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
            <channelID>1</channelID>
            <eventType>VMD</eventType>
            <eventState>{raw_state}</eventState>
        </EventNotificationAlert>
        """
        alert = ISAPIClient.parse_event_notification(xml)
        assert alert.event_id == "motiondetection"
        assert alert.event_state == expected

    # Missing eventState defaults to "active"
    xml_no_state = """
    <EventNotificationAlert version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
        <channelID>1</channelID>
        <eventType>linedetection</eventType>
    </EventNotificationAlert>
    """
    alert = ISAPIClient.parse_event_notification(xml_no_state)
    assert alert.event_state == "active"


def test_parse_event_notification_multi_region_and_malformed():
    """Test DetectionRegionEntry list handling and malformed/missing regionID resilience."""
    from custom_components.hikvision_next.isapi import ISAPIClient

    # Multiple DetectionRegionEntry items (xmltodict produces a list)
    multi_xml = """
    <EventNotificationAlert version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
        <channelID>2</channelID>
        <eventType>fielddetection</eventType>
        <eventState>active</eventState>
        <DetectionRegionList>
            <DetectionRegionEntry>
                <regionID>3</regionID>
                <detectionTarget>human</detectionTarget>
            </DetectionRegionEntry>
            <DetectionRegionEntry>
                <regionID>4</regionID>
                <detectionTarget>vehicle</detectionTarget>
            </DetectionRegionEntry>
        </DetectionRegionList>
    </EventNotificationAlert>
    """
    alert = ISAPIClient.parse_event_notification(multi_xml)
    assert alert.channel_id == 2
    assert alert.event_id == "fielddetection"
    assert alert.detection_target == "human"
    assert alert.region_id == 3

    # Malformed regionID & missing detectionTarget on first entry, valid on second
    malformed_xml = """
    <EventNotificationAlert version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
        <channelID>2</channelID>
        <eventType>linedetection</eventType>
        <eventState>active</eventState>
        <DetectionRegionList>
            <DetectionRegionEntry>
                <regionID>not-a-number</regionID>
                <detectionTarget></detectionTarget>
            </DetectionRegionEntry>
            <DetectionRegionEntry>
                <regionID>7</regionID>
                <detectionTarget>vehicle</detectionTarget>
            </DetectionRegionEntry>
        </DetectionRegionList>
    </EventNotificationAlert>
    """
    alert = ISAPIClient.parse_event_notification(malformed_xml)
    assert alert.detection_target == "vehicle"
    assert alert.region_id == 7

    # Single entry with malformed regionID and no detectionTarget
    single_bad_xml = """
    <EventNotificationAlert version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
        <channelID>1</channelID>
        <eventType>motiondetection</eventType>
        <eventState>active</eventState>
        <DetectionRegionList>
            <DetectionRegionEntry>
                <regionID>bad</regionID>
            </DetectionRegionEntry>
        </DetectionRegionList>
    </EventNotificationAlert>
    """
    alert = ISAPIClient.parse_event_notification(single_bad_xml)
    assert alert.detection_target is None
    assert alert.region_id == 0

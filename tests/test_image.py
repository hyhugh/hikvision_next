"""Tests for image platform."""

import logging

import pytest
from homeassistant.components.image import DOMAIN as IMAGE_DOMAIN
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry


@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_image_snapshot_entity_domain(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test snapshot ImageEntity uses image domain without wrong-domain warning."""
    entity_ids = hass.states.async_entity_ids(IMAGE_DOMAIN)
    assert "image.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_101_snapshot" in entity_ids

    wrong_domain_warnings = [
        record.message
        for record in caplog.records
        if record.levelno >= logging.WARNING and "wrong domain" in record.message
    ]
    assert wrong_domain_warnings == []

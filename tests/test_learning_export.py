"""Tests for exporting what SAT learned to a file."""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.storage import Store
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sat.const import CONF_DEVICE, CONF_MQTT_TOPIC, DOMAIN
from custom_components.sat.learning_export import EXPORT_FORMAT, async_build_export
from tests.const import DEFAULT_USER_DATA

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


async def test_the_export_holds_the_stores_without_the_address(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Salon",
        data={**DEFAULT_USER_DATA, CONF_DEVICE: "socket://otgw:25238", CONF_MQTT_TOPIC: "OTGW"},
        options={"floor_area": 87},
    )
    entry.add_to_hass(hass)
    store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.heat_budget")
    await store.async_save({"theta": [0.08, 11.0]})

    export = await async_build_export(hass, entry)

    assert export["format"] == EXPORT_FORMAT
    assert export["stores"] == {"heat_budget": {"theta": [0.08, 11.0]}}
    assert export["options"] == {"floor_area": 87}
    assert CONF_DEVICE not in export["data"]
    assert CONF_MQTT_TOPIC not in export["data"]


async def test_the_climate_writes_the_file(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.test_inside_sensor", "20.0")
    hass.states.async_set("sensor.test_outside_sensor", "5.0")
    entry = MockConfigEntry(domain=DOMAIN, title="Salon", data=DEFAULT_USER_DATA)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await hass.services.async_call(
        DOMAIN,
        "export_learning",
        {"entity_id": entry.runtime_data.climate.entity_id},
        blocking=True,
    )

    def read_exports() -> list[str]:
        folder = Path(hass.config.config_dir)
        return [path.read_text("utf-8") for path in folder.glob("sat_export_salon_*.json")]

    files = await hass.async_add_executor_job(read_exports)
    assert len(files) == 1
    export = json.loads(files[0])
    assert export["title"] == "Salon"
    assert "flame" in export["stores"]
    assert await hass.config_entries.async_unload(entry.entry_id)

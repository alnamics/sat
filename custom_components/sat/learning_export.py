"""Write what SAT learned to one file, kept as a spare for the Smart Heat Budget Controller.

The file holds the stored state of the heat budget, the flame history, the running totals, the
boiler diagnostics and the mould risk, with the entry's settings. The gateway's address is left
out. Nothing in SAT reads the file back.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .const import CONF_DEVICE, CONF_MQTT_TOPIC, DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

EXPORT_FORMAT = "sat-learning"
EXPORT_VERSION = 1
EXPORTED_STORES = ("heat_budget", "flame", "boiler_stats", "boiler_diagnostics", "mould")
# Where the boiler is reached stays out of a file that may be passed around
PRIVATE_DATA = (CONF_DEVICE, CONF_MQTT_TOPIC)


async def async_build_export(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """Return the export of an entry from what is stored now."""
    stores: dict[str, Any] = {}
    for name in EXPORTED_STORES:
        store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.{name}")
        if (data := await store.async_load()) is not None:
            stores[name] = data
    return {
        "format": EXPORT_FORMAT,
        "version": EXPORT_VERSION,
        "exported_at": dt_util.utcnow().isoformat(),
        "title": entry.title,
        "data": {key: value for key, value in entry.data.items() if key not in PRIVATE_DATA},
        "options": dict(entry.options),
        "stores": stores,
    }


async def async_export_learning(hass: HomeAssistant, entry: ConfigEntry) -> Path:
    """Write the export to the configuration folder and return its path."""
    payload = await async_build_export(hass, entry)
    stamp = dt_util.now().strftime("%Y%m%d_%H%M")
    path = Path(hass.config.path(f"sat_export_{slugify(entry.title)}_{stamp}.json"))
    text = json.dumps(payload, ensure_ascii=False, indent=1, default=str)
    await hass.async_add_executor_job(path.write_text, text, "utf-8")
    return path

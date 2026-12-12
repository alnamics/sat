"""Read what other entities report: power, room temperatures, weather, water and humidity.

These only look at Home Assistant's states and convert units; the climate decides what to do
with them. Kept apart from the climate so its control code stays readable.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.components import sensor, weather
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfPower,
    UnitOfSpeed,
    UnitOfTemperature,
    UnitOfVolume,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import (
    PowerConverter,
    SpeedConverter,
    TemperatureConverter,
    VolumeConverter,
)

from .helpers import float_value, is_state_stale

if TYPE_CHECKING:
    from collections.abc import Iterable

    from homeassistant.core import HomeAssistant

# One forecast hour: when, the temperature and the cloud cover
type ForecastHour = tuple[datetime, float | None, float | None]

FORECAST_HOURS = 24


def power_kw(hass: HomeAssistant, entity_id: str, max_age: float) -> float | None:
    """Return a power sensor's reading in kW, or None while it is unknown."""
    state = hass.states.get(entity_id)
    if (
        state is None
        or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE)
        or is_state_stale(state, max_age)
    ):
        return None
    value = float_value(state.state)
    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) or UnitOfPower.WATT
    if value is None or unit not in {member.value for member in UnitOfPower}:
        return None
    return PowerConverter.convert(value, unit, UnitOfPower.KILO_WATT)


def house_electricity(
    hass: HomeAssistant,
    entity_id: str | None,
    outside: Iterable[str],
    threshold: float,
    max_age: float,
) -> float | None:
    """Return the electricity used inside the house in kW, or None when it is not known.

    Loads outside the heated rooms are taken off; a reading above the threshold is such a load
    without a sensor of its own (a car charging on the drive) and is left out.
    """
    if entity_id is None or not entity_id:
        return None
    power = power_kw(hass, entity_id, max_age)
    if power is None:
        return None
    for other in outside:
        power -= max(power_kw(hass, other, max_age) or 0.0, 0.0)
    if threshold > 0 and power > threshold:
        return None
    return max(power, 0.0)


def rooms_mean_temperature(
    hass: HomeAssistant, own: float | None, entity_ids: Iterable[str]
) -> float | None:
    """Return the mean of the room sensor and the rooms' temperatures, if there are rooms."""
    values: list[float] = [] if own is None else [own]
    for entity_id in dict.fromkeys(entity_ids):
        state = hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            continue
        if (value := float_value(state.attributes.get("current_temperature"))) is not None:
            values.append(value)
    if len(values) < 2:  # noqa: PLR2004
        return None
    return sum(values) / len(values)


def wind_speed(hass: HomeAssistant, weather_entity_id: str | None) -> float | None:
    """Return the current wind speed of a weather entity, in km/h."""
    if (
        weather_entity_id is None
        or not weather_entity_id
        or (state := hass.states.get(weather_entity_id)) is None
    ):
        return None
    speed = float_value(state.attributes.get(weather.ATTR_WEATHER_WIND_SPEED))
    unit = state.attributes.get(weather.ATTR_WEATHER_WIND_SPEED_UNIT)
    if speed is None or speed < 0 or unit not in {member.value for member in UnitOfSpeed}:
        return None
    return SpeedConverter.convert(speed, unit, UnitOfSpeed.KILOMETERS_PER_HOUR)


def weather_air(
    hass: HomeAssistant, weather_entity_id: str | None
) -> tuple[float | None, float | None]:
    """Return the temperature (°C) and relative humidity a weather entity reports."""
    if (
        weather_entity_id is None
        or not weather_entity_id
        or (state := hass.states.get(weather_entity_id)) is None
    ):
        return None, None
    temperature = float_value(state.attributes.get(weather.ATTR_WEATHER_TEMPERATURE))
    humidity = float_value(state.attributes.get(weather.ATTR_WEATHER_HUMIDITY))
    unit = state.attributes.get(weather.ATTR_WEATHER_TEMPERATURE_UNIT)
    if temperature is not None and unit in {member.value for member in UnitOfTemperature}:
        temperature = TemperatureConverter.convert(temperature, unit, UnitOfTemperature.CELSIUS)
    return temperature, humidity


def hourly_forecast(entries: Any) -> list[ForecastHour]:  # noqa: ANN401
    """Read the first day of a weather entity's hourly forecast."""
    forecast: list[ForecastHour] = []
    for entry in entries[:FORECAST_HOURS] if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        if (when := dt_util.parse_datetime(str(entry.get("datetime")))) is None:
            continue
        temperature, cloud = entry.get("temperature"), entry.get("cloud_coverage")
        forecast.append(
            (
                dt_util.as_utc(when),
                float_value(temperature) if isinstance(temperature, int | float) else None,
                float_value(cloud) if isinstance(cloud, int | float) else None,
            )
        )
    return forecast


def water_meter_litres(hass: HomeAssistant, entity_id: str | None) -> float | None:
    """Return the total of a water meter in litres."""
    if entity_id is None or not entity_id or (state := hass.states.get(entity_id)) is None:
        return None
    if (value := float_value(state.state)) is None:
        return None
    unit = str(state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) or "")
    if unit not in {member.value for member in UnitOfVolume}:
        return None
    return VolumeConverter.convert(value, unit, UnitOfVolume.LITERS)


def device_humidity(hass: HomeAssistant, entity_id: str) -> float | None:
    """Return the humidity a room thermostat reports as a sensor of its own device.

    Z-Wave thermostats such as the Heatit Z-Temp2 give their humidity as a separate sensor
    entity instead of the climate's current_humidity.
    """
    registry = er.async_get(hass)
    if (entry := registry.async_get(entity_id)) is None or entry.device_id is None:
        return None

    for sibling in er.async_entries_for_device(registry, entry.device_id):
        if (
            sibling.domain == sensor.DOMAIN
            and (sibling.device_class or sibling.original_device_class)
            == sensor.SensorDeviceClass.HUMIDITY
            and (state := hass.states.get(sibling.entity_id)) is not None
            and (value := float_value(state.state)) is not None
        ):
            return value

    return None

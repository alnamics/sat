"""Heat budget control for slow emitters such as underfloor heating.

A boiler that cannot modulate below the heat the house needs has to burn in blocks. Instead of
deriving the block length from flow temperatures, the heat budget works in energy:

* a grey-box energy balance, learned online with recursive least squares, gives the heat loss
  coefficient H (kW/K) and, when a weather forecast with cloud cover is available, a solar gain S;
  the free heat of appliances and people is not learned but given: the long mean of the house's
  electricity when a power sensor is set, else a share per square metre of the floor area;
* with the forecast's wind speed it also learns how much more the house loses in wind, and uses
  that once the wind has varied enough to show a clear effect;
* the heat the house needs over the next period follows from H, the forecast outdoor temperature
  and a slow PI correction on the room error;
* the burner delivers that heat in one block per period at its minimum power, and heat that a hot
  water request or a boiler cut-out kept from being delivered is carried into the next period;
* with a comfort schedule it starts the recovery from a setback early enough to be on time, using
  the return-time model of Seem et al. (tau = a * dT + b * u, with u the recent heating demand).
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic, time
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.storage import Store

from .const import DOMAIN, PWMStatus

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

SECONDS_PER_HOUR = 3600.0

# Heat stored per kelvin in the rooms and the screed, which corrects the 24 h balance. It
# starts at the heat loss times the time constant of a typical heavy home and is learned only
# slowly: on days the room barely moves the balance cannot tell heat stored from heat lost, and
# a freely learned capacity took up a heat loss that was too low (a flat went to 20 kWh/K, a
# time constant of two weeks). Days the room clearly rises or falls still move it
CAPACITY_TIME_CONSTANT_HOURS = 80.0
CAPACITY_VARIANCE = 0.05
# How uncertain the capacity may become again over weeks without a clear change of the room,
# with each refit weighed down; days that do change it then move it within a week or two
CAPACITY_VARIANCE_LIMIT = 1.0
# A light house cools in little more than a day, a heavy flat with screed floors in a week (an
# 87 m² flat with screed floors stored 11 kWh/K at 80 W/K, a time constant of 140 hours)
CAPACITY_TIME_CONSTANT_BOUNDS = (30.0, 200.0)
# The balance is fitted every hour to the whole day of hours, so each hour enters it about this
# many times: the capacity gives each fit this much less weight, and an unusual afternoon moves
# it once instead of with every hour it stays in the day (a 10 hour pause took a flat from 6 to
# 10 kWh/K in one evening). The heat loss is well determined by every fit and keeps full weight
CAPACITY_REFIT_WEIGHT = 24.0
# Hours without any space heating in a row: through such a pause the free heat of sun, people
# and appliances keeps the house warm and reads as a large capacity and a small heat loss, so
# those hours and the ones the screed takes to catch up after them are left out of the balance,
# the sun and the wind. Leaving out the whole day instead stopped all learning for a day after
# every sunny afternoon
CAPACITY_PAUSE_HOURS = 4
PAUSE_SETTLE_HOURS = 3
# A room falling this fast is being aired: that hour and the next one teach nothing about the
# house, as the heat that went out of the window looks like a bigger loss, wind or a light house
AIRING_DROP_K = 0.3
AIRING_DROP_SECONDS = 1800.0
AIRING_SETTLE_SECONDS = 3600.0
# Version of the saved model; 2 drops the wind and capacity learned from aired hours before it,
# 3 starts the capacity over from the heat loss and lets the heat loss move quickly again,
# 4 drops the integral that made up for the heat loss learned too low before that, 5 starts the
# capacity over once more, as long pauses without heating had taken it up (and H down), 6 adds
# the free heat to the balance: H, the capacity and the wind are learned anew, the day of hours
# (which had no free heat) and the integral are dropped
MODEL_VERSION = 6
CAPACITY_MODEL_VERSION = 6
INTEGRAL_MODEL_VERSION = 6
HOURS_MODEL_VERSION = 6
# Models before this one also learned the wind and kept hours from aired days
AIRING_MODEL_VERSION = 2
# The heat loss is this uncertain again after a capacity reset, so it settles within a day
HEAT_LOSS_RESET_VARIANCE = 1e-3
BUILDING_CAPACITY_BOUNDS = (1.0, 20.0)
# Learning: one record per hour, a balance over the last day, about two weeks of memory. Four
# days let H follow the free heat of the week (a dehumidifier, a week at home) and took a flat
# from 91 to 61 W/K in a mild fortnight; the free heat is now given, so H can change slowly
LEARNING_WINDOW_HOURS = 24
LEARNING_FORGETTING = 0.997
# The capacity keeps the shorter memory: only days the room clearly changed move it, and each
# refit weighs little, so with two weeks of memory it would take a season to settle
CAPACITY_FORGETTING = 0.99
LEARNING_MINIMUM_UPDATES = 12
# Covariance is kept below this many times its starting value
COVARIANCE_LIMIT_FACTOR = 10.0
# An hour with a gap in the data says nothing reliable about the balance
MAXIMUM_STEP_SECONDS = 300.0
# An hour with at least this share measured is scaled up to the full hour; a shorter one is
# left out of the window, which keeps the other hours
MINIMUM_HOUR_COVERAGE = 0.5
# The day window learns once it holds this many hours, and drops hours older than a day
LEARNING_MINIMUM_HOURS = 20
LEARNING_WINDOW_SPAN_HOURS = 26.0
# The forecast adds its trend to the measured outside temperature, within this much
FORECAST_TREND_LIMIT = 5.0
HEAT_LOSS_BOUNDS = (0.02, 0.6)
# An hour with less sun than this (sun height times clear sky, summed over the hour) is dark
DARK_SUN_HOURS = 0.02
LEARNING_MINIMUM_DARK_HOURS = 8
# The sun is learned only from clearly sunny hours, once per new one: on a grey day a little
# sun would carry all the free heat of cooking and people, and refitting the same day every
# hour would harden that into the estimate
SUNNY_HOUR_SUN_HOURS = 0.1
LEARNING_MINIMUM_SUN_HOURS = 1.0
SOLAR_GAIN_BOUNDS = (0.0, 3.0)
# Wind: the heat loss rises by this share per km/h above the usual wind. It is learned from the
# dark hours on top of H and used only once the wind has varied and the effect is clear
# At most 3 % more loss per 10 km/h: more took free heat that changed with the weather for wind
# (a flat learned 7.9 % at the old 8 % bound, where three weeks of weather showed 0.4 %)
WIND_SENSITIVITY_BOUNDS = (0.0, 0.003)
WIND_MEAN_HOURS = 96.0
WIND_MINIMUM_UPDATES = 48
WIND_MINIMUM_SPREAD = 4.0
WIND_MINIMUM_SENSITIVITY = 0.0015
WIND_FACTOR_BOUNDS = (0.8, 1.5)
# Before anything is learned: about what a flat of 80-100 m² loses per kelvin
DEFAULT_HEAT_LOSS_KW_PER_K = 0.12
# Free heat: the electricity used in the house ends up as heat in it. Its mean over a week is
# steady enough (hour by hour it only adds noise: a kettle, a washing machine draining warm
# water); until a day of it is known the floor area gives the free heat
# Free heat per square metre of heated floor (people, cooking, appliances), as building energy
# calculations take it; an 87 m² flat used 0.47 kW of electricity on average
FREE_HEAT_W_PER_M2 = 6.0
ELECTRIC_MEAN_HOURS = 168.0
ELECTRIC_MINIMUM_HOURS = 24.0
FREE_HEAT_BOUNDS = (0.0, 3.0)
# The rooms may be this much warmer or cooler on average than the room sensor
INDOOR_OFFSET_LIMIT_K = 3.0

# Room error correction, in kelvin of outside temperature per kelvin of room error. The
# proportional part brings the room back in hours rather than days; the integral takes up what
# the model gets wrong (free heat, a heat loss that is off). It works within a kelvin and a half
# of the target, not while the house recovers from a raised target, so a change of target does
# not wind it up; a narrower band left a room stuck half a kelvin low on a cold, windy day
PROPORTIONAL_GAIN = 8.0
INTEGRAL_HOURS = 1.5
INTEGRAL_LIMIT_K = 8.0
INTEGRAL_BAND_K = 1.5
# A heat loss learned closer takes over the integral's heat; a change this big is logged
INTEGRAL_HANDOVER_LOG_K = 0.5
# A room this far above its target gets no heat at all
SURPLUS_STOP_K = 0.5
# After the target is lowered the house coasts down to it; heating resumes this close to it,
# early enough for the screed to hold the room there
COAST_TARGET_DROP = 0.2
COAST_END_K = 0.2
# The hour being measured is saved this often, so a restart loses little of it
PARTIAL_HOUR_SAVE_SECONDS = 300.0
# A saved hour is continued when the restart took no longer than this
PARTIAL_HOUR_MAXIMUM_GAP_SECONDS = 900.0
# A block or a period running at a restart this short goes on where it was, with the heat owed;
# after a longer one the budget plans afresh
RESUME_MAXIMUM_GAP_SECONDS = 900.0

# Boiler cut-outs in one block that end it, because the water cannot take the heat
CUT_SHORT_BURNS_TO_END_BLOCK = 2
# A boiler relights a lost flame by itself; this many in one block end it well before the
# boiler locks out (a Baxi board after about 12), and the heat stays owed for the next block
FLAME_LOSSES_TO_END_BLOCK = 4

# Recovery from a setback: hours per kelvin and hours at full demand, bounded
PREHEAT_DEFAULT_HOURS_PER_K = 2.0
PREHEAT_DEFAULT_DEMAND_HOURS = 1.0
PREHEAT_MAXIMUM_HOURS = 8.0
PREHEAT_REACHED_MARGIN = 0.1
PREHEAT_MINIMUM_RISE = 0.3
DEMAND_SMOOTHING_HOURS = 24.0
# The screed keeps heating after the burner stops, so comfort can end this much earlier
OPTIMUM_STOP_SECONDS = 3600.0
# A house that needs more than the minimum power is handed back to modulation
OVERLOAD_SMOOTHING_HOURS = 1.0
OVERLOAD_ENTER = 1.1
OVERLOAD_EXIT = 0.85
OVERLOAD_ENTER_SECONDS = 2 * 3600.0
OVERLOAD_EXIT_SECONDS = 3600.0
OVERLOAD_ROOM_DEFICIT = 0.2
# A hot water reheat this close to the next period starts that period's block at once,
# while the boiler is still warm, instead of lighting it again a little later
PIGGYBACK_SHARE = 1 / 3
# A target this much higher starts a new period at once; this much lower ends a recovery
TARGET_RAISE_RESTART = 0.5
RECOVERY_CANCEL_DROP = 0.2


def solar_elevation(when: datetime, latitude: float, longitude: float) -> float:
    """Return the solar elevation in degrees (NOAA approximation, about 1 degree)."""
    utc = when.astimezone(UTC) if when.tzinfo is not None else when
    hours = utc.hour + utc.minute / 60 + utc.second / 3600
    gamma = 2 * math.pi / 365 * (utc.timetuple().tm_yday - 1 + (hours - 12) / 24)
    declination = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2 * gamma)
        + 0.000907 * math.sin(2 * gamma)
        - 0.002697 * math.cos(3 * gamma)
        + 0.00148 * math.sin(3 * gamma)
    )
    equation_of_time = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2 * gamma)
        - 0.040849 * math.sin(2 * gamma)
    )
    solar_minutes = hours * 60 + equation_of_time + 4 * longitude
    hour_angle = math.radians(solar_minutes / 4 - 180)
    phi = math.radians(latitude)
    cos_zenith = math.sin(phi) * math.sin(declination) + math.cos(phi) * math.cos(
        declination
    ) * math.cos(hour_angle)
    return math.degrees(math.asin(min(max(cos_zenith, -1.0), 1.0)))


def sun_factor(when: datetime, latitude: float, longitude: float, cloud_coverage: float) -> float:
    """Return 0..1 for how much sun can reach the windows: sun height times clear sky."""
    height = math.sin(math.radians(solar_elevation(when, latitude, longitude)))
    return max(0.0, height) * (1 - min(max(cloud_coverage, 0.0), 100.0) / 100)


def heat_budget_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.heat_budget")


@dataclass(slots=True)
class HeatBudgetInputs:
    """What the heat budget needs from one control step."""

    now: float
    wall_time: datetime
    indoor: float | None
    target: float | None
    outdoor: float | None
    heating_power_kw: float
    minimum_power_kw: float
    flame_active: bool
    hot_water_active: bool
    outdoor_forecast: float | None = None
    outdoor_forecast_now: float | None = None
    solar: float | None = None
    solar_forecast: float | None = None
    # km/h
    wind: float | None = None
    cut_short_burn_ends: tuple[float, ...] = ()
    flame_loss_ends: tuple[float, ...] = ()
    comfort: bool | None = None
    next_comfort_change: datetime | None = None
    setback: float = 0.0
    # False while no loop can take heat (all valves closed); nothing is owed then
    heating_allowed: bool = True
    # A window is open (contact sensor or detected): the hour teaches nothing about the house
    window_open: bool = False
    # Mean temperature of the rooms (the room sensor and the areas): the house loses heat from
    # all of them, while the room error stays on the room sensor
    indoor_mean: float | None = None
    # Electricity used inside the house in kW, without loads outside it; None when not known
    electric_power_kw: float | None = None


@dataclass(slots=True)
class _Hour:
    heat_kwh: float = 0.0
    kelvin_hours: float = 0.0
    sun_hours: float = 0.0
    seconds: float = 0.0
    indoor_start: float | None = None
    indoor_end: float | None = None
    wall_end: float | None = None
    # Wind speed times the temperature difference, the wind speed, and the seconds it was known
    wind_kelvin_hours: float = 0.0
    wind_hours: float = 0.0
    wind_seconds: float = 0.0
    # Burns the boiler cut out or lost in this hour: the heat came late, in a later hour
    cut_outs: float = 0.0
    # Free heat of appliances and people over the hour
    free_kwh: float = 0.0

    def to_list(self) -> list[float | None]:
        return [
            self.heat_kwh,
            self.kelvin_hours,
            self.sun_hours,
            self.seconds,
            self.indoor_start,
            self.indoor_end,
            self.wall_end,
            self.wind_kelvin_hours,
            self.wind_hours,
            self.wind_seconds,
            self.cut_outs,
            self.free_kwh,
        ]

    @property
    def has_wind(self) -> bool:
        return self.seconds > 0 and self.wind_seconds >= MINIMUM_HOUR_COVERAGE * self.seconds

    @classmethod
    def from_list(cls, values: object) -> _Hour | None:
        # Hours saved before the wind was recorded have seven values, before the cut-outs ten,
        # before the free heat eleven
        if not isinstance(values, list) or len(values) not in (7, 10, 11, len(cls.__slots__)):
            return None
        numbers = [float(value) for value in values if isinstance(value, int | float)]
        if len(numbers) != len(values):
            return None
        return cls(*numbers)


def _warming(hours: list[_Hour]) -> float:
    """Sum of each hour's own indoor temperature change, so a missing hour leaves no jump."""
    return sum((h.indoor_end or 0.0) - (h.indoor_start or 0.0) for h in hours)


def _balance(hours: list[_Hour], capacity: float) -> tuple[float, float, float]:
    """Return the heat, the kelvin hours and the heat stored in the house over these hours.

    The heat is the boiler's and the free heat of appliances and people together.
    """
    heat = sum(h.heat_kwh + h.free_kwh for h in hours)
    kelvin_hours = sum(h.kelvin_hours for h in hours)
    return heat, kelvin_hours, capacity * _warming(hours)


class _RecursiveLeastSquares:
    """Recursive least squares with forgetting for a small parameter vector."""

    def __init__(self, theta: list[float], variance: list[float], forgetting: float) -> None:
        self.theta: list[float] = [float(value) for value in theta]
        size = len(theta)
        self.p: list[list[float]] = [
            [variance[i] if i == j else 0.0 for j in range(size)] for i in range(size)
        ]
        self.forgetting = forgetting
        self.limits = [value * COVARIANCE_LIMIT_FACTOR for value in variance]
        self.updates = 0

    def update(self, x: list[float], y: float) -> None:
        size = len(self.theta)
        px = [sum(self.p[i][j] * x[j] for j in range(size)) for i in range(size)]
        denominator = self.forgetting + sum(x[i] * px[i] for i in range(size))
        if denominator <= 0:
            return

        gain = [value / denominator for value in px]
        error = y - sum(self.theta[i] * x[i] for i in range(size))
        self.theta = [self.theta[i] + gain[i] * error for i in range(size)]
        self.p = [
            [(self.p[i][j] - gain[i] * px[j]) / self.forgetting for j in range(size)]
            for i in range(size)
        ]
        # A parameter that is never excited (no sun without a forecast) would see its
        # covariance grow without bound under forgetting
        factor = min(self.limits[i] / self.p[i][i] for i in range(size) if self.p[i][i] > 0)
        if factor < 1:
            self.p = [[value * factor for value in row] for row in self.p]
        self.updates += 1

    def to_dict(self) -> dict[str, Any]:
        return {"theta": self.theta, "p": self.p, "updates": self.updates}

    def load(self, data: dict[str, Any]) -> None:
        theta, p = data.get("theta"), data.get("p")
        if (
            isinstance(theta, list)
            and len(theta) == len(self.theta)
            and isinstance(p, list)
            and len(p) == len(self.theta)
        ):
            self.theta = [float(value) for value in theta]
            self.p = [[float(value) for value in row] for row in p]
            self.updates = int(data.get("updates", 0))


class HeatBudget:
    """Learn the heat loss of the house and dose the burner in blocks of one period."""

    def __init__(
        self,
        *,
        period_seconds: float = SECONDS_PER_HOUR,
        minimum_burn_seconds: float = 600.0,
        minimum_off_seconds: float = 600.0,
        heat_loss_kw_per_k: float | None = None,
        heat_capacity_kwh_per_k: float | None = None,
        free_heat_kw: float | None = None,
    ) -> None:
        self._period = max(900.0, float(period_seconds))
        self._minimum_burn = max(180.0, float(minimum_burn_seconds))
        self._minimum_off = max(0.0, float(minimum_off_seconds))
        self._fixed_heat_loss = heat_loss_kw_per_k or None
        self._fixed_capacity = heat_capacity_kwh_per_k or None
        # Free heat from the floor area, until the electricity tells it
        self._default_free_heat = min(
            max(float(free_heat_kw or 0.0), FREE_HEAT_BOUNDS[0]), FREE_HEAT_BOUNDS[1]
        )
        self._electric_mean: float | None = None
        self._electric_hours = 0.0
        self._indoor_offset = 0.0

        # The heat loss is learned from the hours without sun, the solar gain from the sunny
        # ones on top of it: learned together from one day, where the sun and the mild hours
        # come at the same time, the two traded off against each other
        heat_loss = self._fixed_heat_loss or DEFAULT_HEAT_LOSS_KW_PER_K
        self._learner = _RecursiveLeastSquares(
            [heat_loss, heat_loss * CAPACITY_TIME_CONSTANT_HOURS],
            [0.01, CAPACITY_VARIANCE],
            LEARNING_FORGETTING,
        )
        self._learner.limits[1] = CAPACITY_VARIANCE_LIMIT
        self._hold_fixed_capacity()
        self._solar_learner = _RecursiveLeastSquares([0.0], [0.05], LEARNING_FORGETTING)
        self._wind_learner = _RecursiveLeastSquares([0.0], [1e-4], LEARNING_FORGETTING)
        self._wind_mean: float | None = None
        self._wind_square = 0.0
        self._wind: float | None = None
        self._hours: deque[_Hour] = deque(maxlen=LEARNING_WINDOW_HOURS)
        self._hour = _Hour()
        self._hour_started: float | None = None
        # Wall time the running hour began, and how far a restored hour already was
        self._hour_started_wall: float | None = None
        self._restored_hour_seconds: float | None = None
        # Recent room temperatures, to tell an aired room, and until when the hours are disturbed
        self._recent_indoor: deque[tuple[float, float]] = deque()
        self._disturbed_until: float | None = None
        self._hour_disturbed = False
        # The newest cut-out or lost flame already counted
        self._cut_out_seen: float | None = None
        self._last_partial_save: float | None = None

        self._preheat = _RecursiveLeastSquares(
            [PREHEAT_DEFAULT_HOURS_PER_K, PREHEAT_DEFAULT_DEMAND_HOURS], [1.0, 1.0], 0.95
        )
        self._recovery: tuple[float, float, float] | None = None
        self._demand = 0.5
        self._load = 0.0
        self._overloaded = False
        self._overload_change_since: float | None = None

        self._store: Store[dict[str, Any]] | None = None
        self._last_update: float | None = None
        self._integral = 0.0
        # Inside minus outside of the last need, at which the integral's heat is handed to H
        self._last_difference: float | None = None
        self._surplus = False
        self._coasting = False
        self._credit = 0.0
        self._need = 0.0

        self._period_end: float | None = None
        self._block_target = 0.0
        self._block_delivered = 0.0
        self._block_started: float | None = None
        self._block_active = False
        self._last_block_end: float | None = None
        self._hot_water_seen = False
        self._piggybacks = 0
        self._planned_on = 0.0
        self._effective_target: float | None = None
        self._target_seen: float | None = None
        self._minimum_power = 5.0
        self._wall: datetime | None = None

    # ---------------------------------------------------------------- storage

    async def async_initialize(self, hass: HomeAssistant, entry_id: str) -> None:
        if self._store is not None:
            return

        self._store = heat_budget_store(hass, entry_id)
        if (data := await self._store.async_load()) is None:
            return

        self._load_learners(data)
        self._hold_fixed_capacity()
        model = data.get("model", 1)
        # Aired and laundry-drying hours taught a wind effect and a light house (model 1); a
        # freely learned capacity took up a heat loss that was too low (model 2). The heat loss
        # stays, the capacity starts over; the wind and the hours only before model 2
        old = not isinstance(model, int)
        drop_wind = old or model < AIRING_MODEL_VERSION or model < HOURS_MODEL_VERSION
        drop_hours = old or model < HOURS_MODEL_VERSION
        if old or model < CAPACITY_MODEL_VERSION:
            self._reset_disturbed_learning(wind=drop_wind)
        self._preheat.load(data.get("preheat", {}))
        self._integral = float(data.get("integral", 0.0))
        if not isinstance(model, int) or model < INTEGRAL_MODEL_VERSION:
            # The heat loss has been learned anew since, so what the integral held is covered
            self._integral = 0.0
        self._demand = float(data.get("demand", self._demand))
        self._load_free_heat(data.get("free_heat"))
        self._resume_dispatch(data.get("dispatch"))
        piggybacks = data.get("piggybacks")
        if isinstance(piggybacks, int) and piggybacks >= 0:
            self._piggybacks = piggybacks
        self._clamp_parameters()

        # The day window survives a restart, so the learning picks up where it was
        now = datetime.now(UTC).timestamp()
        for values in [] if drop_hours else data.get("hours", []):
            hour = _Hour.from_list(values)
            if (
                hour is not None
                and hour.wall_end is not None
                and now - hour.wall_end <= LEARNING_WINDOW_SPAN_HOURS * SECONDS_PER_HOUR
            ):
                self._hours.append(hour)

        # The hour that was being measured continues after a short restart
        current = None if drop_hours else _Hour.from_list(data.get("current"))
        started = data.get("current_started")
        if (
            current is not None
            and current.wall_end is not None
            and isinstance(started, int | float)
            and 0 <= now - current.wall_end <= PARTIAL_HOUR_MAXIMUM_GAP_SECONDS
            and 0 <= now - started < SECONDS_PER_HOUR
        ):
            self._hour = current
            self._hour_started_wall = float(started)
            self._restored_hour_seconds = now - started
        _LOGGER.debug("Loaded heat budget: H=%.3f kW/K.", self.heat_loss)

    def _reset_disturbed_learning(self, *, wind: bool) -> None:
        learner = self._learner
        learner.theta[1] = self.heat_loss * CAPACITY_TIME_CONSTANT_HOURS
        learner.p[0][1] = learner.p[1][0] = 0.0
        learner.p[1][1] = CAPACITY_VARIANCE
        learner.p[0][0] = max(learner.p[0][0], HEAT_LOSS_RESET_VARIANCE)
        self._hold_fixed_capacity()
        if wind:
            mean, square = self._wind_mean, self._wind_square
            self._wind_learner = _RecursiveLeastSquares([0.0], [1e-4], LEARNING_FORGETTING)
            self._wind_mean, self._wind_square = mean, square
            _LOGGER.info("Heat budget: the capacity and the wind effect are learned anew.")
        else:
            _LOGGER.info("Heat budget: the capacity is learned anew from the heat loss.")

    def _load_free_heat(self, data: object) -> None:
        if not isinstance(data, dict):
            return
        mean, hours = data.get("electric_mean"), data.get("electric_hours")
        if isinstance(mean, int | float) and isinstance(hours, int | float):
            self._electric_mean = min(max(float(mean), FREE_HEAT_BOUNDS[0]), FREE_HEAT_BOUNDS[1])
            self._electric_hours = max(0.0, float(hours))

    def _hold_fixed_capacity(self) -> None:
        """Keep a capacity set by hand: with no variance the fit leaves it alone."""
        if self._fixed_capacity is None:
            return
        learner = self._learner
        learner.theta[1] = self._fixed_capacity
        learner.p[0][1] = learner.p[1][0] = learner.p[1][1] = 0.0
        learner.limits[1] = 0.0

    def _load_learners(self, data: dict[str, Any]) -> None:
        balance = data.get("heat_balance")
        heat_loss = data.get("heat_loss") or {}
        theta = heat_loss.get("theta") if isinstance(heat_loss, dict) else None
        if isinstance(balance, dict):
            self._learner.load(balance)
        elif isinstance(theta, list) and theta:
            # Keep the heat loss; its variance starts over
            self._learner.theta[0] = float(theta[0])
            self._learner.updates = int(heat_loss.get("updates", 0))
        # The sun learned before 5.2.0.35 took free heat for sunshine, so it starts over
        self._solar_learner.load(data.get("solar") or {})
        wind = data.get("wind") or {}
        if isinstance(wind, dict):
            self._wind_learner.load(wind)
            mean, square = wind.get("mean"), wind.get("square")
            if isinstance(mean, int | float) and isinstance(square, int | float):
                self._wind_mean, self._wind_square = float(mean), float(square)
        self._clamp_parameters()

    async def async_save(self) -> None:
        """Write the learning state now, before the entry unloads."""
        if self._store is not None:
            await self._store.async_save(self._data_to_save())

    def _save(self) -> None:
        if self._store is not None:
            self._store.async_delay_save(self._data_to_save, 120)

    def _data_to_save(self) -> dict[str, Any]:
        return {
            "model": MODEL_VERSION,
            "heat_balance": self._learner.to_dict(),
            "solar": self._solar_learner.to_dict(),
            "wind": {
                **self._wind_learner.to_dict(),
                "mean": self._wind_mean,
                "square": self._wind_square,
            },
            "preheat": self._preheat.to_dict(),
            "integral": self._integral,
            "demand": self._demand,
            "piggybacks": self._piggybacks,
            "free_heat": {
                "electric_mean": self._electric_mean,
                "electric_hours": self._electric_hours,
            },
            "hours": [hour.to_list() for hour in self._hours],
            "current": self._hour.to_list(),
            "current_started": self._hour_started_wall,
            "dispatch": self._dispatch_to_save(),
        }

    def _dispatch_to_save(self) -> dict[str, Any]:
        """Return the running period and block on the wall clock, for a restart to carry on."""
        offset = time() - monotonic()

        def wall(moment: float | None) -> float | None:
            return None if moment is None else moment + offset

        return {
            "saved": time(),
            "credit": self._credit,
            "period_end": wall(self._period_end),
            "planned_on": self._planned_on,
            "block_target": self._block_target,
            "block_active": self._block_active,
            "block_started": wall(self._block_started),
            "block_delivered": self._block_delivered,
            "last_block_end": wall(self._last_block_end),
        }

    def _resume_dispatch(self, data: object) -> None:
        """Carry the period and block of a short restart on, so no ignition is added."""
        if not isinstance(data, dict):
            return
        saved = data.get("saved")
        if (
            not isinstance(saved, int | float)
            or not 0 <= time() - saved <= RESUME_MAXIMUM_GAP_SECONDS
        ):
            return
        offset = monotonic() - time()

        def number(key: str) -> float | None:
            value = data.get(key)
            return float(value) if isinstance(value, int | float) else None

        def moment(key: str) -> float | None:
            value = number(key)
            return None if value is None else value + offset

        limit = self._minimum_power * self._period / SECONDS_PER_HOUR
        self._credit = min(max(number("credit") or 0.0, -limit), limit)
        self._period_end = moment("period_end")
        self._planned_on = min(max(number("planned_on") or 0.0, 0.0), self._period)
        self._block_target = max(number("block_target") or 0.0, 0.0)
        self._last_block_end = moment("last_block_end")
        if data.get("block_active") is True and self._period_end is not None:
            self._block_active = True
            self._block_started = moment("block_started")
            self._block_delivered = max(number("block_delivered") or 0.0, 0.0)
            _LOGGER.info(
                "Heat budget: the heat block goes on after the restart (%.2f of %.2f kWh).",
                self._block_delivered,
                self._block_target,
            )

    # ------------------------------------------------------------- properties

    @property
    def heat_loss(self) -> float:
        """Heat loss coefficient in kW/K."""
        if self._fixed_heat_loss is not None:
            return self._fixed_heat_loss
        return self._learner.theta[0]

    @property
    def heat_capacity(self) -> float:
        """Heat stored per kelvin of room temperature, in kWh/K."""
        return self._learner.theta[1]

    @property
    def free_heat(self) -> float:
        """Free heat of appliances and people in kW: the electricity's mean, else the default."""
        if self._electric_mean is not None and self._electric_hours >= ELECTRIC_MINIMUM_HOURS:
            return self._electric_mean
        return self._default_free_heat

    @property
    def free_heat_source(self) -> str:
        if self._electric_mean is not None and self._electric_hours >= ELECTRIC_MINIMUM_HOURS:
            return "electricity"
        return "floor_area" if self._default_free_heat > 0 else "none"

    @property
    def solar_gain(self) -> float:
        """Heat gained in full sun in kW."""
        return self._solar_learner.theta[0]

    def set_minimum_off(self, seconds: float) -> None:
        """Take a boiler relight wait learned from its burns."""
        self._minimum_off = max(0.0, float(seconds))

    @property
    def wind_sensitivity(self) -> float:
        """Learned rise of the heat loss per km/h above the usual wind."""
        return self._wind_learner.theta[0]

    @property
    def wind_spread(self) -> float | None:
        """Standard deviation of the hourly wind speed over the last days, in km/h."""
        if self._wind_mean is None:
            return None
        return math.sqrt(max(0.0, self._wind_square - self._wind_mean**2))

    @property
    def wind_correction_active(self) -> bool:
        spread = self.wind_spread
        return (
            self._fixed_heat_loss is None
            and self._wind_learner.updates >= WIND_MINIMUM_UPDATES
            and spread is not None
            and spread >= WIND_MINIMUM_SPREAD
            and self.wind_sensitivity >= WIND_MINIMUM_SENSITIVITY
        )

    def _wind_factor(self, wind: float | None) -> float:
        if wind is None or self._wind_mean is None or not self.wind_correction_active:
            return 1.0
        factor = 1.0 + self.wind_sensitivity * (wind - self._wind_mean)
        return min(max(factor, WIND_FACTOR_BOUNDS[0]), WIND_FACTOR_BOUNDS[1])

    @property
    def ready(self) -> bool:
        """Return True once the heat loss is known well enough to control with."""
        return (
            self._fixed_heat_loss is not None or self._learner.updates >= LEARNING_MINIMUM_UPDATES
        )

    @property
    def status(self) -> PWMStatus:
        return PWMStatus.ON if self._block_active else PWMStatus.OFF

    @property
    def duty_cycle(self) -> tuple[int, int]:
        on_time = round(self._planned_on)
        return on_time, max(0, round(self._period) - on_time)

    @property
    def effective_target(self) -> float | None:
        return self._effective_target

    @property
    def attributes(self) -> dict[str, Any]:
        learning_paused, learning_paused_until = self._learning_pause()
        return {
            "heat_budget_ready": self.ready,
            "heat_loss_w_per_k": round(self.heat_loss * 1000),
            "heat_capacity_kwh_per_k": round(self.heat_capacity, 1),
            "minimum_pause_minutes": round(self._minimum_off / 60),
            "solar_gain_kw": round(self.solar_gain, 2),
            "free_heat_kw": round(self.free_heat, 2),
            "free_heat_source": self.free_heat_source,
            "indoor_mean_offset": round(self._indoor_offset, 2),
            "wind_speed_kmh": None if self._wind is None else round(self._wind),
            "wind_heat_loss_percent_per_10kmh": round(self.wind_sensitivity * 1000, 1),
            "wind_correction_active": self.wind_correction_active,
            "heat_need_kw": round(self._need, 2),
            "heat_credit_kwh": round(self._credit, 2),
            "heat_block_minutes": round(self._planned_on / 60),
            "heat_block_active": self._block_active,
            "heat_budget_target": self._effective_target,
            "preheat_hours_per_k": round(self._preheat.theta[0], 2),
            "learning_samples": self._learner.updates,
            "learning_paused": learning_paused,
            "learning_paused_until": learning_paused_until,
            "heat_budget_overloaded": self._overloaded,
            "heat_budget_room_too_warm": self._surplus,
            "heat_budget_coasting": self._coasting,
            "hot_water_piggybacks": self._piggybacks,
            **self._next_block(),
        }

    # ------------------------------------------------------------- the update

    def update(self, inputs: HeatBudgetInputs) -> None:
        """Learn from the last step and decide whether the burner should run."""
        now = inputs.now
        dt = 0.0 if self._last_update is None else now - self._last_update
        self._last_update = now
        self._wall = inputs.wall_time
        self._minimum_power = max(1.0, inputs.minimum_power_kw)
        self._wind = inputs.wind
        self._track_electricity(inputs.electric_power_kw, dt)
        if inputs.indoor_mean is not None and inputs.indoor is not None:
            self._indoor_offset = min(
                max(inputs.indoor_mean - inputs.indoor, -INDOOR_OFFSET_LIMIT_K),
                INDOOR_OFFSET_LIMIT_K,
            )
        else:
            self._indoor_offset = 0.0

        delivered = 0.0
        if inputs.flame_active and not inputs.hot_water_active:
            delivered = inputs.heating_power_kw * min(dt, MAXIMUM_STEP_SECONDS) / SECONDS_PER_HOUR

        self._learn(inputs, dt, delivered)

        indoor, outdoor = inputs.indoor, inputs.outdoor
        if indoor is None or inputs.target is None or outdoor is None:
            self._end_block(now)
            return

        if not inputs.heating_allowed:
            # Closed valves: the rooms are warm enough, so no debt builds up for later
            self._credit = min(self._credit, 0.0)
            self._need = 0.0
            self._block_target = 0.0
            self._period_end = None
            self._end_block(now)
            return

        target = self._comfort_target(inputs, inputs.target, indoor)
        self._effective_target = round(target, 2)
        self._track_recovery(inputs, target, indoor)
        self._track_coasting(target, indoor)

        self._need = self._heat_need(inputs, target, indoor, outdoor, dt)
        step = min(dt, MAXIMUM_STEP_SECONDS) / SECONDS_PER_HOUR
        limit = self._minimum_power * self._period / SECONDS_PER_HOUR
        self._credit = min(max(self._credit + self._need * step - delivered, -limit), limit)
        self._demand += (min(self._need / self._minimum_power, 1.0) - self._demand) * min(
            1.0, step / DEMAND_SMOOTHING_HOURS
        )

        self._track_overload(now, step, target - indoor)

        # A room that is too warm is owed nothing, and a running block has done enough
        if self._surplus:
            self._credit = min(self._credit, 0.0)
            self._block_target = 0.0
            self._end_block(now)

        if self._block_active:
            self._block_delivered += delivered
            self._continue_block(inputs)

        # A target raised by hand or by the schedule starts a new period at once
        raised = (
            self._target_seen is not None and target - self._target_seen >= TARGET_RAISE_RESTART
        )
        self._target_seen = target
        if raised and not self._block_active:
            self._period_end = None

        # Right after a hot water reheat the boiler is warm: bring the next block forward
        hot_water_ended = self._hot_water_seen and not inputs.hot_water_active
        self._hot_water_seen = inputs.hot_water_active
        if (
            hot_water_ended
            and not self._block_active
            and self._period_end is not None
            and self._period_end - now <= self._period * PIGGYBACK_SHARE
            and self._may_start(now)
        ):
            self._period_end = None
            piggyback = True
        else:
            piggyback = False

        if self._period_end is None or now >= self._period_end:
            self._plan_period(now)

        if not self._block_active and self._block_target > 0 and self._may_start(now):
            self._block_active = True
            self._block_started = now
            self._block_delivered = 0.0
            if piggyback:
                self._piggybacks += 1

    def _track_electricity(self, power: float | None, dt: float) -> None:
        """Average the house's electricity over about a week: that is its free heat."""
        if power is None or not 0 < dt <= MAXIMUM_STEP_SECONDS:
            return
        power = min(max(power, FREE_HEAT_BOUNDS[0]), FREE_HEAT_BOUNDS[1])
        hours = dt / SECONDS_PER_HOUR
        if self._electric_mean is None:
            self._electric_mean = power
        else:
            # Weighted by the time it covers, so the first day is not dominated by its start
            weight = hours / min(ELECTRIC_MEAN_HOURS, self._electric_hours + hours)
            self._electric_mean += (power - self._electric_mean) * weight
        self._electric_hours += hours

    def _next_block(self) -> dict[str, Any]:
        """When the next block is planned to start and end, if the need stays as it is now.

        A block starts at the end of a period once the heat owed fills the minimum burn; a hot
        water reheat late in a period can bring it forward.
        """
        now, wall = self._last_update, self._wall
        if now is None or wall is None or self._overloaded:
            return {"next_block_start": None, "next_block_end": None}
        if self._block_active and self._block_started is not None:
            remaining = max(self._block_target - self._block_delivered, 0.0)
            end = now + remaining / self._minimum_power * SECONDS_PER_HOUR
            return {
                "next_block_start": wall.isoformat(),
                "next_block_end": (wall + timedelta(seconds=end - now)).isoformat(),
            }
        if self._surplus or self._need <= 0 or self._period_end is None:
            return {"next_block_start": None, "next_block_end": None}

        period_hours = self._period / SECONDS_PER_HOUR
        limit = self._minimum_power * period_hours
        start = self._period_end
        credit = min(self._credit + self._need * max(start - now, 0.0) / SECONDS_PER_HOUR, limit)
        # Look a few periods ahead; a need this small waits longer than that
        for _ in range(12):
            energy = credit + self._need * period_hours
            on_time = min(energy / self._minimum_power * SECONDS_PER_HOUR, self._period)
            if on_time >= self._minimum_burn:
                if self._last_block_end is not None:
                    start = max(start, self._last_block_end + self._minimum_off)
                return {
                    "next_block_start": (wall + timedelta(seconds=start - now)).isoformat(),
                    "next_block_end": (wall + timedelta(seconds=start - now + on_time)).isoformat(),
                }
            credit = min(credit + self._need * period_hours, limit)
            start += self._period
        return {"next_block_start": None, "next_block_end": None}

    @property
    def overloaded(self) -> bool:
        """Return True while the house needs more heat than the boiler gives at minimum power."""
        return self._overloaded

    def _track_overload(self, now: float, step: float, error: float) -> None:
        load = self._need / self._minimum_power
        self._load += (load - self._load) * min(1.0, step / OVERLOAD_SMOOTHING_HOURS)

        if self._overloaded:
            changing = self._load <= OVERLOAD_EXIT
            hold = OVERLOAD_EXIT_SECONDS
        else:
            changing = (
                self.ready and self._load >= OVERLOAD_ENTER and error >= OVERLOAD_ROOM_DEFICIT
            )
            hold = OVERLOAD_ENTER_SECONDS

        if not changing:
            self._overload_change_since = None
            return

        if self._overload_change_since is None:
            self._overload_change_since = now
        if now - self._overload_change_since >= hold:
            self._overloaded = not self._overloaded
            self._overload_change_since = None

    def _heat_need(
        self,
        inputs: HeatBudgetInputs,
        target: float,
        indoor: float,
        outdoor: float,
        dt: float,
    ) -> float:
        # The forecast's trend over the next hours, on top of the measured temperature:
        # a forecast that runs warmer or colder than the local sensor does not bias the need
        if inputs.outdoor_forecast is not None and inputs.outdoor_forecast_now is not None:
            trend = inputs.outdoor_forecast - inputs.outdoor_forecast_now
            outdoor += min(max(trend, -FORECAST_TREND_LIMIT), FORECAST_TREND_LIMIT)
        solar = inputs.solar_forecast if inputs.solar_forecast is not None else inputs.solar
        error = target - indoor
        # The rooms the house loses heat from stand this much above or below the room sensor
        difference = target + self._indoor_offset - outdoor
        self._last_difference = difference

        base = (
            self.heat_loss * difference * self._wind_factor(inputs.wind)
            - self.solar_gain * (solar or 0.0)
            - self.free_heat
        )
        need = base + self.heat_loss * (PROPORTIONAL_GAIN * error + self._integral)

        # The integral only winds further while the burner can still follow it
        # (and only once the heat loss is known, or it soaks up the learning error)
        saturated_high = need >= self._minimum_power and error > 0
        saturated_low = need <= 0 and error < 0
        if (
            self.ready
            and not self._coasting
            and not saturated_high
            and not saturated_low
            and abs(error) <= INTEGRAL_BAND_K
            and (self._recovery is None or error <= 0)
        ):
            self._integral += (
                error * min(dt, MAXIMUM_STEP_SECONDS) / (INTEGRAL_HOURS * SECONDS_PER_HOUR)
            )
            self._integral = min(max(self._integral, -INTEGRAL_LIMIT_K), INTEGRAL_LIMIT_K)

        self._surplus = self._coasting or error <= -SURPLUS_STOP_K
        if self._surplus:
            return 0.0
        return max(0.0, need)

    # -------------------------------------------------------------- dispatch

    def _plan_period(self, now: float) -> None:
        period_hours = self._period / SECONDS_PER_HOUR
        energy = self._credit + self._need * period_hours
        on_time = min(max(energy / self._minimum_power * SECONDS_PER_HOUR, 0.0), self._period)

        # A pause shorter than the boiler's own wait is not worth an extra ignition
        if on_time >= self._period - max(self._minimum_off, self._minimum_burn):
            on_time = self._period
        elif on_time < self._minimum_burn:
            on_time = 0.0

        self._period_end = now + self._period
        self._planned_on = on_time
        self._block_target = on_time / SECONDS_PER_HOUR * self._minimum_power

        if self._block_active:
            # Burning straight on into the next period needs no new ignition
            if on_time > 0:
                self._block_started = now
                self._block_delivered = 0.0
            else:
                self._end_block(now)

    def _may_start(self, now: float) -> bool:
        return self._last_block_end is None or now - self._last_block_end >= self._minimum_off

    def _continue_block(self, inputs: HeatBudgetInputs) -> None:
        now = inputs.now
        started = now if self._block_started is None else self._block_started
        cut_short = sum(1 for ended in inputs.cut_short_burn_ends if ended >= started)
        if cut_short >= CUT_SHORT_BURNS_TO_END_BLOCK:
            _LOGGER.info("The boiler cut out %d burns; ending the heat block.", cut_short)
            # The water could not take the heat, so do not push the rest straight after
            self._credit = min(self._credit, self._minimum_power * self._period / 7200)
            self._drop_owed_heat_when_warm(inputs)
            self._block_target = 0.0
            self._end_block(now)
            return

        losses = sum(1 for ended in inputs.flame_loss_ends if ended >= started)
        if losses >= FLAME_LOSSES_TO_END_BLOCK:
            _LOGGER.warning(
                "The boiler lost its flame %d times in this heat block; ending it, "
                "the heat not delivered carries over to the next block.",
                losses,
            )
            self._drop_owed_heat_when_warm(inputs)
            self._block_target = 0.0
            self._end_block(now)
            return

        if self._planned_on < self._period and self._block_delivered >= self._block_target:
            self._block_target = 0.0
            self._end_block(now)

    def _drop_owed_heat_when_warm(self, inputs: HeatBudgetInputs) -> None:
        """Forget the heat a broken block owed while the room is above its target anyway.

        Free heat (sun, an air conditioner, people) has covered what the boiler could not
        deliver; carried over it would make the next blocks long while the room is warm.
        """
        target = self._effective_target
        if inputs.indoor is not None and target is not None and inputs.indoor > target:
            if self._credit > 0:
                _LOGGER.info(
                    "Heat budget: the room is above its target, the %.2f kWh owed is dropped.",
                    self._credit,
                )
            self._credit = min(self._credit, 0.0)

    def _end_block(self, now: float) -> None:
        if self._block_active:
            self._last_block_end = now
        self._block_active = False
        self._block_started = None

    # -------------------------------------------------------------- learning

    def _learn(self, inputs: HeatBudgetInputs, dt: float, delivered: float) -> None:
        now = inputs.now
        wall = inputs.wall_time.timestamp()
        if self._hour_started is None:
            if self._restored_hour_seconds is not None:
                # Pick the saved hour up where the restart interrupted it
                self._hour_started = now - self._restored_hour_seconds
                self._restored_hour_seconds = None
            else:
                self._hour_started = now
                self._hour_started_wall = wall
                self._hour = _Hour(indoor_start=self._learning_indoor(inputs))
            self._last_partial_save = now
            return

        self._track_airing(now, inputs)
        indoor = self._learning_indoor(inputs)

        if dt > MAXIMUM_STEP_SECONDS and indoor is not None:
            # A gap in the data: the room's change through it is no heat of this hour's
            start, end = self._hour.indoor_start, self._hour.indoor_end
            self._hour.indoor_start = (
                indoor if start is None or end is None else start + indoor - end
            )
            self._hour.indoor_end = indoor

        if dt <= MAXIMUM_STEP_SECONDS and indoor is not None and inputs.outdoor is not None:
            hours = dt / SECONDS_PER_HOUR
            self._hour.heat_kwh += delivered
            self._hour.free_kwh += self.free_heat * hours
            if self._hour.indoor_start is None:
                self._hour.indoor_start = indoor
            self._hour.kelvin_hours += (indoor - inputs.outdoor) * hours
            self._hour.sun_hours += (inputs.solar or 0.0) * hours
            if inputs.wind is not None:
                self._hour.wind_kelvin_hours += (indoor - inputs.outdoor) * inputs.wind * hours
                self._hour.wind_hours += inputs.wind * hours
                self._hour.wind_seconds += dt
            self._hour.seconds += dt
            self._hour.indoor_end = indoor
            self._track_cut_outs(inputs)
            self._hour.wall_end = wall

        if now - self._hour_started < SECONDS_PER_HOUR:
            if (
                self._last_partial_save is None
                or now - self._last_partial_save >= PARTIAL_HOUR_SAVE_SECONDS
            ):
                self._last_partial_save = now
                self._save()
            return

        hour, self._hour = self._hour, _Hour(indoor_start=indoor)
        self._hour_started = now
        self._hour_started_wall = wall
        self._last_partial_save = now
        disturbed, self._hour_disturbed = self._hour_disturbed, self._disturbed(now)

        # Drop the hours that fell out of the day
        while (
            self._hours
            and self._hours[0].wall_end is not None
            and wall - self._hours[0].wall_end > LEARNING_WINDOW_SPAN_HOURS * SECONDS_PER_HOUR
        ):
            self._hours.popleft()

        if disturbed:
            # An aired hour is left out; the warming of the hours around it stays their own
            _LOGGER.debug("Heat budget: an aired hour is left out of the learning.")
            self._save()
            return

        if (
            hour.seconds < MINIMUM_HOUR_COVERAGE * SECONDS_PER_HOUR
            or hour.indoor_start is None
            or hour.indoor_end is None
            or hour.wall_end is None
        ):
            # Too little of this hour was measured; the rest of the day stays
            return

        # A partly measured hour stands for the whole hour
        scale = SECONDS_PER_HOUR / hour.seconds if hour.seconds < SECONDS_PER_HOUR else 1.0
        hour.heat_kwh *= scale
        hour.free_kwh *= scale
        hour.kelvin_hours *= scale
        hour.sun_hours *= scale
        hour.wind_kelvin_hours *= scale
        hour.wind_hours *= scale
        hour.wind_seconds *= scale
        self._track_wind(hour)
        self._hours.append(hour)
        self._save()
        if len(self._hours) < LEARNING_MINIMUM_HOURS:
            return

        self._fit()
        self._save()

    @staticmethod
    def _learning_indoor(inputs: HeatBudgetInputs) -> float | None:
        """Return the rooms' mean temperature when known, else the room sensor."""
        return inputs.indoor_mean if inputs.indoor_mean is not None else inputs.indoor

    def _track_cut_outs(self, inputs: HeatBudgetInputs) -> None:
        """Count the burns the boiler cut out or lost in the hour being measured."""
        newest = max((*inputs.cut_short_burn_ends, *inputs.flame_loss_ends), default=None)
        if newest is None:
            return
        if self._cut_out_seen is not None and newest > self._cut_out_seen:
            self._hour.cut_outs += 1
        self._cut_out_seen = newest

    def _track_airing(self, now: float, inputs: HeatBudgetInputs) -> None:
        """Mark the hours disturbed by an open window: detected, or a room falling fast."""
        aired = inputs.window_open
        if inputs.indoor is not None:
            self._recent_indoor.append((now, inputs.indoor))
            while self._recent_indoor and now - self._recent_indoor[0][0] > AIRING_DROP_SECONDS:
                self._recent_indoor.popleft()
            highest = max(value for _, value in self._recent_indoor)
            aired = aired or highest - inputs.indoor >= AIRING_DROP_K
        if aired:
            self._disturbed_until = now + AIRING_SETTLE_SECONDS
        if self._disturbed(now):
            self._hour_disturbed = True

    def _disturbed(self, now: float) -> bool:
        return self._disturbed_until is not None and now < self._disturbed_until

    def _fit(self) -> None:
        """Fit the heat loss to the dark hours of the last day and the solar gain to the rest."""
        heat_loss = self.heat_loss
        self._fit_parameters()
        self._hand_over_integral(heat_loss)

    def _hand_over_integral(self, previous: float) -> None:
        """Take off the integral what a changed heat loss now covers by itself.

        The integral made up for a heat loss that was off; once H is learned closer, keeping the
        whole integral would count the same heat twice and overheat the house for a day while it
        unwinds. It only shrinks towards zero, by at most the change of H at the current
        difference, and a change in the other direction leaves it alone.
        """
        difference = self._last_difference
        if difference is None or difference <= 0 or self._integral == 0:
            return
        correction = previous * self._integral
        shift = (self.heat_loss - previous) * difference
        if correction * shift <= 0:
            return
        remaining = correction - shift if abs(shift) < abs(correction) else 0.0
        integral = remaining / self.heat_loss
        log = (
            _LOGGER.info
            if abs(integral - self._integral) >= INTEGRAL_HANDOVER_LOG_K
            else _LOGGER.debug
        )
        log(
            "Heat budget: H moved from %.0f to %.0f W/K; the integral hands over "
            "%.2f kW and goes from %.1f to %.1f K.",
            previous * 1000,
            self.heat_loss * 1000,
            correction - remaining,
            self._integral,
            integral,
        )
        self._integral = integral

    def _fit_parameters(self) -> None:
        # heat + S * sun = H * kelvin_hours + stored
        # Free heat carried the house through a long pause; nothing here tells it apart
        hours = self._learnable_hours()
        if not hours or hours[-1] is not self._hours[-1]:
            # The newest hour is a pause or its catching up: it brings nothing new to fit
            self._clamp_parameters()
            return
        dark = [h for h in hours if h.sun_hours <= DARK_SUN_HOURS]
        sunny = [h for h in hours if h.sun_hours > SUNNY_HOUR_SUN_HOURS]
        new_sun = hours[-1].sun_hours > SUNNY_HOUR_SUN_HOURS
        if len(dark) >= LEARNING_MINIMUM_DARK_HOURS:
            heat, kelvin_hours, _ = _balance(dark, 0.0)
            if (
                self._fixed_capacity is None
                and self._fixed_heat_loss is None
                and self._learner.updates < LEARNING_MINIMUM_UPDATES
            ):
                # Until the heat loss has settled the capacity follows it
                self._learner.theta[1] = self.heat_loss * CAPACITY_TIME_CONSTANT_HOURS
            if kelvin_hours > 0:
                # The heat is what the house lost plus what it stored
                self._update_balance(heat, kelvin_hours, _warming(dark))
        if self._learner.updates > 0 and new_sun:
            heat, kelvin_hours, stored = _balance(sunny, self.heat_capacity)
            sun_hours = sum(h.sun_hours for h in sunny)
            if sun_hours >= LEARNING_MINIMUM_SUN_HOURS:
                self._solar_learner.update(
                    [sun_hours], self.heat_loss * kelvin_hours + stored - heat
                )
        # Heat a cut-out held back comes in a later hour; while the day holds such hours the
        # gap and the catching up read as wind (one night of cut-outs taught 6.5 % per 10 km/h)
        if (
            self._learner.updates > 0
            and self._wind_mean is not None
            and not any(h.cut_outs for h in hours)
        ):
            self._fit_wind([h for h in dark if h.has_wind])
        self._clamp_parameters()

    def _update_balance(self, heat: float, kelvin_hours: float, warming: float) -> None:
        """Fit heat = H x kelvin hours + C x warming: H at full weight, C at a refit's share.

        Two scalar steps on the one learner, so the saved state keeps its form: H with the
        capacity as it stands, then C with the heat loss just learned.
        """
        learner = self._learner

        def step(index: int, x: float, y: float, forgetting: float) -> None:
            p = learner.p[index][index]
            if p <= 0 or x == 0:
                return
            gain = p * x / (forgetting + x * x * p)
            learner.theta[index] += gain * (y - learner.theta[index] * x)
            learner.p[index][index] = min((p - gain * x * p) / forgetting, learner.limits[index])

        learner.p[0][1] = learner.p[1][0] = 0.0
        step(0, kelvin_hours, heat - learner.theta[1] * warming, learner.forgetting)
        if self._fixed_capacity is None:
            weight = CAPACITY_REFIT_WEIGHT**-0.5
            step(
                1,
                warming * weight,
                (heat - self.heat_loss * kelvin_hours) * weight,
                CAPACITY_FORGETTING,
            )
        learner.updates += 1

    def _paused_hours(self) -> list[bool]:
        """Mark each hour of the day that is a long pause or the catching up after one."""
        hours = list(self._hours)
        marks = [False] * len(hours)
        run = 0
        for index, hour in enumerate(hours):
            if hour.heat_kwh > 0:
                run = 0
                continue
            run += 1
            if run >= CAPACITY_PAUSE_HOURS:
                end = min(index + 1 + PAUSE_SETTLE_HOURS, len(hours))
                for marked in range(index + 1 - run, end):
                    marks[marked] = True
        return marks

    def _learnable_hours(self) -> list[_Hour]:
        """Return the hours of the day outside long pauses and the catching up after them."""
        return [
            hour
            for hour, paused in zip(self._hours, self._paused_hours(), strict=True)
            if not paused
        ]

    def _learning_pause(self) -> tuple[bool, str | None]:
        """Return whether a long pause holds the learning, and until when once heating is back.

        While the pause itself runs the end is not known yet: it is the heating resuming.
        """
        marks = self._paused_hours()
        if not marks or not marks[-1]:
            return False, None
        hours = list(self._hours)
        last_pause = max(
            index for index, hour in enumerate(hours) if marks[index] and hour.heat_kwh <= 0
        )
        if last_pause == len(hours) - 1 or (wall := hours[last_pause].wall_end) is None:
            return True, None
        until = wall + PAUSE_SETTLE_HOURS * SECONDS_PER_HOUR
        return True, datetime.fromtimestamp(until, UTC).isoformat()

    def _track_wind(self, hour: _Hour) -> None:
        """Average the hourly wind over the last days: the wind effect is measured from there."""
        if not hour.has_wind:
            return
        speed = hour.wind_hours / (hour.wind_seconds / SECONDS_PER_HOUR)
        if self._wind_mean is None:
            self._wind_mean, self._wind_square = speed, speed**2
            return
        weight = 1 / WIND_MEAN_HOURS
        self._wind_mean += (speed - self._wind_mean) * weight
        self._wind_square += (speed**2 - self._wind_square) * weight

    def _fit_wind(self, hours: list[_Hour]) -> None:
        # What H does not explain in the dark hours, against the wind above its usual level:
        # heat - stored - H * kelvin_hours = H * w * (wind_kelvin_hours - mean * kelvin_hours)
        if len(hours) < LEARNING_MINIMUM_DARK_HOURS or self._wind_mean is None:
            return
        heat, kelvin_hours, stored = _balance(hours, self.heat_capacity)
        wind_kelvin_hours = sum(h.wind_kelvin_hours * h.seconds / h.wind_seconds for h in hours)
        x = self.heat_loss * (wind_kelvin_hours - self._wind_mean * kelvin_hours)
        if abs(x) < 1e-6:  # noqa: PLR2004
            return
        self._wind_learner.update([x], heat - stored - self.heat_loss * kelvin_hours)

    def _clamp_parameters(self) -> None:
        theta = self._learner.theta
        theta[0] = min(max(theta[0], HEAT_LOSS_BOUNDS[0]), HEAT_LOSS_BOUNDS[1])
        if self._fixed_capacity is not None:
            theta[1] = self._fixed_capacity
        else:
            # The capacity stays within a believable time constant of the heat loss
            shortest, longest = CAPACITY_TIME_CONSTANT_BOUNDS
            low = max(BUILDING_CAPACITY_BOUNDS[0], self.heat_loss * shortest)
            high = min(BUILDING_CAPACITY_BOUNDS[1], max(low, self.heat_loss * longest))
            theta[1] = min(max(theta[1], low), high)
        solar = self._solar_learner.theta
        solar[0] = min(max(solar[0], SOLAR_GAIN_BOUNDS[0]), SOLAR_GAIN_BOUNDS[1])
        wind = self._wind_learner.theta
        wind[0] = min(max(wind[0], WIND_SENSITIVITY_BOUNDS[0]), WIND_SENSITIVITY_BOUNDS[1])
        a, b = self._preheat.theta
        self._preheat.theta = [min(max(a, 0.1), PREHEAT_MAXIMUM_HOURS), min(max(b, 0.0), 4.0)]

    # ------------------------------------------------------- comfort schedule

    def preheat_hours(self, rise: float) -> float:
        """Hours the house needs to rise by this many kelvin."""
        a, b = self._preheat.theta
        return min(max(a * rise + b * self._demand, 0.0), PREHEAT_MAXIMUM_HOURS)

    def _comfort_target(self, inputs: HeatBudgetInputs, target: float, indoor: float) -> float:
        if inputs.comfort is None or inputs.setback <= 0:
            return target

        setback_target = target - inputs.setback
        change = inputs.next_comfort_change
        seconds_to_change = (
            (change - inputs.wall_time).total_seconds() if change is not None else math.inf
        )

        if inputs.comfort:
            # Optimum stop: the screed carries the house through the last hour
            return setback_target if 0 <= seconds_to_change <= OPTIMUM_STOP_SECONDS else target

        # Optimum start: begin the recovery early enough to be warm at the change
        rise = max(0.0, target - indoor)
        if 0 <= seconds_to_change <= self.preheat_hours(rise) * SECONDS_PER_HOUR:
            return target
        return setback_target

    def _track_coasting(self, target: float, indoor: float) -> None:
        """After the target is lowered, heat nothing until the room has come down to it."""
        if (
            self._target_seen is not None
            and self._target_seen - target >= COAST_TARGET_DROP
            and indoor > target + COAST_END_K
        ):
            self._coasting = True
        elif self._coasting and (
            indoor <= target + COAST_END_K
            or (self._target_seen is not None and target > self._target_seen)
        ):
            self._coasting = False

    def _track_recovery(self, inputs: HeatBudgetInputs, target: float, indoor: float) -> None:
        if self._recovery is None:
            if (
                self._target_seen is not None
                and target - self._target_seen >= PREHEAT_MINIMUM_RISE
                and target - indoor >= PREHEAT_MINIMUM_RISE
            ):
                self._recovery = (inputs.now, target - indoor, self._demand)
            return

        started, rise, demand = self._recovery
        if target < indoor - 1.0 or target - (self._target_seen or target) < -RECOVERY_CANCEL_DROP:
            # The target went down again before the house got there
            self._recovery = None
            return

        if indoor >= target - PREHEAT_REACHED_MARGIN:
            hours = (inputs.now - started) / SECONDS_PER_HOUR
            self._preheat.update([rise, demand], min(hours, PREHEAT_MAXIMUM_HOURS))
            self._clamp_parameters()
            self._recovery = None
            _LOGGER.debug("Recovery of %.1f K took %.1f h.", rise, hours)
            self._save()

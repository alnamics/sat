"""Follow the heating water pressure over days, to spot a slow loss before it gets low.

The pressure of a sealed system rises and falls with the water temperature, by an amount that
depends on the water volume and the expansion vessel. Comparing raw pressures would call the end
of the heating season, when the water cools for good, a leak. So the pressure is first related to
the water temperature, from how the two move together within the last days, and each day's
pressure is corrected to a common temperature. A leak then shows as a fall of the corrected
pressure over days. A jump up is someone topping the system up and starts a new history.

Many boilers measure the pressure after their pump, so the reading jumps by the pump's head
whenever it runs (a Lumea reads 1.0 bar standing and 1.55 bar pumping). A daily mean would then
follow how long the pump ran: it fell from 1.59 to 1.20 bar in a week of mild weather without a
drop of water lost. So each day's readings are split into a standing and a pumping level when
they go back and forth between two levels, and the trend follows the standing pressure. A day
the pump never stopped is brought down by the head learned on days that had both.
"""

from __future__ import annotations

from collections import deque
from itertools import pairwise
from typing import Any

SECONDS_PER_HOUR = 3600.0
HISTORY_DAYS = 14
# A day counts once this much of it was measured
MINIMUM_DAY_HOURS = 6.0
MINIMUM_DAYS = 4
# Pressure against temperature: about three days of memory, used once it has seen enough
FIT_HOURS = 72.0
FIT_MINIMUM_HOURS = 12.0
FIT_MINIMUM_VARIANCE = 4.0
FIT_MAXIMUM_BAR_PER_K = 0.03
# A rise this large from one day to the next is a top-up
TOP_UP_RISE = 0.15
# A pump adds at least this much to the reading; a smaller spread is the water warming
PUMP_HEAD_MINIMUM = 0.25
# A level seen for less than this in a day is a glitch, not the pump
MINIMUM_LEVEL_SECONDS = 1800.0
# Readings of a day are kept as runs of the same value, rounded to this
RESOLUTION_BAR = 0.01
MAXIMUM_RUNS = 5000
# The saved model: 2 splits the standing and pumping readings; days saved before mixed them
MODEL_VERSION = 2

ONE_LEVEL = "one"
TWO_LEVELS = "two"


def slope(values: list[float]) -> float | None:
    """Least squares slope per step of evenly spaced values."""
    count = len(values)
    if count < MINIMUM_DAYS:
        return None
    mean_x = (count - 1) / 2
    mean_y = sum(values) / count
    numerator = sum((x - mean_x) * (y - mean_y) for x, y in enumerate(values))
    denominator = sum((x - mean_x) ** 2 for x in range(count))
    return numerator / denominator


class _Run:
    """Readings in a row at the same pressure: their time, count and water temperature."""

    __slots__ = ("count", "pressure", "seconds", "temperature", "temperature_seconds")

    def __init__(self, pressure: float) -> None:
        self.pressure = pressure
        self.seconds = self.temperature = self.temperature_seconds = 0.0
        self.count = 0


def _mean(runs: list[_Run]) -> tuple[float, float | None, float]:
    """Time-weighted pressure and water temperature of these runs, and their seconds."""
    seconds = sum(run.seconds for run in runs)
    pressure = sum(run.pressure * run.seconds for run in runs) / seconds
    temperature_seconds = sum(run.temperature_seconds for run in runs)
    temperature = (
        sum(run.temperature for run in runs) / temperature_seconds
        if temperature_seconds >= seconds / 2
        else None
    )
    return pressure, temperature, seconds


def _split(runs: list[_Run]) -> float | None:
    """Return the pressure that best splits the day into two levels (most variance between)."""
    values = sorted({run.pressure for run in runs})
    if len(values) < 2:  # noqa: PLR2004
        return None
    weight = dict.fromkeys(values, 0.0)
    for run in runs:
        weight[run.pressure] += run.seconds
    total = sum(weight.values())
    if total <= 0:
        return None
    grand = sum(value * seconds for value, seconds in weight.items()) / total
    best, best_score = None, -1.0
    low_seconds = low_sum = 0.0
    for lower, upper in pairwise(values):
        low_seconds += weight[lower]
        low_sum += lower * weight[lower]
        high_seconds = total - low_seconds
        if low_seconds <= 0 or high_seconds <= 0:
            continue
        low_mean = low_sum / low_seconds
        high_mean = (grand * total - low_sum) / high_seconds
        score = low_seconds * high_seconds * (high_mean - low_mean) ** 2
        if score > best_score:
            best, best_score = (lower + upper) / 2, score
    return best


# A day: one level (pressure, temperature) or two (standing, its temperature, pumping, its)
type Day = tuple[str, float, float | None, float | None, float | None]


class PressureTrend:
    """Daily standing pressures corrected for the water temperature."""

    def __init__(self) -> None:
        self._days: deque[Day] = deque(maxlen=HISTORY_DAYS)
        self._day: str | None = None
        self._runs: list[_Run] = []
        # The standing level of the last day, so the temperature fit takes only those readings
        self._standing_reference: float | None = None

        # Running means of T, p, T² and T·p
        self._fit: list[float] | None = None
        self._fit_hours = 0.0
        # Readings left out as glitches since the start
        self.spikes = 0

    @property
    def coefficient(self) -> float:
        """Pressure change per kelvin of water temperature, in bar/K; 0 until it is known."""
        if self._fit is None or self._fit_hours < FIT_MINIMUM_HOURS:
            return 0.0
        mean_t, mean_p, mean_tt, mean_tp = self._fit
        variance = mean_tt - mean_t * mean_t
        if variance < FIT_MINIMUM_VARIANCE:
            return 0.0
        return min(max((mean_tp - mean_t * mean_p) / variance, 0.0), FIT_MAXIMUM_BAR_PER_K)

    @property
    def pump_head(self) -> float | None:
        """How much the running pump adds to the reading, in bar, once a day showed both."""
        heads = [
            day[3] - day[1] for day in self._days if day[0] == TWO_LEVELS and day[3] is not None
        ]
        return sum(heads) / len(heads) if heads else None

    def _standing_days(self) -> list[tuple[float, float | None]]:
        """Each day's standing pressure and water temperature; a pumping day brought down.

        A day with one level is taken as pumping when that level lies nearer the pumping than
        the standing level of the closest day that showed both.
        """
        head = self.pump_head
        days = list(self._days)
        both = [index for index, day in enumerate(days) if day[0] == TWO_LEVELS]
        standing: list[tuple[float, float | None]] = []
        for index, (kind, level, temperature, _, _) in enumerate(days):
            if kind == TWO_LEVELS or head is None:
                standing.append((level, temperature))
                continue
            nearest = days[min(both, key=lambda other: abs(other - index))]
            pumping = nearest[3] if nearest[3] is not None else nearest[1] + head
            if abs(level - pumping) < abs(level - nearest[1]):
                standing.append((level - head, temperature))
            else:
                standing.append((level, temperature))
        return standing

    def corrected(self) -> list[float]:
        """Return the daily standing pressures, each brought to the mean temperature of the days."""
        days = self._standing_days()
        temperatures = [temperature for _, temperature in days if temperature is not None]
        if not temperatures:
            return [pressure for pressure, _ in days]

        reference = sum(temperatures) / len(temperatures)
        coefficient = self.coefficient
        return [
            pressure if temperature is None else pressure - coefficient * (temperature - reference)
            for pressure, temperature in days
        ]

    @property
    def per_day(self) -> float | None:
        """Change of the corrected pressure in bar per day, once there are enough days."""
        return slope(self.corrected())

    @property
    def drop(self) -> float:
        """How far the latest day is below the highest day."""
        values = self.corrected()
        return max(values) - values[-1] if values else 0.0

    @property
    def latest(self) -> float | None:
        """The latest day's standing pressure."""
        days = self._standing_days()
        return days[-1][0] if days else None

    def update(self, dt: float, day: str, pressure: float, temperature: float | None) -> bool:
        """Feed one reading; return True when a day was completed."""
        completed = False
        if day != self._day:
            completed = self._close_day()
            self._day = day

        value = round(round(pressure / RESOLUTION_BAR) * RESOLUTION_BAR, 3)
        if not self._runs or self._runs[-1].pressure != value:
            if len(self._runs) >= MAXIMUM_RUNS:
                return completed
            self._runs.append(_Run(value))
        run = self._runs[-1]
        run.seconds += dt
        run.count += 1
        if temperature is not None:
            run.temperature_seconds += dt
            run.temperature += temperature * dt
            reference = self._standing_reference
            if reference is None or pressure < reference + PUMP_HEAD_MINIMUM / 2:
                self._learn(dt, pressure, temperature)
        return completed

    def _learn(self, dt: float, pressure: float, temperature: float) -> None:
        sample = [temperature, pressure, temperature * temperature, temperature * pressure]
        if self._fit is None:
            self._fit = sample
            return

        weight = min(1.0, dt / (FIT_HOURS * SECONDS_PER_HOUR))
        self._fit = [
            mean + (value - mean) * weight for mean, value in zip(self._fit, sample, strict=True)
        ]
        self._fit_hours += dt / SECONDS_PER_HOUR

    def _day_levels(self, runs: list[_Run]) -> Day | None:
        """Read the day's level or levels from its runs of readings."""
        split = _split(runs)
        if split is not None:
            low = [run for run in runs if run.pressure < split]
            high = [run for run in runs if run.pressure >= split]
            low_pressure, low_temperature, low_seconds = _mean(low)
            high_pressure, high_temperature, high_seconds = _mean(high)
            if high_pressure - low_pressure >= PUMP_HEAD_MINIMUM:
                short = [
                    side
                    for side, seconds in ((low, low_seconds), (high, high_seconds))
                    if seconds < MINIMUM_LEVEL_SECONDS
                ]
                if short:
                    # A glitch: the day is its other level
                    self.spikes += sum(run.count for run in short[0])
                    kept = high if short[0] is low else low
                    pressure, temperature, _ = _mean(kept)
                    return ONE_LEVEL, pressure, temperature, None, None
                switches = sum(
                    1
                    for before, after in pairwise(runs)
                    if (before.pressure < split) != (after.pressure < split)
                )
                if switches >= 2:  # noqa: PLR2004
                    return (
                        TWO_LEVELS,
                        low_pressure,
                        low_temperature,
                        high_pressure,
                        high_temperature,
                    )
                # One step and no way back: a top-up or a loss; the day ends at the new level
                pressure, temperature, _ = _mean(high if runs[-1].pressure >= split else low)
                return ONE_LEVEL, pressure, temperature, None, None
        pressure, temperature, _ = _mean(runs)
        return ONE_LEVEL, pressure, temperature, None, None

    def _close_day(self) -> bool:
        runs, self._runs = self._runs, []
        seconds = sum(run.seconds for run in runs)
        if self._day is None or seconds < MINIMUM_DAY_HOURS * SECONDS_PER_HOUR:
            return False

        day = self._day_levels(runs)
        if day is None:
            return False
        previous = self._standing_reference
        self._days.append(day)
        standing = self._standing_days()[-1][0]
        if previous is not None and abs(standing - previous) >= PUMP_HEAD_MINIMUM:
            # The pump showed for the first time, or the system was topped up: the fit of
            # pressure against temperature mixed both levels
            self._fit, self._fit_hours = None, 0.0
        self._standing_reference = standing

        values = self.corrected()
        if len(values) > 1 and values[-1] - values[-2] >= TOP_UP_RISE:
            # Topped up: the days before say nothing about what is lost from here on
            latest = self._days[-1]
            self._days.clear()
            self._days.append(latest)
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": MODEL_VERSION,
            "days": [list(day) for day in self._days],
            "standing": self._standing_reference,
            "fit": self._fit,
            "fit_hours": self._fit_hours,
        }

    def load(self, data: object) -> None:
        if not isinstance(data, dict) or data.get("model") != MODEL_VERSION:
            # Days saved before the levels were split mixed them, so the history starts over
            return

        def number(value: object) -> float | None:
            return float(value) if isinstance(value, int | float) else None

        for item in data.get("days") or []:
            if (
                isinstance(item, list)
                and len(item) == 5  # noqa: PLR2004
                and item[0] in (ONE_LEVEL, TWO_LEVELS)
                and (level := number(item[1])) is not None
            ):
                self._days.append(
                    (item[0], level, number(item[2]), number(item[3]), number(item[4]))
                )
        self._standing_reference = number(data.get("standing"))

        fit, hours = data.get("fit"), data.get("fit_hours")
        if (
            isinstance(fit, list)
            and len(fit) == 4  # noqa: PLR2004
            and all(isinstance(value, int | float) for value in fit)
            and isinstance(hours, int | float)
        ):
            self._fit = [float(value) for value in fit]
            self._fit_hours = float(hours)

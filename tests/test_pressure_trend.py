"""Tests for following the heating water pressure over days."""

import math
from datetime import date, timedelta

import pytest

from custom_components.sat.pressure_trend import PressureTrend

BAR_PER_K = 0.01


def feed(
    trend: PressureTrend,
    day: date,
    days: int,
    *,
    pressure: float,
    temperature: float,
    loss_per_day: float = 0.0,
    swing: float = 8.0,
) -> tuple[date, float]:
    """Feed whole days of a system whose pressure follows its water temperature."""
    for _ in range(days):
        for step in range(24 * 12):
            water = temperature + swing * math.sin(2 * math.pi * step / 36)
            reading = pressure + BAR_PER_K * (water - 30)
            trend.update(300, day.isoformat(), round(reading, 2), water)
        pressure -= loss_per_day
        day += timedelta(days=1)
    return day, pressure


def test_a_leak_shows_as_a_falling_pressure() -> None:
    trend = PressureTrend()
    day, pressure = feed(trend, date(2026, 11, 1), 3, pressure=1.5, temperature=30)
    feed(trend, day, 8, pressure=pressure, temperature=30, loss_per_day=0.02)

    assert trend.per_day is not None
    assert trend.per_day < -0.01
    assert trend.drop > 0.1


def test_the_end_of_the_heating_season_is_not_a_leak() -> None:
    trend = PressureTrend()
    day, _ = feed(trend, date(2026, 4, 1), 6, pressure=1.5, temperature=35)

    # The water cools by 15 K over a few days, which alone takes 0.15 bar off the reading
    for cooler in (30, 26, 23, 21, 20, 20):
        day, _ = feed(trend, day, 1, pressure=1.5, temperature=cooler, swing=1.0)

    assert abs(trend.coefficient - BAR_PER_K) < 0.003
    assert trend.per_day is not None
    assert abs(trend.per_day) < 0.005
    assert trend.drop < 0.06


def test_a_top_up_starts_a_new_history() -> None:
    trend = PressureTrend()
    day, pressure = feed(
        trend, date(2026, 11, 1), 8, pressure=1.4, temperature=30, loss_per_day=0.03
    )
    assert trend.per_day is not None

    feed(trend, day, 2, pressure=pressure + 0.5, temperature=30)

    assert trend.per_day is None
    assert trend.drop < 0.01


def test_the_history_survives_a_restart() -> None:
    trend = PressureTrend()
    feed(trend, date(2026, 11, 1), 8, pressure=1.5, temperature=30, loss_per_day=0.02)

    restored = PressureTrend()
    restored.load(trend.to_dict())

    assert restored.per_day == trend.per_day
    assert restored.coefficient == trend.coefficient


def test_brief_glitches_do_not_make_a_trend() -> None:
    # A steady system whose gauge reads 2.2 instead of 1.6 bar for ten minutes on later days
    clean, glitchy = PressureTrend(), PressureTrend()
    day = date(2026, 11, 1)
    for index in range(10):
        for step in range(24 * 12):
            reading = 1.6
            if index >= 5 and 120 <= step < 122:
                reading = 2.2
            clean.update(300, day.isoformat(), 1.6, 40.0)
            glitchy.update(300, day.isoformat(), reading, 40.0)
        day += timedelta(days=1)

    assert glitchy.per_day is not None
    assert abs(glitchy.per_day) < 0.001
    assert glitchy.drop < 0.005
    # Counted as each day closes: the last day is still open
    assert glitchy.spikes == 4 * 2
    assert glitchy.coefficient == clean.coefficient


def pump_days(
    trend: PressureTrend,
    day: date,
    shares: list[float],
    *,
    standing: float = 1.0,
    head: float = 0.55,
    loss_per_day: float = 0.0,
) -> date:
    """Feed days of a gauge after the pump: it runs this share of each day, in hourly runs."""
    for share in shares:
        for step in range(24 * 12):
            running = (step % 12) < round(share * 12)
            water = 40.0 if running else 32.0
            reading = standing + (head if running else 0.0) + 0.002 * (water - 35)
            trend.update(300, day.isoformat(), round(reading, 3), water)
        standing -= loss_per_day
        day += timedelta(days=1)
    return day


def test_a_pump_running_less_is_not_a_leak() -> None:
    # A Lumea read 1.59 bar a day while the pump ran all day and 1.20 bar once it ran a third
    trend = PressureTrend()
    pump_days(trend, date(2026, 12, 2), [1.0, 1.0, 1.0, 1.0, 0.9, 0.7, 0.75, 0.55, 0.35, 0.4, 0.4])

    assert trend.pump_head == pytest.approx(0.55, abs=0.03)
    assert trend.per_day is not None
    assert abs(trend.per_day) < 0.003
    assert trend.drop < 0.03
    assert trend.latest == pytest.approx(1.0, abs=0.03)


def test_a_leak_shows_through_the_pump_head() -> None:
    trend = PressureTrend()
    pump_days(trend, date(2026, 12, 2), [0.5] * 9, loss_per_day=0.02)

    assert trend.per_day is not None
    assert trend.per_day < -0.015


def test_the_pumping_days_before_the_first_stop_join_the_standing_ones() -> None:
    trend = PressureTrend()
    day = pump_days(trend, date(2026, 12, 2), [1.0, 1.0, 1.0, 1.0])
    pump_days(trend, day, [0.5, 0.5, 0.5])

    # Six closed days at the same standing pressure, not a drop of the pump's head
    assert len(trend.corrected()) == 6
    assert trend.drop < 0.03


def test_the_levels_survive_a_restart() -> None:
    trend = PressureTrend()
    pump_days(trend, date(2026, 12, 2), [0.5] * 6)

    restored = PressureTrend()
    restored.load(trend.to_dict())
    assert restored.pump_head == trend.pump_head
    assert restored.per_day == trend.per_day


def test_days_saved_before_the_levels_start_over() -> None:
    restored = PressureTrend()
    restored.load({"days": [[1.5, 30.0]] * 8, "fit": [30.0, 1.5, 916.0, 45.0], "fit_hours": 80.0})
    assert restored.corrected() == []
    assert restored.coefficient == 0.0


def test_a_pump_stopping_once_for_good_is_not_a_second_level() -> None:
    # The water lost at noon stays lost: one step down, no way back
    trend = PressureTrend()
    day = date(2026, 11, 1)
    for step in range(24 * 12):
        trend.update(300, day.isoformat(), 1.5 if step < 144 else 1.1, 30.0)
    trend.update(300, (day + timedelta(days=1)).isoformat(), 1.1, 30.0)
    assert trend.pump_head is None
    assert trend.latest == pytest.approx(1.1)


def test_nothing_known_before_a_day_closes() -> None:
    restored = PressureTrend()
    assert restored.corrected() == []
    assert restored.coefficient == 0.0


def test_a_glitch_in_the_first_hour_of_a_day_still_counts() -> None:
    # Too little of the day is known yet to call a reading a glitch
    trend = PressureTrend()
    trend.update(300, "2026-11-01", 1.6, 40.0)
    trend.update(300, "2026-11-01", 2.2, 40.0)
    assert trend.spikes == 0


def test_a_top_up_during_the_day_shows_the_next_day() -> None:
    trend = PressureTrend()
    day, pressure = feed(
        trend, date(2026, 11, 1), 8, pressure=1.3, temperature=30, loss_per_day=0.03
    )
    assert trend.per_day is not None
    assert trend.per_day < 0

    # Topped up at noon: the rest of that day is left out, the next day starts a new history
    for step in range(24 * 12):
        reading = pressure if step < 144 else pressure + 0.5
        trend.update(300, day.isoformat(), reading, 30.0)
    day += timedelta(days=1)
    day, _ = feed(trend, day, 1, pressure=pressure + 0.5, temperature=30, swing=1.0)
    # The first reading of the following day closes the day before
    trend.update(300, day.isoformat(), pressure + 0.5, 30.0)

    assert trend.per_day is None
    assert trend.latest is not None
    assert trend.latest > pressure + 0.4

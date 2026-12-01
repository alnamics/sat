"""The flow guard learns which open valves cut ignitions out and lets a block wait."""

import pytest

from custom_components.sat.flow_guard import (
    AFTER_HOT_WATER_SECONDS,
    LOOP_SETTLE_SECONDS,
    MAXIMUM_WAIT_SECONDS,
    PROBE_SECONDS,
    FlowGuard,
    LoopTracker,
)

KIDS = frozenset({"climate.kids"})
KIDS_AND_LIVING = frozenset({"climate.kids", "climate.living"})


def ignition(guard: FlowGuard, now: float, loops: frozenset[str], seconds: float) -> float:
    """Light in an on-phase and burn this long; return the time after it."""
    guard.update(now, flame=True, hot_water=False, on_phase=True, loops=loops)
    guard.update(now + seconds, flame=False, hot_water=False, on_phase=True, loops=loops)
    # The block ends and a new one starts later
    guard.update(now + seconds + 1, flame=False, hot_water=False, on_phase=False, loops=loops)
    return now + seconds + 600


def test_a_valve_set_that_cuts_ignitions_out_is_learned() -> None:
    guard = FlowGuard()
    now = 0.0
    for _ in range(3):
        now = ignition(guard, now, KIDS, 15)
    now = ignition(guard, now, KIDS_AND_LIVING, 1500)

    assert guard.too_little_flow(KIDS)
    assert not guard.too_little_flow(KIDS_AND_LIVING)
    assert guard.attributes["flow_guard_sets"]["climate.kids"][1] > 2


def test_a_block_waits_for_another_valve_and_then_lights() -> None:
    guard = FlowGuard()
    now = 0.0
    for _ in range(3):
        now = ignition(guard, now, KIDS, 15)

    guard.update(now, flame=False, hot_water=False, on_phase=True, loops=KIDS)
    assert guard.wait(now, flame=False, loops=KIDS)
    assert guard.wait(now + 600, flame=False, loops=KIDS)
    # The living room opens: the block lights, and does not wait again in this block
    assert not guard.wait(now + 900, flame=False, loops=KIDS_AND_LIVING)
    assert not guard.wait(now + 960, flame=False, loops=KIDS)
    assert guard.waits == 1


def test_the_wait_has_a_limit() -> None:
    guard = FlowGuard()
    now = 0.0
    for _ in range(3):
        now = ignition(guard, now, KIDS, 15)

    assert guard.wait(now, flame=False, loops=KIDS)
    assert guard.wait(now + MAXIMUM_WAIT_SECONDS - 1, flame=False, loops=KIDS)
    assert not guard.wait(now + MAXIMUM_WAIT_SECONDS, flame=False, loops=KIDS)


def test_ignitions_after_hot_water_teach_nothing() -> None:
    guard = FlowGuard()
    now = 0.0
    for _ in range(3):
        guard.update(now, flame=True, hot_water=True, on_phase=True, loops=KIDS)
        now += 100
        now = ignition(guard, now + AFTER_HOT_WATER_SECONDS / 2, KIDS, 15)

    assert not guard.too_little_flow(KIDS)


def test_unknown_valves_and_good_burns_never_wait() -> None:
    guard = FlowGuard()
    assert not guard.wait(0.0, flame=False, loops=KIDS)
    now = 0.0
    for _ in range(4):
        now = ignition(guard, now, KIDS, 1500)
    assert not guard.wait(now, flame=False, loops=KIDS)


def test_the_learned_sets_survive_a_restart() -> None:
    guard = FlowGuard()
    now = 0.0
    for _ in range(3):
        now = ignition(guard, now, frozenset(), 15)

    restored = FlowGuard()
    restored.restore(guard.attributes["flow_guard_sets"])
    assert restored.too_little_flow(frozenset())


def test_a_valve_counts_once_it_has_had_time_to_open() -> None:
    loops = LoopTracker()
    loops.seen("climate.kids", open_=True, now=0.0)
    assert loops.open_loops(LOOP_SETTLE_SECONDS - 1) == frozenset()
    assert loops.open_loops(LOOP_SETTLE_SECONDS) == KIDS


def test_a_thermostat_switching_each_minute_never_counts() -> None:
    loops = LoopTracker()
    now = 0.0
    for _ in range(20):
        loops.seen("climate.living", open_=True, now=now)
        now += 60
        assert loops.open_loops(now) == frozenset()
        loops.seen("climate.living", open_=False, now=now)
        now += 5


def test_a_repeated_heating_report_keeps_the_start() -> None:
    loops = LoopTracker()
    loops.seen("climate.kids", open_=True, now=0.0)
    loops.seen("climate.kids", open_=True, now=100.0)
    assert loops.open_loops(LOOP_SETTLE_SECONDS) == KIDS


def test_valves_open_at_startup_have_had_their_time() -> None:
    loops = LoopTracker()
    loops.seen("climate.kids", open_=True, now=500.0, settled=True)
    assert loops.open_loops(500.0) == KIDS


def test_a_longer_configured_opening_time_is_kept() -> None:
    loops = LoopTracker(settle_seconds=300.0)
    loops.seen("climate.kids", open_=True, now=0.0)
    assert loops.open_loops(200.0) == frozenset()
    assert loops.open_loops(300.0) == KIDS
    # A shorter one is raised to the actuator's time
    assert LoopTracker(settle_seconds=30.0).settle_seconds == LOOP_SETTLE_SECONDS


def test_a_cut_out_after_a_reheat_and_a_burn_off_phase_are_not_learned() -> None:
    guard = FlowGuard()
    # A burn the off-phase carries on, ending shortly: not an ignition cut out
    guard.update(0.0, flame=True, hot_water=False, on_phase=True, loops=KIDS)
    guard.update(30.0, flame=False, hot_water=False, on_phase=False, loops=KIDS)
    # A burn that lights outside an on-phase
    guard.update(100.0, flame=True, hot_water=False, on_phase=False, loops=KIDS)
    guard.update(110.0, flame=False, hot_water=False, on_phase=False, loops=KIDS)
    assert guard.attributes["flow_guard_sets"] == {}


def test_a_long_burn_counts_once_it_has_ended() -> None:
    guard = FlowGuard()
    guard.update(0.0, flame=True, hot_water=False, on_phase=True, loops=KIDS_AND_LIVING)
    guard.update(200.0, flame=True, hot_water=False, on_phase=True, loops=KIDS_AND_LIVING)
    assert guard.attributes["flow_guard_sets"] == {}
    # The on-phase ends first and the boiler burns on a few minutes: still taken, once
    guard.update(1500.0, flame=True, hot_water=False, on_phase=False, loops=KIDS_AND_LIVING)
    guard.update(1700.0, flame=False, hot_water=False, on_phase=False, loops=KIDS_AND_LIVING)
    assert guard.attributes["flow_guard_sets"]["climate.kids,climate.living"] == [1.0, 0.0]


def test_a_burn_that_turns_to_hot_water_teaches_nothing() -> None:
    # The boiler switches to its cylinder 3 minutes in, without a flag the guard would see
    # before: the flame tracker only tells it from the water a little later
    guard = FlowGuard()
    guard.update(0.0, flame=True, hot_water=False, on_phase=True, loops=KIDS)
    guard.update(240.0, flame=True, hot_water=False, on_phase=True, loops=KIDS)
    guard.update(300.0, flame=True, hot_water=True, on_phase=True, loops=KIDS)
    guard.update(700.0, flame=False, hot_water=False, on_phase=True, loops=KIDS)
    assert guard.attributes["flow_guard_sets"] == {}


def test_the_morning_of_29_november_makes_the_kids_room_alone_wait() -> None:
    # Only the children's room loop open from 11:00: two burns turned into hidden cylinder
    # reheats, the rest cut out within seconds, every ten minutes
    guard = FlowGuard()
    t = 11 * 3600.0

    def step(at: float, *, flame: bool, hot_water: bool = False) -> None:
        guard.update(t + at, flame=flame, hot_water=hot_water, on_phase=True, loops=KIDS)

    step(3 * 60 + 51, flame=True)  # 11:03:51, turns to a reheat at about 11:08
    step(8 * 60, flame=True, hot_water=True)
    step(15 * 60 + 28, flame=False)
    # 11:34:56, 11:45:31 and 12:22:27 cut out after 12-32 s; those at 11:17, 11:24 and 12:11
    # came right after a reheat and say nothing of the flow
    for minute in (34.93, 45.52, 82.45):
        step(minute * 60, flame=True)
        step(minute * 60 + 20, flame=False)
    assert guard.too_little_flow(KIDS)
    # The block at 13:03 waits for another loop
    guard.update(t + 110 * 60, flame=False, hot_water=False, on_phase=False, loops=KIDS)
    assert guard.wait(t + 123 * 60, flame=False, loops=KIDS)


def test_half_of_the_ignitions_cut_out_is_enough_to_wait() -> None:
    guard = FlowGuard()
    now = 0.0
    for seconds in (1500, 15, 1500, 15):
        now = ignition(guard, now, KIDS, seconds)
    # The saved state of 29 November: 2.95 ignitions, 1.64 of them cut out
    attempts, cut_outs = guard.attributes["flow_guard_sets"]["climate.kids"]
    assert 0.5 <= cut_outs / attempts < 0.6
    assert guard.too_little_flow(KIDS)


def test_good_ignitions_clear_a_set_again() -> None:
    guard = FlowGuard()
    now = 0.0
    for _ in range(3):
        now = ignition(guard, now, KIDS, 15)
    assert guard.too_little_flow(KIDS)
    # More water came (a pump or a bypass): the same valves now burn on
    for _ in range(4):
        now = ignition(guard, now, KIDS, 1500)
    assert not guard.too_little_flow(KIDS)


def test_a_broken_restore_is_ignored() -> None:
    guard = FlowGuard()
    guard.restore({"climate.kids": "x", 3: [1, 1], "climate.a": [1.0]})
    guard.restore(None)
    assert guard.attributes["flow_guard_sets"] == {}


def test_a_shorter_or_no_wait_can_be_set() -> None:
    for minutes, waits in ((10, True), (0, False)):
        guard = FlowGuard(minutes * 60.0)
        now = 0.0
        for _ in range(3):
            now = ignition(guard, now, KIDS, 15)
        assert guard.wait(now, flame=False, loops=KIDS) is waits
        if waits:
            assert guard.wait(now + 599, flame=False, loops=KIDS)
            assert not guard.wait(now + 600, flame=False, loops=KIDS)


def test_the_default_wait_is_45_minutes() -> None:
    assert FlowGuard().maximum_wait_seconds == 45 * 60


def hot_ignition(
    guard: FlowGuard,
    now: float,
    loops: frozenset[str],
    seconds: float,
    *,
    water: float,
    peak: float,
    end_phase: bool = True,
) -> float:
    """Light from water at this temperature, reach the peak within seconds, burn this long."""
    guard.update(
        now,
        flame=False,
        hot_water=False,
        on_phase=True,
        loops=loops,
        flow=water + 0.2,
        return_temperature=water,
    )
    guard.update(now + 1, flame=True, hot_water=False, on_phase=True, loops=loops, flow=water)
    guard.update(
        now + 1 + min(seconds - 1, 20),
        flame=True,
        hot_water=False,
        on_phase=True,
        loops=loops,
        flow=peak,
    )
    guard.update(
        now + 1 + seconds,
        flame=False,
        hot_water=False,
        on_phase=True,
        loops=loops,
        flow=peak - 10,
        return_temperature=water + 3,
    )
    if end_phase:
        guard.update(now + seconds + 2, flame=False, hot_water=False, on_phase=False, loops=loops)
    return now + seconds + 600


def test_the_rise_of_an_ignition_is_learned_per_valve_set() -> None:
    guard = FlowGuard()
    now = hot_ignition(guard, 0.0, KIDS, 26, water=30.4, peak=49.4)
    assert guard.ignition_rise(KIDS) == pytest.approx(19.0)
    now = hot_ignition(guard, now, KIDS, 4495, water=26.2, peak=46.3)
    # Each ignition weighs a fifth
    assert guard.ignition_rise(KIDS) == pytest.approx(19.0 * 0.8 + 20.1 * 0.2)
    assert guard.ignition_rise(KIDS_AND_LIVING) is None
    assert guard.attributes["flow_guard_ignition_rise"]["climate.kids"] == pytest.approx(
        19.2, abs=0.05
    )


def test_the_evening_of_29_november_waits_for_the_water_to_cool() -> None:
    # The kids' room alone: cut out from 30.4 °C, taken from 26.2 °C after a long wait, which
    # brought its share of cut-outs under a half; at 19:04 it lit from 30.4 °C and cut out again
    guard = FlowGuard()
    now = 0.0
    for _ in range(2):
        now = hot_ignition(guard, now, KIDS, 26, water=30.4, peak=49.4)
    now = hot_ignition(guard, now, KIDS, 4495, water=26.2, peak=46.3)
    now = hot_ignition(guard, now, KIDS, 4495, water=26.4, peak=46.3)
    assert not guard.too_little_flow(KIDS)

    # The rise says an ignition from 30.4 °C reaches 49 °C against 45 °C: it waits
    assert guard.wait(now, flame=False, loops=KIDS, water=30.4, setpoint=45.0)
    assert guard.wait(now + 600, flame=False, loops=KIDS, water=28.0, setpoint=45.0)
    # Cooled to where the rise stays within 2 K of the setpoint: it goes ahead
    assert not guard.wait(now + 1200, flame=False, loops=KIDS, water=26.9, setpoint=45.0)
    assert guard.release_reason == "cooled"
    assert guard.waits == 1


def test_a_cut_out_in_the_middle_of_a_block_holds_the_boiler() -> None:
    # 19:04, 19:14 and 19:25: after the first cut-out the boiler relit by itself twice
    guard = FlowGuard()
    now = 0.0
    for _ in range(2):
        now = hot_ignition(guard, now, KIDS, 4495, water=26.2, peak=46.3)
    assert not guard.wait(now, flame=False, loops=KIDS, water=30.4, setpoint=45.0)

    now = hot_ignition(guard, now, KIDS, 26, water=30.4, peak=49.4, end_phase=False)
    # Still the same on-phase: the guard holds before the boiler's own relight
    assert guard.wait(now, flame=False, loops=KIDS, water=36.0, setpoint=45.0)
    assert guard.wait(now + 300, flame=False, loops=KIDS, water=31.0, setpoint=45.0)
    # The living room opens: that set never cut out, the ignition goes ahead
    assert not guard.wait(now + 400, flame=False, loops=KIDS_AND_LIVING, water=31.0, setpoint=45.0)
    assert guard.release_reason == "loop"


def test_a_set_that_never_cut_out_lights_from_warm_water() -> None:
    guard = FlowGuard()
    now = 0.0
    for _ in range(3):
        now = hot_ignition(guard, now, KIDS_AND_LIVING, 1400, water=30.3, peak=47.0)
    assert not guard.wait(now, flame=False, loops=KIDS_AND_LIVING, water=33.0, setpoint=45.0)
    assert guard.waits == 0


def test_the_waits_of_one_block_together_stay_within_the_limit() -> None:
    guard = FlowGuard()
    now = 0.0
    for _ in range(2):
        now = hot_ignition(guard, now, KIDS, 26, water=30.4, peak=49.4)

    assert guard.wait(now, flame=False, loops=KIDS, water=30.0, setpoint=45.0)
    # Lights after 40 minutes, cuts out again: only 5 minutes of waiting are left
    guard.update(now + 2400, flame=False, hot_water=False, on_phase=True, loops=KIDS, flow=27.0)
    assert not guard.wait(now + 2400, flame=False, loops=KIDS, water=26.5, setpoint=45.0)
    now = hot_ignition(guard, now + 2401, KIDS, 26, water=26.5, peak=48.0, end_phase=False)
    assert guard.wait(now, flame=False, loops=KIDS, water=34.0, setpoint=45.0)
    assert guard.wait(now + 299, flame=False, loops=KIDS, water=31.0, setpoint=45.0)
    assert not guard.wait(now + 300, flame=False, loops=KIDS, water=31.0, setpoint=45.0)
    assert guard.release_reason == "limit"


def test_the_learned_rises_survive_a_restart() -> None:
    guard = FlowGuard()
    hot_ignition(guard, 0.0, KIDS, 26, water=30.4, peak=49.4)
    attributes = guard.attributes

    restored = FlowGuard()
    restored.restore(attributes["flow_guard_sets"], attributes["flow_guard_ignition_rise"])
    assert restored.ignition_rise(KIDS) == pytest.approx(19.0)
    restored.restore({}, {"climate.kids": "hot", 3: 1.0})
    assert restored.ignition_rise(KIDS) == pytest.approx(19.0)


def test_a_short_cut_out_reads_its_peak_when_the_boiler_stops() -> None:
    # 1 December, 16:43: lit from 29.7 °C, the flow the gateway reported while it burned was
    # still low; the boiler stopped 19 s in at 49.6 °C
    guard = FlowGuard()
    guard.update(
        0.0,
        flame=False,
        hot_water=False,
        on_phase=True,
        loops=KIDS,
        flow=29.9,
        return_temperature=29.7,
    )
    guard.update(1.0, flame=True, hot_water=False, on_phase=True, loops=KIDS, flow=29.9)
    guard.update(8.0, flame=True, hot_water=False, on_phase=True, loops=KIDS, flow=40.0)
    guard.update(20.0, flame=False, hot_water=False, on_phase=True, loops=KIDS, flow=49.6)
    assert guard.ignition_rise(KIDS) == pytest.approx(19.9)


def test_a_cut_out_never_makes_the_rise_smaller() -> None:
    # The afternoon of 1 December: 18.5 K learned, then cut-outs read at 10 K took it to 14.8 K
    # and SAT lit from 30.8 °C into two more cut-outs
    guard = FlowGuard()
    guard.restore({"climate.kids": [4.0, 2.0]}, {"climate.kids": 18.5})
    for start in (0.0, 600.0, 1200.0):
        guard.update(
            start,
            flame=False,
            hot_water=False,
            on_phase=True,
            loops=KIDS,
            flow=30.2,
            return_temperature=30.1,
            setpoint=45.0,
        )
        guard.update(
            start + 1,
            flame=True,
            hot_water=False,
            on_phase=True,
            loops=KIDS,
            flow=30.2,
            setpoint=45.0,
        )
        guard.update(
            start + 20, flame=False, hot_water=False, on_phase=True, loops=KIDS, setpoint=45.0
        )
    assert guard.ignition_rise(KIDS) == pytest.approx(18.5)
    # Too warm to light: 30.8 + 18.5 is above 47 °C
    guard.update(1900.0, flame=False, hot_water=False, on_phase=False, loops=KIDS)
    assert guard.wait(1901.0, flame=False, loops=KIDS, water=30.8, setpoint=45.0)


def test_a_cut_out_shows_the_rise_reached_past_the_limit() -> None:
    # A cut-out read at only 10 K from 30 °C still went past 45 + 2 + 1 °C
    guard = FlowGuard()
    guard.update(
        0.0,
        flame=False,
        hot_water=False,
        on_phase=True,
        loops=KIDS,
        flow=30.0,
        return_temperature=30.0,
        setpoint=45.0,
    )
    guard.update(
        1.0, flame=True, hot_water=False, on_phase=True, loops=KIDS, flow=30.0, setpoint=45.0
    )
    guard.update(
        10.0, flame=True, hot_water=False, on_phase=True, loops=KIDS, flow=40.0, setpoint=45.0
    )
    guard.update(20.0, flame=False, hot_water=False, on_phase=True, loops=KIDS, setpoint=45.0)
    assert guard.ignition_rise(KIDS) == pytest.approx(18.0)


def test_water_that_stays_too_warm_holds_the_ignition_with_one_try_in_six_hours() -> None:
    # The kids' room alone with the floor water at 30 °C and a rise of 19.5 K: lighting can
    # only cut out. The first longest wait still tries, the next ones hold on
    guard = FlowGuard()
    guard.restore({"climate.kids": [4.8, 3.8]}, {"climate.kids": 19.5})

    assert guard.wait(0.0, flame=False, loops=KIDS, water=30.0, setpoint=45.0)
    assert not guard.wait(MAXIMUM_WAIT_SECONDS, flame=False, loops=KIDS, water=30.0, setpoint=45.0)
    assert guard.release_reason == "limit"
    assert not guard.holding_on

    # A later block: past its longest wait it holds on, while the water stays at 30 °C
    later = MAXIMUM_WAIT_SECONDS + 3600.0
    guard.update(later - 1, flame=False, hot_water=False, on_phase=False, loops=KIDS)
    assert guard.wait(later, flame=False, loops=KIDS, water=30.0, setpoint=45.0)
    assert guard.wait(
        later + MAXIMUM_WAIT_SECONDS, flame=False, loops=KIDS, water=30.0, setpoint=45.0
    )
    assert guard.holding_on
    assert guard.wait(later + 3 * 3600.0, flame=False, loops=KIDS, water=30.0, setpoint=45.0)
    # The water cools far enough after all: it lights
    assert not guard.wait(
        later + 3 * 3600.0 + 60, flame=False, loops=KIDS, water=27.4, setpoint=45.0
    )
    assert guard.release_reason == "cooled"
    assert not guard.holding_on

    # Another block holds on again; another loop opening lets it light at once
    again = later + 4 * 3600.0
    guard.update(again - 1, flame=False, hot_water=False, on_phase=False, loops=KIDS)
    assert guard.wait(again, flame=False, loops=KIDS, water=30.0, setpoint=45.0)
    assert guard.wait(
        again + MAXIMUM_WAIT_SECONDS, flame=False, loops=KIDS, water=30.0, setpoint=45.0
    )
    assert guard.holding_on
    assert not guard.wait(
        again + MAXIMUM_WAIT_SECONDS + 60,
        flame=False,
        loops=KIDS_AND_LIVING,
        water=30.0,
        setpoint=45.0,
    )
    assert guard.release_reason == "loop"

    # Six hours after the last try a block tries once more, to learn the rise anew
    probe = PROBE_SECONDS + MAXIMUM_WAIT_SECONDS + 1
    guard.update(probe - 1, flame=False, hot_water=False, on_phase=False, loops=KIDS)
    assert guard.wait(probe, flame=False, loops=KIDS, water=30.0, setpoint=45.0)
    assert not guard.wait(
        probe + MAXIMUM_WAIT_SECONDS, flame=False, loops=KIDS, water=30.0, setpoint=45.0
    )
    assert guard.release_reason == "limit"


def test_cut_outs_mark_the_water_as_limited() -> None:
    guard = FlowGuard()
    assert not guard.water_limited
    now = ignition(guard, 0.0, KIDS_AND_LIVING, 1500)
    assert not guard.water_limited
    ignition(guard, now, KIDS, 15)
    assert guard.water_limited

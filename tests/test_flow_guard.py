"""The flow guard learns which open valves cut ignitions out and lets a block wait."""

from custom_components.sat.flow_guard import (
    AFTER_HOT_WATER_SECONDS,
    LOOP_SETTLE_SECONDS,
    MAXIMUM_WAIT_SECONDS,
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

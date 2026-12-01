"""Hold a heating ignition while too few floor loops are open for the boiler to take it.

With most room valves closed a combi boiler at its ignition power heats the little water that
still flows by some 18 K within seconds and cuts out above its setpoint, then waits its
anti-cycling time. When the boiler's highest setpoint is already in use there is no room to
raise it, so the cure is more water or colder water: the guard learns which sets of open room
valves end the ignitions that way and how far each set's water rises at an ignition, and lets a
block wait, up to a limit, for another valve to open or for the water to cool so far that the
rise stays below the setpoint. A cut-out in the middle of a block holds the boiler the same way,
so it does not relight on its own into the next cut-out.
"""

from __future__ import annotations

from typing import Any

# A heating burn this short in an on-phase was cut out; one this long was taken. A burn counts
# as taken only once it has ended without heating hot water: a combi boiler may switch to its
# cylinder mid-burn without flagging it, and such a burn says nothing of the floor's water
CUT_OUT_SECONDS = 60.0
TAKEN_SECONDS = 180.0
# Each new ignition weighs this much against the older ones of the same valves
MEMORY = 0.8
# A set of valves is avoided once three ignitions (weighted) went at least half this way: every
# cut-out costs an ignition and the boiler's anti-cycling wait
MINIMUM_ATTEMPTS = 2.0
CUT_OUT_SHARE = 0.5
# A block waits at most this long for another valve, then lights anyway
MAXIMUM_WAIT_SECONDS = 2700.0
# Ignitions this soon after hot water cut out on the hot heat exchanger, not on the flow
AFTER_HOT_WATER_SECONDS = 300.0
# Only so many sets are kept
MAXIMUM_SETS = 32
# The rise of an ignition is the highest flow in its first this many seconds above the water
# it started from (the colder of flow and return, as the pump has mixed them while it waited)
RISE_SECONDS = 90.0
# A set whose ignitions cut out at least this often (weighted) is judged by its rise: it lights
# once the water plus that rise stays within this much above the setpoint. A Baxi board cut out
# 4 K above it and let 2 K pass
CUT_OUT_EVIDENCE = 0.5
IGNITION_HEADROOM_K = 2.0
# A cut-out shows the water rose past the boiler's limit, at least this far above the headroom:
# its rise is never read lower than that, as a burn of 20 seconds may end before the reported
# flow reaches its peak (a learned 18.5 K fell to 14.8 K that way, and two more burns cut out)
CUT_OUT_RISE_MARGIN_K = 1.0
# Where the water cannot cool far enough the wait no longer ends in a sure cut-out: it holds
# on, and only one ignition in this many seconds tries again, so the rise is learned anew once
# the loops let more water through
PROBE_SECONDS = 6 * 3600.0


# A thermal actuator takes minutes to open: a room valve counts as open once its thermostat has
# asked for heat this long without a break, so one switching every minute never counts
LOOP_SETTLE_SECONDS = 180.0


class LoopTracker:
    """Follow since when each room thermostat asks for heat, without a break."""

    def __init__(self, settle_seconds: float = LOOP_SETTLE_SECONDS) -> None:
        self.settle_seconds = max(LOOP_SETTLE_SECONDS, settle_seconds)
        self._since: dict[str, float] = {}

    def seen(self, entity_id: str, *, open_: bool, now: float, settled: bool = False) -> None:
        """Note a thermostat's state; a valve found open at startup has had its time."""
        if not open_:
            self._since.pop(entity_id, None)
        elif entity_id not in self._since:
            self._since[entity_id] = now - self.settle_seconds if settled else now

    def open_loops(self, now: float) -> frozenset[str]:
        """Return the room valves that have been open long enough to carry water."""
        return frozenset(
            entity_id
            for entity_id, since in self._since.items()
            if now - since >= self.settle_seconds
        )


def _key(loops: frozenset[str]) -> str:
    return ",".join(sorted(loops))


class FlowGuard:
    """Learn which open room valves cut ignitions out, and hold a block while they are all."""

    def __init__(self, maximum_wait_seconds: float = MAXIMUM_WAIT_SECONDS) -> None:
        self.maximum_wait_seconds = max(0.0, maximum_wait_seconds)
        # Weighted ignitions and cut-outs per set of open room valves
        self._sets: dict[str, list[float]] = {}
        # How far the water of each set rose at its ignitions, kelvin
        self._rises: dict[str, float] = {}
        # When the heating burn started, its open valves (none to learn after hot water), the
        # water it started from and the highest flow of its first seconds
        self._burn: tuple[float, str | None] | None = None
        self._burn_water: float | None = None
        self._burn_peak: float | None = None
        # The water before the flame lit
        self._water: float | None = None
        self._hot_water_ended: float | None = None
        self._waiting_since: float | None = None
        # Seconds this on-phase has waited already, over all its waits
        self._waited = 0.0
        self._released = False
        self.waits = 0
        # Why the last wait ended: "loop", "cooled" or "limit"
        self.release_reason: str | None = None
        # When each set last lit after its longest wait although its water stayed too warm
        self._probes: dict[str, float] = {}
        # The wait went past its limit and holds on, as lighting would cut out
        self.holding_on = False

    # ---------------------------------------------------------------- learning

    def update(
        self,
        now: float,
        *,
        flame: bool,
        hot_water: bool,
        on_phase: bool,
        loops: frozenset[str],
        flow: float | None = None,
        return_temperature: float | None = None,
        setpoint: float | None = None,
    ) -> None:
        """Follow the burns: when a heating burn starts, how far its water rose, how long."""
        if hot_water:
            self._hot_water_ended = now
            self._burn = None
            return

        if not on_phase:
            # A new on-phase may wait again
            self._waiting_since = None
            self._waited = 0.0
            self._released = False
            self.holding_on = False

        if not flame:
            temperatures = [t for t in (flow, return_temperature) if t is not None]
            self._water = min(temperatures) if temperatures else None

        if flame and self._burn is None and on_phase:
            after_hot_water = (
                self._hot_water_ended is not None
                and now - self._hot_water_ended <= AFTER_HOT_WATER_SECONDS
            )
            self._burn = (now, None if after_hot_water else _key(loops))
            self._burn_water = self._water
            self._burn_peak = flow
            # Lit: this block no longer waits
            self._released = True
            self._stop_waiting(now)
            return

        if flame and self._burn is not None and flow is not None:
            if now - self._burn[0] <= RISE_SECONDS:
                self._burn_peak = flow if self._burn_peak is None else max(self._burn_peak, flow)
            return

        if not flame and self._burn is not None:
            started, key = self._burn
            self._burn = None
            duration = now - started
            if key is None:
                return
            if flow is not None and duration <= RISE_SECONDS:
                # The flow the boiler stopped at is the peak of a short burn
                self._burn_peak = flow if self._burn_peak is None else max(self._burn_peak, flow)
            cut_out = duration < CUT_OUT_SECONDS and on_phase
            if cut_out or duration >= TAKEN_SECONDS:
                # Taken also when the on-phase ended first and the boiler burned on
                self._record(key, cut_out=cut_out)
                self._learn_rise(key, cut_out=cut_out, setpoint=setpoint)
            if cut_out:
                # The boiler relights by itself after its anti-cycling time: hold it for water
                self._released = False

    def _learn_rise(self, key: str, *, cut_out: bool, setpoint: float | None) -> None:
        water = self._burn_water
        if water is None or self._burn_peak is None:
            return
        rise = max(0.0, self._burn_peak - water)
        known = self._rises.get(key)
        if cut_out:
            # The water went past the limit: the rise was at least that, and a cut-out never
            # makes the learned rise smaller
            if setpoint is not None:
                rise = max(rise, setpoint + IGNITION_HEADROOM_K + CUT_OUT_RISE_MARGIN_K - water)
            self._rises[key] = rise if known is None else max(known, rise)
            return
        self._rises[key] = rise if known is None else known * MEMORY + rise * (1 - MEMORY)

    def _record(self, key: str, *, cut_out: bool) -> None:
        attempts, cut_outs = self._sets.get(key, [0.0, 0.0])
        self._sets[key] = [attempts * MEMORY + 1.0, cut_outs * MEMORY + (1.0 if cut_out else 0.0)]
        if len(self._sets) > MAXIMUM_SETS:
            # Drop the set seen least
            least = min(self._sets, key=lambda name: self._sets[name][0])
            del self._sets[least]
            self._rises.pop(least, None)

    def too_little_flow(self, loops: frozenset[str]) -> bool:
        """Return True if ignitions with these valves open were mostly cut out."""
        attempts, cut_outs = self._sets.get(_key(loops), [0.0, 0.0])
        return attempts >= MINIMUM_ATTEMPTS and cut_outs / attempts >= CUT_OUT_SHARE

    # ----------------------------------------------------------------- waiting

    @property
    def water_limited(self) -> bool:
        """Return True while some set of open valves cuts ignitions out for too little water."""
        return any(cut_outs >= CUT_OUT_EVIDENCE for _, cut_outs in self._sets.values())

    def ignition_rise(self, loops: frozenset[str]) -> float | None:
        """Return how far the water rose at the ignitions with these valves open."""
        return self._rises.get(_key(loops))

    def wait(
        self,
        now: float,
        *,
        flame: bool,
        loops: frozenset[str],
        water: float | None = None,
        setpoint: float | None = None,
    ) -> bool:
        """Return True while an on-phase holds its ignition for a valve to open or water to cool.

        A set that cut ignitions out is judged by its rise once that is known: the ignition goes
        ahead as soon as the water plus the rise stays within the headroom above the setpoint,
        and waits while it would not, also when the set's share of cut-outs is still small.
        """
        if flame or self._released or self.maximum_wait_seconds <= 0:
            return False

        attempts, cut_outs = self._sets.get(_key(loops), [0.0, 0.0])
        rise = self._rises.get(_key(loops))
        judged_by_rise = False
        if cut_outs >= CUT_OUT_EVIDENCE and rise is not None and setpoint is not None:
            judged_by_rise = True
            hold = water is None or water + rise > setpoint + IGNITION_HEADROOM_K
            reason = "cooled"
        else:
            hold = attempts >= MINIMUM_ATTEMPTS and cut_outs / attempts >= CUT_OUT_SHARE
            reason = "loop"

        if not hold:
            if self._waiting_since is not None:
                self._release(now, reason)
            return False
        if self._waiting_since is None:
            self._waiting_since = now
            self.release_reason = None
            self.waits += 1
        if self._waited + now - self._waiting_since >= self.maximum_wait_seconds:
            key = _key(loops)
            probed = self._probes.get(key)
            if judged_by_rise and probed is not None and now - probed < PROBE_SECONDS:
                # The water will not cool far enough: lighting would only cut out again
                self.holding_on = True
                return True
            if judged_by_rise:
                self._probes[key] = now
            self._release(now, "limit")
            return False
        return True

    def _release(self, now: float, reason: str) -> None:
        self.holding_on = False
        self._released = True
        self.release_reason = reason
        self._stop_waiting(now)

    def _stop_waiting(self, now: float) -> None:
        if self._waiting_since is not None:
            self._waited += now - self._waiting_since
            self._waiting_since = None

    # ----------------------------------------------------------------- storage

    @property
    def attributes(self) -> dict[str, Any]:
        return {
            "flow_guard_sets": {
                key or "-": [round(attempts, 2), round(cut_outs, 2)]
                for key, (attempts, cut_outs) in self._sets.items()
            },
            "flow_guard_waits": self.waits,
            "flow_guard_ignition_rise": {
                key or "-": round(rise, 1) for key, rise in self._rises.items()
            },
        }

    def restore(self, sets: object, rises: object = None) -> None:
        if isinstance(rises, dict):
            for key, value in rises.items():
                if isinstance(key, str) and isinstance(value, int | float):
                    self._rises["" if key == "-" else key] = float(value)
        if not isinstance(sets, dict):
            return
        for key, value in sets.items():
            if (
                isinstance(key, str)
                and isinstance(value, list | tuple)
                and len(value) == 2  # noqa: PLR2004
                and all(isinstance(number, int | float) for number in value)
            ):
                self._sets["" if key == "-" else key] = [float(value[0]), float(value[1])]

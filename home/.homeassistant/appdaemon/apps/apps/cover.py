from __future__ import annotations
import datetime
import expression
import hass
from expression import ExpressionResult
from hass_common import EntityValue
from typing import Any, final, TYPE_CHECKING, cast

if TYPE_CHECKING:
    import locker


class CoverController(hass.Hass):
    @final
    class Mode:
        AUTO = 0
        MANUAL = 1
        STABLE = 2

    target: str = ""
    mutex: locker.Mutex = cast("locker.Mutex", cast(Any, None))
    expression: expression.ExpressionEvaluator = cast(
        "expression.ExpressionEvaluator", cast(Any, None)
    )
    value: ExpressionResult = None
    is_available: bool = False
    expected_value: ExpressionResult = None
    timer: str | None = None
    delay: datetime.timedelta | None = None
    reset_delay: datetime.timedelta = datetime.timedelta(seconds=5)
    reset_timer: str | None = None
    reset_generation: int = 0
    reset_stopped_short: bool = False
    force_reset_count: int = 0
    mode_switch: str | None = None
    mode: int = 0
    arrived_at_target: bool | None = None
    target_position: float | int | None = None

    def initialize(self) -> None:
        self.target = self.args["target"]
        import locker
        locker_app = self.get_app("locker")
        assert isinstance(locker_app, locker.Locker)
        self.mutex = locker_app.get_mutex("CoverController")

        self.expression = expression.ExpressionEvaluator(
            self, self.args["expr"], self.on_expression_change
        )
        self.value = self.expression.get()

        with self.mutex.lock("initialize"):
            self.is_available = False
            self.expected_value = None
            self.timer = None
            self.reset_timer = None
            self.force_reset_count = 0

            delay = self.args.get("delay")
            self.delay = (
                datetime.timedelta(**delay) if delay is not None else None
            )

            reset_delay = self.args.get("reset_delay", {"seconds": 5})
            self.reset_delay = datetime.timedelta(**reset_delay)

            self.mode_switch = self.args.get("mode_switch")

            state = self.get_state(self.target)
            self.is_available = state is not None and state != "unavailable"
            self.listen_state(
                self.on_state_change,
                entity_id=self.target,
                attribute="all",
            )
            self._reset_target()

            if self.mode_switch is not None:
                self.listen_state(
                    self.on_mode_change, entity_id=self.mode_switch
                )
                mode: EntityValue = self.get_state(self.mode_switch)
                if mode == "stable":
                    self._set_mode(self.Mode.AUTO)
                else:
                    assert isinstance(mode, (str, type(None)))
                    self._set_mode_from_str(mode)
            else:
                self.mode = self.Mode.AUTO

            if (
                self.is_available
                and self.mode == self.Mode.AUTO
                and self.value is not None
            ):
                self._set_value(self.value)
            else:
                self.expected_value = self.value

    def terminate(self) -> None:
        self.expression.cleanup()

    def _set_mode(self, state: int) -> None:
        self.mode = state

        if self.mode_switch is None:
            return

        if state == self.Mode.AUTO:
            self.select_option(self.mode_switch, "auto")
        elif state == self.Mode.MANUAL:
            self.select_option(self.mode_switch, "manual")
        elif state == self.Mode.STABLE:
            self.select_option(self.mode_switch, "stable")
        else:
            self.error(f"Invalid state: {state}")
            self.mode = self.Mode.AUTO

    def _set_mode_from_str(self, mode: str | None) -> None:
        if mode == "auto":
            self.mode = self.Mode.AUTO
        elif mode == "manual":
            self.mode = self.Mode.MANUAL
        elif mode == "stable":
            self.mode = self.Mode.STABLE
        else:
            self.log(f"Invalid mode: {mode}")
            self._set_mode(self.Mode.STABLE)

    def _execute(self, service: str, **kwargs: Any) -> None:
        kwargs["entity_id"] = self.target
        self.call_service(service, **kwargs)

    def _reset_value(self) -> None:
        self._cancel_reset_timer_superseded()
        self._set_value(self.expected_value)

    def _schedule_reset(self, *, stopped_short: bool = False) -> None:
        self._cancel_reset_timer()
        self.reset_stopped_short = stopped_short
        self.reset_generation += 1
        self.log(f"Deferring reset by {self.reset_delay}")
        self.reset_timer = self.run_in(
            self._reset_timer, self.reset_delay.total_seconds(),
            generation=self.reset_generation,
        )

    def _cancel_reset_timer(self) -> None:
        if self.reset_timer is not None:
            self.cancel_timer(self.reset_timer)
            self.reset_timer = None
            self.reset_stopped_short = False

    def _cancel_reset_timer_superseded(self) -> None:
        """Cancel a pending reset because a command supersedes it."""
        if self.reset_timer is not None:
            self.log("Cancelling pending reset as superseded")
            self._cancel_reset_timer()

    def _reset_timer(self, kwargs: dict[str, Any]) -> None:
        with self.mutex.lock("reset_timer"):
            if self.reset_timer is None or kwargs["generation"] != self.reset_generation:
                return
            stopped_short = self.reset_stopped_short
            self.reset_timer = None
            self.reset_stopped_short = False
            if not self.is_available:
                self.log("Reset timer fired, not available")
                return
            if self.mode != self.Mode.AUTO:
                self.log("Reset timer fired, not in auto mode")
                return
            self.log("Reset timer fired")
            if stopped_short:
                state = self.get_state(self.target, attribute="all")
                if isinstance(state, dict):
                    self._check_state(state, retry_due=True)
            else:
                self._reset_value()

    def _set_value_inner(self, value: ExpressionResult) -> None:
        self.log(f"Execute command: {value}")
        self.arrived_at_target = None
        if type(value) is float or type(value) is int:
            if value >= 0 and value <= 100:
                self._execute("cover/set_cover_position", position=int(value))
                self.target_position = value
                return
        elif type(value) is str:
            lower = value.lower()
            if lower == "open":
                self._execute("cover/open_cover")
                self.target_position = 100
                return
            if lower == "closed":
                self._execute("cover/close_cover")
                self.target_position = 0
                return

        self.log(f"Invalid value: {value}")

    def _set_value(self, value: ExpressionResult) -> None:
        self.log(f"Changing to {value}")

        if self.expected_value != value and self.mode == self.Mode.STABLE:
            self.log("Setting mode back to auto")
            self._set_mode(self.Mode.AUTO)

        self.expected_value = value

        if not self.is_available:
            self.log("Not available")
            return

        if self.mode != self.Mode.AUTO:
            self.log("Not in auto mode")
            return

        self._cancel_reset_timer_superseded()
        self._set_value_inner(value)
        self._force_check_state()

    def _force_check_state(self) -> None:
        state = self.get_state(self.target, attribute="all")
        assert isinstance(state, dict)
        self._check_state(state)

    def _force_reset(self) -> None:
        self.force_reset_count += 1
        if self.force_reset_count < 3:
            self._reset_value()
            return
        self.error(
            "Cover keeps stopping short of the target "
            + f"({self.force_reset_count} attempts), giving up."
        )
        self.force_reset_count = 0
        self._set_mode(self.Mode.STABLE)

    def on_expression_change(self, value: ExpressionResult) -> None:
        with self.mutex.lock("on_expression_change"):
            if self.value == value:
                self.log(f"Value unchanged: {value}")
                return

            self.log(f"Value changed: {self.value} -> {value}")
            self.value = value
            self.force_reset_count = 0

            if self.delay is None:
                self._set_value(value)
                return

            if self.timer is not None:
                self.log("Reset timer")
                self.cancel_timer(self.timer)
                self.timer = None

            self.timer = self.run_in(
                self.on_delay, self.delay.total_seconds(), value=value
            )

    def on_delay(self, kwargs: dict[str, Any]) -> None:
        with self.mutex.lock("on_expression_change"):
            self.log("Time is up")
            self.timer = None
            self._set_value(kwargs["value"])

    def on_state_change(
        self,
        entity: str,
        attribute: str | None,
        old: dict[str, Any] | None,
        new: dict[str, Any] | None,
        **kwargs: Any,
    ) -> None:
        def _get_state(state: dict[str, Any] | None) -> str | None:
            return state.get("state") if state is not None else None

        with self.mutex.lock("on_state_change"):
            if old is None or new is None or old["state"] != new["state"]:
                self.log(
                    f"State changed: {_get_state(old)} -> {_get_state(new)}"
                )
            if new is not None:
                self._check_state(new)

    def _check_state(self, states: dict[str, Any], *, retry_due: bool = False) -> None:
        # self.log(f'--> {states}')
        state = states["state"]
        was_available = self.is_available
        is_available = state is not None and state != "unavailable"
        self.is_available = is_available

        if not was_available and is_available:
            self.log("Became available")
            self._schedule_reset()
        elif was_available and not is_available:
            self.log("Became unavailable")
            self._cancel_reset_timer()
        elif (
            state == "unknown"
            and self.mode == self.Mode.AUTO
            and self.expected_value is not None
        ):
            self.log("State unknown, need to reset.")
            self._schedule_reset()
            return
        elif self.reset_timer is not None and not self.reset_stopped_short:
            self._schedule_reset()

        if not self.is_available or self.mode != self.Mode.AUTO:
            self._reset_target()
            return

        is_moving = state == "opening" or state == "closing"
        if self.reset_stopped_short and is_moving:
            if self.get_state(self.target) in ("opening", "closing"):
                self._cancel_reset_timer()

        current_position = states["attributes"].get("current_position")
        if current_position is None:
            self.log("Cannot determine current position")
            return

        if self.target_position is not None:
            position = int(current_position)
            # None or False
            if (
                not self.arrived_at_target
                and not is_moving
                and position == self.target_position
            ):
                self.log("Arrived at target")
                self.arrived_at_target = True
                self.force_reset_count = 0
                if self.reset_stopped_short:
                    self._cancel_reset_timer()
                self._set_mode(self.Mode.STABLE)
            elif self.arrived_at_target is None and is_moving:
                self.log("Started moving")
                self.arrived_at_target = False
            elif self.arrived_at_target is False and not is_moving:
                if retry_due:
                    self.log(f"Still stopped at {position}, force resetting")
                    self._force_reset()
                elif self.reset_timer is None:
                    self.log(f"Stopped at {position}, scheduling retry")
                    self._schedule_reset(stopped_short=True)
        else:
            self.log("Position not yet set")

    def on_mode_change(
        self,
        entity: str,
        attribute: str | None,
        old: str | None,
        new: str | None,
        **kwargs: Any,
    ) -> None:
        with self.mutex.lock("on_mode_change"):
            if old != new:
                self.log(f"New mode: {old} -> {new}")
                self._set_mode_from_str(new)
                if self.mode == self.Mode.AUTO:
                    self.log("Back to auto, resetting value.")
                    self._reset_value()
                else:
                    if self.reset_stopped_short:
                        self._cancel_reset_timer()
                    self._reset_target()

    def _reset_target(self) -> None:
        self.target_position = None
        self.arrived_at_target = None

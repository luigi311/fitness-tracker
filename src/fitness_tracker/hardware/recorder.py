"""BLE recorder orchestration."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from bleak import BleakScanner
from bleak.exc import BleakError
from bleaksport import (
    CyclingMux,
    DeviceInfo,
    HeartRateMux,
    HeartRateSample,
    MachineType,
    RunningMux,
    RunningSample,
    TrainerMux,
    TrainerSample,
)
from bleaksport.models import CyclingSample
from loguru import logger

from fitness_tracker.core.environment import Environment
from fitness_tracker.core.sensor_status import SensorKind
from fitness_tracker.core.sports import SportTypesEnum
from fitness_tracker.hardware.gps_metrics import GPS_FIX_TIMEOUT_S, GpsMetricProcessor
from fitness_tracker.hardware.location import (
    LocationFilter,
    LocationFix,
    LocationPolicy,
    LocationSource,
    LocationState,
    LocationStateCallback,
    PortalAccuracy,
    location_policy_for_environment,
    max_speed_mps_for_sport,
    relative_timestamp_ms,
)
from fitness_tracker.hardware.location_portal import PortalLocationSource
from fitness_tracker.hardware.processor import SampleProcessor
from fitness_tracker.hardware.trainer import TrainerController

if TYPE_CHECKING:
    from collections.abc import Callable
    from concurrent.futures import Future

    from bleak.backends.device import BLEDevice

    from fitness_tracker.core.sensor_profile import SensorProfile
    from fitness_tracker.hardware.store import RecordingStore


class RecorderSensorKind(StrEnum):
    """Sensor roles that can be matched during the initial BLE scan."""

    HEART_RATE = "HR"
    SPEED = "speed"
    CADENCE = "cadence"
    POWER = "power"
    TRAINER = "trainer"


class FinalizationStatus(StrEnum):
    """Outcome of attempting to claim an activity for finalization."""

    STARTED = "started"
    ALREADY_RUNNING = "already-running"
    NOT_RECORDING = "not-recording"
    NO_ACTIVITY = "no-activity"


@dataclass(frozen=True)
class FinalizationClaim:
    """Result of a finalization claim, including its activity when available."""

    status: FinalizationStatus
    activity_id: int | None = None


@dataclass
class _ConfiguredSensor:
    name: str | None
    address: str | None
    device: BLEDevice | None = None

    @property
    def configured(self) -> bool:
        return bool(self.name or self.address)

    def matches(self, device: BLEDevice) -> bool:
        return bool(
            (self.address and device.address == self.address)
            or (self.name and device.name == self.name),
        )


_LOCATION_STOP_WAIT_TIMEOUT_S = 2.0
_RECORDER_SENSOR_KINDS = tuple(RecorderSensorKind)


def _dispatch_direct(callback: Callable[..., object], *args: object) -> object:
    return callback(*args)


def _forget_sample_sources[T: RunningSample | CyclingSample](
    sample: T,
    addresses: set[str],
) -> T:
    """Drop retained metrics only for the specified devices."""
    stale = {
        field: None for field, source in sample.source_addresses.items() if source in addresses
    }
    if not stale:
        return sample
    return sample.model_copy(
        update={
            **stale,
            "source_addresses": {
                field: source
                for field, source in sample.source_addresses.items()
                if field not in stale
            },
        },
    )


class _DisabledLocationSource:
    """No-op source used by test-mode recorders without an injected fake."""

    async def start(
        self,
        policy: LocationPolicy,
        on_fix: Callable[[LocationFix], None],
        on_state: LocationStateCallback,
    ) -> None:
        del policy, on_fix
        on_state(LocationState.DISABLED, "location source disabled in test mode")

    async def stop(self) -> None:
        """Release no resources."""


class Recorder:
    """Discover BLE sensors, normalize samples, and persist recording data."""

    def __init__(
        self,
        profile: SensorProfile,
        weight_kg: float | None,
        sport_type: SportTypesEnum,
        database: RecordingStore,
        on_error: Callable[[str], None],
        *,
        on_sample_update: Callable[
            [CyclingSample | HeartRateSample | RunningSample | TrainerSample],
            None,
        ]
        | None = None,
        on_movement_disconnect: Callable[[str], None] | None = None,
        test_mode: bool = False,
        dispatch: Callable[..., object] | None = None,
        location_source: LocationSource | None = None,
        on_location_state: LocationStateCallback | None = None,
        record_outdoor_routes: bool = True,
        record_indoor_anchor: bool = False,
        indoor_accuracy: PortalAccuracy = PortalAccuracy.NEIGHBORHOOD,
    ) -> None:
        """Configure sensor roles, location policy, callbacks, and session state."""
        logger.debug(f"Initializing Recorder with sport_type {sport_type}")
        logger.debug(f"HR sensor: name={profile.hr_name}, address={profile.hr_address}")
        logger.debug(f"Speed sensor: name={profile.speed_name}, address={profile.speed_address}")
        logger.debug(
            f"Cadence sensor: name={profile.cadence_name}, address={profile.cadence_address}",
        )
        logger.debug(f"Power sensor: name={profile.power_name}, address={profile.power_address}")
        logger.debug(
            f"Trainer sensor: name={profile.trainer_name}, address={profile.trainer_address}, "
            f"machine_type={profile.trainer_machine_type}",
        )

        self._ble_lock = asyncio.Lock()  # Lock for BLE operations
        self._thread: threading.Thread | None = None
        self._stop_requested = threading.Event()

        # Disable write when in test mode
        self.test_mode = bool(test_mode)

        self.weight_kg = weight_kg
        self.sport_type = sport_type
        self.profile = profile
        self.on_sample = on_sample_update
        self.on_error = on_error
        self._dispatch = dispatch or _dispatch_direct
        self.store = database
        self.loop = asyncio.new_event_loop()
        self._stop_event = asyncio.Event()
        self._recording = False
        self._recording_lock = threading.Lock()
        self._persistence_lock = threading.Lock()
        self._recording_generation = 0
        self._finalizing_activity_id: int | None = None
        self._finalization_in_progress = False
        self._finalization_done = threading.Event()
        self._finalization_done.set()
        self._shutdown_finalized_activity_id: int | None = None
        self._last_finalized_activity_id: int | None = None
        self._finalization_reconciled = False
        self.activity_id: int | None = None

        self._configure_location_source(
            location_source=location_source,
            on_location_state=on_location_state,
            record_outdoor_routes=record_outdoor_routes,
            record_indoor_anchor=record_indoor_anchor,
            indoor_accuracy=indoor_accuracy,
        )

        self._configured_sensors = {
            RecorderSensorKind.HEART_RATE: _ConfiguredSensor(
                name=profile.hr_name,
                address=profile.hr_address,
            ),
            RecorderSensorKind.SPEED: _ConfiguredSensor(
                name=profile.speed_name if profile.speed_source == "ble" else None,
                address=profile.speed_address if profile.speed_source == "ble" else None,
            ),
            RecorderSensorKind.CADENCE: _ConfiguredSensor(
                name=profile.cadence_name,
                address=profile.cadence_address,
            ),
            RecorderSensorKind.POWER: _ConfiguredSensor(
                name=profile.power_name,
                address=profile.power_address,
            ),
            RecorderSensorKind.TRAINER: _ConfiguredSensor(
                name=profile.trainer_name,
                address=profile.trainer_address,
            ),
        }

        self.trainer = TrainerController(
            sport_type=sport_type,
            trainer_supplied_hr=profile.trainer_supplied_hr,
            loop=self.loop,
            on_error=self._on_ble_error,
            test_mode=self.test_mode,
        )

        # Sample normalization is stateful for one recording session.
        self._sample_processor = SampleProcessor(weight_kg=weight_kg)

        # Connection status
        self._configure_device_info(on_movement_disconnect)
        self.hr_connected = False
        self._sensor_speed_connected = False
        self._sensor_cadence_connected = False
        self._sensor_power_connected = False
        self._sensor_distance_connected = False
        self._trainer_link_connected = False
        self.speed_connected = False
        self.cadence_connected = False
        self.power_connected = False
        self.distance_connected = False

        # BLE muxes (only created if corresponding sensors are configured)
        self._speed_mux: RunningMux | CyclingMux | None = None
        self._hr_mux: HeartRateMux | None = None

        # BLE Discover devices
        self.devices: list[BLEDevice] = []

    def _configure_device_info(self, on_movement_disconnect: Callable[[str], None] | None) -> None:
        self._link_roles: dict[str, dict[str, bool]] = {}
        self._disconnected_movement: set[str] = set()
        self._device_info_lock = threading.Lock()
        self._device_info: dict[str, DeviceInfo] = {}
        self._hr_link_address: str | None = None
        self._on_movement_disconnect = on_movement_disconnect

    def _configure_location_source(
        self,
        *,
        location_source: LocationSource | None,
        on_location_state: LocationStateCallback | None,
        record_outdoor_routes: bool,
        record_indoor_anchor: bool,
        indoor_accuracy: PortalAccuracy,
    ) -> None:
        """Initialize location policy, source, and lifecycle state."""
        self._gps_metrics: GpsMetricProcessor | None = None
        self._gps_speed_connected = False
        self._gps_distance_connected = False
        self._gps_timeout_handle: asyncio.TimerHandle | None = None
        self._persist_locations = False
        self.on_location_state = on_location_state
        self.record_outdoor_routes = bool(record_outdoor_routes)
        self.record_indoor_anchor = bool(record_indoor_anchor)
        self.indoor_accuracy = PortalAccuracy(indoor_accuracy)
        self._location_source_disabled = location_source is None and self.test_mode
        self.location_source: LocationSource = (
            _DisabledLocationSource()
            if self._location_source_disabled
            else location_source or PortalLocationSource()
        )
        self.location_state = LocationState.DISABLED
        self.location_state_detail: str | None = None
        self.location_policy: LocationPolicy | None = None
        self._recording_origin_ns: int | None = None
        self._location_filter: LocationFilter | None = None
        self._location_points_accepted = 0
        self._location_operation = 0
        self._location_lifecycle_id = 0
        self._location_async_lock: asyncio.Lock | None = None
        self._location_start_task: asyncio.Task[None] | None = None
        self._location_timeout_handle: asyncio.TimerHandle | None = None
        self._location_source_pending = False
        self._location_stop_scheduled_for: int | None = None
        self._location_stop_future: Future[None] | None = None

    def start(self) -> None:
        """Start the background BLE worker when it is not already running."""
        if self._thread and self._thread.is_alive():
            return
        if self.loop.is_closed():
            msg = "Cannot restart Recorder after its event loop has closed"
            raise RuntimeError(msg)

        self._stop_requested.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def shutdown(self, timeout: float = 15.0) -> bool:
        """Stop recording, shut down BLE resources, and wait for the worker."""
        logger.debug("Recorder.shutdown called")

        # Stop recording on shutdown
        with self._recording_lock:
            self._shutdown_finalized_activity_id = None
        deadline = time.monotonic() + timeout
        claim = self.begin_finalization()
        finalized_activity_id: int | None = None
        if claim.status is FinalizationStatus.STARTED and claim.activity_id is not None:
            finalized_activity_id = self.finish_finalization(claim.activity_id)
        elif claim.status is FinalizationStatus.ALREADY_RUNNING:
            self._finalization_done.wait(timeout=max(0.0, deadline - time.monotonic()))
            with self._recording_lock:
                if self._finalizing_activity_id is None:
                    finalized_activity_id = claim.activity_id
        elif claim.status is FinalizationStatus.NOT_RECORDING:
            with self._recording_lock:
                finalized_activity_id = self._last_finalized_activity_id
        with self._recording_lock:
            self._shutdown_finalized_activity_id = finalized_activity_id
        location_shutdown_ok = self._wait_for_location_stop(deadline)
        self._stop_requested.set()
        self.trainer.shutdown()

        if self.loop.is_running():
            self.loop.call_soon_threadsafe(self._stop_event.set)
        elif self._thread is None:
            # Test-mode recorders never start their worker thread, so their
            # otherwise-unused loop belongs to this thread and can close here.
            if not self.loop.is_closed():
                self.loop.close()
            return location_shutdown_ok

        if self._thread:
            self._thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if self._thread.is_alive():
                logger.error(f"Recorder worker did not stop within {timeout:.1f}s")
                return False

        return location_shutdown_ok

    def take_shutdown_finalized_activity_id(self) -> int | None:
        """Consume the activity finalized by the most recent shutdown call."""
        with self._recording_lock:
            activity_id = self._shutdown_finalized_activity_id
            self._shutdown_finalized_activity_id = None
            return activity_id

    def start_recording(self, environment: Environment) -> None:
        """Begin a new recording generation and reset processor state."""
        environment = Environment(environment)
        policy = location_policy_for_environment(
            environment,
            record_outdoor_routes=self.record_outdoor_routes,
            record_indoor_anchor=self.record_indoor_anchor,
            indoor_accuracy=self.indoor_accuracy,
        )
        persist_locations = policy is not None
        use_gps = self.profile.speed_source == "gps" and environment is Environment.OUTDOOR
        if use_gps:
            policy = LocationPolicy(
                accuracy=PortalAccuracy.EXACT,
                time_threshold_s=1,
                distance_threshold_m=0,
            )
        with self._recording_lock:
            if self._recording:
                return
            if self._finalizing_activity_id is not None:
                message = "Cannot start recording while activity finalization is pending"
                raise RuntimeError(message)
            self.activity_id = None
            # Only create an activity when not in test mode
            if not self.test_mode:
                self.activity_id = self.store.start_activity(
                    sport_type=self.sport_type,
                    environment=environment,
                )
            else:
                self.activity_id = None
            self._recording = True
            self._recording_generation += 1
            self._sample_processor.reset()
            self._clear_gps_signal_locked()
            self._gps_metrics = (
                GpsMetricProcessor(max_speed_mps_for_sport(self.sport_type)) if use_gps else None
            )
            self._refresh_metric_connection_state()
            self._persist_locations = persist_locations
            self._recording_origin_ns = time.monotonic_ns()
            self._cancel_location_timeout_locked()
            self._location_points_accepted = 0
            self._location_operation += 1
            self._location_lifecycle_id += 1
            self.location_policy = policy
            self._location_filter = (
                LocationFilter(
                    policy,
                    max_speed_mps=max_speed_mps_for_sport(self.sport_type),
                )
                if policy is not None
                else None
            )
            location_operation = self._location_operation
            location_lifecycle_id = self._location_lifecycle_id
            if policy is not None and not self._location_source_disabled:
                self._location_source_pending = True
                self._location_stop_scheduled_for = None
                self._set_location_state_locked(LocationState.STARTING, None)
            else:
                self._location_source_pending = False
                self._set_location_state_locked(LocationState.DISABLED, None)
            generation = self._recording_generation
        self._schedule_reset_distance()
        self._dispatch_location_state_if_changed()
        if policy is not None and not self._location_source_disabled:
            self._schedule_location_start(
                policy,
                generation,
                location_operation,
                location_lifecycle_id,
            )

    def begin_finalization(self) -> FinalizationClaim:
        """Claim the active activity for finalization without doing storage work."""
        stop_location = False
        with self._recording_lock:
            if not self._recording and self._finalizing_activity_id is None:
                self.activity_id = None
                return FinalizationClaim(FinalizationStatus.NOT_RECORDING)
            if self._finalizing_activity_id is None:
                self._recording = False
                self._recording_generation += 1
                self._location_operation += 1
                self._cancel_location_timeout_locked()
                self._recording_origin_ns = None
                self._location_filter = None
                self.location_policy = None
                self._clear_gps_signal_locked()
                self._gps_metrics = None
                self._refresh_metric_connection_state()
                stop_location = True
                self._finalizing_activity_id = self.activity_id

            activity_id = self._finalizing_activity_id
            if activity_id is None:
                self.activity_id = None
                claim = FinalizationClaim(FinalizationStatus.NO_ACTIVITY)
            elif self._finalization_in_progress:
                claim = FinalizationClaim(FinalizationStatus.ALREADY_RUNNING, activity_id)
            else:
                self._finalization_in_progress = True
                self._finalization_done.clear()
                claim = FinalizationClaim(FinalizationStatus.STARTED, activity_id)
        if stop_location:
            self._schedule_location_stop()
        return claim

    def finish_finalization(self, activity_id: int) -> int | None:
        """Run storage finalization and clear state when it succeeds."""
        succeeded = False
        try:
            with self._persistence_lock:
                self.store.finalize_activity(activity_id)
            succeeded = True
        except Exception:
            logger.exception("Failed to finalize activity {}", activity_id)

        with self._recording_lock:
            self._finalization_in_progress = False
            if succeeded and self._finalizing_activity_id == activity_id:
                self._last_finalized_activity_id = activity_id
                self._finalization_reconciled = False
                self._finalizing_activity_id = None
                self.activity_id = None
            self._finalization_done.set()

        return activity_id if succeeded else None

    def claim_finalization_reconciliation(self, activity_id: int) -> bool:
        """Claim the one history update belonging to a finalized activity."""
        with self._recording_lock:
            if self._last_finalized_activity_id != activity_id or self._finalization_reconciled:
                return False
            self._finalization_reconciled = True
            return True

    def abort_finalization(self, activity_id: int) -> None:
        """Release a finalization claim when its background job was not submitted."""
        with self._recording_lock:
            if self._finalizing_activity_id == activity_id and self._finalization_in_progress:
                self._finalization_in_progress = False
                self._finalization_done.set()

    def stop_recording(self) -> int | None:
        """Finalize the active activity synchronously, retaining failed work for retry."""
        claim = self.begin_finalization()
        if claim.status is not FinalizationStatus.STARTED or claim.activity_id is None:
            return None
        return self.finish_finalization(claim.activity_id)

    @property
    def finalization_pending(self) -> bool:
        """Return whether the last activity still needs finalization."""
        with self._recording_lock:
            return self._finalizing_activity_id is not None

    @property
    def finalization_in_progress(self) -> bool:
        """Return whether a finalization worker currently owns the activity."""
        with self._recording_lock:
            return self._finalization_in_progress

    def _persist_if_recording(
        self,
        generation: int,
        persist: Callable[[int], None],
    ) -> bool:
        """Persist only if the sample belongs to the current recording."""
        with self._recording_lock:
            if not (
                self._recording
                and generation == self._recording_generation
                and self.activity_id is not None
            ):
                return False

        with self._persistence_lock:
            with self._recording_lock:
                if not (
                    self._recording
                    and generation == self._recording_generation
                    and self.activity_id is not None
                ):
                    return False
                activity_id = self.activity_id
            persist(activity_id)
            return True

    def _set_location_state_locked(
        self,
        state: LocationState,
        detail: str | None,
    ) -> bool:
        """Set location state while the recorder lock is held."""
        if self.location_state is state and self.location_state_detail == detail:
            return False
        self.location_state = state
        self.location_state_detail = detail
        if state is not LocationState.TRACKING:
            self._clear_gps_signal_locked()
        return True

    def _clear_gps_signal_locked(self) -> None:
        """Drop GPS connectivity and stop joining positions across a signal gap."""
        if self._gps_timeout_handle is not None:
            self._gps_timeout_handle.cancel()
            self._gps_timeout_handle = None
        self._gps_speed_connected = False
        self._gps_distance_connected = False
        if self._gps_metrics is not None:
            self._gps_metrics.break_segment()
        self._refresh_metric_connection_state()

    def _expire_gps_signal(self, generation: int, operation: int) -> None:
        """Mark a selected GPS sensor unavailable when usable fixes stop arriving."""
        self._handle_location_state(
            generation,
            operation,
            LocationState.UNAVAILABLE,
            "No recent usable GPS fix",
        )

    def _dispatch_location_state_if_changed(self) -> None:
        """Dispatch the already-updated location state to the UI callback."""
        callback = self.on_location_state
        if callback is None:
            return
        with self._recording_lock:
            state = self.location_state
            detail = self.location_state_detail
        try:
            self._dispatch(callback, state, detail)
        except Exception:
            logger.exception("Location state dispatch failed")

    def _handle_location_state(
        self,
        generation: int,
        operation: int,
        state: LocationState,
        detail: str | None,
    ) -> None:
        """Apply a source state only while its recording generation is active."""
        with self._recording_lock:
            if (
                not self._recording
                or generation != self._recording_generation
                or operation != self._location_operation
            ):
                return
            changed = self._set_location_state_locked(state, detail)
        if changed:
            self._dispatch_location_state_if_changed()

    def _schedule_location_start(
        self,
        policy: LocationPolicy,
        generation: int,
        operation: int,
        lifecycle_id: int,
    ) -> None:
        """Start the location source on the recorder's event-loop thread."""
        if self.loop.is_closed():
            self._mark_location_start_unavailable(
                generation,
                operation,
                "recorder event loop is closed",
            )
            return

        try:
            self.loop.call_soon_threadsafe(
                self._create_location_start_task,
                policy,
                generation,
                operation,
                lifecycle_id,
            )
        except RuntimeError as error:
            self._mark_location_start_unavailable(generation, operation, str(error))

    def _mark_location_start_unavailable(
        self,
        generation: int,
        operation: int,
        detail: str,
    ) -> None:
        """Report a startup scheduling failure without stopping the recording."""
        with self._recording_lock:
            if (
                self._recording
                and generation == self._recording_generation
                and operation == self._location_operation
            ):
                self._location_source_pending = False
                changed = self._set_location_state_locked(LocationState.UNAVAILABLE, detail)
            else:
                changed = False
        if changed:
            self._dispatch_location_state_if_changed()

    def _create_location_start_task(
        self,
        policy: LocationPolicy,
        generation: int,
        operation: int,
        lifecycle_id: int,
    ) -> None:
        """Create a location startup task once the worker loop begins running."""
        with self._recording_lock:
            current = (
                self._recording
                and generation == self._recording_generation
                and operation == self._location_operation
                and lifecycle_id == self._location_lifecycle_id
            )
        if not current or self.loop.is_closed():
            return
        start_task = self.loop.create_task(
            self._start_location_source(
                policy,
                generation,
                operation,
                lifecycle_id,
            ),
        )
        self._location_start_task = start_task
        start_task.add_done_callback(self._clear_location_start_task)

    def _clear_location_start_task(self, task: asyncio.Task[None]) -> None:
        """Forget a completed location startup task."""
        if self._location_start_task is task:
            self._location_start_task = None

    def _cancel_location_timeout_locked(self) -> None:
        """Cancel the current acquisition timeout while holding the recorder lock."""
        timeout_handle = self._location_timeout_handle
        self._location_timeout_handle = None
        if timeout_handle is not None:
            timeout_handle.cancel()

    def _schedule_location_timeout(
        self,
        policy: LocationPolicy,
        generation: int,
        operation: int,
        lifecycle_id: int,
    ) -> None:
        """Bound one-shot anchor acquisition after portal startup completes."""
        timeout_s = policy.acquisition_timeout_s
        if timeout_s is None:
            return
        timeout_handle = self.loop.call_later(
            timeout_s,
            self._handle_location_timeout,
            generation,
            operation,
            lifecycle_id,
        )
        with self._recording_lock:
            if (
                self._recording
                and generation == self._recording_generation
                and operation == self._location_operation
                and lifecycle_id == self._location_lifecycle_id
                and self._location_filter is not None
            ):
                self._cancel_location_timeout_locked()
                self._location_timeout_handle = timeout_handle
            else:
                timeout_handle.cancel()

    def _handle_location_timeout(
        self,
        generation: int,
        operation: int,
        lifecycle_id: int,
    ) -> None:
        """Stop one-shot acquisition when no acceptable anchor arrives in time."""
        with self._recording_lock:
            if not (
                self._recording
                and generation == self._recording_generation
                and operation == self._location_operation
                and lifecycle_id == self._location_lifecycle_id
                and self._location_filter is not None
            ):
                return
            self._location_timeout_handle = None
            self._location_operation += 1
            self._location_filter = None
            changed = self._set_location_state_locked(
                LocationState.UNAVAILABLE,
                "Location acquisition timed out without an acceptable fix",
            )
        if changed:
            self._dispatch_location_state_if_changed()
        self._schedule_location_stop()

    async def _start_location_source(
        self,
        policy: LocationPolicy,
        generation: int,
        operation: int,
        lifecycle_id: int,
    ) -> None:
        """Start one generation's source while serializing source operations."""
        location_lock = self._location_lock_for_loop()
        async with location_lock:
            with self._recording_lock:
                if (
                    not self._recording
                    or generation != self._recording_generation
                    or operation != self._location_operation
                    or lifecycle_id != self._location_lifecycle_id
                ):
                    return

            try:
                await self.location_source.start(
                    policy,
                    lambda fix: self._handle_location_fix(generation, operation, fix),
                    lambda state, detail: self._handle_location_source_state(
                        generation,
                        operation,
                        state,
                        detail,
                        policy=policy,
                        lifecycle_id=lifecycle_id,
                    ),
                )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning("Location source startup failed: {}", error)
                self._handle_location_state(
                    generation,
                    operation,
                    LocationState.UNAVAILABLE,
                    str(error),
                )

    def _handle_location_source_state(
        self,
        generation: int,
        operation: int,
        state: LocationState,
        detail: str | None,
        *,
        policy: LocationPolicy,
        lifecycle_id: int,
    ) -> None:
        """Apply source states, reserving tracking for accepted fixes."""
        if state is LocationState.TRACKING:
            return
        self._handle_location_state(generation, operation, state, detail)
        if state is LocationState.ACQUIRING:
            self._schedule_location_timeout(policy, generation, operation, lifecycle_id)

    def _schedule_location_stop(self) -> None:
        """Stop the current source asynchronously and coalesce duplicate requests."""
        with self._recording_lock:
            if not self._location_source_pending:
                return
            lifecycle_id = self._location_lifecycle_id
            if self._location_stop_scheduled_for == lifecycle_id:
                return
            self._location_stop_scheduled_for = lifecycle_id

        if not self.loop.is_running():
            # The worker may be between its workflow and final cleanup. Keep
            # the source pending so _shutdown_loop can stop it on its own loop.
            return

        coroutine = self._stop_location_source(lifecycle_id)
        try:
            future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
        except Exception:
            coroutine.close()
            with self._recording_lock:
                if lifecycle_id == self._location_lifecycle_id:
                    self._location_source_pending = False
            return
        self._location_stop_future = future

    async def _stop_location_source(self, lifecycle_id: int) -> None:
        """Stop the source on the recorder loop without failing finalization."""
        start_task = self._location_start_task
        with self._recording_lock:
            stale = lifecycle_id != self._location_lifecycle_id
        if start_task is not None and not start_task.done() and not stale:
            start_task.cancel()

        location_lock = self._location_lock_for_loop()
        async with location_lock:
            try:
                await self.location_source.stop()
            except Exception:
                logger.exception("Location source shutdown failed")
            finally:
                with self._recording_lock:
                    if lifecycle_id == self._location_lifecycle_id:
                        self._cancel_location_timeout_locked()
                        self._location_source_pending = False
                        changed = self._set_location_state_locked(LocationState.STOPPED, None)
                    else:
                        changed = False
                if changed:
                    self._dispatch_location_state_if_changed()

    def _location_lock_for_loop(self) -> asyncio.Lock:
        """Return the async source-operation lock bound to the recorder loop."""
        if self._location_async_lock is None:
            self._location_async_lock = asyncio.Lock()
        return self._location_async_lock

    def _handle_location_fix(
        self,
        generation: int,
        operation: int,
        fix: LocationFix,
    ) -> None:
        """Filter and persist a fix only for the active recorder generation."""
        try:
            with self._recording_lock:
                if (
                    not self._recording
                    or generation != self._recording_generation
                    or operation != self._location_operation
                    or self._location_filter is None
                    or self._recording_origin_ns is None
                ):
                    return
                timestamp_ms = relative_timestamp_ms(self._recording_origin_ns)
                accepted = self._location_filter.accept(fix, timestamp_ms)
                if accepted is None:
                    logger.bind(data={"timestamp_ms": timestamp_ms}).trace(
                        "Rejected location fix by policy",
                    )
                    return
                self._cancel_location_timeout_locked()
                max_points = self._location_filter.policy.max_points
                gps_sample = self._gps_sample_locked(accepted, timestamp_ms, generation, operation)
                persist_locations = self._persist_locations

            if gps_sample is not None:
                self._dispatch_sample(gps_sample)
                self._persist_if_recording(
                    generation,
                    lambda activity_id: self._persist_gps_sample(activity_id, gps_sample),
                )

            persisted = not persist_locations or self._persist_location_fix(
                generation,
                timestamp_ms,
                accepted,
            )
            if not persisted and gps_sample is None and not self.test_mode:
                return

            with self._recording_lock:
                if (
                    not self._recording
                    or generation != self._recording_generation
                    or operation != self._location_operation
                ):
                    return
                self._location_points_accepted += 1
                one_shot = max_points == 1
                gps_ready = self._gps_metrics is None or gps_sample is not None

            if gps_ready:
                self._handle_location_state(generation, operation, LocationState.TRACKING, None)
            if one_shot:
                with self._recording_lock:
                    if (
                        self._recording
                        and generation == self._recording_generation
                        and operation == self._location_operation
                    ):
                        self._location_operation += 1
                        self._location_filter = None
                self._schedule_location_stop()
        except Exception as error:
            logger.exception("Location fix handling failed")
            self._handle_location_state(generation, operation, LocationState.ERROR, str(error))

    def _persist_location_fix(self, generation: int, timestamp_ms: int, fix: LocationFix) -> bool:
        """Store route coordinates without interrupting an active GPS metric stream."""
        try:
            persisted = self._persist_if_recording(
                generation,
                lambda activity_id: self.store.insert_location_point(
                    activity_id,
                    timestamp_ms,
                    fix,
                ),
            )
        except Exception:
            if self._gps_metrics is None:
                raise
            logger.exception("Route persistence failed; GPS metrics recording continues")
            return False
        if persisted:
            logger.bind(data={"timestamp_ms": timestamp_ms}).trace(
                "Persisted location fix",
            )
        return persisted

    def _gps_sample_locked(
        self,
        fix: LocationFix,
        timestamp_ms: int,
        generation: int,
        operation: int,
    ) -> RunningSample | CyclingSample | None:
        """Build a GPS-only sample on the recording clock while holding the lock."""
        if self._gps_metrics is None:
            return None
        metrics = self._gps_metrics.process(fix, timestamp_ms)
        if metrics is None:
            return None
        if metrics.speed_mps is not None:
            self._gps_speed_connected = True
        self._gps_distance_connected = True
        self._refresh_metric_connection_state()
        if self._gps_timeout_handle is not None:
            self._gps_timeout_handle.cancel()
        self._gps_timeout_handle = self.loop.call_later(
            GPS_FIX_TIMEOUT_S,
            self._expire_gps_signal,
            generation,
            operation,
        )
        sample_type = RunningSample if self.sport_type == SportTypesEnum.running else CyclingSample
        return sample_type(
            timestamp_ms=timestamp_ms,
            speed_mps=metrics.speed_mps,
            distance_m=metrics.distance_m,
            altitude_m=metrics.altitude_m,
        )

    def _persist_gps_sample(self, activity_id: int, sample: RunningSample | CyclingSample) -> None:
        """Store GPS metrics without applying BLE distance or incline normalization."""
        if isinstance(sample, RunningSample):
            self.store.insert_running_metrics(
                activity_id,
                sample,
                incline_percent=None,
                source="gps",
            )
        else:
            self.store.insert_cycling_metrics(
                activity_id,
                sample,
                incline_percent=None,
                source="gps",
            )

    def _wait_for_location_stop(self, deadline: float) -> bool:
        """Wait for a scheduled source stop without blocking its own event loop."""
        future = self._location_stop_future
        if future is None or future.done():
            return True
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is self.loop:
            logger.warning("Recorder shutdown called from its event-loop thread")
            return True
        try:
            timeout = min(
                _LOCATION_STOP_WAIT_TIMEOUT_S,
                max(0.0, deadline - time.monotonic()),
            )
            future.result(timeout=timeout)
        except TimeoutError:
            logger.error("Location source did not stop before recorder shutdown deadline")
            return False
        except Exception:
            logger.exception("Location source stop task failed")
        return True

    def _dispatch_sample(
        self,
        sample: CyclingSample | HeartRateSample | RunningSample | TrainerSample,
    ) -> None:
        """Dispatch a sample update without making persistence depend on it."""
        if self.on_sample is None:
            return
        try:
            self._dispatch(self.on_sample, sample)
        except Exception:
            logger.exception("Sample UI dispatch failed")

    @property
    def trainer_connected(self) -> bool:
        """Return whether the trainer transport is connected."""
        return self._trainer_link_connected

    @property
    def trainer_configured(self) -> bool:
        """Return whether this profile includes a configured trainer."""
        return self._configured_sensors[RecorderSensorKind.TRAINER].configured

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._workflow())
        except Exception as e:
            logger.exception(f"Recorder workflow failed: {e}")
        finally:
            try:
                self.loop.run_until_complete(self._shutdown_loop())
            finally:
                asyncio.set_event_loop(None)
                self.loop.close()

    async def _shutdown_loop(self) -> None:
        """Cancel tasks left outside the main workflow before closing the loop."""
        with self._recording_lock:
            lifecycle_id = self._location_lifecycle_id if self._location_source_pending else None
        if lifecycle_id is not None:
            await self._stop_location_source(lifecycle_id)

        current = asyncio.current_task()
        pending = [task for task in asyncio.all_tasks() if task is not current and not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await self.loop.shutdown_asyncgens()

    async def _wait_for_stop(self) -> None:
        """Wait for shutdown without relying only on a cross-thread loop wakeup."""
        while not self._stop_requested.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=0.5)
            except TimeoutError:
                pass
            else:
                return

    def _on_recording_clock[T: HeartRateSample | RunningSample | CyclingSample | TrainerSample](
        self,
        sample: T,
    ) -> T:
        """Use one monotonic recording origin for all sources while holding the lock."""
        if self._recording_origin_ns is None:
            return sample
        return sample.model_copy(
            update={"timestamp_ms": relative_timestamp_ms(self._recording_origin_ns)},
        )

    # --- HR handling ---
    def _handle_hr_sample(
        self,
        sample: HeartRateSample,
        *,
        expected_generation: int | None = None,
    ) -> None:
        """Handle a HeartRateSample from HeartRateMux."""
        if sample.heart_rate_bpm is None:
            return

        logger.bind(data=sample).trace("Handling heart rate sample")
        with self._recording_lock:
            generation = self._recording_generation
            if expected_generation is not None and expected_generation != generation:
                return
            cleaned_sample, normalized = self._sample_processor.clean_heart_rate(sample)
            cleaned_sample = self._on_recording_clock(cleaned_sample)
        self._dispatch_sample(cleaned_sample)

        logger.bind(data=cleaned_sample).trace("Processed heart rate sample")

        # Persist to the DB if recording
        self._persist_if_recording(
            generation,
            lambda activity_id: self.store.insert_heart_rate(
                activity_id,
                cleaned_sample.timestamp_ms,
                normalized.bpm,
                normalized.rr_interval_ms,
            ),
        )

    # --- Running handling ---
    def _handle_running_sample(self, sample: RunningSample) -> None:
        """Normalize, dispatch, and store BLE readings while preserving GPS ownership."""
        sample = self._drop_disconnected_readings(sample)
        logger.bind(data=sample).trace("Handling running sample")
        with self._recording_lock:
            generation = self._recording_generation
            cleaned_sample = self._sample_processor.process_running(
                sample,
                trainer_connected=self.trainer_connected,
            )
            cleaned_sample = self._on_recording_clock(cleaned_sample)
            if self._gps_metrics is not None:
                cleaned_sample = cleaned_sample.model_copy(
                    update={"speed_mps": None, "distance_m": None, "altitude_m": None},
                )

        self._dispatch_sample(cleaned_sample)

        logger.bind(data=cleaned_sample).trace("Processed running sample")

        # Persist to DB if recording
        self._persist_if_recording(
            generation,
            lambda activity_id: self.store.insert_running_metrics(
                activity_id,
                cleaned_sample,
                incline_percent=self.incline_percent,
            ),
        )

    def _handle_cycling_sample(self, sample: CyclingSample) -> None:
        """Normalize, dispatch, and store cycling readings without replacing GPS metrics."""
        sample = self._drop_disconnected_readings(sample)
        logger.bind(data=sample).trace("Handling cycling sample")
        with self._recording_lock:
            generation = self._recording_generation
            cleaned_sample = self._sample_processor.process_cycling(sample)
            cleaned_sample = self._on_recording_clock(cleaned_sample)
            if self._gps_metrics is not None:
                cleaned_sample = cleaned_sample.model_copy(
                    update={"speed_mps": None, "distance_m": None, "altitude_m": None},
                )

        self._dispatch_sample(cleaned_sample)

        logger.bind(data=cleaned_sample).trace("Processed cycling sample")

        # Persist to DB if recording
        self._persist_if_recording(
            generation,
            lambda activity_id: self.store.insert_cycling_metrics(
                activity_id,
                cleaned_sample,
                incline_percent=self.incline_percent,
            ),
        )

    def _handle_trainer_sample(self, sample: TrainerSample) -> None:
        """Process trainer measurements and embedded heart rate on the recording clock."""
        logger.bind(data=sample).trace("Handling trainer sample")
        with self._recording_lock:
            generation = self._recording_generation
            cleaned_sample = self._sample_processor.process_trainer(sample)
            cleaned_sample = self._on_recording_clock(cleaned_sample)
            self.trainer.handle_sample(sample)
            has_embedded_heart_rate = self.trainer.handle_embedded_heart_rate(
                sample.heart_rate_bpm,
            )

        if has_embedded_heart_rate:
            self.hr_connected = True
            self._handle_hr_sample(
                HeartRateSample(
                    timestamp_ms=sample.timestamp_ms,
                    heart_rate_bpm=sample.heart_rate_bpm,
                ),
                expected_generation=generation,
            )

        # Update UI
        self._dispatch_sample(cleaned_sample)

        logger.bind(data=cleaned_sample).trace("Processed trainer sample")

        # Persist to DB if recording
        def persist_trainer_sample(activity_id: int) -> None:
            if self.sport_type == SportTypesEnum.biking:
                self.store.insert_cycling_metrics(
                    activity_id,
                    cleaned_sample,
                    incline_percent=self.incline_percent,
                )
            elif self.sport_type == SportTypesEnum.running:
                self.store.insert_running_metrics(
                    activity_id,
                    cleaned_sample,
                    incline_percent=self.incline_percent,
                )
            else:
                logger.error(f"Unknown sport type {self.sport_type} for trainer sample insertion")

        self._persist_if_recording(generation, persist_trainer_sample)

    def _match_discovered_devices(self) -> None:
        """Attach discovered BLE devices to the matching configured roles."""
        for device in self.devices:
            for kind in _RECORDER_SENSOR_KINDS:
                sensor = self._configured_sensors[kind]
                if sensor.matches(device):
                    logger.debug(
                        f"Matched {kind.value} device from scan: {device.address} ({device.name})",
                    )
                    sensor.device = device

    def _start_matched_device_loops(self) -> list[asyncio.Task[None]]:
        """Start loops for sensors found during the initial scan."""
        tasks: list[asyncio.Task[None]] = []
        hr = self._configured_sensors[RecorderSensorKind.HEART_RATE]
        speed = self._configured_sensors[RecorderSensorKind.SPEED]
        cadence = self._configured_sensors[RecorderSensorKind.CADENCE]
        power = self._configured_sensors[RecorderSensorKind.POWER]
        trainer = self._configured_sensors[RecorderSensorKind.TRAINER]

        if hr.device:
            logger.debug(
                f"Starting HR loop with device {hr.device.address} ({hr.device.name})",
            )
            tasks.append(self.loop.create_task(self._hr_loop()))
        if speed.device or cadence.device or power.device:
            logger.debug(
                "Starting speed loop with devices: speed={} ({}), cadence={} ({}), power={} ({})",
                speed.device.address if speed.device else "none",
                speed.device.name if speed.device else "none",
                cadence.device.address if cadence.device else "none",
                cadence.device.name if cadence.device else "none",
                power.device.address if power.device else "none",
                power.device.name if power.device else "none",
            )
            tasks.append(self.loop.create_task(self._speed_loop()))
        if trainer.device:
            logger.debug(
                f"Starting trainer loop with device {trainer.device.address} "
                f"({trainer.device.name})",
            )
            tasks.append(self.loop.create_task(self._trainer_loop()))
        return tasks

    def _start_unmatched_device_loops(self) -> list[asyncio.Task[None]]:
        """Start loops for configured sensors absent from the initial scan."""
        tasks: list[asyncio.Task[None]] = []
        hr = self._configured_sensors[RecorderSensorKind.HEART_RATE]
        speed = self._configured_sensors[RecorderSensorKind.SPEED]
        cadence = self._configured_sensors[RecorderSensorKind.CADENCE]
        power = self._configured_sensors[RecorderSensorKind.POWER]
        trainer = self._configured_sensors[RecorderSensorKind.TRAINER]

        if hr.configured and not hr.device:
            logger.debug("Starting HR loop without matched device (will wait for connection)")
            tasks.append(self.loop.create_task(self._hr_loop()))
        if any(sensor.configured for sensor in (speed, cadence, power)) and not any(
            sensor.device for sensor in (speed, cadence, power)
        ):
            logger.debug("Starting speed loop without matched devices (will wait for connections)")
            tasks.append(self.loop.create_task(self._speed_loop()))
        if trainer.configured and not trainer.device:
            logger.debug("Starting trainer loop without matched device (will wait for connection)")
            tasks.append(self.loop.create_task(self._trainer_loop()))
        return tasks

    def _start_device_loops(self) -> list[asyncio.Task[None]]:
        """Start all sensor loops, including loops waiting for late connections."""
        return self._start_matched_device_loops() + self._start_unmatched_device_loops()

    async def _stop_device_loops(self, device_tasks: list[asyncio.Task[None]]) -> None:
        """Cancel sensor loops and allow each mux to clean up."""
        logger.debug(f"Stop event received, cancelling {len(device_tasks)} device tasks")
        for task in device_tasks:
            task.cancel()

        for task in device_tasks:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=10.0)
                logger.debug(f"Task {task.get_name()} finished cleanly")
            except TimeoutError:
                logger.warning(f"Task {task.get_name()} did not finish within 10s after cancel")
            except asyncio.CancelledError:
                logger.debug(f"Task {task.get_name()} cancelled")
            except Exception as error:
                logger.warning(f"Task {task.get_name()} raised on shutdown: {error}")

    async def _workflow(self) -> None:
        """Discover configured BLE sensors and run their loops until shutdown."""
        logger.debug("Starting Recorder workflow")
        # Bind the stop event to the Recorder's worker loop.
        self._stop_event = asyncio.Event()
        if self._stop_requested.is_set():
            self._stop_event.set()

        # Scan for BLE devices upfront, call bleaksport with found devices to speed up connection
        if any(sensor.configured for sensor in self._configured_sensors.values()):
            try:
                self.devices = await BleakScanner.discover(timeout=5.0)
            except BleakError as error:
                logger.warning(
                    "Bluetooth scan failed; continuing recorder without results: {}",
                    error,
                )
                self.devices = []

        logger.debug(f"BLE scan complete, found {len(self.devices)} devices")
        logger.bind(data=self.devices).trace("Discovered BLE devices")

        logger.debug("Matching configured devices to scan results")
        self._match_discovered_devices()

        if not any(sensor.device for sensor in self._configured_sensors.values()):
            logger.debug(
                "No configured devices found in BLE scan results,"
                " starting loops without matched devices and wait for connections",
            )
        else:
            logger.debug(
                "Device matching complete, starting loops for found devices",
            )

        device_tasks = self._start_device_loops()

        if not device_tasks:
            logger.warning("No device loops started — check configuration and BLE availability")
            await self._wait_for_stop()
            return

        # Wait for explicit stop only — let each mux's internal loop handle reconnects
        await self._wait_for_stop()
        await self._stop_device_loops(device_tasks)

        logger.debug("Workflow exiting")

    async def _speed_loop(self) -> None:
        """Run the sport's movement mux and clear its link roles during cleanup."""
        speed = self._configured_sensors[RecorderSensorKind.SPEED]
        cadence = self._configured_sensors[RecorderSensorKind.CADENCE]
        power = self._configured_sensors[RecorderSensorKind.POWER]
        if self.sport_type == SportTypesEnum.running:
            mux = RunningMux(
                speed_addr=speed.device or speed.address,
                cadence_addr=cadence.device or cadence.address,
                power_addr=power.device or power.address,
                on_sample=self._handle_running_sample,
                on_status=self._on_ble_error,
                on_link=self._on_running_link,
                on_device_info=self._on_device_info,
                ble_lock=self._ble_lock,
            )
        elif self.sport_type == SportTypesEnum.biking:
            csc_addr = speed.device or cadence.device or speed.address or cadence.address
            mux = CyclingMux(
                csc_addr=csc_addr,
                cps_addr=power.device or power.address,
                on_sample=self._handle_cycling_sample,
                on_status=self._on_ble_error,
                on_link=self._on_running_link,  # same link handler for cycling mux
                on_device_info=self._on_device_info,
                ble_lock=self._ble_lock,
            )
        else:
            logger.error(f"Unknown sport type {self.sport_type} for speed loop")
            return
        self._speed_mux = mux
        try:
            await mux.start()
        finally:
            logger.debug("Cleaning up speed connections")
            try:
                await mux.stop()
            finally:
                self._speed_mux = None
                with self._device_info_lock:
                    self._link_roles.clear()
                self._sensor_speed_connected = False
                self._sensor_cadence_connected = False
                self._sensor_power_connected = False
                self._sensor_distance_connected = False
                self._refresh_metric_connection_state()

    def _on_running_link(
        self,
        addr: str,
        connected: bool,  # noqa: FBT001 - BLE link callback supplies positional state
        roles: dict[str, bool],
    ) -> None:
        """Aggregate movement and power availability across active BLE device roles."""
        notify_disconnect = False
        with self._device_info_lock:
            reconnecting = addr in self._disconnected_movement
            if connected:
                self._disconnected_movement.discard(addr)
                self._link_roles[addr] = dict(roles)
            else:
                notify_disconnect = self._link_roles.pop(addr, None) is not None
                self._disconnected_movement.add(addr)
                self._device_info.pop(addr, None)
        if not connected or reconnecting:
            self._forget_mux_source(addr)
        motion = any(
            active.get("rsc", False) or active.get("csc", False)
            for active in self._link_roles.values()
        )
        self._sensor_speed_connected = motion
        self._sensor_cadence_connected = motion
        self._sensor_distance_connected = motion
        self._sensor_power_connected = any(
            active.get("cps", False) for active in self._link_roles.values()
        )
        self._refresh_metric_connection_state()
        if notify_disconnect and self._on_movement_disconnect is not None:
            self._dispatch(self._on_movement_disconnect, addr)

    def _forget_mux_source(self, address: str) -> None:
        # The pinned mux carries measurements across connections. Purge this
        # device both when it drops and after any late frames during teardown.
        mux = self._speed_mux
        if isinstance(mux, RunningMux) and mux._last is not None:  # noqa: SIM114, SLF001
            mux._last = _forget_sample_sources(mux._last, {address})  # noqa: SLF001
        elif isinstance(mux, CyclingMux) and mux._last is not None:  # noqa: SLF001
            mux._last = _forget_sample_sources(mux._last, {address})  # noqa: SLF001

    def _drop_disconnected_readings[T: RunningSample | CyclingSample](self, sample: T) -> T:
        """Filter a late fused frame before it reaches rendering, averages, or storage."""
        with self._device_info_lock:
            return _forget_sample_sources(sample, self._disconnected_movement)

    async def _trainer_loop(self) -> None:
        trainer = self._configured_sensors[RecorderSensorKind.TRAINER]
        mux = TrainerMux(
            addr=trainer.device or trainer.address,
            machine_type=(
                MachineType(self.profile.trainer_machine_type)
                if self.profile.trainer_machine_type is not None
                else None
            ),
            on_sample=self._handle_trainer_sample,
            on_status=self._on_ble_error,
            on_link=self._on_trainer_link,
        )
        self.trainer.trainer_mux = mux
        try:
            await mux.start()
        finally:
            logger.debug("Cleaning up trainer connections")
            with contextlib.suppress(Exception):
                await mux.stop()
            self.trainer.trainer_mux = None
            self._trainer_link_connected = False
            self._refresh_metric_connection_state()

    def _on_trainer_link(
        self,
        _addr: str,
        connected: bool,  # noqa: FBT001 - BLE link callback supplies positional state
        _info: dict[str, bool],
    ) -> None:
        self._trainer_link_connected = connected
        self._refresh_metric_connection_state()

        if not connected:
            self.trainer.on_link(connected=False)
            if self.profile.trainer_supplied_hr:
                self.hr_connected = False
        else:
            self.trainer.on_link(connected=True)

    def _refresh_metric_connection_state(self) -> None:
        """Combine dedicated-sensor and trainer connectivity for public status."""
        self.speed_connected = self._sensor_speed_connected or self._trainer_link_connected
        self.cadence_connected = self._sensor_cadence_connected or self._trainer_link_connected
        self.power_connected = self._sensor_power_connected or self._trainer_link_connected
        self.distance_connected = self._sensor_distance_connected or self._trainer_link_connected
        if self._gps_metrics is not None:
            self.speed_connected = self._gps_speed_connected
            self.distance_connected = self._gps_distance_connected

    async def _hr_loop(self) -> None:
        """Connect to the HR monitor via HeartRateMux and stream samples."""
        heart_rate = self._configured_sensors[RecorderSensorKind.HEART_RATE]
        self._hr_mux = HeartRateMux(
            addr=heart_rate.device or heart_rate.address,
            name=heart_rate.name,
            on_sample=self._handle_hr_sample,
            on_status=self._on_ble_error,
            on_link=self._on_hr_link,
            on_device_info=self._on_device_info,
            ble_lock=self._ble_lock,
        )
        try:
            await self._hr_mux.start()
        finally:
            logger.debug("Cleaning up hr connections")
            with contextlib.suppress(Exception):
                await self._hr_mux.stop()
            self._hr_mux = None

    def _on_hr_link(
        self,
        _addr: str,
        connected: bool,  # noqa: FBT001 - BLE link callback supplies positional state
        _roles: dict[str, bool],
    ) -> None:
        with self._device_info_lock:
            self._hr_link_address = _addr if connected else None
            if not connected:
                self._device_info.pop(_addr, None)
        self.hr_connected = connected

    def _on_device_info(self, address: str, info: DeviceInfo) -> None:
        """Cache per-device metadata without touching GTK from the BLE worker."""
        with self._device_info_lock:
            self._device_info[address] = info

    def connected_movement_devices(self) -> frozenset[str]:
        """Return addresses of active running, cycling, and power sensor links."""
        with self._device_info_lock:
            return frozenset(self._link_roles)

    def sensor_batteries(
        self,
        displayed_sources: dict[SensorKind, str | None] | None = None,
    ) -> dict[SensorKind, int]:
        """Return batteries for displayed readings, or for an unambiguous source before data."""
        displayed_sources = displayed_sources or {}
        with self._device_info_lock:
            motion_addresses = [
                addr
                for addr, roles in self._link_roles.items()
                if roles.get("rsc") or roles.get("csc")
            ]
            power_addresses = [addr for addr, roles in self._link_roles.items() if roles.get("cps")]
            heart_rate = None if self.profile.trainer_supplied_hr else self._hr_link_address
            sources = {SensorKind.HEART_RATE: heart_rate}
            for kind in (
                SensorKind.SPEED,
                SensorKind.CADENCE,
                SensorKind.DISTANCE,
                SensorKind.POWER,
            ):
                addresses = power_addresses if kind is SensorKind.POWER else motion_addresses
                if kind in displayed_sources:
                    address = displayed_sources[kind]
                    sources[kind] = address if address in addresses else None
                elif len(addresses) == 1 and not self._trainer_link_connected:
                    address = addresses[0]
                    if kind is SensorKind.POWER or (
                        kind in (SensorKind.SPEED, SensorKind.CADENCE)
                        and self._link_roles[address].get("rsc")
                    ):
                        sources[kind] = address
            if self._gps_metrics is not None:
                sources[SensorKind.SPEED] = sources[SensorKind.DISTANCE] = None
            return {
                kind: info.battery_percent
                for kind, address in sources.items()
                if address is not None
                and (info := self._device_info.get(address)) is not None
                and info.battery_percent is not None
            }

    def _on_ble_error(self, msg: str) -> None:
        self._dispatch(self.on_error, msg)

    def _schedule_reset_distance(self) -> None:
        """Kick an async reset in the BLE loop without blocking the UI."""
        if not self.loop.is_running():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._reset_distance_workflow(), self.loop)
        except Exception as e:
            self._on_ble_error(f"Failed to schedule distance reset: {e}")

    def set_target_power(self, watts: int) -> None:
        """Set target power on the trainer if supported."""
        self._sync_trainer_loop()
        self.trainer.set_target_power(watts)

    def set_target_resistance(self, resistance: float) -> None:
        """Set target resistance on the trainer if supported."""
        self._sync_trainer_loop()
        self.trainer.set_target_resistance(resistance)

    def set_target_speed(self, speed_kmh: float) -> None:
        """Set target treadmill speed in kilometers per hour."""
        self._sync_trainer_loop()
        self.trainer.set_target_speed(speed_kmh)

    def set_target_heart_rate(self, bpm: int) -> bool:
        """Set trainer-controlled target HR when its own HR telemetry is available."""
        self._sync_trainer_loop()
        return self.trainer.set_target_heart_rate(bpm)

    def neutralize_trainer(self) -> None:
        """Apply a fail-safe zero trainer target when a session stops."""
        self._sync_trainer_loop()
        self.trainer.neutralize()

    @property
    def trainer_heart_rate_control_available(self) -> bool:
        """Return whether trainer-controlled HR targets are currently safe to use."""
        return self.trainer.trainer_heart_rate_control_available

    def _sync_trainer_loop(self) -> None:
        self.trainer.loop = self.loop

    async def _reset_distance_workflow(self, *, wait_s: float = 6.0) -> None:
        """
        Wait up to wait_s for RSCS to be connected, then try SC Control Point reset.
        Fall back silently (baseline subtraction will handle it).
        """
        # Wait a little for the RSCS link to come up
        t0 = self.loop.time()
        while (self.loop.time() - t0) < wait_s and not self._stop_event.is_set():
            if self.speed_connected and self._speed_mux:
                break
            await asyncio.sleep(0.2)

        mux = self._speed_mux
        if not mux:
            return
        if not isinstance(mux, RunningMux):
            logger.debug("Cycling speed sensor does not support distance reset; using baseline")
            return

        try:
            ok = await mux.reset_distance()
            if ok:
                # Optional: set baseline to 0 so first sample shows exactly 0.00 mi.
                self._sample_processor.set_distance_baseline(0.0)
            else:
                # Not supported / timed out — baseline logic will take over
                logger.warning("Sensor didn't accept distance reset; using baseline")
        except Exception as e:
            # Don't fail the session; just fall back
            logger.error(f"SC Control Point reset failed: {e}")

    @property
    def incline_percent(self) -> float | None:
        """Return the current incline used by the sample processor."""
        return self._sample_processor.incline_percent

    def set_incline(self, percent: float | None) -> None:
        """Set the current incline percentage (None = flat / unknown)."""
        self._sample_processor.set_incline(percent)

    # --- Test-mode injection ---
    def inject_test_sample(
        self,
        sample: CyclingSample | RunningSample | TrainerSample | HeartRateSample,
    ) -> None:
        """
        Directly inject a pre-built sample into the recorder,
        bypassing BLE. Used exclusively in test_mode to exercise the full recorder pipeline
        (distance baseline, altitude accumulation, DB writes, UI callbacks) from
        simulated data produced by the UI layer.

        Safe to call from the GTK main thread — the handlers only touch recorder state
        and schedule dispatch callbacks; no asyncio involvement is needed.
        """
        if not self.test_mode:
            logger.warning("inject_test_sample called outside of test_mode — ignoring")
            return

        if isinstance(sample, TrainerSample):
            self._handle_trainer_sample(sample)
        elif isinstance(sample, RunningSample):
            self._handle_running_sample(sample)
        elif isinstance(sample, CyclingSample):
            self._handle_cycling_sample(sample)
        elif isinstance(sample, HeartRateSample):
            self._handle_hr_sample(sample)
        else:
            logger.error(f"inject_test_sample: unrecognised sample type {type(sample)}")

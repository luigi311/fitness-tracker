"""Battery source mapping and lifecycle checks without Bluetooth hardware."""

# ruff: noqa: SLF001

import asyncio
import struct
from types import SimpleNamespace

import pytest
from bleaksport import CyclingMux, CyclingSample, DeviceInfo, RunningMux, RunningSample
from fitness_tracker.core.sensor_profile import SensorProfile
from fitness_tracker.core.sensor_status import SensorKind, SensorStatus
from fitness_tracker.core.sports import SportTypesEnum
from fitness_tracker.hardware.recorder import Recorder


@pytest.fixture
def recorder():
    recorder = Recorder(
        profile=SensorProfile(),
        weight_kg=None,
        sport_type=SportTypesEnum.running,
        database=SimpleNamespace(),
        on_error=lambda _message: None,
        test_mode=True,
    )
    yield recorder
    recorder.shutdown()


def test_batteries_follow_each_physical_sensor_and_shared_roles(recorder):
    recorder._on_hr_link("hr", connected=True, _roles={"hr": True})
    recorder._on_running_link("footpod", connected=True, roles={"rsc": True})
    recorder._on_running_link("power", connected=True, roles={"cps": True})
    for address, battery in (("hr", 90), ("footpod", 60), ("power", 0)):
        recorder._on_device_info(address, DeviceInfo(battery_percent=battery))

    sources = {SensorKind.POWER: "power", SensorKind.DISTANCE: "footpod"}
    assert recorder.sensor_batteries(sources) == {
        SensorKind.HEART_RATE: 90,
        SensorKind.SPEED: 60,
        SensorKind.CADENCE: 60,
        SensorKind.DISTANCE: 60,
        SensorKind.POWER: 0,
    }


def test_disconnect_and_reconnect_do_not_reuse_a_stale_battery(recorder):
    recorder._on_running_link("footpod", connected=True, roles={"rsc": True})
    recorder._on_device_info("footpod", DeviceInfo(battery_percent=60))
    recorder._on_running_link("footpod", connected=False, roles={})
    assert recorder.sensor_batteries() == {}
    recorder._on_running_link("footpod", connected=True, roles={"rsc": True})
    assert recorder.sensor_batteries() == {}


def test_gps_has_no_ble_battery_while_cadence_and_power_keep_theirs(recorder):
    recorder._gps_metrics = SimpleNamespace()
    recorder._on_running_link("footpod", connected=True, roles={"rsc": True, "cps": True})
    recorder._on_device_info("footpod", DeviceInfo(battery_percent=60))
    assert recorder.sensor_batteries({SensorKind.POWER: "footpod"}) == {
        SensorKind.CADENCE: 60,
        SensorKind.POWER: 60,
    }


def test_trainer_metrics_have_no_battery_and_keep_dedicated_sensor_readings(recorder):
    recorder.profile = SensorProfile(trainer_supplied_hr=True)
    recorder._on_trainer_link("trainer", connected=True, _info={})
    assert recorder.power_connected
    assert recorder.speed_connected
    assert recorder.sensor_batteries() == {}

    recorder._on_running_link("power-meter", connected=True, roles={"cps": True})
    recorder._on_device_info("power-meter", DeviceInfo(battery_percent=60))
    assert recorder.sensor_batteries({SensorKind.POWER: "power-meter"}) == {SensorKind.POWER: 60}
    recorder._on_running_link("power-meter", connected=False, roles={})
    assert recorder.power_connected
    assert recorder.sensor_batteries({SensorKind.POWER: "power-meter"}) == {}


@pytest.mark.parametrize(("mux_type", "motion_role"), [(RunningMux, "rsc"), (CyclingMux, "csc")])
def test_battery_follows_the_power_sample_across_two_connected_sources(
    recorder,
    mux_type,
    motion_role,
):
    recorder._on_running_link("motion", connected=True, roles={motion_role: True, "cps": True})
    recorder._on_running_link("power", connected=True, roles={"cps": True})
    recorder._on_device_info("motion", DeviceInfo(battery_percent=22))
    recorder._on_device_info("power", DeviceInfo(battery_percent=81))
    updates = []
    mux = mux_type(on_sample=updates.append)

    async def deliver_power_updates():
        for addr, watts in (("motion", 150), ("power", 200), ("motion", 160)):
            client = SimpleNamespace(address=addr)
            mux._clients[addr] = client
            session = await mux._make_session(client)
            session._handle_cp(0, bytearray(struct.pack("<Hh", 0, watts)))
            await asyncio.sleep(0)

    asyncio.run(deliver_power_updates())
    assert [sample.power_watts for sample in updates] == [150, 200, 160]
    assert [
        recorder.sensor_batteries({SensorKind.POWER: sample.source_addresses.get("power_watts")})[
            SensorKind.POWER
        ]
        for sample in updates
    ] == [22, 81, 22]


def test_battery_status_keeps_zero_and_hides_disconnected_readings():
    status = SensorStatus(hr=True, batteries={SensorKind.HEART_RATE: 0, SensorKind.POWER: 80})
    assert status.battery_for(SensorKind.HEART_RATE) == 0
    assert status.battery_for(SensorKind.POWER) is None
    assert status.battery_for(SensorKind.SPEED) is None


def test_motion_batteries_follow_each_reading_after_one_sensor_disconnects(recorder):
    for address, battery in (("a", 22), ("b", 81)):
        recorder._on_running_link(address, connected=True, roles={"csc": True})
        recorder._on_device_info(address, DeviceInfo(battery_percent=battery))

    assert recorder.sensor_batteries() == {}
    displayed = {SensorKind.SPEED: "a", SensorKind.DISTANCE: "a", SensorKind.CADENCE: "b"}
    assert recorder.sensor_batteries(displayed) == {
        SensorKind.SPEED: 22, SensorKind.DISTANCE: 22, SensorKind.CADENCE: 81,
    }
    recorder._on_running_link("a", connected=False, roles={})
    assert recorder.speed_connected
    assert recorder.sensor_batteries(displayed) == {SensorKind.CADENCE: 81}


def test_lone_power_meter_has_a_battery_before_its_first_measurement(recorder):
    recorder._on_running_link("meter", connected=True, roles={"cps": True})
    recorder._on_device_info("meter", DeviceInfo(battery_percent=70))

    assert recorder.sensor_batteries() == {SensorKind.POWER: 70}
    assert recorder.sensor_batteries({SensorKind.POWER: None}) == {}


def test_csc_battery_only_appears_on_cards_with_a_reading_from_it(recorder):
    recorder._on_running_link("cadence", connected=True, roles={"csc": True})
    recorder._on_device_info("cadence", DeviceInfo(battery_percent=70))

    assert recorder.sensor_batteries() == {}
    assert recorder.sensor_batteries({SensorKind.CADENCE: "cadence"}) == {SensorKind.CADENCE: 70}


@pytest.mark.parametrize(
    ("mux_type", "sample_type", "motion_role"),
    [(RunningMux, RunningSample, "rsc"), (CyclingMux, CyclingSample, "csc")],
)
def test_reconnected_meter_does_not_refill_watts_from_the_mux_cache(
    recorder,
    mux_type,
    sample_type,
    motion_role,
):
    updates = []
    disconnected = []
    recorder.on_sample = updates.append
    recorder._on_movement_disconnect = disconnected.append
    handler = (
        recorder._handle_running_sample
        if mux_type is RunningMux
        else recorder._handle_cycling_sample
    )
    mux = mux_type(on_sample=handler)
    recorder._speed_mux = mux

    async def reconnect():
        motion = await mux._make_session(SimpleNamespace(address="motion"))
        meter = await mux._make_session(SimpleNamespace(address="meter"))
        recorder._on_running_link("motion", connected=True, roles={motion_role: True})
        recorder._on_running_link("meter", connected=True, roles={"cps": True})
        motion._emit(sample_type(timestamp_ms=1, speed_mps=3))
        meter._emit(sample_type(timestamp_ms=2, power_watts=200))
        await asyncio.sleep(0)

        recorder._on_running_link("meter", connected=False, roles={})
        # A callback already queued by the ending session can still arrive.
        meter._emit(sample_type(timestamp_ms=3, power_watts=200))
        await asyncio.sleep(0)
        recorder._on_running_link("meter", connected=True, roles={"cps": True})
        motion._emit(sample_type(timestamp_ms=4, speed_mps=3))
        await asyncio.sleep(0)

        fresh_meter = await mux._make_session(SimpleNamespace(address="meter"))
        fresh_meter._emit(sample_type(timestamp_ms=5, power_watts=200))
        await asyncio.sleep(0)

    asyncio.run(reconnect())
    assert [sample.power_watts for sample in updates] == [None, 200, None, None, 200]
    assert [sample.speed_mps for sample in updates] == [3, 3, 3, 3, 3]
    assert disconnected == ["meter"]

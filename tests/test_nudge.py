"""Ignored-start nudge: a plugged-in car that misses the enable gets the
schedule re-sent (amperage +-1 A), at most NUDGE_MAX times, then the
amperage is restored once it charges. Offline, like the rest of the suite."""
import pytest

import rivian_api
from conftest import existing_schedule

pytestmark = [pytest.mark.baseline, pytest.mark.charging]

NO_CHARGE = 'chrgr_sts_connected_no_chrg'
CHARGING = 'chrgr_sts_connected_charging'
UNPLUGGED = 'chrgr_sts_not_connected'


@pytest.fixture
def clock(monkeypatch):
    now = {'t': 1000.0}
    monkeypatch.setattr(rivian_api, 'monotonic', lambda: now['t'])

    def advance(minutes):
        now['t'] += minutes * 60
    return advance


def vehicle(gateway, status, soc=42.0):
    gateway.set_response('GetVehicleState', {'data': {'vehicleState': {
        '__typename': 'VehicleState',
        'batteryLevel': {'timeStamp': 't', 'value': soc},
        'chargerStatus': {'timeStamp': 't', 'value': status},
        'distanceToEmpty': {'timeStamp': 't', 'value': 270},
    }}})


def plugged_in_and_enabled(api, gateway, amps=40):
    gateway.set_schedules([existing_schedule(8, 360, 60)])
    vehicle(gateway, NO_CHARGE)
    assert api.refresh()
    assert api.enable_charging(True)
    assert api.set_charge_amps(amps)
    gateway.reset()


def test_no_nudge_before_ten_minutes(api, gateway, clock):
    plugged_in_and_enabled(api, gateway)
    clock(9)
    assert api.refresh()
    assert api.nudge_if_ignored() is None
    assert gateway.schedules_written() == []


def test_nudge_alternates_and_stops_after_three(api, gateway, clock):
    plugged_in_and_enabled(api, gateway)
    seen = []
    for _ in range(5):
        clock(15)
        assert api.refresh()
        if api.nudge_if_ignored():
            seen.append(gateway.last_schedule_written()['amperage'])
    assert seen == [39, 40, 39]
    assert api.nudges == 3


def test_amperage_restored_once_charging(api, gateway, clock):
    plugged_in_and_enabled(api, gateway)
    clock(11)
    assert api.refresh()
    assert api.nudge_if_ignored()
    assert api.read_current_amps() == 39
    vehicle(gateway, CHARGING)
    clock(5)
    assert api.refresh()
    assert api.start_ignored_seconds() == 0
    assert api.nudge_if_ignored()
    assert api.read_current_amps() == 40
    clock(30)
    assert api.nudge_if_ignored() is None


def test_minimum_current_nudges_upwards(api, gateway, clock):
    plugged_in_and_enabled(api, gateway, amps=8)
    clock(11)
    assert api.refresh()
    assert api.nudge_if_ignored()
    assert gateway.last_schedule_written()['amperage'] == 9


def test_no_nudge_after_the_car_has_charged(api, gateway, clock):
    """Stopped at its own limit after charging is not an ignored start."""
    plugged_in_and_enabled(api, gateway)
    vehicle(gateway, CHARGING)
    clock(3)
    assert api.refresh()
    vehicle(gateway, NO_CHARGE)
    clock(30)
    assert api.refresh()
    assert api.start_ignored_seconds() == 0
    assert api.nudge_if_ignored() is None


def test_no_nudge_when_disabled(api, gateway, clock):
    plugged_in_and_enabled(api, gateway)
    assert api.enable_charging(False)
    gateway.reset()
    clock(30)
    assert api.refresh()
    assert api.nudge_if_ignored() is None
    assert gateway.schedules_written() == []


def test_already_enabled_schedule_is_not_a_new_start(api, gateway, clock):
    """Adopting an existing all-day schedule (no off->on write) never nudges."""
    gateway.set_schedules([existing_schedule(40)])
    vehicle(gateway, NO_CHARGE)
    assert api.refresh()
    assert api.enable_charging(True)
    clock(30)
    assert api.refresh()
    assert api.nudge_if_ignored() is None


def test_clock_starts_at_plug_in_when_enabled_earlier(api, gateway, clock):
    gateway.set_schedules([existing_schedule(8, 360, 60)])
    vehicle(gateway, UNPLUGGED)
    assert api.refresh()
    assert api.enable_charging(True)
    clock(120)
    vehicle(gateway, NO_CHARGE)
    assert api.refresh()
    assert api.start_ignored_seconds() == 0
    clock(5)
    assert api.nudge_if_ignored() is None
    clock(6)
    assert api.start_ignored_seconds() == 11 * 60
    assert api.nudge_if_ignored()


def test_health_reports_ignored_start(server_module, client, monkeypatch):
    monkeypatch.setattr(server_module.rivian, 'start_ignored_seconds', lambda: 1250)
    server_module.rivian.nudges = 2
    body = client.get('/health').get_json()
    assert body['start_ignored_minutes'] == 20
    assert body['start_nudges'] == 2

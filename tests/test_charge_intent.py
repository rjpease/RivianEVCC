"""Use the production command, readback, persistence and maintenance paths offline."""
from copy import deepcopy
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import requests

import rivian_api
from conftest import FakeResponse, existing_schedule, freeze_clock

pytestmark = [pytest.mark.baseline, pytest.mark.charging]


def restart(api):
    return rivian_api.RivianAPI(api.config, api.session_file)


def test_stage_current_then_enable_after_restart(api, gateway):
    gateway.set_schedules([existing_schedule(8, 360, 60)])
    assert api.set_charge_amps(32)
    assert gateway.schedules_written() == []
    api = restart(api)
    assert api.enable_charging(True)
    assert api.read_current_amps() == 32
    assert api.enable_charging(False)
    gateway.reset()
    assert api.set_charge_amps(24)
    assert gateway.schedules_written() == []
    assert restart(api).enable_charging(True)
    assert api.read_current_amps() == 24


@pytest.mark.parametrize('late_apply', [False, True])
@pytest.mark.parametrize('restart_between', [False, True])
def test_ambiguous_enable_then_disable(api, gateway, monkeypatch, late_apply, restart_between):
    parked = existing_schedule(8, 360, 60)
    gateway.set_schedules([parked])
    original = gateway.post
    delayed = []

    def lose_reply(url, **kwargs):
        request = kwargs['json']
        if request['operationName'] == 'SetChargingSchedule' and not delayed:
            delayed.extend(deepcopy(request['variables']['chargingSchedules']))
            if not late_apply:
                original(url, **kwargs)
            raise requests.ReadTimeout()
        return original(url, **kwargs)

    monkeypatch.setattr(rivian_api.requests, 'post', lose_reply)
    with pytest.raises(requests.ReadTimeout):
        api.enable_charging(True)
    if restart_between:
        api = restart(api)
    # Even when the read replica still shows the original parked window,
    # superseding the unconfirmed enable sends the newest command.
    gateway.set_schedules([parked])
    freeze_clock(monkeypatch, rivian_api, datetime(2026, 9, 6, 23, 59))
    assert api.enable_charging(False)
    assert gateway.schedules_written()[-1] == [parked]
    if late_apply:
        gateway.set_schedules(delayed)
    api = restart(api)
    assert api.maintain_schedule()
    assert api.read_current_amps() == 0
    assert gateway.last_schedule_written()['duration'] == 60


def test_new_stop_survives_failed_preflight_read_and_restart(api, gateway):
    assert api.enable_charging(True)
    gateway.set_response('GetChargingSchedule', {}, 503)
    assert not api.enable_charging(False)
    api = restart(api)
    gateway.set_schedules([existing_schedule(20)])
    assert api.maintain_schedule()
    assert api.read_current_amps() == 0


def test_success_requires_matching_readback(client, server_gateway, server_module, monkeypatch):
    server_gateway.set_schedules([existing_schedule(32)])
    original = server_gateway.post

    def lagging(url, **kw):
        response = original(url, **kw)
        if kw['json']['operationName'] == 'SetChargingSchedule':
            server_gateway.set_schedules([existing_schedule(32)])
        return response

    with monkeypatch.context() as patch:
        patch.setattr(rivian_api.requests, 'post', lagging)
        assert client.post('/charger/enable', data='false').status_code == 502
        assert client.get('/health').json['schedule_pending']
    assert server_module.rivian.maintain_schedule()
    assert client.get('/charger/enabled').text == 'false'


@pytest.mark.parametrize('data', [{}, {'success': None}, {'success': 'false'}, {'success': 0},
                                  {'success': True, 'with_error': True}])
def test_mutation_requires_explicit_success(client, server_gateway, data):
    body = {'data': {'setChargingSchedules': data}}
    if 'with_error' in data:
        body['errors'] = [{'message': 'partial failure'}]
    server_gateway.set_response('SetChargingSchedule', body)
    assert client.post('/charger/enable', data='false').status_code == 502
    assert client.get('/health').json['schedule_pending']


def test_single_snapshot_cannot_park_active_charge(api, gateway, monkeypatch):
    assert api.enable_charging(True)
    gateway.reset()
    calls = 0

    def flaky(url, **kw):
        nonlocal calls
        if kw['json']['operationName'] == 'GetChargingSchedule':
            calls += 1
            if calls == 2:
                return FakeResponse({}, 503)
        return gateway.post(url, **kw)

    monkeypatch.setattr(rivian_api.requests, 'post', flaky)
    assert api.maintain_schedule()
    assert calls == 1
    assert gateway.schedules_written() == []


def test_driver_schedule_and_foreign_location(api, gateway):
    driver = existing_schedule(24, 1380, 180)
    driver['weekDays'] = ['Monday']
    gateway.set_schedules([driver])
    assert api.maintain_schedule()
    assert gateway.schedules_written() == []
    assert api.enable_charging(False)
    parked = gateway.last_schedule_written()
    away = existing_schedule(40, location={'latitude': 45, 'longitude': -75})
    gateway.set_schedules([away, parked])
    assert api.enable_charging(True)
    assert gateway.schedules_written()[-1][0] == away
    gateway.set_schedules([away, driver])
    gateway.reset()
    assert api.schedule_health()['schedule_status'] == 'drift'
    assert not api.maintain_schedule()
    assert gateway.schedules_written() == []


def test_malformed_or_ambiguous_snapshot_does_not_mutate(api, gateway):
    gateway.set_schedules([existing_schedule(8), existing_schedule(32)])
    assert not api.enable_charging(False)
    gateway.set_response('GetChargingSchedule', {'errors': [{}], 'data': None})
    assert api.read_current_amps() is None
    assert not api.enable_charging(True)
    assert gateway.schedules_written() == []


def test_legacy_park_requires_an_explicit_claim(api, gateway):
    gateway.set_schedules([existing_schedule(8, 360, 60)])
    assert api.schedule_health()['schedule_status'] == 'unmanaged_park'
    assert api.maintain_schedule()
    assert gateway.schedules_written() == []
    assert api.enable_charging(False)
    assert api.schedule_health()['schedule_status'] == 'ok'


def test_deadline_during_failed_midnight_shift(api, gateway, monkeypatch):
    zone = ZoneInfo('America/Chicago')
    api.config.schedule_timezone = zone
    freeze_clock(monkeypatch, rivian_api, datetime(2026, 3, 7, 23, 59, tzinfo=zone))
    assert api.enable_charging(False)
    assert api.schedule_health()['park_window_at'] == '2026-03-08T06:00:00-05:00'
    freeze_clock(monkeypatch, rivian_api, datetime(2026, 3, 8, 6, 1, tzinfo=zone))
    gateway.set_response('GetChargingSchedule', {}, 503)
    health = api.schedule_health()
    assert health['schedule_status'] == 'unknown'
    assert health['park_window_due'] and health['charger_enabled'] is None


def test_stop_during_stale_telemetry(client, server_module, server_gateway):
    server_module._last_refresh = 0
    assert client.post('/charger/enable', data='false').status_code == 204
    assert server_gateway.last_schedule_written()['duration'] == 60
    health = client.get('/health').json
    assert health['stale']
    assert health['schedule_status'] == 'ok'
    assert health['charger_status_timestamp'] == '2026-09-06T12:00:00Z'


@pytest.mark.parametrize('path,body', [
    ('enable', s) for s in ('', 'yes', '1', 'on', 'enabled', 'garbage')
] + [('current', s) for s in ('inf', '-inf', '1e400', 'nan', '-1', '-48', '-0.5')])
def test_bad_requests_never_change_the_schedule(client, server_gateway, path, body):
    assert client.post('/charger/' + path, data=body).status_code == 400
    assert server_gateway.calls == []


def test_health_reads_only_one_schedule(client, server_gateway):
    server_gateway.set_response('GetChargingSchedule', {}, 503)
    health = client.get('/health').json
    assert health['status'] == 'unknown'
    assert health['charger_enabled'] is None
    assert health['charger_current_amps'] is None
    assert server_gateway.operations() == ['GetChargingSchedule']


def test_enable_outage_keeps_existing_current(api, gateway):
    assert api.read_current_amps() == 20
    gateway.set_response('GetChargingSchedule', {}, 502)
    assert not api.enable_charging(True)
    assert gateway.schedules_written() == []


def test_enable_checks_before_and_after_mutation(client, server_gateway):
    server_gateway.set_schedules([existing_schedule(8, 360, 60)])
    assert client.post('/charger/enable', data='true').status_code == 204
    assert server_gateway.operations() == [
        'GetChargingSchedule', 'SetChargingSchedule', 'GetChargingSchedule',
    ]
    server_gateway.reset()
    assert client.post('/charger/enable', data='true').status_code == 204
    assert server_gateway.operations() == ['GetChargingSchedule']


def test_failed_state_save_leaves_previous_intent_and_skips_mutation(api, gateway, monkeypatch):
    from charge_state import os
    assert api.enable_charging(False)
    gateway.reset()

    def fail(*args):
        raise OSError('disk full')

    with monkeypatch.context() as patch:
        patch.setattr(os, 'replace', fail)
        with pytest.raises(OSError):
            api.enable_charging(True)
    assert gateway.schedules_written() == []
    assert restart(api).schedule_health()['desired_enabled'] is False


def test_reordered_weekdays_do_not_rewrite(api, gateway):
    observed = existing_schedule(24)
    observed['weekDays'].reverse()
    gateway.set_schedules([observed])
    assert api.enable_charging(True)
    assert gateway.schedules_written() == []


@pytest.mark.parametrize('status,expected', [
    ('chrgr_sts_not_connected', 'A'), ('chrgr_sts_connected_no_chrg', 'B')])
def test_enable_is_independent_of_vehicle_activity(client, server_module, status, expected):
    server_module.rivian.charging_status = status
    assert client.post('/charger/enable', data='true').status_code == 204
    assert client.get('/charger/enabled').text == 'true'
    assert client.get('/charger/status').text == expected

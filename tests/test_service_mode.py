"""Rivian Service Mode (2026-12-17).

While a vehicle is in Service Mode, Rivian's vehicleState returns
batteryLevel/chargerStatus as null but still reports serviceMode = "on". The
session is fine, so the bridge must not tell the owner to re-authenticate:
/health reports status "service_mode" instead of "stale". The data endpoints
still refuse with 503, because the bridge really has no current car state.

The serviceMode field was checked against the live API on 2026-12-17 (the fake
gateway does not record query text).
"""

from test_freshness import _run_one_tick

SERVICE_MODE_ON = {
    'data': {'vehicleState': {
        '__typename': 'VehicleState',
        'batteryLevel': None,
        'chargerStatus': None,
        'distanceToEmpty': None,
        'serviceMode': {'timeStamp': '2026-12-17T14:07:16.966Z', 'value': 'on'},
    }},
}


def _fresh(value='off'):
    return {'data': {'vehicleState': {
        '__typename': 'VehicleState',
        'batteryLevel': {'timeStamp': '2026-12-17T15:00:00Z', 'value': 55.0},
        'chargerStatus': {'timeStamp': '2026-12-17T15:00:00Z',
                          'value': 'chrgr_sts_not_connected'},
        'distanceToEmpty': {'timeStamp': '2026-12-17T15:00:00Z', 'value': 350},
        'serviceMode': {'timeStamp': '2026-12-17T15:00:00Z', 'value': value},
    }}}


def test_service_mode_is_recorded_and_refresh_fails(api, gateway):
    api.refresh()
    gateway.set_response('GetVehicleState', SERVICE_MODE_ON)

    assert api.refresh() is False
    assert api.service_mode is True
    assert api.service_mode_since == '2026-12-17T14:07:16.966Z'
    assert api.battery_level == 72.4          # cache untouched


def test_leaving_service_mode_clears_it(api, gateway):
    gateway.set_response('GetVehicleState', SERVICE_MODE_ON)
    api.refresh()
    gateway.set_response('GetVehicleState', _fresh('off'))

    assert api.refresh() is True
    assert api.service_mode is False
    assert api.service_mode_since is None
    assert api.battery_level == 55.0


def test_a_response_without_the_field_leaves_service_mode_unchanged(api, gateway):
    gateway.set_response('GetVehicleState', SERVICE_MODE_ON)
    api.refresh()
    gateway.set_response('GetVehicleState', {'data': {'vehicleState': {
        'chargerStatus': None, 'batteryLevel': None, 'distanceToEmpty': None}}})

    api.refresh()

    assert api.service_mode is True


def test_health_says_service_mode_not_stale(server_module, server_gateway, client,
                                            monkeypatch):
    server_gateway.set_response('GetVehicleState', SERVICE_MODE_ON)
    server_module._last_refresh = (server_module.time.time()
                                   - server_module.STALE_AFTER - 60)

    _run_one_tick(server_module, monkeypatch)

    health = client.get('/health').get_json()
    assert health['stale'] is True
    assert health['status'] == 'service_mode'
    assert health['service_mode'] is True
    assert health['service_mode_since'] == '2026-12-17T14:07:16.966Z'
    soc = client.get('/soc')
    assert soc.status_code == 503
    assert 'Service Mode' in soc.get_json()['error']


def test_a_dead_session_is_still_reported_as_stale(server_module, server_gateway,
                                                   client, monkeypatch):
    server_gateway.set_response('GetVehicleState', {'errors': [
        {'extensions': {'code': 'UNAUTHENTICATED'}}]}, status_code=401)
    server_module._last_refresh = (server_module.time.time()
                                   - server_module.STALE_AFTER - 60)

    _run_one_tick(server_module, monkeypatch)

    health = client.get('/health').get_json()
    assert health['status'] == 'stale'
    assert health['service_mode'] is False
    assert 'session' in client.get('/soc').get_json()['error']

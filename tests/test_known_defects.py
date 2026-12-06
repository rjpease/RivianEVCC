"""Pins CURRENT behaviour at each known defect.

These tests assert what the code does today, not what it should do. Each names
the finding it corresponds to. When that finding is fixed, the test is meant to
fail: update it deliberately, as part of the fix, so no defect is repaired by
accident and none is reintroduced silently.

Findings marked CHARGING LOGIC require sign-off before their behaviour changes.
"""

import pytest

import rivian_api
from conftest import existing_schedule

pytestmark = pytest.mark.defect


def test_every_enabled_poll_hits_the_api(client, server_gateway):
    """C-019: EVCC polls this every cycle; each poll is a live GraphQL query."""
    server_gateway.set_schedules([existing_schedule(16)])

    for _ in range(5):
        client.get('/charger/enabled')

    assert len(server_gateway.calls_for('GetChargingSchedule')) == 5


# ---------------------------------------------------------------------------
# C-004 — request timeouts (partly fixed)
# ---------------------------------------------------------------------------

def test_runtime_requests_carry_a_timeout(api, gateway, at_clock):
    """C-004, partly fixed by 83ff63f: every call through `_post` passes
    timeout=20, which covers refresh, schedule reads and schedule writes.

    init_session's direct CSRF call got its timeout with C-001/C-005. Still
    open: RivianSessionInitOTP.py (interactive, run by hand)."""
    at_clock(rivian_api, hour=9)
    api.refresh()
    api.set_charge_amps(16)

    assert gateway.calls, 'expected outbound calls to inspect'
    assert all(call['kwargs'].get('timeout') == 20 for call in gateway.calls)

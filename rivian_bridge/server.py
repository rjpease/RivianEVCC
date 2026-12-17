"""
Rivian → EVCC HTTP Bridge

Acts as BOTH the EVCC vehicle plugin (SoC / status / range) AND the EVCC
charger plugin (current control via Rivian's charging-schedule API).

This is necessary because the Tesla Wall Connector has no API for
third-party current control — EVCC adjusts charging rate by updating the
Rivian charging schedule instead.

─────────────────────────────────────────────────────────────────────────────
Vehicle endpoints  (polled by EVCC vehicle plugin)
  GET  /soc              → integer 0–100
  GET  /status           → "A" | "B" | "C"
  GET  /range            → integer km

Charger endpoints  (called by EVCC charger plugin)
  GET  /charger/status   → "A" | "B" | "C"
  GET  /charger/enabled  → "true" | "false"
  GET  /charger/current  → integer amps (0 if disabled)
  POST /charger/enable   → body: true / false
  POST /charger/current  → body: amps integer

Utility
  GET  /health           → JSON summary
─────────────────────────────────────────────────────────────────────────────
"""

import logging
import sys
import threading
import time

from flask import Flask, request, jsonify
from config import Config
from rivian_api import RivianAPI

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s: %(message)s',
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------

try:
    config = Config('config.json')
except Exception as e:
    # Permanent until a human fixes it. Pause so launchd's KeepAlive doesn't
    # restart us every few seconds.
    logger.critical('Cannot load config.json: %r', e)
    time.sleep(60)
    sys.exit(1)

# Never fails on Rivian problems (C-005): if Rivian can't be reached or the
# session is rejected, the bridge still starts, reports stale/auth in /health,
# and the background refresher keeps trying the stored session.
rivian = RivianAPI(config, session_file='rivian-session.json')


def _initial_refresh():
    try:
        return bool(rivian.vehicle_id) and rivian.refresh()
    except Exception as e:
        logger.error('Initial refresh failed: %r', e)
        return False


# Only a successful refresh counts as fresh data (C-009). If Rivian is failing
# at startup the data is stale from the start.
_last_refresh = time.time() if _initial_refresh() else 0.0
_refresh_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Staleness guard
# ---------------------------------------------------------------------------
# The Rivian session can expire (API starts returning UNAUTHENTICATED) while the
# last good values sit happily in the cache. Before 2026-09-09 every endpoint
# below kept answering 200 with those cached values, so evcc had no way to know
# it was flying blind.
#
# What that cost, 8-9 Sep 2026: session died 16:10:45, last good refresh 16:06:34.
# /soc kept returning 70% for 14 h while the car was actually at 58.9%. evcc
# concluded "limitSoc reached", stopped managing the loadpoint, and could not
# issue stop commands either (they failed the same silent way). The car resumed
# on its own schedule at 48 A / ~11 kW at 06:00 and had to be stopped by hand.
#
# A 503 is strictly better than a confident wrong number: evcc treats the
# vehicle/charger as unavailable and does not act on fiction.
STALE_AFTER = max(900, config.cache_ttl * 3)


def _data_age():
    """Seconds since the last SUCCESSFUL vehicle-state refresh."""
    return time.time() - _last_refresh


def _is_stale():
    return _data_age() > STALE_AFTER


def _stale_response():
    age = round(_data_age())
    if rivian.service_mode:
        # Not an auth problem: Rivian withholds vehicle state in Service Mode.
        logger.warning(
            'Refusing request: vehicle data is %ds old (limit %ds). The vehicle '
            'is in Service Mode, so Rivian sends no battery or charger state.',
            age, STALE_AFTER)
        error = 'Rivian data stale - vehicle in Service Mode'
    else:
        logger.warning(
            'Refusing request: vehicle data is %ds old (limit %ds). The Rivian '
            'session has probably expired - re-run RivianSessionInitOTP.py.',
            age, STALE_AFTER)
        error = 'Rivian data stale - session probably expired'
    return jsonify({
        'error': error,
        'last_refresh_ago_seconds': age,
        'stale_after_seconds': STALE_AFTER,
    }), 503

# ---------------------------------------------------------------------------
# Background vehicle-state refresh
# ---------------------------------------------------------------------------

def _background_refresher():
    global _last_refresh
    while True:
        time.sleep(config.cache_ttl)
        logger.info('Background refresh: fetching Rivian vehicle state...')
        with _refresh_lock:
            try:
                # Not connected (startup failure or rejected session): retry
                # with the stored session only — never a password login.
                if not rivian.vehicle_id and not rivian.reconnect():
                    continue
                ok = rivian.refresh()
                if (not ok and rivian.session_file_changed()
                        and rivian.reconnect()):
                    # The owner ran RivianSessionInitOTP.py after the session
                    # expired: use the new session now, no restart (C-028).
                    ok = rivian.refresh()
                if ok:
                    _last_refresh = time.time()
                    if rivian.nudge_if_ignored() is False:
                        logger.error('Nudge: schedule write failed')
            except Exception as e:
                logger.error('Background refresh failed: %s', e)


threading.Thread(target=_background_refresher, daemon=True).start()

# ---------------------------------------------------------------------------
# Background job — keeps the off-peak disable window at least 6 h away
# ---------------------------------------------------------------------------

def _noon_window_shifter():
    """Verify owned schedules and re-park on the first tick of each half-day."""
    while True:
        time.sleep(60)
        if not rivian.vehicle_id:
            continue
        try:
            checked = rivian.maintain_schedule()
            if checked is True:
                logger.info('Window shifter: check complete')
            elif checked is False:
                logger.warning('Window shifter: schedule unconfirmed — will retry')
        except Exception:
            logger.exception('Window shifter failed — will retry')


threading.Thread(target=_noon_window_shifter, daemon=True).start()

# ---------------------------------------------------------------------------
# Flask app
# ---------------------------------------------------------------------------

app = Flask(__name__)

# The bridge listens on all interfaces because HA reads /health over the LAN, but the
# write endpoints start/stop charging and set amps. Only evcc (same machine) may call them.
LOCAL_ADDRS = {'127.0.0.1', '::1'}


@app.before_request
def _writes_local_only():
    if request.method != 'GET' and request.remote_addr not in LOCAL_ADDRS:
        logger.warning('Rejected %s %s from %s (writes are localhost-only)',
                       request.method, request.path, request.remote_addr)
        return jsonify({'error': 'writes are only accepted from localhost'}), 403

# ── Vehicle plugin endpoints ─────────────────────────────────────────────────

@app.get('/soc')
def soc():
    if _is_stale():
        return _stale_response()
    value = rivian.get_soc()
    if value is None:
        return jsonify({'error': 'SoC not available'}), 503
    return str(round(float(value)))


@app.get('/status')
def status():
    if _is_stale():
        return _stale_response()
    return rivian.get_evcc_status()


@app.get('/range')
def range_km():
    if _is_stale():
        return _stale_response()
    value = rivian.get_range_km()
    if value is None:
        return jsonify({'error': 'Range not available'}), 503
    return str(value)


# ── Charger plugin endpoints ─────────────────────────────────────────────────

@app.get('/charger/status')
def charger_status():
    """Same IEC 61851 status used for vehicle, also serves as charger status."""
    if _is_stale():
        return _stale_response()
    return rivian.get_evcc_status()


def _read_amps():
    """Current schedule amperage, or None if Rivian couldn't be read."""
    try:
        return rivian.read_current_amps()
    except Exception as e:
        logger.error('Schedule read failed: %r', e)
        return None


def _rivian_error(what):
    """502 so EVCC reports the charger as errored and retries next cycle,
    instead of acting on a guess (CH-001 / CH-006)."""
    logger.warning('Returning 502 to EVCC: %s', what)
    return jsonify({'error': what}), 502


@app.get('/charger/enabled')
def charger_enabled():
    """True if a 24-hour charging schedule is currently active."""
    if _is_stale():
        return _stale_response()
    amps = _read_amps()
    if amps is None:
        return _rivian_error('could not read the charging schedule')
    return 'true' if amps >= rivian.AMPS_MIN else 'false'


@app.get('/charger/current')
def charger_current():
    """Return current schedule amperage (0 if disabled)."""
    if _is_stale():
        return _stale_response()
    amps = _read_amps()
    if amps is None:
        return _rivian_error('could not read the charging schedule')
    return str(amps)


@app.post('/charger/enable')
def charger_enable():
    """
    Enable or disable charging.
    Body: plain text "true" or "false"
    EVCC sends the raw boolean value as the request body.
    """
    body = request.get_data(as_text=True).strip().lower()
    if body not in ('true', 'false'):
        return jsonify({'error': 'expected true or false'}), 400
    enabled = body == 'true'
    if _is_stale() and (enabled or not rivian.vehicle_id):
        return _stale_response()
    logger.info('charger/enable called: enabled=%s', enabled)
    try:
        ok = rivian.enable_charging(enabled)
    except Exception as e:
        logger.error('enable_charging failed: %r', e)
        ok = False
    if not ok:
        return _rivian_error('charging schedule could not be confirmed')
    return ('', 204)


@app.post('/charger/current')
def set_charger_current():
    """
    Set charging current.
    Body: plain integer amps (e.g. "16")
    EVCC sends the raw integer value as the request body.
    """
    body = request.get_data(as_text=True).strip()
    try:
        number = float(body)
        if number < 0 or not number.is_integer():
            raise ValueError
        amps = int(number)
    except (ValueError, OverflowError):
        return jsonify({'error': f'Invalid current value: {body!r}'}), 400

    if _is_stale() and (amps or not rivian.vehicle_id):
        return _stale_response()
    logger.info('charger/current called: amps=%d', amps)
    try:
        ok = rivian.set_charge_amps(amps)
    except Exception as e:
        logger.error('set_charge_amps failed: %r', e)
        ok = False
    if not ok:
        return _rivian_error('charging schedule could not be confirmed')
    return ('', 204)


# ── Health / debug ───────────────────────────────────────────────────────────

@app.get('/health')
def health():
    schedule = rivian.schedule_health()
    stale = _is_stale()
    if stale:
        status = 'service_mode' if rivian.service_mode else 'stale'
    else:
        status = schedule['schedule_status']
    return jsonify({
        'status': status,
        'stale': stale,
        'service_mode': bool(rivian.service_mode),
        'service_mode_since': rivian.service_mode_since,
        'soc': rivian.get_soc(),
        'evcc_status': rivian.get_evcc_status(),
        'range_km': rivian.get_range_km(),
        'rivian_charging_status': rivian.charging_status,
        'auth': rivian.auth_state,
        'charger_status_timestamp': rivian.charger_status_timestamp,
        'start_ignored_minutes': int(rivian.start_ignored_seconds() // 60),
        'start_nudges': rivian.nudges,
        **schedule,
        'last_refresh_ago_seconds': round(_data_age()),
        'stale_after_seconds': STALE_AFTER,
    })


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == '__main__':
    logger.info('Starting Rivian EVCC Bridge on port %d', config.port)
    app.run(host='0.0.0.0', port=config.port)

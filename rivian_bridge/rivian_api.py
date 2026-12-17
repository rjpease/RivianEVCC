# Rivian API — vehicle state reader + charging schedule controller for EVCC bridge
# Adapted from github.com/ostap-korkuna/rivian-charging-automation

import functools
import json
import logging
import os
import threading
import requests
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic

from charge_state import ChargeState, StateStore, valid_location

logger = logging.getLogger(__name__)


def _schedule_locked(method):
    """Run `method` holding the instance's schedule lock (CH-002)."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self.schedule_lock:
            return method(self, *args, **kwargs)
    return wrapper


class RivianAPI:
    GATEWAY_URL = 'https://rivian.com/api/gql/gateway/graphql'

    AMPS_MAX = 48
    AMPS_MIN = 8
    # Amperage of the parked 1-hour "off" window. If the window is ever not
    # moved before it comes round, the car charges at this rate, so keep it at
    # the minimum.
    AMPS_PARK = AMPS_MIN

    # Rivian charger status values
    STATUS_CONNECTED_CHARGING = 'chrgr_sts_connected_charging'
    STATUS_CONNECTED_NO_CHARGE = 'chrgr_sts_connected_no_chrg'
    STATUS_CONNECTED_NOT_CHARGING = 'chrgr_sts_connected_not_charging'

    # Ignored-start nudge. A schedule write normally starts a plugged-in car in
    # 1-5 min, but a sleeping car can miss it for an hour or more (2026-12-10,
    # 2026-12-14: 64 min each). If the car is plugged in, the bridge enabled
    # charging, and the car has not charged since, rewrite the schedule with
    # the amperage moved by 1 A (an identical write is skipped as unchanged).
    NUDGE_AFTER_S = 600
    NUDGE_GAP_S = 900
    NUDGE_MAX = 3

    def __init__(self, config, session_file='rivian-session.json'):
        self.config = config
        self.session_file = session_file
        self.app_session_token = None
        self.user_session_token = None
        self.csrf_token = None
        self.vehicle_id = None

        # 'ok' once a vehicle is found and refreshes succeed; 'expired' if
        # Rivian rejects the session at runtime; 'needs_otp' if Rivian wants
        # MFA (run RivianSessionInitOTP.py); 'failed' if Rivian rejected or
        # couldn't be reached at startup. Reported by /health.
        self.auth_state = 'failed'
        # Modification time of the session file when it was last loaded, so a
        # new file from RivianSessionInitOTP.py can be picked up (C-028).
        self._session_mtime = None
        # A password login can make Rivian text an MFA code, so try it at most
        # once per process (C-001).
        self._password_login_tried = False

        # Serialises every charging-schedule read-modify-write, so EVCC's
        # requests and the window shifter can't interleave between a read and
        # the write that depends on it (C-007), including durable intent updates.
        self.schedule_lock = threading.RLock()

        # Fallback for a successful but empty schedule read on the same vehicle.
        self.last_known_location = None
        self.state_store = StateStore(Path(session_file).parent / 'charge-state')
        self.charger_status_timestamp = None
        self._check_after = 0
        self._checked_half_day = None

        # Ignored-start tracking (monotonic seconds; reset on each enable).
        self.enabled_at = None
        self.connected_at = None
        self.charged_since_enable = False
        self.nudges = 0
        self.last_nudge_at = None
        self._nudge_base = None

        # Cached vehicle state (populated by refresh())
        self.charging_status = None
        self.battery_level = None
        self.distance_to_empty_km = None
        # Rivian Service Mode ('on' from vehicleState.serviceMode). While it is
        # on, Rivian withholds batteryLevel and chargerStatus, so refreshes come
        # back empty and the data goes stale with a perfectly good session.
        self.service_mode = False
        self.service_mode_since = None

        self.login()

    # ------------------------------------------------------------------
    # Session / authentication
    # ------------------------------------------------------------------

    def _headers(self):
        h = {
            'Content-Type': 'application/json',
            'apollographql-client-name': 'com.rivian.android.consumer',
        }
        if self.app_session_token:
            h['a-sess'] = self.app_session_token
        if self.user_session_token:
            h['u-sess'] = self.user_session_token
        if self.csrf_token:
            h['csrf-token'] = self.csrf_token
        return h

    def _post(self, url, request):
        return requests.post(url, headers=self._headers(), json=request, timeout=20)

    def init_session(self):
        """Password login. Returns True on success, 'mfa' if Rivian requires
        an MFA code (not possible unattended), False on any other failure."""
        logger.info('Initializing new Rivian session...')
        resp = requests.post(
            self.GATEWAY_URL,
            headers={'Content-Type': 'application/json'},
            json={
                "operationName": "CreateCSRFToken",
                "variables": [],
                "query": "mutation CreateCSRFToken { createCsrfToken { __typename csrfToken appSessionToken } }"
            },
            timeout=20,
        )
        if resp.status_code != 200:
            logger.error('CSRF request failed: %s', resp.text)
            return False

        try:
            csrf = resp.json()['data']['createCsrfToken']
            csrf_token, app_session_token = csrf['csrfToken'], csrf['appSessionToken']
        except (KeyError, TypeError, ValueError):
            logger.error('CSRF response not understood: %s', resp.text[:300])
            return False
        self.csrf_token = csrf_token
        self.app_session_token = app_session_token

        resp = self._post(self.GATEWAY_URL, {
            "operationName": "Login",
            "variables": {
                "email": self.config.rivian_user,
                "password": self.config.rivian_pass,
            },
            "query": (
                "mutation Login($email: String!, $password: String!) { "
                "login(email: $email, password: $password) { "
                "__typename "
                "... on MobileLoginResponse { accessToken refreshToken userSessionToken } "
                "... on MobileMFALoginResponse { otpToken } } }"
            )
        })
        if resp.status_code != 200:
            logger.error('Login failed: %s', resp.status_code)
            return False

        try:
            result = (resp.json().get('data') or {}).get('login') or {}
        except (ValueError, AttributeError):
            result = {}
        if result.get('__typename') == 'MobileMFALoginResponse' or 'otpToken' in result:
            # C-001: an MFA account can't log in unattended. Don't crash.
            return 'mfa'
        if not result.get('userSessionToken'):
            logger.error('Login response not understood (status %s)', resp.status_code)
            return False
        self.user_session_token = result['userSessionToken']
        logger.info('Rivian session initialized')
        return True

    def init_user_info(self):
        if not self.app_session_token:
            return False
        resp = self._post(self.GATEWAY_URL, {
            "operationName": "getUserInfo",
            "variables": {},
            "query": "query getUserInfo { currentUser { __typename id vehicles { __typename id } } }"
        })
        if resp.status_code != 200:
            return False
        try:
            vehicle_id = resp.json()['data']['currentUser']['vehicles'][0]['id']
            with self.schedule_lock:
                if self.vehicle_id != vehicle_id:
                    self.last_known_location = None
                    self._check_after = 0
                self.vehicle_id = vehicle_id
            logger.info('Vehicle ID: %s', self.vehicle_id)
            return True
        except (KeyError, IndexError, TypeError, ValueError) as e:
            logger.error('Failed to parse vehicle ID (session rejected?): %r', e)
            return False

    def _load_stored_session(self):
        """Load tokens from the session file. Returns True if it was usable."""
        if not os.path.exists(self.session_file):
            return False
        logger.info('Loading stored session from %s', self.session_file)
        try:
            self._session_mtime = os.path.getmtime(self.session_file)
            with open(self.session_file) as f:
                d = json.load(f)
            self.app_session_token = d['appSessionToken']
            self.user_session_token = d['userSessionToken']
            self.csrf_token = d['csrfToken']
            return True
        except (OSError, ValueError, KeyError, TypeError) as e:
            logger.error('Session file %s is unreadable: %r', self.session_file, e)
            return False

    def login(self):
        """Connect to Rivian. Never raises; returns True if a vehicle was found.

        Uses the stored session. A password login is tried only if Rivian
        actively rejects that session (not on a network error), and at most
        once per process, because on an MFA account each attempt can text a
        code to the owner (C-001).
        """
        try:
            self._load_stored_session()
            if self.init_user_info():
                self.auth_state = 'ok'
                return True
            if self._password_login_tried:
                self.auth_state = 'failed'
                return False
            if not self.config.rivian_pass:
                # No stored password (the normal setup): a re-auth is the
                # owner's OTP script, never a login from here.
                self.auth_state = 'needs_otp'
                logger.error('Stored Rivian session rejected and no password is '
                             'stored: run RivianSessionInitOTP.py. The bridge '
                             'picks up the new session at its next refresh.')
                return False
            self._password_login_tried = True
            logger.info('Stored session invalid — trying a password login (once)')
            result = self.init_session()
            if result == 'mfa':
                self.auth_state = 'needs_otp'
                logger.error('Rivian requires an MFA code: run RivianSessionInitOTP.py. '
                             'The bridge picks up the new session at its next '
                             'refresh, no restart needed.')
                return False
            if result is True and self.init_user_info():
                self._persist_session()
                self.auth_state = 'ok'
                return True
            self.auth_state = 'failed'
            logger.error('Rivian auth failed. Run RivianSessionInitOTP.py')
            return False
        except requests.RequestException as e:
            # Network not up yet (e.g. right after login): no password retry.
            self.auth_state = 'failed'
            logger.error('Cannot reach Rivian: %r — will retry', e)
            return False
        except Exception:
            self.auth_state = 'failed'
            logger.exception('Unexpected error connecting to Rivian — will retry')
            return False

    def session_file_changed(self):
        """True if the session file was rewritten (e.g. by
        RivianSessionInitOTP.py) since it was last loaded."""
        try:
            return os.path.getmtime(self.session_file) != self._session_mtime
        except OSError:
            return False

    def reconnect(self):
        """Retry with the stored session only — never a password login, so it
        is safe to call repeatedly. Picks up a session written by
        RivianSessionInitOTP.py without a restart."""
        try:
            if self._load_stored_session() and self.init_user_info():
                self.auth_state = 'ok'
                logger.info('Reconnected to Rivian')
                return True
        except requests.RequestException as e:
            logger.error('Cannot reach Rivian: %r — will retry', e)
        return False

    def _persist_session(self):
        with open(self.session_file, 'w') as f:
            json.dump({
                'appSessionToken': self.app_session_token,
                'userSessionToken': self.user_session_token,
                'csrfToken': self.csrf_token,
            }, f)
        os.chmod(self.session_file, 0o600)  # holds Rivian session tokens
        logger.info('Session persisted to %s', self.session_file)

    # ------------------------------------------------------------------
    # Vehicle state (EVCC vehicle plugin)
    # ------------------------------------------------------------------

    def refresh(self):
        """Fetch the latest vehicle state from Rivian cloud. Updates cached fields.

        Returns True only if new vehicle state was received, so callers can
        tell fresh data from a failed refresh (C-009).
        """
        if not self.vehicle_id:
            logger.error('No vehicle ID — cannot refresh')
            return False

        resp = self._post(self.GATEWAY_URL, {
            "operationName": "GetVehicleState",
            "variables": {"vehicleID": self.vehicle_id},
            "query": (
                "query GetVehicleState($vehicleID: String!) { "
                "vehicleState(id: $vehicleID) { "
                "__typename "
                "batteryLevel { __typename timeStamp value } "
                "chargerStatus { __typename timeStamp value } "
                "distanceToEmpty { __typename timeStamp value } "
                "serviceMode { __typename timeStamp value } "
                "} }"
            )
        })

        if 'UNAUTHENTICATED' in resp.text:
            # The session has expired (C-028). Shown as auth "expired" in
            # /health until a new session file is picked up.
            self.auth_state = 'expired'
        if resp.status_code != 200:
            logger.error('GetVehicleState failed: %s', resp.text)
            return False

        # GraphQL errors (e.g. UNAUTHENTICATED) can arrive as HTTP 200 with
        # data: null (C-002).
        state = ((resp.json() or {}).get('data') or {}).get('vehicleState') or {}
        self._note_service_mode(state.get('serviceMode'))
        if state.get('chargerStatus') is None and self.service_mode:
            logger.info('Vehicle in Service Mode since %s: Rivian withholds battery '
                        'and charger state until it ends', self.service_mode_since)
            return False
        if state.get('chargerStatus') is None:
            logger.warning('Vehicle state missing — session expired, API error '
                           'or service mode: %s', resp.text[:300])
            return False

        status = state['chargerStatus']
        self.battery_level = state['batteryLevel']['value']
        was_connected = self._connected(self.charging_status)
        self.charging_status = status['value']
        if self._connected(self.charging_status) and not was_connected:
            self.connected_at = monotonic()
        if self.charging_status == self.STATUS_CONNECTED_CHARGING:
            self.charged_since_enable = True
        self.charger_status_timestamp = status.get('timeStamp')

        dte = state.get('distanceToEmpty')
        if dte:
            self.distance_to_empty_km = round(dte['value'])

        logger.info('Refreshed: status=%s soc=%.1f%% range=%s km',
                    self.charging_status, self.battery_level, self.distance_to_empty_km)
        self.auth_state = 'ok'
        return True

    def _note_service_mode(self, field):
        """Track vehicleState.serviceMode. A missing field leaves it unchanged."""
        if not isinstance(field, dict) or field.get('value') is None:
            return
        on = field['value'] == 'on'
        if on and not self.service_mode:
            self.service_mode_since = field.get('timeStamp')
            logger.warning('Vehicle entered Service Mode (Rivian timestamp %s)',
                           self.service_mode_since)
        elif self.service_mode and not on:
            logger.info('Vehicle left Service Mode')
            self.service_mode_since = None
        self.service_mode = on

    @classmethod
    def _connected(cls, status):
        return status in (cls.STATUS_CONNECTED_CHARGING, cls.STATUS_CONNECTED_NO_CHARGE,
                          cls.STATUS_CONNECTED_NOT_CHARGING)

    def get_soc(self):
        return self.battery_level

    def get_evcc_status(self):
        """Map Rivian charger status → EVCC IEC 61851 char (A/B/C)."""
        if self.charging_status == self.STATUS_CONNECTED_CHARGING:
            return 'C'
        if self.charging_status in (
            self.STATUS_CONNECTED_NO_CHARGE,
            self.STATUS_CONNECTED_NOT_CHARGING,
        ):
            return 'B'
        return 'A'

    def get_range_km(self):
        return self.distance_to_empty_km

    def is_charging(self):
        return self.charging_status == self.STATUS_CONNECTED_CHARGING

    # ------------------------------------------------------------------
    # Charging schedule control (EVCC charger plugin)
    # ------------------------------------------------------------------

    def get_schedules(self):
        if not self.vehicle_id:
            return None                     # not connected to Rivian yet
        resp = self._post(self.GATEWAY_URL, {
            "operationName": "GetChargingSchedule",
            "variables": {"vehicleId": self.vehicle_id},
            "query": (
                "query GetChargingSchedule($vehicleId: String!) { "
                "getVehicle(id: $vehicleId) { "
                "chargingSchedules { startTime duration location { latitude longitude } "
                "amperage enabled weekDays } } }"
            )
        })
        if resp.status_code != 200:
            logger.error('GetChargingSchedule failed: HTTP %s', resp.status_code)
            return None
        payload = resp.json()
        if not isinstance(payload, dict) or payload.get('errors'):
            return None
        schedules = ((payload.get('data') or {}).get('getVehicle') or {}).get('chargingSchedules')
        if not isinstance(schedules, list) or not all(isinstance(s, dict) for s in schedules):
            return None
        for schedule in schedules:
            # Rivian may return weekdays in another order. Compare the same
            # set of days while retaining the other fields and other locations.
            days = schedule.get('weekDays')
            if not isinstance(days, list) or not all(d in self.WEEKDAYS for d in days):
                return None
            schedule['weekDays'] = sorted(days, key=self.WEEKDAYS.index)
        if len(schedules) == 1 and valid_location(schedules[0].get('location')):
            self.last_known_location = dict(schedules[0]['location'])
        return schedules

    WEEKDAYS = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')

    def _amps(self, schedule):
        if schedule is None:
            return 0
        if (schedule.get('enabled') is True and schedule.get('duration') == 1440
                and set(schedule.get('weekDays') or ()) == set(self.WEEKDAYS)):
            amps = schedule.get('amperage')
            return amps if type(amps) is int and self.AMPS_MIN <= amps <= self.AMPS_MAX else None
        return 0

    def _snapshot(self, state):
        """Select exactly one entry. Never adopt a different location after binding."""
        if not self.vehicle_id:
            raise ValueError("vehicle unavailable")
        schedules = self.get_schedules()
        if schedules is None:
            raise ValueError('schedule unavailable')
        if state:
            matches = [s for s in schedules if s.get('location') == state.location]
            if not schedules:
                return schedules, None
            if len(matches) != 1:
                raise ValueError('managed schedule missing or ambiguous')
            return schedules, matches[0]
        if len(schedules) > 1:
            raise ValueError('multiple locations or schedules before first EVCC command')
        return schedules, schedules[0] if schedules else None

    def _state(self):
        if not self.vehicle_id:
            raise ValueError('vehicle unavailable')
        return self.state_store.read(self.vehicle_id)

    @_schedule_locked
    def read_current_amps(self):
        try:
            state = self._state()
            _, observed = self._snapshot(state)
            if state and state.enabled is not None and observed != self._target(state, self.schedule_now()):
                self._check_after = 0
            return self._amps(observed)
        except (ValueError, TypeError, requests.RequestException):
            return None

    def get_current_amps(self):
        return self.read_current_amps() or 0

    def schedule_now(self):
        return datetime.now(self.config.schedule_timezone)

    @staticmethod
    def _park_start(now, minute):
        start = now.replace(hour=minute // 60, minute=minute % 60, second=0, microsecond=0)
        if now >= start + timedelta(hours=1):
            start += timedelta(days=1)
        return start if start.tzinfo else start.astimezone()

    def _target(self, state, now):
        return {
            'location': state.location,
            'enabled': True,
            'weekDays': list(self.WEEKDAYS),
            'amperage': state.amps if state.enabled else self.AMPS_PARK,
            'duration': 1440 if state.enabled else 60,
            'startTime': 0 if state.enabled else (1080 if now.hour < 12 else 360),
        }

    def _write_schedules(self, schedules):
        resp = self._post(self.GATEWAY_URL, {
            'operationName': 'SetChargingSchedule',
            'variables': {'vehicleId': self.vehicle_id, 'chargingSchedules': schedules},
            'query': (
                'mutation SetChargingSchedule($vehicleId: String!, '
                '$chargingSchedules: [InputChargingSchedule!]!) { '
                'setChargingSchedules(vehicleId: $vehicleId, '
                'chargingSchedules: $chargingSchedules) { success } }'
            ),
        })
        if resp.status_code != 200:
            return False
        body = resp.json()
        if not isinstance(body, dict):
            return False
        result = (body.get('data') or {}).get('setChargingSchedules')
        return not body.get('errors') and isinstance(result, dict) and result.get('success') is True

    def _sync(self, state, schedules, observed, now, *, explicit=False, force=False):
        target = self._target(state, now)
        if observed != target or force:
            if not explicit and observed not in state.issued and not (
                    state.pending and state.baseline == ([observed] if observed else [])):
                logger.warning('Schedule changed outside EVCC; waiting for explicit control')
                return False
            state.pending = True
            if explicit:
                state.baseline = [observed] if observed else []
            if target not in state.issued:
                state.issued.append(target)
            self.state_store.save(state)  # record possible late completion before sending
            updated = [target if entry is observed else entry for entry in schedules]
            if observed is None:
                updated.append(target)
            logger.info('Requesting schedule: enabled=%s amps=%d start=%d duration=%d',
                        state.enabled, target['amperage'], target['startTime'], target['duration'])
            if not self._write_schedules(updated):
                return False
            _, readback = self._snapshot(state)
            if readback != target:
                return False
        # Equality is also an explicit adoption/confirmation of an existing entry.
        if target not in state.issued:
            state.issued.append(target)
        deadline = None
        if not state.enabled:
            deadline = self._park_start(now, target['startTime']).isoformat()
        if state.pending or not state.confirmed_at or state.park_deadline != deadline:
            state.confirmed_at = now.astimezone().isoformat()
            state.pending = False
            state.baseline = None
            state.park_deadline = deadline
            self.state_store.save(state)
        return True

    @_schedule_locked
    def _command(self, *, enabled=None, amps=None):
        state = self._state()
        self._check_after = 0
        force = False
        if state:
            # Supersede an ambiguous older operation even if this read fails.
            force = state.pending and enabled is not None and enabled != state.enabled
            changed = ((amps is not None and amps != state.amps) or
                       (enabled is not None and enabled != state.enabled))
            if amps is not None:
                state.amps = amps
                if state.enabled is False:
                    if changed:
                        self.state_store.save(state)
                    return True
            if enabled is not None:
                state.enabled = enabled
            if changed:
                state.pending = state.enabled is not None
                self.state_store.save(state)
        try:
            schedules, observed = self._snapshot(state)
        except ValueError as exc:
            logger.warning('Cannot apply charging command: %s', exc)
            return False
        if state is None:
            location = (observed or {}).get('location') or self.last_known_location
            if not valid_location(location):
                return False
            current = self._amps(observed)
            if current is None:
                return False
            # A current setter while disabled stages the rate without claiming
            # or moving the driver's window. An explicit enable/disable claims it.
            initial_enabled = enabled if enabled is not None else (True if current else None)
            state = ChargeState(self.vehicle_id, location, initial_enabled,
                                amps or current or self.AMPS_MIN, pending=initial_enabled is not None)
        if state.enabled is None:
            if not self._amps(observed):
                self.state_store.save(state)
                return True
            # The driver/previous bridge may have opened the schedule since
            # the first staged limit. EVCC can now issue only a current setter.
            state.enabled = True
            state.pending = True
        ok = self._sync(state, schedules, observed, self.schedule_now(), explicit=True, force=force)
        if ok and state.enabled is False:
            self.enabled_at = None
            self._nudge_base = None
        elif ok and state.enabled and not self._amps(observed):
            # Off -> on: the car should start within minutes from here.
            self.enabled_at = monotonic()
            self.charged_since_enable = False
            self.nudges = 0
            self.last_nudge_at = None
            self._nudge_base = None
        return ok

    def start_ignored_seconds(self):
        """Seconds the car has sat plugged in and not charging since the bridge
        enabled charging, or 0 if that is not the situation."""
        if (self.enabled_at is None or self.charged_since_enable
                or self.charging_status not in (self.STATUS_CONNECTED_NO_CHARGE,
                                                self.STATUS_CONNECTED_NOT_CHARGING)):
            return 0
        return max(0, monotonic() - max(self.enabled_at, self.connected_at or 0))

    @_schedule_locked
    def nudge_if_ignored(self):
        """Re-send the schedule (amperage +-1 A) when a start is being ignored;
        put the amperage back once the car charges. True after a write, None if
        nothing was due, False if a write failed."""
        if self._nudge_base is not None and self.charged_since_enable:
            state = self._state()
            base, self._nudge_base = self._nudge_base, None
            if state and state.enabled and state.amps != base:
                logger.info('Nudge: car is charging - amperage back to %d A', base)
                return self._command(amps=base)
            return None
        ignored = self.start_ignored_seconds()
        if (ignored < self.NUDGE_AFTER_S or self.nudges >= self.NUDGE_MAX
                or (self.last_nudge_at is not None
                    and monotonic() - self.last_nudge_at < self.NUDGE_GAP_S)):
            return None
        state = self._state()
        if not state or not state.enabled:
            self.enabled_at = None
            return None
        if self._nudge_base is None:
            self._nudge_base = state.amps
        base = self._nudge_base
        if state.amps == base:
            amps = base - 1 if base > self.AMPS_MIN else base + 1
        else:
            amps = base
        self.nudges += 1
        self.last_nudge_at = monotonic()
        logger.warning('Nudge %d/%d: car plugged in but not charging %d min after enable - '
                       're-sending the schedule at %d A', self.nudges, self.NUDGE_MAX,
                       ignored // 60, amps)
        return self._command(amps=amps)

    def enable_charging(self, enabled):
        return self._command(enabled=enabled)

    def set_charge_amps(self, amps):
        amps = int(amps)
        if amps == 0:
            return self.enable_charging(False)
        return self._command(amps=max(self.AMPS_MIN, min(self.AMPS_MAX, amps)))

    @_schedule_locked
    def maintain_schedule(self):
        """Return True after a successful check, None when no check is due."""
        state = self._state()
        now = self.schedule_now()
        half_day = (now.date(), now.hour >= 12)
        if self._checked_half_day == half_day and monotonic() < self._check_after:
            return None
        schedules, observed = self._snapshot(state)
        if state and state.enabled is not None:
            if not self._sync(state, schedules, observed, now):
                self._check_after = 0
                return False
            if not state.enabled:
                logger.info('Window shifter: disable window moved to %s (verified)', state.park_deadline)
        if self._amps(observed) and (not state or state.enabled is not False):
            # Keep the success marker understood by the previous deploy script.
            logger.info('Window shifter: charging active in schedule')
        self._checked_half_day = half_day
        self._check_after = monotonic() + self.config.cache_ttl
        return True

    @_schedule_locked
    def schedule_health(self):
        state = None
        amps = None
        deadline = None
        now = self.schedule_now()
        try:
            state = self._state()
            deadline = state.park_deadline if state else None
            _, observed = self._snapshot(state)
            amps = self._amps(observed)
            status = 'ok' if amps is not None else 'unknown'
            if state and state.enabled is not None:
                if observed != self._target(state, now):
                    status = 'drift'
                    self._check_after = 0
                if state.pending:
                    status = 'pending'
            if (observed and observed.get('duration') == 60
                  and observed.get('startTime') in (360, 1080)
                  and observed.get('amperage') == self.AMPS_PARK
                  and observed.get('enabled') is True
                  and observed.get('weekDays') == list(self.WEEKDAYS)):
                if not state or state.enabled is None:
                    status = 'unmanaged_park'
                deadline = self._park_start(now, observed['startTime']).isoformat()
        except (OSError, ValueError, TypeError, AttributeError, requests.RequestException) as exc:
            logger.warning('Schedule health unavailable: %s', exc)
            status = 'unknown'
        return {
            'schedule_status': status,
            'desired_enabled': state.enabled if state else None,
            'desired_amps': state.amps if state else None,
            'schedule_pending': state.pending if state else False,
            'schedule_confirmed_at': state.confirmed_at if state else None,
            'park_window_at': deadline,
            'park_window_due': bool(deadline and datetime.fromisoformat(deadline).timestamp()
                                    <= now.timestamp()),
            'charger_current_amps': amps,
            'charger_enabled': amps >= self.AMPS_MIN if amps is not None else None,
        }

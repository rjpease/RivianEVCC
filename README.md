# Rivian EVCC Bridge

Connects a Rivian vehicle to [EVCC](https://evcc.io) when using a **Tesla Wall
Connector** (or any charger that EVCC cannot directly control for current
adjustment).

Because the Tesla Wall Connector has no third-party current-control API, EVCC
adjusts the Rivian's charging rate by updating the **Rivian charging-schedule
API** directly. The bridge therefore acts as both the EVCC **vehicle plugin**
(SoC / status / range) and the EVCC **charger plugin** (enable/disable /
set amps).

> **Warning:** Provided as-is, without guarantees. Rivian's API is unofficial
> and may change without notice.

> **AI assistance:** This project was built with [Claude](https://claude.ai) (Claude Code).
> If you run into issues, Claude can help debug them — share this README and
> describe the problem.

---

## Architecture

```
Rivian Cloud API  (GraphQL — polled every 5 min)
        │
        ▼
rivian_evcc_bridge  (HTTP :7071)
   │                    │
   │  /soc              │  /charger/enable
   │  /status           │  /charger/current   (POST — sets amps)
   │  /range            │  /charger/status
   │                    │  /charger/enabled
   ▼                    ▼
EVCC vehicle plugin   EVCC charger plugin
         │
         │  writes charging schedule back to Rivian API
         ▼
   Tesla Wall Connector  ──►  Rivian vehicle
```

EVCC handles all solar-surplus logic, charging modes, and the UI.
No separate automation script is needed.

---

## Quick start (macOS, EVCC installed via Homebrew)

### 1. Go to the project directory

```bash
cd ~/github/RivianEVCC
```

### 2. Set up credentials

```bash
cp rivian_bridge/config-example.json rivian_bridge/config.json
```

Edit `rivian_bridge/config.json` with your Rivian email. Don't store your password
there: `RivianSessionInitOTP.py` asks for it when you sign in, and on an MFA
account the bridge could never finish a password login on its own anyway.
Keep the file private with `chmod 600 rivian_bridge/config.json`.

```json
{
    "rivian-user": "your-email@example.com",
    "cache-ttl-seconds": 300,
    "bridge-port": 7071
}
```

### 3. Add your Rivian session tokens

Create `rivian_bridge/rivian-session.json` with your tokens:

```json
{
    "appSessionToken": "your-app-session-token",
    "userSessionToken": "your-user-session-token",
    "csrfToken": "your-csrf-token"
}
```

Or generate a fresh session via OTP (needs `config.json` filled in first):

```bash
pip3 install requests
python3 RivianSessionInitOTP.py
# Enter the code sent to your Rivian-registered email/phone
```

### 4. Test the bridge manually first

```bash
cd ~/github/RivianEVCC/rivian_bridge
pip3 install -r requirements.txt
python3 server.py
```

In another terminal:

```bash
curl http://localhost:7071/health
```

Expect a JSON response with `soc`, `evcc_status`, `range_km`, and charger info.
Once that works, stop the server (Ctrl-C) and proceed to install it as a service.

### 5. Install as a background service

```bash
cd ~/github/RivianEVCC
./install-mac.sh
```

This installs a LaunchAgent that starts the bridge at login and restarts it
automatically. Logs go to `~/Library/Logs/rivian-evcc-bridge/`.

### 6. Configure EVCC

Newer versions of EVCC store device configuration in a SQLite database
(`~/.evcc/evcc.db`) managed through the EVCC UI, rather than directly in
`evcc.yaml`. Use whichever method matches your setup.

#### Option A — EVCC UI (recommended for recent versions)

**Add the charger** (Devices → Chargers → Add → Custom):

```yaml
status:
  source: http
  uri: http://localhost:7071/charger/status

enabled:
  source: http
  uri: http://localhost:7071/charger/enabled
  cache: 55s   # < 60s; see evcc-ui-charger.yaml

maxcurrent:
  source: http
  uri: http://localhost:7071/charger/current
  method: POST
  body: '{{.maxcurrent}}'

enable:
  source: http
  uri: http://localhost:7071/charger/enable
  method: POST
  body: '{{.enable}}'
```

> **Note:** Do not include a `title:` key or a `chargers:` wrapper — the UI
> adds those itself. `setcurrent` is not a valid key; `maxcurrent` handles
> both reading and setting the current.

**Add the vehicle** (Devices → Vehicles → Add → Custom):

```yaml
title: Rivian
icon: car
capacity: 140 # kWh

soc:
  source: http
  uri: http://localhost:7071/soc

status:
  source: http
  uri: http://localhost:7071/status

range:
  source: http
  uri: http://localhost:7071/range
```

> **Note:** Do not include a `vehicles:` wrapper — paste only the body above.

**Add a loadpoint** (Devices → Loadpoints → Add), select the Rivian Bridge
charger and Rivian vehicle, and set:
- Min current: `8`
- Max current: `48`

#### Option B — evcc.yaml (older / manual installs)

Add the following to your `evcc.yaml`:

```yaml
chargers:
  - name: rivian-bridge
    type: custom
    status:
      source: http
      uri: http://localhost:7071/charger/status
    enabled:
      source: http
      uri: http://localhost:7071/charger/enabled
      cache: 55s   # < 60s; see evcc-ui-charger.yaml
    maxcurrent:
      source: http
      uri: http://localhost:7071/charger/current
      method: POST
      body: '{{.maxcurrent}}'
    enable:
      source: http
      uri: http://localhost:7071/charger/enable
      method: POST
      body: '{{.enable}}'

vehicles:
  - name: rivian
    type: custom
    title: Rivian
    icon: car
    capacity: 140
    soc:
      source: http
      uri: http://localhost:7071/soc
    status:
      source: http
      uri: http://localhost:7071/status
    range:
      source: http
      uri: http://localhost:7071/range

loadpoints:
  - title: Garage
    charger: rivian-bridge
    vehicle: rivian
    mincurrent: 8
    maxcurrent: 48
```

Then restart EVCC:

```bash
brew services restart evcc
```

---

## How current control works

EVCC can set the current limit before it enables the charger. The bridge keeps the requested limit (8–48 A) and charging permission separately.

| EVCC command | Bridge behavior |
|---|---|
| Positive `maxcurrent` while disabled | Save the rate for the next enable. Leave the vehicle schedule in place. |
| Enable, or change rate while enabled | Permit charging from midnight for 1,440 minutes every day at the requested rate. |
| Disable, or set current to zero | Permit one hour at 8 A each day. Before noon the bridge parks that hour at 18:00. From noon onward it parks it at 06:00. |

Set the optional `schedule-timezone` in `config.json` to the IANA zone at the charging location (for example, `America/Chicago`). The default is the bridge host's local time. The worker checks for noon and midnight every minute. If the host or Rivian stays unavailable until the parked hour, the vehicle can charge during it.

### Ownership and upgrades

The first explicit enable/disable claims the sole schedule location. A current change on an already enabled all-day schedule also claims it. Start with one unambiguous schedule with coordinates. Once bound, the bridge preserves entries for other locations and refuses ambiguous matches. EVCC controls issued settings at the managed location. A driver edit that differs from those settings suspends automatic writes until a new explicit control command. An app edit that exactly matches a previously issued setting is indistinguishable from a delayed Rivian write and can be reconciled. The bridge does not restore a driver's original schedule.

The writable `charge-state/` directory beside the session file holds one atomic intent record per vehicle. Compose persists it in the `charging-state` volume. Run one bridge writer per vehicle. On upgrade from a version without intent records, an existing 06:00 or 18:00 bridge-shaped window appears in health as `unmanaged_park`. **If you want charging to remain disabled, send an explicit local disable before that hour.** This verifies the location and starts automatic window maintenance. When upgrading with the old deploy script, deploy while the all-day schedule is active or issue the intended disable during the new process's verification period.

### Confirmation and health

A changed schedule returns HTTP 204 after Rivian replies with explicit success and a readback matches the managed entry. An already matching entry also returns 204. For a current limit staged while disabled, 204 confirms local persistence. A timeout or failed confirmation returns 502. The worker verifies the latest intent after restart, on each half-day change, and periodically between changes. An enabled/current poll that detects drift brings verification forward to the next worker tick. Plain EVCC requests have no sequence number. A retransmitted old POST arriving after a newer command is treated as a new command.

`/health` exposes `desired_enabled`, `desired_amps`, the observed `charger_enabled` and `charger_current_amps`, and the vehicle's `rivian_charging_status` with its source `charger_status_timestamp`. A vehicle may be enabled while unplugged or at its charge limit. Monitor `schedule_status` for `unknown`, `pending`, `drift`, or `unmanaged_park`. `schedule_confirmed_at` records the last confirmed change and `park_window_at` is the observed parked hour, or the last confirmed deadline while reads fail. `park_window_due` indicates that the reported deadline has arrived. The existing `stale` field tracks the age of the last successful telemetry fetch.

**Service Mode (2026-12-17).** While the vehicle is in Rivian Service Mode, `vehicleState` returns no battery level or charger status (the session is fine). The bridge reads `serviceMode` alongside them; once the data goes stale, `/health` reports `"status": "service_mode"` with `service_mode: true` and `service_mode_since` (Rivian's timestamp) instead of `"status": "stale"`, and the 503s from the data endpoints say Service Mode rather than an expired session. Don't re-run `RivianSessionInitOTP.py` for it; the bridge recovers at the first refresh after Service Mode ends. `deploy.sh` cannot verify a deploy during Service Mode (the new process starts stale), so deploy after it ends.

### Ignored starts

A schedule write normally starts a plugged-in car within 1–5 minutes, but a sleeping car can miss it for an hour or more. If the bridge switched charging from off to on, the car is plugged in, and it has not charged since, the background refresh re-sends the schedule with the amperage moved by 1 A (an identical write would be skipped). It waits 10 minutes, then nudges at most 3 times, 15 minutes apart, alternating between the rate and 1 A below it (above it at 8 A). Once the car charges, the rate is put back. A car that charged and then stopped at its own limit is never nudged. `/health` reports `start_ignored_minutes` and `start_nudges`.

## EVCC status codes

| Rivian charger state                  | Bridge returns | Meaning           |
|---------------------------------------|----------------|-------------------|
| `chrgr_sts_connected_charging`        | C              | Charging          |
| `chrgr_sts_connected_no_chrg`         | B              | Connected, idle   |
| `chrgr_sts_connected_not_charging`    | B              | Connected, idle   |
| anything else / not connected         | A              | Not connected     |

---

## Managing the bridge service

```bash
# View logs
tail -f ~/Library/Logs/rivian-evcc-bridge/bridge.log

# Stop
launchctl unload ~/Library/LaunchAgents/com.rivian.evcc.bridge.plist

# Start
launchctl load ~/Library/LaunchAgents/com.rivian.evcc.bridge.plist

# Remove
launchctl unload ~/Library/LaunchAgents/com.rivian.evcc.bridge.plist
rm ~/Library/LaunchAgents/com.rivian.evcc.bridge.plist
```

## Deploying updates

Merge changes into `main` on GitHub, then run this from the live checkout (the folder the LaunchAgent runs):

```bash
./deploy.sh --check   # pre-flight only: shows what would deploy, changes nothing
./deploy.sh           # fast-forward to origin/main, restart, verify, roll back on failure
```

`deploy.sh` refuses to run unless the checkout is on `main` with no local edits and `origin/main` is a fast-forward. It also refuses outside 12:05–23:45: a restart before noon parks the charging window at 18:00 until the noon flip, and one near midnight could collide with the midnight flip.

After restarting it waits for the bridge's start-up line, a successful first window-shifter tick, and `/health` reporting `"stale": false`. If any of those fail, it restores the previous commit and restarts on it. Every run is recorded in `~/Library/Logs/rivian-evcc-bridge/deploy.log`.

## Running manually (no LaunchAgent)

```bash
cd ~/github/RivianEVCC/rivian_bridge
pip3 install -r requirements.txt
python3 server.py
```

---

## Running the tests

The test suite is fully offline — it stubs the Rivian GraphQL gateway and
refuses any real outbound request, so it never contacts Rivian and never
touches a vehicle.

```bash
cd ~/github/RivianEVCC
python3 -m venv .venv && source .venv/bin/activate
pip install -r rivian_bridge/requirements.txt -r requirements-dev.txt
pytest
```

Tests carry markers so you can target them:

```bash
pytest -m charging   # anything that touches charging control
pytest -m defect     # tests pinning known-wrong behaviour
```

Most tests assert the **current** behaviour on purpose. Those marked `defect`
document a known bug and are expected to fail when that bug is fixed — update
them deliberately as part of the fix rather than adjusting them to pass.

---

## Troubleshooting

### EVCC fails to start: `cannot create circuit: missing name`

This can happen if the EVCC UI previously saved a loadpoint with a `circuit`
reference into the `settings` table. Check for it and remove it:

```bash
sqlite3 ~/.evcc/evcc.db "SELECT * FROM settings WHERE key='circuits';"
sqlite3 ~/.evcc/evcc.db "DELETE FROM settings WHERE key='circuits';"
```

Also check for DB loadpoints with an empty `circuit` field:

```bash
sqlite3 ~/.evcc/evcc.db "SELECT id, value FROM configs WHERE value LIKE '%circuit%';"
# If any rows have "circuit":"", remove the key:
sqlite3 ~/.evcc/evcc.db "UPDATE configs SET value = json_remove(value, '$.circuit') WHERE id=<id>;"
```

### EVCC UI charger config rejected: `invalid keys: setcurrent, title`

- Do not use `setcurrent` — use `maxcurrent` with a `method: POST` and
  `body: '{{.maxcurrent}}'` to handle both reading and setting.
- Do not include `title:` in the charger body — set the name in the UI field.

### EVCC UI vehicle config rejected: `invalid keys: vehicles`

Do not paste the `vehicles:` wrapper. Paste only the vehicle body directly
into the UI text area.

---

## Files

```
~/github/RivianEVCC/
├── rivian_bridge/
│   ├── server.py              HTTP bridge (Flask) — vehicle + charger endpoints
│   ├── rivian_api.py          Rivian GraphQL client (read + schedule control)
│   ├── config.py              Config loader
│   ├── config-example.json    → copy to config.json and fill in
│   ├── rivian-session.json    (generated — gitignored)
│   └── requirements.txt
├── tests/                     Offline regression suite (see "Running the tests")
├── RivianSessionInitOTP.py    One-time 2FA auth (run from project root)
├── install-mac.sh             macOS LaunchAgent installer
├── evcc-vehicle-config.yaml   evcc.yaml snippet for YAML-based installs
├── evcc-ui-charger.yaml       Charger config snippet for EVCC UI
├── evcc-ui-vehicle.yaml       Vehicle config snippet for EVCC UI
├── requirements-dev.txt       Test-only dependencies
├── pyproject.toml             pytest configuration
├── Dockerfile                 For Docker-based deployment
├── .dockerignore              Keeps credentials out of image layers
└── docker-compose.yml
```

---

## Credits

- [rivian-charging-automation](https://github.com/ostap-korkuna/rivian-charging-automation) by ostap-korkuna — Rivian API implementation this is based on
- [kaedenbrinkman/rivian-api](https://github.com/kaedenbrinkman/rivian-api) — Rivian API documentation
- [evcc-io/evcc](https://github.com/evcc-io/evcc) — solar charging controller

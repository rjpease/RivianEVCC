import json
from zoneinfo import ZoneInfo


class Config:
    def __init__(self, config_file='config.json'):
        with open(config_file) as f:
            data = json.load(f)
        self.rivian_user = data['rivian-user']
        # Optional. Leave it out (the default): an MFA account's password login
        # can only end in a texted code, and a stored password is a secret on disk.
        self.rivian_pass = data.get('rivian-pass') or ''
        # How often (seconds) to re-fetch vehicle data from Rivian API.
        # EVCC will also cache based on its own 'cache' setting.
        self.cache_ttl = int(data.get('cache-ttl-seconds', 300))
        if self.cache_ttl <= 0:
            raise ValueError('cache-ttl-seconds must be positive')
        # Port the HTTP bridge listens on
        self.port = int(data.get('bridge-port', 7071))
        zone = data.get('schedule-timezone')
        self.schedule_timezone = ZoneInfo(zone) if zone else None

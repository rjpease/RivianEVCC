"""Durable EVCC intent for one vehicle. The schedule lock protects all access."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def valid_location(location):
    if not isinstance(location, dict):
        return False
    lat, lon = location.get('latitude'), location.get('longitude')
    return (type(lat) in (int, float) and -90 <= lat <= 90 and
            type(lon) in (int, float) and -180 <= lon <= 180)


@dataclass
class ChargeState:
    vehicle: str
    location: dict
    enabled: bool | None
    amps: int
    pending: bool = False
    # Previously issued settings can reappear after an ambiguous upstream write.
    # Only settings in this bounded set may be repaired without a new command.
    issued: list = field(default_factory=list)
    baseline: list | None = None
    confirmed_at: str | None = None
    park_deadline: str | None = None


class StateStore:
    def __init__(self, directory):
        self.directory = Path(directory)

    def path(self, vehicle):
        name = sha256(vehicle.encode()).hexdigest()
        return self.directory / (name + '.json')

    def read(self, vehicle):
        try:
            with self.path(vehicle).open() as source:
                state = ChargeState(**json.load(source))
        except FileNotFoundError:
            return None
        if (state.vehicle != vehicle or not valid_location(state.location)
                or (state.enabled is not None and type(state.enabled) is not bool)
                or type(state.amps) is not int or not 8 <= state.amps <= 48
                or type(state.pending) is not bool or not isinstance(state.issued, list)):
            raise ValueError('invalid saved charging intent')
        for stamp in (state.park_deadline, state.confirmed_at):
            if stamp is not None and datetime.fromisoformat(stamp).tzinfo is None:
                raise ValueError('saved charging timestamp has no time zone')
        return state

    def save(self, state):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(mode='w', dir=self.directory, delete=False) as tmp:
            try:
                json.dump(asdict(state), tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp.close()
                os.replace(tmp.name, self.path(state.vehicle))
                directory = os.open(self.directory, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                Path(tmp.name).unlink(missing_ok=True)

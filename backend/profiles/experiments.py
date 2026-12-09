"""Checksummed, atomic experiment records in the local profile store."""

import re
from uuid import uuid4

from .store import ProfileCorruptError, ProfileError, _atomic_write, _checksum, _encode, _read_json


class ExperimentStore:
    def __init__(self, profiles):
        self.profiles = profiles
        self.directory = profiles.root / "experiments"

    def _path(self, experiment_id):
        if not isinstance(experiment_id, str) or not re.fullmatch(r"[0-9a-f]{32}", experiment_id):
            raise ProfileError("Invalid experiment ID.")
        return self.directory / f"{experiment_id}.json"

    def _write(self, path, record):
        _atomic_write(path, _encode({"document": record, "sha256": _checksum(_encode(record))}))

    def create(self, record):
        with self.profiles._write_lock():
            record = {**record, "id": uuid4().hex, "schema_version": "1.0"}
            path = self._path(record["id"])
            if path.exists():
                raise ProfileError("Experiment ID already exists.")
            self._write(path, record)
        return record

    def checkpoint(self, record):
        path = self._path(record["id"])
        with self.profiles._write_lock():
            previous = self.load(record["id"])
            if previous["status"] != "running" or len(record["pairs"]) < len(previous["pairs"]):
                raise ProfileError("Cannot overwrite a finished experiment or remove its completed pairs.")
            self._write(path, record)

    def load(self, experiment_id):
        path = self._path(experiment_id)
        # Serialize the short file read with checkpoint replacement on Windows.
        with self.profiles._write_lock():
            envelope = _read_json(path)
        record = envelope.get("document")
        if (not isinstance(record, dict) or record.get("id") != experiment_id or record.get("schema_version") != "1.0"
                or envelope.get("sha256") != _checksum(_encode(record))):
            raise ProfileCorruptError(f"Experiment {experiment_id} failed identity or checksum verification.")
        return record

    def history(self):
        for path in self.directory.glob("*.json"):
            try:
                yield self.load(path.stem)
            except ProfileError as error:
                yield {"id": path.stem, "status": "damaged", "created_at": "", "error": str(error)}

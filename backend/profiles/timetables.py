"""Immutable timetable snapshots kept beside their university/term profile."""

import re
from uuid import uuid4

from .store import ProfileCorruptError, ProfileError, _atomic_write, _checksum, _encode, _read_json, utc_now


class TimetableStore:
    def __init__(self, profiles):
        self.profiles = profiles

    def _directory(self, profile_id):
        return self.profiles._profile_directory(profile_id) / "timetables"

    @staticmethod
    def summary(document):
        return {key: document[key] for key in (
            "id", "label", "revision", "parent_id", "saved_at", "profile_id", "profile_revision", "algorithm",
        )}

    def load(self, profile_id, timetable_id):
        if not isinstance(timetable_id, str) or not re.fullmatch(r"[0-9a-f]{32}", timetable_id):
            raise ProfileError("Invalid timetable revision ID")
        path = self._directory(profile_id) / f"{timetable_id}.json"
        envelope = _read_json(path)
        document = envelope.get("document")
        if not isinstance(document, dict) or envelope.get("sha256") != _checksum(_encode(document)):
            raise ProfileCorruptError(f"Timetable revision {timetable_id} failed checksum verification.")
        if (
            document.get("storage_version") != "1.0" or document.get("id") != timetable_id
            or document.get("profile_id") != profile_id
        ):
            raise ProfileCorruptError(f"Timetable revision {timetable_id} does not match this profile.")
        return document

    def list(self, profile_id):
        revisions = []
        for path in self._directory(profile_id).glob("*.json"):
            try:
                revisions.append(self.summary(self.load(profile_id, path.stem)))
            except ProfileError as error:
                revisions.append({"id": path.stem, "label": f"Unreadable revision: {error}", "damaged": True})
        return sorted(revisions, key=lambda row: (row.get("saved_at", ""), row["id"]), reverse=True)

    def save(self, result, label):
        if result.get("status") != "COMPLETE" or result["validation"]["hard_violation_count"]:
            raise ProfileError("Only a complete, feasible timetable can be saved.")
        if not isinstance(label, str) or not label.strip() or len(label.strip()) > 100:
            raise ProfileError("Enter a revision name of 1–100 characters.")
        profile_id = result["profile_id"]
        with self.profiles._write_lock():
            self.profiles.get_profile(profile_id)
            parent_id = result.get("parent_id")
            parent = self.load(profile_id, parent_id) if parent_id is not None else None
            document = {
                **result, "storage_version": "1.0", "id": uuid4().hex, "label": label.strip(),
                "revision": parent["revision"] + 1 if parent else 1, "saved_at": utc_now(),
            }
            envelope = {"document": document, "sha256": _checksum(_encode(document))}
            _atomic_write(self._directory(profile_id) / f"{document['id']}.json", _encode(envelope))
        return document

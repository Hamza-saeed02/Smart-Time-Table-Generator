"""Local JSON profiles with validated revision bundles and atomic activation."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import NamedTemporaryFile
from threading import RLock
from uuid import uuid4

from backend.adapters.bahria import legacy_to_canonical, upgrade_saved_dataset
from backend.scheduler.curriculum import CurriculumRoadmap, get_semester, roadmap_from_document
from backend.scheduler.inputs import SchedulingInputs, build_inputs_from_profile
from backend.scheduler.schema import (
    SchemaError,
    validate_canonical_dataset,
    validate_policies,
)


PROFILE_SCHEMA_VERSION = "1.1"
LEGACY_PROFILE_SCHEMA_VERSION = "1.0"
APP_STATE_SCHEMA_VERSION = "1.0"
IMPORT_SCHEMA_VERSION = "1.0"

PROFILE_FILE = "profile.json"
DATASET_FILE = "dataset.json"
CURRICULUM_FILE = "curriculum.json"
POLICIES_FILE = "policies.json"
IMPORT_FILE = "import.json"
APP_STATE_FILE = "app-state.json"
REVISIONS_DIR = "revisions"

_PROFILE_FILES = {
    "dataset": DATASET_FILE,
    "curriculum": CURRICULUM_FILE,
    "policies": POLICIES_FILE,
    "import": IMPORT_FILE,
}
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_BUNDLE_NAME = re.compile(r"r([1-9][0-9]*)-[0-9a-f]{32}")


class ProfileError(Exception):
    """Base class for profile-store failures."""


class ProfileNotFoundError(ProfileError):
    pass


class ProfileExistsError(ProfileError):
    pass


class ProtectedProfileError(ProfileError):
    pass


class ProfileCorruptError(ProfileError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _slug(value: str, label: str) -> str:
    if not isinstance(value, str) or not _SLUG.fullmatch(value):
        raise ProfileError(
            f"Invalid {label} {value!r}; use lower-case letters, digits, and hyphens."
        )
    return value


def parse_profile_id(profile_id: str) -> tuple[str, str]:
    """Split ``institution/term`` and reject unsafe path segments."""
    if not isinstance(profile_id, str) or profile_id.count("/") != 1:
        raise ProfileError(f"Invalid profile id {profile_id!r}; expected 'institution/term'.")
    institution_id, term_id = profile_id.split("/")
    return _slug(institution_id, "institution id"), _slug(term_id, "term id")


def _encode(document: Mapping) -> bytes:
    return (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _checksum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _sync_directory(path: Path) -> None:
    """Flush directory entries on platforms that expose directory fsync."""
    if os.name == "posix":
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _decode_json(data: bytes, path: Path) -> dict:
    try:
        document = json.loads(data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ProfileCorruptError(f"Profile file is not valid UTF-8 JSON: {path} ({error})") from error
    if not isinstance(document, dict):
        raise ProfileCorruptError(f"Profile file must contain a JSON object: {path}")
    return document


def _read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError as error:
        raise ProfileNotFoundError(f"Missing profile file: {path}") from error
    except OSError as error:
        raise ProfileCorruptError(f"Cannot read profile file {path}: {error}") from error


def _read_json(path: Path) -> dict:
    return _decode_json(_read_bytes(path), path)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _serialized(method):
    @wraps(method)
    def call(store, *args, **kwargs):
        with store._write_lock():
            return method(store, *args, **kwargs)

    return call


@dataclass(frozen=True)
class ProfileSummary:
    profile_id: str
    institution_id: str
    institution_name: str
    term_id: str
    term_label: str
    programmes: tuple[str, ...]
    curriculum_versions: tuple[str, ...]
    revision: int
    is_default: bool
    saved_at: str
    directory: Path


@dataclass(frozen=True)
class LoadedProfile:
    """A validated profile with its canonical documents and engine inputs."""

    profile: Mapping
    dataset: Mapping
    policies: Mapping
    curriculum: Mapping
    import_record: Mapping
    directory: Path

    @property
    def profile_id(self) -> str:
        return self.profile["profile_id"]

    @property
    def institution(self) -> Mapping:
        return self.profile["institution"]

    @property
    def term(self) -> Mapping:
        return self.profile["term"]

    @property
    def programmes(self) -> tuple[str, ...]:
        return tuple(self.profile.get("programmes", ()))

    @property
    def curriculum_versions(self) -> tuple[str, ...]:
        return tuple(self.profile.get("curriculum_versions", ()))

    @property
    def is_default(self) -> bool:
        return bool(self.profile.get("is_default"))

    @property
    def revision(self) -> int:
        return int(self.profile.get("revision", 1))

    def scheduling_inputs(self, **overrides) -> SchedulingInputs:
        return build_inputs_from_profile(self.dataset, self.policies, **overrides)

    def roadmap(self) -> CurriculumRoadmap:
        return roadmap_from_document(self.curriculum)

    def groups(
        self,
        programme_id: str | None = None,
        semester: int | None = None,
    ) -> tuple[Mapping, ...]:
        rows = []
        for group in self.dataset.get("groups", ()):
            if programme_id is not None and group.get("programme_id") != programme_id:
                continue
            if semester is not None and group.get("semester") != semester:
                continue
            rows.append(group)
        return tuple(rows)

    def summary(self) -> ProfileSummary:
        return _summary(self.profile, self.directory)


def _summary(profile: Mapping, directory: Path) -> ProfileSummary:
    return ProfileSummary(
        profile_id=profile["profile_id"],
        institution_id=profile["institution"]["id"],
        institution_name=profile["institution"]["name"],
        term_id=profile["term"]["id"],
        term_label=profile["term"]["label"],
        programmes=tuple(profile.get("programmes", ())),
        curriculum_versions=tuple(profile.get("curriculum_versions", ())),
        revision=int(profile.get("revision", 1)),
        is_default=bool(profile.get("is_default")),
        saved_at=profile.get("saved_at", ""),
        directory=directory,
    )


def _derive_programmes(dataset: Mapping) -> list[str]:
    seen = {
        group["programme_id"]
        for group in dataset.get("groups", ())
        if group.get("programme_id")
    }
    return sorted(seen)


def _derive_curriculum_versions(curriculum: Mapping | None) -> list[str]:
    versions = set()
    for programme in (curriculum or {}).get("programmes", ()):
        for version in programme.get("versions", ()):
            if version.get("id"):
                versions.add(version["id"])
    return sorted(versions)


def _required_component_types(dataset: Mapping) -> set[str]:
    """Component types that actually have a contact plan to schedule."""
    return {
        offering["component_type"]
        for offering in dataset.get("offerings", ())
        if offering.get("sessions") and not offering.get("unresolved_reason")
    }


def _record_revision(record: Mapping, revision: int, saved_at: str, note: str) -> dict:
    revisions = [*record.get("revisions", ()), {"revision": revision, "saved_at": saved_at, "note": note}]
    return {**record, "revisions": revisions}


def _validate_documents(profile_id: str, documents: Mapping) -> None:
    dataset = documents["dataset"]
    policies = documents["policies"]
    curriculum = documents["curriculum"]
    validate_canonical_dataset(dataset)
    institution_id, term_id = parse_profile_id(profile_id)
    for field, expected in (("institution", institution_id), ("term", term_id)):
        if dataset[field]["id"] != expected:
            raise SchemaError(f"dataset.{field}.id: must match the profile ID ({expected!r})")
    validate_policies(policies, component_types=_required_component_types(dataset))
    if not isinstance(curriculum, Mapping):
        raise SchemaError("curriculum: must be an object")
    if curriculum.get("schema_version") != "1.0":
        raise SchemaError("curriculum.schema_version: expected '1.0'")
    if curriculum.get("term_id") != term_id:
        raise SchemaError(f"curriculum.term_id: must match the profile and dataset term ID ({term_id!r})")
    if "institution_id" in curriculum and curriculum["institution_id"] != institution_id:
        raise SchemaError(f"curriculum.institution_id: must match the profile institution ID ({institution_id!r})")

    try:
        roadmap = roadmap_from_document(curriculum)
    except KeyError as error:
        raise SchemaError(f"curriculum: missing required field {error.args[0]!r}") from error
    except (AttributeError, TypeError, ValueError) as error:
        raise SchemaError(f"curriculum: {error}") from error
    if roadmap.programmes:
        for index, group in enumerate(dataset["groups"]):
            version_id = group.get("curriculum_version_id")
            if version_id is None:
                continue
            try:
                get_semester(roadmap, group.get("programme_id"), version_id, group["semester"])
            except ValueError as error:
                raise SchemaError(f"dataset.groups[{index}]: {error}") from error

    try:
        build_inputs_from_profile(dataset, policies)
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise SchemaError(f"scheduling inputs: {error}") from error

    record = documents["import"]
    if not isinstance(record, Mapping) or record.get("schema_version") != IMPORT_SCHEMA_VERSION:
        raise SchemaError(f"import.json: expected an object with schema version {IMPORT_SCHEMA_VERSION!r}")
    if not isinstance(record.get("revisions", []), list):
        raise SchemaError("import.json.revisions: must be an array")


def _validate_manifest(profile_id: str, profile: Mapping) -> None:
    institution_id, term_id = parse_profile_id(profile_id)
    if profile.get("profile_id") != profile_id:
        raise SchemaError(f"profile_id: expected {profile_id!r}")
    if profile.get("schema_version") not in (PROFILE_SCHEMA_VERSION, LEGACY_PROFILE_SCHEMA_VERSION):
        raise SchemaError(f"schema_version: unsupported profile version {profile.get('schema_version')!r}")
    for key, expected, label in (("institution", institution_id, "name"), ("term", term_id, "label")):
        identity = profile.get(key)
        if not isinstance(identity, Mapping) or identity.get("id") != expected:
            raise SchemaError(f"profile.{key}.id: must match the profile ID ({expected!r})")
        if not isinstance(identity.get(label), str) or not identity[label]:
            raise SchemaError(f"profile.{key}.{label}: must be a non-empty string")
    revision = profile.get("revision")
    if type(revision) is not int or revision < 1:
        raise SchemaError("profile.revision: must be a positive integer")
    if type(profile.get("is_default")) is not bool:
        raise SchemaError("profile.is_default: must be a boolean")
    if not isinstance(profile.get("saved_at"), str) or not profile["saved_at"]:
        raise SchemaError("profile.saved_at: must be a non-empty string")
    for key in ("programmes", "curriculum_versions"):
        values = profile.get(key)
        if not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values):
            raise SchemaError(f"profile.{key}: must be an array of non-empty strings")
    for field in ("files", "checksums"):
        values = profile.get(field)
        if not isinstance(values, Mapping) or set(values) != set(_PROFILE_FILES):
            raise SchemaError(f"profile.{field}: must contain all four profile payload entries")

    # All files must belong to the same bundle (or the original flat layout).
    filename = profile["files"]["dataset"]
    parent = filename.rpartition("/")[0] if isinstance(filename, str) else ""
    if parent:
        prefix, _, bundle = parent.partition("/")
        match = _BUNDLE_NAME.fullmatch(bundle)
        if prefix != REVISIONS_DIR or match is None or int(match[1]) != revision:
            raise SchemaError("profile.files: invalid revision directory")
    for key, name in _PROFILE_FILES.items():
        expected = f"{parent}/{name}" if parent else name
        if profile["files"][key] != expected:
            raise SchemaError(f"profile.files.{key}: must refer to {name} in the same revision bundle")
        checksum = profile["checksums"][key]
        if not isinstance(checksum, str) or re.fullmatch(r"[0-9a-f]{64}", checksum) is None:
            raise SchemaError(f"profile.checksums.{key}: expected a SHA-256 checksum")


class ProfileStore:
    """Read and write saved profiles under a single ``profiles/`` directory."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.state_path = self.root / APP_STATE_FILE
        self._thread_lock = RLock()
        self._writing = False

    @contextmanager
    def _write_lock(self):
        """Serialize mutations across threads and processes. The OS releases the file lock on exit."""
        with self._thread_lock:
            if self._writing:
                yield
                return
            self.root.mkdir(parents=True, exist_ok=True)
            with (self.root / ".write.lock").open("a+b") as handle:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle, fcntl.LOCK_EX)
                self._writing = True
                try:
                    yield
                finally:
                    self._writing = False

    # -- paths ---------------------------------------------------------

    def _profile_directory(self, profile_id: str) -> Path:
        institution_id, term_id = parse_profile_id(profile_id)
        return self.root / institution_id / "terms" / term_id

    def _profile_directories(self) -> list[Path]:
        if not self.root.exists():
            return []
        return sorted(
            path for path in self.root.glob("*/terms/*/" + PROFILE_FILE)
        )

    # -- initialization and app state ---------------------------------

    @_serialized
    def initialize(
        self,
        *,
        seed_default: bool = True,
        seed_sources: Mapping[str, Path] | None = None,
    ) -> None:
        """Create the store and, when empty, materialize the shipped default."""
        saved_revisions = self.root.glob(f"*/terms/*/{REVISIONS_DIR}/[0-9]*.json")
        if seed_default and not self._profile_directories() and not any(saved_revisions):
            self.seed_default_bahria(seed_sources)
        self._ensure_state()

    def app_state(self) -> dict:
        if self.state_path.exists():
            return _read_json(self.state_path)
        return {
            "schema_version": APP_STATE_SCHEMA_VERSION,
            "active_profile_id": None,
            "last_selection": None,
            "selections": {},
        }

    def _write_state(self, state: Mapping) -> None:
        _atomic_write(self.state_path, _encode(state))

    def _ensure_state(self) -> None:
        state = self.app_state()
        changed = False
        profiles = self.list_profiles()
        active = state.get("active_profile_id")
        by_id = {profile.profile_id: profile for profile in profiles}
        if isinstance(active, str) and active not in by_id:
            try:
                missing = self._profile_directory(active)
            except ProfileError:
                pass
            else:
                if self._archived_manifests(missing):
                    # Keep the selection until the missing manifest is recovered.
                    return
        if not profiles:
            if active is not None:
                state["active_profile_id"] = None
                changed = True
            if changed:
                self._write_state(state)
            return
        if not isinstance(active, str) or active not in by_id:
            default = next((profile for profile in profiles if profile.is_default), profiles[0])
            state["active_profile_id"] = default.profile_id
            changed = True
        if state.get("schema_version") != APP_STATE_SCHEMA_VERSION:
            state["schema_version"] = APP_STATE_SCHEMA_VERSION
            changed = True
        if changed:
            self._write_state(state)

    @_serialized
    def active_profile_id(self) -> str | None:
        self._ensure_state()
        return self.app_state().get("active_profile_id")

    def last_selection(self, profile_id: str | None = None) -> dict | None:
        state = self.app_state()
        selection = state.get("last_selection")
        if selection is None:
            return None
        if profile_id is not None and selection.get("profile_id") != profile_id:
            selections = state.get("selections") or {}
            return selections.get(profile_id)
        return selection

    # -- listing and loading ------------------------------------------

    def list_profiles(self) -> tuple[ProfileSummary, ...]:
        summaries = []
        for profile_path in self._profile_directories():
            profile_id = f"{profile_path.parents[2].name}/{profile_path.parent.name}"
            profile = self.get_profile(profile_id)
            summaries.append(_summary(profile, profile_path.parent))
        return tuple(sorted(summaries, key=lambda summary: summary.profile_id))

    def get_profile(self, profile_id: str) -> dict:
        path = self._profile_directory(profile_id) / PROFILE_FILE
        if not path.exists():
            raise ProfileNotFoundError(f"No saved profile {profile_id!r} under {self.root}.")
        profile = _read_json(path)
        try:
            _validate_manifest(profile_id, profile)
        except SchemaError as error:
            raise ProfileCorruptError(f"Profile {profile_id!r} has an invalid manifest: {error}") from error
        return profile

    def load(self, profile_id: str) -> LoadedProfile:
        """Load and fully validate one saved profile."""
        directory = self._profile_directory(profile_id)
        return self._load_revision(profile_id, directory, self.get_profile(profile_id))

    def _load_revision(self, profile_id: str, directory: Path, profile: dict) -> LoadedProfile:
        """Validate a complete revision without consulting or changing the active pointer."""
        documents = {}
        try:
            _validate_manifest(profile_id, profile)
            for logical, name in profile["files"].items():
                path = directory / name
                data = _read_bytes(path)
                if _checksum(data) != profile["checksums"][logical]:
                    raise SchemaError(f"{name}: checksum mismatch")
                documents[logical] = _decode_json(data, path)

            if profile["schema_version"] == LEGACY_PROFILE_SCHEMA_VERSION:
                # Older saved roadmaps were term-independent. Bind the saved copy
                # in memory; the next revision will write the explicit binding.
                documents["curriculum"].setdefault("term_id", profile["term"]["id"])
                if documents["import"].get("adapter") == "bahria-legacy-v1":
                    validate_canonical_dataset(documents["dataset"])
                    documents["dataset"] = upgrade_saved_dataset(documents["dataset"])
            _validate_documents(profile_id, documents)
            if set(profile["programmes"]) != set(_derive_programmes(documents["dataset"])):
                raise SchemaError("profile.programmes: does not match the dataset group programmes")
            if set(profile["curriculum_versions"]) != set(_derive_curriculum_versions(documents["curriculum"])):
                raise SchemaError("profile.curriculum_versions: does not match the saved curriculum")
        except (ProfileError, SchemaError) as error:
            raise ProfileCorruptError(
                f"Profile {profile_id!r} failed validation: {error}; recover, repair or re-import it."
            ) from error

        return LoadedProfile(
            profile, documents["dataset"], documents["policies"],
            documents["curriculum"], documents["import"], directory,
        )

    # -- selection ----------------------------------------------------

    @_serialized
    def activate(self, profile_id: str) -> ProfileSummary:
        summary = self.load(profile_id).summary()
        state = self.app_state()
        state["schema_version"] = APP_STATE_SCHEMA_VERSION
        state["active_profile_id"] = profile_id
        self._write_state(state)
        return summary

    @_serialized
    def set_default(self, profile_id: str) -> ProfileSummary:
        """Mark exactly one profile as the default, protecting it from deletion."""
        self.load(profile_id)
        for summary in self.list_profiles():
            profile = self.get_profile(summary.profile_id)
            desired = summary.profile_id == profile_id
            if bool(profile.get("is_default")) != desired:
                profile["is_default"] = desired
                profile["saved_at"] = utc_now()
                _atomic_write(summary.directory / PROFILE_FILE, _encode(profile))
        state = self.app_state()
        if state.get("active_profile_id") != profile_id or state.get("schema_version") != APP_STATE_SCHEMA_VERSION:
            state["schema_version"] = APP_STATE_SCHEMA_VERSION
            state["active_profile_id"] = profile_id
            self._write_state(state)
        return self._summary_for(profile_id)

    @_serialized
    def select(
        self,
        profile_id: str,
        programme_id: str,
        semester: int,
        section_id: str,
        *,
        curriculum_version_id: str | None = None,
    ) -> tuple[LoadedProfile, Mapping]:
        """Resolve the normal run selection and persist it as convenience state."""
        loaded = self.load(profile_id)
        if programme_id not in loaded.programmes:
            raise ProfileError(
                f"Programme {programme_id!r} is not in profile {profile_id!r}; "
                f"available: {list(loaded.programmes)!r}."
            )
        version = curriculum_version_id
        if version is None and loaded.curriculum_versions:
            version = loaded.curriculum_versions[0]
        if version is not None and version not in loaded.curriculum_versions:
            raise ProfileError(
                f"Curriculum version {version!r} is not in profile {profile_id!r}."
            )
        group = next(
            (
                row for row in loaded.dataset.get("groups", ())
                if row.get("id") == section_id
            ),
            None,
        )
        if group is None:
            raise ProfileError(f"Section {section_id!r} is not in profile {profile_id!r}.")
        if group.get("programme_id") not in (None, programme_id):
            raise ProfileError(
                f"Section {section_id!r} belongs to {group.get('programme_id')!r}, not {programme_id!r}."
            )
        if group.get("semester") != semester:
            raise ProfileError(
                f"Section {section_id!r} is semester {group.get('semester')}, not {semester}."
            )
        selected_version = group.get("curriculum_version_id") or version
        if (
            selected_version is not None
            and loaded.curriculum_versions
            and selected_version not in loaded.curriculum_versions
        ):
            raise ProfileError(
                f"Section {section_id!r} references unknown curriculum version {selected_version!r}."
            )

        state = self.app_state()
        state["schema_version"] = APP_STATE_SCHEMA_VERSION
        state["active_profile_id"] = profile_id
        selection = {
            "profile_id": profile_id,
            "programme_id": programme_id,
            "curriculum_version_id": selected_version,
            "semester": semester,
            "section_id": section_id,
        }
        state["last_selection"] = selection
        selections = dict(state.get("selections") or {})
        selections[profile_id] = selection
        state["selections"] = selections
        self._write_state(state)
        return loaded, group

    @_serialized
    def select_active(
        self,
        programme_id: str,
        semester: int,
        section_id: str,
        *,
        curriculum_version_id: str | None = None,
    ) -> tuple[LoadedProfile, Mapping]:
        """Normal run entry point: the active profile is implicit, not asked again."""
        profile_id = self.active_profile_id()
        if profile_id is None:
            raise ProfileNotFoundError("No active profile is saved; import one first.")
        return self.select(
            profile_id, programme_id, semester, section_id,
            curriculum_version_id=curriculum_version_id,
        )

    # -- import, correction, deletion ---------------------------------

    @_serialized
    def import_profile(
        self,
        profile_id: str,
        *,
        dataset: Mapping,
        policies: Mapping,
        curriculum: Mapping | None = None,
        import_record: Mapping | None = None,
        is_default: bool = False,
        replace: bool = False,
        saved_at: str | None = None,
    ) -> ProfileSummary:
        """Save a validated canonical profile once, so later runs need no import."""
        institution_id, term_id = parse_profile_id(profile_id)
        directory = self._profile_directory(profile_id)
        exists = (directory / PROFILE_FILE).exists()
        if exists and not replace:
            raise ProfileExistsError(f"Profile {profile_id!r} already exists.")
        if not exists and self._archived_manifests(directory):
            raise ProfileCorruptError(f"Profile {profile_id!r} is missing its active manifest; recover it first.")

        current = self.get_profile(profile_id) if exists else None
        previous = None
        if current is not None:
            try:
                previous = self._load_revision(profile_id, directory, current)
            except ProfileCorruptError:
                # A full re-import may replace a damaged payload, but it cannot
                # turn that payload into a known-good recovery point.
                pass
        revision = current["revision"] + 1 if current else 1
        now = saved_at or utc_now()
        if curriculum is None:
            curriculum = {
                "schema_version": "1.0",
                "dataset": "curriculum_roadmaps",
                "institution_id": institution_id,
                "term_id": term_id,
                "source": {},
                "programmes": [],
            }
        if import_record is not None and not isinstance(import_record, Mapping):
            raise ProfileError("Import metadata must be an object.")
        record = dict(import_record or {})
        record.setdefault("schema_version", IMPORT_SCHEMA_VERSION)
        record.setdefault("adapter", "manual-canonical")
        record.setdefault("imported_at", now)
        record.setdefault("source_manifest", [])
        if previous is not None:
            record.setdefault("revisions", list(previous.import_record.get("revisions", ())))
        documents = {
            "dataset": dataset,
            "curriculum": curriculum,
            "policies": policies,
            "import": record,
        }
        existing_default = any(summary.is_default for summary in self.list_profiles())
        protected = bool(is_default or (current and current["is_default"]) or not existing_default)
        summary = self._commit_revision(profile_id, documents, revision, now, protected, previous=previous)
        if summary.is_default:
            self.set_default(profile_id)
        state = self.app_state()
        if state.get("active_profile_id") is None:
            state["schema_version"] = APP_STATE_SCHEMA_VERSION
            state["active_profile_id"] = profile_id
            self._write_state(state)
        return summary

    @_serialized
    def save_correction(
        self,
        profile_id: str,
        *,
        note: str,
        dataset: Mapping | None = None,
        policies: Mapping | None = None,
        curriculum: Mapping | None = None,
        saved_at: str | None = None,
        expected_revision: int | None = None,
    ) -> ProfileSummary:
        """Persist a reviewed correction with a revision number and audit note."""
        if not isinstance(note, str) or not note.strip():
            raise ProfileError("A correction requires a non-empty audit note.")
        loaded = self.load(profile_id)
        if expected_revision is not None and loaded.revision != expected_revision:
            raise ProfileError(f"Profile {profile_id!r} changed during import; review the latest revision and retry.")
        now = saved_at or utc_now()
        revision = loaded.revision + 1
        record = _record_revision(loaded.import_record, revision, now, note.strip())
        documents = {
            "dataset": loaded.dataset if dataset is None else dataset,
            "curriculum": loaded.curriculum if curriculum is None else curriculum,
            "policies": loaded.policies if policies is None else policies,
            "import": record,
        }
        return self._commit_revision(profile_id, documents, revision, now, loaded.is_default, previous=loaded)

    @_serialized
    def recover(self, profile_id: str) -> ProfileSummary:
        """Restore the latest valid committed snapshot as a new, audited revision."""
        directory = self._profile_directory(profile_id)
        current = None
        try:
            current = self.get_profile(profile_id)
            return self._load_revision(profile_id, directory, current).summary()
        except ProfileError as error:
            active_error = error

        manifests = self._archived_manifests(directory)
        for path in manifests:
            try:
                manifest = _read_json(path)
                if manifest.get("revision") != int(path.stem):
                    continue
                last_valid = self._load_revision(profile_id, directory, manifest)
            except ProfileError:
                continue
            break
        else:
            if isinstance(active_error, ProfileNotFoundError) and not directory.exists():
                raise active_error
            raise ProfileCorruptError(f"Profile {profile_id!r} has no valid saved revision to recover.") from active_error

        # If the pointer was lost, its bundle name still reserves the old
        # revision number. A staged bundle without an archived manifest is
        # never a recovery candidate.
        used_revisions = [int(path.stem) for path in manifests]
        for path in (directory / REVISIONS_DIR).iterdir():
            match = _BUNDLE_NAME.fullmatch(path.name)
            if match is not None:
                used_revisions.append(int(match[1]))
        if current is not None:
            used_revisions.append(current["revision"])
            is_default = current["is_default"]
        else:
            is_default = not any(
                _read_json(path).get("is_default") for path in self._profile_directories()
                if path.parent != directory
            )
        revision = max(used_revisions) + 1
        now = utc_now()
        documents = {
            "dataset": last_valid.dataset,
            "curriculum": last_valid.curriculum,
            "policies": last_valid.policies,
            "import": _record_revision(
                last_valid.import_record, revision, now, f"Recovered from revision {last_valid.revision}.",
            ),
        }
        return self._commit_revision(profile_id, documents, revision, now, is_default)

    @_serialized
    def delete(self, profile_id: str) -> None:
        """Delete a non-default profile; the default is protected."""
        profile = self.get_profile(profile_id)
        if profile.get("is_default"):
            raise ProtectedProfileError(
                f"Profile {profile_id!r} is the active default and cannot be deleted. "
                "Set another profile as default first."
            )
        directory = self._profile_directory(profile_id)
        state = self.app_state()
        if state.get("active_profile_id") == profile_id:
            profiles = [summary for summary in self.list_profiles() if summary.profile_id != profile_id]
            default = next((summary for summary in profiles if summary.is_default), None)
            state["active_profile_id"] = default.profile_id if default else None
            if (state.get("last_selection") or {}).get("profile_id") == profile_id:
                state["last_selection"] = None
            selections = dict(state.get("selections") or {})
            selections.pop(profile_id, None)
            state["selections"] = selections
            self._write_state(state)
        shutil.rmtree(directory)
        terms = directory.parent
        institution = terms.parent
        if not any(terms.iterdir()):
            terms.rmdir()
        if institution.exists() and not any(institution.iterdir()):
            institution.rmdir()

    # -- default Bahria seed -----------------------------------------

    @_serialized
    def seed_default_bahria(
        self,
        sources: Mapping[str, Path] | None = None,
        *,
        saved_at: str | None = None,
    ) -> ProfileSummary:
        """Materialize the shipped Bahria Fall 2026 profile from immutable data."""
        paths = dict(sources or {})
        dataset_path = Path(paths.get("dataset", _repository_root() / "data" / "fall-2026.real.json"))
        settings_path = Path(
            paths.get("settings", _repository_root() / "data" / "scheduling-assumptions.json")
        )
        curriculum_path = Path(
            paths.get(
                "curriculum",
                _repository_root() / "data" / "curriculum" / "bscs-roadmap.official-2026.json",
            )
        )
        for label, path in (
            ("dataset", dataset_path), ("settings", settings_path), ("curriculum", curriculum_path),
        ):
            if not path.exists():
                raise ProfileNotFoundError(f"Default seed {label} file is missing: {path}")

        dataset = _read_json(dataset_path)
        settings = _read_json(settings_path)
        curriculum = _read_json(curriculum_path)
        try:
            document = legacy_to_canonical(dataset, settings)
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise ProfileError(f"Invalid default seed: {error}") from error
        institution_id = document["dataset"]["institution"]["id"]
        term_id = document["dataset"]["term"]["id"]
        profile_id = f"{institution_id}/{term_id}"
        if (self._profile_directory(profile_id) / PROFILE_FILE).exists():
            return self._summary_for(profile_id)
        curriculum.setdefault("institution_id", institution_id)
        curriculum.setdefault("term_id", term_id)

        record = {
            "schema_version": IMPORT_SCHEMA_VERSION,
            "adapter": "bahria-legacy-v1",
            "imported_at": saved_at or utc_now(),
            "source_manifest": [
                {"id": "dataset", "path": str(dataset_path), "sha256": _sha256_file(dataset_path)},
                {"id": "settings", "path": str(settings_path), "sha256": _sha256_file(settings_path)},
                {"id": "curriculum", "path": str(curriculum_path), "sha256": _sha256_file(curriculum_path)},
            ],
            "notes": [
                "Seeded once from the immutable Bahria Fall 2026 data files.",
                "The original dataset, settings, workbook, and roadmap remain unchanged.",
            ],
            "revisions": [],
        }
        return self.import_profile(
            profile_id,
            dataset=document["dataset"],
            policies=document["policies"],
            curriculum=curriculum,
            import_record=record,
            is_default=True,
            saved_at=saved_at,
        )

    # -- helpers ------------------------------------------------------

    def _summary_for(self, profile_id: str) -> ProfileSummary:
        profile = self.get_profile(profile_id)
        return _summary(profile, self._profile_directory(profile_id))

    @staticmethod
    def _archived_manifests(directory: Path) -> list[Path]:
        manifests = (directory / REVISIONS_DIR).glob("*.json")
        return sorted(
            (path for path in manifests if path.stem.isascii() and path.stem.isdecimal()),
            key=lambda path: int(path.stem), reverse=True,
        )

    def _commit_revision(
        self,
        profile_id: str,
        documents: Mapping,
        revision: int,
        saved_at: str,
        is_default: bool,
        *,
        previous: LoadedProfile | None = None,
    ) -> ProfileSummary:
        """Stage an independent bundle, validate it from disk, then publish the manifest."""
        directory = self._profile_directory(profile_id)
        try:
            _validate_documents(profile_id, documents)
            encoded = {key: _encode(documents[key]) for key in _PROFILE_FILES}
        except (SchemaError, TypeError, ValueError) as error:
            raise ProfileError(f"Cannot save profile {profile_id!r}: {error}") from error

        # Keep the original flat layout for a first install. Once a directory
        # exists, its files are never overwritten by a subsequent revision.
        bundle = directory
        if directory.exists():
            bundle = directory / REVISIONS_DIR / f"r{revision}-{uuid4().hex}"
        files = {key: (bundle / name).relative_to(directory).as_posix() for key, name in _PROFILE_FILES.items()}
        dataset = documents["dataset"]
        profile = {
            "schema_version": PROFILE_SCHEMA_VERSION,
            "profile_id": profile_id,
            "institution": {key: dataset["institution"][key] for key in ("id", "name")},
            "term": {key: dataset["term"][key] for key in ("id", "label")},
            "programmes": _derive_programmes(dataset),
            "curriculum_versions": _derive_curriculum_versions(documents["curriculum"]),
            "files": files,
            "checksums": {key: _checksum(data) for key, data in encoded.items()},
            "revision": revision,
            "is_default": is_default,
            "saved_at": saved_at,
        }
        try:
            for key, data in encoded.items():
                _atomic_write(directory / files[key], data)
            staged = self._load_revision(profile_id, directory, profile)
            if previous is not None:
                archive = directory / REVISIONS_DIR / f"{previous.revision}.json"
                _atomic_write(archive, _encode(previous.profile))
            if bundle != directory:
                _sync_directory(bundle)
                _sync_directory(bundle.parent)
            _sync_directory(directory)
            _atomic_write(directory / PROFILE_FILE, _encode(profile))
            _sync_directory(directory)
            if previous is None:
                _sync_directory(directory.parent)
        except OSError as error:
            raise ProfileError(f"Could not publish profile {profile_id!r} revision {revision}: {error}") from error
        return staged.summary()


def _repository_root() -> Path:
    return Path(__file__).resolve().parents[2]


def default_store(root: str | Path | None = None) -> ProfileStore:
    """Open the repository profile store and seed the default when empty."""
    store = ProfileStore(root if root is not None else _repository_root() / "profiles")
    store.initialize()
    return store

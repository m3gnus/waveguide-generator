"""Durable interface settings, kept out of the browser.

Every WG setting used to live in ``localStorage``.  That storage is scoped to
the exact origin the window was opened from, so a settings loss did not need a
bug to happen: the port scan moving off 3100, a browser configured to clear
site data on exit, opening ``localhost`` instead of ``127.0.0.1``, or simply a
different browser than last time were each enough to lose every preference at
once.  The application data directory has none of those failure modes, so it
is the authority and the browser copy is only a cache for first paint.

Namespace payloads are stored opaquely.  The frontend already owns the schema,
its validation, and its migrations; duplicating that here would create a second
definition to keep in step for no gain. The bounded CAD draft journal is the
exception: its merge must be atomic across windows. What this module also owns is the
envelope, the size ceilings, the atomic write, and two pieces of state the
browser cannot hold on its own:

``deleted`` -- the envelope carries the names of namespaces that were deleted,
not merely the ones that exist.  An absent namespace is ambiguous: it is what a
deletion leaves behind *and* what an installation that has never migrated that
setting looks like, and the client answers those two cases in opposite ways.
Without the tombstone a browser cache that could not be cleared -- storage that
reads but refuses to write -- republishes the deleted value on the next launch.
The key is additive: a file written before it exists simply has no tombstones,
and a reader that does not know the key ignores it, so ``schemaVersion`` does
not move.

Write ordering -- a namespace write may carry the identity of the writer and a
sequence number that rises across that writer's writes.  Two requests from one
page can be in flight at once (closing the window sends the pending value
immediately, deliberately ahead of the request queue), and the network may
deliver them in either order, so the older one can arrive last and overwrite
the newer value.  A write whose sequence number does not exceed the last one
accepted *from the same writer* is refused.  This state is per process and is
never written to the file: it orders requests that overlap in time, and
requests cannot overlap a restart.  Writes with no ordering hints -- an older
client -- are accepted as before.
"""

from __future__ import annotations

from functools import partial
import json
import logging
from pathlib import Path
import re
from typing import Any

from server.platform.json_file import json_bytes, write_json_atomic
from server.platform.paths import data_paths
from server.settings import cad_drafts


logger = logging.getLogger(__name__)

SETTINGS_NAME = "ui_settings.json"
SCHEMA_VERSION = 1

#: A settings namespace is written by the frontend, so the name is constrained
#: to what can safely become a path-free JSON key and a URL segment.
NAMESPACE_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")

#: Ceilings exist so a runaway writer cannot grow the file without bound. The
#: largest real namespace (preferences) is well under a kilobyte; the dockview
#: layout is the only one that approaches tens of kilobytes.
MAX_NAMESPACE_BYTES = 256 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024
MAX_NAMESPACES = 64

#: Tombstones are bounded the same way, oldest dropped first.  A dropped
#: tombstone only costs the ambiguity that existed before it was recorded.
MAX_DELETED = MAX_NAMESPACES


class SettingsError(ValueError):
    """A settings operation that cannot safely be completed."""


class StaleWriteError(SettingsError):
    """A write the same writer has already superseded.

    Separate from :class:`SettingsError` because it is not a malformed request:
    the client sent something valid that another of its own requests overtook,
    so the right answer is a conflict rather than a rejection of the payload.
    """


def valid_namespace(name: str) -> bool:
    return bool(NAMESPACE_PATTERN.fullmatch(name))


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Publish the sorted settings envelope in its original text format."""
    write_json_atomic(path, payload, encode=partial(json_bytes, sort_keys=True, newline=None))


class SettingsStore:
    """The application's own copy of every remembered interface setting."""

    def __init__(self, data_dir: Path, *, settings_path: Path | None = None) -> None:
        self.settings_path = (
            Path(settings_path).resolve()
            if settings_path is not None
            else (data_paths(data_dir).root / SETTINGS_NAME).resolve()
        )
        self._namespaces: dict[str, Any] = {}
        self._deleted: list[str] = []
        #: namespace -> (writer, sequence) of the last write accepted from it.
        self._accepted: dict[str, tuple[str, int]] = {}
        self._loaded = False
        self._load_error: OSError | None = None
        self._load_error_action = "read"

    def _load(self) -> None:
        self._load_error_action = "read"
        try:
            raw = self.settings_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            self._load_error = None
            self._loaded = True
            return
        except OSError as exc:
            self._load_error = exc
            self._loaded = False
            logger.warning("Could not read settings file: %s", self.settings_path)
            return
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError):
            # A corrupt file is not a reason to refuse to start. Defaults are a
            # working application; the bad file is kept so it can be inspected.
            corrupt_path = self.settings_path.with_name(f"{self.settings_path.name}.corrupt")
            suffix = 1
            while corrupt_path.exists():
                corrupt_path = self.settings_path.with_name(
                    f"{self.settings_path.name}.{suffix}.corrupt"
                )
                suffix += 1
            try:
                self.settings_path.rename(corrupt_path)
            except OSError as exc:
                self._load_error = exc
                self._loaded = False
                logger.warning(
                    "Could not preserve unreadable settings file: %s",
                    self.settings_path,
                )
                return
            logger.warning(
                "Moved unreadable settings file to %s",
                corrupt_path,
            )
            self._load_error = None
            self._loaded = True
            return
        self._load_error = None
        self._loaded = True
        if not isinstance(payload, dict):
            return
        namespaces = payload.get("namespaces")
        migrated_sources: list[str] = []
        if isinstance(namespaces, dict):
            namespaces, migrated_sources = cad_drafts.migrate(namespaces)
            self._namespaces = {
                name: value for name, value in namespaces.items() if valid_namespace(str(name))
            }
        # Absent in every file written before tombstones existed, which is
        # exactly the pre-existing behaviour: nothing is known to be deleted.
        deleted = payload.get("deleted")
        if isinstance(deleted, list):
            self._deleted = [
                name
                for name in dict.fromkeys(str(entry) for entry in deleted)
                if valid_namespace(name) and name not in self._namespaces
            ][-MAX_DELETED:]
        if migrated_sources:
            self._deleted = list(dict.fromkeys([*self._deleted, *filter(valid_namespace, migrated_sources)]))[-MAX_DELETED:]
            try:
                _write_json_atomic(self.settings_path, {
                    "schemaVersion": SCHEMA_VERSION, "namespaces": self._namespaces, "deleted": self._deleted,
                })
            except OSError as exc:
                self._load_error = exc
                self._load_error_action = "write"
                self._loaded = False

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self._load()

    def _ensure_writable(self) -> None:
        if self._load_error is not None:
            logger.warning(
                "Could not %s settings file %s: %s", self._load_error_action, self.settings_path, self._load_error
            )
            if self._load_error_action == "write":
                raise SettingsError(
                    f"WG could not save its settings file, {SETTINGS_NAME}. Check that the disk has space and "
                    "that your account can change the file in WG's data folder, then try again."
                ) from self._load_error
            raise SettingsError(
                f"WG could not read its settings file, {SETTINGS_NAME}. Close any other program that has it open and "
                "check that your account can read and change it in WG's data folder, then try again."
            ) from self._load_error

    def all(self) -> dict[str, Any]:
        self._ensure_loaded()
        return json.loads(json.dumps(self._namespaces))

    def get(self, namespace: str) -> Any | None:
        self._ensure_loaded()
        return self._namespaces.get(namespace)

    def deleted(self) -> list[str]:
        """The namespaces a client has deleted, oldest first."""

        self._ensure_loaded()
        return list(self._deleted)

    def envelope(self) -> dict[str, Any]:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "namespaces": self.all(),
            "deleted": self.deleted(),
        }

    def _reject_stale(
        self, namespace: str, writer: str | None, sequence: int | None
    ) -> None:
        """Refuse a write that one of the same writer's own writes overtook."""

        if writer is None or sequence is None:
            return
        accepted = self._accepted.get(namespace)
        if accepted is not None and accepted[0] == writer and sequence <= accepted[1]:
            raise StaleWriteError(
                f"Settings for {namespace!r} were already written at sequence "
                f"{accepted[1]}; {sequence} is stale."
            )

    def _record_write(
        self, namespace: str, writer: str | None, sequence: int | None
    ) -> None:
        if writer is None or sequence is None:
            # A client that sends no ordering hints cannot be ordered against,
            # and leaving a stale pair behind would refuse its successor's.
            self._accepted.pop(namespace, None)
            return
        self._accepted[namespace] = (writer, sequence)

    def put(
        self,
        namespace: str,
        value: Any,
        *,
        writer: str | None = None,
        sequence: int | None = None,
    ) -> dict[str, Any]:
        """Replace one namespace and persist the whole envelope."""

        if not valid_namespace(namespace):
            raise SettingsError(
                f"Invalid settings namespace {namespace!r}. Use letters, digits, '-' or '_'."
            )
        self._ensure_loaded()
        self._ensure_writable()
        self._reject_stale(namespace, writer, sequence)
        if namespace == cad_drafts.NAMESPACE:
            value = cad_drafts.merge(self._namespaces.get(namespace), value)
        try:
            encoded = json.dumps(value)
        except (TypeError, ValueError) as exc:
            raise SettingsError(f"Settings for {namespace!r} are not JSON-serialisable: {exc}") from exc
        namespace_limit = cad_drafts.MAX_NAMESPACE_BYTES if namespace == cad_drafts.NAMESPACE else MAX_NAMESPACE_BYTES
        if len(encoded.encode("utf-8")) > namespace_limit:
            raise SettingsError(
                f"Settings for {namespace!r} exceed {namespace_limit} bytes."
            )
        if namespace not in self._namespaces and len(self._namespaces) >= MAX_NAMESPACES:
            raise SettingsError(f"At most {MAX_NAMESPACES} settings namespaces are supported.")

        candidate = dict(self._namespaces)
        candidate[namespace] = json.loads(encoded)
        # Writing a namespace revives it: whatever deleted it has been undone.
        candidate_deleted = [name for name in self._deleted if name != namespace]
        envelope = {
            "schemaVersion": SCHEMA_VERSION,
            "namespaces": candidate,
            "deleted": candidate_deleted,
        }
        if len(json.dumps(envelope).encode("utf-8")) > MAX_TOTAL_BYTES:
            raise SettingsError(f"Stored settings exceed {MAX_TOTAL_BYTES} bytes.")

        _write_json_atomic(self.settings_path, envelope)
        self._namespaces = candidate
        self._deleted = candidate_deleted
        self._record_write(namespace, writer, sequence)
        return envelope

    def delete(
        self,
        namespace: str,
        *,
        writer: str | None = None,
        sequence: int | None = None,
    ) -> dict[str, Any]:
        self._ensure_loaded()
        self._ensure_writable()
        self._reject_stale(namespace, writer, sequence)
        # An unusable name can never have been stored, so there is nothing to
        # delete and nothing worth recording under a name a read would drop.
        if not valid_namespace(namespace):
            return self.envelope()
        candidate = {
            name: value for name, value in self._namespaces.items() if name != namespace
        }
        candidate_deleted = [name for name in self._deleted if name != namespace]
        candidate_deleted.append(namespace)
        candidate_deleted = candidate_deleted[-MAX_DELETED:]
        if candidate != self._namespaces or candidate_deleted != self._deleted:
            _write_json_atomic(
                self.settings_path,
                {
                    "schemaVersion": SCHEMA_VERSION,
                    "namespaces": candidate,
                    "deleted": candidate_deleted,
                },
            )
            self._namespaces = candidate
            self._deleted = candidate_deleted
        self._record_write(namespace, writer, sequence)
        return self.envelope()


__all__ = [
    "MAX_DELETED",
    "MAX_NAMESPACES",
    "MAX_NAMESPACE_BYTES",
    "MAX_TOTAL_BYTES",
    "SCHEMA_VERSION",
    "SETTINGS_NAME",
    "SettingsError",
    "SettingsStore",
    "StaleWriteError",
    "valid_namespace",
]

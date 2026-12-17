"""Filesystem monitoring with watchdog (real OS events) for authorized workspace directories.

Events are filtered: excluded dependency/build/cache folders and sensitive files are ignored.
Only metadata, hashes and diffs are recorded; file contents are never sent to the AI.
"""
from __future__ import annotations

import os
import threading

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from .. import db
from . import local_analysis
from .local_common import is_sensitive_path, log_op

_lock = threading.RLock()
_observers: dict[int, dict] = {}


def _filter_event_path(root: str, abs_path: str) -> str | None:
    try:
        rel = os.path.relpath(abs_path, root).replace("\\", "/")
    except ValueError:
        return None
    if rel.startswith("..") or rel == ".":
        return None
    parts = [p for p in rel.split("/") if p]
    from .local_common import is_excluded_dir

    if any(is_excluded_dir(p) for p in parts):
        return None
    if is_sensitive_path(rel):
        return None
    return rel


def _find_local_project(abs_path: str) -> int | None:
    norm = os.path.normcase(os.path.realpath(abs_path))
    rows = db.query("SELECT id, path FROM local_projects WHERE ignored=0 ORDER BY length(path) DESC")
    for r in rows:
        root = os.path.normcase(os.path.realpath(r["path"]))
        try:
            if os.path.commonpath([norm, root]) == root:
                return r["id"]
        except ValueError:
            continue
    return None


class _ProjectHandler(FileSystemEventHandler):
    def __init__(self, root: str):
        super().__init__()
        self.root = root

    def _handle(self, abs_path: str, event_type: str, is_directory: bool) -> None:
        if not abs_path:
            return
        rel = _filter_event_path(self.root, abs_path)
        if not rel:
            return
        try:
            local_id = _find_local_project(abs_path)
            if local_id is None:
                return
            local_analysis.apply_file_event(local_id, abs_path, event_type, is_directory=is_directory, source="watch")
        except Exception:  # noqa: BLE001 - a watcher must keep running after individual failures
            pass

    def on_created(self, event):
        self._handle(event.src_path, "added", bool(event.is_directory))

    def on_deleted(self, event):
        self._handle(event.src_path, "removed", bool(event.is_directory))

    def on_modified(self, event):
        if event.is_directory:
            return
        self._handle(event.src_path, "modified", False)

    def on_moved(self, event):
        self._handle(event.src_path, "removed", bool(event.is_directory))
        self._handle(event.dest_path, "added", bool(event.is_directory))


def sync_all() -> dict:
    """Start/stop observers so that exactly the enabled workspace directories are watched."""
    with _lock:
        dirs = db.query("SELECT * FROM workspace_directories ORDER BY id")
        enabled = {d["id"]: d for d in dirs if d["enabled"] and os.path.isdir(d["path"])}
        # stop removed/disabled/non-existing
        for dir_id in list(_observers.keys()):
            if dir_id not in enabled:
                info = _observers.pop(dir_id)
                try:
                    info["observer"].stop()
                    info["observer"].join(timeout=1.0)
                except Exception:  # noqa: BLE001
                    pass
        started = []
        for dir_id, d in enabled.items():
            if dir_id in _observers and _observers[dir_id]["observer"].is_alive():
                continue
            try:
                observer = Observer()
                observer.daemon = True
                observer.schedule(_ProjectHandler(d["path"]), d["path"], recursive=True)
                observer.start()
                _observers[dir_id] = {"observer": observer, "path": d["path"]}
                started.append(d["path"])
            except Exception as exc:  # noqa: BLE001
                log_op("monitor.watch_error", d["path"], f"{type(exc).__name__}: {exc}")
        if started:
            log_op("monitor.watch_started", ", ".join(started), f"{len(_observers)} diretório(s) monitorizado(s)")
        return {"watching": [info["path"] for info in _observers.values()]}


def stop_all() -> None:
    with _lock:
        for dir_id in list(_observers.keys()):
            info = _observers.pop(dir_id)
            try:
                info["observer"].stop()
                info["observer"].join(timeout=1.5)
            except Exception:  # noqa: BLE001
                pass


def watching() -> list[str]:
    with _lock:
        return [info["path"] for info in _observers.values() if info["observer"].is_alive()]

"""One generation of Designer transcripts for a trusted, single-owner file CI database."""
import hashlib
import json
import sqlite3
import time
from contextvars import ContextVar
from pathlib import Path

from .. import local_cache
from ..sources import workspace
from . import build
from .platform import exe_name

active: ContextVar["Evidence | None"] = ContextVar("ext_evidence", default=None)
_ERRORS = (OSError, ValueError, TypeError, sqlite3.Error)
_STORE = "extcheck-v1"


def finish(summary, stale):
    evidence = active.get()
    if evidence:
        evidence.finish(summary, stale)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def platform_id(root):
    exe = root / exe_name("1cv8")
    files = []
    for p in sorted(root.iterdir()):
        if p.suffix.lower() in (".dll", ".so", ".exe", ".dylib") and p.is_file():
            s = p.stat()
            files.append((p.name, s.st_size, s.st_mtime_ns, s.st_ino))
    return digest((str(root.resolve()), file_hash(exe), files))


def valid(payload, labels):
    if not isinstance(payload, dict) or not isinstance(payload.get("logs"), dict):
        return False
    stamp = payload.get("created")
    return (isinstance(stamp, (int, float)) and 0 <= time.time() - stamp < local_cache.MAX_AGE
            and isinstance(payload.get("origin"), str) and set(payload["logs"]) == set(labels)
            and all(isinstance(v, list) and len(v) == 2 and isinstance(v[0], int)
                    and isinstance(v[1], str) and v[1] for v in payload["logs"].values()))


class Evidence:
    """Bind the database between runs, before COM/YAxUnit open it and after the last cleanup."""

    def __init__(self):
        self.ready = self.hit = self.complete = False
        self.logs = {}
        self.seconds = {}

    def prepare(self, ctx, action):
        p = ctx.platform
        plan = ctx.plan
        if (not plan.get("strictCI") or plan.get("inputMode") != "revision"
                or action != "up-to-date" or ctx.session or not p.ib or p.connection
                or p.via_ibcmd() or ctx.cfg["project"].get("extension") or ctx.cfg["project"].get("parent")
                or plan.get("sourceFormat") != "designer-xml" or plan.get("vendor")
                or plan.get("scenarioExtensions") or not workspace.uses_checkout(ctx.repo, plan, ctx.run_dir)):
            return
        try:
            self.directory = ctx.run_dir.parent / "cache"
            if self.directory.resolve().is_relative_to(Path(ctx.repo).resolve()):
                return
            self.platform = p
            self.state = build.state_path(ctx.run_dir, p.ib)
            self.database = Path(p.ib) / "1Cv8.1CD"
            self.run_dir = ctx.run_dir
            self.file_id = self.database.stat().st_ino
            if not self.file_id:
                return
            self.state_id = file_hash(self.state)
            self.tool = platform_id(p.bin)
            self.plan = digest({k: v for k, v in plan.items() if k != "profileExplanation"})
            self.db_id = file_hash(self.database)
            self.ready = True
        except _ERRORS:
            self.ready = False

    def start(self, units, modes, props, labels, run_dir):
        if not self.ready:
            return
        self.ready = False
        try:
            if (self.database.stat().st_ino != self.file_id or file_hash(self.state) != self.state_id
                    or platform_id(self.platform.bin) != self.tool):
                return
            self.key = digest([local_cache.implementation(), self.plan, self.tool, self.state_id,
                               str(self.database.resolve()), self.file_id, modes, props, units, labels])
            self.labels = labels
            self.origin = Path(run_dir).name
            self.created = time.time()
            payload = local_cache.access(self.directory, digest([self.key, self.db_id]), name=_STORE)
            if valid(payload, labels):
                self.logs = payload["logs"]
                self.hit = True
                self.created = payload["created"]
                self.origin = payload["origin"]
            self.ready = True
        except _ERRORS:
            return

    def finish(self, summary, stale):
        if not stale and summary.get("code") == 0 and not any(
                summary.get(k) for k in ("infra", "uncovered", "notChecked")):
            self.publish()

    def publish(self):
        if not (self.ready and self.complete and valid(self.payload(), self.labels)):
            return
        try:
            started = time.perf_counter()
            if (self.database.stat().st_ino != self.file_id or self.tool != platform_id(self.platform.bin)
                    or file_hash(self.state) != self.state_id):
                return
            key = digest([self.key, file_hash(self.database)])
            local_cache.access(self.directory, key, json.dumps(self.payload()).encode(), name=_STORE)
            seconds = round(time.perf_counter() - started, 3)
            (self.run_dir / "extcheck-store.json").write_text(json.dumps({"seconds": seconds}), "utf8")
        except _ERRORS:
            return

    def payload(self):
        return {"origin": self.origin, "created": self.created, "logs": self.logs}

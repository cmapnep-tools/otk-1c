"""Bounded transactional storage for trusted local verification artifacts."""
import hashlib
import json
import os
import sqlite3
import sys
import time
from contextlib import closing, contextmanager
from functools import cache
from pathlib import Path

from . import cancellation
from .filelock import try_lock

MAX_BYTES = 64 * 1024 * 1024
MAX_AGE = 7 * 86400


@cache
def implementation():
    """Bind results to the installed code and its packaged language tables, including local builds."""
    root = Path(__file__).parent
    digest = hashlib.sha256(str(sys.version_info[:3]).encode())
    files = [*root.rglob("*.py"), *(root / "lang").glob("*.json")]
    for path in sorted(files):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


@contextmanager
def producer(directory, key, timeout):
    """Bound the number of lock files. Process exit releases the lock, including after a crash."""
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = (directory / ("producer-" + key[:2] + ".lock")).open("a+b")
    except OSError:
        yield False
        return
    with lock:
        deadline = time.monotonic() + timeout
        while not try_lock(lock):
            cancellation.checkpoint()
            if time.monotonic() >= deadline:
                yield False
                return
            time.sleep(0.15)
        yield True


def directory(repo):
    target = Path(os.environ.get("OTK_BSLLS_CACHE", ""))
    if target.is_absolute():
        target = target.resolve()
        if not target.is_relative_to(Path(repo).resolve()):
            return target
    return None


def _prune(db, now):
    db.execute("DELETE FROM entries WHERE used < ?", (now - MAX_AGE,))
    total, = db.execute("SELECT coalesce(sum(length(payload)),0) FROM entries").fetchone()
    if total > MAX_BYTES:
        for key, size in db.execute("SELECT key,length(payload) FROM entries ORDER BY used,key").fetchall():
            db.execute("DELETE FROM entries WHERE key=?", (key,))
            total -= size
            if total <= MAX_BYTES:
                break


def access(directory, key, payload=None, *, name="bslls-v1"):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(directory / (name + ".sqlite"), timeout=2)) as db, db:
        db.execute("PRAGMA auto_vacuum=FULL")
        db.execute("CREATE TABLE IF NOT EXISTS entries(key TEXT PRIMARY KEY, used REAL, digest TEXT, payload BLOB)")
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        if payload is not None and len(payload) <= MAX_BYTES:
            digest = hashlib.sha256(key.encode() + payload).hexdigest()
            db.execute("INSERT OR REPLACE INTO entries VALUES(?,?,?,?)", (key, now, digest, payload))
        _prune(db, now)
        if payload is None:
            row = db.execute("SELECT digest,payload FROM entries WHERE key=?", (key,)).fetchone()
            if row and hashlib.sha256(key.encode() + row[1]).hexdigest() == row[0]:
                db.execute("UPDATE entries SET used=? WHERE key=?", (now, key))
                return json.loads(row[1])
            if row:
                db.execute("DELETE FROM entries WHERE key=?", (key,))
    return None

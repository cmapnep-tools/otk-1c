"""Local cache of complete BSL LS adapter results. The operator owns the cache directory."""
import hashlib
import json
import os
import re
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from pathlib import Path

from .. import cancellation, local_cache
from ..sources import gitdiff
from . import bsl_ls

SCHEMA = 2
active: ContextVar["Batches | None"] = bsl_ls.active_batches


def _hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _json(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode()


def safe_config(data):
    allowed = {"language", "codeLens", "diagnostics", "traceLog", "configurationRoot"}
    if not isinstance(data, dict) or set(data) - allowed:
        return False
    if data.get("configurationRoot") not in (None, "src") or data.get("traceLog") is not None:
        return False
    diagnostics = data.get("diagnostics", {})
    if not isinstance(diagnostics, dict) or set(diagnostics) - {"computeTrigger", "skipSupport", "mode", "parameters"}:
        return False
    params = diagnostics.get("parameters", {})
    return isinstance(params, dict) and all(isinstance(v, bool) or (
        isinstance(v, dict) and all(isinstance(n, (int, float)) for n in v.values())) for v in params.values())


def _tool(exe):
    root = exe.parent
    if not (root / "runtime").is_dir() or not (root / "app").is_dir():
        return None
    files = []
    for p in sorted(root.rglob("*")):
        st = p.lstat()
        if p.is_symlink() or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return None
        if p.is_file():
            files.append((p.relative_to(root).as_posix(), _hash(p)))
    return files


def _java_options():
    values = [os.environ.get(k, "") for k in ("_JAVA_OPTIONS", "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS")]
    allowed = (r"-X(?:ms|mx)\d+[kKmMgG]?|"
               r"-XX:(?:[+-]UseSerialGC|(?:ReservedCodeCacheSize|ActiveProcessorCount)=\d+[kKmMgG]?)|-Dfile\.encoding=UTF-8")
    if any(k.startswith(("SPRING_", "LOADER_", "BSLLS_")) for k in os.environ):
        return None
    return values if all(re.fullmatch(allowed, opt) for v in values for opt in v.split()) else None


def _sources(modules, layout, read_base, read_head):
    digest = hashlib.sha256()
    for side, reader in (("before", read_base), ("after", read_head)):
        paths = set()
        for entry in modules:
            if side == "before" and entry.get("status") == "A":
                continue
            path = (entry.get("renamedFrom") or entry["path"]) if side == "before" else entry["path"]
            paths.update((path, *bsl_ls.metadata_files(path, layout)))
        for path in sorted(paths):
            source = reader(path)
            digest.update(_json([side, path, None if source is None else hashlib.sha256(source.encode()).hexdigest()]))
    return digest.hexdigest()


def fingerprint(repo, plan, exe, modules, opts, read_base, read_head, batches=None):
    config = opts["config"]
    settings = config.read_bytes() if config.exists() else b"{}"
    java = _java_options()
    if java is None or not safe_config(json.loads(settings.decode("utf-8-sig"))):
        return None
    tool = _tool(exe)
    if not tool:
        return None
    help_dir = opts.get("help_dir")
    help_files = [(p.name, _hash(p)) for pattern in ("shcntx*.hbk", "shlang*.hbk")
                  for p in sorted(Path(help_dir).glob(pattern))] if help_dir else []
    trees = [gitdiff.git(repo, "rev-parse", "--verify", plan[k] + "^{tree}").strip() for k in ("baseSha", "headSha")]
    identity = [SCHEMA, local_cache.implementation(), str(repo), plan["source"],
                plan.get("parentDigest"),
                opts["lay"].format, opts["batch_bytes"], opts["timeout"], sorted(opts.get("critical_rules", ())),
                config.exists(), hashlib.sha256(settings).hexdigest(), str(exe), tool, str(help_dir), help_files, java,
                [os.environ.get(k) for k in ("LANG", "LC_ALL", "TZ")]]
    tool_key = hashlib.sha256(_json(identity)).hexdigest()
    if batches is not None:
        batches.tool = tool_key
    return hashlib.sha256(_json([tool_key, trees, modules, _sources(
        modules, opts["lay"], read_base, read_head)])).hexdigest()


def complete(result, modules, rules):
    if not isinstance(result, (list, tuple)) or len(result) != 2:
        return False
    findings, info = result
    return (isinstance(findings, list) and isinstance(info, dict)
            and not any(info.get(k) for k in ("error", "skipped", "missingModules"))
            and sorted(info.get("checkedModules", [])) == sorted(m["path"] for m in modules)
            and (not rules or info.get("criticalChecked") is True))


CACHE_ERRORS = (OSError, sqlite3.Error, ValueError, TypeError, gitdiff.GitError)


def _lookup(directory, key, modules, rules):
    try:
        cached = local_cache.access(directory, key)
        if complete(cached, modules, rules):
            found, info = cached
            info.pop("parallelRevisions", None)
            if "cacheSides" in info:
                info["cacheSides"] = dict.fromkeys(info["cacheSides"], "hit")
            return found, {**info, "cache": "hit"}
    except CACHE_ERRORS:
        pass
    return None


def _capacity():
    # Explicit opt-in reserves two bounded JVMs. On Windows also check current physical and commit headroom.
    if (os.cpu_count() or 1) < 4:
        return False
    flags = " ".join(_java_options() or []).split()
    heaps = [flag for flag in flags if flag.startswith("-Xmx")]
    if len(heaps) != 1 or not re.fullmatch(r"-Xmx(?:[1-9]\d{0,2}[mM]|1024[mM]|1[gG])", heaps[0]):
        return False
    if os.name != "nt":
        return True
    import ctypes

    class Memory(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                    ("values", ctypes.c_uint64 * 7)]

    status = Memory()
    status.length = ctypes.sizeof(status)
    try:
        return bool(ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
                    and min(status.values[1], status.values[3]) >= 3 * 2**30)
    except (AttributeError, OSError):
        return False


def run(analyze, repo, plan, exe, run_dir, modules, read_base, read_head, *, parallel_revisions=False, **opts):
    def fresh():
        return analyze(exe, run_dir, modules, read_base, read_head, **opts)

    directory = local_cache.directory(repo)
    if not (directory and plan.get("headSha") and plan.get("baseSha") and modules):
        return fresh()
    repo, exe_path = Path(repo).resolve(), Path(exe).resolve()
    if exe_path.is_relative_to(repo) or plan.get("headDir") or plan.get("baseDir"):
        return fresh()

    batches = Batches(directory, parallel_revisions and _capacity())

    def identity():
        try:
            return fingerprint(repo, plan, exe_path, modules, opts, read_base, read_head, batches)
        except CACHE_ERRORS:
            return None

    key = identity()
    if not key:
        return fresh()
    rules = opts.get("critical_rules")
    if cached := _lookup(directory, key, modules, rules):
        return cached
    with local_cache.producer(directory, key, opts["timeout"] or 600) as owned:
        if not owned or identity() != key:
            return fresh()
        if cached := _lookup(directory, key, modules, rules):
            return cached
        token = active.set(batches)
        try:
            result = fresh()
        finally:
            active.reset(token)
        found, info = result
        if batches.states:
            info["cacheSides"] = batches.states
        if batches.overlap:
            info["parallelRevisions"] = batches.overlap
        if complete(result, modules, rules):
            if identity() != key:
                return [], {**info, "error": "BSL LS: входы изменились во время проверки",
                            "checkedModules": [], "missingModules": sorted(m["path"] for m in modules),
                            "criticalChecked": False, "cache": "miss"}
            try:
                cancellation.checkpoint()
                local_cache.access(directory, key, _json(result))
                for batch_key, payload in batches.pending.items():
                    local_cache.access(directory, batch_key, payload)
            except CACHE_ERRORS:
                pass
        return found, {**info, "cache": "miss"}

class Batches:
    """Raw reports per exact staged invocation. Share the pair cache's quota and producer lifetime."""

    def __init__(self, directory, parallel=False):
        self.directory = directory
        self.parallel = parallel
        self.overlap = None
        self.states = {}
        self.pending = {}

    def lookup(self, cfg, work, limit, side, keys, stage):
        root = (work / "src").resolve()
        key = None
        try:
            files = [(p.relative_to(root).as_posix(), _hash(p)) for p in sorted(root.rglob("*")) if p.is_file()]
            key = hashlib.sha256(_json(["batch", self.tool, side, keys, files, _hash(cfg), limit])).hexdigest()
            record = local_cache.access(self.directory, key)
            if record and record["key"] == key:
                data = record["data"]
                bsl_ls._validate_report(data)
                if self.complete(data, record["root"], side, keys, stage):
                    return key, (data, None, record["root"])
        except (KeyError, AttributeError, *CACHE_ERRORS):
            pass
        return key, None

    def analyze(self, exe, cfg, work, limit, side, keys, stage):
        key, hit = self.lookup(cfg, work, limit, side, keys, stage)
        if hit:
            self.mark(side, "hit")
            return hit
        return self.accept(key, bsl_ls._analyze(exe, cfg, work, limit), work, side, keys, stage)

    def speculate(self, exe, cfg, jobs, stage):
        """Only subprocesses overlap. The caller alone validates and publishes required batches."""
        with local_cache.producer(self.directory, "rv", 0) as owned:
            if not owned:
                return {}
            keys = {}
            for side, (work, limit, paths) in jobs.items():
                key, hit = self.lookup(cfg, work, limit, side, paths, stage)
                if not key or hit:
                    return {}
                keys[side] = key

            def launch(side):
                work, limit, _ = jobs[side]
                return keys[side], bsl_ls._analyze(exe, cfg, work, limit)

            with ThreadPoolExecutor(max_workers=1) as pool:
                before = pool.submit(copy_context().run, launch, "before")
                after = launch("after")
            self.overlap = "discarded"
            return {"after": after, "before": before}

    def accept(self, key, result, work, side, keys, stage):
        self.mark(side, "miss")
        data, error = result
        path = (work / "src").resolve().as_posix()
        if not error and self.complete(data, path, side, keys, stage) and key:
            self.pending[key] = _json(dict(key=key, root=path, data=data))
        return data, error, path

    @staticmethod
    def complete(data, root, side, keys, stage):
        paths = [bsl_ls._report_rel(fi["path"], root, stage.tops[side]) for fi in data["fileinfos"]]
        return sorted(paths) == sorted(rel for _, rel in keys)

    def mark(self, side, state):
        self.states[side] = state if self.states.get(side, state) == state else "partial"

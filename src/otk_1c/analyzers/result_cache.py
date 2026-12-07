"""Local cache of complete BSL LS adapter results. The operator owns the cache directory."""
import hashlib
import json
import os
import re
import sqlite3
import stat
from pathlib import Path

from .. import local_cache
from ..sources import gitdiff
from . import bsl_ls

SCHEMA = 1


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


def fingerprint(repo, plan, exe, modules, opts, read_base, read_head):
    config = opts["config"]
    settings = config.read_bytes() if config.exists() else b"{}"
    java = _java_options()
    if java is None or not safe_config(json.loads(settings.decode("utf-8-sig"))):
        return None
    tool = _tool(exe)
    if not tool:
        return None
    help_dir = opts.get("help_dir")
    help_files = [(p.name, _hash(p)) for p in sorted(Path(help_dir).glob("shcntx*.hbk"))] if help_dir else []
    trees = [gitdiff.git(repo, "rev-parse", "--verify", plan[k] + "^{tree}").strip() for k in ("baseSha", "headSha")]
    identity = [SCHEMA, local_cache.implementation(), str(repo), trees, plan["source"],
                plan.get("parentDigest"), modules,
                opts["lay"].format, opts["batch_bytes"], opts["timeout"], sorted(opts.get("critical_rules", ())),
                _sources(modules, opts["lay"], read_base, read_head),
                config.exists(), hashlib.sha256(settings).hexdigest(), str(exe), tool, str(help_dir), help_files, java,
                [os.environ.get(k) for k in ("LANG", "LC_ALL", "TZ")]]
    return hashlib.sha256(_json(identity)).hexdigest()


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
            return found, {**info, "cache": "hit"}
    except CACHE_ERRORS:
        pass
    return None


def run(analyze, repo, plan, exe, run_dir, modules, read_base, read_head, **opts):
    def fresh():
        return analyze(exe, run_dir, modules, read_base, read_head, **opts)

    directory = local_cache.directory(repo)
    if not (directory and plan.get("headSha") and plan.get("baseSha") and modules):
        return fresh()
    repo, exe_path = Path(repo).resolve(), Path(exe).resolve()
    if exe_path.is_relative_to(repo) or plan.get("headDir") or plan.get("baseDir"):
        return fresh()

    def identity():
        try:
            return fingerprint(repo, plan, exe_path, modules, opts, read_base, read_head)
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
        result = fresh()
        if complete(result, modules, rules) and identity() == key:
            try:
                local_cache.access(directory, key, _json(result))
            except CACHE_ERRORS:
                pass
        found, info = result
        return found, {**info, "cache": "miss"}

"""Reuse a complete pair of SARIF reports only in a trusted, exclusive revision gate."""
import hashlib
import json
import os
import sqlite3
import time
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import unquote

from .. import local_cache
from ..sources import gitdiff, workspace

NAME = "bsla-v1"
ERRORS = (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError, sqlite3.Error, gitdiff.GitError)
active: ContextVar["Session | None"] = ContextVar("bsla_evidence", default=None)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _file(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def fingerprint(repo, root, exe, modules, cfg, critical, timeout, plan):
    admission = workspace.verified_checkout.get()
    if (not admission or admission.root != root or plan.get("inputMode") != "revision"
            or not plan.get("strictCI") or plan.get("scenarioExtensions") or plan.get("parentDigest")
            or (repo / "bsl-analyzer.toml").exists()):
        return None
    legacy = repo / ".bsl-language-server.json"
    settings = legacy.read_bytes() if legacy.exists() else b"{}"
    from .result_cache import safe_config
    if not safe_config(json.loads(settings.decode("utf-8-sig"))):
        return None
    trees = [gitdiff.git(repo, "rev-parse", "--verify", plan[k] + "^{tree}").strip() for k in ("baseSha", "headSha")]
    environment = {k: v for k, v in os.environ.items()
                   if k.startswith(("BSL_", "RAYON_", "RUST_", "LC_")) or k in ("LANG", "TZ")}
    return _digest([NAME, local_cache.implementation(), str(root), trees, plan["source"], modules,
                    str(exe.resolve()), _file(exe), _file(cfg), hashlib.sha256(settings).hexdigest(),
                    sorted(critical), timeout, environment])


def _validate(report, paths, old_root, root):
    """Reject incomplete reports and remap only physical locations owned by this invocation."""
    if report["version"] != "2.1.0" or len(report["runs"]) != 1:
        raise ValueError("SARIF version or runs")
    run = report["runs"][0]
    baseline = run["properties"]["baseline"]
    if (run["tool"]["driver"]["name"] != "bsl-analyzer" or not isinstance(run["results"], list)
            or baseline["complete"] is not True or baseline["state"] != "disabled" or run.get("invocations")):
        raise ValueError("incomplete SARIF")
    prefix = old_root.rstrip("/") + "/"
    for item in run["results"]:
        if not item["ruleId"] or not isinstance(item["message"]["text"], str) or not item["locations"]:
            raise ValueError("missing diagnostic")
        for loc in item["locations"]:
            physical = loc["physicalLocation"]
            art = physical["artifactLocation"]
            uri = unquote(art["uri"]).replace("\\", "/")
            path = uri.removeprefix("//?/").removeprefix("file:///")
            rel = path[len(prefix):]
            if (not path.lower().startswith(prefix.lower()) or rel not in paths
                    or physical["region"]["startLine"] < 1):
                raise ValueError("unknown location")
            if old_root != root and old_root in art["uri"]:
                art["uri"] = art["uri"].replace(old_root + "/", root + "/", 1)
            if old_root != root and root + "/" + rel != unquote(art["uri"]).replace(
                    "\\", "/").removeprefix("//?/").removeprefix("file:///"):
                raise ValueError("cannot remap URI")
    return bool(run["results"])


class Session:
    def __init__(self, plan):
        self.plan = plan
        self.hit = self.ready = False
        self.pending = None
        self.reports = {}

    def prepare(self, repo, root, exe, modules, cfg, critical, timeout, info):
        info["cache"] = "bypass"
        try:
            self.directory = local_cache.directory(repo)
            if not self.directory:
                return
            self.inputs = (Path(repo), Path(root), Path(exe), modules, cfg, critical, timeout, self.plan)
            self.key = fingerprint(*self.inputs)
            if not self.key:
                return
            self.ready = True
            info["cache"] = "miss"
            record = local_cache.access(self.directory, self.key, name=NAME)
            if not record or not 0 <= time.time() - record["created"] < local_cache.MAX_AGE:
                return
            paths = [m["path"] for m in modules]
            previous = [m["path"] for m in modules if m.get("status") != "A"]
            reports = record["reports"]
            if record["key"] != self.key or record["paths"] != paths:
                return
            findings = _validate(reports["after"], paths, record["root"], root.resolve().as_posix())
            need_before = bool(findings and previous)
            if set(reports) != ({"after", "before"} if need_before else {"after"}):
                return
            if need_before:
                if record["previous"] != previous:
                    return
                _validate(reports["before"], previous, record["mirror"], (cfg.parent / "before").resolve().as_posix())
            self.reports = reports
            self.hit = True
            info.update(cache="hit", cacheOrigin=record["origin"])
        except ERRORS:
            return

    def replay(self, side, root, out, parse):
        try:
            out.mkdir(parents=True, exist_ok=True)
            path = out / "bsl-analyzer.sarif"
            path.write_text(json.dumps(self.reports[side], ensure_ascii=False), encoding="utf-8")
            return parse(path, root), None
        except ERRORS as exc:
            return None, f"SARIF cache: {exc}"

    def capture(self, work, root, paths, previous, info):
        if self.hit:
            return
        try:
            reports = {}
            for side, rels, tree in (("after", paths, root), ("before", previous, work / "before")):
                if rels:
                    path = work / ("out-" + side) / "bsl-analyzer.sarif"
                    if path.stat().st_size > local_cache.MAX_BYTES:
                        return
                    data = json.loads(path.read_bytes())
                    base = tree.resolve().as_posix()
                    _validate(data, rels, base, base)
                    reports[side] = data
            self.pending = json.dumps(dict(key=self.key, paths=paths, previous=previous, reports=reports,
                                           root=root.resolve().as_posix(),
                                           mirror=(work / "before").resolve().as_posix(),
                                           created=time.time(), origin=work.parent.name), ensure_ascii=False).encode()
        except ERRORS:
            info["cache"] = "bypass"

    def changed(self):
        if not self.ready:
            return False
        try:
            return fingerprint(*self.inputs) != self.key
        except ERRORS:
            return True

    def finish(self, summary, stale):
        if (stale or summary.get("code") != 0 or not self.pending
                or any(summary.get(k) for k in ("infra", "notChecked", "uncovered"))):
            return
        try:
            local_cache.access(self.directory, self.key, self.pending, name=NAME)
        except ERRORS:
            return


def finish(summary, stale):
    session = active.get()
    if session is not None:
        session.finish(summary, stale)

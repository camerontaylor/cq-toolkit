"""Per-repo review configuration; the primary repo stays top-level in config.

Multi-repo shape and semantics: docs/multi-repo.md. Parsing is fail-closed:
any unknown key, bad slug, bad timestamp or out-of-range rank refuses the
whole config, mirroring the denylist parser's posture. Rank values match the
scheduler's tiers: cq-toolkit ordinary work is 0-2, backfill/coverage/author
are 4, so a non-primary repo defaults to 3 (between ordinary and backfill).
"""
import datetime as dt
import fnmatch
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional

SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
BRANCH = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._/-]*[A-Za-z0-9])?")
TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
TARGET_REF_PREFIXES = ("refs/remotes/origin/", "refs/heads/", "origin/")

DEFAULT_RANK = 3
MIN_RANK = 2  # a configured repo may compete with primary ordinary work, never outrank pre-merge reviews
MAX_RANK = 4  # never below backfill/coverage/author tier 4
DEFAULT_FINDINGS = "issue"
FINDINGS_MODES = ("issue", "none")
OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")

_ALLOWED = frozenset({"repo", "clone", "default_branch", "discovery", "floor", "quiet_minutes",
                      "include", "exclude", "rank_tier", "findings", "scan_extra_classes"})
_ALLOWED_AUTO = frozenset({"enabled", "owners", "exclude", "discovery", "findings", "rank_tier",
                           "include", "exclude_globs", "active_days", "refresh_minutes",
                           "max_new_clones", "quiet_minutes", "scan_extra_classes"})


def _identity(slug: Any) -> str:
    """Normalized repository identity for comparisons.

    GitHub treats owner/name as case-insensitive, so duplicate checks, the
    primary check and repository lookup all compare identities, never the raw
    spelling: `Owner/Repo` and `owner/repo` are one repository.
    """
    return slug.casefold() if isinstance(slug, str) else ""


def same_repo(left: Any, right: Any) -> bool:
    """Compare non-empty repository identities without changing their spelling."""
    return bool(_identity(left)) and _identity(left) == _identity(right)


def _refuse(entry: Any, why: str) -> None:
    slug = entry.get("repo") if isinstance(entry, dict) else None
    raise ValueError(f"repos entry {slug if isinstance(slug, str) else '?'}: {why}")


def _string_list(entry: Dict[str, Any], key: str, default: List[str]) -> List[str]:
    value = entry.get(key, default)
    if not isinstance(value, list) or (not value and key == "include"):
        _refuse(entry, f"{key} must be a non-empty list of globs" if key == "include"
                else f"{key} must be a list of globs")
    for pattern in value:
        if not isinstance(pattern, str) or not pattern or "\n" in pattern or "\r" in pattern or "\0" in pattern:
            _refuse(entry, f"{key} contains an invalid glob")
    return list(value)


def parse_entry(entry: Any) -> Dict[str, Any]:
    if not isinstance(entry, dict) or set(entry) - _ALLOWED:
        _refuse(entry, "must be an object with only known keys (see docs/multi-repo.md)")
    repo = entry.get("repo")
    if not isinstance(repo, str) or not SLUG.fullmatch(repo):
        _refuse(entry, "repo must be owner/name")
    clone = entry.get("clone")
    if not isinstance(clone, str) or not clone.strip():
        _refuse(entry, "clone path is required (host overlay supplies it)")
    clone = clone.strip()
    branch = entry.get("default_branch", "main")
    if (not isinstance(branch, str) or not BRANCH.fullmatch(branch) or ".." in branch
            or "//" in branch
            or any(part.startswith(".") or part.endswith(".lock") for part in branch.split("/"))):
        _refuse(entry, "invalid default_branch")
    discovery = entry.get("discovery", {})
    if not isinstance(discovery, dict) or set(discovery) - {"push", "pr"}:
        _refuse(entry, "discovery may only contain push/pr booleans")
    push = discovery.get("push", True)
    pr = discovery.get("pr", False)
    if type(push) is not bool or type(pr) is not bool:
        _refuse(entry, "discovery push/pr must be booleans")
    floor = entry.get("floor")
    if floor is not None:
        if not isinstance(floor, str) or not TIMESTAMP.fullmatch(floor):
            _refuse(entry, "floor must be an ISO Z timestamp (set at deploy time)")
        try:  # the shape matches; reject impossible calendar values too
            dt.datetime.strptime(floor, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            _refuse(entry, "floor is not a real UTC timestamp")
    quiet = entry.get("quiet_minutes")
    if quiet is not None and (type(quiet) is not int or quiet <= 0):
        _refuse(entry, "quiet_minutes must be a positive integer")
    rank = entry.get("rank_tier", DEFAULT_RANK)
    if type(rank) is not int or not MIN_RANK <= rank <= MAX_RANK:
        _refuse(entry, f"rank_tier must be an integer in [{MIN_RANK}, {MAX_RANK}]")
    findings = entry.get("findings", DEFAULT_FINDINGS)
    if findings not in FINDINGS_MODES:
        _refuse(entry, f"findings must be one of {FINDINGS_MODES}")
    scan_extra = entry.get("scan_extra_classes", [])
    if not isinstance(scan_extra, list) or any(
            not isinstance(x, str) or not x or "\n" in x or "\r" in x or "\0" in x for x in scan_extra):
        _refuse(entry, "scan_extra_classes must be a list of denylist class ids")
    return {"repo": repo, "name": repo.split("/", 1)[1], "clone": clone, "default_branch": branch,
            "default_ref": f"origin/{branch}", "push": push, "pr": pr, "floor": floor,
            "quiet_minutes": quiet, "include": _string_list(entry, "include", ["**"]),
            "exclude": _string_list(entry, "exclude", []), "rank_tier": rank, "findings": findings,
            "scan_extra_classes": list(scan_extra)}


def parse(config: Dict[str, Any]) -> List[Dict[str, Any]]:
    parse_auto(config)  # validate the optional block even when disabled
    entries = config.get("repos", [])
    if not isinstance(entries, list):
        raise ValueError("repos must be a list of per-repo objects")
    repos: List[Dict[str, Any]] = []
    seen = set()
    names = set()
    for entry in entries:
        parsed = parse_entry(entry)
        if _identity(parsed["repo"]) in seen:
            raise ValueError(f"repos entry duplicated: {parsed['repo']}")
        if _identity(parsed["name"]) in names:
            raise ValueError(f"repos entry name collides with another repo: {parsed['name']}")
        if _identity(parsed["repo"]) == _identity(config.get("repo")):
            raise ValueError("repos must not repeat the primary repo (top-level config owns it)")
        seen.add(_identity(parsed["repo"]))
        names.add(_identity(parsed["name"]))
        repos.append(parsed)
    return repos


def _auto_refuse(why: str) -> None:
    raise ValueError(f"auto_discovery: {why}")


def parse_auto(config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Optional owner-wide repository discovery block; absent means off.

    Enabled discovery adds active repositories the operator has not configured
    explicitly, without a code or per-repo config change. It is PR-only by
    default: every new repository is too expensive and too noisy for push
    ranges, and issue filing stays off unless the operator asks for it.
    """
    raw = config.get("auto_discovery")
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - _ALLOWED_AUTO:
        _auto_refuse("must be an object with only known keys")
    enabled = raw.get("enabled", False)
    if type(enabled) is not bool:
        _auto_refuse("enabled must be a boolean")
    owners = raw.get("owners")
    if not isinstance(owners, list) or not owners or any(
            not isinstance(owner, str) or not OWNER.fullmatch(owner) for owner in owners):
        _auto_refuse("owners must be a non-empty list of owner names")
    exclude = raw.get("exclude", [])
    if not isinstance(exclude, list) or any(
            not isinstance(repo, str) or not SLUG.fullmatch(repo) for repo in exclude):
        _auto_refuse("exclude must be a list of owner/name repositories")
    discovery = raw.get("discovery", {"push": False, "pr": True})
    if not isinstance(discovery, dict) or set(discovery) - {"push", "pr"}:
        _auto_refuse("discovery may only contain push/pr booleans")
    push = discovery.get("push", False)
    pr = discovery.get("pr", True)
    if type(push) is not bool or type(pr) is not bool:
        _auto_refuse("discovery push/pr must be booleans")
    findings = raw.get("findings", "none")
    if findings not in FINDINGS_MODES:
        _auto_refuse(f"findings must be one of {FINDINGS_MODES}")
    rank = raw.get("rank_tier", DEFAULT_RANK)
    if type(rank) is not int or not MIN_RANK <= rank <= MAX_RANK:
        _auto_refuse(f"rank_tier must be an integer in [{MIN_RANK}, {MAX_RANK}]")
    include = _string_list(raw, "include", ["**"])
    exclude_globs = _string_list(raw, "exclude_globs", [])
    quiet = raw.get("quiet_minutes")
    if quiet is not None and (type(quiet) is not int or quiet <= 0):
        _auto_refuse("quiet_minutes must be a positive integer")
    active = raw.get("active_days", 30)
    if type(active) is not int or not 1 <= active <= 3650:
        _auto_refuse("active_days must be an integer in [1, 3650]")
    refresh = raw.get("refresh_minutes", 60)
    if type(refresh) is not int or not 1 <= refresh <= 1440:
        _auto_refuse("refresh_minutes must be an integer in [1, 1440]")
    clones = raw.get("max_new_clones", 3)
    if type(clones) is not int or not 0 <= clones <= 20:
        _auto_refuse("max_new_clones must be an integer in [0, 20]")
    scan_extra = raw.get("scan_extra_classes", [])
    if not isinstance(scan_extra, list) or any(
            not isinstance(x, str) or not x or "\n" in x or "\r" in x or "\0" in x for x in scan_extra):
        _auto_refuse("scan_extra_classes must be a list of denylist class ids")
    return {"enabled": enabled, "owners": list(owners), "exclude": list(exclude),
            "push": push, "pr": pr, "findings": findings, "rank_tier": rank,
            "include": include, "exclude_globs": exclude_globs, "quiet_minutes": quiet,
            "active_days": active, "refresh_minutes": refresh, "max_new_clones": clones,
            "scan_extra_classes": list(scan_extra)}


def load_auto(path: Any) -> List[Dict[str, Any]]:
    """Generated catalog -> parsed entries; unreadable or foreign rows are skipped.

    The catalog is runner state, not operator config: a partial write or a row
    for a repository that has since disappeared must not take the queue down.
    Every surviving row still passes the same fail-closed parse_entry.
    """
    try:
        raw = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    entries: List[Dict[str, Any]] = []
    for row in raw:
        try:
            entries.append(parse_entry(row))
        except ValueError:
            continue
    return entries


def merge_auto(configured: List[Dict[str, Any]], auto: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Configured entries always win; generated rows only add repositories.

    A generated row that shares a short name with a configured repository is
    still kept: discovery refuses new candidates with that name, but pending
    work already enrolled under the generated row must stay resolvable by its
    full repository identity, which is what every execution lookup uses.
    """
    merged = list(configured)
    repos = {_identity(cfg["repo"]) for cfg in merged}
    for cfg in auto:
        if _identity(cfg["repo"]) in repos:
            continue
        repos.add(_identity(cfg["repo"]))
        merged.append(cfg)
    return merged


def configured_with_auto(config: Dict[str, Any], catalog: Any) -> List[Dict[str, Any]]:
    """The configured list, plus the generated catalog only while enabled.

    Disabling or removing `auto_discovery` must restore the static list at the
    next start; otherwise a stale catalog keeps enrolling repositories after
    the operator turned discovery off.
    """
    repos = parse(config)
    auto = parse_auto(config)
    if auto is not None and auto["enabled"]:
        primary = _identity(config.get("repo"))
        generated = [cfg for cfg in load_auto(catalog) if _identity(cfg["repo"]) != primary]
        return merge_auto(repos, generated)
    return repos


def by_repo(repos: List[Dict[str, Any]], slug: Optional[str]) -> Optional[Dict[str, Any]]:
    if not slug:
        return None
    wanted = _identity(slug)
    return next((cfg for cfg in repos if _identity(cfg["repo"]) == wanted), None)


def target_name(value: Any) -> Any:
    """Branch name for a policy target spelling; unrelated forms stay verbatim.

    An operator or client may name the same base as `main`, `origin/main` or
    `refs/remotes/origin/main`; all three denote the branch. The raw target is
    still compared to the policy list first, so the normalization only adds
    spellings, never removes a granted one.
    """
    if not isinstance(value, str):
        return value
    for prefix in TARGET_REF_PREFIXES:
        if value.startswith(prefix) and len(value) > len(prefix):
            return value[len(prefix):]
    return value


def target_allowed(policy_branches: List[str], default_branch: Optional[str], target: Any) -> bool:
    """Operator branches plus the repository's own default branch.

    The static policy list stays authoritative for shared or stacked bases.
    A repository's configured or discovered default needs no separate policy
    edit, which is what makes a newly added repository reviewable without a
    code or policy change. Branch-name spellings are equivalent.
    """
    if target in policy_branches:
        return True
    name = target_name(target)
    if name in policy_branches:
        return True
    if any(target_name(policy) == name for policy in policy_branches):
        return True
    return (isinstance(default_branch, str) and bool(default_branch)
            and name == target_name(default_branch))


def manual_clone(state: Any, slug: Any) -> Optional[Path]:
    """On-demand clone path for a manual review of an unconfigured repository.

    Manual review covers any repository (docs/multi-repo.md): a repo without a
    configured entry is cloned under the runner state, keyed by its identity so
    alternate spellings share one clone. It is never added to `repos`, so
    automatic discovery stays limited to the configured list. None when the
    slug is not a well-formed owner/name.
    """
    if not isinstance(slug, str) or not SLUG.fullmatch(slug):
        return None
    owner, name = _identity(slug).split("/")
    return Path(state) / "review-repos" / owner / name


def rank_for(item: Dict[str, Any], primary: str, repos: List[Dict[str, Any]]) -> Optional[int]:
    """Scheduler rank for a non-primary repo's item; None keeps the kind's own rank.

    Legacy items without a repo field are primary. A repo removed from config
    still schedules at DEFAULT_RANK (its items surface planning errors rather
    than silently changing tier).
    """
    slug = item.get("repo") or primary
    if _identity(slug) == _identity(primary):
        return None
    cfg = by_repo(repos, slug)
    return cfg["rank_tier"] if cfg else DEFAULT_RANK


def in_scope(cfg: Dict[str, Any], path: str) -> bool:
    """fnmatch globs over the full repo-relative path; * crosses /.

    include (default **) and exclude both match full paths, so "vendored/**"
    excludes the subtree and "dist/*" also covers "dist/a/b".
    """
    if any(fnmatch.fnmatchcase(path, pattern) for pattern in cfg["exclude"]):
        return False
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in cfg["include"])

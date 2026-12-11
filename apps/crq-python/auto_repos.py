"""Owner-wide repository discovery (docs/multi-repo.md, auto_discovery).

The catalog is generated runner state, `state/auto-repos.json`, not operator
config. `crq` loads it at start-up and merges it after the configured `repos`
list, so a repository the operator creates later is reviewed without a code or
per-repo config edit. A refresh only enumerates the owner's repositories,
filters them and clones the missing ones; it never dispatches a review, writes
the queue or files an issue.
"""
import datetime as dt
import time
from pathlib import Path

import repo_registry

CATALOG = "auto-repos.json"


def _repo_list(runner, owner):
    return runner.gh_json(["repo", "list", owner, "--limit", "200", "--json",
                           "nameWithOwner,defaultBranchRef,isArchived,isFork,isEmpty,pushedAt"])


def _pushed_at(row):
    value = row.get("pushedAt")
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def refresh(runner, dry=False):
    """Refresh the catalog when stale; returns human-readable log lines.

    `runner` is the crq module (or a test double with the same seams). The
    catalog's mtime is the refresh clock, so a process restart does not spend a
    forge call. Clone failures and repositories beyond `max_new_clones` are
    deferred, never added as half-provisioned entries.
    """
    cfg = repo_registry.parse_auto(getattr(runner, "CONFIG", {}))
    if cfg is None or not cfg["enabled"]:
        return []
    path = Path(runner.STATE) / CATALOG
    if not dry and path.exists():
        age = time.time() - path.stat().st_mtime
        if age < cfg["refresh_minutes"] * 60:
            return []
    old = {repo_registry._identity(entry["repo"]): entry for entry in repo_registry.load_auto(path)}
    # `runner.REPOS` already carries last run's generated entries, so the
    # configured set must be reparsed from CONFIG or every discovered repo
    # would look configured and the catalog would shrink to nothing.
    configured = {repo_registry._identity(entry["repo"])
                  for entry in repo_registry.parse(getattr(runner, "CONFIG", {}))}
    excluded = {repo_registry._identity(repo) for repo in cfg["exclude"]}
    primary = repo_registry._identity(runner.REPO)
    cutoff = runner.now() - dt.timedelta(days=cfg["active_days"])
    log = []
    wanted = []
    for owner in cfg["owners"]:
        try:
            rows = _repo_list(runner, owner)
        except Exception as exc:
            log.append(f"auto discovery {owner}: {str(exc)[:200]}")
            continue
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            slug = row.get("nameWithOwner")
            identity = repo_registry._identity(slug)
            if not identity or identity == primary or identity in configured or identity in excluded:
                continue
            if row.get("isArchived") or row.get("isFork") or row.get("isEmpty"):
                continue
            pushed = _pushed_at(row)
            if pushed is None or pushed < cutoff:
                continue
            default = row.get("defaultBranchRef")
            branch = default.get("name") if isinstance(default, dict) else None
            if not isinstance(branch, str) or not repo_registry.BRANCH.fullmatch(branch):
                log.append(f"auto discovery {slug}: no usable default branch")
                continue
            wanted.append((slug, branch))
    entries = []
    new_clones = 0
    for slug, branch in sorted(wanted):
        clone = repo_registry.manual_clone(runner.STATE, slug)
        if clone is None:
            continue
        if not (clone / ".git").is_dir():
            if dry:
                log.append(f"auto discovery {slug}: would clone")
                continue
            if new_clones >= cfg["max_new_clones"]:
                log.append(f"auto discovery {slug}: clone deferred to a later refresh")
                continue
            import review_transport  # local import: provisioning imports this module's caller
            if not review_transport.provision(runner, slug):
                log.append(f"auto discovery {slug}: clone unavailable")
                continue
            new_clones += 1
        prior = old.get(repo_registry._identity(slug))
        entries.append({
            "repo": slug, "clone": str(clone), "default_branch": branch,
            "discovery": {"push": cfg["push"], "pr": cfg["pr"]},
            "floor": prior["floor"] if prior else runner.iso(),
            "quiet_minutes": cfg["quiet_minutes"] or runner.CONFIG.get("quiet_minutes") or 30,
            "include": cfg["include"], "exclude": cfg["exclude_globs"],
            "rank_tier": cfg["rank_tier"], "findings": cfg["findings"],
            "scan_extra_classes": cfg["scan_extra_classes"]})
    if not dry:
        import repair_tick
        repair_tick.atomic(path, entries)
    added = [entry["repo"] for entry in entries
             if repo_registry._identity(entry["repo"]) not in old]
    if added:
        log.append("auto discovery added: " + ", ".join(sorted(added)))
    log.append(f"auto discovery catalog: {len(entries)} repo(s)")
    return log

"""Owner-wide repository discovery (docs/multi-repo.md, auto_discovery).

The catalog is generated runner state, `state/auto-repos.json`, not operator
config. `crq` loads it at start-up and merges it after the configured `repos`
list, so a repository the operator creates later is reviewed without a code or
per-repo config edit. A refresh only enumerates the owner's repositories,
filters them and clones the missing ones; it never dispatches a review, writes
the queue or files an issue.
"""
import datetime as dt
import json
import time
from pathlib import Path

import repo_registry

CATALOG = "auto-repos.json"
CURSOR = "auto-repos-cursor.json"


def _owner_endpoint(runner, owner):
    """Inventory endpoint for an owner, including the caller's private repos.

    `users/{owner}/repos` is public-only even when authenticated, so a personal
    owner's private repositories would never be discovered. The authenticated
    user's own inventory comes from `user/repos?affiliation=owner`; an org and
    another user keep their own endpoints.
    """
    info = runner.gh_json(["api", f"users/{owner}"])
    if isinstance(info, dict) and info.get("type") == "Organization":
        return f"orgs/{owner}/repos?per_page=100"
    me = runner.gh_json(["api", "user"])
    login = me.get("login") if isinstance(me, dict) else None
    if isinstance(login, str) and login.casefold() == owner.casefold():
        return "user/repos?affiliation=owner&per_page=100"
    return f"users/{owner}/repos?per_page=100&type=owner"


def _repo_list(runner, owner):
    """Every repository the owner owns, across all REST pages.

    `gh repo list` has no cursor, and its `--limit` truncates, so a fixed limit
    cannot satisfy an owner larger than it. `gh api --paginate --slurp` reads
    all pages; the rows are mapped here because `--slurp` cannot combine with
    `--jq`.
    """
    endpoint = _owner_endpoint(runner, owner)
    pages = runner.gh_json(["api", "--paginate", "--slurp", endpoint])
    rows = []
    for page in pages if isinstance(pages, list) else []:
        for raw in page if isinstance(page, list) else []:
            if not isinstance(raw, dict):
                continue
            slug = raw.get("full_name")
            if not isinstance(slug, str) or slug.split("/", 1)[0].casefold() != owner.casefold():
                continue
            branch = raw.get("default_branch")
            rows.append({
                "nameWithOwner": slug,
                "defaultBranchRef": {"name": branch} if isinstance(branch, str) else None,
                "isArchived": raw.get("archived"),
                "isFork": raw.get("fork"),
                "pushedAt": raw.get("pushed_at")})
    return rows


def _read_cursor(path):
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return 0
    next_value = value.get("next") if isinstance(value, dict) else None
    return next_value if type(next_value) is int and next_value >= 0 else 0


def _pushed_at(row):
    value = row.get("pushedAt")
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def _pending_repos(runner):
    """Identities with admitted queue work, including a non-terminal item.

    Discovery eligibility and execution configuration are separate: a
    repository that ages out of `active_days` must stop receiving new work but
    keep its clone configuration while an already admitted item still refers
    to it. `quiet_reason` and the planners look the repository up in `REPOS`,
    not in the discovery result.
    """
    path = Path(runner.STATE) / "queue.json"
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return set()
    except ValueError as exc:
        raise ValueError(f"queue.json unreadable: {exc}") from exc
    items = raw.get("items") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        raise ValueError("queue.json has no items list")
    terminal = {"done", "skipped", "failed", "cancelled"}
    return {repo_registry._identity(item.get("repo"))
            for item in items
            if isinstance(item, dict) and item.get("repo")
            and (item.get("state") not in terminal or item.get("issue_pending"))}


def refresh(runner, dry=False, force=False):
    """Refresh the catalog when stale; returns human-readable log lines.

    `runner` is the crq module (or a test double with the same seams). The
    catalog's mtime is the refresh clock, so a process restart does not spend a
    forge call. An incomplete inventory never replaces the catalog: a failed
    owner listing leaves every prior entry and floor in place. Clone attempts,
    including failures, are bounded by `max_new_clones` so one slow repository
    cannot postpone the tick's harvest for many clone timeouts.
    """
    cfg = repo_registry.parse_auto(getattr(runner, "CONFIG", {}))
    if cfg is None or not cfg["enabled"]:
        return []
    path = Path(runner.STATE) / CATALOG
    if not dry and not force and path.exists():
        age = time.time() - path.stat().st_mtime
        if age < cfg["refresh_minutes"] * 60:
            return []
    old = {repo_registry._identity(entry["repo"]): entry for entry in repo_registry.load_auto(path)}
    # `runner.REPOS` already carries last run's generated entries, so the
    # configured set must be reparsed from CONFIG or every discovered repo
    # would look configured and the catalog would shrink to nothing.
    configured_entries = repo_registry.parse(getattr(runner, "CONFIG", {}))
    configured = {repo_registry._identity(entry["repo"]) for entry in configured_entries}
    configured_names = {repo_registry._identity(entry["name"]) for entry in configured_entries}
    configured_names.add(repo_registry._identity(runner.REPO.split("/", 1)[1]))
    excluded = {repo_registry._identity(repo) for repo in cfg["exclude"]}
    primary = repo_registry._identity(runner.REPO)
    pending = _pending_repos(runner)
    # Retention below keeps a pending repository that discovery no longer
    # admits. Its short name is therefore taken for the next start's
    # `merge_auto`, even though it is not a candidate in this refresh.
    reserved = {}
    for identity, prior in old.items():
        if identity in configured or identity == primary or identity not in pending:
            continue
        reserved.setdefault(repo_registry._identity(prior["repo"].split("/", 1)[1]), identity)
    cutoff = runner.now() - dt.timedelta(days=cfg["active_days"])
    log = []
    wanted = []
    failed = []
    for owner in cfg["owners"]:
        try:
            rows = _repo_list(runner, owner)
        except Exception as exc:
            failed.append(owner)
            log.append(f"auto discovery {owner}: {str(exc)[:200]}")
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            slug = row.get("nameWithOwner")
            identity = repo_registry._identity(slug)
            if not identity or identity == primary or identity in configured or identity in excluded:
                continue
            if row.get("isArchived") or row.get("isFork"):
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
    if failed:
        raise RuntimeError("auto discovery inventory incomplete for "
                           + ", ".join(failed) + "; catalog retained")
    # `merge_auto` and `parse` key repositories by short name as well as slug,
    # so two owners with the same repository name would both clone and write,
    # then one would vanish at the next start. Keep one deterministic winner
    # and never spend a clone attempt on the loser.
    by_name = {}
    for slug, branch in wanted:
        name = repo_registry._identity(slug.split("/", 1)[1])
        if name in configured_names:
            log.append(f"auto discovery {slug}: name collision with a configured repository")
            continue
        owner = reserved.get(name)
        if owner is not None and owner != repo_registry._identity(slug):
            log.append(f"auto discovery {slug}: name reserved by pending {owner}")
            continue
        by_name.setdefault(name, []).append((slug, branch))
    wanted = []
    for name in sorted(by_name):
        # An existing catalog entry keeps its clone and floor across a name
        # collision; only a fresh name falls back to the slug order.
        candidates = sorted(by_name[name],
                            key=lambda item: (repo_registry._identity(item[0]) not in old, item[0]))
        wanted.append(candidates[0])
        for loser in candidates[1:]:
            log.append(f"auto discovery {loser[0]}: name collision; using {candidates[0][0]}")
    wanted.sort()
    entries = []
    attempts = 0
    order = sorted(wanted)
    start = _read_cursor(Path(runner.STATE) / CURSOR) % len(order) if order else 0
    next_index = start
    if order:
        order = order[start:] + order[:start]
    for offset, (slug, branch) in enumerate(order):
        clone = repo_registry.manual_clone(runner.STATE, slug)
        if clone is None:
            continue
        if not (clone / ".git").exists():
            if dry:
                log.append(f"auto discovery {slug}: would clone")
                continue
            if attempts >= cfg["max_new_clones"]:
                log.append(f"auto discovery {slug}: clone deferred to a later refresh")
                continue
            attempts += 1
            next_index = (start + offset + 1) % len(order)
            import review_transport  # local import: provisioning imports this module's caller
            if not review_transport.provision(runner, slug) or not (clone / ".git").exists():
                log.append(f"auto discovery {slug}: clone unavailable")
                continue
        prior = old.get(repo_registry._identity(slug))
        entries.append({
            "repo": slug, "clone": str(clone), "default_branch": branch,
            "discovery": {"push": cfg["push"], "pr": cfg["pr"]},
            "floor": prior["floor"] if prior else runner.iso(),
            "quiet_minutes": cfg["quiet_minutes"] or runner.CONFIG.get("quiet_minutes") or 30,
            "include": cfg["include"], "exclude": cfg["exclude_globs"],
            "rank_tier": cfg["rank_tier"], "findings": cfg["findings"],
            "scan_extra_classes": cfg["scan_extra_classes"]})
    kept = {repo_registry._identity(entry["repo"]) for entry in entries}
    for identity, prior in old.items():
        if (identity in kept or identity in configured or identity == primary
                or identity not in pending):
            continue
        # The repository is no longer eligible for discovery, but an admitted
        # item can still need its clone and rank. Keep the execution entry and
        # disable both discovery sources so it receives no new work.
        entries.append({
            "repo": prior["repo"], "clone": prior["clone"],
            "default_branch": prior["default_branch"],
            "discovery": {"push": False, "pr": False},
            "floor": prior.get("floor"),
            "quiet_minutes": prior.get("quiet_minutes"),
            "include": prior.get("include", ["**"]),
            "exclude": prior.get("exclude", []),
            "rank_tier": prior.get("rank_tier", repo_registry.DEFAULT_RANK),
            "findings": prior.get("findings", repo_registry.DEFAULT_FINDINGS),
            "scan_extra_classes": prior.get("scan_extra_classes", [])})
        log.append(f"auto discovery retained {prior['repo']}: pending item")
    entries.sort(key=lambda entry: entry["repo"].casefold())
    if not dry:
        import repair_tick
        repair_tick.atomic(Path(runner.STATE) / CURSOR, {"next": next_index})
        repair_tick.atomic(path, entries)
    added = [entry["repo"] for entry in entries
             if repo_registry._identity(entry["repo"]) not in old]
    if added:
        log.append("auto discovery added: " + ", ".join(sorted(added)))
    log.append(f"auto discovery catalog: {len(entries)} repo(s)")
    return log

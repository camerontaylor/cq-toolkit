"""auto_repos: owner-wide catalog refresh without dispatch (docs/multi-repo.md)."""
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest

import auto_repos
import repo_registry

ROWS = [
    {"nameWithOwner": "owner/agents", "defaultBranchRef": {"name": "main"},
     "isArchived": False, "isFork": False, "isEmpty": False, "pushedAt": "2026-12-10T00:00:00Z"},
    {"nameWithOwner": "owner/jcode", "defaultBranchRef": {"name": "custom"},
     "isArchived": False, "isFork": False, "isEmpty": False, "pushedAt": "2026-12-09T00:00:00Z"},
    {"nameWithOwner": "owner/secret", "defaultBranchRef": {"name": "main"},
     "isArchived": False, "isFork": False, "isEmpty": False, "pushedAt": "2026-12-10T00:00:00Z"},
    {"nameWithOwner": "owner/forked", "defaultBranchRef": {"name": "main"},
     "isArchived": False, "isFork": True, "isEmpty": False, "pushedAt": "2026-12-10T00:00:00Z"},
    {"nameWithOwner": "owner/archived", "defaultBranchRef": {"name": "main"},
     "isArchived": True, "isFork": False, "isEmpty": False, "pushedAt": "2026-12-10T00:00:00Z"},
    {"nameWithOwner": "owner/stale", "defaultBranchRef": {"name": "main"},
     "isArchived": False, "isFork": False, "isEmpty": False, "pushedAt": "2025-01-01T00:00:00Z"},
    {"nameWithOwner": "owner/empty", "defaultBranchRef": {"name": "main"},
     "isArchived": False, "isFork": False, "isEmpty": True, "pushedAt": "2026-12-10T00:00:00Z"},
    {"nameWithOwner": "owner/primary", "defaultBranchRef": {"name": "main"},
     "isArchived": False, "isFork": False, "isEmpty": False, "pushedAt": "2026-12-10T00:00:00Z"},
]


class Runner:
    REPO = "owner/primary"
    REPOS = []

    def __init__(self, state, *, enabled=True, max_new_clones=2, rows=None):
        self.STATE = Path(state)
        self.CONFIG = {"quiet_minutes": 30, "auto_discovery": {
            "enabled": enabled, "owners": ["owner"], "exclude": ["owner/secret"],
            "max_new_clones": max_new_clones}}
        self.rows = ROWS if rows is None else rows
        self.calls = 0

    def gh_json(self, args):
        self.calls += 1
        return self.rows

    def now(self):
        return dt.datetime(2026, 12, 11, tzinfo=dt.timezone.utc)

    def iso(self):
        return "2026-12-11T00:00:00Z"


def clone(state, slug):
    path = repo_registry.manual_clone(state, slug)
    (path / ".git").mkdir(parents=True, exist_ok=True)
    return path


class RefreshTests(unittest.TestCase):
    def test_dry_run_never_clones_or_writes(self):
        with tempfile.TemporaryDirectory() as td:
            runner = Runner(td)
            log = auto_repos.refresh(runner, dry=True)
            self.assertFalse((Path(td) / auto_repos.CATALOG).exists())
            self.assertTrue(any("would clone" in line for line in log))
            self.assertEqual(runner.calls, 1)

    def test_active_non_fork_repositories_join_the_catalog(self):
        with tempfile.TemporaryDirectory() as td:
            clone(td, "owner/agents")
            clone(td, "owner/jcode")
            runner = Runner(td)
            log = auto_repos.refresh(runner)
            entries = repo_registry.load_auto(Path(td) / auto_repos.CATALOG)
            self.assertEqual([e["repo"] for e in entries], ["owner/agents", "owner/jcode"])
            self.assertEqual([e["default_branch"] for e in entries], ["main", "custom"])
            self.assertFalse(any(e["push"] for e in entries))
            self.assertTrue(all(e["pr"] for e in entries))
            self.assertTrue(all(e["findings"] == "none" for e in entries))
            self.assertTrue(any("auto discovery added" in line for line in log))

    def test_missing_clone_is_deferred_at_the_cap(self):
        with tempfile.TemporaryDirectory() as td:
            clone(td, "owner/agents")
            runner = Runner(td, max_new_clones=0)
            log = auto_repos.refresh(runner)
            entries = repo_registry.load_auto(Path(td) / auto_repos.CATALOG)
            self.assertEqual([e["repo"] for e in entries], ["owner/agents"])
            self.assertTrue(any("deferred" in line for line in log))

    def test_fresh_catalog_skips_the_forge(self):
        with tempfile.TemporaryDirectory() as td:
            clone(td, "owner/agents")
            clone(td, "owner/jcode")
            runner = Runner(td)
            auto_repos.refresh(runner)
            before = runner.calls
            self.assertEqual(auto_repos.refresh(runner), [])
            self.assertEqual(runner.calls, before)

    def test_disabled_block_does_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            runner = Runner(td, enabled=False)
            self.assertEqual(auto_repos.refresh(runner), [])
            self.assertEqual(runner.calls, 0)

    def test_prior_catalog_is_not_mistaken_for_configured(self):
        with tempfile.TemporaryDirectory() as td:
            clone(td, "owner/agents")
            clone(td, "owner/jcode")
            runner = Runner(td)
            auto_repos.refresh(runner)
            path = Path(td) / auto_repos.CATALOG
            first = repo_registry.load_auto(path)
            self.assertEqual([e["repo"] for e in first], ["owner/agents", "owner/jcode"])
            # A running crq has REPOS = configured + previous catalog entries.
            runner.REPOS = first
            path.unlink()
            auto_repos.refresh(runner)
            self.assertEqual([e["repo"] for e in repo_registry.load_auto(path)],
                             ["owner/agents", "owner/jcode"])

    def test_prior_floor_is_retained(self):
        with tempfile.TemporaryDirectory() as td:
            clone(td, "owner/agents")
            path = Path(td) / auto_repos.CATALOG
            path.write_text(json.dumps([{
                "repo": "owner/agents", "clone": str(clone(td, "owner/agents")),
                "default_branch": "main", "floor": "2020-01-01T00:00:00Z",
                "findings": "none"}]))
            auto_repos.refresh(Runner(td))
            entries = repo_registry.load_auto(path)
            self.assertEqual(entries[0]["floor"], "2020-01-01T00:00:00Z")


if __name__ == "__main__":
    unittest.main()

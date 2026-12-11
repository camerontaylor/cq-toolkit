"""auto_repos: owner-wide catalog refresh without dispatch (docs/multi-repo.md)."""
import datetime as dt
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

import auto_repos
import repo_registry
import review_transport

ROWS = [
    {"full_name": "owner/agents", "default_branch": "main", "archived": False,
     "fork": False, "size": 10, "pushed_at": "2026-12-10T00:00:00Z"},
    {"full_name": "owner/jcode", "default_branch": "custom", "archived": False,
     "fork": False, "size": 10, "pushed_at": "2026-12-09T00:00:00Z"},
    {"full_name": "owner/secret", "default_branch": "main", "archived": False,
     "fork": False, "size": 10, "pushed_at": "2026-12-10T00:00:00Z"},
    {"full_name": "owner/forked", "default_branch": "main", "archived": False,
     "fork": True, "size": 10, "pushed_at": "2026-12-10T00:00:00Z"},
    {"full_name": "owner/archived", "default_branch": "main", "archived": True,
     "fork": False, "size": 10, "pushed_at": "2026-12-10T00:00:00Z"},
    {"full_name": "owner/stale", "default_branch": "main", "archived": False,
     "fork": False, "size": 10, "pushed_at": "2025-01-01T00:00:00Z"},
    {"full_name": "owner/empty", "default_branch": "main", "archived": False,
     "fork": False, "size": 0, "pushed_at": None},
    {"full_name": "owner/primary", "default_branch": "main", "archived": False,
     "fork": False, "size": 10, "pushed_at": "2026-12-10T00:00:00Z"},
]


class Runner:
    REPO = "owner/primary"
    REPOS = []

    def __init__(self, state, *, enabled=True, max_new_clones=2, rows=None, fail=False, login="owner"):
        self.STATE = Path(state)
        self.CONFIG = {"quiet_minutes": 30, "auto_discovery": {
            "enabled": enabled, "owners": ["owner"], "exclude": ["owner/secret"],
            "max_new_clones": max_new_clones}}
        self.rows = ROWS if rows is None else rows
        self.fail = fail
        self.login = login
        self.endpoint = None
        self.calls = 0

    def gh_json(self, args):
        self.calls += 1
        if self.fail:
            raise RuntimeError("forge unavailable")
        if args[:2] == ["api", "users/owner"]:
            return {"type": "User"}
        if args[:2] == ["api", "user"]:
            return {"login": self.login}
        if "--paginate" in args:
            self.endpoint = args[-1]
            return [self.rows[i:i + 100] for i in range(0, len(self.rows), 100)]
        return self.rows

    def now(self):
        return dt.datetime(2026, 12, 11, tzinfo=dt.timezone.utc)

    def iso(self):
        return "2026-12-11T00:00:00Z"


class TwoOwnerRunner(Runner):
    def __init__(self, state, **kwargs):
        super().__init__(state, **kwargs)
        self.CONFIG["auto_discovery"]["owners"] = ["owner", "other"]

    def gh_json(self, args):
        self.calls += 1
        if args[:2] in (["api", "users/owner"], ["api", "users/other"]):
            return {"type": "User"}
        if args[:2] == ["api", "user"]:
            return {"login": "owner"}
        owner = "other" if "/other/" in args[-1] else "owner"
        rows = [row for row in self.rows
                if row["full_name"].split("/", 1)[0] == owner]
        return [rows[i:i + 100] for i in range(0, len(rows), 100)]


def clone(state, slug):
    path = repo_registry.manual_clone(state, slug)
    (path / ".git").mkdir(parents=True, exist_ok=True)
    return path


class ListingTests(unittest.TestCase):
    def test_listing_reads_every_page(self):
        rows = [{"full_name": f"owner/repo-{i}", "default_branch": "main", "archived": False,
                 "fork": False, "size": 10, "pushed_at": "2026-12-10T00:00:00Z"}
                for i in range(201)]
        with tempfile.TemporaryDirectory() as td:
            listed = auto_repos._repo_list(Runner(td, rows=rows), "owner")
        self.assertEqual(len(listed), 201)
        self.assertEqual(listed[-1]["nameWithOwner"], "owner/repo-200")

    def test_organization_endpoint_is_used_for_an_org(self):
        class OrgRunner(Runner):
            def gh_json(self, args):
                self.calls += 1
                if args[:2] == ["api", "users/owner"]:
                    return {"type": "Organization"}
                self.endpoint = args[-1]
                return [[]]
        with tempfile.TemporaryDirectory() as td:
            runner = OrgRunner(td)
            self.assertEqual(auto_repos._repo_list(runner, "owner"), [])
        self.assertEqual(runner.endpoint, "orgs/owner/repos?per_page=100")

    def test_private_owner_uses_the_authenticated_inventory(self):
        rows = [{"full_name": "owner/private", "private": True, "default_branch": "main",
                 "archived": False, "fork": False, "size": 10,
                 "pushed_at": "2026-12-10T00:00:00Z"}]
        with tempfile.TemporaryDirectory() as td:
            runner = Runner(td, rows=rows)
            listed = auto_repos._repo_list(runner, "owner")
        self.assertEqual([row["nameWithOwner"] for row in listed], ["owner/private"])
        self.assertEqual(runner.endpoint, "user/repos?affiliation=owner&per_page=100")

    def test_another_personal_owner_keeps_the_public_inventory(self):
        with tempfile.TemporaryDirectory() as td:
            runner = Runner(td, login="someone-else", rows=[])
            self.assertEqual(auto_repos._repo_list(runner, "owner"), [])
        self.assertEqual(runner.endpoint, "users/owner/repos?per_page=100&type=owner")


class RefreshTests(unittest.TestCase):
    def test_dry_run_never_clones_or_writes(self):
        with tempfile.TemporaryDirectory() as td:
            runner = Runner(td)
            log = auto_repos.refresh(runner, dry=True)
            self.assertFalse((Path(td) / auto_repos.CATALOG).exists())
            self.assertTrue(any("would clone" in line for line in log))
            self.assertEqual(runner.calls, 3)
            self.assertFalse((Path(td) / auto_repos.CURSOR).exists())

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

    def test_a_size_zero_repository_with_commits_is_discovered(self):
        rows = [{"full_name": "owner/new", "default_branch": "main", "archived": False,
                 "fork": False, "size": 0, "pushed_at": "2026-12-10T00:00:00Z"}]
        with tempfile.TemporaryDirectory() as td:
            clone(td, "owner/new")
            auto_repos.refresh(Runner(td, rows=rows))
            entries = repo_registry.load_auto(Path(td) / auto_repos.CATALOG)
            self.assertEqual([entry["repo"] for entry in entries], ["owner/new"])

    def test_missing_clone_is_deferred_at_the_cap(self):
        with tempfile.TemporaryDirectory() as td:
            clone(td, "owner/agents")
            runner = Runner(td, max_new_clones=0)
            log = auto_repos.refresh(runner)
            entries = repo_registry.load_auto(Path(td) / auto_repos.CATALOG)
            self.assertEqual([e["repo"] for e in entries], ["owner/agents"])
            self.assertTrue(any("deferred" in line for line in log))

    def test_failed_clone_attempts_count_against_the_cap(self):
        with tempfile.TemporaryDirectory() as td:
            runner = Runner(td, max_new_clones=1)
            with mock.patch.object(review_transport, "provision", return_value=False) as provision:
                log = auto_repos.refresh(runner)
            self.assertEqual(provision.call_count, 1)
            self.assertTrue(any("deferred" in line for line in log))

    def test_deferred_attempts_rotate_between_refreshes(self):
        with tempfile.TemporaryDirectory() as td:
            runner = Runner(td, max_new_clones=1)
            attempts = []

            def fail(runner, slug):
                attempts.append(slug)
                return False

            with mock.patch.object(review_transport, "provision", side_effect=fail):
                auto_repos.refresh(runner)
                path = Path(td) / auto_repos.CATALOG
                old = time.time() - 3600
                os.utime(path, (old, old))
                auto_repos.refresh(runner)
            self.assertEqual(attempts, ["owner/agents", "owner/jcode"])

    def test_failed_owner_keeps_the_prior_catalog(self):
        with tempfile.TemporaryDirectory() as td:
            clone(td, "owner/agents")
            path = Path(td) / auto_repos.CATALOG
            auto_repos.refresh(Runner(td, max_new_clones=0))
            before = path.read_text()
            cursor = (Path(td) / auto_repos.CURSOR).read_text()
            old = time.time() - 3600
            os.utime(path, (old, old))
            with self.assertRaisesRegex(RuntimeError, "inventory incomplete"):
                auto_repos.refresh(Runner(td, max_new_clones=0, fail=True))
            self.assertEqual(path.read_text(), before)
            self.assertEqual((Path(td) / auto_repos.CURSOR).read_text(), cursor)

    def test_a_missing_queue_is_an_empty_pending_set(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(auto_repos._pending_repos(Runner(td)), set())

    def test_an_unreadable_queue_aborts_refresh_without_rewriting(self):
        for payload in (b"{", b'{"items": {}}', b"[]"):
            with self.subTest(payload=payload):
                with tempfile.TemporaryDirectory() as td:
                    clone(td, "owner/agents")
                    path = Path(td) / auto_repos.CATALOG
                    auto_repos.refresh(Runner(td, max_new_clones=0))
                    before = path.read_text()
                    (Path(td) / "queue.json").write_bytes(payload)
                    old = time.time() - 3600
                    os.utime(path, (old, old))
                    with self.assertRaises(ValueError):
                        auto_repos.refresh(Runner(td, max_new_clones=0))
                    self.assertEqual(path.read_text(), before)

    def test_fresh_catalog_skips_the_forge(self):
        with tempfile.TemporaryDirectory() as td:
            clone(td, "owner/agents")
            clone(td, "owner/jcode")
            runner = Runner(td)
            auto_repos.refresh(runner)
            before = runner.calls
            self.assertEqual(auto_repos.refresh(runner), [])
            self.assertEqual(runner.calls, before)

    def test_force_refreshes_a_fresh_catalog(self):
        with tempfile.TemporaryDirectory() as td:
            clone(td, "owner/agents")
            clone(td, "owner/jcode")
            runner = Runner(td)
            auto_repos.refresh(runner)
            before = runner.calls
            self.assertTrue(auto_repos.refresh(runner, force=True))
            self.assertGreater(runner.calls, before)

    def test_a_linked_worktree_clone_is_catalogued(self):
        with tempfile.TemporaryDirectory() as td:
            path = repo_registry.manual_clone(td, "owner/agents")
            path.mkdir(parents=True)
            (path / ".git").write_text("gitdir: /elsewhere\n")
            log = auto_repos.refresh(Runner(td, max_new_clones=0))
            entries = repo_registry.load_auto(Path(td) / auto_repos.CATALOG)
            self.assertEqual([entry["repo"] for entry in entries], ["owner/agents"])
            self.assertFalse(any("clone unavailable" in line for line in log))

    def test_a_pending_item_retains_an_ineligible_entry(self):
        with tempfile.TemporaryDirectory() as td:
            prior = {"repo": "owner/agents", "clone": str(clone(td, "owner/agents")),
                     "default_branch": "main", "discovery": {"push": True, "pr": True},
                     "floor": "2020-01-01T00:00:00Z", "findings": "issue"}
            path = Path(td) / auto_repos.CATALOG
            path.write_text(json.dumps([prior]))
            (Path(td) / "queue.json").write_text(json.dumps({"items": [
                {"id": "open-agents-pr7", "repo": "owner/agents", "state": "pending"}]}))
            old = time.time() - 3600
            os.utime(path, (old, old))
            log = auto_repos.refresh(Runner(td, rows=[]))
            entries = repo_registry.load_auto(path)
            self.assertEqual([entry["repo"] for entry in entries], ["owner/agents"])
            self.assertFalse(entries[0]["push"] or entries[0]["pr"])
            self.assertEqual(entries[0]["floor"], "2020-01-01T00:00:00Z")
            self.assertTrue(any("retained owner/agents" in line for line in log))

    def test_pending_issue_delivery_retains_an_ineligible_entry(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / auto_repos.CATALOG
            path.write_text(json.dumps([{
                "repo": "owner/agents", "clone": str(clone(td, "owner/agents")),
                "default_branch": "main", "discovery": {"push": True, "pr": False},
                "floor": "2020-01-01T00:00:00Z", "findings": "issue"}]))
            (Path(td) / "queue.json").write_text(json.dumps({"items": [
                {"id": "push-agents", "repo": "owner/agents", "state": "done",
                 "issue_pending": True}]}))
            old = time.time() - 3600
            os.utime(path, (old, old))
            auto_repos.refresh(Runner(td, rows=[]))
            entries = repo_registry.load_auto(path)
            self.assertEqual([entry["repo"] for entry in entries], ["owner/agents"])
            self.assertFalse(entries[0]["push"] or entries[0]["pr"])

    def test_an_excluded_repository_with_pending_work_is_retained(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / auto_repos.CATALOG
            path.write_text(json.dumps([{
                "repo": "owner/agents", "clone": str(clone(td, "owner/agents")),
                "default_branch": "main", "discovery": {"push": True, "pr": True},
                "floor": "2020-01-01T00:00:00Z", "findings": "issue"}]))
            (Path(td) / "queue.json").write_text(json.dumps({"items": [
                {"id": "open-agents-pr7", "repo": "owner/agents", "state": "reviewing"}]}))
            runner = Runner(td, rows=[])
            runner.CONFIG["auto_discovery"]["exclude"] = ["owner/agents"]
            old = time.time() - 3600
            os.utime(path, (old, old))
            auto_repos.refresh(runner)
            entries = repo_registry.load_auto(path)
            self.assertEqual([entry["repo"] for entry in entries], ["owner/agents"])
            self.assertFalse(entries[0]["push"] or entries[0]["pr"])

    def test_same_name_candidates_get_one_stable_winner(self):
        rows = [
            {"full_name": "owner/app", "default_branch": "main", "archived": False,
             "fork": False, "size": 10, "pushed_at": "2026-12-10T00:00:00Z"},
            {"full_name": "other/app", "default_branch": "main", "archived": False,
             "fork": False, "size": 10, "pushed_at": "2026-12-10T00:00:00Z"},
        ]
        with tempfile.TemporaryDirectory() as td:
            clone(td, "owner/app")
            clone(td, "other/app")
            log = auto_repos.refresh(TwoOwnerRunner(td, rows=rows))
            entries = repo_registry.load_auto(Path(td) / auto_repos.CATALOG)
            self.assertEqual([entry["repo"] for entry in entries], ["other/app"])
            self.assertTrue(any("name collision" in line for line in log))

    def test_an_existing_catalog_entry_wins_a_name_collision(self):
        rows = [
            {"full_name": "owner/app", "default_branch": "main", "archived": False,
             "fork": False, "size": 10, "pushed_at": "2026-12-10T00:00:00Z"},
            {"full_name": "other/app", "default_branch": "main", "archived": False,
             "fork": False, "size": 10, "pushed_at": "2026-12-10T00:00:00Z"},
        ]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / auto_repos.CATALOG
            path.write_text(json.dumps([{
                "repo": "owner/app", "clone": str(clone(td, "owner/app")),
                "default_branch": "main", "discovery": {"push": False, "pr": True},
                "floor": "2020-01-01T00:00:00Z", "findings": "issue"}]))
            clone(td, "other/app")
            old = time.time() - 3600
            os.utime(path, (old, old))
            log = auto_repos.refresh(TwoOwnerRunner(td, rows=rows))
            entries = repo_registry.load_auto(path)
            self.assertEqual([entry["repo"] for entry in entries], ["owner/app"])
            self.assertEqual(entries[0]["floor"], "2020-01-01T00:00:00Z")
            self.assertTrue(any("using owner/app" in line for line in log))

    def test_pending_name_is_reserved_before_candidate_selection(self):
        rows = [
            {"full_name": "other/app", "default_branch": "main", "archived": False,
             "fork": False, "size": 10, "pushed_at": "2026-12-10T00:00:00Z"},
        ]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / auto_repos.CATALOG
            path.write_text(json.dumps([{
                "repo": "owner/app", "clone": str(clone(td, "owner/app")),
                "default_branch": "main", "discovery": {"push": False, "pr": True},
                "floor": "2020-01-01T00:00:00Z", "findings": "issue"}]))
            (Path(td) / "queue.json").write_text(json.dumps({"items": [
                {"id": "app-pr1", "repo": "owner/app", "state": "reviewing"}]}))
            clone(td, "other/app")
            old = time.time() - 3600
            os.utime(path, (old, old))
            log = auto_repos.refresh(TwoOwnerRunner(td, rows=rows))
            entries = repo_registry.load_auto(path)
            self.assertEqual([entry["repo"] for entry in entries], ["owner/app"])
            self.assertTrue(any("name reserved by pending" in line for line in log))

    def test_an_ineligible_entry_without_pending_work_is_dropped(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / auto_repos.CATALOG
            path.write_text(json.dumps([{
                "repo": "owner/agents", "clone": str(clone(td, "owner/agents")),
                "default_branch": "main", "discovery": {"push": False, "pr": True},
                "floor": "2020-01-01T00:00:00Z", "findings": "issue"}]))
            (Path(td) / "queue.json").write_text(json.dumps({"items": [
                {"id": "open-agents-pr7", "repo": "owner/agents", "state": "done"}]}))
            old = time.time() - 3600
            os.utime(path, (old, old))
            auto_repos.refresh(Runner(td, rows=[]))
            self.assertEqual(repo_registry.load_auto(path), [])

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
            old = time.time() - 3600
            os.utime(path, (old, old))
            runner = Runner(td, max_new_clones=0)
            auto_repos.refresh(runner)
            self.assertGreater(runner.calls, 0)
            entries = repo_registry.load_auto(path)
            self.assertEqual(entries[0]["floor"], "2020-01-01T00:00:00Z")

    def test_an_eligible_repository_beyond_the_first_page_is_catalogued(self):
        rows = [{"full_name": f"owner/repo-{i}", "default_branch": "main", "archived": True,
                 "fork": False, "size": 10, "pushed_at": "2026-12-10T00:00:00Z"}
                for i in range(200)]
        rows.append({"full_name": "owner/repo-200", "default_branch": "main", "archived": False,
                     "fork": False, "size": 10, "pushed_at": "2026-12-10T00:00:00Z"})
        with tempfile.TemporaryDirectory() as td:
            clone(td, "owner/repo-200")
            auto_repos.refresh(Runner(td, rows=rows, max_new_clones=0))
            entries = repo_registry.load_auto(Path(td) / auto_repos.CATALOG)
            self.assertEqual([e["repo"] for e in entries], ["owner/repo-200"])


if __name__ == "__main__":
    unittest.main()

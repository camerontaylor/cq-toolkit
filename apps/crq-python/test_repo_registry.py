"""repo_registry: per-repo config parsing, rank mapping, scope globs (docs/multi-repo.md)."""
import unittest

import repo_registry

PRIMARY = "camerontaylor/cq-toolkit"


def entry(**over):
    base = {"repo": "camerontaylor/infra", "clone": "/srv/crq/infra"}
    base.update(over)
    return base


class ParseTests(unittest.TestCase):
    def test_missing_repos_key_keeps_single_repo(self):
        self.assertEqual(repo_registry.parse({"repo": PRIMARY}), [])
        self.assertEqual(repo_registry.parse({"repo": PRIMARY, "repos": []}), [])

    def test_defaults(self):
        (cfg,) = repo_registry.parse({"repo": PRIMARY, "repos": [entry()]})
        self.assertEqual(cfg["repo"], "camerontaylor/infra")
        self.assertEqual(cfg["name"], "infra")
        self.assertEqual(cfg["default_branch"], "main")
        self.assertEqual(cfg["default_ref"], "origin/main")
        self.assertTrue(cfg["push"])
        self.assertFalse(cfg["pr"])
        self.assertIsNone(cfg["floor"])
        self.assertIsNone(cfg["quiet_minutes"])
        self.assertEqual(cfg["include"], ["**"])
        self.assertEqual(cfg["exclude"], [])
        self.assertEqual(cfg["rank_tier"], repo_registry.DEFAULT_RANK)
        self.assertEqual(cfg["findings"], "issue")

    def test_explicit_values(self):
        (cfg,) = repo_registry.parse({"repo": PRIMARY, "repos": [entry(
            default_branch="trunk", discovery={"push": False, "pr": True},
            clone="  /srv/crq/infra  ",
            floor="2026-11-10T00:00:00Z", quiet_minutes=15, include=["bin/**"],
            exclude=["**/*.png", "secrets/*"], rank_tier=2, findings="none")]})
        self.assertEqual(cfg["default_ref"], "origin/trunk")
        self.assertEqual(cfg["clone"], "/srv/crq/infra")  # surrounding whitespace stripped
        self.assertFalse(cfg["push"])
        self.assertTrue(cfg["pr"])
        self.assertEqual(cfg["floor"], "2026-11-10T00:00:00Z")
        self.assertEqual(cfg["quiet_minutes"], 15)
        self.assertEqual(cfg["rank_tier"], 2)
        self.assertEqual(cfg["findings"], "none")

    def test_primary_repo_duplication_refused(self):
        with self.assertRaises(ValueError):
            repo_registry.parse({"repo": PRIMARY, "repos": [entry(repo=PRIMARY)]})

    def test_duplicate_repo_refused(self):
        with self.assertRaises(ValueError):
            repo_registry.parse({"repo": PRIMARY, "repos": [entry(), entry()]})

    def test_repo_identity_is_case_insensitive(self):
        # GitHub treats owner/name as case-insensitive: one repository, not two.
        with self.assertRaisesRegex(ValueError, "duplicated"):
            repo_registry.parse({"repo": PRIMARY, "repos": [
                entry(), entry(repo="CameronTaylor/Infra", clone="/srv/crq/infra2")]})
        with self.assertRaisesRegex(ValueError, "primary repo"):
            repo_registry.parse({"repo": PRIMARY, "repos": [entry(repo=PRIMARY.upper())]})
        with self.assertRaisesRegex(ValueError, "name collides"):
            repo_registry.parse({"repo": PRIMARY, "repos": [
                entry(), entry(repo="other/Infra", clone="/srv/crq/infra2")]})

    def test_duplicate_name_suffix_refused(self):
        with self.assertRaisesRegex(ValueError, "name collides"):
            repo_registry.parse({"repo": PRIMARY, "repos": [
                entry(), entry(repo="other/infra", clone="/srv/crq/infra2")]})

    def test_unknown_key_refused(self):
        with self.assertRaises(ValueError):
            repo_registry.parse({"repo": PRIMARY, "repos": [entry(priority=1)]})

    def test_bad_shapes_refused(self):
        base = {"repo": PRIMARY}
        for bad in (
            {"repos": {"repo": "a/b"}},                              # not a list
            {"repos": ["camerontaylor/infra"]},                      # not an object
            {"repos": [entry(repo="infra")]},                        # not owner/name
            {"repos": [entry(repo="camerontaylor/a b")]},            # space in slug
            {"repos": [entry(clone="")]},                            # missing clone path
            {"repos": [entry(default_branch="-main")]},              # bad branch
            {"repos": [entry(default_branch="a..b")]},
            {"repos": [entry(default_branch="a//b")]},
            {"repos": [entry(default_branch="refs.lock")]},
            {"repos": [entry(default_branch="release.lock/main")]},  # bad branch segment
            {"repos": [entry(default_branch="release/.hidden/main")]},
            {"repos": [entry(discovery={"pushes": True})]},          # unknown mode key
            {"repos": [entry(discovery={"push": "yes"})]},           # non-bool
            {"repos": [entry(floor="2026-11-10")]},                  # not an ISO Z timestamp
            {"repos": [entry(floor="2026-13-40T99:00:00Z")]},
            {"repos": [entry(quiet_minutes=0)]},
            {"repos": [entry(quiet_minutes="30")]},
            {"repos": [entry(rank_tier=1)]},                         # below MIN_RANK
            {"repos": [entry(rank_tier=5)]},                         # above MAX_RANK
            {"repos": [entry(rank_tier=3.0)]},
            {"repos": [entry(findings="comment")]},                  # unsupported mode
            {"repos": [entry(include=[])]},                          # include may not be empty
            {"repos": [entry(exclude=["a\nb"])]},                    # newline in glob
        ):
            with self.assertRaises(ValueError, msg=repr(bad)):
                repo_registry.parse({**base, **bad})

    def test_multi_segment_default_branch_stays_valid(self):
        (cfg,) = repo_registry.parse({"repo": PRIMARY, "repos": [
            entry(default_branch="release/main")]})
        self.assertEqual(cfg["default_ref"], "origin/release/main")


class RankTests(unittest.TestCase):
    def setUp(self):
        self.repos = repo_registry.parse({"repo": PRIMARY, "repos": [
            entry(rank_tier=2), entry(repo="camerontaylor/hart", clone="/srv/crq/hart")]})

    def test_legacy_and_primary_items_keep_kind_rank(self):
        self.assertIsNone(repo_registry.rank_for({"kind": "open"}, PRIMARY, self.repos))
        self.assertIsNone(repo_registry.rank_for({"kind": "open", "repo": PRIMARY}, PRIMARY, self.repos))

    def test_primary_and_configured_lookups_are_case_insensitive(self):
        # A differently-cased primary item keeps its kind rank (never DEFAULT_RANK).
        self.assertIsNone(repo_registry.rank_for(
            {"kind": "open", "repo": PRIMARY.upper()}, PRIMARY, self.repos))
        configured = repo_registry.by_repo(self.repos, "CameronTaylor/Infra")
        self.assertEqual(configured["rank_tier"], 2)
        self.assertEqual(repo_registry.rank_for(
            {"kind": "push-current", "repo": "CameronTaylor/Infra"}, PRIMARY, self.repos), 2)

    def test_foreign_repo_uses_configured_tier(self):
        self.assertEqual(repo_registry.rank_for(
            {"kind": "push-current", "repo": "camerontaylor/infra"}, PRIMARY, self.repos), 2)
        self.assertEqual(repo_registry.rank_for(
            {"kind": "push-current", "repo": "camerontaylor/hart"}, PRIMARY, self.repos), 3)

    def test_unknown_repo_defaults_between_ordinary_and_backfill(self):
        rank = repo_registry.rank_for({"kind": "open", "repo": "camerontaylor/gone"}, PRIMARY, self.repos)
        self.assertEqual(rank, repo_registry.DEFAULT_RANK)
        self.assertGreater(rank, 2)
        self.assertLess(rank, 4)


class ScopeTests(unittest.TestCase):
    def setUp(self):
        (self.cfg,) = repo_registry.parse({"repo": PRIMARY, "repos": [
            entry(exclude=["**/*.png", "vendored/**"])]})

    def test_default_include_matches_everything(self):
        self.assertTrue(repo_registry.in_scope(self.cfg, "bin/deploy.sh"))

    def test_exclude_wins(self):
        self.assertFalse(repo_registry.in_scope(self.cfg, "assets/logo.png"))
        self.assertFalse(repo_registry.in_scope(self.cfg, "vendored/lib/a.js"))

    def test_star_crosses_slash(self):
        (cfg,) = repo_registry.parse({"repo": PRIMARY, "repos": [entry(
            include=["dist/*"], exclude=[])]})
        self.assertTrue(repo_registry.in_scope(cfg, "dist/a/b.js"))
        self.assertFalse(repo_registry.in_scope(cfg, "src/a.js"))


class TargetTests(unittest.TestCase):
    def test_raw_policy_member_is_allowed(self):
        self.assertTrue(repo_registry.target_allowed(["main", "merge-queue"], None, "main"))

    def test_repository_default_branch_needs_no_policy_entry(self):
        self.assertTrue(repo_registry.target_allowed(["main"], "custom", "custom"))
        self.assertFalse(repo_registry.target_allowed(["main"], "custom", "release"))
        self.assertFalse(repo_registry.target_allowed(["main"], None, "custom"))
        for spelling in ("custom", "origin/custom"):
            self.assertTrue(repo_registry.target_allowed(["main"], "origin/custom", spelling))
        self.assertTrue(repo_registry.target_allowed(["origin/main"], None, "main"))
        self.assertTrue(repo_registry.target_allowed(["refs/heads/main"], "other", "main"))

    def test_branch_name_spellings_are_equivalent(self):
        for target in ("main", "origin/main", "refs/remotes/origin/main", "refs/heads/main"):
            with self.subTest(target=target):
                self.assertTrue(repo_registry.target_allowed(["main"], None, target))
                self.assertTrue(repo_registry.target_allowed([], "main", target))

    def test_unrelated_shapes_stay_verbatim(self):
        self.assertEqual(repo_registry.target_name("refs/tags/v1"), "refs/tags/v1")
        self.assertEqual(repo_registry.target_name(None), None)
        self.assertFalse(repo_registry.target_allowed(["main"], "main", "refs/tags/v1"))


class AutoDiscoveryTests(unittest.TestCase):
    def test_absent_block_is_off(self):
        self.assertIsNone(repo_registry.parse_auto({"repo": PRIMARY}))

    def test_defaults_are_pr_only_and_issue_free(self):
        cfg = repo_registry.parse_auto({"auto_discovery": {"owners": ["camerontaylor"]}})
        self.assertFalse(cfg["enabled"])
        self.assertFalse(cfg["push"])
        self.assertTrue(cfg["pr"])
        self.assertEqual(cfg["findings"], "none")
        self.assertEqual(cfg["rank_tier"], repo_registry.DEFAULT_RANK)
        self.assertEqual(cfg["active_days"], 30)
        self.assertEqual(cfg["refresh_minutes"], 60)
        self.assertEqual(cfg["max_new_clones"], 3)

    def test_unknown_or_malformed_keys_refuse(self):
        cases = ({"owners": ["camerontaylor"], "extra": True},
                 {"owners": []},
                 {"owners": ["bad/owner"]},
                 {"owners": ["camerontaylor"], "discovery": {"push": "yes"}},
                 {"owners": ["camerontaylor"], "active_days": 0},
                 {"owners": ["camerontaylor"], "exclude": ["not-a-slug"]},
                 {"owners": ["camerontaylor"], "findings": "noise"})
        for value in cases:
            with self.subTest(value=value), self.assertRaises(ValueError):
                repo_registry.parse_auto({"auto_discovery": value})

    def test_merge_keeps_configured_entries_authoritative(self):
        configured = repo_registry.parse({"repo": PRIMARY, "repos": [entry()]})
        auto = repo_registry.parse({"repo": PRIMARY, "repos": [
            entry(repo="camerontaylor/agents", clone="/s/a", findings="none"),
            entry(repo="camerontaylor/infra", clone="/s/other")]})
        merged = repo_registry.merge_auto(configured, auto)
        self.assertEqual([cfg["repo"] for cfg in merged],
                         ["camerontaylor/infra", "camerontaylor/agents"])
        self.assertEqual(merged[0]["clone"], "/srv/crq/infra")

    def test_merge_keeps_catalog_row_when_a_configured_name_collides(self):
        configured = repo_registry.parse({"repo": PRIMARY, "repos": [
            entry(repo="other/app", clone="/srv/crq/other-app")]})
        auto = repo_registry.parse({"repo": PRIMARY, "repos": [
            entry(repo="owner/app", clone="/srv/crq/owner-app")]})
        merged = repo_registry.merge_auto(configured, auto)
        self.assertEqual([cfg["repo"] for cfg in merged], ["other/app", "owner/app"])
        found = repo_registry.by_repo(merged, "owner/app")
        self.assertIsNotNone(found)
        self.assertEqual(found["clone"], "/srv/crq/owner-app")

    def test_startup_parse_validates_the_block(self):
        with self.assertRaises(ValueError):
            repo_registry.parse({"repo": PRIMARY, "auto_discovery": {"owners": []}})

    def test_catalog_is_ignored_without_an_enabled_block(self):
        import json, tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "auto.json"
            path.write_text(json.dumps([entry(), entry(repo=PRIMARY, clone="/s/primary")]))
            configured = repo_registry.parse({"repo": PRIMARY})
            self.assertEqual(repo_registry.configured_with_auto({"repo": PRIMARY}, path), configured)
            disabled = {"repo": PRIMARY, "auto_discovery": {"enabled": False, "owners": ["camerontaylor"]}}
            self.assertEqual(repo_registry.configured_with_auto(disabled, path), configured)
            enabled = {"repo": PRIMARY, "auto_discovery": {"enabled": True, "owners": ["camerontaylor"]}}
            self.assertEqual([cfg["repo"] for cfg in repo_registry.configured_with_auto(enabled, path)],
                             ["camerontaylor/infra"])

    def test_load_auto_skips_unreadable_and_foreign_rows(self):
        import json, tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "auto.json"
            self.assertEqual(repo_registry.load_auto(path), [])
            path.write_text("not json")
            self.assertEqual(repo_registry.load_auto(path), [])
            path.write_text(json.dumps([entry(), {"repo": "bad"}, "row"]))
            self.assertEqual([cfg["repo"] for cfg in repo_registry.load_auto(path)],
                             ["camerontaylor/infra"])


class ManualCloneTests(unittest.TestCase):
    def test_identity_keyed_path_under_state(self):
        from pathlib import Path
        self.assertEqual(repo_registry.manual_clone("/s", "CameronTaylor/Agents"),
                         Path("/s/review-repos/camerontaylor/agents"))
        self.assertEqual(repo_registry.manual_clone("/s", "camerontaylor/agents"),
                         repo_registry.manual_clone("/s", "CAMERONTAYLOR/AGENTS"))

    def test_malformed_slugs_have_no_clone(self):
        for slug in (None, "", "agents", "a/b/c", "../x", "a/..", "-a/b", "a/b\n"):
            with self.subTest(slug=slug):
                self.assertIsNone(repo_registry.manual_clone("/s", slug))

    def test_manual_clone_never_joins_configured_repos(self):
        repos = repo_registry.parse({"repo": PRIMARY, "repos": [entry()]})
        repo_registry.manual_clone("/s", "camerontaylor/agents")
        self.assertIsNone(repo_registry.by_repo(repos, "camerontaylor/agents"))


if __name__ == "__main__":
    unittest.main()

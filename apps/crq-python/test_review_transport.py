"""review_transport: origin/HEAD refresh and generated-clone repair."""
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import repo_registry
import review_transport


class Runner:
    REPO = "owner/primary"

    def __init__(self, state, repos=()):
        self.STATE = Path(state)
        self.REPOS = list(repos)


class DefaultBranchTests(unittest.TestCase):
    def test_origin_head_is_refreshed_before_it_is_read(self):
        calls = []

        def fake_git(cwd, *args):
            calls.append(args)
            if args[:2] == ("ls-remote", "--symref"):
                raise OSError("offline")
            if args == ("remote", "set-head", "origin", "--auto"):
                return b""
            if args[0] == "symbolic-ref":
                return b"origin/trunk\n"
            if args[0] == "rev-parse":
                return b"sha\n"
            raise AssertionError(args)

        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(review_transport.author_snapshot, "git", side_effect=fake_git):
            self.assertEqual(review_transport.default_branch_for(Runner(td), "other/repo"), "trunk")
        self.assertEqual(calls[0][:2], ("ls-remote", "--symref"))
        self.assertIn(("remote", "set-head", "origin", "--auto"), calls)

    def test_failed_refresh_falls_back_to_the_local_head(self):
        def fake_git(cwd, *args):
            if args[:2] == ("ls-remote", "--symref"):
                raise OSError("offline")
            if args == ("remote", "set-head", "origin", "--auto"):
                raise review_transport.author_snapshot.AuthorRefused("offline")
            if args[0] == "symbolic-ref":
                return b"origin/main\n"
            if args[0] == "rev-parse":
                return b"sha\n"
            raise AssertionError(args)

        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(review_transport.author_snapshot, "git", side_effect=fake_git):
            self.assertEqual(review_transport.default_branch_for(Runner(td), "other/repo"), "main")

    def test_a_non_origin_symbolic_ref_is_refused(self):
        def fake_git(cwd, *args):
            if args[:2] == ("ls-remote", "--symref"):
                raise OSError("offline")
            if args == ("remote", "set-head", "origin", "--auto"):
                return b""
            if args[0] == "symbolic-ref":
                return b"upstream/main\n"
            raise AssertionError(args)

        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(review_transport.author_snapshot, "git", side_effect=fake_git):
            self.assertIsNone(review_transport.default_branch_for(Runner(td), "other/repo"))

    def test_a_dangling_remote_branch_is_refused(self):
        def fake_git(cwd, *args):
            if args[:2] == ("ls-remote", "--symref"):
                raise OSError("offline")
            if args == ("remote", "set-head", "origin", "--auto"):
                return b""
            if args[0] == "symbolic-ref":
                return b"origin/gone\n"
            raise review_transport.author_snapshot.AuthorRefused("missing")

        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(review_transport.author_snapshot, "git", side_effect=fake_git):
            self.assertIsNone(review_transport.default_branch_for(Runner(td), "other/repo"))

    def test_an_advertised_default_is_fetched_before_origin_head(self):
        calls = []

        def fake_git(cwd, *args):
            calls.append(args)
            if args[:2] == ("ls-remote", "--symref"):
                return b"ref: refs/heads/trunk\tHEAD\nsha\tHEAD\n"
            if args[0] == "fetch":
                return b""
            if args[:2] == ("remote", "set-head"):
                return b""
            raise AssertionError(args)

        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(review_transport.author_snapshot, "git", side_effect=fake_git):
            self.assertEqual(review_transport.default_branch_for(Runner(td), "other/repo"), "trunk")
        self.assertEqual(calls[1][:3], ("fetch", "--quiet", "origin"))

    def test_an_advertised_default_survives_a_failed_fetch(self):
        def fake_git(cwd, *args):
            if args[:2] == ("ls-remote", "--symref"):
                return b"ref: refs/heads/trunk\tHEAD\n"
            if args[0] == "fetch":
                raise review_transport.author_snapshot.AuthorRefused("offline")
            if args[:2] == ("remote", "set-head"):
                return b""
            raise AssertionError(args)

        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(review_transport.author_snapshot, "git", side_effect=fake_git):
            self.assertEqual(review_transport.default_branch_for(Runner(td), "other/repo"), "trunk")

    def test_an_absent_remote_default_does_not_use_the_local_ref(self):
        def fake_git(cwd, *args):
            if args[:2] == ("ls-remote", "--symref"):
                return b""
            if args[0] == "symbolic-ref":
                return b"origin/main\n"
            if args[:2] == ("remote", "set-head"):
                return b""
            raise AssertionError(args)

        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(review_transport.author_snapshot, "git", side_effect=fake_git):
            self.assertIsNone(review_transport.default_branch_for(Runner(td), "other/repo"))

    def test_policy_allowance_skips_the_default_lookup(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(review_transport, "default_branch_for") as lookup:
            self.assertTrue(review_transport.target_authorized(
                Runner(td), "other/repo", "release", ["release"]))
        lookup.assert_not_called()

    def test_a_replayed_submit_skips_the_current_target_policy(self):
        runner = SimpleNamespace(STATE=Path("."), REPO="owner/primary",
                                 load_queue=lambda: {
                                     "items": [{"id": "item-1", "target": "release",
                                                "identity_inputs": {"repo": "owner/primary",
                                                                     "head_commit": "h", "head_tree": "t"}}],
                                     "review_requests": {"r1": {"item": "item-1"}}})
        req = {"op": "submit", "request_id": "r1",
               "inputs": {"repo": "owner/primary", "target": "release"}}
        policy = {"write": ["developer"], "enabled": True, "branches": []}
        with mock.patch.object(review_transport, "decode", return_value=req), \
                mock.patch.object(review_transport.queue_transport, "validate_policy",
                                  return_value=policy), \
                mock.patch.object(review_transport.admission, "retry",
                                  return_value={"state": "done"}), \
                mock.patch.object(review_transport.admission, "key_digest",
                                  return_value="key"), \
                mock.patch.object(review_transport, "history_projection", return_value={}), \
                mock.patch.object(review_transport, "history_cue", return_value={}), \
                mock.patch.object(review_transport.operation, "validate"), \
                mock.patch.object(review_transport, "target_authorized") as authorize:
            result = json.loads(review_transport.handle("ignored", runner, principal="developer",
                                                        policy=policy))
        authorize.assert_not_called()
        self.assertEqual(result["state"], "done")

    def test_new_submissions_provision_then_authorize_before_admission(self):
        for name, branches, target, allowed in (
                ("denied", [], "release", False),
                ("policy-allowed", ["release"], "release", True),
                ("default-allowed", [], "main", True)):
            with self.subTest(name=name):
                order = []
                runner = SimpleNamespace(STATE=Path("."), REPO="owner/primary",
                                         CONFIG={},
                                         iso=lambda: "2026-12-11T00:00:00Z",
                                         load_queue=lambda: {"items": [], "review_requests": {}})
                req = {"op": "submit", "request_id": "r1",
                       "inputs": {"repo": "other/repo", "target": target,
                                  "base_commit": "b" * 40, "head_commit": "h" * 40,
                                  "head_tree": "t" * 40}}
                policy = {"write": ["developer"], "enabled": True, "branches": branches}
                real_authorize = review_transport.target_authorized

                def provision(*args):
                    order.append("provision")
                    return True

                def authorize(*args):
                    order.append("authorize")
                    return real_authorize(*args)

                with mock.patch.object(review_transport, "decode", return_value=req), \
                        mock.patch.object(review_transport.queue_transport, "validate_policy",
                                          return_value=policy), \
                        mock.patch.object(review_transport.admission, "retry", return_value=None), \
                        mock.patch.object(review_transport.admission, "key_digest", return_value="key"), \
                        mock.patch.object(review_transport, "provision", side_effect=provision), \
                        mock.patch.object(review_transport, "target_authorized", side_effect=authorize), \
                        mock.patch.object(review_transport, "default_branch_for", return_value="main"), \
                        mock.patch.object(review_transport, "clone_for", return_value=Path("/clone")), \
                        mock.patch.object(review_transport.author_snapshot, "git", return_value=b""), \
                        mock.patch.object(review_transport, "profile", return_value={}), \
                        mock.patch.object(review_transport, "resolve", return_value={}), \
                        mock.patch.object(review_transport, "history_projection", return_value={"repeat": False}), \
                        mock.patch.object(review_transport.operation, "validate"), \
                        mock.patch.object(review_transport.admission, "admit",
                                          side_effect=RuntimeError("admitted")):
                    if allowed:
                        with self.assertRaisesRegex(RuntimeError, "admitted"):
                            review_transport.handle("ignored", runner, principal="developer", policy=policy)
                    else:
                        with self.assertRaisesRegex(ValueError, "target branch denied"):
                            review_transport.handle("ignored", runner, principal="developer", policy=policy)
                self.assertEqual(order[:2], ["provision", "authorize"])


class ProvisionTests(unittest.TestCase):
    def _runner(self, td, repos=()):
        return SimpleNamespace(STATE=Path(td), REPO="owner/primary", CLONE=Path(td) / "primary",
                               REPOS=list(repos))

    @staticmethod
    def _fake_git(cwd, *args):
        if args[:2] == ("remote", "get-url"):
            return b"https://github.com/owner/primary"
        raise AssertionError(args)

    def test_a_generated_entry_with_a_missing_clone_is_recreated(self):
        with tempfile.TemporaryDirectory() as td:
            path = repo_registry.manual_clone(td, "other/repo")
            runner = self._runner(td, [{"repo": "other/repo", "clone": str(path)}])

            def fake_run(argv, **kwargs):
                (Path(argv[-1]) / ".git").mkdir(parents=True)
                return SimpleNamespace(returncode=0)

            with mock.patch.object(review_transport.author_snapshot, "git", side_effect=self._fake_git), \
                    mock.patch.object(review_transport.subprocess, "run", side_effect=fake_run):
                self.assertTrue(review_transport.provision(runner, "other/repo"))
            self.assertTrue((path / ".git").is_dir())

    def test_a_generated_entry_with_a_clone_is_used_without_git(self):
        with tempfile.TemporaryDirectory() as td:
            path = repo_registry.manual_clone(td, "other/repo")
            (path / ".git").mkdir(parents=True)
            runner = self._runner(td, [{"repo": "other/repo", "clone": str(path)}])
            with mock.patch.object(review_transport.subprocess, "run") as run:
                self.assertTrue(review_transport.provision(runner, "other/repo"))
            run.assert_not_called()

    def test_a_configured_custom_clone_is_never_relocated(self):
        with tempfile.TemporaryDirectory() as td:
            runner = self._runner(td, [{"repo": "other/repo", "clone": "/nonexistent/other"}])
            with mock.patch.object(review_transport.subprocess, "run") as run:
                self.assertTrue(review_transport.provision(runner, "other/repo"))
            run.assert_not_called()

    def test_a_configured_worktree_at_the_manual_path_is_usable(self):
        with tempfile.TemporaryDirectory() as td:
            path = repo_registry.manual_clone(td, "other/repo")
            path.mkdir(parents=True)
            (path / ".git").write_text("gitdir: /elsewhere\n")
            runner = self._runner(td, [{"repo": "other/repo", "clone": str(path)}])
            with mock.patch.object(review_transport.subprocess, "run") as run:
                self.assertTrue(review_transport.provision(runner, "other/repo"))
            run.assert_not_called()

    def test_the_primary_needs_no_clone(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertTrue(review_transport.provision(self._runner(td), "owner/primary"))

    def test_a_stale_generated_row_for_the_primary_needs_no_clone(self):
        with tempfile.TemporaryDirectory() as td:
            path = repo_registry.manual_clone(td, "owner/primary")
            runner = self._runner(td, [{"repo": "owner/primary", "clone": str(path)}])
            with mock.patch.object(review_transport.subprocess, "run") as run:
                self.assertTrue(review_transport.provision(runner, "owner/primary"))
            run.assert_not_called()

    def test_a_malformed_slug_is_refused_without_git(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(review_transport.subprocess, "run") as run:
                self.assertFalse(review_transport.provision(self._runner(td), "../x"))
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()

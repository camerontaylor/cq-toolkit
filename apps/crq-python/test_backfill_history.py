"""Three current source classes are collected; retired catalog rows still import."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from types import SimpleNamespace

import backfill_history as history
import review_ledger as ledger
from test_backfill_accounting import Fixture

AT = "2026-10-30T00:00:00Z"


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.f = Fixture(Path(self.tmp.name) / "repo")
        self.t = self.f.commit({"a": b"one\ntwo\n"})
        self.value = self.f.full_review(self.t, "a", [[1, 2]])

    def envelope(self):
        return {"authenticated": True, "repo": ledger.REPO, "producer": "crq-runner-app", "exit_code": 0,
                "completed_at": AT, "review_payload": copy.deepcopy(self.value["payload"])}

    def stream(self, files=None, head=None):
        return ledger.canonical({"type": "complete", "status": "review_completed", "head": head or self.value["payload"]["head"],
                                 "reviewedFiles": files if files is not None else self.value["payload"]["input_scope"]})

    def test_real_092_terminal_keeps_string_names_and_exact_hunk_intersection(self):
        root = Path(__file__).resolve().parents[2]
        raw = (Path(__file__).parent / "fixtures/coderabbit-0.9.2-terminal.json").read_bytes()
        witness = json.loads((root / "docs/backfill-protocol/reviewer-verification-092-20261031.json").read_text())
        import hashlib
        self.assertEqual(hashlib.sha256(raw).hexdigest(), witness["terminal_fixture_sha256"])
        terminal = json.loads(raw)
        names = terminal["reviewedFiles"]
        self.assertEqual(len(names), 51)
        self.assertTrue(all(isinstance(n, str) for n in names))
        self.assertNotIn("head", terminal)
        self.assertNotIn("version", terminal)
        # Bind the exact real terminal shape to a controlled Git fixture. This
        # tests parsing/intersection, not historical credit for the witnessed run.
        files = {name: b"before\n" for name in names + ["unconfirmed.txt"]}
        base = self.f.commit(files)
        head = self.f.commit({name: b"after\n" for name in files})
        item = {"head": head, "base": base, "attempt_id": "fixture-attempt"}
        meta = {"head": head, "base": base, "run_id": "fixture-run"}
        scope = history.submitted_scope(self.f.repo, base, head)
        proof = {**item, "run_id": meta["run_id"], "cli_version": "0.9.2",
                 "format": "coderabbit-agent-0.9.2", "submitted_scope": scope}
        stream = json.dumps({"type": "review_context", "baseCommit": base}).encode() + b"\n" + raw
        rows = history.adapted_terminal_scope(self.f.repo, stream, item, meta, proof)
        self.assertEqual({row["path"] for row in rows}, set(names))
        self.assertTrue(all(row["intervals"] == [[1, 1]] for row in rows))
        policy = json.loads((root / "policy/review-limits.json").read_text())
        self.assertEqual(policy["reviewer"]["max_files"], witness["verified_bounds"]["max_files"])
        self.assertEqual(policy["reviewer"]["max_diff_bytes"], witness["verified_bounds"]["max_diff_bytes"])
        for key in ("max_file_bytes", "max_total_bytes"):
            self.assertEqual(policy[key], witness["verified_bounds"][key])

    def test_real_099_terminal_keeps_string_names(self):
        raw = (Path(__file__).parent / "fixtures/coderabbit-0.9.9-terminal.json").read_bytes()
        terminal = json.loads(raw)
        names = terminal["reviewedFiles"]
        self.assertEqual(len(names), 20)
        self.assertTrue(all(isinstance(name, str) for name in names))
        self.assertEqual(history.REVIEWER_FORMATS["0.9.9"], "coderabbit-agent-0.9.9")

    def test_099_name_only_credit_covers_every_submitted_hunk(self):
        base = self.f.commit({"a": b"1\n2\n3\n4\n5\n6\n"})
        head = self.f.commit({"a": b"1\nx\n3\n4\n5\ny\n"})
        item = {"head": head, "base": base, "attempt_id": "attempt"}
        meta = {"head": head, "base": base, "run_id": "run"}
        submitted = history.submitted_scope(self.f.repo, base, head)
        self.assertEqual(submitted[0]["intervals"], [[2, 2], [6, 6]])
        proof = {"cli_version": "0.9.9", "format": "coderabbit-agent-0.9.9", **item,
                 "run_id": "run", "submitted_scope": submitted}
        raw = (json.dumps({"type": "review_context", "baseCommit": base}) + "\n" + json.dumps({
            "type": "complete", "status": "review_completed", "outcome": "completed",
            "reviewedFiles": ["a"]})).encode()
        rows = history.adapted_terminal_scope(self.f.repo, raw, item, meta, proof)
        self.assertEqual(rows, submitted)

    def test_names_adapter_credits_only_confirmed_submitted_hunks(self):
        base = self.f.commit({"a": b"before\n", "b": b"before\n", "deleted": b"old\n"})
        head = self.f.commit({"a": b"after\n", "b": b"after\n", "deleted": None})
        item = {"head": head, "base": base, "attempt_id": "attempt"}
        meta = {"head": head, "base": base, "run_id": "run"}
        proof = {"cli_version": "0.8.2", "format": "coderabbit-agent-0.8.2", **item,
                 "run_id": "run", "submitted_scope": history.submitted_scope(self.f.repo, base, head)}
        def stream(names, **changes):
            return (json.dumps({"type": "review_context", "baseCommit": base}) + "\n" + json.dumps({
                "type": "complete", "status": "review_completed", "outcome": "completed",
                "reviewedFiles": names, **changes})).encode()
        for version in ("0.8.2", "0.9.2", "0.9.9"):
            evidence = {**proof, "cli_version": version, "format": "coderabbit-agent-" + version}
            rows = history.adapted_terminal_scope(self.f.repo, stream(["a", "deleted"]), item, meta, evidence)
            self.assertEqual([r["path"] for r in rows], ["a"])
            self.assertEqual(rows[0]["intervals"], [[1, 1]])
        rows = history.adapted_terminal_scope(self.f.repo, stream(["a", "deleted"]), item, meta, proof)
        self.assertEqual([r["path"] for r in rows], ["a"])
        self.assertEqual(rows[0]["intervals"], [[1, 1]])
        for raw, evidence in ((stream(["unexpected"]), proof), (stream(["a", "a"]), proof),
                              (stream(["a"], status="skipped"), proof),
                              (stream(["a"]), {**proof, "cli_version": "next"}),
                              (stream(["a"]), {**proof, "cli_version": "0.9.2"}),
                              (stream(["a"]), {**proof, "cli_version": "0.9.1", "format": "coderabbit-agent-0.9.1"}),
                              (stream(["a"]), {**proof, "attempt_id": "wrong"}),
                              (stream(["a"]), {**proof, "submitted_scope": []})):
            with self.assertRaises(ledger.IntegrityError):
                history.adapted_terminal_scope(self.f.repo, raw, item, meta, evidence)

    def test_positive_credit_duplicate_cross_class_and_repeat_idempotence(self):
        raw, envelope = self.stream(), self.envelope()
        first, result = history.import_source(self.f.repo, self.f.store, history.CLASSES[0], "vendor-1", raw, envelope, AT, [])
        self.assertEqual(result["payload"]["result"], "credited")
        repeated, same = history.import_source(self.f.repo, self.f.store, history.CLASSES[0], "vendor-1", raw, envelope, AT, first)
        self.assertFalse(repeated); self.assertEqual(same, result)
        alias, result = history.import_source(self.f.repo, self.f.store, history.CLASSES[1], "vendor-1", raw, envelope, AT, first)
        self.assertEqual(result["payload"]["result"], "duplicate")
        ledger.validate_sequence(first + alias)

    def test_vendor_metadata_numbers_and_blank_lines_preserve_strict_scope(self):
        raw = b'{"type":"heartbeat","duration":1.5}\n\n' + self.stream() + b'\n'
        self.assertEqual(history.terminal_scope(raw, self.value["payload"]["head"]), self.value["payload"]["input_scope"])
        with self.assertRaises(ledger.IntegrityError):
            history.terminal_scope(b'{"type":"heartbeat","type":"complete"}\n' + self.stream(), self.value["payload"]["head"])
        invalid = ledger.loads(self.stream()); invalid["reviewedFiles"][0]["intervals"] = [[1.5, 2]]
        with self.assertRaises(ledger.IntegrityError):
            history.terminal_scope(json.dumps(invalid).encode(), self.value["payload"]["head"])
        invalid["reviewedFiles"][0]["intervals"] = [[1, 2**54]]
        with self.assertRaises(ledger.IntegrityError):
            history.terminal_scope(json.dumps(invalid).encode(), self.value["payload"]["head"])

    def test_wrong_head_author_path_only_and_walkthrough_never_credit(self):
        cases = [(self.stream(head="f" * 40), self.envelope()),
                 (self.stream(files=["a"]), self.envelope()),
                 (b'{"body":"No actionable comments"}', self.envelope())]
        author = self.envelope(); author["author_cycle"] = True
        cases.append((self.stream(), author))
        for raw, envelope in cases:
            events, result = history.import_source(self.f.repo, self.f.store, history.CLASSES[0], "vendor-1", raw, envelope, AT, [])
            self.assertNotEqual(result["payload"]["result"], "credited")
            self.assertFalse(any(ledger.creditable(v) for v in events))
            for ref in result["payload"]["artifacts"]:
                self.f.store.verify(ref)

    def test_all_three_classes_report_gaps_and_github_requires_exact_authenticated_scope(self):
        catalog = [{"class": kind, "id": str(i), "raw": b"{}", "envelope": {"review": {"id": str(i), "body": "x", "authorLogin": "u"}}}
                   for i, kind in enumerate(history.CLASSES)]
        events, report = history.import_catalog(self.f.repo, self.f.store, catalog, AT, [])
        self.assertEqual(set(report), set(history.CLASSES)); self.assertEqual(len(events), 5)
        # The github-agent-review class also emits its report record (the
        # body "x" row normalizes), so the sequence carries 2 review events
        # and 3 import results; none of them earns credit.
        self.assertTrue(all(r["sources"] == 1 for r in report.values()))
        self.assertFalse(any(ledger.creditable(v) for v in events))
        envelope = self.envelope(); envelope["producer"] = "coderabbitai[bot]"
        raw = ledger.canonical({"id": 123, "commit_id": self.value["payload"]["head"], "user": {"login": "coderabbitai[bot]", "type": "Bot"}})
        _, gap = history.import_source(self.f.repo, self.f.store, "github-app-review", "123", raw, envelope, AT, [])
        self.assertEqual(gap["payload"]["result"], "unverified")
        envelope["scope_artifact"] = self.f.store.put(self.stream())
        credited, result = history.import_source(self.f.repo, self.f.store, "github-app-review", "123", raw, envelope, AT, [])
        self.assertEqual(result["payload"]["result"], "credited")

    def test_retired_promotion_catalog_rows_import_unverified_and_repeat_is_idempotent(self):
        catalog = [{"class": "promotion-range", "id": "audit:abc", "raw": b"{}",
                    "envelope": {"authenticated": True, "repo": ledger.REPO,
                                 "producer": "crq-runner-app"}}]
        generated, report = history.import_catalog(self.f.repo, self.f.store, catalog, AT, [])
        self.assertEqual(len(generated), 1)
        disposition = generated[0]
        self.assertEqual(disposition["payload"]["result"], "unverified")
        self.assertIn("retired promotion source", disposition["payload"]["reason"])
        self.assertFalse(ledger.creditable(disposition))
        for ref in disposition["payload"]["artifacts"]:
            self.f.store.verify(ref)
        self.assertEqual(report["promotion-range"],
                         {"sources": 1, "results": {"unverified": 1}})
        repeated, _ = history.import_catalog(self.f.repo, self.f.store, catalog, AT, generated)
        self.assertEqual(repeated, [])

    def test_mixed_catalog_imports_current_rows_alongside_retired_rows(self):
        catalog = [
            {"class": history.CLASSES[0], "id": "vendor-1", "raw": self.stream(),
             "envelope": self.envelope()},
            {"class": "promotion-range", "id": "audit:abc", "raw": b"{}",
             "envelope": {"authenticated": True}},
        ]
        generated, report = history.import_catalog(self.f.repo, self.f.store, catalog, AT, [])
        self.assertEqual(report[history.CLASSES[0]]["results"], {"credited": 1})
        self.assertEqual(report["promotion-range"]["results"], {"unverified": 1})
        self.assertTrue(any(value["event_type"] == "review" for value in generated))
        ledger.validate_sequence(generated)

    def test_interrupted_agent_review_import_retries_without_minting_a_second_review(self):
        # An import interrupted after spooling the github-agent-review but
        # before its disposition retries at a later timestamp: the retained
        # review is reused unchanged (same id, same retained artifact) so the
        # retry mints only the missing disposition and the sequence stays
        # valid (no source-evidence conflict blocking publication).
        catalog = [{"class": "github-agent-review", "id": "rev-9", "raw": b"review body",
                    "envelope": {"review": {"id": "rev-9", "body": "x", "authorLogin": "u"}}}]
        LATER = "2026-10-30T06:00:00Z"
        first, _ = history.import_catalog(self.f.repo, self.f.store, catalog, AT, [])
        reviews = [v for v in first if v["event_type"] == "review"]
        self.assertEqual(len(reviews), 1)
        interrupted = reviews + [v for v in first if v["event_type"] != "review"][:0]
        retry, _ = history.import_catalog(self.f.repo, self.f.store, catalog, LATER, interrupted)
        self.assertEqual([v["event_type"] for v in retry], ["import-result"])
        self.assertEqual(len(retry), 1)
        sequence = interrupted + retry
        ledger.validate_sequence(sequence)
        self.assertEqual([v for v in sequence if v["event_type"] == "review"], reviews)
        self.assertEqual(retry[0]["payload"]["review_id"], reviews[0]["id"])
        self.assertIn("already recorded", retry[0]["payload"]["reason"])
        for ref in retry[0]["payload"]["artifacts"]:
            self.f.store.verify(ref)

    def test_collectors_retain_all_classes_and_paginated_api_bytes_without_credit(self):
        state = Path(self.tmp.name) / "state"
        (state / "receipts").mkdir(parents=True)
        raw = ledger.canonical({"run_id": "receipt-1", "started_at": AT, "paths": ["a"]})
        import hashlib
        (state / "receipts" / (hashlib.sha256(raw).hexdigest() + ".json")).write_bytes(raw)
        queue = {"items": [{"id": "merged-1", "kind": "merged", "cycles": [{"run_id": "run-1", "completed_at": AT}]}],
                 "promotion_audit": {"records": [{"at": AT, "head": self.t}]}}
        prs = ledger.canonical([[{"number": 1, "merged_at": AT}], [{"number": 2, "merged_at": None}]])
        api = {"id": 123, "commit_id": self.t, "submitted_at": AT, "user": {"login": "coderabbitai[bot]", "type": "Bot"}}
        human = {"id": 9, "node_id": "PRR_h", "commit_id": self.t, "submitted_at": AT,
                 "body": "agent lane pass", "state": "COMMENTED",
                 "user": {"login": "helper-agent", "type": "User"}}
        reviews = ledger.canonical([[], [api, human]])
        with mock.patch.object(history.subprocess, "run", side_effect=[SimpleNamespace(stdout=prs), SimpleNamespace(stdout=reviews)]) as fetch:
            result = history.collect_sources(queue, state, self.f.store, github=lambda: history.github_sources(self.f.store))
        self.assertEqual(fetch.call_count, 2)
        self.assertTrue(all("--paginate" in call.args[0] and "--slurp" in call.args[0] for call in fetch.call_args_list))
        self.assertEqual({s["class"] for s in result["sources"]}, set(history.CLASSES))
        catalog = []
        for source in result["sources"]:
            self.f.store.verify(source["raw_artifact"])
            catalog.append({**source, "raw": Path(source["raw_artifact"]["location"]).read_bytes()})
        events, report = history.import_catalog(self.f.repo, self.f.store, catalog, AT, [])
        self.assertFalse(any(ledger.creditable(v) for v in events))
        self.assertTrue(all(r["sources"] == 1 for r in report.values()))
        gh = next(s for s in result["sources"] if s["class"] == "github-app-review")
        for ref in gh["envelope"]["transport"].values():
            if isinstance(ref, dict):
                self.f.store.verify(ref)


if __name__ == "__main__":
    unittest.main()

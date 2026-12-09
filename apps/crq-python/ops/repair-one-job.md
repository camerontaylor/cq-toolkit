# Explicit one-job preparation and repair

Since 2026-11-02 (owner: "turn on the fixers; cq/GLM only") committed policy
enables repair, and path/timer invocations with no selector drain the inbox
automatically (see the crq-python README). This document covers the separate
operator path: preparing a revalidated current-tip job from a historical one,
then repairing exactly that job. Sections below that describe Codex/Paseo lanes
or a held activation are historical; no committed role uses those drivers now.

## Activating the drain on a host

1. Deploy a runner containing this change; set the private overlay's
   `repair.enabled` to `true` (it is a host switch; `false` keeps repair off).
2. Write `~/.config/crq/repair.env` (mode 0600, outside Git) with the provider
   keys the configured roles and `fallback_models` use: `ZAI_API_KEY`,
   `OPENCODE_GO_API_KEY` + `OPENCODE_GO_BASE_URL`, `DEEPSEEK_API_KEY`. If any cq
   role has no ready provider in its chain, the service refuses before any dispatch.
3. `repair.cq_bin` must point at a built cq `dist/cli.js` whose directory also
   holds `driver/ai-sdk/index.js` and `driver/served-model.js` (judge bridge).
4. Install the rendered units, then:
   `systemctl --user daemon-reload && systemctl --user enable --now crq-repair.timer crq-repair.path`.

## Prepare a new current-tip job

After verifying the finding against the current tip, an operator agent may run:

```sh
python3 crq.py repair-prepare <historical-job-id> \
  --source-sha <full-current-main-sha> \
  --revalidation <private-reviewed-evidence-json>
```

Add `--instructions-file <utf8-file>` to attach up to 2,000 characters of concrete
fix guidance. It is retained as `revalidation.fix_instructions`, contributes to
the retry identity, and is secret-scanned before enrollment. CQ includes it in
the bounded fixer body; other fixer drivers receive the revalidation payload.
Guidance does not expand scope, bypass checks, or authorize publishing. Changing
it creates a new retry subject to the existing per-pin round ceiling.

The existing tick lock covers preparation. Evidence must bind `source_sha`,
`finding_sha256` (SHA256 of canonical sorted compact finding JSON),
`source_blob_sha`, `verdict: "still-valid"`, a named `reviewer`, and a concrete
`reason`. Structural binding is not proof the reviewer is independent or the
reason technically correct. Routine implementation choices belong to the agent;
escalate to the owner only when resolution entails a substantial architectural
change or disruptive behavior. Multiple acceptable fixes do not require an
owner decision.

The historical inbox file, source pin, run, verdict and queue state are not
rewritten. A deterministic NEW job and NEW repair-run record link `origin_job`
and preserve evidence identity. No review cycle is fabricated. Repeated identical
preparation is idempotent and current-pin round ceilings remain. The full pinned
source file goes through the same path-scoped denylist and gitleaks policy before
it can become model context. A failed scan enrolls nothing. Incomplete preparation
cannot dispatch without the matching tick-owned queue record.

## Select exactly one job

Only after separate exact-configuration approval and hard-budget evidence:

```sh
python3 crq_repair.py --job <new-job-id> \
  --source-sha <full-prepared-current-source-sha> \
  --finding-sha256 <full-finding-sha256>
```

No glob or inbox enumeration occurs. Historical jobs cannot be silently repinned.
Selection verifies exact job identity, finding digest, current tip, revalidation,
lineage, and the one-job queued record under the repair-service lock. It refuses
if the queue tip moved, so revalidate and prepare a new job through the tick owner.
The detached worker remains unable to write the queue, push or call GitHub.

Fixer and judge payloads contain a pinned Git-object source snapshot, its blob
SHA, full source SHA, finding digest and historical lineage. The snapshot reads
no working-tree path or symlink target. It preserves source line numbering,
returns at most 16,000 excerpt characters and marks incomplete context. Judges
must return `unsure` rather than guess when the excerpt cannot establish validity.
CQ judges retain `toolPolicy.mode=none` and read-only sandbox policy. Those policies
remove model filesystem/command authority. This is not proof of Codex/Paseo
read-only capability, nor a hard token budget. Terminal results carry source and
finding bindings which the tick rechecks before harvesting.

Publication remains the tick's verified, final-secret-scanned path. A local
FIXED verdict or ordinary development commit does not resolve the old queue job.
Reconcile only after shipped code and verified disposition evidence. Existing
normal non-author I2 and exact candidate CI requirements remain.

## Budget and credential blockers

All configured Codex/Paseo lanes still require the existing verified-launcher
flags and a verified Paseo read-only mode. None is set or inferred here. CQ's
completed-step `stopWhen` observes usage after a request, so it is not a strict
pre-request ceiling. A model prompt, post-hoc accounting or process timeout
cannot establish a hard token budget.

A strict guard must reserve the complete input/context, schemas, prior transcript,
reasoning and provider-enforced maximum output before EVERY request. Refuse if a
trusted exact tokenizer or conservative proven bound is unavailable, if the
reservation exceeds the remaining whole-job ceiling, or if the provider cannot
enforce that output reservation. Account for repeated input/cache tokens and
all retries/structured-output repair. A whole-job wall-clock guard must remain
alive through all children, attempts, judge and mechanical stages, terminating
only the exact owned process group. Remote Paseo requires a persistent per-agent
guard, not a wrapper around background creation. The inspected interfaces do not
supply verified hard capability. Therefore this path remains BLOCKED for spend.

Proposed first automated job envelope, NOT operational evidence: one revalidated
heavy-lock finding at the exact current source, 32,000 tokens for the whole job,
at most 8,000 per dispatch across three fixer attempts and one judge, 120 seconds
per model dispatch and 600 seconds for the whole job including mechanical work.
Current source cannot enforce that whole-job envelope. The existing default-window
A0/A1 model is `zai/glm-5.3-flash`; A2 is `gpt-6.1-sol`, which separately lacks a
verified Codex hard-budget launcher. No role is silently changed to bypass it.

Encrypted CQ credential presence is not service availability. Proposed wiring is
only the existing encrypted-secret render path into a private CQ-only
`EnvironmentFile`, holding only the provider keys listed in step 2. Do not inherit
broader secret environments, print values, store plaintext in Git or alter signer
units, custody, keys or transport. Confirm names/presence and modes only. The
repair service currently has no such verified environment wiring.

## Operational recovery versus owner decisions

`needs-human` currently also holds operational failures. It is not evidence
that owner judgment is required. Check the latest finding event and retained
repair artifacts before deciding what to do:

- Missing source or invalid quoted lines: investigate the pinned source. Triage
  includes cited late-file regions on escalation and can recover an exact quote
  at a unique current location. It still refuses ambiguous or changed quotes.
- Scanner refusal: inspect the scan report and repair the context or source;
  never bypass the scan or send rejected bytes to a model.
- Connection failures or exhausted worker steps: preserve the original result
  and worktree, then revalidate and prepare a bounded retry with concrete guidance.
- An unchanged or already-satisfied report: verify source evidence and record the
  disposition rather than treating the worker's prose alone as proof of a fix.
- Protected configuration: use an ordinary reviewed feature branch and the
  canonical template; a repair-worker refusal does not imply a policy decision.

The existing terminal exclusion and per-pin ceiling remain. Automated routing
still needs to distinguish these operational cases from disruptive changes,
reuse retained-work recovery, and reconcile evidenced unchanged outcomes.
Do not turn every terminal failure back into an unlimited model retry.

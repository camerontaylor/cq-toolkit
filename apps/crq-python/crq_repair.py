#!/usr/bin/env python3
"""Detached repair drain. Backfill delivery uses the tick lock; no GitHub/push."""
import argparse
import contextlib
import copy
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import random
import re
import shutil
import signal
import sys
import tempfile
import time
import traceback
from zoneinfo import ZoneInfo
from crq_repair import DetectorUnavailable, atomic, command, git, hack_detector, utc, verify
from crq_repair.drivers import cq, codex, paseo
from crq_repair.retain import UnsupportedUntracked, retain, untracked_directories
from crq_repair.bounded import drain_job, drain_order, require_canonical_delivery, select_job, source_snapshot

ROOT = Path(__file__).resolve().parent
DEFAULT_RATE_LIMIT_PAUSE = dt.timedelta(minutes=30)
MAX_RATE_LIMIT_PAUSE = dt.timedelta(hours=24)
TICK_LOCK_WAIT_S = 300
# The only stamp shape remember_provider_limit persists (the policy schema's
# provider-cooldowns value pattern). Anything else in the state file is corrupt.
COOLDOWN_STAMP = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z')
# Fail-closed marker dispatch_paused returns while persisted provider-cooldowns
# state is corrupt: never a live timestamp, and lifted only by an operator
# repairing state/repair/provider-cooldowns.json.
OPERATOR_RECOVERY_PAUSE = 'operator recovery required (corrupt provider-cooldowns.json)'


def narrate(message):
    """I1: status narration and worker messages go to stderr; stdout stays the
    machine-readable channel."""
    print(message, file=sys.stderr, flush=True)

# Host handover marker: one phrase for every entry point, so an operator greps
# one string. The repair pass consults it only at admission points.
RUNNER_DISABLED = 'runner disabled for host handover (state/runner-disabled)'
# Admission outcome distinct from a rate-limit stop, so a refusal inside a
# forked child ends the pass instead of reading as normal completion.
RUNNER_DISABLED_OUTCOME = 'runner-disabled'


# Set only inside a forked child: the gate publishes a refusal here the instant
# it decides, so the coordinator learns it without waiting for the exit status.
_REFUSAL_CHANNEL = None


def publish_refusal():
    fd = _REFUSAL_CHANNEL
    if fd is None:
        return
    try:
        os.write(fd, b'x')
    except OSError:
        pass


def runner_disabled():
    """True while a host handover holds the runner inert.

    Read only at admission points: CLI dispatch, the start of a pass, before
    each item, and before each serial job of an item. A check inside a running
    job would abandon paid work, so nothing deeper in the pass calls this.
    """
    return (ROOT / 'state/runner-disabled').exists()


def write_result(result):
    """The one CLI result writer: exactly one JSON artifact on stdout, never
    a prefixed or narrated line a consumer cannot parse."""
    print(json.dumps(result), flush=True)


@contextlib.contextmanager
def cooldown_write():
    # Same canonical state/tick.lock used by fetch_clone and the tick. Never
    # hold it while waiting for workers or calling providers.
    path = ROOT / 'state/tick.lock'
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def pause_path():
    return ROOT / 'state/repair/rate-limited-until'


def rate_limit_pause(report, job_id):
    """Any provider rate limit pauses ALL repair dispatch until the provider's
    retry time (30 minutes if it gives none). Nothing is counted against jobs."""
    retry_ms = report.get('retry_after_ms')
    if retry_ms is None:
        retry_ms = (report.get('providerSignals') or {}).get('retryAfterMs')
    wait = DEFAULT_RATE_LIMIT_PAUSE
    if isinstance(retry_ms, (int, float)) and not isinstance(retry_ms, bool) and retry_ms > 0:
        wait = min(dt.timedelta(milliseconds=retry_ms), MAX_RATE_LIMIT_PAUSE)
    until = (dt.datetime.now(dt.timezone.utc) + wait).strftime('%Y-%m-%dT%H:%M:%SZ')
    with cooldown_write():
        current = paused()
        if current and current > until:
            until = current  # never shorten an existing pause
        atomic(pause_path(), {'until': until, 'job': job_id, 'at': utc()})
    return until


def paused(now=None):
    """The pause end (ISO UTC) while it is in the future, else None."""
    path = pause_path()
    if not path.exists():
        return None
    try:
        until = json.loads(path.read_text())['until']
        end = dt.datetime.fromisoformat(until.replace('Z', '+00:00'))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        # Unreadable marker: fail closed for one default window from its mtime.
        end = dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc) + DEFAULT_RATE_LIMIT_PAUSE
        until = end.strftime('%Y-%m-%dT%H:%M:%SZ')
    return until if end > (now or dt.datetime.now(dt.timezone.utc)) else None


def blackout(repair, now=None):
    """GLM peak hours: no repair dispatch at all (no peak role switch)."""
    window = repair.get('blackout')
    # `enabled: false` suspends the window (owner switch, e.g. when GLM quota is
    # plentiful); a missing flag keeps the window in force.
    if not window or window.get('enabled', True) is False:
        return False
    t = (now or dt.datetime.now(dt.timezone.utc)).astimezone(ZoneInfo(window['tz']))
    return t.isoweekday() in window['days'] and window['start'] <= t.strftime('%H:%M') < window['end']


def blocked(repair, now=None):
    """No dispatch inside the blackout, nor one whose wall clock would reach it.
    Checking both ends suffices while wall_clock_min is shorter than the window."""
    now = now or dt.datetime.now(dt.timezone.utc)
    reach = dt.timedelta(minutes=repair.get('budget', {}).get('wall_clock_min', 0))
    return blackout(repair, now) or blackout(repair, now + reach)


def mechanical(config, wt, base, commits, job, directory):
    verify(wt, base, commits, job)
    patch = Path(directory) / 'repair.patch'
    diff = git(wt, 'diff', base + '..HEAD')
    patch.write_text(diff + '\n')  # evidence copy; the detector scans the text itself
    hack_detector(config['repair']['cq_bin'], diff, wt)
    return {'verify': 'ok', 'hack': 'ok', 'tests': 'suspended'}


def failure_class_for_stop(config, job, report):
    """Classify from the driver's typed stop, never from error prose."""
    if report.get('stop') in ('rate-limit', 'configuration'):
        return 'transient'
    return 'exhausted'


@contextlib.contextmanager
def correlation(job, judge):
    """Session-log preservation (item 2.5): pin the drivers' CQ_* identity
    to the SELECTED job, not the invoking shell. The work id is the review
    run's (`crq:<run_id>`, the same value launch() writes into meta.json), so
    every repair/judge session links back to the review that produced its
    finding even on the standalone `crq_repair.py --job ...` path. Restored on
    exit so serial jobs never inherit each other's identity."""
    values = {'CQ_WORK_ID': 'crq:' + str(job['run']), 'CQ_RUN_ID': str(job['job']),
              'CQ_ROLE': 'judge' if judge else 'fixer', 'CQ_TASK': 'crq-repair'}
    # The repair job IS the review's work, so no parent: a stale shell
    # CQ_PARENT_WORK_ID must not leak into the drivers.
    saved = {k: os.environ.get(k) for k in (*values, 'CQ_PARENT_WORK_ID')}
    os.environ.pop('CQ_PARENT_WORK_ID', None)
    os.environ.update(values)
    try:
        yield
    finally:
        for key, old in saved.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


def fallback_roles(config, role):
    return [role] + [{**role, 'driver': 'cq', 'model': model}
                     for model in config['repair'].get('fallback_models', [])
                     if role['driver'] == 'cq' and model != role['model']]


def role_provider(role):
    """The cooldown key for a role: the model's provider prefix, or the driver's
    real provider when the model is unprefixed (codex gpt-5.1 and gpt-5.2 are
    both OpenAI and must share one cooldown)."""
    prefix, sep, _ = role['model'].partition('/')
    # A Paseo 'codex/...' model and the codex driver are the same OpenAI account.
    aliases = {'codex': 'openai'}
    if sep:
        return aliases.get(prefix, prefix)
    return aliases.get(role['driver'], role['driver'])


def provider_ready(role):
    provider = role_provider(role)
    keys = {'zai': ('ZAI_API_KEY',), 'opencode-go': ('OPENCODE_GO_API_KEY', 'OPENCODE_GO_BASE_URL'),
            'deepseek': ('DEEPSEEK_API_KEY',)}
    return all(os.environ.get(key) for key in keys.get(provider, ()))


class CooldownStateError(ValueError):
    """Persisted provider-cooldown state is corrupt; operator recovery is required."""


def valid_cooldown_stamp(stamp):
    """A persisted stamp is usable only at the canonical UTC shape and a real
    date: an empty string or any other invalid value must never compare as an
    expired cooldown."""
    if not isinstance(stamp, str) or not COOLDOWN_STAMP.fullmatch(stamp):
        return False
    try:
        dt.datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    except ValueError:
        return False
    return True


def provider_cooldowns():
    path = ROOT / 'state/repair/provider-cooldowns.json'
    try:
        path.stat()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        # Path.exists() would read an unstatable file as absent, i.e. no cooldown.
        raise CooldownStateError('provider-cooldowns.json cannot be inspected: ' + str(exc)[:200]) from exc
    # Corrupt state must not silently spend against a known exhausted provider:
    # validate the complete document and reject every invalid timestamp before a
    # caller compares one with utc().
    try:
        state = json.loads(path.read_text())
    except OSError as exc:
        raise CooldownStateError('provider-cooldowns.json is unreadable: ' + str(exc)[:200]) from exc
    except ValueError as exc:
        raise CooldownStateError('provider-cooldowns.json is not valid JSON: ' + str(exc)[:200]) from exc
    if not isinstance(state, dict) or not all(valid_cooldown_stamp(stamp) for stamp in state.values()):
        raise CooldownStateError('provider-cooldowns.json holds an invalid cooldown timestamp')
    return state


def remember_provider_limit(provider, report):
    now = dt.datetime.now(dt.timezone.utc)
    retry_ms = report.get('retry_after_ms') or (report.get('providerSignals') or {}).get('retryAfterMs')
    wait = dt.timedelta(milliseconds=retry_ms) if isinstance(retry_ms, (int, float)) and retry_ms > 0 else DEFAULT_RATE_LIMIT_PAUSE
    until = now + min(wait, dt.timedelta(days=7))
    # Only parse the vendor's explicit reset phrase, never arbitrary dates in
    # finding text. An unzoned date is conservatively treated as UTC, avoiding
    # an early retry against a provider whose local timezone is east of UTC.
    text = str(report.get('summary') or report.get('reason') or '')
    reset = re.search(r'limit will reset at (\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)', text, re.I)
    if reset:
        try:
            end = dt.datetime.fromisoformat(reset[1].replace('Z', '+00:00'))
            if end.tzinfo is None:
                end = end.replace(tzinfo=dt.timezone.utc)
            until = max(until, min(end, now + dt.timedelta(days=7)))
        except ValueError:
            pass
    with cooldown_write():
        state = provider_cooldowns()
        stamp = until.astimezone(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        state[provider] = max(state.get(provider, ''), stamp)
        atomic(ROOT / 'state/repair/provider-cooldowns.json', state)
        return state[provider]


def dispatch_paused(config):
    if config['repair'].get('fallback_models'):
        try:
            state = provider_cooldowns()
        except CooldownStateError:
            # Fail closed rather than reading a corrupt stamp as expired: no
            # provider spend until an operator repairs the persisted state.
            return OPERATOR_RECOVERY_PAUSE
        now = utc()
        roles = [candidate for role in config['repair']['roles'].values()
                 for candidate in fallback_roles(config, role) if provider_ready(candidate)]
        if any(state.get(role_provider(role), '') <= now for role in roles):
            return None
    return paused()


def retain_preserving_nested(wt, base, directory):
    try:
        retain(wt, base, directory)
    except UnsupportedUntracked:
        # A throttled fixer can leave an unignored nested repository
        # in the tree: retain() refuses to archive an untracked
        # entry that is not a regular file or symlink, and the
        # doubled -f below is what removes nested repositories.
        # Moving each such repository into the provider's evidence
        # directory preserves its contents unarchived, so the
        # capture retry succeeds and the cleanup can run; any other
        # unsupported entry still fails closed without a reset.
        nested = untracked_directories(wt)
        if not nested:
            raise
        # A rate-limit deferral re-runs this rung against the same
        # evidence directory, so every capture gets its own fresh
        # subdirectory: shutil.move treats an existing destination
        # directory as a container, which would nest or collide.
        holder = directory / 'retained-nested'
        holder.mkdir(parents=True, exist_ok=True)
        capture = Path(tempfile.mkdtemp(prefix='capture-', dir=holder))
        for name in nested:
            target = capture / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(os.fspath(Path(wt) / name), os.fspath(target))
        retain(wt, base, directory)


def dispatch(config, role, job, wt, directory, judge=False):
    if not config.get('repair', {}).get('fallback_models'):
        with correlation(job, judge):
            return _dispatch(config, role, job, wt, directory, judge)
    # Fallback admission applies to the lane being dispatched, not only CQ
    # fixers: a Codex or Paseo judge retrying after rate-limit must observe its
    # provider's persisted cooldown (recorded below by remember_provider_limit)
    # instead of reopening the rate-limited lane, while a ready CQ fallback
    # elsewhere proceeds without being blocked by that pause.
    deadline = time.monotonic() + config['repair']['budget']['wall_clock_min'] * 60
    waits = []
    baseline = git(wt, 'rev-parse', 'HEAD') if not judge else None
    attempted = False
    seen = set()
    previous_directory = None
    with correlation(job, judge):
        for candidate in fallback_roles(config, role):
            provider = role_provider(candidate)
            if provider in seen or not provider_ready(candidate):
                continue
            seen.add(provider)
            state = provider_cooldowns()  # another item may have exhausted it
            if state.get(provider, '') > utc():
                waits.append(state[provider])
                continue
            # Separate sessions and logs for each provider, including judges.
            remaining = deadline - time.monotonic()
            if remaining < 0.001:
                return {'stop': 'budget', 'summary': 'repair dispatch wall-clock deadline reached'}
            if attempted and not judge:
                retain_preserving_nested(wt, baseline, previous_directory)
                # Each fallback fixer gets a fresh checkout at the baseline:
                # -x also removes ignored files, and the doubled -f removes
                # nested git repositories, so nothing a throttled fixer left
                # behind can reach the next provider's context. retain() above
                # archived only the tracked and non-ignored state; ignored
                # output (build output, caches) is deliberately discarded here
                # and is not recoverable, but a nested repository retain()
                # cannot archive was moved into the provider's evidence
                # directory above, so its contents stay recoverable.
                git(wt, 'reset', '--hard', baseline)
                git(wt, 'clean', '-ffdx')
                # Retention and reset consume the shared budget; remeasure so
                # the next provider never starts past the deadline.
                remaining = deadline - time.monotonic()
                if remaining < 0.001:
                    return {'stop': 'budget', 'summary': 'repair dispatch wall-clock deadline reached'}
            # A prior provider's run (and this cleanup) consumed wall clock:
            # recheck immediately before the paid launch so a fallback whose
            # window would now reach the blackout defers without spending.
            # The stop is the typed clock condition, not rate-limit: no
            # provider refused, so no drain-wide rate-limit pause is written.
            bounded_config = copy.deepcopy(config)
            bounded_config['repair']['budget']['wall_clock_min'] = remaining / 60
            if attempted and blocked(bounded_config['repair']):
                return {'stop': 'blackout', 'summary': 'GLM peak blackout; fallback launch deferred'}
            attempted = True
            previous_directory = directory / provider
            report = _dispatch(bounded_config, candidate, job, wt, previous_directory, judge, deadline=deadline)
            report.update(driver=candidate['driver'], model=candidate['model'])
            if report.get('stop') != 'rate-limit':
                return report
            waits.append(remember_provider_limit(provider, report))
    if not waits:
        return {'stop': 'configuration', 'summary': 'no configured repair provider is available'}
    end = dt.datetime.fromisoformat(min(waits).replace('Z', '+00:00'))
    return {'stop': 'rate-limit', 'retry_after_ms': max(1000, (end - dt.datetime.now(dt.timezone.utc)).total_seconds() * 1000)}


def review_diff_sections(diff):
    """Split a review diff into (path, text) per 'diff --git' section.

    Text before the first header keeps the generic review-diff.txt path. A
    header without a ' b/' separator (for example a git-quoted non-ASCII path)
    is scanned under the whole header line, which still contains the real
    path. An empty diff is one empty section so the scan still runs once."""
    sections, path, lines = [], 'review-diff.txt', []
    for line in str(diff).splitlines():
        if line.startswith('diff --git '):
            if lines:
                sections.append((path, '\n'.join(lines)))
            _, _, tail = line.rpartition(' b/')
            path = tail.strip() or 'review-diff.txt'
            lines = []
        lines.append(line)
    if lines or not sections:
        sections.append((path, '\n'.join(lines)))
    return sections


def _dispatch(config, role, job, wt, directory, judge=False, deadline=None):
    directory.mkdir(parents=True, exist_ok=True)
    job = copy.deepcopy(job)
    if job.get('triage_context') is not None:
        return cq.judge(config, role, job, wt, directory)
    require_canonical_delivery(ROOT, job)
    snapshot = source_snapshot(config, job)
    # The excerpt leaves the machine for every driver: scan it with the same
    # policy as triage context, before it is persisted or handed to a provider.
    import crq as c
    if not triage_context_safe(c, {'current_path': snapshot.get('path') or 'source-snapshot.txt', 'source': snapshot.get('source', '')},
                               directory / 'source-snapshot-scan.json'):
        raise ValueError('source snapshot secret scan rejected; refusing dispatch')
    # The review diff rides in the job and is serialized into the judge prompt;
    # it gets the identical scan before any driver or provider call.
    # Each file section is scanned under its own path so path-gated rules
    # (key-material-env) apply exactly as they do for the source snapshot.
    for index, (section_path, section) in enumerate(review_diff_sections(job.get('review_diff', ''))):
        if not triage_context_safe(c, {'current_path': section_path, 'source': section},
                                   directory / ('review-diff-scan-' + str(index) + '.json')):
            raise ValueError('review diff secret scan rejected; refusing dispatch')
    job['source_snapshot'] = snapshot
    atomic(directory / 'source-snapshot.json', snapshot)
    # The admission checks sample the clock before worktree retention and the
    # snapshot and review-diff scans above; either can outlast the margin they
    # allowed, so the switch below could start a paid call on the earlier
    # allowance or inside the blackout. The rung's shared dispatch deadline
    # travels through preparation: sample the clock again at this last
    # boundary before the call (never during one), charge the driver only the
    # actual remaining time, and refuse to start when nothing remains. The
    # same remaining time feeds the blackout check, so preparation that ate
    # the margin defers instead of reaching the window.
    if deadline is None:
        bounded_config = config
    else:
        remaining = deadline - time.monotonic()
        if remaining < 0.001:
            return {'stop': 'budget', 'summary': 'repair dispatch wall-clock deadline reached'}
        bounded_config = copy.deepcopy(config)
        bounded_config['repair']['budget']['wall_clock_min'] = remaining / 60
    if blocked(bounded_config.get('repair', {})):
        return {'stop': 'blackout', 'summary': 'GLM peak blackout began during preparation; driver call not started'}
    if role['driver'] == 'cq':
        if judge:
            return cq.judge(bounded_config, role, job, wt, directory)
        return cq.invoke(bounded_config, role, job, wt, directory)
    if role['driver'] == 'codex':
        return codex.invoke(bounded_config, role, job, wt, directory, judge=judge)
    if role['driver'] == 'paseo' and judge:
        return paseo.invoke(bounded_config, role, job, wt, directory)
    raise ValueError('unsupported role driver')


def resume_worktree(result, wt, wt_root, item, job_id):
    """Resume states record the rung's worktree (A2 is a suffixed checkout),
    but process_item passes the original worktree on restart. Restore the
    recorded tree before handling either resume state so interrupted retention
    and deferred judging use the tree the result names, but only when it is this
    job's own: a directory directly under the resolved worktree root named
    ``crq-repair-<item>-<job>`` or the same name plus ``-A2`` (the rule recovery
    and harvest cleanup apply). Any other recorded tree, including a foreign or
    nested one, is never adopted; the caller then refuses a pending judge or
    mechanical stage whose candidate is not the tree in hand."""
    recorded = result.get('worktree')
    if not recorded:
        return wt
    recorded = Path(recorded).resolve()
    if recorded == Path(wt).resolve():
        return wt
    owned = 'crq-repair-' + item + '-' + job_id
    if (recorded.parent == Path(wt_root).resolve() and recorded.name in (owned, owned + '-A2')
            and recorded.is_dir() and (recorded / '.git').exists()):
        return recorded
    return wt


def process(config, job, wt):
    repair = config['repair']
    directory = ROOT / 'state/repair' / job['job']
    directory.mkdir(parents=True, exist_ok=True)
    result_path = directory / 'result.json'
    if result_path.exists():
        prior = json.loads(result_path.read_text())
        if not prior.get('retry_after') or (not repair.get('fallback_models') and dt.datetime.fromisoformat(prior['retry_after'].replace('Z', '+00:00')) > dt.datetime.now(dt.timezone.utc)):
            return prior
    roles = copy.deepcopy(repair['roles'])
    result = {'job': job['job'], 'item': job['item'], 'repair_base': job['repair_base'],
              'source_sha': job['source_sha'], 'finding_sha256': job['finding_sha256'],
              'origin_job': job.get('origin_job'),
              'verdict': 'FAILED', 'reason': '', 'commits': [], 'attempts': [], 'judge': None,
              'worktree': str(wt), 'started_at': utc()}
    if result_path.exists():
        result = json.loads(result_path.read_text())
        result.pop('retry_after', None)
    progress_path = directory / 'progress.json'
    resume_progress = progress_path.exists() and (not result_path.exists() or progress_path.stat().st_mtime_ns > result_path.stat().st_mtime_ns)
    if resume_progress:
        result = json.loads(progress_path.read_text())
    if result.get('dispatch_pending') or result.get('pending_judge') or result.get('pending_mechanical'):
        wt = resume_worktree(result, wt, config['worktree_root'], job['item'], job['job'])
    if ((result.get('pending_judge') or result.get('pending_mechanical')) and result.get('worktree')
            and Path(result['worktree']).resolve() != Path(wt).resolve()):
        # The recorded candidate tree is gone: verifying or judging the base
        # tree would record a result for the wrong checkout.
        pending = 'judge' if result.get('pending_judge') else 'mechanical'
        result.update(verdict='FAILED',
                      reason='pending ' + pending + ' worktree unavailable; needs human',
                      finished_at=utc())
        result.pop('pending_judge', None)
        result.pop('pending_mechanical', None)
        atomic(result_path, result)
        return result
    if resume_progress:
        if result.get('dispatch_pending'):
            saved_wt = Path(result.get('worktree', '')).resolve()
            if saved_wt == Path(wt).resolve():
                try:
                    retain(saved_wt, job['repair_base'], directory / 'interrupted')
                except Exception as exc:
                    result.update(verdict='FAILED', reason='interrupted worktree retention failed: ' + str(exc)[:600], finished_at=utc())
                    result.pop('dispatch_pending', None)
                    atomic(result_path, result)
                    return result
            result.update(verdict='FAILED', reason='worker interrupted with unknown outcome; needs human', finished_at=utc())
            result.pop('dispatch_pending', None)
            atomic(result_path, result)
            return result
    atomic(directory / 'job.json', job)
    base = job['repair_base']
    evidence = result.get('evidence', '')
    rung = result.get('next_rung', max((int(a['rung'][1:]) + 1 for a in result['attempts']), default=0))
    def defer(reason, rate_limit=None):
        if rate_limit is not None:
            # Global pause marker first: no model call anywhere until it expires.
            result['retry_after'] = rate_limit_pause(rate_limit, job['job'])
        else:
            result['retry_after'] = (dt.datetime.now(dt.timezone.utc) + DEFAULT_RATE_LIMIT_PAUSE).strftime('%Y-%m-%dT%H:%M:%SZ')
        result['reason'] = reason
        atomic(result_path, result)
        return result
    while rung < 3:
        role = roles['fixer' if rung < 2 else 'fixer_escalation']
        attempt_dir = directory / ('A' + str(rung))
        current = copy.deepcopy(job)
        current['mechanical_evidence'] = evidence
        try:
            if result.get('pending_judge'):
                reason = result['pending_judge']['fixer_reason']
            elif result.get('pending_mechanical'):
                # A committed candidate whose detector verification was
                # deferred: resume mechanical verification over the preserved
                # tree without repeating this rung's fixer. pending_judge and
                # pending_mechanical are mutually exclusive: pending_judge is
                # only set after a completed mechanical verification and is
                # popped before the next fixer dispatch, and pending_mechanical
                # is only set (and later popped) before any judge step runs.
                pending_mechanical = result['pending_mechanical']
                reason = pending_mechanical['fixer_reason']
                if (not result.get('attempts') or
                        result['attempts'][-1].get('rung') != 'A' + str(pending_mechanical['rung'])):
                    # FIXED must never be reachable without a verification
                    # attempt: a progress/result file naming a rung whose
                    # attempt record is absent or mismatched fails closed.
                    raise ValueError('pending_mechanical rung does not match the last attempt; needs revalidation')
                result['attempts'][-1]['mechanical'] = mechanical(
                    config, wt, base, pending_mechanical['commits'], job['job'], attempt_dir)
                result.pop('pending_mechanical', None)
                result.update(verdict='FIXED', reason=reason, commits=pending_mechanical['commits'])
                break
            else:
                if blocked(repair):
                    result['next_rung'] = rung
                    return defer('GLM peak blackout; attempt deferred')
                retain(wt, base, directory / ('before-A' + str(rung)))
                if rung == 2:
                    # Preserve the previous tree (including ignored files) and
                    # give escalation a separate fresh checkout.
                    wt = Path(str(wt) + '-A2')
                    if wt.exists():
                        retain(wt, base, directory / 'before-A2-existing')
                        git(wt, 'reset', '--hard', base)
                        git(wt, 'clean', '-fd')
                    else:
                        git(config['clone'], 'worktree', 'add', '--detach', str(wt), base)
                    result['worktree'] = str(wt)
                else:
                    git(wt, 'reset', '--hard', base)
                    git(wt, 'clean', '-fd')
                result['worktree'] = str(wt)
                result['dispatch_pending'] = {'rung': 'A' + str(rung), 'role': role}
                atomic(progress_path, result)
                report = dispatch(config, role, current, wt, attempt_dir)
                result.pop('dispatch_pending', None)
                if report.get('stop') == 'blackout':
                    # The window opened while this rung prepared its worktree;
                    # no provider call started, so keep the rung and defer the
                    # attempt to a later pass.
                    result['next_rung'] = rung
                    return defer('GLM peak blackout; attempt deferred')
                disposition = report.get('worker_disposition') or report.get('disposition')
                if (report.get('stop') in ('ok', 'error') and disposition == 'needs_human'
                        and str(report.get('summary') or '').strip()):
                    result.update(verdict='FAILED', failure_class='owner-decision', reason=report.get('summary') or 'worker requested owner decision')
                    break
                result['failure_class'] = failure_class_for_stop(config, job, report)
                if (report.get('stop') not in ('rate-limit', 'configuration', 'budget')
                        and disposition in ('no_outcome', 'unchanged_with_reason') and not report.get('evidence')):
                    result['failure_class'] = 'exhausted'
                result.pop('unchanged_evidence', None)
                if report.get('stop') == 'rate-limit':
                    retain_preserving_nested(wt, base, attempt_dir)
                    result['next_rung'] = rung
                    return defer('provider rate limit; attempt deferred', rate_limit=report)
                attempt = {'rung': 'A' + str(rung), 'role': 'fixer' if rung < 2 else 'fixer_escalation',
                           'driver': report.get('driver', role['driver']), 'model': report.get('model', role['model']), 'stop': report.get('stop'),
                           'changed': report.get('changed', False)}
                result['attempts'].append(attempt)
                if report.get('stop') == 'configuration':
                    result['reason'] = report.get('summary', 'driver prerequisite missing; needs human')
                    break
                if report.get('stop') != 'ok':
                    raise ValueError('driver stop ' + str(report.get('stop')) + ': '
                                     + str(report.get('summary') or 'no detail')[:600])
                if report.get('truncated'):
                    raise ValueError('driver failure or truncated context')
                if report.get('changed'):
                    try:
                        attempt['mechanical'] = mechanical(config, wt, base, report.get('commits'), job['job'], attempt_dir)
                    except DetectorUnavailable as exc:
                        # No verdict was rendered over this committed candidate;
                        # keep it for a mechanical-only retry (deferred in the
                        # handler below) instead of spending another fixer rung.
                        attempt['mechanical'] = {'failure': str(exc)[:1000], 'tests': 'suspended'}
                        result['pending_mechanical'] = {'rung': rung, 'commits': report['commits'],
                                                        'fixer_reason': report.get('summary', '')}
                        raise
                    result.update(verdict='FIXED', reason=report.get('summary', ''), commits=report['commits'])
                    break
                if git(wt, 'status', '--porcelain') or git(wt, 'rev-parse', 'HEAD') != base:
                    raise ValueError('unchanged report left repository changes')
                reason = report.get('summary') or 'no change proposed'
                if disposition == 'unchanged_with_reason':
                    citations = report.get('evidence')
                    if not isinstance(citations, list) or not citations:
                        raise ValueError('unchanged outcome requires source evidence')
                    verified = []
                    for citation in citations:
                        path, line = citation['path'], citation['line']
                        if (not isinstance(path, str) or path.startswith('/') or '..' in path.split('/')
                                or not isinstance(line, int) or isinstance(line, bool) or line < 1):
                            raise ValueError('invalid unchanged evidence anchor')
                        blob = command(['git', 'cat-file', 'blob', base + ':' + path], cwd=wt)
                        if blob.returncode:
                            raise ValueError('unchanged evidence blob absent')
                        source = blob.stdout.splitlines()
                        if line > len(source):
                            raise ValueError('unchanged evidence line absent')
                        verified.append({'path': path, 'line': line, 'quoted_text': source[line - 1], 'target': base})
                    result['unchanged_evidence'] = verified

            judge_required = bool(result.get('pending_judge')) or job['finding']['severity'] == 'critical' or job.get('recurrence') or random.random() < repair.get('judge_sample_rate', 0)
            if judge_required and result['judge'] is None:
                judge_role = roles['judge_critical' if job['finding']['severity'] == 'critical' else 'judge']
                current['fixer_reason'] = reason
                current['review_diff'] = job.get('review_diff', '')
                result['pending_judge'] = {'fixer_reason': reason, 'rung': rung}
                result['next_rung'] = rung
                if blocked(repair):
                    return defer('GLM peak blackout; judge deferred without repeating fixer')
                result['dispatch_pending'] = {'rung': 'J', 'role': judge_role}
                atomic(progress_path, result)
                try:
                    judged = dispatch(config, judge_role, current, wt, directory / 'J', judge=True)
                except Exception:
                    # Unknown outcome cannot be retried as a fresh paid judgement.
                    result['judge'] = {'stop': 'error', 'verdict': 'unsure', 'reason': 'judge dispatch failed; needs human'}
                    raise
                finally:
                    result.pop('dispatch_pending', None)
                if judged.get('stop') == 'blackout':
                    # The window opened before the judge call started; the
                    # recorded pending_judge keeps the judge resumable after
                    # the blackout without repeating this rung's fixer.
                    return defer('GLM peak blackout; judge deferred without repeating fixer')
                if judged.get('stop') == 'rate-limit':
                    return defer('judge rate limit; resume judge without repeating fixer', rate_limit=judged)
                result.pop('pending_judge', None)
                result['judge'] = judged
                if judged.get('verdict') == 'valid' and judged.get('stop') == 'ok':
                    if rung == 2:
                        result.update(verdict='FAILED', reason='judge-confirmed defect; escalation already exhausted; needs human')
                        break
                    evidence = judged.get('reason', '')
                    result['evidence'] = evidence
                    result['next_rung'] = 2
                    atomic(progress_path, result)
                    rung = 2
                    continue
                if (judged.get('stop') == 'ok' and judged.get('verdict') == 'unsure'
                        and judged.get('reason') and rung < 2):
                    evidence = judged['reason']
                    result['evidence'] = evidence
                    result['next_rung'] = 2
                    atomic(progress_path, result)
                    rung = 2
                    continue
                result.update(verdict='NOT-FIXED' if judged.get('verdict') == 'invalid' and judged.get('stop') == 'ok' else 'FAILED',
                              reason=judged.get('reason') or 'judge unsure; needs human')
                if judged.get('stop') in ('rate-limit', 'configuration'):
                    result['failure_class'] = 'transient'
                else:
                    result['failure_class'] = 'evidence' if judged.get('stop') == 'ok' and judged.get('verdict') == 'unsure' else 'exhausted'
                break
            prior_verdict = (result.get('judge') or {}).get('verdict')
            if prior_verdict == 'valid':
                result.update(verdict='FAILED', reason='judge-confirmed defect unresolved after A2; needs human')
            elif prior_verdict == 'unsure':
                # The stored verdict judged an earlier rung; A2's unchanged claim
                # was never judged, so it must not dismiss the finding.
                result.update(verdict='FAILED', failure_class='evidence',
                              reason='judge unsure and A2 unchanged; needs human')
            else:
                result.update(verdict='NOT-FIXED', reason=reason)
            break
        except Exception as exc:
            result.pop('dispatch_pending', None)
            evidence = str(exc)[:1000]
            result['reason'] = evidence
            if result.get('pending_judge'):
                result.pop('pending_judge', None)
                result['reason'] = 'judge outcome unavailable; needs human'
                break
            if isinstance(exc, ValueError) and 'pending_mechanical rung does not match' in str(exc):
                # A corrupted progress/result binding must fail the job closed,
                # not advance to a fresh fixer rung as if nothing was pending.
                result.pop('pending_mechanical', None)
                result.update(verdict='FAILED', failure_class='evidence')
                break
            if isinstance(exc, DetectorUnavailable) and result.get('pending_mechanical'):
                # The detector outage hit this rung's committed candidate:
                # preserve it and resume mechanical verification alone instead
                # of advancing to another fixer rung during the outage. A
                # deterministic DetectorRejection does not take this path: the
                # pending state is dropped below so the next fixer rung can
                # address the rejected candidate.
                try:
                    retain(wt, base, attempt_dir)
                except Exception as capture_error:
                    result['reason'] = 'worktree retention failed: ' + str(capture_error)[:600]
                    break
                result['evidence'] = evidence
                result['next_rung'] = rung
                return defer('hack detector unavailable; resume mechanical verification without repeating fixer')
            result.pop('pending_mechanical', None)
            if not result['attempts'] or result['attempts'][-1]['rung'] != 'A' + str(rung):
                result['attempts'].append({'rung': 'A' + str(rung), 'driver': role['driver'],
                                           'model': role['model'], 'stop': 'error', 'changed': False})
            else:
                result['attempts'][-1]['mechanical'] = {'failure': evidence, 'tests': 'suspended'}
            # If capture fails, never advance to a reset that could erase work.
            try:
                retain(wt, base, attempt_dir)
            except Exception as capture_error:
                result['reason'] = 'worktree retention failed: ' + str(capture_error)[:600]
                break
        result['evidence'] = evidence
        result['next_rung'] = rung + 1
        atomic(progress_path, result)
        rung += 1
    try:
        # Even a clean, unchanged terminal tree needs a verifiable snapshot:
        # harvest may retire it only after this capture succeeds.
        retain(wt, base, directory / 'final', include_clean=True)
    except Exception as exc:
        result['verdict'] = 'FAILED'
        result['reason'] = 'worktree retention failed: ' + str(exc)[:600]
    result['finished_at'] = utc()
    atomic(result_path, result)
    return result


def finding_order(job):
    # Review jobs end in -F<n>; backfill jobs (crq-backfill-<key>) carry none.
    suffix = job['job'].rsplit('-F', 1)
    number = int(suffix[1]) if len(suffix) == 2 and suffix[1].isdigit() else 0
    return job.get('finding', {}).get('severity') == 'minor', job['run'], number


def pending(job_id):
    """True unless the job already has a terminal (non-deferred) result."""
    path = ROOT / 'state/repair' / job_id / 'result.json'
    if not path.exists():
        return True
    prior = json.loads(path.read_text())
    return bool(prior.get('retry_after'))


def unreadable_result(job_id):
    """True when a result.json exists but cannot be classified as pending.

    The malformed artifact stays untouched for tick reconciliation (harvest
    fails the prepared run and retains it), so the drain only excludes the job
    from dispatch: a missing result is still pending and a valid terminal
    result is still not."""
    path = ROOT / 'state/repair' / job_id / 'result.json'
    if not path.exists():
        return False
    try:
        json.loads(path.read_text()).get('retry_after')
    except (OSError, ValueError, AttributeError):
        return True
    return False


def mark_stale(job, reason):
    """Terminal, spend-free verdict for a superseded job; the tick harvests it."""
    directory = ROOT / 'state/repair' / job['job']
    atomic(directory / 'result.json', {
        'job': job['job'], 'item': job['item'], 'repair_base': job.get('repair_base'),
        'source_sha': job.get('source_sha'), 'finding_sha256': job.get('finding_sha256'),
        'origin_job': job.get('origin_job'), 'verdict': 'STALE', 'reason': reason,
        'commits': [], 'attempts': [], 'judge': None, 'started_at': utc(), 'finished_at': utc()})


def fetch_clone(config, lock_wait=None):
    """`git fetch --prune` under the tick's own lock (crq.with_lock: the same
    state/tick.lock file, flock LOCK_EX|LOCK_NB). If the tick holds it, poll
    for up to `lock_wait` seconds (repair.tick_lock_wait_s, default 300), then
    skip this pass rather than race its fetch. Ticks hold the lock for ~1-7
    minutes every 12, so an instant skip dropped about one pass in five.
    The wait stays below the 10-minute drain timer. Returns an error string,
    or None."""
    if lock_wait is None:
        lock_wait = config.get('repair', {}).get('tick_lock_wait_s', TICK_LOCK_WAIT_S)
    lock_path = ROOT / 'state/tick.lock'
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('w') as lock:
        deadline = time.monotonic() + lock_wait
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining < 0.001:
                    return 'crq tick holds tick.lock'
                time.sleep(min(5.0, remaining))
        try:
            # Under tick.lock: stay below the tick's 90 s lock wait so a hung fetch
            # skips this drain pass instead of making a tick exit.
            fetched = command(['git', 'fetch', '--prune', '--quiet', 'origin'], cwd=config['clone'], timeout=60)
            return 'clone fetch failed: ' + fetched.stderr.strip() if fetched.returncode else None
        except Exception as exc:  # timeout: command() already killed its process group
            return 'clone fetch failed: ' + str(exc)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def triage_context_safe(c, context, output):
    """Scan unescaped string values before serialization or any model upload."""
    def strings(value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            for item in value.values():
                yield from strings(item)
        elif isinstance(value, list):
            for item in value:
                yield from strings(item)
    content = '\n'.join(strings(context))
    path = context.get('current_path') or context['finding'].get('path') or 'triage-context.txt'
    diff = 'diff --git a/' + path + ' b/' + path + '\n@@ -0,0 +1 @@\n'
    diff += '\n'.join('+' + line for line in content.splitlines()) + '\n'
    return c.secret_scan_diff(diff, output)[0]


def triage_context_scan(c, context, output):
    """A scan policy read or parse failure must defer with its cause intact."""
    from crq_repair.triage import ContextScanError
    try:
        return triage_context_safe(c, context, output)
    except (OSError, RuntimeError) as exc:
        raise ContextScanError(exc) from exc


def triage_phase(config, dry_run=False):
    import crq as c
    import backfill_runtime as runtime
    import finding_delivery
    from crq_repair.triage import phase
    from runtime_target import DEFAULT_REF
    state = ROOT / 'state'
    if not (state / 'backfill/findings/triage').exists():
        return None
    rollout = runtime.settings(state)
    if not rollout:
        return None
    repo, _, outbox, _ = runtime.services(c, rollout)
    inbox = finding_delivery.Inbox(state / 'backfill/findings', outbox)
    tip = git(config['clone'], 'rev-parse', DEFAULT_REF)
    options = config['repair'].get('triage', {})
    role = options.get('role', {'driver': 'cq', 'model': 'opencode-go/deepseek-v4.1-flash'})
    if role.get('driver') != 'cq':
        raise ValueError('triage requires cq structured judge bridge')
    def judge(row, context, remaining):
        # phase() measured `remaining` before this call; the context scan below
        # can outlive it, so pin the deadline at entry and recompute the
        # provider budget immediately before dispatch.
        deadline = time.monotonic() + remaining
        job = {'job': 'crq-triage-' + row['finding']['id'], 'run': row['review_id'],
               'triage_context': context}
        directory = state / 'repair/triage' / row['finding']['id']
        directory.mkdir(parents=True, exist_ok=True)
        if not triage_context_scan(c, context, directory / 'context-scan.json'):
            return {'stop': 'ok', 'verdict': 'unsure', 'context_scan_refused': True, 'reason': 'triage context secret scan rejected'}
        selected = options.get('escalation_role', config['repair']['roles']['judge_critical']) if row.get('_escalate') else role
        if runner_disabled():
            # A handover can start while the phase runs; phase() keeps deferred
            # rows pending, so this judgment is deferred and no later candidate
            # starts paid work.
            narrate(RUNNER_DISABLED + ': triage judgment deferred')
            publish_refusal()
            return {'stop': 'deferred', 'errorClass': 'runner-disabled',
                    'reason': 'runner disabled for host handover; triage judge deferred'}
        if blocked(config['repair']):
            # The blackout can start during drain()'s tick-lock wait or this pass;
            # phase() keeps deferred rows pending for the next pass.
            return {'stop': 'deferred', 'errorClass': 'blackout', 'reason': 'GLM peak blackout; triage judge deferred'}
        until = dispatch_paused(config)
        if until:
            # --triage-dry-run enters the phase without drain()'s pass-level pause
            # check, so the gate samples the global marker itself: a live provider
            # pause defers this judgment instead of reaching the provider.
            return {'stop': 'deferred', 'errorClass': 'rate-limit',
                    'reason': 'provider dispatch paused until ' + until + '; triage judge deferred'}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {'stop': 'deadline', 'reason': 'phase deadline elapsed before triage provider dispatch'}
        bounded_config = copy.deepcopy(config)
        bounded_config['repair']['budget']['wall_clock_min'] = remaining / 60
        return dispatch(bounded_config, selected, job, config['clone'],
                        state / 'repair/triage' / row['finding']['id'], judge=True)
    def transport(key, request):
        receipt = []
        def deliver_locked():
            queue = c.load_queue()
            accept = finding_delivery.configured_repair_transport(c, repo, queue, runtime)
            receipt.append(accept(key, request))
        if not c.ran_locked(deliver_locked):
            raise RuntimeError('tick busy; confirmed delivery will retry')
        return receipt[0]
    result = phase(inbox, repo, tip, judge, transport, utc(),
                   maximum=max(0, min(6, int(options.get('max_per_pass', 6)))),
                   seconds=config['repair']['budget']['wall_clock_min'] * 60, dry_run=dry_run)
    # The report returns to the caller instead of stdout: the drain folds it
    # into its one JSON result and the triage dry-run returns it directly, so
    # stdout stays exactly one JSON artifact.
    if result.get('stopped') == 'rate-limit' and not dry_run:
        rate_limit_pause(result.get('stop_report', {}), 'backfill-triage')
    return result


def drain(config):
    """Automatic inbox drain, minor-only items after critical/major items. Items use isolated worker
    processes up to the configured cap, with serial findings within each item. Returns the pass's
    JSON result with the triage report inside when triage ran. Every narrated early exit returns a
    structured 'deferred', 'paused' or 'refused' status instead of None, so a caller reading only
    JSON can tell that no inbox work ran; 'drained' means a pass that ran."""
    # Admission before any fetch, triage or write: a handed-over host must cost
    # nothing and leave the queue and inbox exactly as they are.
    if runner_disabled():
        narrate(RUNNER_DISABLED + ': pass not started')
        return {'status': 'refused', 'reason': 'runner-disabled'}
    repair = config['repair']
    worker_limit(config)  # validate before triage or any provider spend
    until = dispatch_paused(config)
    if until:
        narrate('repair drain paused: provider rate limit until ' + until)
        return {'status': 'paused', 'reason': 'provider rate limit until ' + until}
    # Stale checks read origin refs; refresh them first. Fetch only: the worker
    # never pushes or calls the GitHub API. A failed fetch skips this pass.
    error = fetch_clone(config)
    if error is not None:
        narrate('repair drain skipped: ' + error[:200])
        return {'status': 'deferred', 'reason': error[:200]}
    # A marker written while the fetch ran must stop the pass before triage
    # spends: the guard at the top was sampled before the network work.
    if runner_disabled():
        narrate(RUNNER_DISABLED + ': pass stopped before triage')
        return {'status': 'deferred', 'reason': 'runner-disabled'}
    triage = None
    try:
        triage = triage_phase(config)
    except Exception as exc:  # backfill deferral must not starve existing repair jobs
        narrate('backfill triage deferred: ' + str(exc)[:300])
    # The triage report rides inside the drain's result, so a caller parsing
    # stdout reads exactly one JSON value even on a pass triage ran.
    result = {'status': 'drained'}
    if triage is not None:
        result['triage'] = triage
    if dispatch_paused(config):
        return result
    groups = {}  # item -> job ids, items in order of their oldest job
    for job_id in drain_order(ROOT):
        try:
            job = json.loads((ROOT / 'state/repair/inbox' / (job_id + '.json')).read_text())
            item = job.get('item')
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(item, str):
            groups.setdefault(item, []).append(job_id)
    # Classify against the queue before sorting. Skipped, stale and completed
    # jobs cannot promote a minor-only item; stable sort retains inbox order.
    queue_path = ROOT / 'state/queue.json'
    try:
        queue = json.loads(queue_path.read_text()) if queue_path.exists() else {'items': []}
    except (OSError, ValueError) as exc:
        # An unreadable queue must still yield one JSON artifact: keep the
        # completed triage report and let run() exit non-zero. Nothing was
        # admitted yet, so no spend or child is left behind.
        narrate('repair drain failed: queue unreadable: ' + str(exc)[:300])
        result['status'] = 'error'
        result['error'] = 'queue unreadable: ' + str(exc)[:300]
        return result
    groups = hold_backfill_groups(groups, lambda item: dispatchable(config, queue, item, groups[item]))
    def priority(item):
        for job_id in groups[item]:
            status, job, _ = drain_job(ROOT, config, queue, job_id)
            if (status == 'run' and job and job.get('item') == item
                    and not unreadable_result(job_id) and pending(job_id)
                    and job.get('finding', {}).get('severity') in ('critical', 'major')):
                return 0
        return 1
    # drain_items returns only after every owned child is reaped. A worker that
    # crashed, was signalled or lost its exit status is a failure the caller
    # must see: keep the triage report and let run() exit non-zero. An
    # intentional admission stop (a rate limit or a runner-disabled refusal) is
    # not a worker failure and leaves the pass 'drained'.
    failed = drain_items(config, groups, sorted(groups, key=priority))
    if failed:
        result['status'] = 'error'
        result['error'] = 'worker failures: ' + ', '.join(sorted(failed))[:300]
    return result


BACKLOG_MAX_AGE_SECONDS = 3600


def dispatchable(config, queue, item, job_ids):
    """True when drain_item would run a repair for this group: a job of the
    item is runnable, pending and has a readable result. Only such a group can
    spend repair and end in a fix PR. Any other group costs drain_item nothing
    but its existing stale marking and skip narration."""
    for job_id in job_ids:
        status, job, _ = drain_job(ROOT, config, queue, job_id)
        if (status == 'run' and job and job.get('item') == item
                and not unreadable_result(job_id) and pending(job_id)):
            return True
    return False


def hold_backfill_groups(groups, dispatchable=lambda item: True):
    """Soft budget: admit at most limit - open dispatchable backfill groups.

    The drain never calls GitHub, so it reads the file the tick wrote. A
    missing, unreadable, stale or future-dated file, or open >= limit, holds
    every backfill group. Otherwise the first limit - open dispatchable groups
    in drain order run; a group that cannot dispatch (its jobs are published,
    completed or not queued) takes no slot and passes to drain_item as before.
    Held jobs stay in the inbox: nothing is failed, marked stale or counted
    as a retry.
    """
    held = [item for item in groups if item.startswith('backfill-finding-')]
    if not held:
        return groups
    open_count = limit = None
    try:
        data = json.loads((ROOT / 'state/repair/fix-pr-backlog.json').read_text())
        at = dt.datetime.fromisoformat(str(data['at']).replace('Z', '+00:00'))
        age = (dt.datetime.now(dt.timezone.utc) - at).total_seconds()
        if (0 <= age <= BACKLOG_MAX_AGE_SECONDS and not isinstance(data['open'], bool)
                and not isinstance(data['limit'], bool)
                and isinstance(data['open'], int) and isinstance(data['limit'], int)):
            open_count, limit = data['open'], data['limit']
    except (OSError, ValueError, KeyError, TypeError):
        pass
    budget = 0 if open_count is None else max(0, limit - open_count)
    if budget == 0:
        drop = set(held)
    else:
        drop = set()
        for item in held:
            if not dispatchable(item):
                continue
            if budget > 0:
                budget -= 1
            else:
                drop.add(item)
    if drop:
        shown = 'unknown' if open_count is None else str(open_count)
        narrate('backfill repair held: %s open fix PRs, limit %s' % (shown, 'unknown' if limit is None else limit))
    return {item: ids for item, ids in groups.items() if item not in drop}


def drain_item(config, item, job_ids):
    # A marker that appeared during the pass stops the next admission; the
    # item already running is never interrupted. The refusal is published the
    # moment it is decided: a forked child's exit status alone reaches the
    # coordinator too late to stop the next admission.
    if runner_disabled():
        narrate(RUNNER_DISABLED + ': item ' + str(item) + ' not admitted')
        publish_refusal()
        return RUNNER_DISABLED_OUTCOME
    if blocked(config['repair']) or dispatch_paused(config):
        return 'rate-limit'
    # Re-read the queue per item: the tick may harvest or the tip may move
    # while an earlier item runs.
    queue_path = ROOT / 'state/queue.json'
    try:
        queue = json.loads(queue_path.read_text()) if queue_path.exists() else {'items': []}
    except (OSError, ValueError) as exc:
        # An external write between the drain's read and this one must not
        # abort the pass and lose the folded triage report: skip this item.
        narrate('repair item ' + str(item) + ' skipped: queue unreadable: ' + str(exc)[:300])
        return None
    jobs = []
    held_runs = set()
    for job_id in job_ids:
        status, job, reason = drain_job(ROOT, config, queue, job_id)
        if not job or job.get('item') != item:
            continue
        if status == 'stale':
            mark_stale(job, reason)
            narrate('repair ' + job_id + ': stale, not dispatched: ' + reason)
            # It stays in its run's chain; process() returns the terminal result.
            jobs.append(job)
        elif status == 'run':
            if unreadable_result(job_id):
                # A malformed result.json is tick-owned evidence: harvest fails
                # the run and retains it, so the job is excluded from dispatch
                # here and in the priority sort instead of crashing the drain.
                narrate('repair ' + job_id + ': skipped: unreadable result.json preserved for tick reconciliation')
                # Later jobs of the same run chain from this job's possible
                # FIXED commit; without its result they would start from a
                # base that omits it, so the whole run waits for the tick.
                held_runs.add(job['run'])
            else:
                jobs.append(job)
        elif reason != 'no queued tick-owned repair run':
            narrate('repair ' + job_id + ': skipped: ' + reason)
    if held_runs:
        for run in sorted(held_runs):
            narrate('repair run ' + str(run) + ': held: a job has an unreadable result.json')
        jobs = [job for job in jobs if job['run'] not in held_runs]
    if not any(pending(job['job']) for job in jobs):
        return None
    try:
        return process_item(config, jobs)
    except Exception as exc:  # a failed item must not stop other items
        narrate('repair item ' + item + ' failed: ' + str(exc)[:300])
        return None


def worker_limit(config):
    limit = config['repair'].get('max_concurrent_items', 1)
    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError('repair.max_concurrent_items must be an integer from 1 to 10')
    return limit


def drain_items(config, groups, order):
    """One coordinator owns admission; forked items have private CQ_* environments.

    Never kill paid workers: on abort or admission failure, reap admitted children
    before releasing service.lock. The service's existing systemd cgroup remains
    the owner of emergency shutdown and its existing drain deadline.

    Returns the items whose workers failed -- a non-zero exit other than a
    rate-limit or runner-disabled stop, a signal, or a lost exit status --
    aggregated only after the finally block has reaped every owned child.
    Intentional admission stops are excluded so the caller can report worker
    failures without treating a deliberate stop as one.
    """
    limit = worker_limit(config)
    active = {}
    stopped = False
    _WORKER_FAILURES.clear()
    try:
        for item in order:
            while len(active) >= limit:
                stopped = reap_item(active) or stopped
            stopped = reap_completed(active)[0] or stopped
            stopped = refusal_published(active) or stopped
            # One coordinator admission check, after any capacity wait and before
            # the next item: it covers a marker that was already present when the
            # item's turn arrived and one written while this pass waited at the
            # cap (a first check before the wait proved redundant in a
            # counterfactual). The serial path's and the child's own gates are the
            # other two lines of defence.
            if runner_disabled():
                narrate(RUNNER_DISABLED + ': pass stopped before ' + str(item))
                break
            if stopped or blocked(config['repair']) or dispatch_paused(config):
                break
            if limit == 1:
                if drain_item(config, item, groups[item]) in ('rate-limit', RUNNER_DISABLED_OUTCOME):
                    break
                continue
            # A child publishes a refusal on a private pipe at the moment it
            # decides, so the coordinator stops admitting without waiting for
            # the exit status. The pipe is IPC, not persisted state.
            refused_r, refused_w = os.pipe()
            # Linearize admission against provider pause writes under the same
            # existing lock. Neither parent nor child retains it during work.
            with cooldown_write():
                if dispatch_paused(config):
                    os.close(refused_r)
                    os.close(refused_w)
                    break
                # The lock wait can outlast an admitted child's refusal and a
                # marker write: re-sample both while admission is still ours,
                # before this fork, or the wait itself becomes an admission.
                stopped = refusal_published(active) or stopped
                if stopped or runner_disabled():
                    if runner_disabled():
                        narrate(RUNNER_DISABLED + ': pass stopped before ' + str(item))
                    os.close(refused_r)
                    os.close(refused_w)
                    break
                # Fork duplicates this parent's stdout/stderr buffers; the child
                # flushes its copy, so flush here or buffered parent lines (such
                # as the backfill triage report) are written again per child.
                sys.stdout.flush()
                sys.stderr.flush()
                # A KeyboardInterrupt between this fork and the registration
                # below would unwind to the finally with no record of the
                # child, and the coordinator could return without reaping it
                # while its work still holds service.lock: hold SIGINT until
                # the child is owned, then let a pending interrupt surface at
                # the barrier read as before. The child unblocks first thing.
                interrupt = {signal.SIGINT}
                signal.pthread_sigmask(signal.SIG_BLOCK, interrupt)
                try:
                    pid = os.fork()
                except BaseException:
                    signal.pthread_sigmask(signal.SIG_UNBLOCK, interrupt)
                    raise
            if pid == 0:
                try:
                    # The fork inherited the parent's blocked mask; the child
                    # keeps its normal interrupt disposition for its own work.
                    signal.pthread_sigmask(signal.SIG_UNBLOCK, interrupt)
                    global _REFUSAL_CHANNEL
                    os.close(refused_r)
                    for _pid, (_item, _rfd) in list(active.items()):
                        os.close(_rfd)  # never hold another child's pipe

                    def publish(byte):
                        try:
                            os.write(refused_w, byte)
                        except OSError:
                            pass

                    # The child decides at the same gate its parent sampled, and
                    # publishes the result before doing anything else: the
                    # coordinator blocks on this byte, so a refusal cannot be
                    # overtaken by the next admission.
                    if runner_disabled():
                        narrate(RUNNER_DISABLED + ': item ' + str(item) + ' not admitted')
                        publish(b'x')
                        code = 3
                    else:
                        publish(b'a')
                        _REFUSAL_CHANNEL = refused_w
                        outcome = drain_item(config, item, groups[item])
                        code = (2 if outcome == 'rate-limit'
                                else 3 if outcome == RUNNER_DISABLED_OUTCOME else 0)
                except BaseException:
                    code = 1
                # Do not run the coordinator's finally/atexit handlers in a child.
                try:
                    sys.stdout.flush()
                    sys.stderr.flush()
                finally:
                    os._exit(code)
            try:
                os.close(refused_w)
                # Register the child BEFORE the blocking read: an interrupt that
                # lands in the barrier must still find this admitted child in
                # active, or the cleanup releases service.lock beneath it.
                active[pid] = (item, refused_r)
            finally:
                # The child is owned now; a SIGINT held during the transition
                # above is delivered from here on, and the cleanup finds it.
                signal.pthread_sigmask(signal.SIG_UNBLOCK, interrupt)
            # Barrier: the child publishes its item-gate result before any work.
            # Accepted means the child passed the gate; refused or a dead child
            # (EOF) latches the coordinator stop.
            try:
                admitted = os.read(refused_r, 1) == b'a'
            except OSError:
                admitted = False
            os.set_blocking(refused_r, False)
            if not admitted:
                stopped = True
    finally:
        while active:
            try:
                reap_item(active)
            except KeyboardInterrupt:
                continue  # keep ownership until every admitted child has exited
    return list(_WORKER_FAILURES)


def refusal_published(active):
    """True once an admitted child has published a refusal.

    A child writes one byte on its private pipe at the instant it refuses,
    before it exits, so the coordinator's stop does not depend on process
    scheduling: an exit status alone can arrive after the next admission."""
    for _pid, (_item, rfd) in list(active.items()):
        try:
            data = os.read(rfd, 1)
        except (BlockingIOError, InterruptedError):
            continue
        except OSError:
            continue
        if data:
            return True
    return False


# Items whose reaped worker failed for a reason that is not an intentional
# admission stop (a rate limit or a runner-disabled refusal): a non-zero exit,
# a signal, or an exit status lost to an interrupt. reap_completed appends as
# it reaps; drain_items clears at entry and returns the aggregate after its
# finally has reaped every owned child.
_WORKER_FAILURES = []


def reap_completed(active):
    """Collect every currently completed owned child before new admission."""
    failed, reaped = False, False
    for pid, (item, rfd) in list(active.items()):
        lost = False
        try:
            found, status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            # An interrupt landed after a previous reap consumed this child's
            # exit status but before its PID was untracked, so the worker has
            # already exited and its status is lost. Untrack it, keep waiting
            # for the remaining owned children, and stop new admission rather
            # than treat the unverified exit as success.
            found, lost = pid, True
        if found:
            del active[pid]
            try:
                os.close(rfd)
            except OSError:
                pass
            reaped = True
            if lost:
                narrate('repair item ' + item + ': worker exit status lost to an interrupt; stopping new admission')
                failed = True
                _WORKER_FAILURES.append(item)
            elif status:
                code = os.waitstatus_to_exitcode(status)
                message = ('provider pause; stopping new admission' if code == 2 else
                           'runner disabled; stopping new admission' if code == 3 else
                           'worker exited with code ' + str(code) if code >= 0 else
                           'worker terminated by signal ' + str(-code))
                narrate('repair item ' + item + ': ' + message)
                failed = True
                if code not in (2, 3):
                    _WORKER_FAILURES.append(item)
    return failed, reaped


def reap_item(active):
    """Wait for owned children only; aggregate failures from the whole poll."""
    while True:
        failed, reaped = reap_completed(active)
        if reaped:
            return failed
        time.sleep(0.1)


def process_item(config, jobs):
    # Each finding has its own worktree; successful commits chain by base.
    item = jobs[0]['item']
    jobs.sort(key=finding_order)
    bases = {}  # run -> tip of that run's successful chain
    for job in jobs:
        # Per-job admission: the plan's slice 5 acceptance is that the
        # in-flight job finishes and the next does not start, so a marker seen
        # between serial jobs of one item stops the rest of that item too.
        if runner_disabled():
            narrate(RUNNER_DISABLED + ': job ' + str(job['job']) + ' not admitted')
            publish_refusal()
            return RUNNER_DISABLED_OUTCOME
        if blocked(config['repair']):
            break  # never start a new finding inside the GLM peak window
        if dispatch_paused(config):
            return 'rate-limit'  # no model call anywhere while the pause marker is live
        try:
            require_canonical_delivery(ROOT, job)
        except ValueError as exc:
            narrate('repair ' + job['job'] + ': skipped: ' + str(exc))
            continue
        base = bases.get(job['run'], job['repair_base'])
        job['repair_base'] = base
        wt = Path(config['worktree_root']) / ('crq-repair-' + item + '-' + job['job'])
        if pending(job['job']) and not wt.exists():
            p = command(['git', 'worktree', 'add', '--detach', str(wt), base], cwd=config['clone'])
            if p.returncode:
                raise RuntimeError('repair worktree creation failed')
        res = process(config, job, wt)
        if dispatch_paused(config):
            return 'rate-limit'
        if res.get('retry_after'):
            break
        if res['verdict'] == 'FIXED':
            bases[job['run']] = res['commits'][-1]
    return None


def recover_job(config, job_id):
    """Revalidate one failed job; the tick still owns preparation and handoff."""
    import crq as c
    import repair_tick
    from crq_repair import recovery
    from crq_repair.bounded import job_path
    if config['repair']['roles']['judge_critical'].get('driver') != 'cq':
        raise ValueError('recovery requires the CQ structured critical judge')
    job = json.loads(job_path(ROOT, job_id).read_text())
    def check_owner():
        queue = c.load_queue()
        item = next((i for i in queue.get('items', []) if i.get('id') == job.get('item')), None)
        record = (item or {}).get('repair_runs', {}).get(job.get('run'))
        if not record or job_id not in record.get('jobs', []):
            raise ValueError('job lacks tick-owned repair record')
        if record.get('fix_pr') or record.get('state') in ('published', 'done'):
            raise ValueError('repair already published or superseded')
        fid = job.get('canonical_finding_id')
        if fid:
            if not isinstance(fid, str) or not re.fullmatch(r'[0-9a-f]{64}', fid):
                raise ValueError('invalid canonical finding identity')
            row = json.loads((ROOT / 'state/backfill/findings/triage' / (fid + '.json')).read_text())
            current = row.get('receipt', {}).get('repair_task')
            if row.get('status') == 'needs-human':
                events = repair_tick.finding_inbox(c).publication.retained()
                event = next((e for e in events if e.get('id') == row.get('previous_event_id')), None)
                payload = (event or {}).get('payload', {})
                if (payload.get('actor') != 'crq-repair' or payload.get('finding_id') != fid
                        or payload.get('evidence', {}).get('repair_task') != job_id):
                    raise ValueError('finding requires an explicit owner decision')
            successor = None
            if current and current != job_id:
                try:
                    successor = json.loads(job_path(ROOT, current).read_text())
                except (OSError, ValueError):
                    pass
            if (row.get('status') not in ('delivered', 'needs-human')
                    or (current != job_id and not (successor and successor.get('origin_job') == job_id
                        and successor.get('recovery_worktree') is True))):
                raise ValueError('canonical finding no longer belongs to this repair')
        if record.get('state') == 'stale':
            prefix = 'superseded by prepared retry '
            note = record.get('error', '')
            candidate = None
            if isinstance(note, str) and note.startswith(prefix):
                try:
                    candidate = json.loads(job_path(ROOT, note[len(prefix):]).read_text())
                except (OSError, ValueError):
                    pass
            if not (candidate and candidate.get('origin_job') == job_id
                    and candidate.get('recovery_worktree') is True):
                raise ValueError('repair already superseded')
    if not c.ran_locked(check_owner):
        raise RuntimeError('tick busy; recovery deferred')
    def judge(old, context, directory):
        if runner_disabled():
            # A handover can start during the tick-lock wait above; the attempt
            # stays deferred, spends no budget and starts no model call.
            narrate(RUNNER_DISABLED + ': recovery judge deferred')
            publish_refusal()
            return {'stop': 'configuration', 'errorClass': 'runner-disabled',
                    'reason': 'runner disabled for host handover; recovery judge deferred'}
        if blocked(config['repair']):
            # The blackout can start during the tick-lock wait above; recover()
            # holds the attempt budget and defers the judgment, never a model call.
            return {'stop': 'configuration', 'errorClass': 'blackout',
                    'reason': 'GLM peak blackout; recovery judge deferred'}
        request = {'job': old['job'], 'run': old['run'], 'triage_context': context}
        return dispatch(config, config['repair']['roles']['judge_critical'], request,
                        config['clone'], directory / 'recovery-judge', judge=True)
    def prepare(old_id, tip, evidence):
        output = []
        def locked():
            check_owner()
            output.append(repair_tick.prepare_current_job(c, c.load_queue(), old_id, tip, evidence,
                                                          preserve_worktree=True))
        if not c.ran_locked(locked):
            raise RuntimeError('tick busy; recovery preparation deferred')
        return output[0]
    def scan(context, output):
        patch = context['retained_patch']
        if patch and not c.secret_scan_diff(patch, output.with_name('recovery-patch-scan.json'))[0]:
            return False
        for index, retained in enumerate(context['retained_attempts']):
            for part, patch in enumerate(retained['patches']):
                if patch and not c.secret_scan_diff(patch, output.with_name(
                        'recovery-attempt-' + str(index) + '-' + str(part) + '-scan.json'))[0]:
                    return False
        contract = context['current_contract']
        if contract['text']:
            path = contract['path']
            diff = 'diff --git a/' + path + ' b/' + path + '\n@@ -0,0 +1 @@\n'
            diff += '\n'.join('+' + line for line in contract['text'].splitlines()) + '\n'
            if not c.secret_scan_diff(diff, output.with_name('recovery-contract-scan.json'))[0]:
                return False
        return triage_context_safe(c, context, output)
    return recovery.recover(ROOT, config, job_id, scan, judge, prepare)


def explicit_job_result(job, outcome):
    """The JSON artifact for an explicitly selected job: its recorded result
    plus the admission outcome, so a caller never has to parse stderr."""
    path = ROOT / 'state/repair' / job['job'] / 'result.json'
    result = json.loads(path.read_text()) if path.exists() else None
    return {'status': outcome or ('finished' if result else 'no-result'), 'job': job['job'], 'result': result}


class UsageError(Exception):
    """An argparse argument failure, routed to the CLI result writer so the
    invocation still emits its one machine-readable JSON artifact."""


class UsageArgumentParser(argparse.ArgumentParser):
    """The CLI parser, whose argument failures are results instead of exits.

    argparse's own error path exits 2 with nothing on stdout (e.g. `--job`
    without a value), which would leave a caller with no JSON artifact. Raising
    here lets run() report the usage error and keep exit code 2.
    """

    def error(self, message):
        raise UsageError(str(message))


def run(argv=None):
    """Returns (exit code, result); main writes result as the one JSON artifact on stdout."""
    parser = UsageArgumentParser(description='Drain eligible repair inbox jobs, or repair one explicit prepared job')
    parser.add_argument('--triage-dry-run', action='store_true')
    parser.add_argument('--job')
    parser.add_argument('--source-sha')
    parser.add_argument('--finding-sha256')
    parser.add_argument('--recover-job')
    try:
        args = parser.parse_args(argv)
    except UsageError as exc:
        narrate('repair dispatch refused: ' + str(exc))
        return 2, {'error': {'kind': 'usage', 'subcommand': None, 'message': str(exc), 'exitCode': 2}}
    # CLI admission before the lock, the state directory and every alternate
    # path (--recover-job, --job): a handed-over host must not write or spend.
    if runner_disabled():
        narrate(RUNNER_DISABLED + ': dispatch refused')
        return 0, {'status': 'refused', 'reason': 'runner-disabled'}
    config = json.loads((ROOT / 'config.json').read_text())
    repair = config.get('repair', {})
    authorization = repair.get('spend_authorization')
    if repair.get('enabled') is not True or not isinstance(authorization, str) or not authorization.strip():
        narrate('repair dispatch disabled: repair.enabled and a recorded spend_authorization are required')
        return 0, {'status': 'disabled', 'reason': 'repair.enabled and a recorded spend_authorization are required'}
    selectors = (args.job, args.source_sha, args.finding_sha256)
    # Presence is separate from validity: an empty string was still supplied,
    # so it must select a job and refuse, never fall through to the drain.
    supplied = tuple(selector is not None for selector in selectors)
    # Mode validation before any alternate path runs: recovery selects exactly
    # one job and never combines with --job/--source-sha/--finding-sha256 or
    # --triage-dry-run.
    # Presence, not truthiness: `--recover-job ''` was still supplied.
    if args.recover_job is not None and (any(supplied) or args.triage_dry_run):
        narrate('repair dispatch refused: recovery selects exactly one job')
        return 2, {'status': 'refused', 'reason': 'recovery selects exactly one job'}
    if args.recover_job is not None and not args.recover_job.strip():
        # An empty recovery selector must refuse, never fall through to the drain.
        narrate('repair dispatch refused: --recover-job must not be empty')
        return 2, {'status': 'refused', 'reason': '--recover-job must not be empty'}
    if args.triage_dry_run and any(supplied):
        # The dry run selects no job; a selector beside it would be ignored.
        narrate('repair dispatch refused: --triage-dry-run takes no job selector')
        return 2, {'status': 'refused', 'reason': '--triage-dry-run takes no job selector'}
    if args.triage_dry_run:
        # dry_run stops delivery, not judging: the preview dispatches paid
        # judgments with the same job identity and output directory the drain
        # uses, so it must hold service.lock or a concurrent pass could start
        # a second judgment on the same pending row. Return busy when another
        # pass owns the lock.
        directory = ROOT / 'state/repair'
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / 'service.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0, {'status': 'busy', 'reason': 'service.lock held by another repair pass'}
            # triage_phase returns its report only when triage is configured and
            # has a rollout; otherwise it returns None having written nothing, so
            # report that explicitly to keep one JSON artifact per exit.
            result = triage_phase(config, dry_run=True)
            if result is None:
                return 0, {'status': 'no-triage', 'reason': 'triage is not configured for this state directory'}
            return 0, result
    if any(supplied) and not all(supplied):
        narrate('repair dispatch refused: --job, --source-sha and --finding-sha256 go together')
        return 2, {'status': 'refused', 'reason': '--job, --source-sha and --finding-sha256 go together'}
    if any(selector is not None and not selector.strip() for selector in selectors):
        narrate('repair dispatch refused: supplied selector values must not be empty')
        return 2, {'status': 'refused', 'reason': 'supplied selector values must not be empty'}
    # Validate all configured paid lanes before any A0 spend. Missing hard
    # budget support is an activation prerequisite, never a soft prompt promise.
    drivers = {role['driver'] for role in repair['roles'].values()}
    for driver in ('codex', 'paseo'):
        if driver in drivers and (not repair.get(driver + '_budget_launcher') or
                                  not repair.get(driver + '_budget_launcher_verified')):
            narrate('repair dispatch disabled: verified ' + driver + ' budget launcher required')
            return 0, {'status': 'disabled', 'reason': 'verified ' + driver + ' budget launcher required'}
    if 'paseo' in drivers and (not repair.get('paseo_host') or not repair.get('paseo_read_only_mode')):
        narrate('repair dispatch disabled: verified Paseo endpoint and read-only mode required')
        return 0, {'status': 'disabled', 'reason': 'verified Paseo endpoint and read-only mode required'}
    # A missing key would otherwise turn every attempt into a FAILED verdict.
    # Every cq role needs at least one ready provider in its fallback chain,
    # whichever provider the committed or host config chose as primary.
    if not all(any(provider_ready(candidate) for candidate in fallback_roles(config, role))
               for role in repair['roles'].values() if role['driver'] == 'cq'):
        narrate('repair dispatch disabled: no cq role provider key is in the service environment')
        return 0, {'status': 'disabled', 'reason': 'no cq role provider key is in the service environment'}
    if blocked(repair):
        narrate('repair dispatch paused: GLM peak blackout')
        return 0, {'status': 'paused', 'reason': 'GLM peak blackout'}
    directory = ROOT / 'state/repair'
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / 'service.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0, {'status': 'busy', 'reason': 'service.lock held by another repair pass'}
        if args.recover_job:
            until = dispatch_paused(config)
            if until:
                narrate('repair recovery paused: provider rate limit until ' + until)
                return 0, {'status': 'paused', 'reason': 'provider rate limit until ' + until}
            error = fetch_clone(config)
            if error:
                narrate('repair recovery deferred: ' + error[:200])
                return 0, {'status': 'deferred', 'reason': error[:200]}
            # The marker can be written during the fetch's tick-lock wait or
            # network call: recheck before the recovery judgment spends.
            if runner_disabled():
                narrate(RUNNER_DISABLED + ': recovery deferred for ' + args.recover_job)
                return 0, {'status': 'deferred', 'reason': 'runner-disabled'}
            result = recover_job(config, args.recover_job)
            if result.get('report', {}).get('stop') == 'rate-limit':
                rate_limit_pause(result['report'], args.recover_job)
            return 0, result
        if all(supplied):
            job = select_job(ROOT, config, args.job, args.source_sha, args.finding_sha256)
            outcome = process_item(config, [job])
            return 0, explicit_job_result(job, outcome)
        # drain() never returns None: each early exit reports its own
        # structured status, so 'drained' only ever means a pass that ran.
        result = drain(config)
        return (1 if result.get('status') == 'error' else 0), result




def main(argv=None):
    """Every CLI path ends in exactly one JSON artifact on stdout."""
    try:
        code, result = run(argv)
    except Exception as exc:
        # An operational failure (a wrong finding digest, corrupt state) still owes
        # the caller its one JSON artifact: exit 1, never a bare traceback.
        narrate('repair dispatch failed: ' + str(exc)[:300])
        narrate(traceback.format_exc())
        write_result({'error': {'kind': 'failed', 'subcommand': None, 'message': str(exc)[:200], 'exitCode': 1}})
        return 1
    if result is not None:
        write_result(result)
    return code


if __name__ == '__main__':
    sys.exit(main())

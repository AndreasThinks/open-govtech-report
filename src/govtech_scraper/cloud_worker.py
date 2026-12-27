"""Bounded Railway cron worker. Default dry-run; administration never infers.

All service adapters accept fake transports. CLI credentials come only from explicit
process environment, never dotenv, application caches or interactive login files.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
import hashlib
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
import sqlite3
import shutil
import tempfile
import time

from .cloud_retention import MAX_KEEP, record_completed, retain, run_retention
from .cloud_state import HubTransport, PrivateState
from .db import CLASSIFIABLE
from .decision.evidence import (EvidenceClassifier, EvidenceStore, OpenRouterClient,
                                 release_refused_claims,
    MODEL_PRICES_USD_PER_TOKEN, DEFAULT_PROMPT_VERSION, build_graphql_readme_query,
    decode_graphql_readmes, source_from_repo)
from .decision.incremental import IncrementalPlanner, PlanAction, classify_incremental, merge_public_metadata
from .decision.period_budget import (RecurringAuthorization, PeriodBudget, active_authorization,
    approve_authorization, supersede_authorization)
from .decision.source_worker import AioHttpGraphQLTransport
from .decision.store import row_to_repository
from .decision.taxonomy import load_taxonomy
from .railway_rollout import update_public_index as update_index
from .operations import DATASET, failure_reason, publish_bundle, valid_sha, verify_remote, artifact_metadata
from .publication import prepare_classification_publication, prepare_publication, check_freshness, FILES
from .railway_web import bootstrap, DATASET as PUBLIC_URL

MODEL = 'openai/gpt-6-luna'


def checked_prices(prices):
    for field in ('input', 'output'):
        value = prices.get(field)
        if (not isinstance(value, (float, int)) or not math.isfinite(value)
                or value != MODEL_PRICES_USD_PER_TOKEN[MODEL][field]):
            raise ValueError('Reviewed model prices missing or changed; operator review required')


def metadata_identity(path):
    """Content identity excludes labels/operator state and local surrogate history IDs."""
    digest = hashlib.sha256()
    with closing(sqlite3.connect(path)) as conn:
        for table in ('repositories', 'accounts', 'repository_snapshots'):
            cols = [r[1] for r in conn.execute(f'PRAGMA table_info({table})') if r[1] != 'id']
            names = ','.join('"' + c + '"' for c in cols)
            digest.update(table.encode())
            for row in conn.execute(f'SELECT {names} FROM {table} ORDER BY {names}'):
                digest.update(json.dumps(row, separators=(',', ':')).encode())
    return digest.hexdigest()


class ProviderRefusedRun(RuntimeError):
    """OpenRouter refused the key or account; the run stopped at the first refusal."""


class PublicHub:
    def __init__(self, api, download, *, bootstrap_fn=bootstrap):
        self.api, self.download, self.bootstrap_fn = api, download, bootstrap_fn

    def head(self):
        info = self.api.repo_info(repo_id=DATASET, repo_type='dataset')
        if info.private is not False:
            raise ValueError('Metadata source must be public')
        return valid_sha(info.sha)

    def snapshot(self, target):
        revision = self.head()
        return self.bootstrap_fn(f'{PUBLIC_URL}/resolve/{revision}/data/govtech.db', target)

    # operations uses this adapter for exact remote manifest readback.
    def hf_hub_download(self, **kwargs):
        return self.download(**kwargs)

    def __getattr__(self, name):
        return getattr(self.api, name)


class PriceLookup:
    def __init__(self, *, transport=None):
        self.transport = transport

    async def prices(self):
        if self.transport:
            data = await self.transport()
        else:
            import aiohttp
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                async with session.get('https://openrouter.ai/api/v1/models') as response:
                    response.raise_for_status()
                    data = await response.json()
        matches = [m for m in data.get('data', []) if m.get('id') == MODEL]
        if len(matches) != 1:
            raise ValueError('Reviewed model missing from price lookup')
        price = matches[0].get('pricing', {})
        try:
            result = {'input': float(price['prompt']), 'output': float(price['completion'])}
        except (KeyError, ValueError, TypeError):
            raise ValueError('Missing model prices') from None
        checked_prices(result)
        return result


class TargetedSources:
    """One bounded public GraphQL request per selected original; no catalogue selector.

    Missing/inaccessible/oversized responses remain pending. No synthetic README,
    REST fanout, automatic retry or execution of README instructions.
    """
    def __init__(self, token, *, transport=None):
        self.token = token
        self.transport = transport or AioHttpGraphQLTransport()

    async def acquire(self, db, repos, *, limit, deadline, clock=time.monotonic):
        acquired = 0
        for repo in repos[:limit]:
            remaining = deadline - clock()
            if remaining <= 0:
                break
            response = await self.transport.post_graphql(build_graphql_readme_query([repo]),
                token=self.token, timeout=min(30, remaining))
            if response.status in (401, 403):
                raise ValueError('Public README access refused; check GitHub credential')
            if response.status != 200:
                continue
            for item, text, sha, status in decode_graphql_readmes(response.payload, [repo]):
                if status != 'fetched':
                    continue
                EvidenceStore(db).save_source(source_from_repo(item, text, sha, status))
                db.conn.commit()
                acquired += 1
        return acquired


def check_disk_headroom(directory):
    """Conservative admission gate, not a reservation or a cleanup operation.

    Allow four DB footprints for merge/snapshot/export/checkpoint staging plus
    1 GiB for growth and receipts. Include WAL bytes not yet in the master.
    Recheck after merge and before publication; concurrent growth can still fail.
    Recovery inventory intentionally does not use this paid-job admission gate.
    """
    directory = Path(directory)
    footprint = (directory / 'master.db').stat().st_size
    wal = directory / 'master.db-wal'
    if wal.exists():
        footprint += wal.stat().st_size
    required = 4 * footprint + 1024**3
    free = shutil.disk_usage(directory).free
    if free < required:
        raise RuntimeError(f'Insufficient free disk: {free} bytes available, {required} required; maintenance recovery needed')
    return {'free_bytes': free, 'required_bytes': required}


def _recorded_source_fields(source_json, *, history):
    """History stores an envelope; the current cache stores flat string fields."""
    try:
        payload = json.loads(source_json)
    except (ValueError, TypeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    fields = payload.get('fields') if history else payload
    # Metadata fields are optional, but source identity and string values are not.
    if (not isinstance(fields, dict)
            or not fields.get('repository') or not fields.get('html_url')
            or not all(isinstance(value, str) for value in fields.values())):
        return {}
    return fields


def caveat_exclusions(db):
    """Conservative explicit self-disqualification, never invented negative labels."""
    import re
    pattern = re.compile(r'\b(?:insufficient (?:evidence|support)|not (?:enough|supported|established)|'
                         r'no (?:direct |explicit )?(?:evidence|support)|omit(?:ted)?|cannot (?:infer|establish|confirm))\b', re.I)
    exclusions = []
    rows = db.conn.execute("""SELECT t.*, c.source_hash FROM evidence_classification_tags t
        JOIN evidence_classifications c USING(html_url,taxonomy_version,model)""").fetchall()
    for row in rows:
        source = db.conn.execute('SELECT source_json FROM evidence_source_history WHERE source_hash=?',
                                 (row['source_hash'],)).fetchone()
        history = source is not None
        if source is None:
            # html_url is indexed; a hash-only lookup scans the catalogue per tag.
            source = db.conn.execute('SELECT source_json FROM evidence_sources WHERE html_url=? AND source_hash=?',
                                     (row['html_url'], row['source_hash'])).fetchone()
        fields = _recorded_source_fields(source[0], history=history) if source else {}
        reason = None
        if not row['quote'] or row['quote'] not in fields.get(row['source_field'], ''):
            reason = 'Literal quote cannot be verified against recorded source; withdrawn for review'
        elif pattern.search(row['rationale']):
            reason = 'Positive rationale explicitly disclaims support; withdrawn for review'
        if reason:
            exclusions.append({k: row[k] for k in ('html_url','taxonomy_version','model','tag_id')} | {'reason': reason})
    return exclusions


def verify_volume(directory, environ=os.environ, mountinfo=Path('/proc/self/mountinfo')):
    if Path(directory).resolve() != Path('/data') or environ.get('RAILWAY_VOLUME_MOUNT_PATH') != '/data':
        raise ValueError('Paid mode requires explicit Railway /data volume configuration')
    if not any(line.split()[4] == '/data' for line in mountinfo.read_text().splitlines()):
        raise ValueError('Paid mode requires an actual /data mount; ephemeral fallback refused')


# New repos are classified ahead of the backlog: about 250 a week at roughly $0.001 each.
FRESH_DAYS = 30


def fresh_cutoff(now=None, days=FRESH_DAYS):
    return ((now or datetime.now(UTC)) - timedelta(days=days)).strftime('%Y-%m-%dT%H:%M:%S')


def _is_fresh(repo, floor):
    return (repo.created_at or '') >= floor


def prioritise(repos, cursor, fresh_floor):
    """Fresh repos first (newest first), then the rest rotated from the cursor."""
    fresh = sorted((r for r in repos if _is_fresh(r, fresh_floor)), key=lambda r: r.created_at or '', reverse=True)
    rest = [r for r in repos if not _is_fresh(r, fresh_floor)]
    return fresh + [r for r in rest if r.html_url > cursor] + [r for r in rest if r.html_url <= cursor]


def split_acquisitions(pending, assessed, *, source_limit, recheck_limit, recheck_cursor=''):
    """Split README acquisitions into the main pass and a separate re-check pass.

    `pending` is the prioritised list of repos the planner wants re-read; `assessed`
    holds URLs that already have a labelled or abstained result. A push hides such a
    result until its README is re-read, and most re-reads keep it for free, so with
    recheck_limit > 0 they get their own allowance instead of competing with
    untagged repos. Re-checks rotate from their own cursor so a repo whose README
    keeps failing cannot hold the front of the queue. recheck_limit == 0 keeps the
    single shared pass.
    """
    if recheck_limit <= 0:
        return pending[:source_limit], []
    main = [r for r in pending if r.html_url not in assessed][:source_limit]
    waiting = sorted((r for r in pending if r.html_url in assessed), key=lambda r: r.html_url)
    rotated = [r for r in waiting if r.html_url > recheck_cursor] + [r for r in waiting if r.html_url <= recheck_cursor]
    return main, rotated[:recheck_limit]


def advance_cursor(state, db, items, fresh_floor):
    """Move the rotating cursor past the last backlog repo handled; fresh repos don't move it."""
    backlog = [r for r in items if not _is_fresh(r, fresh_floor)]
    if backlog:
        state.set(db, 'cursor', backlog[-1].html_url)


class Worker:
    def __init__(self, state, public, *, sources=None, prices=None, client=None,
                 clock=time.monotonic, volume_check=verify_volume, client_factory=None,
                 source_commit=None, retention_keep=3):
        self.state, self.public = state, public
        self.sources, self.prices, self.client = sources, prices, client
        self.clock, self.volume_check = clock, volume_check
        self.client_factory = client_factory
        # None disables automatic bundle retention; the operator command still works.
        self.retention_keep = retention_keep
        self.source_commit = source_commit if source_commit is not None else os.environ.get('RAILWAY_GIT_COMMIT_SHA')

    def merge(self, db):
        with tempfile.TemporaryDirectory(prefix='govtech-public-') as folder:
            snapshot = self.public.snapshot(Path(folder) / 'public.db')
            merge_public_metadata(db, snapshot.path)
            identity = metadata_identity(self.state.master)
            if identity != self.state.get(db, 'metadata_identity'):
                # Pin once per metadata content, never per classification publication.
                self.state.set(db, 'increment', snapshot.dataset_sha)
                self.state.set(db, 'metadata_identity', identity)
            self.state.set(db, 'source_publication', snapshot.dataset_sha)
            return snapshot.dataset_sha

    async def run(self, *, mode='dry-run', publish=False, rollout=False,
                  inference_enabled=False, authorization_id=None, limit=50, source_limit=50,
                  recheck_limit=0, concurrency=2, deadline_seconds=1800, checkpoint_margin=180):
        if mode not in ('dry-run', 'classify') or not 1 <= concurrency <= 2 or min(limit, source_limit) < 1 or recheck_limit < 0:
            raise ValueError('Invalid worker bounds')
        if deadline_seconds <= checkpoint_margin or checkpoint_margin < 1:
            raise ValueError('Deadline must reserve checkpoint time')
        if mode == 'dry-run' and (publish or rollout):
            raise ValueError('Dry-run cannot publish or roll out')
        if rollout and not publish:
            raise ValueError('Rollout requires explicit publication')
        started = self.clock()
        paid_deadline = started + deadline_seconds - checkpoint_margin
        status = dict(phase='planned', planned=0, reused=0, acquire=0, classified=0,
                      labelled=0, abstained=0, failed=0, quarantined=0, budget_exhausted=False)
        with self.state.lock():
            if mode == 'classify':
                check_disk_headroom(self.state.directory)
            db = self.state.open_normal()
            checkpoint_allowed = succeeded = False
            initial_spend = db.conn.execute('SELECT COALESCE(SUM(COALESCE(actual_usd,reserved_usd)),0) FROM openrouter_budget_ledger').fetchone()[0]
            try:
                # A durable publication receipt needs only rollout verification on retry.
                # Return before metadata acquisition, provider work or paid-mode gates.
                if rollout and self.current_pending_rollout(db):
                    checkpoint_allowed = True
                    self.publish(db, None, rollout=True)
                    status['phase'] = 'rollout-completed'
                    succeeded = True
                    return status
                if mode == 'classify':
                    if not inference_enabled or not authorization_id:
                        raise ValueError('Classify requires explicit inference enable and authorization ID')
                    self.volume_check(self.state.directory)
                    active = active_authorization(db)
                    if not active or active[0] != authorization_id:
                        raise ValueError('Matching active persisted authorization required')
                    authorization = RecurringAuthorization(**json.loads(active[1]))
                    if self.state.get(db, 'inference_disabled', True):
                        raise ValueError('Restored state inference-disabled pending operator recovery')
                    if self.client is None and self.client_factory is not None:
                        self.client = self.client_factory()
                    # Refusals are unbilled; release them so their repos leave quarantine.
                    status['released_refused'] = release_refused_claims(db.conn)
                    # Released holds are not this run's spend.
                    initial_spend = db.conn.execute('SELECT COALESCE(SUM(COALESCE(actual_usd,reserved_usd)),0) FROM openrouter_budget_ledger').fetchone()[0]
                parent = self.merge(db)
                planner = IncrementalPlanner(db, model=MODEL, prompt_version=DEFAULT_PROMPT_VERSION, taxonomy=load_taxonomy())
                repos = [row_to_repository(row) for row in db.conn.execute(
                    'SELECT * FROM repositories WHERE COALESCE(current,1)=1 AND COALESCE(fork,0)=0 '
                    f'AND {CLASSIFIABLE} ORDER BY html_url')]
                # Durable rotating cursor prevents failed acquisitions starving later work.
                # Repos created in the last FRESH_DAYS go first, so new work is classified
                # within days instead of waiting for the cursor to come round.
                cursor = self.state.get(db, 'cursor', '')
                fresh_floor = fresh_cutoff()
                repos = prioritise(repos, cursor, fresh_floor)
                plans = [(r, planner.plan(r)) for r in repos]
                status['planned'] = len(plans)
                status['quarantined'] = sum(p.action == PlanAction.QUARANTINE for _, p in plans)
                assessed = {u for (u,) in db.conn.execute(
                    "SELECT html_url FROM evidence_classifications WHERE model=? AND status IN ('labelled','abstained')",
                    (MODEL,))}
                acquire, recheck = split_acquisitions(
                    [r for r,p in plans if p.action == PlanAction.ACQUIRE], assessed,
                    source_limit=source_limit, recheck_limit=recheck_limit,
                    recheck_cursor=self.state.get(db, 'recheck_cursor', ''))
                status['acquire'] = len(acquire)
                status['recheck'] = len(recheck)
                if mode == 'dry-run':
                    status['reused'] = sum(p.action == PlanAction.REUSE for _,p in plans)
                    return status
                check_disk_headroom(self.state.directory)
                checkpoint_allowed = True
                self.state.set(db, 'terminal_status', status | {'phase': 'running'})
                self.state.checkpoint(db)
                if acquire and self.sources and self.clock() < paid_deadline:
                    try:
                        await asyncio.wait_for(self.sources.acquire(db, acquire, limit=source_limit,
                            deadline=paid_deadline, clock=self.clock), timeout=max(.001, paid_deadline-self.clock()))
                    finally:
                        advance_cursor(self.state, db, acquire, fresh_floor)
                # Re-checks run after the main pass so untagged repos are never delayed.
                # They stop early enough to leave a third of the remaining paid window
                # (at least ten minutes) for classification.
                recheck_deadline = paid_deadline - max(600, (paid_deadline - self.clock()) / 3)
                if recheck and self.sources and self.clock() < recheck_deadline:
                    try:
                        await asyncio.wait_for(self.sources.acquire(db, recheck, limit=recheck_limit,
                            deadline=recheck_deadline, clock=self.clock), timeout=max(.001, recheck_deadline-self.clock()))
                    finally:
                        self.state.set(db, 'recheck_cursor', recheck[-1].html_url)
                queue = []
                for repo in repos:
                    plan = planner.plan(repo)
                    if plan.action == PlanAction.REUSE:
                        planner.rebind(repo, plan.source)
                        status['reused'] += 1
                    elif plan.action == PlanAction.CLASSIFY and len(queue) < limit:
                        queue.append(repo)
                budget = PeriodBudget(db, authorization=authorization, increment_id=self.state.get(db, 'increment'), enabled=True)
                if queue and self.clock() < paid_deadline:
                    checked_prices(await asyncio.wait_for(self.prices.prices(), timeout=max(.001, paid_deadline-self.clock())))
                    self.state.mark_dirty(db)
                    classifier = EvidenceClassifier(client=self.client, budget=budget, model=MODEL,
                        taxonomy=load_taxonomy(), prompt_version=DEFAULT_PROMPT_VERSION, max_output_tokens=900)
                    result = await asyncio.wait_for(classify_incremental(db, classifier, queue, concurrency=concurrency),
                                                   timeout=max(.001, paid_deadline-self.clock()))
                    status.update(classified=result.scored, failed=result.failed,
                                  budget_exhausted=bool(result.stopped_early))
                    if result.provider_refused:
                        # Fail loudly: from Oct 23 to Dec 4, 2026 every refused call was
                        # recorded as pending and the nightly job still exited 0.
                        raise ProviderRefusedRun(result.provider_refused)
                    for repo in queue:
                        row = db.conn.execute('SELECT status FROM evidence_classifications WHERE html_url=? AND model=?',
                                              (repo.html_url, MODEL)).fetchone()
                        if row and row[0] in ('labelled', 'abstained'):
                            status[row[0]] += 1
                    advance_cursor(self.state, db, queue, fresh_floor)
                month = datetime.now(UTC).strftime('%Y-%m')
                monthly, spent = db.conn.execute('''SELECT
                    COALESCE(SUM(CASE WHEN l.status!='completed' THEN l.reserved_usd
                      WHEN a.authorization_id!='legacy-one-off' AND a.utc_month=? THEN COALESCE(l.actual_usd,l.reserved_usd) ELSE 0 END),0),
                    COALESCE(SUM(CASE WHEN l.run_id=? THEN COALESCE(l.actual_usd,l.reserved_usd) ELSE 0 END),0)
                    FROM openrouter_budget_ledger l LEFT JOIN openrouter_claim_authorizations a ON a.claim_id=l.id''',
                    (month, budget.run_id)).fetchone()
                total = db.conn.execute('SELECT COALESCE(SUM(COALESCE(actual_usd,reserved_usd)),0) FROM openrouter_budget_ledger').fetchone()[0]
                status.update(month_actual_plus_holds_usd=monthly, increment_spend_usd=spent,
                              run_spend_usd=total-initial_spend)
                if publish:
                    self.publish(db, parent, rollout=rollout)
                status['phase'] = 'budget-exhausted' if status['budget_exhausted'] else 'completed'
                succeeded = True
                return status
            except BaseException as exc:
                status['phase'] = 'deadline' if isinstance(exc, (asyncio.TimeoutError, asyncio.CancelledError)) else 'failed'
                # Never persist provider exception text, tokens or raw receipt payloads in status.
                status['error'] = type(exc).__name__
                status['reason'] = failure_reason(exc)
                raise
            finally:
                self.state.set(db, 'terminal_status', status)
                try:
                    if checkpoint_allowed:
                        self.state.checkpoint(db)
                        # Only after a successful job and its verified checkpoint, inside the
                        # lock already held here. Half the checkpoint margin stays in reserve.
                        if succeeded and self.retention_keep is not None:
                            self.cleanup(db, status, deadline=started + deadline_seconds - checkpoint_margin / 2)
                finally:
                    db.close()

    def cleanup(self, db, status, *, deadline):
        """Best-effort bundle retention; its failure is reported, never raised into the job."""
        try:
            report = retain(self.state, db, self.public, keep=self.retention_keep, apply=True,
                            clock=self.clock, deadline=deadline)
            counts = {}
            for item in report['bundles']:
                counts[item['state']] = counts.get(item['state'], 0) + 1
            status['retention'] = {key: report[key] for key in ('phase', 'keep', 'blockers', 'deleted',
                                                                'bytes_freed', 'missing')} | {'bundles': counts}
        except Exception as exc:
            status['retention'] = {'phase': 'failed', 'error': type(exc).__name__}
        try:
            self.state.set(db, 'terminal_status', status)
        except Exception:
            pass

    def current_pending_rollout(self, db):
        """A pending rollout of an older dataset would put superseded data back on the site."""
        pending = self.state.get(db, 'pending_rollout')
        if pending and pending.get('dataset_sha') != self.public.head():
            self.state.set(db, 'pending_rollout', None)
            return None
        return pending

    def publish(self, db, parent, *, rollout=False, attempts=2):
        previous = self.current_pending_rollout(db) if rollout else None
        if rollout and previous:
            update_index(previous, self.public)
            self.state.set(db, 'pending_rollout', None)
            return previous
        import uuid
        folder = self.state.directory / 'publication'
        pending = self.state.get(db, 'pending_publication')
        if pending:
            folder = Path(pending['directory'])
            head = self.public.head()
            verify_remote(self.public, head, pending['manifest'], pending['artifacts'])
            receipt = pending | {'dataset_sha': head}
        else:
            # Code provenance is independent of the dataset's optimistic concurrency guard.
            # Validate only for new bundles so dry-run and durable receipt recovery still work.
            source_commit = self.source_commit
            if not isinstance(source_commit, str) or not re.fullmatch(r'[0-9a-f]{40}', source_commit):
                raise ValueError('Expected immutable source code commit SHA from Worker injection or RAILWAY_GIT_COMMIT_SHA')
            for attempt in range(attempts):
                check_disk_headroom(self.state.directory)
                folder = self.state.directory / ('publication-' + uuid.uuid4().hex)
                # Recheck literal source proof and stale metadata via existing exporter.
                for item in caveat_exclusions(db):
                    with db.conn:
                        db.conn.execute('INSERT OR IGNORE INTO evidence_review_exclusions VALUES (?,?,?,?,?)',
                            tuple(item[k] for k in ('html_url','taxonomy_version','model','tag_id','reason')))
                try:
                    manifest = prepare_classification_publication(self.state.master, folder, source_commit=source_commit, allow_partial=True)
                except ValueError as exc:
                    if str(exc) not in ('No evidence classifications available for publication', 'No fresh assessed evidence classifications available'):
                        raise
                    manifest = prepare_publication(self.state.master, folder, source_commit=source_commit)
                check_freshness(manifest)
                intent = {'directory': str(folder), 'dataset': DATASET, 'parent_commit': parent, 'manifest': manifest,
                    'artifacts': {f'data/{name}': artifact_metadata(folder/name) for name in (*FILES,'manifest.json')}}
                self.state.set(db, 'pending_publication', intent)
                try:
                    receipt = publish_bundle(folder, self.public, parent_commit=parent)
                    break
                except Exception as exc:
                    code = getattr(getattr(exc, 'response', None), 'status_code', None)
                    if code not in (409, 412):
                        # Ambiguous response: exact remote readback or retain intent and stop.
                        head = self.public.head()
                        verify_remote(self.public, head, manifest, intent['artifacts'])
                        receipt = intent | {'dataset_sha': head}
                        break
                    self.state.set(db, 'pending_publication', None)
                    if attempt + 1 == attempts:
                        raise RuntimeError('Public metadata conflict; bounded rebase exhausted') from None
                    parent = self.merge(db)
                    planner = IncrementalPlanner(db, model=MODEL, prompt_version=DEFAULT_PROMPT_VERSION, taxonomy=load_taxonomy())
                    for row in db.conn.execute(f'SELECT * FROM repositories WHERE current=1 AND fork=0 AND {CLASSIFIABLE}').fetchall():
                        repo = row_to_repository(row)
                        plan = planner.plan(repo)
                        if plan.action == PlanAction.REUSE:
                            planner.rebind(repo, plan.source)
        # Store sufficient receipt for existing HF rollout without re-purchasing results.
        if 'stats' not in receipt:
            from .api.queries import Catalogue
            receipt['stats'] = Catalogue(str(folder / 'govtech.db')).stats()
        self.state.set(db, 'last_publication', receipt)
        # Completion proof for later retention, recorded before the intent is cleared.
        record_completed(self.state, db, folder, receipt)
        self.state.set(db, 'pending_publication', None)
        self.state.set(db, 'pending_rollout', receipt)
        if rollout:
            update_index(receipt, self.public)
            self.state.set(db, 'pending_rollout', None)
        return receipt


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument('--mode', choices=['dry-run','classify','bootstrap-only','restore-only','approve-recurring',
                                           'supersede-recurring','retention'], default='dry-run')
    result.add_argument('--previous-authorization-id',
                        help='supersede-recurring: the currently active authorization being replaced')
    result.add_argument('--data-dir', default='/data')
    result.add_argument('--publish', action='store_true')
    result.add_argument('--rollout', action='store_true')
    result.add_argument('--authorization-id')
    result.add_argument('--monthly-usd', type=float)
    result.add_argument('--increment-usd', type=float)
    result.add_argument('--approved-at')
    result.add_argument('--effective-at')
    result.add_argument('--limit', type=int, default=50)
    result.add_argument('--source-limit', type=int, default=50)
    result.add_argument('--recheck-limit', type=int, default=0,
                        help='Separate README re-reads for already-tagged repos that were pushed (0 = share --source-limit)')
    result.add_argument('--concurrency', type=int, default=2)
    result.add_argument('--deadline', type=int, default=1800)
    result.add_argument('--checkpoint-margin', type=int, default=180)
    result.add_argument('--retention-keep', type=int, default=3,
                        help=f'Recent completed publication bundles kept on the volume (1-{MAX_KEEP})')
    result.add_argument('--no-auto-retention', action='store_true',
                        help='Classify runs leave every bundle in place')
    result.add_argument('--apply', action='store_true', help='Retention mode: delete instead of inventory')
    result.add_argument('--reconcile-receipts', action='store_true',
                        help='Retention mode: adopt older bundles proven by their own receipt.json')
    return result


def execute(args):
    # Programmatic callers may predate the retention options; defaults match the parser.
    apply, reconcile = getattr(args, 'apply', False), getattr(args, 'reconcile_receipts', False)
    keep = getattr(args, 'retention_keep', 3)
    if args.mode != 'retention' and (apply or reconcile):
        raise ValueError('Apply and receipt reconciliation belong to retention mode')
    if type(keep) is not int or not 1 <= keep <= MAX_KEEP:
        raise ValueError(f'Retention window must be an integer from 1 to {MAX_KEEP}')
    if args.mode == 'retention' and (args.publish or args.rollout):
        raise ValueError('Administrative modes cannot publish or infer')
    from huggingface_hub import HfApi, hf_hub_download
    token = os.environ.get('GOVTECH_HF_TOKEN')
    if not token:
        raise ValueError('Explicit GOVTECH_HF_TOKEN required for private state')
    api = HfApi(token=token)
    def download(**kwargs):
        return hf_hub_download(token=token, **kwargs)
    state = PrivateState(HubTransport(api=api, download=download), args.data_dir)
    if args.mode in ('bootstrap-only', 'restore-only', 'approve-recurring', 'supersede-recurring'):
        if args.publish or args.rollout:
            raise ValueError('Administrative modes cannot publish or infer')
        with state.lock():
            if args.mode in ('bootstrap-only', 'restore-only'):
                state.install(restore=args.mode == 'restore-only')
            else:
                if None in (args.authorization_id, args.monthly_usd, args.increment_usd, args.approved_at, args.effective_at):
                    raise ValueError('Approval requires explicit ID, both caps and aware timestamps')
                if args.mode == 'supersede-recurring' and not args.previous_authorization_id:
                    raise ValueError('Supersession requires the active --previous-authorization-id')
                db = state.open_normal()
                try:
                    authorization = RecurringAuthorization(args.authorization_id, args.monthly_usd,
                        args.increment_usd, args.approved_at, args.effective_at)
                    if args.mode == 'supersede-recurring':
                        supersede_authorization(db, authorization, previous_id=args.previous_authorization_id)
                    else:
                        approve_authorization(db, authorization)
                    state.checkpoint(db)
                finally:
                    db.close()
        print(json.dumps({'phase': args.mode, 'completed': True}))
        return
    if args.mode == 'retention':
        # Takes the worker lock itself; fails fast instead of waiting on a running job.
        print(json.dumps(run_retention(state, PublicHub(api, download), keep=keep,
            apply=apply, reconcile=reconcile), sort_keys=True))
        return
    worker = Worker(state, PublicHub(api, download),
        retention_keep=None if getattr(args, 'no_auto_retention', False) else keep,
        sources=TargetedSources(os.environ.get('GOVTECH_GITHUB_TOKEN', '')),
        prices=PriceLookup(), client_factory=(lambda: OpenRouterClient(
            api_key=os.environ.get('OPENROUTER_API_KEY', ''), model=MODEL))
            if args.mode == 'classify' else None)
    status = asyncio.run(worker.run(mode=args.mode, publish=args.publish, rollout=args.rollout,
        inference_enabled=os.environ.get('GOVTECH_INFERENCE_ENABLED') == 'true',
        authorization_id=args.authorization_id, limit=args.limit, source_limit=args.source_limit,
        recheck_limit=getattr(args, 'recheck_limit', 0), concurrency=args.concurrency, deadline_seconds=args.deadline, checkpoint_margin=args.checkpoint_margin))
    print(json.dumps(status, sort_keys=True))


def _child(args):
    try:
        execute(args)
    except Exception as exc:
        # Sanitized actionable category; full private ledger/receipts remain on volume.
        print(json.dumps({'phase': 'failed', 'error': type(exc).__name__, 'reason': failure_reason(exc),
                          'action': 'Inspect private terminal status and checkpoint; do not reset or retry paid claims'}), flush=True)
        raise SystemExit(1)


def main():
    args = parser().parse_args()
    if args.deadline < 1:
        raise SystemExit('Deadline must be positive')
    # Parent watchdog terminates even a blocked synchronous HF SDK or SDK thread.
    process = multiprocessing.get_context('fork').Process(target=_child, args=(args,))
    process.start()
    process.join(args.deadline)
    if process.is_alive():
        process.kill()
        process.join()
        print('{"phase":"hard-deadline","action":"Inspect intact ledger; remote dirty marker remains protective"}')
        raise SystemExit(124)
    raise SystemExit(process.exitcode)


if __name__ == '__main__':
    main()

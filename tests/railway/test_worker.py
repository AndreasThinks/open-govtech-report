"""Offline worker safety regressions. No credentials or external services."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from govtech_scraper.db import Database
from govtech_scraper.decision.evidence import OpenRouterBudget
from govtech_scraper.cloud_state import PrivateState, HubTransport, validate_master


class FakeHub:
    def __init__(self):
        self.sha = 'a' * 40
        self.private = True
        self.files = {self.sha: {}}
        self.writes = 0
    def repo_info(self, **kwargs):
        return SimpleNamespace(sha=kwargs.get('revision', self.sha), private=self.private)
    def hf_hub_download(self, *, revision, filename, **kwargs):
        return self.files[revision][filename]
    def create_commit(self, *, operations, parent_commit, **kwargs):
        assert parent_commit == self.sha
        self.writes += 1
        new = f'{self.writes:040x}'
        contents = dict(self.files[self.sha])
        for op in operations:
            dest = self.root / f'{new}-{op.path_in_repo.replace("/", "-")}'
            value = op.path_or_fileobj
            dest.write_bytes(value if isinstance(value, bytes) else Path(value).read_bytes())
            contents[op.path_in_repo] = str(dest)
        self.files[new] = contents
        self.sha = new
        return SimpleNamespace(oid=new)


@pytest.fixture
def state(tmp_path):
    api = FakeHub()
    api.root = tmp_path
    return PrivateState(HubTransport(api=api, download=api.hf_hub_download), tmp_path / 'volume'), api


def seed(path):
    db = Database(str(path))
    OpenRouterBudget(db, ceiling_usd=50, run_id='old')
    return db


def test_source_binding_is_atomic_before_post(tmp_path):
    db = seed(tmp_path / 'seed.db')
    budget = OpenRouterBudget(db, ceiling_usd=50, run_id='old')
    claim = budget.reserve(model='openai/gpt-6-luna', request_hash='exact',
        estimated_input_tokens=10, max_output_tokens=900, source_url='https://github.com/a/b')
    assert db.conn.execute('SELECT source_url FROM openrouter_pending_bindings').fetchone()[0] == 'https://github.com/a/b'
    assert db.conn.execute('SELECT status FROM openrouter_budget_ledger WHERE id=?', (claim.id,)).fetchone()[0] == 'reserved'
    with pytest.raises(ValueError, match='binding'):
        budget.reserve_or_pending(model='openai/gpt-6-luna', request_hash='exact',
            estimated_input_tokens=10, max_output_tokens=900, source_url='https://github.com/a/c')
    db.close()


def test_missing_master_never_created(state):
    manager, api = state
    with pytest.raises(ValueError, match='master'):
        manager.open_normal()
    assert not manager.master.exists()
    assert api.writes == 0


def test_reject_empty_ledger(tmp_path):
    db = Database(str(tmp_path / 'empty.db'))
    db.close()
    with pytest.raises(ValueError):
        validate_master(tmp_path / 'empty.db')


def test_private_repo_only(state):
    manager, api = state
    api.private = False
    with pytest.raises(ValueError, match='private'):
        manager.remote()
    with pytest.raises(ValueError):
        HubTransport(api=api, download=api.hf_hub_download, repo='AndreasThinks/government-github-repos')


def test_duplicate_lock(state):
    manager, _ = state
    with manager.lock():
        with pytest.raises(RuntimeError, match='writer'):
            with manager.lock():
                pass


def paths_info(self, *, revision, paths, **kwargs):
    from govtech_scraper.operations import artifact_metadata
    result = []
    for name in paths:
        if name in self.files[revision]:
            meta = artifact_metadata(self.files[revision][name])
            result.append(SimpleNamespace(path=name, size=meta['bytes'], lfs=None, blob_id=meta['git_blob']))
    return result
FakeHub.get_paths_info = paths_info


def upload_seed(manager, api, tmp_path):
    from govtech_scraper.operations import artifact_metadata
    path = tmp_path / 'migration.db'
    db = seed(path)
    db.close()
    meta = artifact_metadata(path)
    manifest = {'schema_version': 1, 'private_state': True, 'state_id': 'f'*32,
        'master': {k: meta[k] for k in ('bytes', 'sha256')},
        'source_publication': 'b'*40, 'metadata_publication': 'b'*40,
        'created_at': '2026-10-14T00:00:00+00:00'}
    m = tmp_path / 'manifest.json'
    m.write_text(json.dumps(manifest))
    r = tmp_path / 'reviews.json'
    r.write_text('[]')
    api.files[api.sha] = {'state/master.db': str(path), 'state/manifest.json': str(m),
                          'state/review-exclusions.json': str(r)}


def test_bootstrap_checkpoint_lost_volume_dirty_restore(state, tmp_path):
    manager, api = state
    upload_seed(manager, api, tmp_path)
    manager.install()
    db = manager.open_normal()
    assert db.conn.execute('PRAGMA synchronous').fetchone()[0] == 2
    manager.checkpoint(db)
    manager.mark_dirty(db)
    # Uncertain POST exists only on volume, beyond last backup.
    OpenRouterBudget(db, ceiling_usd=50, run_id='interrupted').reserve(
        model='openai/gpt-6-luna', request_hash='held', estimated_input_tokens=1,
        max_output_tokens=900, source_url='https://github.com/a/b')
    db.close()
    manager.master.unlink()
    with pytest.raises(ValueError):
        manager.open_normal()
    with pytest.raises(ValueError, match='initialized'):
        manager.install()
    manager.install(restore=True)
    db = manager.open_normal()
    with pytest.raises(ValueError, match='operator recovery'):
        manager.mark_dirty(db)
    manager.checkpoint(db)
    assert manager.remote()[1]['dirty'] is True
    db.close()


def test_bad_hash_preserves_old_target(state, tmp_path):
    manager, api = state
    upload_seed(manager, api, tmp_path)
    path = Path(api.files[api.sha]['state/manifest.json'])
    value = json.loads(path.read_text())
    value['master']['sha256'] = '0'*64
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match='manifest'):
        manager.install()
    assert not manager.master.exists()
    assert api.writes == 0


def test_intact_dirty_restart_and_wal_backup(state, tmp_path):
    manager, api = state
    upload_seed(manager, api, tmp_path)
    manager.install()
    db = manager.open_normal()
    manager.mark_dirty(db)
    manager.set(db, 'committed_in_wal', 42)
    db.close()
    db = manager.open_normal()
    manager.mark_dirty(db)
    revision = manager.checkpoint(db)
    import sqlite3
    with sqlite3.connect(api.files[revision]['state/master.db']) as backup:
        assert backup.execute("SELECT value FROM openrouter_worker_state WHERE key='committed_in_wal'").fetchone()[0] == '42'
    assert manager.remote()[1]['dirty'] is False
    db.close()


def test_prices_and_stable_metadata_identity(tmp_path):
    from govtech_scraper.cloud_worker import checked_prices, metadata_identity
    from govtech_scraper.decision.evidence import MODEL_PRICES_USD_PER_TOKEN
    checked_prices({'input': 1e-7, 'output': 5e-7})
    for price in ({}, {'input': float('nan'), 'output': 5e-7}, {'input': 2e-7, 'output': 5e-7}):
        with pytest.raises(ValueError):
            checked_prices(price)
    db = seed(tmp_path / 'identity.db')
    before = metadata_identity(tmp_path / 'identity.db')
    OpenRouterBudget(db, ceiling_usd=50, run_id='different')
    assert metadata_identity(tmp_path / 'identity.db') == before
    db.close()


async def test_targeted_source_transport_limit(tmp_db, sample_repos):
    from govtech_scraper.cloud_worker import TargetedSources
    from govtech_scraper.decision.source_worker import GraphQLResponse
    class Transport:
        calls = 0
        async def post_graphql(self, query, **kwargs):
            self.calls += 1
            return GraphQLResponse(200, {'data': {'r0': {'isPrivate': False,
                'md': {'text': 'Public README', 'oid': 'blob', 'isTruncated': False}}}})
    transport = Transport()
    count = await TargetedSources('fake', transport=transport).acquire(tmp_db, sample_repos,
        limit=1, deadline=100, clock=lambda: 0)
    assert count == 1 and transport.calls == 1


async def test_timeout_and_abrupt_cancel_keep_binding(tmp_db, sample_repo):
    from govtech_scraper.decision.evidence import EvidenceClassifier, source_from_repo
    from govtech_scraper.decision.taxonomy import load_taxonomy
    for error in (TimeoutError, asyncio.CancelledError):
        class Client:
            async def classify(self, *args, **kwargs):
                assert tmp_db.conn.execute('SELECT source_url FROM openrouter_pending_bindings ORDER BY bound_at DESC LIMIT 1').fetchone()[0] == sample_repo.html_url
                raise error()
        source = source_from_repo(sample_repo, error.__name__)
        classifier = EvidenceClassifier(client=Client(), budget=OpenRouterBudget(tmp_db, ceiling_usd=50, run_id='test'),
            model='openai/gpt-6-luna', taxonomy=load_taxonomy())
        with pytest.raises(error):
            await classifier.classify_source(source)
    assert tmp_db.conn.execute("SELECT COUNT(*) FROM openrouter_budget_ledger WHERE status IN ('uncertain','reserved')").fetchone()[0] == 2


@pytest.fixture
def running_worker(state, tmp_path, sample_repos):
    from govtech_scraper.cloud_worker import Worker
    from govtech_scraper.decision.period_budget import RecurringAuthorization, approve_authorization
    manager, api = state
    upload_seed(manager, api, tmp_path)
    manager.install()
    public_path = tmp_path / 'public.db'
    public_db = Database(str(public_path))
    public_db.save_repositories(sample_repos)
    public_db.close()
    class Public:
        def snapshot(self, target):
            return SimpleNamespace(path=public_path, dataset_sha='b'*40)
    db = manager.open_normal()
    approve_authorization(db, RecurringAuthorization('approved', 5, 2, '2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00'))
    db.close()
    return Worker(manager, Public(), volume_check=lambda _: None), api


async def test_default_no_paid_or_remote_writes(running_worker, monkeypatch):
    monkeypatch.delenv('RAILWAY_GIT_COMMIT_SHA', raising=False)
    monkeypatch.delenv('GOVTECH_SOURCE_COMMIT', raising=False)
    worker, api = running_worker
    writes = api.writes
    status = await worker.run()
    assert status['planned'] == 3
    assert status['acquire'] == 3
    assert api.writes == writes
    db = worker.state.open_normal()
    assert db.conn.execute('SELECT COUNT(*) FROM openrouter_budget_ledger').fetchone()[0] == 0
    db.close()


async def test_runnable_transport_adapters_and_no_prefix_starvation(running_worker):
    from govtech_scraper.cloud_worker import TargetedSources, PriceLookup
    from govtech_scraper.decision.source_worker import GraphQLResponse
    from govtech_scraper.decision.evidence import OpenRouterClient
    worker, api = running_worker
    class GitHub:
        async def post_graphql(self, query, **kwargs):
            return GraphQLResponse(200, {'data': {'r0': {'isPrivate': False,
                'md': {'text': 'A public component.', 'oid': 'sha'}}}})
    class Provider:
        calls = 0
        async def post_json(self, url, *, payload, **kwargs):
            self.calls += 1
            assert payload['model'] == 'openai/gpt-6-luna'
            assert payload['max_tokens'] == 900
            return {'id': 'gen-fake', 'usage': {'cost': .0001}, 'choices': [{'finish_reason': 'stop',
                'message': {'content': json.dumps({'domain': None, 'kind': None, 'tags': [],
                    'abstentions': {'domain': 'insufficient evidence', 'kind': 'insufficient evidence', 'tags': []}})}}]}
    provider = Provider()
    async def prices():
        return {'data': [{'id': 'openai/gpt-6-luna', 'pricing': {'prompt': '0.0000001', 'completion': '0.0000005'}}]}
    worker.sources = TargetedSources('fake', transport=GitHub())
    worker.prices = PriceLookup(transport=prices)
    worker.client = OpenRouterClient(api_key='fake', model='openai/gpt-6-luna', transport=provider)
    for i in range(3):
        status = await worker.run(mode='classify', inference_enabled=True, authorization_id='approved', limit=1, source_limit=1)
        assert status['classified'] == 1 and status['abstained'] == 1
        assert status['run_spend_usd'] == pytest.approx(.0001)
    assert provider.calls == 3
    status = await worker.run(mode='classify', inference_enabled=True, authorization_id='approved', limit=1, source_limit=1)
    assert status['reused'] == 3 and provider.calls == 3
    db = worker.state.open_normal()
    assert len({r[0] for r in db.conn.execute('SELECT run_id FROM openrouter_budget_ledger')}) == 1
    assert not worker.state.remote()[1]['dirty']
    db.close()


async def test_refused_openrouter_key_fails_the_run_loudly(running_worker):
    from govtech_scraper.cloud_worker import TargetedSources, PriceLookup, ProviderRefusedRun
    from govtech_scraper.decision.source_worker import GraphQLResponse
    from govtech_scraper.decision.evidence import OpenRouterClient
    worker, api = running_worker
    class GitHub:
        async def post_graphql(self, query, **kwargs):
            return GraphQLResponse(200, {'data': {f'r{i}': {'isPrivate': False,
                'md': {'text': 'A public component.', 'oid': 'sha'}} for i in range(3)}})
    class Provider:
        calls = 0
        async def post_json(self, url, *, payload, **kwargs):
            self.calls += 1
            return {'_http_status': 401, 'error': {'code': 401, 'message': 'User not found.'}}
    provider = Provider()
    async def prices():
        return {'data': [{'id': 'openai/gpt-6-luna', 'pricing': {'prompt': '0.0000001', 'completion': '0.0000005'}}]}
    worker.sources = TargetedSources('fake', transport=GitHub())
    worker.prices = PriceLookup(transport=prices)
    worker.client = OpenRouterClient(api_key='fake', model='openai/gpt-6-luna', transport=provider)
    with pytest.raises(ProviderRefusedRun, match='HTTP 401'):
        await worker.run(mode='classify', inference_enabled=True, authorization_id='approved', limit=3, source_limit=3)
    assert provider.calls == 1
    db = worker.state.open_normal()
    status = json.loads(db.conn.execute("SELECT value FROM openrouter_worker_state WHERE key='terminal_status'").fetchone()[0])
    assert status['phase'] == 'failed'
    assert status['reason'] == 'ProviderRefusedRun: OpenRouter refused the request (HTTP 401); no fallback enabled'
    assert db.conn.execute("SELECT COUNT(*) FROM openrouter_budget_ledger WHERE status='uncertain'").fetchone()[0] == 1
    db.close()

    # With a working key, the next run releases the unbilled refusal at $0 and
    # the parked repository is classified again.
    class Working:
        calls = 0
        async def post_json(self, url, *, payload, **kwargs):
            self.calls += 1
            return {'id': 'gen-ok', 'usage': {'cost': .0001}, 'choices': [{'finish_reason': 'stop',
                'message': {'content': json.dumps({'domain': None, 'kind': None, 'tags': [],
                    'abstentions': {'domain': 'insufficient evidence', 'kind': 'insufficient evidence', 'tags': []}})}}]}
    working = Working()
    worker.client = OpenRouterClient(api_key='fake', model='openai/gpt-6-luna', transport=working)
    status = await worker.run(mode='classify', inference_enabled=True, authorization_id='approved', limit=3, source_limit=3)
    assert status['released_refused'] == 1
    assert status['classified'] == 3 and working.calls == 3 and status['quarantined'] == 0
    db = worker.state.open_normal()
    assert db.conn.execute("SELECT COUNT(*) FROM openrouter_budget_ledger WHERE status='uncertain'").fetchone()[0] == 0
    assert db.conn.execute("SELECT COUNT(*) FROM openrouter_refused_receipts").fetchone()[0] == 1
    assert db.conn.execute("SELECT actual_usd FROM openrouter_budget_ledger ORDER BY id LIMIT 1").fetchone()[0] == 0
    assert status['run_spend_usd'] == pytest.approx(.0003)
    db.close()


async def test_rejected_paid_gate_has_no_remote_writes(running_worker):
    worker, api = running_worker
    writes = api.writes
    with pytest.raises(ValueError, match='enable'):
        await worker.run(mode='classify')
    assert api.writes == writes


@pytest.mark.parametrize('classified', [True, False])
@pytest.mark.parametrize('provenance', ['injected', 'railway'])
def test_publication_repeat_conflict_and_private_strip(running_worker, tmp_path, monkeypatch, classified, provenance):
    from govtech_scraper.cloud_worker import PublicHub
    from govtech_scraper.decision.evidence import EvidenceStore, source_from_repo, taxonomy_digest, DEFAULT_PROMPT_VERSION
    from govtech_scraper.decision.taxonomy import load_taxonomy
    from govtech_scraper.decision.store import row_to_repository
    worker, _ = running_worker
    from govtech_scraper.cloud_worker import Worker
    monkeypatch.setenv('GOVTECH_SOURCE_COMMIT', 'f' * 40)
    monkeypatch.setenv('RAILWAY_GIT_COMMIT_SHA', 'd' * 40)
    code_sha = 'c' * 40 if provenance == 'injected' else 'd' * 40
    worker = Worker(worker.state, worker.public,
                    **({'source_commit': code_sha} if provenance == 'injected' else {}))
    api = FakeHub()
    api.root = tmp_path
    api.private = False
    worker.public = PublicHub(api, api.hf_hub_download)
    db = worker.state.open_normal()
    # Use the existing real merge adapter before swapping to publication fake.
    public_db = Database(str(tmp_path / 'public.db'))
    from govtech_scraper.decision.incremental import merge_public_metadata
    merge_public_metadata(db, public_db.db_path)
    public_db.close()
    taxonomy = load_taxonomy()
    for row in db.conn.execute('SELECT * FROM repositories').fetchall():
        repo = row_to_repository(row)
        source = source_from_repo(repo, 'sending emails and SMS')
        store = EvidenceStore(db)
        store.save_source(source)
        store.save_success(html_url=repo.html_url, taxonomy_version=taxonomy.version,
            model='openai/gpt-6-luna', prompt_version=DEFAULT_PROMPT_VERSION,
            input_hash=source.input_hash('openai/gpt-6-luna', DEFAULT_PROMPT_VERSION, taxonomy),
            source=source, domain=None, kind=None, tags=[], usage={'cost': .0001},
            abstentions={'domain': 'unknown', 'kind': 'unknown', 'tags': []}, taxonomy_sha=taxonomy_digest(taxonomy))
    from datetime import UTC, datetime
    now = datetime.now(UTC).isoformat()
    db.conn.execute('INSERT INTO scrape_runs VALUES (?,?,?,?,?,?)', ('run', now, now, 1, 1, 1))
    db.conn.execute('INSERT INTO account_fetches VALUES (?,?,?,?,?,?)', ('run','gov-org','succeeded',3,None,now))
    db.conn.commit()
    if not classified:
        db.conn.execute('DELETE FROM evidence_classifications')
        db.conn.commit()
    first_parent = api.sha
    first = worker.publish(db, first_parent)
    assert first['manifest']['source_commit'] == code_sha
    assert first['parent_commit'] == first_parent
    second = worker.publish(db, api.sha)
    assert first['dataset_sha'] != second['dataset_sha']
    assert second['manifest']['source_commit'] == code_sha
    assert second['parent_commit'] == first['dataset_sha']
    import sqlite3
    with sqlite3.connect(api.files[api.sha]['data/govtech.db']) as conn:
        assert not any(r[0].startswith('openrouter_') for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"))
    assert worker.state.get(db, 'pending_rollout')['dataset_sha'] == second['dataset_sha']
    # A competing metadata publisher wins once. Rebase keeps paid rows and newer history.
    import shutil
    newer = tmp_path / 'newer.db'
    shutil.copyfile(api.files[api.sha]['data/govtech.db'], newer)
    newer_db = Database(str(newer))
    newer_db.conn.execute("UPDATE repositories SET stars=999,last_scraped=?", (datetime.now(UTC).isoformat(),))
    newer_db.conn.commit()
    newer_db.close()
    worker.public.snapshot = lambda target: SimpleNamespace(path=newer, dataset_sha='e'*40)
    original_commit = api.create_commit
    conflicts = []
    parents = []
    def conflict_once(**kwargs):
        parents.append(kwargs["parent_commit"])
        if not conflicts:
            conflicts.append(True)
            api.files['e'*40] = dict(api.files[api.sha])
            api.sha = 'e'*40
            error = RuntimeError('conflict')
            error.response = SimpleNamespace(status_code=409)
            raise error
        return original_commit(**kwargs)
    api.create_commit = conflict_once
    original_rows = [tuple(r) for r in db.conn.execute('SELECT * FROM evidence_classifications')]
    retried = worker.publish(db, second['dataset_sha'])
    assert parents == [second['dataset_sha'], 'e' * 40]
    assert retried['parent_commit'] == 'e' * 40
    assert retried['manifest']['source_commit'] == code_sha
    assert [tuple(r) for r in db.conn.execute('SELECT * FROM evidence_classifications')] == original_rows
    assert db.conn.execute('SELECT MIN(stars) FROM repositories').fetchone()[0] == 999
    # Real bundles and receipts: retention removes only the two superseded, remotely
    # verified publications; the conflict-abandoned attempt has no proof and stays.
    from govtech_scraper.cloud_retention import retain
    bundles = sorted(p.name for p in worker.state.directory.glob('publication-*'))
    assert len(bundles) == 4
    with worker.state.lock():
        worker.state.checkpoint(db)
        report = retain(worker.state, db, worker.public, keep=1, apply=True)
    assert len(report['deleted']) == 2 and report['bytes_freed'] > 0
    left = {item['name']: item['state'] for item in report['bundles'] if item['state'] != 'deleted'}
    assert sorted(left.values()) == ['retained-window', 'unrecorded']
    assert sorted(p.name for p in worker.state.directory.glob('publication-*')) == sorted(left)
    assert worker.state.get(db, 'last_publication')['dataset_sha'] == retried['dataset_sha']
    db.close()


@pytest.fixture
def caveat_source(tmp_db, sample_repo):
    from govtech_scraper.decision.evidence import EvidenceStore, source_from_repo, DEFAULT_PROMPT_VERSION, taxonomy_digest
    from govtech_scraper.decision.taxonomy import load_taxonomy
    taxonomy = load_taxonomy()
    source = source_from_repo(sample_repo, 'sending emails and SMS')
    store = EvidenceStore(tmp_db)
    store.save_source(source)
    store.save_success(html_url=sample_repo.html_url, taxonomy_version=taxonomy.version,
        model='openai/gpt-6-luna', prompt_version=DEFAULT_PROMPT_VERSION,
        input_hash=source.input_hash('openai/gpt-6-luna', DEFAULT_PROMPT_VERSION, taxonomy),
        source=source, domain=None, kind=None,
        tags=[{'id':'notifications', 'quote':'sending emails and SMS', 'rationale':'No explicit evidence; omit', 'source_field':'readme'}],
        usage={'cost':.0001}, abstentions={}, taxonomy_sha=taxonomy_digest(taxonomy))
    return source


@pytest.mark.parametrize('storage', ['history', 'flat'])
def test_positive_caveats_and_nonliteral_quotes_are_withdrawn(tmp_db, caveat_source, storage):
    from govtech_scraper.cloud_worker import caveat_exclusions
    if storage == 'flat':
        tmp_db.conn.execute('DELETE FROM evidence_source_history')
    assert len(caveat_exclusions(tmp_db)) == 1
    tmp_db.conn.execute("UPDATE evidence_classification_tags SET rationale='Supported', quote='invented'")
    assert len(caveat_exclusions(tmp_db)) == 1
    tmp_db.conn.execute("UPDATE evidence_classification_tags SET quote='sending emails and SMS'")
    assert caveat_exclusions(tmp_db) == []


@pytest.mark.parametrize('storage', ['history', 'flat'])
@pytest.mark.parametrize('damage', [
    'invalid-json', 'null', 'list', 'string', 'missing-fields', 'null-fields',
    'list-fields', 'missing-quote-field', 'missing-repository', 'missing-url',
    'list-value', 'dict-value', 'number-value', 'bool-value', 'null-value',
])
def test_invalid_caveat_source_fails_closed(tmp_db, caveat_source, storage, damage):
    from govtech_scraper.cloud_worker import caveat_exclusions
    tmp_db.conn.execute("UPDATE evidence_classification_tags SET rationale='Supported'")
    fields = dict(caveat_source.fields)
    if damage.startswith('missing-'):
        fields.pop({'missing-quote-field': 'readme', 'missing-repository': 'repository',
                    'missing-url': 'html_url'}.get(damage, 'readme'), None)
    values = {'list-value': ['sending emails and SMS'],
              'dict-value': {'sending emails and SMS': True}, 'number-value': 123,
              'bool-value': True, 'null-value': None}
    if damage in values:
        fields['readme'] = values[damage]
    payload = {'fields': fields} if storage == 'history' else fields
    structures = {'null': None, 'list': [], 'string': 'sending emails and SMS',
                  'missing-fields': {}, 'null-fields': {'fields': None},
                  'list-fields': {'fields': ['sending emails and SMS']}}
    if damage in structures:
        payload = structures[damage]
    raw = '{broken' if damage == 'invalid-json' else json.dumps(payload)
    table = 'evidence_source_history' if storage == 'history' else 'evidence_sources'
    if storage == 'flat':
        tmp_db.conn.execute('DELETE FROM evidence_source_history')
    tmp_db.conn.execute(f'UPDATE {table} SET source_json=?', (raw,))
    before = tmp_db.conn.total_changes
    exclusions = caveat_exclusions(tmp_db)
    assert len(exclusions) == 1
    assert exclusions[0]['reason'].startswith('Literal quote cannot be verified')
    assert tmp_db.conn.total_changes == before


@pytest.mark.parametrize('damage', ['absent', 'wrong-hash', 'wrong-field', 'empty-quote'])
def test_caveat_requires_exact_recorded_source(tmp_db, caveat_source, damage):
    from govtech_scraper.cloud_worker import caveat_exclusions
    tmp_db.conn.execute('DELETE FROM evidence_source_history')
    tmp_db.conn.execute("UPDATE evidence_classification_tags SET rationale='Supported'")
    if damage == 'absent':
        tmp_db.conn.execute('DELETE FROM evidence_sources')
    elif damage == 'wrong-hash':
        tmp_db.conn.execute("UPDATE evidence_sources SET source_hash='other'")
    elif damage == 'wrong-field':
        tmp_db.conn.execute("UPDATE evidence_classification_tags SET source_field='description'")
    else:
        tmp_db.conn.execute("UPDATE evidence_classification_tags SET quote=''")
    assert len(caveat_exclusions(tmp_db)) == 1


def test_caveat_history_takes_precedence_over_current_cache(tmp_db, caveat_source):
    from govtech_scraper.cloud_worker import caveat_exclusions
    tmp_db.conn.execute("UPDATE evidence_classification_tags SET rationale='Supported'")
    tmp_db.conn.execute("UPDATE evidence_sources SET source_json='{}'")
    assert caveat_exclusions(tmp_db) == []


@pytest.mark.parametrize('storage', ['history', 'flat'])
def test_caveat_optional_metadata_need_not_exist(tmp_db, caveat_source, storage):
    from govtech_scraper.cloud_worker import caveat_exclusions
    fields = {key: caveat_source.fields[key] for key in ('repository', 'html_url', 'readme')}
    table = 'evidence_source_history' if storage == 'history' else 'evidence_sources'
    if storage == 'flat':
        tmp_db.conn.execute('DELETE FROM evidence_source_history')
    payload = {'fields': fields} if storage == 'history' else fields
    tmp_db.conn.execute(f'UPDATE {table} SET source_json=?', (json.dumps(payload),))
    tmp_db.conn.execute("UPDATE evidence_classification_tags SET rationale='Supported'")
    assert caveat_exclusions(tmp_db) == []


def test_caveat_source_lookups_use_indexes(tmp_db, caveat_source):
    from govtech_scraper.cloud_worker import caveat_exclusions
    tmp_db.conn.execute('DELETE FROM evidence_source_history')
    tmp_db.conn.execute('PRAGMA automatic_index=OFF')
    statements = []
    tmp_db.conn.set_trace_callback(statements.append)
    try:
        caveat_exclusions(tmp_db)
    finally:
        tmp_db.conn.set_trace_callback(None)
    lookups = [s for s in statements if s.startswith('SELECT source_json')]
    assert len(lookups) == 2
    for sql in lookups:
        plan = [row[3] for row in tmp_db.conn.execute('EXPLAIN QUERY PLAN ' + sql)]
        assert any('SEARCH' in detail and 'INDEX' in detail for detail in plan), plan
        assert not any('SCAN' in detail for detail in plan), plan


def test_volume_guard(tmp_path):
    from govtech_scraper.cloud_worker import verify_volume
    mount = tmp_path / 'mountinfo'
    mount.write_text('1 2 0:1 / /data rw - ext4 device rw\n')
    verify_volume('/data', {'RAILWAY_VOLUME_MOUNT_PATH':'/data'}, mount)
    for directory, env in [('/tmp', {'RAILWAY_VOLUME_MOUNT_PATH':'/data'}), ('/data', {})]:
        with pytest.raises(ValueError):
            verify_volume(directory, env, mount)
    mount.write_text('1 2 0:1 / / rw - overlay overlay rw\n')
    with pytest.raises(ValueError):
        verify_volume('/data', {'RAILWAY_VOLUME_MOUNT_PATH':'/data'}, mount)


def test_clean_checkpoint_detects_rolled_back_volume(state, tmp_path):
    import shutil
    manager, api = state
    upload_seed(manager, api, tmp_path)
    manager.install()
    old = tmp_path / 'old.db'
    shutil.copyfile(manager.master, old)
    db = manager.open_normal()
    manager.checkpoint(db)
    db.close()
    shutil.copyfile(old, manager.master)
    with pytest.raises(ValueError, match='checkpoint'):
        manager.open_normal()


def test_watchdog_kills_stuck_sync_adapter(monkeypatch):
    import sys
    import time
    from govtech_scraper import cloud_worker
    monkeypatch.setattr(sys, 'argv', ['worker','--deadline','1'])
    monkeypatch.setattr(cloud_worker, 'execute', lambda args: time.sleep(30))
    start = time.monotonic()
    with pytest.raises(SystemExit) as exc:
        cloud_worker.main()
    assert exc.value.code == 124
    assert time.monotonic() - start < 5


def test_restore_cannot_discard_existing_uncheckpointed_holds(state, tmp_path):
    manager, api = state
    upload_seed(manager, api, tmp_path)
    manager.install()
    db = manager.open_normal()
    manager.mark_dirty(db)
    OpenRouterBudget(db, ceiling_usd=50, run_id='hold').reserve(model='openai/gpt-6-luna',
        request_hash='hold', estimated_input_tokens=1, max_output_tokens=900, source_url='url')
    db.close()
    with pytest.raises(ValueError, match='existing master'):
        manager.install(restore=True)
    db = manager.open_normal()
    assert db.conn.execute('SELECT COUNT(*) FROM openrouter_budget_ledger').fetchone()[0] == 1
    db.close()


def test_pending_rollout_resumes_without_republication(running_worker, monkeypatch):
    from govtech_scraper import cloud_worker
    worker, _ = running_worker
    db = worker.state.open_normal()
    receipt = {'dataset_sha': 'c'*40}
    worker.state.set(db, 'pending_rollout', receipt)
    worker.public.head = lambda: 'c'*40
    seen = []
    monkeypatch.setattr(cloud_worker, 'update_index', lambda value, api: seen.append(value))
    assert worker.publish(db, 'b'*40, rollout=True) == receipt
    assert seen == [receipt]
    assert worker.state.get(db, 'pending_rollout') is None
    db.close()


def test_superseded_pending_rollout_is_dropped_not_replayed(running_worker, monkeypatch):
    # A newer publication (e.g. the weekly scrape) must not be undone by an older pending rollout.
    from govtech_scraper import cloud_worker
    worker, _ = running_worker
    db = worker.state.open_normal()
    worker.state.set(db, 'pending_rollout', {'dataset_sha': 'c'*40})
    worker.public.head = lambda: 'd'*40
    monkeypatch.setattr(cloud_worker, 'update_index',
                        lambda value, api: pytest.fail('superseded receipt must not be rolled out'))
    assert worker.current_pending_rollout(db) is None
    assert worker.state.get(db, 'pending_rollout') is None
    db.close()


def test_failure_reason_keeps_fixed_messages_only():
    from govtech_scraper.operations import failure_reason
    assert failure_reason(RuntimeError('Railway write readback unresolved; operator review required')) == \
        'RuntimeError: Railway write readback unresolved; operator review required'
    assert failure_reason(RuntimeError('Railway API HTTP 401')) == \
        'RuntimeError: Railway API HTTP 401'
    assert failure_reason(RuntimeError('Railway API transport failed (TimeoutError)')) == \
        'RuntimeError: Railway API transport failed (TimeoutError)'
    assert failure_reason(RuntimeError('Railway GraphQL error: invalid project token')) == \
        'RuntimeError: Railway GraphQL error: invalid project token'
    assert failure_reason(RuntimeError('arbitrary: potentially secret')) == 'RuntimeError'
    assert failure_reason(RuntimeError('401 for https://x?token=abc')) == 'RuntimeError'
    assert failure_reason(KeyError('secret')) == 'KeyError'


def test_private_transfer_rejects_wrong_revision_and_hash(state, tmp_path):
    manager, api = state
    upload_seed(manager, api, tmp_path)
    original = api.repo_info
    api.repo_info = lambda **kwargs: SimpleNamespace(private=True, sha='d'*40)
    with pytest.raises(ValueError, match='revision'):
        manager.hub.read('a'*40, 'state/master.db')
    api.repo_info = original
    real_paths = api.get_paths_info
    def corrupt(**kwargs):
        result = real_paths(**kwargs)
        result[0].blob_id = 'bad'
        return result
    api.get_paths_info = corrupt
    with pytest.raises(ValueError, match='hash'):
        manager.hub.read('a'*40, 'state/master.db')


@pytest.mark.parametrize('value', [None, '', 'main', 'a' * 39, 'a' * 41, 'g' * 40, 'a' * 40 + '\n'])
@pytest.mark.parametrize('provenance', ['injected', 'railway'])
def test_publication_rejects_missing_or_invalid_code_sha(running_worker, monkeypatch, value, provenance):
    from govtech_scraper import cloud_worker
    worker, _ = running_worker
    monkeypatch.setenv('GOVTECH_SOURCE_COMMIT', 'f' * 40)
    monkeypatch.delenv('RAILWAY_GIT_COMMIT_SHA', raising=False)
    kwargs = {}
    if provenance == 'injected':
        kwargs['source_commit'] = value
        if value is not None:
            monkeypatch.setenv('RAILWAY_GIT_COMMIT_SHA', 'd' * 40)
    elif value is not None:
        monkeypatch.setenv('RAILWAY_GIT_COMMIT_SHA', value)
    worker = cloud_worker.Worker(worker.state, worker.public, **kwargs)
    def unexpected(*args, **kwargs):
        pytest.fail('Invalid provenance must fail before preparing any publication')
    monkeypatch.setattr(cloud_worker, 'prepare_classification_publication', unexpected)
    monkeypatch.setattr(cloud_worker, 'prepare_publication', unexpected)
    db = worker.state.open_normal()
    try:
        with pytest.raises(ValueError, match='source code commit SHA'):
            worker.publish(db, 'b' * 40)
        assert worker.state.get(db, 'pending_publication') is None
    finally:
        db.close()


def test_pending_publication_preserves_original_provenance(running_worker, monkeypatch):
    from govtech_scraper import cloud_worker
    worker, _ = running_worker
    monkeypatch.delenv('RAILWAY_GIT_COMMIT_SHA', raising=False)
    monkeypatch.setenv('GOVTECH_SOURCE_COMMIT', 'f' * 40)
    pending = {'directory': str(worker.state.directory / 'publication'),
               'parent_commit': 'b' * 40, 'manifest': {'source_commit': 'c' * 40},
               'artifacts': {}, 'stats': {}}
    worker.public.head = lambda: 'e' * 40
    seen = []
    monkeypatch.setattr(cloud_worker, 'verify_remote', lambda *args: seen.append(args))
    def unexpected(*args, **kwargs):
        pytest.fail('Resume must verify the original bundle without preparing or uploading')
    monkeypatch.setattr(cloud_worker, 'prepare_classification_publication', unexpected)
    monkeypatch.setattr(cloud_worker, 'prepare_publication', unexpected)
    monkeypatch.setattr(cloud_worker, 'publish_bundle', unexpected)
    db = worker.state.open_normal()
    try:
        worker.state.set(db, 'pending_publication', pending)
        receipt = worker.publish(db, 'd' * 40)
        assert receipt == pending | {'dataset_sha': 'e' * 40}
        assert seen == [(worker.public, 'e' * 40, pending['manifest'], pending['artifacts'])]
        assert worker.state.get(db, 'pending_publication') is None
    finally:
        db.close()


def test_new_repos_are_classified_before_the_backlog():
    from datetime import datetime, UTC
    from govtech_scraper.cloud_worker import advance_cursor, fresh_cutoff, prioritise
    floor = fresh_cutoff(datetime(2026, 12, 7, tzinfo=UTC))
    assert floor == '2026-11-07T00:00:00'
    r = lambda url, created: SimpleNamespace(html_url=url, created_at=created)
    repos = [r('a', '2020-01-01T00:00:00Z'), r('b', '2026-12-01T00:00:00Z'), r('c', '2021-01-01T00:00:00Z'),
             r('d', '2026-11-20T00:00:00Z'), r('e', None)]
    order = [x.html_url for x in prioritise(repos, 'a', floor)]
    assert order == ['b', 'd', 'c', 'e', 'a']  # fresh newest first, then the backlog from the cursor

    class State:
        cursor = 'a'
        def set(self, db, key, value):
            self.cursor = value
    state = State()
    advance_cursor(state, None, [repos[1], repos[3]], floor)
    assert state.cursor == 'a'  # a run of only fresh repos leaves the backlog cursor alone
    advance_cursor(state, None, [repos[1], repos[2]], floor)
    assert state.cursor == 'c'


def test_rechecks_get_their_own_rotating_allowance():
    from types import SimpleNamespace as R
    from govtech_scraper.cloud_worker import split_acquisitions
    pending = [R(html_url=u) for u in ('n1', 't3', 'n2', 't1', 'n3', 't2')]
    tagged = {'t1', 't2', 't3'}
    # Off by default: one shared pass, unchanged order.
    main, recheck = split_acquisitions(pending, tagged, source_limit=4, recheck_limit=0)
    assert [r.html_url for r in main] == ['n1', 't3', 'n2', 't1'] and recheck == []
    # On: untagged repos keep the whole main allowance; re-checks rotate by URL.
    main, recheck = split_acquisitions(pending, tagged, source_limit=2, recheck_limit=2)
    assert [r.html_url for r in main] == ['n1', 'n2']
    assert [r.html_url for r in recheck] == ['t1', 't2']
    _, recheck = split_acquisitions(pending, tagged, source_limit=2, recheck_limit=2, recheck_cursor='t2')
    assert [r.html_url for r in recheck] == ['t3', 't1']

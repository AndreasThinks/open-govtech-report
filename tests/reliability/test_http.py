from unittest.mock import AsyncMock
import pytest
from govtech_scraper import repos
from govtech_scraper.models import GovernmentAccount


class Response:
    def __init__(self, status, data=None, headers=None):
        self.status, self.data, self.headers = status, data, headers or {}
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        pass
    async def json(self):
        return self.data


class Session:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []
    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return next(self.responses)


async def test_404_is_recorded_not_transport_failure(tmp_db, sample_account):
    session = Session(Response(404))
    auth = AsyncMock()
    auth.get_headers = lambda token: {}
    assert await repos.fetch_all_repos(session, auth, [sample_account], tmp_db) == []
    assert tmp_db.conn.execute('SELECT status FROM account_fetches').fetchone()[0] == 'not-found'
    assert tmp_db.conn.execute('SELECT complete FROM scrape_runs').fetchone()[0] == 1


async def test_later_page_404_is_failure(tmp_db, sample_account):
    session = Session(Response(200, [], {'Link': '<https://api.github.com/users/gov-org/repos?page=2>; rel="next"'}), Response(404))
    auth = AsyncMock()
    auth.get_headers = lambda token: {}
    with pytest.raises(RuntimeError):
        await repos.fetch_all_repos(session, auth, [sample_account], tmp_db)


async def test_account_limit_is_not_full_coverage(tmp_db, monkeypatch):
    monkeypatch.setattr(repos, 'fetch_repos_for_account', AsyncMock(return_value=[]))
    await repos.fetch_all_repos(None, None, [GovernmentAccount('a', 'GB'), GovernmentAccount('b', 'GB')], tmp_db, limit=1)
    assert tmp_db.conn.execute('SELECT complete FROM scrape_runs').fetchone()[0] == 0


def _gh_repo(name, fork=False):
    return {'owner': {'login': 'gov-org'}, 'name': name, 'html_url': f'https://github.com/gov-org/{name}', 'fork': fork}


class GraphQLSession(Session):
    def __init__(self, *responses, graphql=()):
        super().__init__(*responses)
        self.graphql = iter(graphql)
        self.posts = []
    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        return next(self.graphql)


async def test_fork_parents_are_looked_up_once_then_carried_over(tmp_db, sample_account):
    """The repository list omits the fork parent, which the reuse page depends on."""
    auth = AsyncMock()
    auth.get_headers = lambda token: {}
    listing = [_gh_repo('own'), _gh_repo('copy', fork=True), _gh_repo('orphan', fork=True)]
    answer = {'data': {'r0': {'parent': {'nameWithOwner': 'other-gov/tool'}}, 'r1': {'parent': None}}}
    session = GraphQLSession(Response(200, listing), graphql=[Response(200, answer)])
    found = await repos.fetch_repos_for_account(session, auth, sample_account, tmp_db)
    assert {r.name: r.fork_source for r in found} == {'own': None, 'copy': 'other-gov/tool', 'orphan': None}
    variables = session.posts[0][1]['json']['variables']
    assert variables == {'o0': 'gov-org', 'n0': 'copy', 'o1': 'gov-org', 'n1': 'orphan'}
    tmp_db.save_repositories(found)

    # Next run: the stored parent is reused; only the unresolved fork is asked again.
    session = GraphQLSession(Response(200, listing), graphql=[Response(200, {'data': {'r0': {'parent': None}}})])
    found = await repos.fetch_repos_for_account(session, auth, sample_account, tmp_db)
    assert {r.name: r.fork_source for r in found}['copy'] == 'other-gov/tool'
    assert session.posts[0][1]['json']['variables'] == {'o0': 'gov-org', 'n0': 'orphan'}


async def test_fork_parent_lookup_failure_keeps_the_enumeration(tmp_db, sample_account):
    auth = AsyncMock()
    auth.get_headers = lambda token: {}
    session = GraphQLSession(Response(200, [_gh_repo('copy', fork=True)]), graphql=[Response(502)])
    found = await repos.fetch_repos_for_account(session, auth, sample_account, tmp_db)
    assert [(r.name, r.fork_source) for r in found] == [('copy', None)]

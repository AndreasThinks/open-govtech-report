"""Weekly "Worth a look" picks served from the social bot's ledger."""

import pytest
from fastapi.testclient import TestClient

from govtech_scraper.api.app import create_app
from govtech_scraper.api.highlights import Highlights, public_view
from govtech_scraper.api.queries import Catalogue

LEDGER = {"version": 1, "weeks": [
    {"week_of": "2026-11-29", "scrape_timestamp": "2026-11-29T10:00:00+00:00", "method": "heuristic",
     "picks": [{"id": "new:old", "kind": "new", "title": "a/old", "url": "https://www.govtechindex.cloud/repo/a/old",
                "summary": "Older pick."}], "posts": {}},
    {"week_of": "2026-12-06", "scrape_timestamp": "2026-12-06T10:00:00+00:00", "method": "llm",
     "picks": [
         {"id": "rising:x", "kind": "rising", "title": "ukaea/mcio", "country": "U.K. Central",
          "url": "https://www.govtechindex.cloud/repo/ukaea/mcio", "summary": "Monte Carlo inputs & outputs.",
          "evidence": {"stars_before": 2, "stars_now": 20}, "score": 1.5},
         {"id": "new:y", "kind": "new", "title": "b/hidden", "url": "u", "hidden": True},
     ],
     "posts": {"digest": {"text": "secret-ish", "sent": {"mastodon": "https://m/1"}}}},
]}


def test_public_view_orders_weeks_and_drops_hidden_and_posts():
    view = public_view(LEDGER)
    assert [w["week_of"] for w in view["weeks"]] == ["2026-12-06", "2026-11-29"]
    latest = view["weeks"][0]["picks"]
    assert [p["title"] for p in latest] == ["ukaea/mcio"]
    assert latest[0]["label"] == "Rising" and "score" not in latest[0]
    assert "posts" not in view["weeks"][0]


def test_cache_serves_last_good_copy_when_a_fetch_fails():
    calls = []

    def fetch(url):
        calls.append(url)
        if len(calls) > 1:
            raise OSError("down")
        return LEDGER

    h = Highlights("https://example.test/h.json", ttl=0, fetch=fetch)
    assert h.get()["available"] is True
    for _ in range(3):
        assert h.latest()["week_of"] == "2026-12-06"


def test_unavailable_when_never_fetched():
    h = Highlights("https://example.test/h.json", fetch=lambda url: (_ for _ in ()).throw(OSError("x")))
    assert h.get() == {"available": False, "weeks": []}


@pytest.fixture
def client(tmp_db):
    h = Highlights("https://example.test/h.json", fetch=lambda url: LEDGER)
    with TestClient(create_app(Catalogue(tmp_db.db_path), highlights=h)) as c:
        yield c


def test_endpoint_page_and_feed(client):
    body = client.get("/v1/highlights").json()
    assert body["available"] and body["weeks"][0]["picks"][0]["title"] == "ukaea/mcio"
    page = client.get("/highlights")
    assert page.status_code == 200 and "<title>Worth a look · Open GovTech Index</title>" in page.text
    assert 'href="/feeds/highlights.xml"' in page.text
    feed = client.get("/feeds/highlights.xml")
    assert feed.status_code == 200
    assert "<title>Rising: ukaea/mcio</title>" in feed.text
    assert "Monte Carlo inputs &amp; outputs." in feed.text
    assert "b/hidden" not in feed.text

"""Contracts for sources.yaml, the source field on submissions and the account index."""
from pathlib import Path

from govtech_scraper.sources import (
    COMMUNITY,
    INDEX_PATH,
    REGISTRY,
    SERVERS,
    build_index,
    load_sources,
    render_index,
    source_of,
    submission_source_ids,
)
from govtech_scraper.submissions import SUBMISSIONS_DIR, load_submissions, validate


def test_every_source_says_why_and_ids_are_unique():
    sources = load_sources()
    ids = [s["id"] for s in sources]
    assert len(ids) == len(set(ids))
    assert {REGISTRY, SERVERS, COMMUNITY} <= set(ids)
    for s in sources:
        assert s["kind"] in ("registry", "register", "servers", "review"), s["id"]
        assert s.get("name") and s.get("why") and s.get("inclusion"), s["id"]
        if s["kind"] == "register":
            assert str(s.get("url", "")).startswith("https://") and s.get("reviewed"), s["id"]


def test_every_maintainer_batch_names_its_source():
    rows = load_submissions(SUBMISSIONS_DIR)
    assert rows and all(r.source in submission_source_ids() for r in rows)
    by = {(r.host, r.owner.lower()): r.source for r in rows}
    assert by[("github.com", "knaw-huc")] == "nl-oss-register"
    assert by[("github.com", "swiss")] == "swiss-index"
    assert by[("github.com", "digital-go-jp")] == "maintainer-review"


def test_source_field_is_optional_and_checked():
    base = {"org": "some-org", "country": "NL", "account_type": "org",
            "description": "A public body", "evidence": ["https://overheid.nl"]}
    assert validate(base) == []
    assert validate({**base, "source": "nl-oss-register"}) == []
    assert any("source" in e for e in validate({**base, "source": "made-up"}))
    # The registry and servers are not things a submission can claim.
    assert any("source" in e for e in validate({**base, "source": REGISTRY}))


def test_account_index_matches_submissions():
    """If this fails, run: uv run govtech-scraper sources --write"""
    expected = render_index(build_index(load_submissions(SUBMISSIONS_DIR)))
    assert INDEX_PATH.read_text() == expected


def test_source_of_owners():
    servers = {"gitlab.opencode.de"}
    assert source_of("gitlab.opencode.de", "gitlab.opencode.de/anything", servers) == SERVERS
    assert source_of("github.com", "KNAW-HUC", servers) == "nl-oss-register"
    assert source_of("github.com", "alphagov", servers) == REGISTRY
    # Subgroups belong to their submitted top-level group.
    assert source_of("gitlab.com", "gitlab.com/logius/nldoc/lib", servers) == "nl-oss-register"
    assert source_of("gitlab.com", "gitlab.com/nobody-submitted-this", servers) == COMMUNITY


def test_sources_ship_with_the_package():
    text = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    assert '"sources.yaml"' in text and '"source_accounts.json"' in text

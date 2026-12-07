"""Weekly "Worth a look" picks, the highlights ledger, and the runner's no-repost guarantee."""

import json
from urllib.parse import parse_qs

import pytest

from govtech_scraper.social import picks as picks_mod
from govtech_scraper.social import posters
from govtech_scraper.social.changes import compute_changes, load_rows
from govtech_scraper.social.compose import MAX_CHARS, pick_post
from govtech_scraper.social.ledger import Ledger
from govtech_scraper.social.picks import (
    Pick,
    build_picks,
    new_body_candidates,
    reused_candidates,
    rising_candidates,
)

from .test_social import _script, base_rows, row, write


def _changes(tmp_path, before, after):
    prev = load_rows(write(tmp_path, "prev", before), current_only=False)
    cur = load_rows(write(tmp_path, "cur", after))
    return compute_changes(prev, cur)


def test_rising_prefers_young_repos_growing_fast_for_their_size(tmp_path):
    earlier = base_rows() + [
        row("ukaea", "mcio", "UK", created="2026-10-14T00:00:00Z", description="Monte Carlo IO", stars=2),
        row("nasa", "giant", "US", created="2026-01-01T00:00:00Z", description="Big tool", stars=5000),
        row("nsa", "ghidra", "US", created="2019-03-01T00:00:00Z", description="Old tool", stars=100),
        row("mnfst", "awesome-free-apis", "FR", created="2026-03-01T00:00:00Z",
            description="List of free APIs", stars=10),
    ]
    now = base_rows() + [
        row("ukaea", "mcio", "UK", created="2026-10-14T00:00:00Z", description="Monte Carlo IO", stars=20),
        row("nasa", "giant", "US", created="2026-01-01T00:00:00Z", description="Big tool", stars=5100),
        row("nsa", "ghidra", "US", created="2019-03-01T00:00:00Z", description="Old tool", stars=3000),
        row("mnfst", "awesome-free-apis", "FR", created="2026-03-01T00:00:00Z",
            description="List of free APIs", stars=2000),
    ]
    ch = _changes(tmp_path, now, now)
    found = rising_candidates(ch, load_rows(write(tmp_path, "early", earlier)), since="2026-11-08")
    names = [p.title for p in found]
    assert names[0] == "ukaea/mcio"  # +18 from 2 beats +100 from 5,000
    assert "nsa/ghidra" not in names  # too old to be "rising"
    assert "mnfst/awesome-free-apis" not in names  # a list of links is not government work
    assert found[0].evidence == {"stars_before": 2, "stars_now": 20, "since": "2026-11-08"}
    assert rising_candidates(ch, load_rows(write(tmp_path, "e2", earlier)),
                             exclude={found[0].key})[0].title != "ukaea/mcio"


def test_reused_needs_a_different_government_account(tmp_path):
    parent = row("navikt", "aksel", "Norway", description="Design system")
    own = {**row("gitlab.opencode.de/bmi/sub", "x", "Germany", host="gitlab.opencode.de", fork=1),
           "fork_source": "https://gitlab.opencode.de/bmi/core/x"}
    core = row("gitlab.opencode.de/bmi/core", "x", "Germany", host="gitlab.opencode.de",
               description="Core")
    abroad = {**row("digdir", "aksel", "Norway", fork=1), "fork_source": "navikt/aksel"}
    sweden = {**row("skatteverket", "aksel", "Sweden", fork=1), "fork_source": "NAVIKT/aksel"}
    before = base_rows() + [parent, core]
    ch = _changes(tmp_path, before, before + [own, abroad, sweden])
    found = reused_candidates(ch)
    assert [p.title for p in found] == ["navikt/aksel"]  # a subgroup forking its own group is not reuse
    assert {b["account"] for b in found[0].evidence["reused_by"]} == {"digdir", "skatteverket"}


def test_new_bodies_need_a_few_original_repos(tmp_path):
    new = [row("NewDept", f"r{i}", "Atlantis", description=f"Service {i}") for i in range(3)]
    new += [row("Tiny", "one", "Atlantis")]
    ch = _changes(tmp_path, base_rows(), base_rows() + new)
    found = new_body_candidates(ch)
    assert [p.key for p in found] == ["NewDept"]
    assert found[0].kind == "new_body" and "3 public repos" in found[0].summary


def test_heuristic_picks_respect_quota_and_order(tmp_path):
    new = [row(f"dept{i}", f"idea-{i}", description=f"Unusual zebra{i} quantum{i} ballot{i} tool")
           for i in range(6)]
    ch = _changes(tmp_path, base_rows(), base_rows() + new)
    picks, method = build_picks(ch, use_llm=False)
    assert method == "heuristic"
    assert [p.kind for p in picks] == ["new"] * 3


def test_judge_keeps_quota_and_writes_reasons(tmp_path, monkeypatch):
    new = [row(f"dept{i}", f"idea-{i}", description=f"Unusual zebra{i} quantum{i} ballot{i} tool")
           for i in range(4)]
    ch = _changes(tmp_path, base_rows(), base_rows() + new)
    reply = {"choices": [{"message": {"content": json.dumps({"picks": [
        {"id": 0, "summary": "Checks ballots."}, {"id": 1, "summary": "Second."},
        {"id": 2, "summary": "Over quota."}, {"id": 99, "summary": "Bad id."}]})}}]}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(reply).encode()

    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setattr(picks_mod.urllib.request, "urlopen", lambda *a, **k: Response())
    picks, method = build_picks(ch, quota={"new": 2})
    assert method == "llm"
    assert [p.summary for p in picks] == ["Checks ballots.", "Second."]


def test_pick_posts_fit_and_say_why():
    rising = Pick(kind="rising", key="https://github.com/ukaea/mcio", title="ukaea/mcio",
                  country="U.K. Central", description="d", url="https://x/repo/ukaea/mcio",
                  source_url="https://github.com/ukaea/mcio", stars=20,
                  evidence={"stars_before": 2, "stars_now": 20, "since": "2026-11-15"},
                  summary="Reads Monte Carlo inputs. " * 20)
    reused = Pick(kind="reused", key="u", title="navikt/aksel", country="Norway", description="d",
                  url="https://x/repo/navikt/aksel", source_url="u",
                  evidence={"reused_by": [{"account": "digdir", "country": "Sweden"}]}, summary="A design system.")
    a, b = pick_post(rising), pick_post(reused)
    assert len(a.text) <= MAX_CHARS and "Catching on" in a.text and a.text.endswith("https://x/repo/ukaea/mcio")
    assert "… 2 → 20 stars since 15 Nov." in a.text  # the evidence survives a long summary
    assert "Just forked by 1 other government account in Sweden." in b.text
    assert a.key == "pick:rising:https://github.com/ukaea/mcio"


def test_ledger_keeps_hidden_flags_and_recent_features(tmp_path):
    ledger = Ledger()
    pick = Pick(kind="rising", key="https://github.com/a/b", title="a/b", country="C",
                description="", url="u", source_url="s")
    week = ledger.add_week("2026-11-29T10:00:00+00:00", [pick], "llm")
    week["picks"][0]["hidden"] = True
    week = ledger.add_week("2026-11-29T10:00:00+00:00", [pick], "llm")  # rebuilt
    assert week["picks"][0]["hidden"] is True
    assert Ledger.picks(week) == []
    assert ledger.recently_featured("2026-12-06T10:00:00+00:00") == {"https://github.com/a/b"}
    assert ledger.recently_featured("2027-03-01T10:00:00+00:00") == set()
    path = tmp_path / "h.json"
    ledger.save(path)
    assert Ledger.load(path).week("2026-11-29T10:00:00+00:00")["method"] == "llm"


def test_second_live_run_posts_nothing(monkeypatch, tmp_path):
    sent = []
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("MASTODON_INSTANCE_URL", "https://m")
    monkeypatch.setenv("MASTODON_ACCESS_TOKEN", "t")
    monkeypatch.setattr(posters, "_request",
                        lambda url, **k: sent.append(parse_qs(k["data"].decode())["status"][0]) or {"url": f"https://m/{len(sent)}"})
    prev = write(tmp_path, "prev", base_rows())
    cur = write(tmp_path, "cur", base_rows() + [
        row("bcgov", "quantum-ballot-verifier",
            description="Verifies quantum ballot receipts with zero-knowledge proofs")])
    ledger = tmp_path / "highlights.json"
    args = ["--previous", str(prev), "--current", str(cur), "--out", str(tmp_path / "o.json"),
            "--ledger", str(ledger), "--live", "--pause", "0"]
    assert _script().main(args) == 0
    first = len(sent)
    assert first >= 2  # digest and the pick
    data = json.loads(ledger.read_text())
    week = data["weeks"][0]
    assert {p["kind"] for p in week["picks"]} == {"new"}
    assert set(week["posts"]) == {"digest", f"pick:new:{week['picks'][0]['key']}"}

    assert _script().main(args) == 0
    assert len(sent) == first  # nothing reposted

    # A pick hidden by hand is not posted, even on a fresh week entry's re-run.
    data["weeks"][0]["posts"] = {}
    data["weeks"][0]["picks"][0]["hidden"] = True
    ledger.write_text(json.dumps(data))
    assert _script().main(args) == 0
    assert len(sent) == first + 1  # only the digest again
    assert "Verifies quantum" not in sent[-1]


@pytest.mark.parametrize("fails", [True, False])
def test_failed_network_is_retried_next_run(monkeypatch, tmp_path, fails):
    entry = {"posts": {}}
    Ledger.record(entry, "digest", "digest", "t", {"mastodon": "https://m/1",
                                                   "bluesky": "FAILED: boom" if fails else "at://x"})
    assert Ledger.sent_to(entry, "digest") == ({"mastodon"} if fails else {"mastodon", "bluesky"})


def test_earlier_pick_that_catches_on_becomes_a_followup(tmp_path):
    earlier = base_rows() + [row("ukaea", "mcio", "UK", created="2026-10-14T00:00:00Z",
                                 description="Monte Carlo IO", stars=2)]
    now = base_rows() + [row("ukaea", "mcio", "UK", created="2026-10-14T00:00:00Z",
                             description="Monte Carlo IO", stars=20)]
    ch = _changes(tmp_path, now, now)
    url = "https://github.com/ukaea/mcio"
    featured = {url: {"week_of": "2026-10-18", "kind": "new", "summary": "Reads Monte Carlo inputs."}}
    picks, _ = build_picks(ch, load_rows(write(tmp_path, "early", earlier)),
                           earlier_as_of="2026-11-08", featured=featured, use_llm=False)
    assert [p.kind for p in picks] == ["followup"]  # not a fresh "rising" pick
    f = picks[0]
    assert f.summary == "Reads Monte Carlo inputs."
    assert f.evidence["featured_on"] == "2026-10-18" and f.evidence["now"] == "rising"
    text = pick_post(f).text
    assert "Update: mcio" in text and "featured it as a new project on 18 Oct" in text
    assert "2 → 20 stars since 8 Nov" in text and len(text) <= MAX_CHARS


def test_ledger_featured_skips_hidden_bodies_and_followups():
    ledger = Ledger()
    mk = lambda kind, key: Pick(kind=kind, key=key, title=key, country="C", description="",
                                url="u", source_url="s", summary=f"{kind} {key}")
    ledger.add_week("2026-11-01T10:00:00+00:00", [mk("new", "a"), mk("new_body", "b")], "llm")
    w = ledger.add_week("2026-11-22T10:00:00+00:00", [mk("rising", "a"), mk("followup", "c"),
                                                      mk("new", "d")], "llm")
    w["picks"][2]["hidden"] = True
    got = ledger.featured("2026-12-06T10:00:00+00:00")
    assert got == {"a": {"week_of": "2026-11-22", "kind": "rising", "summary": "rising a"}}


def test_drip_order_alternates_kinds():
    mk = lambda kind, i: Pick(kind=kind, key=f"{kind}{i}", title=f"o/{kind}{i}", country="C",
                              description="", url="u", source_url="s")
    picks = [mk("new", 0), mk("new", 1), mk("new", 2), mk("rising", 0), mk("reused", 0),
             mk("new_body", 0)]
    from govtech_scraper.social.compose import drip_order
    assert [p.key for p in drip_order(picks)] == ["new0", "rising0", "reused0", "new1", "new2"]


def test_weekly_then_daily_posts_spread_the_picks(monkeypatch, tmp_path):
    sent = []
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("MASTODON_INSTANCE_URL", "https://m")
    monkeypatch.setenv("MASTODON_ACCESS_TOKEN", "t")
    monkeypatch.setattr(posters, "_request",
                        lambda url, **k: sent.append(parse_qs(k["data"].decode())["status"][0])
                        or {"url": f"https://m/{len(sent)}"})
    new = [row(f"dept{i}", f"idea-{i}", description=f"Unusual zebra{i} quantum{i} ballot{i} tool")
           for i in range(3)]
    prev, cur = write(tmp_path, "prev", base_rows()), write(tmp_path, "cur", base_rows() + new)
    ledger, out = str(tmp_path / "h.json"), str(tmp_path / "o.json")
    common = ["--ledger", ledger, "--out", out, "--live", "--pause", "0"]
    assert _script().main(["--previous", str(prev), "--current", str(cur), "--picks-later"]
                          + common) == 0
    assert len(sent) == 1 and sent[0].startswith("📦")  # Monday: the digest only

    def day(iso):
        before = len(sent)
        assert _script().main(["--drip", "--now", iso] + common) == 0
        return len(sent) - before

    # Scraped Sun 6 Dec. Wed 9th: 3 picks over 5 days -> 1; Sat: 2 left over 2 days -> 1; Sun: 1.
    assert day("2026-12-09T12:00:00+00:00") == 1
    assert day("2026-12-09T15:00:00+00:00") == 0  # a second run the same day takes nothing more
    assert day("2026-12-12T12:00:00+00:00") == 1
    assert day("2026-12-13T12:00:00+00:00") == 1
    assert day("2026-12-14T12:00:00+00:00") == 0  # nothing left (and Monday belongs to weekly)
    assert sum(s.startswith("✨") for s in sent) == 3
    assert len(set(sent)) == len(sent)  # never twice
    assert day("2026-12-20T12:00:00+00:00") == 0  # a stale week posts nothing
    assert "skipped" in json.loads((tmp_path / "o.json").read_text())


def test_auto_runs_weekly_until_the_scrape_has_picks_then_drips(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("SOCIAL_POSTING_ENABLED", raising=False)
    script = _script()
    monkeypatch.setattr(script, "latest_scrape_timestamp", lambda: "2026-12-06T09:52:00+00:00")
    prev, cur = write(tmp_path, "prev", base_rows()), write(tmp_path, "cur", base_rows() + [
        row("bcgov", "quantum-ballot-verifier",
            description="Verifies quantum ballot receipts with zero-knowledge proofs")])
    ledger, out = tmp_path / "h.json", tmp_path / "o.json"
    args = ["--auto", "--previous", str(prev), "--current", str(cur), "--ledger", str(ledger),
            "--out", str(out), "--now", "2026-12-08T12:00:00+00:00", "--max-age-days", "9999"]
    assert script.main(args) == 0
    kinds = [p["kind"] for p in json.loads(out.read_text())["posts"]]
    assert kinds == ["digest"]  # weekly: news only, picks saved for later
    assert json.loads(ledger.read_text())["weeks"][0]["picks"]
    assert script.main(args) == 0
    kinds = [p["kind"] for p in json.loads(out.read_text())["posts"]]
    assert kinds == ["pick"]  # the scrape has picks now, so the next run drips


def test_missing_ledger_means_no_picks_yet(monkeypatch):
    import urllib.error

    from govtech_scraper.api import highlights

    def missing(*a, **k):
        raise urllib.error.HTTPError("u", 404, "Not Found", {}, None)

    monkeypatch.setattr(highlights.urllib.request, "urlopen", missing)
    assert highlights.Highlights("https://x/h.json").get() == {"available": True, "weeks": []}

"""Social bot: diffing snapshots, picking novel projects, composing and posting."""

import importlib.util
import io
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from govtech_scraper.social import changes as changes_mod
from govtech_scraper.social import novelty, posters
from govtech_scraper.social.changes import compute_changes, load_rows
from govtech_scraper.social.compose import MAX_CHARS, Post, compose_posts, digest
from govtech_scraper.social.picks import build_picks
from govtech_scraper.social.posters import BlueskyPoster, MastodonPoster, bluesky_facets

SCRAPED = "2026-12-06T11:00:00+00:00"


def row(owner, name, country="Canada", *, host="github.com", fork=0, current=1,
        description="A tool", created="2026-12-01T00:00:00Z", pushed="2026-12-04T00:00:00Z",
        stars=0, size_kb=10):
    path = owner if host == "github.com" else owner.split("/", 1)[-1]
    return {
        "html_url": f"https://{host}/{path}/{name}",
        "owner": owner, "name": name, "country": country, "description": description,
        "language": "Python", "stars": stars, "forks": 0, "watchers": 0, "open_issues": 0,
        "size_kb": size_kb, "license": None, "topics": "[]", "default_branch": "main",
        "fork": fork, "archived": 0, "created_at": created, "updated_at": pushed,
        "pushed_at": pushed, "commit_count": None, "fork_source": None,
        "last_scraped": SCRAPED, "current": current,
    }


def write(tmp_path, name, rows):
    path = tmp_path / f"{name}.parquet"
    pq.write_table(pa.Table.from_pylist(rows), path)
    return path


def base_rows():
    return [row("bcgov", f"old-{i}", created="2020-01-01T00:00:00Z",
                description=f"Common words permit service number {i}") for i in range(40)]


def test_changes_find_new_repos_accounts_and_places(tmp_path):
    before = base_rows() + [
        row("gitlab.opencode.de/bmi/opendesk", "old", "Germany", host="gitlab.opencode.de"),
        row("bcgov", "flagged-gone", current=0),
    ]
    after = before[:-1] + [
        row("bcgov", "flagged-gone"),  # reappearing repo is not new
        row("bcgov", "brand-new"),
        row("gitlab.opencode.de/bmi/other-subgroup", "x", "Germany", host="gitlab.opencode.de"),
        row("IrishMarineInstitute", "a", "Ireland"),
        row("IrishMarineInstitute", "b", "Ireland", fork=1),
        row("gitlab.inria.fr/x-deletion_scheduled-1", "y", "France", host="gitlab.inria.fr"),
    ]
    prev = load_rows(write(tmp_path, "prev", before), current_only=False)
    cur = load_rows(write(tmp_path, "cur", after))
    ch = compute_changes(prev, cur)

    assert {r.name for r in ch.new_repos} == {"brand-new", "x", "a", "b", "y"}
    # A new subgroup of a known forge group is not a new body; deletion-queued groups are skipped.
    assert [a.account for a in ch.new_accounts] == ["IrishMarineInstitute"]
    assert len(ch.new_accounts[0].originals) == 1
    assert list(ch.new_countries) == ["Ireland"]
    assert ch.suspicious is None


def test_suspicious_when_previous_is_empty_or_rekeyed():
    cur = [changes_mod.Repo(html_url=f"u{i}", owner="o", name=str(i), country="C")
           for i in range(10)]
    assert compute_changes([], cur).suspicious
    assert compute_changes(cur[:2], cur).suspicious
    assert compute_changes(cur[:9], cur).suspicious is None


def test_posts_fit_and_cover_each_kind(tmp_path):
    prev = load_rows(write(tmp_path, "prev", base_rows()), current_only=False)
    new = [row("NewDept", f"repo-{i}", "Atlantis", description="x" * 400) for i in range(5)]
    new += [row(f"Body{i}", f"r{j}", "Canada") for i in range(6) for j in range(3)]
    new += [row("bcgov", "quantum-ballot-verifier",
                description="Verifies quantum ballot receipts with zero-knowledge proofs")]
    cur = load_rows(write(tmp_path, "cur", base_rows() + new))
    ch = compute_changes(prev, cur)
    picks, method = build_picks(ch, quota={"new": 2}, use_llm=False)
    assert method == "heuristic"
    posts = compose_posts(ch, picks, max_accounts=3)

    kinds = [p.kind for p in posts]
    assert kinds[0] == "digest"
    assert kinds.count("new_country") == 1
    assert kinds.count("new_account") == 3
    assert kinds.count("new_accounts_rollup") == 1
    assert "pick" in kinds
    assert len({p.key for p in posts}) == len(posts)  # every post has its own key
    assert all(len(p.text) <= MAX_CHARS for p in posts)
    assert any("quantum-ballot-verifier" in p.text for p in posts if p.kind == "pick")
    # Boilerplate and old repos never become spotlights.
    assert all("old-" not in p.text for p in posts if p.kind == "pick")


def test_no_digest_without_new_originals(tmp_path):
    rows = base_rows()
    ch = compute_changes(load_rows(write(tmp_path, "a", rows)),
                         load_rows(write(tmp_path, "b", rows)))
    assert digest(ch) is None
    assert compose_posts(ch, []) == []


def test_post_rejects_overlong_text():
    with pytest.raises(ValueError):
        Post("digest", "x" * (MAX_CHARS + 1))


def test_shortlist_skips_boilerplate_and_old(tmp_path):
    prev = load_rows(write(tmp_path, "prev", base_rows()), current_only=False)
    cur = load_rows(write(tmp_path, "cur", base_rows() + [
        row("a", "terraform-modules", description="Reusable modules for cloud landing zones here"),
        row("b", "ancient", created="2019-01-01T00:00:00Z",
            description="Something genuinely unusual about lighthouses and buoys"),
        row("c", "buoy-twin", description="Digital twin of navigation buoys for coastal safety"),
    ]))
    names = [s.repo.name for s in novelty.shortlist(compute_changes(prev, cur))]
    assert names == ["buoy-twin"]


def test_llm_judge_parses_picks_and_ignores_bad_ids(monkeypatch, tmp_path):
    prev = load_rows(write(tmp_path, "prev", base_rows()), current_only=False)
    cur = load_rows(write(tmp_path, "cur", base_rows() + [
        row("c", "buoy-twin", description="Digital twin of navigation buoys for coastal safety"),
        row("d", "kelp-map", description="Satellite mapping of kelp forests for marine planning"),
    ]))
    ch = compute_changes(prev, cur)
    picks = [{"id": 1, "summary": "Maps kelp."}, {"id": 99, "summary": "x"}]
    content = json.dumps({"picks": picks})
    reply = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
    captured = {}

    def fake_urlopen(request, timeout):
        captured["body"] = json.loads(request.data)
        return io.BytesIO(reply)

    monkeypatch.setattr(novelty.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    picks = novelty.pick_spotlights(ch, 3)
    assert [p.summary for p in picks] == ["Maps kelp."]
    assert captured["body"]["model"] == novelty.DEFAULT_MODEL


def test_llm_failure_falls_back_to_heuristic(monkeypatch, tmp_path):
    prev = load_rows(write(tmp_path, "prev", base_rows()), current_only=False)
    cur = load_rows(write(tmp_path, "cur", base_rows() + [
        row("c", "buoy-twin", description="Digital twin of navigation buoys for coastal safety")]))

    def boom(*a, **k):
        raise OSError("down")

    monkeypatch.setattr(novelty.urllib.request, "urlopen", boom)
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    picks = novelty.pick_spotlights(compute_changes(prev, cur), 3)
    assert [p.repo.name for p in picks] == ["buoy-twin"]


def test_bluesky_facets_use_utf8_byte_offsets():
    text = "🏛️ Né: x\nhttps://example.org/a.\n#GovTech"
    facets = bluesky_facets(text)
    raw = text.encode()
    link, tag = facets
    assert raw[link["index"]["byteStart"]:link["index"]["byteEnd"]] == b"https://example.org/a"
    assert raw[tag["index"]["byteStart"]:tag["index"]["byteEnd"]] == b"#GovTech"
    assert tag["features"][0]["tag"] == "GovTech"


def test_posters_send_expected_requests(monkeypatch):
    calls = []

    def fake_request(url, *, data=None, headers=None, timeout=30):
        calls.append((url, data, headers))
        if url.endswith("createSession"):
            return {"did": "did:plc:abc", "accessJwt": "jwt"}
        if url.endswith("createRecord"):
            return {"uri": "at://did:plc:abc/app.bsky.feed.post/3kxyz"}
        return {"url": "https://mastodon.social/@bot/1"}

    monkeypatch.setattr(posters, "_request", fake_request)
    assert MastodonPoster("https://mastodon.social/", "tok").post("hi #GovTech") == \
        "https://mastodon.social/@bot/1"
    url, data, headers = calls[-1]
    assert url == "https://mastodon.social/api/v1/statuses"
    assert headers["Authorization"] == "Bearer tok" and "Idempotency-Key" in headers
    assert b"status=hi+%23GovTech" in data

    sky = BlueskyPoster("@govtech.bsky.social", "app-pass")
    assert sky.post("see https://x.org") == "https://bsky.app/profile/govtech.bsky.social/post/3kxyz"
    sky.post("again")
    assert sum(u.endswith("createSession") for u, _, _ in calls) == 1  # session reused
    record = json.loads(calls[2][1])["record"]
    assert record["facets"][0]["features"][0]["uri"] == "https://x.org"


def test_posters_from_env_needs_both_values():
    assert posters.posters_from_env({"MASTODON_ACCESS_TOKEN": "t"}) == []
    found = posters.posters_from_env({
        "MASTODON_INSTANCE_URL": "https://m", "MASTODON_ACCESS_TOKEN": "t",
        "BLUESKY_HANDLE": "h", "BLUESKY_APP_PASSWORD": "p"})
    assert [p.name for p in found] == ["mastodon", "bluesky"]


def _script():
    path = Path(__file__).resolve().parents[2] / "scripts" / "social_post.py"
    spec = importlib.util.spec_from_file_location("social_post", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_script_is_dry_run_by_default(monkeypatch, tmp_path):
    for key in ("SOCIAL_POSTING_ENABLED", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MASTODON_INSTANCE_URL", "https://m")
    monkeypatch.setenv("MASTODON_ACCESS_TOKEN", "t")
    monkeypatch.setattr(posters, "_request", lambda *a, **k: pytest.fail("network used"))
    prev = write(tmp_path, "prev", base_rows())
    cur = write(tmp_path, "cur", base_rows() + [row("bcgov", "brand-new")])
    out = tmp_path / "posts.json"
    assert _script().main(["--previous", str(prev), "--current", str(cur), "--out", str(out),
                           "--ledger", str(tmp_path / "highlights.json")]) == 0
    record = json.loads(out.read_text())
    assert record["dry_run"] is True
    assert record["posts"][0]["kind"] == "digest"


def test_script_skips_suspicious_diff(tmp_path):
    prev = write(tmp_path, "prev", base_rows()[:2])
    cur = write(tmp_path, "cur", base_rows())
    out = tmp_path / "posts.json"
    assert _script().main(["--previous", str(prev), "--current", str(cur), "--out", str(out),
                           "--live", "--ledger", str(tmp_path / "highlights.json")]) == 0
    assert "skipped" in json.loads(out.read_text())


def test_script_skips_stale_scrape(tmp_path):
    prev = write(tmp_path, "prev", base_rows())
    cur = write(tmp_path, "cur", base_rows() + [row("bcgov", "brand-new")])  # scraped 2026-12-06
    out = tmp_path / "posts.json"
    args = ["--previous", str(prev), "--current", str(cur), "--out", str(out),
            "--ledger", str(tmp_path / "highlights.json")]
    assert _script().main(args + ["--max-age-days", "0"]) == 0
    assert "older than" in json.loads(out.read_text())["skipped"]


@pytest.mark.parametrize("payload, expected", [
    ({"choices": [{"message": {"content": "```json\n{\"picks\": [{\"id\": 0}]}\n```"}}]},
     [{"id": 0}]),
    ({"choices": [{"message": {"content": [{"type": "text", "text": "{\"picks\": []}"}]}}]},
     []),
    ({"choices": [{"message": {"content": "{\"picks\": [1, {\"id\": 2}]}"}}]},
     [1, {"id": 2}]),
])
def test_parse_picks_handles_wrapped_replies(payload, expected):
    assert novelty._parse_picks(payload) == expected


@pytest.mark.parametrize("payload", [
    {"choices": [{"message": {"content": None}, "finish_reason": "length"}]},
    {"error": {"message": "nope"}},
    {"choices": [{"message": {"content": "no json here"}}]},
])
def test_parse_picks_raises_on_unusable_replies(payload):
    with pytest.raises((ValueError, RuntimeError)):
        novelty._parse_picks(payload)

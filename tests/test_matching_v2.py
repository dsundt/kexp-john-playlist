"""Matching v2: folding, parsing, scoring tiers, vetoes, layered search."""
import itertools

import pytest

from kexp import matching
from kexp.matching import (
    ARTIST_TIER_SCORE, DURATION_AGREE_BONUS, HIGH, REVIEW, TITLE_TIER_SCORE,
    decide, fold, fold_key, fold_nospace, parse_play, pick, score_candidate,
    search_best, search_match, title_core, title_loose,
)

_n = itertools.count()


def tr(name, artists, *, album=None, release=None, isrc=None, dur=None, pop=0, id=None):
    d = {"id": id or f"id{next(_n)}", "uri": "spotify:track:x", "name": name,
         "artists": [{"name": a} for a in artists], "popularity": pop}
    if album is not None or release is not None:
        d["album"] = {"name": album or "", "release_date": release or ""}
    if isrc:
        d["external_ids"] = {"isrc": isrc}
    if dur is not None:
        d["duration_ms"] = dur
    return d


def run(artist, song, cands, aliases=None, mb=None):
    info = dict(mb or {})
    if aliases:
        info["aliases"] = aliases
    return pick(cands, parse_play(artist, song), mb=info or None)


# ---------------------------------------------------------------- folding / parsing
def test_fold_basics():
    assert fold("Sinéad O’Connor") == "sinead oconnor"
    assert fold("Can’t Hold Us") == "cant hold us"
    assert fold("Harold & Joe") == fold("Harold and Joe") == "harold and joe"
    assert fold("Florence + The Machine") == "florence and the machine"
    assert fold("Del‐Tones") == fold("Del-Tones") == "del tones"
    assert fold("⁠The Ghost") == "the ghost"
    assert fold("坂本龍一") == "坂本龍一"
    assert fold(None) == ""


def test_fold_nospace_and_key():
    assert fold_nospace("Soul Craft") == fold_nospace("Soulcraft")
    assert fold_key("Sinéad O’Connor", "Mind Games") == "sinead oconnor|mind games"


def test_parse_roles():
    p = parse_play("Hot Chip feat. Beth Ditto", "X")
    assert [(n, r) for n, r, _, _ in p.parts] == [("Hot Chip", "primary"), ("Beth Ditto", "featured")]
    p = parse_play("Daniel Avery w/ Julie Dawson", "X")
    assert [r for _, r, _, _ in p.parts] == ["primary", "co"]
    p = parse_play("A with B", "X")
    assert p.parts[1][1] == "co"
    p = parse_play("A ft. B & C", "X")
    assert [r for _, r, _, _ in p.parts] == ["primary", "featured", "featured"]
    p = parse_play("A x B, C / D vs. E", "X")
    assert [r for _, r, _, _ in p.parts] == ["primary", "co", "co", "co", "co"]
    p = parse_play("Harry “Haywire Mac” McClintock", "X")
    assert p.cleaned_artist == "Harry McClintock"
    assert parse_play("Bad Brains (left side)", "X").cleaned_artist == "Bad Brains"


def test_parse_title_featured_parts_and_core():
    p = parse_play("Gorillaz", "The Happy Dictator (feat. Sparks)")
    assert ("Sparks", "featured") in [(n, r) for n, r, _, _ in p.parts]
    assert p.title_core == "the happy dictator"
    p = parse_play("YYY", "Spitting feat. Perfume Genius")
    assert p.title_core == "spitting"


def test_title_core_and_loose():
    assert title_core("Mind Games - 2009 Remaster") == "mind games"
    assert title_core("Song (2020 Digital Remaster)") == "song"
    assert title_core("Song - Remastered Version") == "song"
    assert title_core("Song [Feat. X] - Radio Edit") == "song"
    assert title_core("Song (Sometimes)") == "song sometimes"
    assert title_loose("Song (Sometimes)") == "song"
    assert title_core("Song - TRY Remix") == "song try remix"


def test_flags():
    assert parse_play("A", "Song - Radio Edit").flags == ()
    assert parse_play("A", "Song - Live on KEXP").flags == ("live",)


# ---------------------------------------------------------------- positives
POSITIVES = [
    ("Hot Chip feat. Beth Ditto", "Me In Your Head",
     tr("Me In Your Head", ["Hot Chip", "Beth Ditto"]), None),
    ("Joan Jett and the Blackhearts", "Love Is Pain",
     tr("Love Is Pain", ["Joan Jett & the Blackhearts"]), None),
    ("The Cure", "Harold and Joe", tr("Harold & Joe", ["The Cure"]), None),
    ("The Colour Field", "Thinking of You", tr("Thinking of You", ["The Colourfield"]), None),
    ("Sinéad O’Connor", "Mind Games",
     tr("Mind Games - 2009 Remaster", ["Sinéad O'Connor"]), None),
    ("Dick Dale and His Del‐Tones", "Misirlou",
     tr("Misirlou", ["Dick Dale & His Del-Tones"]), None),
    ("Ezra Collective", "El Corazon", tr("El Corazón", ["Ezra Collective"]), None),
    ("Daniel Avery w/ Julie Dawson", "⁠The Ghost of Her Smile",
     tr("The Ghost of Her Smile", ["Daniel Avery", "Julie Dawson"]), None),
    ("Harry “Haywire Mac” McClintock", "Big Rock Candy Mountain",
     tr("The Big Rock Candy Mountain", ["Harry McClintock"]), None),
    ("Gorillaz feat. Sparks", "The Happy Dictator",
     tr("The Happy Dictator (feat. Sparks)", ["Gorillaz"]), None),
    ("Sampa the Great feat. Mwanjé", "Can’t Hold Us",
     tr("Can't Hold Us [Feat. Mwanjé]", ["Sampa the Great"]), None),
    ("Florence + the Machine feat. The xx", "Dog Days Are Over",
     tr("Dog Days Are Over", ["Florence + The Machine"]), None),
    ("Bad Brains", "Soulcraft", tr("Soul Craft", ["Bad Brains"]), None),
    ("坂本龍一", "Anger", tr("Anger", ["Ryuichi Sakamoto"]), ["Ryuichi Sakamoto"]),
    ("John Cougar Mellencamp", "Jack & Diane", tr("Jack & Diane", ["John Mellencamp"]),
     ["John Mellencamp"]),
]


@pytest.mark.parametrize("artist,song,cand,aliases", POSITIVES)
def test_positive_high(artist, song, cand, aliases):
    decoy = tr("Unrelated", ["Someone Else"])
    r = run(artist, song, [decoy, cand], aliases)
    assert r["confidence"] == "high", r
    assert r["track"] is cand
    assert r["score"] >= HIGH


def test_alias_required_for_non_latin():
    r = run("坂本龍一", "Anger", [tr("Anger", ["Ryuichi Sakamoto"])])
    assert r["confidence"] == "none"


def test_fuzzy_spelling_variants_high():
    r = run("A", "Gray Colour", [tr("Gray Color", ["A"])])
    assert r["confidence"] == "high" and r["reason"] == "fuzzy_title"
    r = run("A", "Rock N Roll", [tr("Rock and Roll", ["A"])])
    assert r["confidence"] == "high" and r["reason"] == "fuzzy_title"
    r = run("A", "Lovin You", [tr("Loving You", ["A"])])
    assert r["confidence"] == "high"


def test_reason_codes_high():
    assert run("A", "S", [tr("S", ["A"])])["reason"] == "exact_title"
    assert run("A", "S", [tr("S - Remastered", ["A"])])["reason"] == "decorated_title"


# ---------------------------------------------------------------- negatives
def test_remix_vetoed_both_directions():
    r = run("Yeah Yeah Yeahs feat. Perfume Genius", "Spitting Off The Edge Of The World",
            [tr("Spitting Off the Edge of the World - TRY Remix", ["Yeah Yeah Yeahs"])])
    assert r["confidence"] == "none"
    r = run("Yeah Yeah Yeahs", "Spitting Off The Edge Of The World feat. Perfume Genius",
            [tr("Spitting Off the Edge of the World - TRY Remix", ["Yeah Yeah Yeahs"])])
    assert r["confidence"] == "none"
    r = run("Matt & Kim feat. De La Soul", "Daylight",
            [tr("Daylight (feat. De La Soul) - Troublemaker Remix", ["Matt and Kim"])])
    assert r["confidence"] == "none"
    # reverse: play is a remix, candidate is the plain song
    r = run("A", "Song (Midnight Remix)", [tr("Song", ["A"])])
    assert r["confidence"] == "none"
    sc = score_candidate(tr("Song", ["A"]), parse_play("A", "Song (Midnight Remix)"))
    assert sc["veto"] == "version_mismatch"


def test_standard_decorations_do_not_veto():
    for t in ("Song - Radio Edit", "Song - Album Version", "Song - Remastered Version",
              "Song (2012 Remaster)", "Song [Explicit]"):
        assert run("A", "Song", [tr(t, ["A"])])["confidence"] == "high", t


@pytest.mark.parametrize("t", ["Song - Midnight Version", "Song (12\" Mix)",
                               "Song - Live From Spotify NYC", "Song - Live - Rattle & Hum Version",
                               "Song - Shadow Album Version"])
def test_nonstandard_version_words_veto(t):
    assert run("A", "Song", [tr(t, ["A"])])["confidence"] == "none"


def test_kexp_live_vs_studio_vetoed():
    r = run("A", "Song - Live on KEXP", [tr("Song", ["A"])])
    assert r["confidence"] == "none"
    assert score_candidate(tr("Song", ["A"]), parse_play("A", "Song - Live on KEXP"))["veto"] \
        == "version_mismatch"


def test_plural_is_a_different_word():
    assert run("Chromatics", "Shadows", [tr("Shadow", ["Chromatics"])])["confidence"] == "none"
    assert run("A", "If It's a Monday Morning", [tr("If it's Monday Morning", ["A"])])["confidence"] == "none"


def test_medley_and_other_title_mismatches():
    r = run("George Michael", "Waiting for That Day / You Can’t Always Get What You Want",
            [tr("Waiting for That Day - Remastered", ["George Michael"])])
    assert r["confidence"] == "none"
    assert run("A", "War", [tr("Drink Before the War", ["A"])])["confidence"] == "none"
    r = run("Glen Hansard", "The Parting Glass",
            [tr("A Parting Glass - Live From Spotify NYC", ["Glen Hansard"])])
    assert r["confidence"] == "none"


def test_unclassified_decoration_is_review_at_most():
    r = run("De La Soul feat. Jay Pharoah & Gareth Donkin", "Just How It Is",
            [tr("Just How It Is (Sometimes)", ["De La Soul"])])
    assert r["confidence"] == "review" and r["reason"] == "unclassified_decoration"


def test_missing_co_artist():
    beck = tr("Let's Get Lost", ["Beck"])
    both = tr("Let's Get Lost", ["Beck", "Bat For Lashes"])
    r = run("Beck and Bat for Lashes", "Let's Get Lost", [beck])
    assert r["confidence"] == "review" and r["reason"] == "missing_co_artist"
    assert r["detail"] == "only Beck credited; query also names Bat for Lashes"
    r = run("Beck and Bat for Lashes", "Let's Get Lost", [beck, both])
    assert r["confidence"] == "high" and r["track"] is both
    r = run("Beck and Bat for Lashes", "Let's Get Lost", [both, beck])
    assert r["track"] is both


def test_secondary_artist_only():
    r = run("Kylie Minogue & INXS", "Never Tear Us Apart", [tr("Never Tear Us Apart", ["INXS"])])
    assert r["confidence"] == "review" and r["reason"] == "secondary_artist_only"
    r = run("Sinéad O’Connor & Terry Hall", "Song", [tr("Song", ["Terry Hall"])])
    assert r["confidence"] == "review"


def test_artist_mismatch_none():
    assert run("Choir! Choir! Choir!", "Orinoco Flow",
               [tr("Orinoco Flow", ["The St Philips Boy's Choir"])])["confidence"] == "none"
    assert run("Elbow", "Running to Stand Still",
               [tr("Running to Stand Still", ["U2"])])["confidence"] == "none"
    r = run("King Gizzard & The Lizard Wizard", "Gila Monster",
            [tr("King Gizzard & The Lizard Wizard - Nonagondwana Coffin", ["The Bone-wet Pussyfingers"])])
    assert r["confidence"] == "none"


def test_joan_jett_shadow_version():
    shadow = tr("Love Is Pain - Shadow Album Version", ["Joan Jett & the Blackhearts"])
    plain = tr("Love Is Pain", ["Joan Jett & the Blackhearts"])
    assert run("Joan Jett and the Blackhearts", "Love Is Pain", [shadow])["confidence"] == "none"
    r = run("Joan Jett and the Blackhearts", "Love Is Pain", [shadow, plain])
    assert r["track"] is plain and r["confidence"] == "high"


def test_karaoke_and_tribute_vetoed():
    r = run("Foo", "Song", [tr("Song (Karaoke Version)", ["Sing2Piano"])])
    assert r["confidence"] == "none"
    tribute = tr("Song", ["Foo"], album="The Ultimate Tribute to Foo")
    assert score_candidate(tribute, parse_play("Foo", "Song"))["veto"] == "karaoke_or_tribute"
    assert run("Foo", "Song", [tribute])["confidence"] == "none"
    # the play itself naming the marker is fine
    assert score_candidate(tribute, parse_play("Foo", "Song (Tribute)"))["veto"] != "karaoke_or_tribute"


def test_token_overlap_is_review():
    r = run("Booth and the Bad Angel", "I Believe", [tr("I Believe", ["Tim Booth"])])
    assert r["confidence"] in ("review", "none")
    r = run("John Cougar Mellencamp", "Jack & Diane", [tr("Jack & Diane", ["John Mellencamp"])])
    assert r["confidence"] == "review" and r["reason"] == "artist_token_overlap"


def test_title_credited_names_never_cover_primary():
    # candidate credits only Sparks as artist; title mentions Gorillaz in a feat.
    cand = tr("Song (feat. Gorillaz)", ["Sparks"])
    sc = score_candidate(cand, parse_play("Gorillaz", "Song"))
    assert sc["veto"] == "artist_mismatch"


def test_title_credited_names_cover_featured_only_for_count():
    plain = tr("Song", ["A"])
    decorated = tr("Song (feat. B)", ["A"])
    play = parse_play("A feat. B", "Song")
    assert score_candidate(decorated, play)["covered"] == 2
    assert score_candidate(plain, play)["covered"] == 1


# ---------------------------------------------------------------- duration, dates, ISRC
def test_duration_bonus_and_penalty():
    mb = {"length_ms": 200000}
    base = run("A & B", "S", [tr("S", ["A"])])["score"]
    agree = run("A & B", "S", [tr("S", ["A"], dur=201000)], mb=mb)["score"]
    conflict = run("A & B", "S", [tr("S", ["A"], dur=260000)], mb=mb)["score"]
    unknown = run("A & B", "S", [tr("S", ["A"])], mb=mb)["score"]
    assert agree == pytest.approx(base + DURATION_AGREE_BONUS)
    assert conflict == pytest.approx(base - 0.15)
    assert unknown == pytest.approx(base)
    r = run("A", "S", [tr("S - Remastered", ["A"], dur=300000)], mb=mb)
    assert r["confidence"] == "review" and r["reason"] == "duration_mismatch"


def test_predates_original_veto():
    mb = {"first_release_date": "1995-03-01"}
    old = tr("S", ["A"], release="1980-01-01")
    assert score_candidate(old, parse_play("A", "S"), mb=mb)["veto"] == "predates_original"
    for rel in ("1994-01-01", "1995", "2005-06-01"):
        assert score_candidate(tr("S", ["A"], release=rel), parse_play("A", "S"), mb=mb)["veto"] is None


def test_isrc_identity():
    mb = {"isrcs": ["usabc1200001"]}
    cand = tr("S (Sometimes)", ["A"], isrc="US-ABC-12-00001")
    r = run("A & B", "S", [cand], mb=mb)    # partial artist, unclassified title
    assert r["confidence"] == "high" and r["score"] == 1.0 and r["reason"] == "isrc"
    # primary not covered -> identity does not apply
    other = tr("S", ["Z"], isrc="USABC1200001")
    assert run("A", "S", [other], mb=mb)["confidence"] == "none"
    # alias covers primary
    r = run("坂本龍一", "S", [tr("Other Title", ["R S"], isrc="USABC1200001")], aliases=["R S"], mb=mb)
    assert r["reason"] == "isrc"
    # tribute veto still applies
    t = tr("S", ["A"], isrc="USABC1200001", album="Karaoke Hits")
    assert run("A", "S", [t], mb=mb)["confidence"] == "none"


def test_ranking_covered_then_popularity_then_order():
    a_only = tr("S", ["A"], pop=90)
    both = tr("S", ["A", "B"], pop=1)
    assert run("A feat. B", "S", [a_only, both])["track"] is both
    p1, p2 = tr("S", ["A"], pop=5), tr("S", ["A"], pop=50)
    assert run("A", "S", [p1, p2])["track"] is p2
    q1, q2 = tr("S", ["A"], pop=5), tr("S", ["A"], pop=5)
    assert run("A", "S", [q1, q2])["track"] is q1
    dec, ex = tr("S - Remastered", ["A"]), tr("S", ["A"])
    assert run("A", "S", [dec, ex])["track"] is ex


# ---------------------------------------------------------------- invariants
def test_threshold_invariants():
    w_a, w_t = matching.W_ARTIST, matching.W_TITLE
    for at, tt in itertools.product(ARTIST_TIER_SCORE, TITLE_TIER_SCORE):
        s = w_a * ARTIST_TIER_SCORE[at] + w_t * TITLE_TIER_SCORE[tt]
        if at != "full" or tt == "unclassified":
            assert round(s + DURATION_AGREE_BONUS, 6) < HIGH, (at, tt)
        if at == "full" and tt in ("exact", "decoration", "fuzzy"):
            assert round(s, 6) >= HIGH, (at, tt)
    for at in ("partial", "secondary", "token"):
        s = round(w_a * ARTIST_TIER_SCORE[at] + w_t * TITLE_TIER_SCORE["exact"], 6)
        assert s >= REVIEW, at
    assert decide(0.9) == "high" and decide(0.7) == "review" and decide(0.69) == "none"


# ---------------------------------------------------------------- search_match
class Recorder:
    def __init__(self, fn=None):
        self.calls, self.fn = [], fn

    def __call__(self, q, params):
        assert params == {"type": "track", "limit": 10}
        self.calls.append(q)
        return self.fn(q) if self.fn else []


class FakeAssist:
    def __init__(self, info=None, exc=None):
        self.info, self.exc, self.calls = info, exc, []

    def lookup(self, artist, song, **kw):
        self.calls.append((artist, song, kw))
        if self.exc:
            raise self.exc
        return self.info


def test_query_order_and_shape():
    s = Recorder()
    r = search_match(s, "Daniel Avery w/ Julie Dawson", "Foo (feat. X)")
    assert s.calls == [
        "artist:Daniel Avery w/ Julie Dawson track:Foo (feat. X)",
        'track:"Foo" artist:"Daniel Avery"',
        "Daniel Avery w/ Julie Dawson Foo (feat. X)",
        "daniel avery foo",
    ]
    assert r["confidence"] == "none" and r["reason"] == "no_candidates"
    assert r["track"] is None and r["requests"] == {"spotify": 4, "mb": 0}
    assert set(r) == {"track", "confidence", "score", "reason", "detail", "layer",
                      "layers_tried", "requests"}
    assert r["layers_tried"] == ["L2", "L3"]


def test_duplicate_queries_skipped():
    s = Recorder()
    search_match(s, "Beck", "Song")
    assert s.calls == ["artist:Beck track:Song", "Beck Song"]


def test_early_exit_on_perfect_score():
    cand = tr("Song", ["Beck"])
    s = Recorder(lambda q: [cand])
    assist = FakeAssist({"isrcs": [], "aliases": ["x"], "requests": 1})
    r = search_match(s, "Beck", "Song", assist=assist)
    assert len(s.calls) == 1 and assist.calls == []
    assert r["confidence"] == "high" and r["layer"] == "L2" and r["score"] == 1.0


def test_no_early_exit_below_perfect_but_assist_skipped_when_high():
    cand = tr("Song - Remastered", ["Beck"])     # 0.975: high but not 1.0
    s = Recorder(lambda q: [cand])
    assist = FakeAssist({"isrcs": [], "aliases": [], "requests": 1})
    r = search_match(s, "Beck", "Song", assist=assist)
    assert r["confidence"] == "high"
    assert assist.calls == []                      # MB only when no HIGH
    assert len(s.calls) == 2                       # kept going (not 1.0), deduped queries


def test_l1_only_with_recording_id_and_isrc_identity():
    cand = tr("Song (Sometimes)", ["Beck"], isrc="US1")
    s = Recorder(lambda q: [cand] if q == "isrc:US1" else [])
    assist = FakeAssist({"isrcs": ["US1", "US2", "US3"], "aliases": [], "requests": 1})
    r = search_match(s, "Beck", "Song", assist=assist, recording_id="mbid-1")
    assert assist.calls == [("Beck", "Song", {"recording_id": "mbid-1"})]
    assert s.calls == ["isrc:US1"]
    assert r["reason"] == "isrc" and r["layer"] == "L1" and r["score"] == 1.0
    assert r["requests"] == {"spotify": 1, "mb": 1}


def test_mb_search_only_without_recording_id_path_when_no_high():
    s = Recorder()
    assist = FakeAssist({"isrcs": ["US1", "US2", "US3"], "aliases": [], "requests": 2})
    r = search_match(s, "Beck", "Song", assist=assist)
    assert assist.calls == [("Beck", "Song", {})]
    assert s.calls[:2] == ["artist:Beck track:Song", "Beck Song"]
    assert s.calls[2:] == ["isrc:US1", "isrc:US2"]
    assert r["requests"]["mb"] == 2 and "L1b" in r["layers_tried"]
    # with a recording id the L1 lookup already ran: no second lookup
    assist2 = FakeAssist({"isrcs": [], "aliases": ["al"], "requests": 1})
    search_match(Recorder(), "Beck", "Song", assist=assist2, recording_id="m")
    assert len(assist2.calls) == 1


def test_budgets():
    s = Recorder()
    assist = FakeAssist({"isrcs": ["A", "B", "C"], "aliases": ["x", "y", "z"], "requests": 1})
    r = search_match(s, "Daniel Avery w/ Julie Dawson", "Foo (feat. X)", assist=assist, recording_id="m")
    assert len(s.calls) <= 6 and r["requests"]["spotify"] == len(s.calls) == 6
    s = Recorder()
    search_match(s, "Daniel Avery w/ Julie Dawson", "Foo (feat. X)", max_spotify=2)
    assert len(s.calls) == 2
    # MB budget counts the assist's reported requests
    assist = FakeAssist({"isrcs": [], "aliases": [], "requests": 3})
    r = search_match(Recorder(), "A", "S", assist=assist)
    assert r["requests"]["mb"] == 3
    assist = FakeAssist({"isrcs": [], "aliases": [], "requests": 1})
    search_match(Recorder(), "A", "S", assist=assist, max_mb=0)
    assert assist.calls == []


def test_alias_query_and_rescoring_on_one_scale():
    cand = tr("Anger", ["Ryuichi Sakamoto"])
    assist = FakeAssist({"isrcs": [], "aliases": ["Ryuichi Sakamoto", "R. Sakamoto", "third"],
                         "requests": 1})
    # found only by the alias query
    s = Recorder(lambda q: [cand] if 'artist:"Ryuichi Sakamoto"' in q else [])
    r = search_match(s, "坂本龍一", "Anger", assist=assist)
    assert r["confidence"] == "high" and r["layer"] == "L2b"
    assert s.calls[-1] == 'track:"Anger" artist:"Ryuichi Sakamoto"'
    assert 'artist:"third"' not in " ".join(s.calls)          # max 2 aliases
    # candidate seen early (vetoed without aliases) is rescored once aliases arrive
    s2 = Recorder(lambda q: [cand])
    r2 = search_match(s2, "坂本龍一", "Anger", assist=assist)
    assert r2["confidence"] == "high" and r2["track"] is cand


def test_assist_failures_fall_through():
    cand = tr("Song", ["Beck"], pop=1)
    for assist in (FakeAssist(exc=RuntimeError("boom")), FakeAssist(None)):
        s = Recorder(lambda q: [])
        r = search_match(s, "Beck", "Song", assist=assist, recording_id="m")
        assert r["confidence"] == "none" and r["requests"]["mb"] == 0
        s = Recorder(lambda q: [cand] if q == "Beck Song" else [])
        r = search_match(s, "Beck", "Song", assist=assist)
        assert r["confidence"] == "high"


def test_search_errors_propagate():
    def boom(q, p):
        raise OSError("spotify down")
    with pytest.raises(OSError):
        search_match(boom, "A", "S")
    with pytest.raises(OSError):
        search_best(boom, "A", "S")


def test_reason_codes_none():
    r = search_match(Recorder(lambda q: [tr("Other", ["A"])]), "A", "S")
    assert r["reason"] == "no_acceptable_candidate" and "title_mismatch" in r["detail"]
    r = search_match(Recorder(lambda q: [tr("S", ["Z"])]), "A", "S")
    assert r["confidence"] == "none" and "artist_mismatch" in r["detail"]


def test_search_best_compat():
    flat = {"name": "Song", "artist": "The Right Band, Guest"}
    assert search_best(lambda q, p: [flat], "The Right Band", "Song") is flat
    # review-level (partial) is not returned
    assert search_best(lambda q, p: [{"name": "Song", "artist": "Beck"}], "Beck & Kim", "Song") is None
    assert search_best(lambda q, p: [], "A", "S") is None
    spotify = tr("Song", ["Beck"])
    assert search_best(lambda q, p: [spotify], "Beck", "Song") is spotify


def test_review_result_carries_track_and_detail():
    cand = tr("Let's Get Lost", ["Beck"])
    r = search_match(Recorder(lambda q: [cand]), "Beck and Bat for Lashes", "Let's Get Lost")
    assert r["confidence"] == "review" and r["track"] is cand
    assert r["reason"] == "missing_co_artist" and "Bat for Lashes" in r["detail"]
    assert 0.7 <= r["score"] < 0.9

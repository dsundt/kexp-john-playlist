from kexp.emailer import render_daily


def test_subject_includes_track_count_and_body_lists_tracks():
    rows = [
        {"artist": "A", "song": "S1", "spotify_url": "u1"},
        {"artist": "B", "song": "S2", "spotify_url": "u2"},
    ]
    subject, body = render_daily(rows, [], date_str="2026-07-23", prefix="KEXP — John")
    assert subject == "KEXP — John — 2026-07-23 (2 tracks)"
    assert "S1" in body and "u1" in body
    assert "S2" in body and "u2" in body
    assert "Possible duplicates to review" not in body


def test_subject_uses_singular_track_for_one_row():
    rows = [{"artist": "A", "song": "S1", "spotify_url": "u1"}]
    subject, _ = render_daily(rows, [], date_str="2026-07-23", prefix="KEXP")
    assert subject == "KEXP — 2026-07-23 (1 track)"


def test_subject_zero_tracks_and_empty_body_placeholder():
    subject, body = render_daily([], [], date_str="2026-07-23", prefix="KEXP")
    assert subject == "KEXP — 2026-07-23 (0 tracks)"
    assert "No tracks" in body


def test_anomaly_section_rendered_and_capped():
    an = [{"artist": f"A{i}", "song": f"S{i}", "anomalies": ["sources_disagree", "after_first_air"],
           "date": "1971", "source": "mb_recording"} for i in range(25)]
    _, body = render_daily([], [], date_str="2026-07-23", prefix="KEXP", anomalies=an)
    assert "Release dates — needs a look" in body
    assert "- A0 — S0: sources_disagree, after_first_air (1971, mb_recording)" in body
    assert "A19 — S19" in body and "A20 — S20" not in body
    assert "+5 more" in body


def test_no_anomaly_section_without_anomalies():
    for an in (None, []):
        _, body = render_daily([], [], date_str="2026-07-23", prefix="KEXP", anomalies=an)
        assert "needs a look" not in body


def test_near_miss_section_rendered_and_capped():
    nm = [{"artist": f"A{i}", "song": f"S{i}", "candidate": f"C{i} — T{i}",
           "reason": "missing_co_artist"} for i in range(25)]
    _, body = render_daily([], [], date_str="2026-07-23", prefix="KEXP", near_misses=nm)
    assert "Needs a look — possible matches NOT added:" in body
    assert "- A0 — S0 -> C0 — T0 (missing_co_artist)" in body
    assert "A19 — S19" in body and "A20 — S20" not in body
    assert "(+5 more in data/near_misses.csv)" in body


def test_no_near_miss_section_without_near_misses():
    for nm in (None, []):
        _, body = render_daily([], [], date_str="2026-07-23", prefix="KEXP", near_misses=nm)
        assert "Needs a look" not in body


def test_retry_queue_line_rendered_only_with_stats():
    stats = {"total": 12, "pending": 9, "review": 3, "due": 4, "historic": 8}
    _, body = render_daily([], [], date_str="2026-07-23", prefix="KEXP", retry_stats=stats)
    assert "Retry queue: 12 waiting (3 need a look)" in body
    for none in (None, {}):
        _, body = render_daily([], [], date_str="2026-07-23", prefix="KEXP", retry_stats=none)
        assert "Retry queue" not in body


def test_retry_line_follows_the_near_miss_section():
    nm = [{"artist": "A", "song": "S", "candidate": "C", "reason": "missing_co_artist"}]
    _, body = render_daily([], [], date_str="2026-07-23", prefix="KEXP", near_misses=nm,
                           retry_stats={"total": 1, "review": 1})
    assert body.index("Needs a look") < body.index("Retry queue: 1 waiting (1 need a look)")


def test_near_dupe_section_appears_only_when_report_nonempty():
    report = [
        {
            "artist": "R",
            "key": ("r", "finest worksong"),
            "items": [
                {"name": "Finest Worksong"},
                {"name": "Finest Worksong - Remastered"},
            ],
        }
    ]
    subject, body = render_daily([], report, date_str="2026-07-23", prefix="KEXP")
    assert "Possible duplicates to review" in body
    assert "Finest Worksong" in body
    assert "R" in body

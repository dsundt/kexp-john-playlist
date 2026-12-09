# KEXP — John Richards → Spotify playlist bot

Automatically mirrors the tracks played on **[KEXP](https://www.kexp.org)'s *The
Morning Show* with John Richards** into a Spotify playlist and an RSS feed. It runs
on a GitHub Actions cron, matches each play to a Spotify track, inserts new matches
into a target playlist in release-date order, and emails a once-per-day summary.

The playlist is kept clean automatically: safe de-duplication, release-date ordering
by sorted insertion, and add-time dedupe against what's already present.

---

## How it works

The playlist is **updated daily with songs that are new and not yet on it, and it is
ordered by the song's original release date** (when the recording first came out), not
by when it was played.

Every 10 minutes (gated to the show hours) the pipeline:

1. **Refreshes** the Spotify token and loads the playlist (see *Cheap prefetch* below).
2. **One-time backfill** — on first run, walks weekday morning shows from
   `BACKFILL_START_DATE` (default `2025-01-01`) → today and matches every play.
   Recorded as done in `data/seen.json`, so it runs once by default (re-runnable
   by setting `FORCE_BACKFILL_ONCE=1`).
3. **Live window** — fetches KEXP plays for a rolling **30-minute** window
   (`ROLLING_WINDOW_MINUTES`; Actions runs are spaced 7–14 minutes apart, so the
   windows overlap), keeps only *The Morning Show* trackplays whose host is
   **John Richards** (host id `26`), matches each on Spotify, and adds new tracks to the
   playlist (sorted, see below) and the RSS feed. `data/seen.json` makes every add
   idempotent.
4. **Post-show sweep** — once per weekday after 10:05 AM PT (`SWEEP_AFTER_HOUR_PT` /
   `SWEEP_AFTER_MIN_PT`, flag `sweep_done_<date>` in `seen.json`) the whole of today's
   07:00–10:00 PT show is re-walked through the same matcher, so any play the live
   window missed (a late or skipped run, a KEXP blip, a Spotify error) is picked up.
   It is idempotent. **Mondays** also run a 7-day catch-up over the previous week's show
   days (feed-silent: catch-up adds never touch the feed or the daily CSV). A KEXP
   failure during a sweep is retried with backoff; if it still fails, nothing is marked
   seen and the sweep flag is left unset so the next tick tries again. A Spotify
   *search error* is never marked seen either and also leaves the sweep flag unset, so a
   later tick re-sweeps (the no-work fast exit stays off while today's sweep is due and
   unfinished, even after 11 AM PT); a genuine `not_found` is marked seen. A forced sweep
   (`RUN_MODE=sweep`) before `SWEEP_AFTER_*` processes what has aired but does not set the
   flag, so the scheduled post-show sweep still runs. The sweep ends with the coverage
   audit (below).
   **Retry queue** — right after the sweep, up to `RETRY_MAX` due entries of the standing
   retry queue (plays that were not matched or only near-matched earlier) are re-matched
   (see *Retry queue*).
5. **Email** — after 10:10 AM PT on weekdays, sends one daily summary, including a short
   "needs a look" list of release-date anomalies and a "Needs a look — possible matches NOT
   added" section of today's near misses (see *Matching*).
6. **Dedupe** (after 10:25 AM PT) — snapshot-guarded, URI-based `DELETE` of duplicates
   with kept exact-URI copies re-added; **never** a full-replace/truncate.
7. **Reorder check** (after 10:20 AM PT; see *Reorder is repair-only*) — runs last so it
   sees anything dedupe re-added.
8. **Heartbeat** — writes `data/heartbeat.json` with per-run counts and the latest
   coverage result.

The whole run is wrapped in a failure-alert email that re-raises so a failed run
still shows red in GitHub Actions.

### Matching (`kexp/matching.py`, `kexp/mb_assist.py`)

Each play is matched like a record-linkage problem: parse → gather candidates by layered
queries (strictest first) → score every candidate once on one scale → three-way decision.

```text
KEXP play ─ L0 parse ─► primary artist, co-/featured artists, core title, version flags
   │
   ├─ L1  identity     MusicBrainz recording (KEXP recording_id) → ISRCs → Spotify `isrc:<code>`
   ├─ L2  structured   `artist:{artist} track:{song}` (always first), `track:"{core}" artist:"{primary}"`
   ├─ L3  unstructured `{artist} {song}`, then the accent-folded / decoration-stripped form
   └─ L1b/L2b          only if still no HIGH: MusicBrainz title search → ISRCs, artist aliases
 candidates are de-duplicated by Spotify id and scored ONCE by `score_candidate()`
```

The KEXP artist is split into a primary artist plus co-artists (`&`, `and`, `x`, `vs`, `,`,
`/`) and featured artists (`feat.`, `ft.`, `featuring`); `with`/`w/` are co-artists. Accents,
curly quotes and `&`/`and` are folded away. A candidate's credited names include the names
inside title decorations such as `(feat. X)`, but those never stand in for the primary artist.
Titles are compared exactly, then after removing standard decorations (`feat.`, `Remastered`,
`Radio Edit`, `from "…"`, a year), then with a strict spelling-variant fuzzy rule (same word
count, never a different word). A candidate that adds remix / live / acoustic / demo /
instrumental / karaoke / cover / version wording the play did not have is vetoed, and so is a
studio candidate for a play that is itself a live/session version, a karaoke/tribute
candidate, zero artist overlap, a different title word set, or an album that predates the
recording's first release.

**Scoring and decision.** `score = 0.5·artist_tier + 0.5·title_tier` (+0.05 when the
MusicBrainz length agrees within 3 s, −0.15 when it is off by more than 15 s), clipped to
[0, 1]; an ISRC match with the primary artist scores 1.0. Thresholds, weights and tier
scores live in ONE constant block at the top of `kexp/matching.py`:

| Decision | Score | Meaning | Action |
| --- | --- | --- | --- |
| `high` | `≥ HIGH` (0.90) | Every co-artist and the primary are credited and the title is exact, decoration-only or a spelling variant (`isrc`, `exact_title`, `decorated_title`, `fuzzy_title`) | Added to the playlist |
| `review` | `REVIEW` (0.70) `≤ s < HIGH` | Only some artists credited (`missing_co_artist`, `secondary_artist_only`, `artist_token_overlap`), an unclassified title decoration (`unclassified_decoration`), or a duration mismatch | **Not added**; `data/near_misses.csv`, the daily email, the retry queue |
| `none` | `< REVIEW` | `no_candidates` or `no_acceptable_candidate` | Not added; `data/not_found.csv`, the retry queue |

With these numbers no non-`full` artist tier and no `unclassified` title can reach `HIGH`
even with the duration bonus (unit-tested). Wrong adds are worse than misses, so only `high`
ever reaches the playlist. A Spotify search error is never marked seen and never queued.

**Budgets.** At most **6** Spotify searches and **3** MusicBrainz requests per play; querying
stops as soon as a candidate scores 1.0. Identical queries are sent once; 429 responses are
retried by the shared HTTP helper (`Retry-After` honoured).

**Re-calibrating.** `scripts/matching_eval.py` runs the matcher over the labelled gold file
`tests/fixtures/matching_gold.json` and prints precision, recall, review rate, per-layer yield
and every wrong accept; `--sweep` shows precision/recall for `HIGH` in 0.80–1.00 and `--strict`
exits non-zero below 99% precision or on any wrong accept. Add every new failure to the gold
file first, change the constants, then re-run the eval and `pytest`.

**Near misses.** A `review` result is appended to `data/near_misses.csv`
(`timestamp,artist,song,candidate,spotify_id,reason`; `candidate` is `Artist — Title`),
also logged to `data/not_found.csv` with reason `near_miss`, marked seen, and queued for
retry with status `review`. The daily email lists today's near misses under "Needs a look —
possible matches NOT added:" (first 20, then `(+N more in data/near_misses.csv)`), and
`data/coverage.json` records a `near_misses` count per audited day. The email is sent on a
day with near misses even when no track was added. To accept one, put its
Spotify id in `data/match_overrides.json` (see *Retry queue*) or add the track by hand.

**MusicBrainz assist** (`kexp/mb_assist.py`). Used by L1 (when KEXP supplies a
`recording_id`) and, only for a play still without a `high`, by L1b/L2b. It resolves the
MusicBrainz recording with at most 2 requests, takes its ISRCs, length, first release date
and up to 3 alternative spellings of the primary artist (credit name, reversed sort name such
as "Sakamoto, Ryuichi" → "Ryuichi Sakamoto", aliases; Latin script first). It shares the
release-date resolver's single throttled MusicBrainz client (1 request/second). A title
search hit is taken as the play's recording only when its credits cover the primary AND every
co-artist (a solo recording is never the identity of an "A with B" play). Answers,
including a definitive "nothing found" (404), are cached in `data/mb_match_cache.json` (recordings
keyed per primary artist) and refreshed after 30 days ("nothing found") or 180 days (a
recording), so a retry can benefit from a later MusicBrainz edit; failures, including a
malformed 200 response, are never cached and never raise: after 2 consecutive failures the assist switches itself
off for the rest of the run and matching simply continues on Spotify alone. Set
`MB_ASSIST=0` to disable it. Dry runs keep the cache in memory only.

### Sorted insertion by release date

A new track is **inserted at its release-date position**, not appended. The sort key is
`(year, month or 0, day or 0, artist.lower(), title.lower())`, so a year-only date sorts
before a fully dated one in the same year. The playlist is read once per run and the
insertion plan is computed locally; consecutive new tracks that share a target position go
in one request (at most 100 URIs per call, using the add-items `position` parameter),
applied from the **end** of the playlist backwards so earlier positions stay valid. Side
effects (`seen.json`, feed, CSV, ledger) are committed per request, so a failure part-way
through a plan is retried on the next tick without duplicating anything. Before each
request its tracks are journaled in `data/pending_outputs.json`; if Spotify accepts the
request but a local write (ledger, feed, CSV) then fails, the next run finds those tracks
in the playlist and completes their outputs without posting them again (tracks whose
request never landed are dropped from the journal and stay eligible). In Actions the
state-commit step also runs after a failed or timed-out run (the job still ends red), so
completed groups are not lost with the runner. Existing tracks are never re-added, so
their `added_at` is preserved.

*Cheap prefetch:* `snapshot_id` is read first (one call); the membership cached in
`data/playlist_cache.json` is reused when the snapshot is unchanged, and the playlist is
re-paged only when it changed. In Actions this cache is persisted with `actions/cache`
(it is not committed). 429 responses honour `Retry-After`.

### Reorder is repair-only

The playlist is no longer rewritten daily. Because new tracks are inserted in place, the
daily reorder step only **detects drift** (tracks out of release-date order — e.g. after
dedupe re-adds a copy, or after a release date is corrected with an override) and reports
the drift size in the log. By default it is **report-only**:

| Setting | Effect |
| --- | --- |
| `REORDER_APPLY=1` | Repair drift with Spotify's reorder-in-place request (`range_start`, `insert_before`, `range_length`, guarded by `snapshot_id`). Items are moved, not re-added. |
| `REORDER_MAX_MOVES` (default `200`) | If the plan needs more moves than this it is reported, not applied. |
| `ALLOW_FULL_REPLACE=1` | Explicit, logged last resort: only when a plan needs more than `REORDER_MAX_MOVES` moves, use the old full PUT-replace (which rewrites `added_at` for every track) instead of only reporting. Plans within the cap still use in-place moves. |

When it does apply changes, the backup → verify exact order → auto-restore wrapper still
runs, and a verify failure sends an alert email. The restore itself is verified by
re-reading the playlist; if the order still differs from the backup, the critical
"restore FAILED" alert is sent instead of "restored".

In `original` mode, a playlist track with no release-date cache record or override is
ordered by its Spotify album (edition) date. The drift check reports how many tracks are
in that provisional state and logs up to 20 of them, so the original-date order of the
existing playlist is only as complete as the cache.

### Release-date model (`kexp/release_dates.py`)

* **Original date.** The playlist is always sorted by the **original** release date of the
  song — never a remaster, reissue, compilation or deluxe date. The original date is the
  **earliest credible** date across all candidates, not the first one found.
* **Candidates** (each stored with its source): MusicBrainz recording first-release-date
  (KEXP `recording_id`), MusicBrainz release-group first-release-date, MusicBrainz lookup
  by ISRC, the KEXP play's `release_date`, and the Spotify album date. A candidate is
  non-credible if it belongs to a distinct version, or predates the artist's earliest
  known release.
* **Distinct versions keep their own date.** Each play is classified `original` or
  `distinct_version` from the KEXP fields ("(Live", "Live at", "Live on KEXP", acoustic,
  demo, session, remix, cover…) and MusicBrainz disambiguation. A distinct version
  (e.g. a KEXP live session) is dated by *that version's* first release, not collapsed
  onto the studio original. When the played MusicBrainz recording is known, ISRC and
  Spotify dates count for a distinct version only if they identify that same recording.
* **Cross-verification.** `agreement` is `agree` (all within 1 year), `disagree`,
  `single_source` or `none`. If the chosen date differs from the Spotify album date by more
  than a year, the `reason` (`reissue`, `compilation`, …) is recorded.
* **Anomalies** are flagged, never blocking (the best available date is used and the song
  is still added): `sources_disagree` (>2 years), `date_missing`, `after_first_air` (date
  later than the first KEXP play), `mb_kexp_conflict`, `before_artist_debut`,
  `version_mismatch`. Each is appended to `data/release_anomalies.jsonl` (one JSON object
  per line: `spotify_id`, `artist`, `song`, `first_aired_at`, `anomalies`, `date`,
  `source`, `candidates`, `logged_at`) and listed in the daily email.
* **Cache.** Every resolved answer is cached permanently in `data/release_dates.json`
  keyed by Spotify id, so nothing is asked twice. A corrupt cache self-heals to empty. An
  answer resolved while any MusicBrainz lookup failed (even if another source supplied a
  date) is marked for retry; a genuine 404 is cached as final. MusicBrainz is
  throttled to 1 request/second with a User-Agent naming this repo, retries politely on
  503/429, and any failure simply falls through to the next source.
* **Overrides.** `data/release_overrides.json` always wins. Format: an object mapping a
  Spotify track id to a date (`YYYY`, `YYYY-MM` or `YYYY-MM-DD`), or to an object with a
  `date` key. Bad entries are ignored with a warning.

  ```json
  { "3n3Ppam7vgaVa1iaRYc9Lp": "1979-10-12", "0VjIjW4GlUZAMYd2vXMi3b": { "date": "1985-03" } }
  ```

* **`RELEASE_DATE_SOURCE`:** `original` (default; the model above; `best` is accepted as an
  alias) or `spotify_album` (just the Spotify album's date, precision-aware, no
  MusicBrainz traffic).

### `scripts/release_date_report.py`

```bash
python scripts/release_date_report.py --out-dir /tmp/report [--sample 150] [--offline]
```

A read-only before/after report: it compares the playlist order under Spotify album dates
versus original dates and writes `<out-dir>/release_date_comparison.md` (tracks whose date
moves, biggest moves, anomaly classes with counts, and examples including remasters,
compilations and distinct-version cases). It reads the playlist backup and cache, changes
nothing on Spotify, and saves the release-date cache only with `--save-cache`. `--offline`
never contacts MusicBrainz and cannot be combined with `--save-cache` (offline fallbacks
must not be cached as final answers).

### Ledger (`data/ledger.jsonl`)

Append-only, one JSON object per **added or recovered** track, de-duplicated by
`spotify_id` on read (first entry wins). Written atomically; a truncated final line
(crashed write) is skipped with a warning and does not block later runs.

| Field | Meaning |
| --- | --- |
| `spotify_id`, `isrc` | Spotify track id and ISRC |
| `kexp_track_id` | KEXP track id of the play |
| `artist`, `song` | As played on KEXP |
| `first_aired_at` | ISO timestamp (with offset) of the play |
| `added_via` | `live`, `sweep`, `recovery` or `retry` |
| `release_date`, `release_date_source`, `release_date_precision` | Chosen date, where it came from, `year`/`month`/`day` |
| `release_version` | `original` or `distinct_version` |
| `kexp_recording_id`, `kexp_release_group_id`, `kexp_artist_ids` | MusicBrainz ids from KEXP |
| `ledger_at` | When the entry was written |

### Recovery mode (backfilling missed songs)

Recovery replays past show days to add songs that were never examined. It runs only when
explicitly requested (`RECOVER_FROM=YYYY-MM-DD`, optional `RECOVER_TO`, default = previous
weekday; or `RUN_MODE=recover`) and replaces the normal tick.

* **Dry run first.** With `DO_SPOTIFY_ADDS=0` it mutates nothing — no playlist writes, no
  feed, no `seen.json` changes — and only writes `data/recovery_plan.json`: counts
  (`plays_examined`, `new_songs`, `already_present`, `not_found`, `search_errors`), a
  per-month breakdown, the days processed and remaining, and every song it would add with
  its release date and planned playlist position.
* **Feed-silent.** Recovery never appends to `docs/feed.xml` and never writes the daily CSV.
  Adds are recorded in the ledger (`added_via: "recovery"`).
* **Resumable.** Each completed day is checkpointed as `recover_done_<date>` in
  `seen.json`; a run that times out or fails continues at the first unfinished day. A day
  with Spotify search errors keeps its successful adds but is not checkpointed, so the
  next run retries its failed searches. `days_remaining` counts every selected day that
  was not completed.
* **Bounded.** At most `RECOVER_MAX_DAYS` (default `30`) show days per run, oldest first,
  so a run fits the job's time limit and Spotify's rate limits. `days_remaining` in the plan
  says how many are left; run again to continue.
* **Canary.** `RECOVER_CANARY=1` (real runs only) performs exactly **one** insertion,
  re-fetches the playlist and verifies the track landed at the planned position; if not it
  alerts and aborts the whole run. It only uses a track whose position is *before* an
  existing item (an append would pass even if Spotify ignored `position`); if no candidate
  qualifies it inserts nothing and prints `canary cannot verify positional insertion`.
  Do this before the first large real recovery.

To run it from GitHub: **Actions → "KEXP John Richards Feed & Playlist" → Run workflow**,
choose `mode = recover`, and fill `recover_from` (and optionally `recover_to`,
`recover_max_days`). Keep `dry_run` ticked first and read `data/recovery_plan.json`
(committed, and uploaded as an artifact). Then run again with `canary` ticked and
`dry_run` unticked, and afterwards with both unticked, repeating until `days_remaining`
is 0. Scheduled runs always add (they are never dry runs). A manual dry run never commits
state except `data/recovery_plan.json` (live/sweep paths can still mark plays seen without
adding them, so persisting that would skip those songs forever).

### Retry queue (`data/retry_queue.json`, `kexp/retry_queue.py`)

Nothing is ever dropped. Every play that could not be placed with confidence — `none` and
`review` results — is kept in a standing queue and retried on a backoff schedule, because a
song that is missing from Spotify today may appear later, and a better matcher or a MusicBrainz
answer may place it tomorrow. A Spotify *error* is not queued (it is simply never marked
seen, so the sweep retries it). `data/not_found.csv` remains an append-only audit log for
humans; the queue is the source of truth for retries.

* **Entry fields** (one per folded `artist|song` key): `first_seen`, `last_tried`,
  `attempts`, `last_layer_reached`, `status` (`pending` | `review`), `best_candidate`
  (`spotify_id`, `uri`, `name`, `artist`, `score`, `reason`), `next_retry_at`, `airdate`,
  `recording_id`, `source` (`live`, `sweep`, `recovery`, `backfill` or `not_found_csv`).
* **Seeding.** The first time the queue is loaded without a file it is seeded from
  `data/not_found.csv` (idempotently, source `not_found_csv`, "historic"). Legacy rows were
  written unquoted; their artist/title boundary is recovered from the one comma *not*
  followed by a space ("Tyler, The Creator,See You Again"), and a row where that is not
  unique is never guessed at: it is not queued and its raw text is kept in
  `meta.not_found_unparsed` for the owner to fix. A corrupt or wrong-shaped queue file
  self-heals the same way; an invalid saved `attempts` counter is repaired to a number on
  load (logged). Writes are atomic.
* **Titles.** Plays are matched, logged and queued under KEXP's *original* title
  ("Song (Live)" stays a live version for the matcher and for every retry, and an owner
  override written from `near_misses.csv` names the queue entry); the cleaned title is only
  used for display (feed, daily CSV).
* **Backoff.** After each unsuccessful try: 1, 3, 7, 14 then 30 days; then every 30 days
  until 12 months after `first_seen`; afterwards yearly. An entry is never dropped; it leaves
  the queue only when its track is inserted, is found already in the playlist, or the owner
  rejects it. Resolved entries survive only in the ledger (`added_via: "retry"`).
* **When it runs.** At the end of every normal (non-dry) tick, after the live window and the
  sweep and before the email, at most `RETRY_MAX` (default `40`) due entries are re-matched,
  so retries never starve new plays. A failure of the retry pass is logged and counted
  (`counts.retry.error`) but never aborts the tick and never marks anything seen. The daily
  email gets one line, `Retry queue: N waiting (M need a look)`, and `data/heartbeat.json`
  carries `retry_queue` stats.
* **Feed rules.** A retry that lands a play whose *known* airdate is today follows the normal
  live rules (feed item, daily CSV, ledger). Older ones, and every entry seeded from
  `not_found.csv` (its timestamp is the log time, not the airdate), are inserted feed-silent
  (ledger only).
* **Resolved only after a successful insert.** An entry is removed only if its insert POST
  succeeded (`commit_adds` marks it); if a POST fails the entry stays (its attempt is recorded
  so one bad candidate cannot hog every tick) and the queue is saved before the error
  propagates. A second entry for the same track (another queue key) is resolved only after
  that insert succeeded; only tracks in the playlist at the start of the pass resolve at
  once. A Spotify error while matching (or fetching an override's track) keeps the entry
  with its attempt count unchanged but pauses it for one day, so a persistent error cannot
  take a retry slot every pass; an accept override that failed waits out that day too unless
  the owner changes it, in which case it runs on the next pass.
* **Review entries** are re-logged to `data/near_misses.csv` only when the best candidate
  changes.
* **Historic gate.** Seeded `not_found_csv` entries are *not* worked by ordinary ticks until
  the owner releases them with one real manual run of `RUN_MODE=retry` (non-dry, non-canary,
  finishing without error), which sets `meta.historic_released`. Until then only entries
  created live are retried.
* **Owner overrides** — `data/match_overrides.json`, keys `"Artist|Song"` (case, accents and
  `&`/`and` folded):

  ```json
  {
    "Beck|Odd Song":        {"accept": "4uLU6hMCjMI75M1A2tKUQC"},
    "Bat for Lashes|Daniel": {"reject": true}
  }
  ```

  `accept` takes a Spotify track id, `spotify:track:` URI or open.spotify.com URL: on the
  next pass the track is fetched (`GET /v1/tracks/{id}`), inserted, and the entry resolved
  (an accept entry is worked even when it is not yet due). `reject` removes the entry and
  keeps the play out of the queue for good. A missing or corrupt file is ignored.

### Retry mode (`RUN_MODE=retry`)

Works the queue *now*, including historic entries, instead of waiting for ticks. It replaces
the normal tick and cannot be combined with recovery mode (that exits non-zero).

* **Dry run first.** With `DO_SPOTIFY_ADDS=0` (the workflow's `dry_run`, default on) nothing
  is mutated: the queue file, `seen.json`, ledger, feed and playlist are untouched and the
  only file written is `data/retry_plan.json` — the summary (`processed`, `added`,
  `already_present`, `review`, `none`, `errors`, `rejected`, `resolved`, `due_remaining`,
  `queue` stats) plus one entry per processed play with status (`would_add`, `review`,
  `none`, `already_present`, `error`), score, reason, candidate, release date and planned
  position.
* **Bounded.** At most `RETRY_MAX` entries per run; run again to continue.
* **Canary.** `RECOVER_CANARY=1` (the workflow's `canary`, real runs only) performs exactly
  one verified insertion and stops, as in recovery mode (and does *not* release the historic
  gate). Every match of the bounded batch is considered for a position before an existing
  item; it prints `canary cannot verify positional insertion` and inserts nothing if none
  is. The canary insert is journaled before its POST, so if the verification read fails its
  ledger/feed/CSV outputs are still reconciled on the next run. `due_remaining` counts what
  the next run would take, including accept overrides that are not yet due.
* A real manual run also writes `data/retry_plan.json` as a report and, when it finishes
  without raising, releases the historic entries for the normal ticks.

### Coverage audit (`kexp/audit.py`)

At the end of each sweep, yesterday's show is compared against `seen.json`: how many of
John's KEXP plays were never examined. Near misses logged for that day are counted in
`near_misses`. The result is saved to `data/coverage.json` (last 60
days) and into `data/heartbeat.json`. If **more than 10%** were never examined, the
failure-alert email is sent (with up to 20 of the missing songs). The audit never fails
the run.

### Resilience

All outbound HTTP goes through `request_json` (`kexp/http.py`), which retries
transient 5xx responses and network errors with backoff (4xx raises immediately).
KEXP's API intermittently returns `502 Bad Gateway`; the retry helper absorbs those
blips instead of failing the run or silently dropping a play. State files
(`seen.json`, the release-date cache, the ledger, the playlist cache) are written
atomically (temp file + rename), and corrupt caches self-heal.

---

## Project layout

```text
kexp/
  pipeline.py       Orchestration — main() wires everything together
  config.py         Typed config loaded from the environment
  http.py           Shared requests.Session + retrying request_json helper
  kexp_client.py    KEXP plays API + per-show "is this John Richards?" check
  spotify_client.py Token refresh, playlist fetch (cached by snapshot), insert, move
  matching.py       Layered, scored Spotify track match (high/review/none), title normalization
  mb_assist.py      MusicBrainz identity/ISRC/alias lookup used by the matcher (cached)
  retry_queue.py    Standing retry queue, backoff policy, owner overrides, not_found.csv reader
  ordering.py       Date parsing, sort keys, insertion and move planning (pure)
  release_dates.py  Original-release-date model, MusicBrainz client, cache, overrides
  ledger.py         Append-only ledger of added/recovered tracks
  audit.py          Coverage audit of yesterday's show
  fileutil.py       Atomic writes and tolerant JSON loading
  dedupe.py         Duplicate classification + near-duplicate report
  feed.py           RSS feed read/append/normalize (self-healing malformed XML)
  emailer.py        SMTP daily summary
  alerting.py       Failure-alert email + heartbeat
  backup.py         Playlist snapshot/backup helpers
scripts/run.py      Thin entrypoint: `python scripts/run.py`
scripts/release_date_report.py  Read-only before/after release-date ordering report
scripts/matching_eval.py        Offline matcher evaluation against tests/fixtures/matching_gold.json
tests/              pytest suite (fake session/env/clock — no network)
data/               seen.json, ledger.jsonl, release_dates.json, release_anomalies.jsonl,
                    release_overrides.json, coverage.json, recovery_plan.json, retry_plan.json,
                    retry_queue.json, match_overrides.json (owner-edited), near_misses.csv,
                    mb_match_cache.json, daily CSVs, backups,
                    not_found.csv (committed state; playlist_cache.json is not)
docs/feed.xml       Published RSS feed
```

---

## Running locally

```bash
pip install -r requirements.txt
# set the required Spotify env vars (see below), then:
python scripts/run.py
```

Set `DO_SPOTIFY_ADDS=0` for a **dry run**: the pipeline reads, matches, and logs
what it *would* do, but issues no playlist mutations (no track add/PUT/DELETE).
It still refreshes the Spotify OAuth token, so one token-refresh `POST` is made.

### Tests

```bash
pip install -r requirements-dev.txt
pytest
```

Tests drive `main(session=..., env=..., now=...)` with a fake session, env, and
clock — fully offline. A conftest fixture blocks real network access in every test.

---

## Configuration (environment variables)

**Required** (the run exits non-zero if any is missing):

| Variable | Purpose |
| --- | --- |
| `SPOTIFY_CLIENT_ID` | Spotify app client id |
| `SPOTIFY_CLIENT_SECRET` | Spotify app client secret |
| `SPOTIFY_REFRESH_TOKEN` | OAuth refresh token for the playlist owner |
| `SPOTIFY_PLAYLIST_ID` | Target playlist id |

**Behavior toggles** (`1` = on; defaults shown):

| Variable | Default | Effect |
| --- | --- | --- |
| `DO_SPOTIFY_ADDS` | `1` | `0` = dry run (no playlist mutations) |
| `DO_EMAIL` | `1` | Send the daily summary email |
| `DO_DEDUPE` | `1` | Run daily duplicate removal |
| `DO_REORDER` | `1` | Run the daily drift check (report-only unless `REORDER_APPLY=1`) |
| `FEED_MAX_ITEMS` | `200` | Max items kept in `docs/feed.xml` |

**Release dates and reorder:**

| Variable | Default | Effect |
| --- | --- | --- |
| `RELEASE_DATE_SOURCE` | `original` | `original` (earliest credible date; `best` is an alias) or `spotify_album` |
| `REORDER_APPLY` | `0` | `1` = repair drift with in-place moves |
| `REORDER_MAX_MOVES` | `200` | Max in-place moves applied per run; larger plans are only reported |
| `ALLOW_FULL_REPLACE` | `0` | `1` = full PUT-replace last resort, only for plans over `REORDER_MAX_MOVES` |
| `PLAYLIST_ITEMS_ENDPOINT` | `auto` | Spotify playlist-items endpoint: `tracks` (deprecated `/playlists/{id}/tracks`), `items` (`/playlists/{id}/items`), or `auto` = start with `/tracks` and, on a 404/410 (endpoint removed), switch to `/items` for the rest of the process and retry once |

**Run mode, sweep and recovery:**

| Variable | Default | Effect |
| --- | --- | --- |
| `RUN_MODE` | `live` | `live` (normal tick), `sweep` (force today's sweep now), `recover` (requires `RECOVER_FROM`), `retry` (work the retry queue now, including historic entries; not combinable with `RECOVER_FROM`) |
| `SWEEP_AFTER_HOUR_PT` / `SWEEP_AFTER_MIN_PT` | `10` / `5` | Earliest sweep time (PT) |
| `SWEEP_CATCHUP` | `0` | `1` = on a forced sweep (`RUN_MODE=sweep`), also run the 7-day catch-up (otherwise Mondays only) |
| `RECOVER_FROM` | *(empty)* | First show day to replay (`YYYY-MM-DD`); setting it enables recovery |
| `RECOVER_TO` | *(empty)* | Last show day; empty = previous weekday |
| `RECOVER_MAX_DAYS` | `30` | Max show days per recovery run |
| `RECOVER_CANARY` | `0` | `1` = perform one real insertion, verify its position, stop (recovery and `RUN_MODE=retry`) |
| `RETRY_MAX` | `40` | Max due retry-queue entries re-matched per pass (every normal tick and `RUN_MODE=retry`) |

**Matching:**

| Variable | Default | Effect |
| --- | --- | --- |
| `MB_ASSIST` | `1` | `0` = disable the MusicBrainz identity/ISRC/alias layers (Spotify-only matching) |

**Backfill & timing:**

| Variable | Default | Effect |
| --- | --- | --- |
| `BACKFILL_START_DATE` | `2025-01-01` | Oldest date for the one-time backfill |
| `BACKFILL_END_DATE` | *(empty)* | Empty = today (PT) |
| `FORCE_BACKFILL_ONCE` | `0` | `1` = re-run backfill even if already done |
| `REORDER_AFTER_HOUR_PT` / `REORDER_AFTER_MIN_PT` | `10` / `20` | Earliest drift-check time (PT) |
| `DEDUPE_AFTER_HOUR_PT` / `DEDUPE_AFTER_MIN_PT` | `10` / `25` | Earliest dedupe time (PT) |

**Email (SMTP):**

| Variable | Default | Effect |
| --- | --- | --- |
| `SMTP_HOST` | *(empty)* | SMTP server |
| `SMTP_PORT` | `587` | SMTP port |
| `SMTP_USERNAME` / `SMTP_PASSWORD` | *(empty)* | SMTP credentials |
| `MAIL_FROM` / `MAIL_TO` | *(empty)* | Sender and recipient |
| `MAIL_SUBJECT_PREFIX` | `KEXP — John` | Subject prefix for all emails |

**Debug:**

| Variable | Default | Effect |
| --- | --- | --- |
| `JR_DEBUG` | `0` | `1` = verbose logs |
| `JR_SKIP_HOST_CHECK` | `0` | `1` = skip the per-show John-Richards host check |
| `EMAIL_TEST_MODE` | `0` | `1` = email path testing (ignores the once-a-day gate) |

---

## Deployment

Runs via GitHub Actions (`.github/workflows/kexp.yml`) on a `*/10 * * * *` cron;
the script itself gates to 7–10 AM PT, Mon–Fri, and emails once per day after
10:10 AM PT. Secrets are supplied as repository secrets. The `concurrency` group
serialises runs (GitHub keeps at most one pending run per group, replacing an older
pending one), the job has a 60-minute timeout, and the playlist cache is kept in the
Actions cache (restored by prefix, saved under a content-hash key so an unchanged file is
not re-uploaded every tick). Each run commits any changes to `docs/feed.xml` and `data/` (ledger,
release-date cache, anomalies, coverage, recovery and retry plans, the retry queue and owner
overrides, near misses, MusicBrainz match cache, pending-output journal), pulling
with rebase and retrying the push up to 3 times so a racing run cannot lose state. The
commit and artifact steps also run after a failed or timed-out script, so checkpointed
progress survives; the job still reports the failure, and a manual dry run stages only
`data/recovery_plan.json` and `data/retry_plan.json`. **Run workflow** (manual
dispatch) offers `mode` (`live`, `sweep`, `recover`, `retry`), `recover_from`,
`recover_to`, `recover_max_days`, `retry_max` (default `40`), `canary` and `dry_run` (default
on). A separate `tests.yml` runs the pytest suite on every push and pull request.

**Safe steps for the retry queue** (Actions → Run workflow):

1. `mode = retry`, `dry_run` ticked. Read `data/retry_plan.json` (committed, and uploaded as
   an artifact): check the `would_add` entries are the right songs and that `review`/`none`
   ones are not. Nothing else changes. Fix any bad match with `data/match_overrides.json`.
2. `mode = retry`, `canary` ticked, `dry_run` unticked. Exactly one verified insertion;
   confirm it landed at its release-date position.
3. `mode = retry`, both unticked, with `retry_max` set to a bounded batch (default `40`).
   Repeat while `due_remaining` in `data/retry_plan.json` is above `0`. The first such real
   run releases the historic (seeded) entries to the ordinary ticks.

"""Lyrics from LRCLIB (lrclib.net), the open lyrics database: synced (LRC)
where it has them, else plain."""
from __future__ import annotations

import json
import os
import re
import time
import urllib.parse

from backbone.log import log, quietly
from backtrack import tuning as tune
from backtrack.feed import fetch

_API = "https://lrclib.net/api"
_DURATION_SLACK_S = 2          # LRCLIB matches a recording by its length to within this
_RETRIES = (1.0, 3.0)          # LRCLIB answers 503 now and then: waits before asking again
_FEATURING = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|with)\s+.*$", re.IGNORECASE)


def _quiet(progress: float, message: str | None = None) -> None:
    """A progress report nobody shows."""


def _ask(endpoint: str, report=_quiet, **params):
    """LRCLIB's answer, asked again after a server error (5xx), saying so
    through `report` (progress, message)."""
    url = f"{_API}/{endpoint}?{urllib.parse.urlencode(params)}"
    for wait in (*_RETRIES, None):
        try:
            return json.loads(fetch(url, timeout=tune.LYRICS_FETCH_TIMEOUT_S))
        except OSError as exc:
            if wait is None or not str(exc).startswith('5'):
                raise
            log.info("LRCLIB %s: %s, asking again in %gs", endpoint, exc, wait)
            report(None, f"LRCLIB is busy: asking again in {wait:g}s")
            time.sleep(wait)


def candidates(title: str, artist: str, album: str, duration: float, report=_quiet) -> list[dict]:
    """Every LRCLIB record that may be this recording, best first: the exact
    match for its details, and what a search by title and main artist (no
    "feat. …") finds. Those within _DURATION_SLACK_S of its length come
    first, synced before plain, then the closest. `report(progress,
    message)` hears how far it's got. Raises OSError when LRCLIB can't be
    reached."""
    found = []
    report(0.0, "Asking LRCLIB for this recording")
    try:
        found.append(_ask('get', report, track_name=title, artist_name=artist, album_name=album,
                          duration=round(duration)))
    except OSError as exc:
        if not str(exc).startswith('404'):
            raise
    report(0.5, "Searching LRCLIB for other versions")
    found += _ask('search', report, track_name=title, artist_name=_FEATURING.sub('', artist))
    report(1.0)
    unique = list({r.get('id', i): r for i, r in enumerate(found)}.values())
    return sorted(unique, key=lambda r: (not near(r, duration), not r.get('syncedLyrics'),
                                         abs((r.get('duration') or 0) - duration)))


def near(record: dict, duration: float) -> bool:
    """Whether a record is as long as the track, near enough to be the same recording."""
    return abs((record.get('duration') or 0) - duration) <= _DURATION_SLACK_S


def find(title: str, artist: str, album: str, duration: float) -> dict | None:
    """The best candidate, when it's as long as the track (near); else None."""
    best = next(iter(candidates(title, artist, album, duration)), None)
    return best if best and near(best, duration) else None


def rows(record: dict | None) -> list[tuple[str, int | None]]:
    """A record's lyrics as (text, ms) rows: timed when it has them synced,
    else untimed; [] for an instrumental or nothing."""
    from backtrack.lyrics.formats import parse_lrc_text
    if not record or record.get('instrumental'):
        return []
    if record.get('syncedLyrics'):
        return [(text, ms) for text, ms in parse_lrc_text(record['syncedLyrics']) if text]
    return [(line.strip(), None) for line in (record.get('plainLyrics') or '').splitlines() if line.strip()]


def choose(path: str) -> bool:
    """Pick the track's lyrics from LRCLIB's candidates (candidates), each
    previewed with its timings, and write the one picked in as the track's
    only lyrics. Whether they changed."""
    from backbone import prompt, ui
    from backtrack.lyrics import files as lyric_files
    from backtrack.music_library import get_metadata, library_entry

    e = library_entry(path) or get_metadata(path)
    if not (e.get('title') and e.get('artist') and e.get('duration')):
        ui.show_error("this track needs a title, artist and length to look up")
        return False
    try:
        found = ui.run_with_progress(
            lambda report: candidates(e['title'], e['artist'], e.get('album') or '', e['duration'], report),
            "Asking LRCLIB", after=0)
    except OSError as exc:
        log.warning("LRCLIB lookup for %s failed: %s", path, exc)
        ui.show_error(f"LRCLIB couldn't be asked: {exc}")
        return False
    found = [r for r in found if rows(r)]
    if not found:
        ui.show_status("LRCLIB has no lyrics for this track.")
        return False

    def label(r: dict) -> list:
        off = (r.get('duration') or 0) - e['duration']
        named = [r.get('trackName', '')] if (r.get('trackName') or '').casefold() != e['title'].casefold() else []
        return [" · ".join(x for x in (*named, r.get('artistName', ''), r.get('albumName', '')) if x),
                "synced" if r.get('syncedLyrics') else "plain",
                f"{off:+.0f}s" if abs(off) >= 0.5 else "same length"]

    def preview(i: int):
        lines = [f"{ui.format_time(ms // 1000):>5}  {text}" if ms is not None else text for text, ms in rows(found[i])]
        return prompt.Preview(contents_title="Lyrics", contents=lines, want=max(map(ui.visual_len, lines), default=0))

    picked = prompt.select(f"Lyrics for {e['title']}:",
                           choices=[prompt.Choice(title=label(r)[0], value=i, cells=label(r))
                                    for i, r in enumerate(found)],
                           header=prompt.PanelTitle("Lyrics online", "LRCLIB"), preview=preview,
                           columns=[prompt.Column(style='primary', flex=True), prompt.Column(style='dynamic-dim'),
                                    prompt.Column(style='dynamic-dim', pin=True)])
    if picked is None:
        return False
    tag, count = lyric_files.write_rows(path, rows(found[picked]), alone=True)
    ui.show_status(f"{'Synced' if found[picked].get('syncedLyrics') else 'Plain'} lyrics in: "
                   f"{ui.plural(count, 'line')}." if tag else "Nothing usable in those lyrics.")
    return bool(tag)


def fetch_one(path: str, force: bool = False, write: bool = True) -> tuple[bool, str, str, dict]:
    """Look a track up on LRCLIB and write the best match in as its only
    lyrics (`write` False: only look). (ok, status, line, details): status
    'has lyrics' (left alone unless `force`), 'untagged', 'error', 'none',
    'synced' or 'plain'; line says so (the caller adds which track);
    details has the lines, and the tag written."""
    from backtrack.lyrics import files as lyric_files
    from backtrack.music_library import get_metadata, library_entry

    if not force and lyric_files.track_lyrics(path)[0]:
        return True, 'has lyrics', "Already has lyrics", {}
    e = library_entry(path) or get_metadata(path)
    if not (e.get('title') and e.get('artist') and e.get('duration')):
        return True, 'untagged', "No title, artist or length to look up", {}
    try:
        found = rows(find(e['title'], e['artist'], e.get('album') or '', e['duration']))
    except OSError as exc:
        log.warning("LRCLIB lookup for %s failed: %s", path, exc)
        return False, 'error', f"LRCLIB couldn't be asked ({exc})", {'error': str(exc)}
    if not found:
        return True, 'none', "None found", {}
    status = 'synced' if found[0][1] is not None else 'plain'
    if not write:
        return True, status, f"Would write {len(found)} {status} lines", {'lines': len(found)}
    tag, count = lyric_files.write_rows(path, found, alone=True)
    return True, status, f"{status.capitalize()}, {count} lines", {'tag': tag, 'lines': count}


def failure_log():
    """The file of tracks whose lookups still fail after every try: a line
    each, when, path and why, tab-separated."""
    from backtrack.config import CONFIG_DIR
    return CONFIG_DIR / "lyrics_failed.log"


def failures() -> list[tuple[str, str, str]]:
    """The failure log's (when, path, why), oldest first; none without one."""
    try:
        text = failure_log().read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        log.warning("lyrics failure log unreadable: %s", exc)
        return []
    return [tuple(line.split("\t", 2)) for line in text.splitlines() if line.count("\t") >= 2]


def note_outcomes(outcomes: dict) -> None:
    """Keep the failure log to the tracks still failing: those that failed in
    `outcomes` (path: (ok, why)) put in, those that came right taken out. No
    file once none are left."""
    from backbone.files import write_text_atomic
    kept = {path: (when, path, why) for when, path, why in failures()}
    when = time.strftime("%Y-%m-%d %H:%M")
    for path, (ok, why) in outcomes.items():
        if ok:
            kept.pop(path, None)
        else:
            kept[path] = (when, path, why)
    try:
        if kept:
            write_text_atomic(failure_log(), "".join("\t".join(row) + "\n" for row in kept.values()))
        else:
            failure_log().unlink(missing_ok=True)
    except OSError as exc:
        log.warning("lyrics failure log not saved: %s", exc)


def start(paths: list, library: list | None = None, force: bool = False):
    """fetch_one on each of `paths` in the background: the job, in Activity,
    stoppable between tracks, one that fails tried again at the end (up to
    LYRICS_FETCH_TRIES), those failing still kept in failure_log. Each
    track's library entry is read again once its lyrics are in."""
    from backbone import tasks, ui
    from backtrack.music_library import refresh_library_entry

    outcomes: dict = {}

    def one(path: str) -> tuple[bool, str]:
        ok, status, line, _details = fetch_one(path, force)
        outcomes[path] = (ok, line)
        if library is not None and status in ('synced', 'plain'):
            with quietly():
                refresh_library_entry(library, path)
        return ok, f"{line}: {os.path.basename(path)}"

    def then(task) -> None:
        note_outcomes(outcomes)
        ui.show_status(f"Fetching lyrics: {ui.plural(task.done, 'track')}"
                       + (f", {task.failures} went wrong" if task.failures else "") + " (Activity has the details)")

    return tasks.each("Fetching lyrics", paths, one, name=os.path.basename, then=then,
                      tries=tune.LYRICS_FETCH_TRIES)

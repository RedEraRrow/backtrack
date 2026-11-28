"""Format-agnostic tag writer: the fields the bulk and CLI operations set (title,
artist, album_artist, album, track, disc, disc_subtitle, year), plus cover art,
for every kind of tag (ID3 on MP3/WAV/AIFF, MP4 atoms, Vorbis comments on
FLAC/Ogg/Opus), through the field table in tag_formats. A blank file gets fresh
tags; an unsupported format returns ``unsupported=True`` instead of raising.

Field semantics: ``track`` and ``disc`` are treated as single units that carry
their totals. "Fill blanks only" means a field is written only when its tag is
currently absent/empty, unless ``overwrite`` is set.
"""
from __future__ import annotations

import copy
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass, field

from backtrack.id3 import tag_registry as _reg
from backtrack.id3.tag_formats import (compilation_flag, delete, embedded_cover, field_of_frame, has_home,
                                       is_mp3, kind as format_kind, load_id3, open_tags, pair, picture_mime,
                                       save_id3, set_compilation, set_pair, set_picture, set_text, texts)
from backbone.log import log, quietly

# The fields this writer understands (track/disc carry their totals). The
# compilation flag is not a user field: it rides along when a compilation is
# detected and the album artist is written.
FIELDS = ('title', 'artist', 'album_artist', 'album', 'track', 'disc',
          'disc_subtitle', 'year')

# base field → the sort field that orders it. Sort-order tags ride with their
# base field when the 'sort' pseudo-field is applied; the caller supplies the
# sort string as values['<base>_sort'] and the writer just stores it. Derived
# from the canonical table in tag_registry; `auto` marks a sort tag as one an
# ordinary write should produce.
_SORT_MAP = {t.field: field_of_frame(t.frame) for t in _reg.SORT_TAGS if t.auto}


# --- taking a write back -------------------------------------------------------
#
# Writing a tag, and renaming the file it sits in, are the things this app
# does that it can't offer to undo by re-reading the file afterwards, so what
# the file held and the name it went under are kept before the write lands. A whole tag block rather than the fields being written: every
# editor here saves a tag object, not a field list (the ID3 screen saves a
# mutagen ID3, the key/value screen a VComment or MP4Tags), and one snapshot
# per file serves all of them, covers and odd frames included.
#
# ponytail: the snapshots live in this process only, and a cover is held whole,
# so the cap below is what keeps a long session's memory in hand. A journal on
# disk, or per-field diffs, if either ever matters.

_UNDO_EDITS = 10               # user actions that can still be taken back
_UNDO_FILES = 100              # files held across all of them


@dataclass
class Edit:
    """One thing the user did, and what every file it touched held before it:
    the tags it held, the name it went under, or both."""
    what: str
    when: float = field(default_factory=time.time)
    before: dict = field(default_factory=dict)       # path → its tags as they were
    moves: dict = field(default_factory=dict)        # path now → the path it was renamed from
    stamp: dict = field(default_factory=dict)        # path now → its mtime once the edit was done

    @property
    def files(self) -> int:
        """How many files it took in, written to or renamed."""
        return len(set(self.before) | set(self.moves.values()))

    @property
    def at(self) -> dict:
        """Where each file is now, keyed by the path it had when it was noted."""
        return {was: now for now, was in self.moves.items()}


_journal: list[Edit] = []      # oldest first
_open: list[Edit] = []         # the action being recorded, while one is


@contextmanager
def undoable(what: str):
    """Record every tag write and rename inside as one thing the user can take
    back, called `what` ("Set copyright on 12 files"). Nested uses join the action
    already open rather than starting one of their own, so a bulk run is one
    entry however many layers it goes through. An action that wrote nothing
    leaves no entry."""
    if _open:
        yield _open[-1]
        return
    edit = Edit(what)
    _open.append(edit)
    try:
        yield edit
    finally:
        _open.pop()
        if edit.before or edit.moves:
            # What each file looked like once this was done, so undo can tell
            # a file nothing has touched since from one something has. A file
            # the action renamed as well is stamped where it ended up.
            at = edit.at
            for path in {at.get(p, p) for p in edit.before} | set(edit.moves):
                try:
                    edit.stamp[path] = os.path.getmtime(path)
                except OSError:
                    pass
            _journal.append(edit)
            _prune()


def note(path: str) -> None:
    """Keep what `path` holds now, before something writes to it. Only the
    first note of a file within one action counts: the state to go back to is
    the one before the action started. Does nothing outside `undoable`, and
    a file whose tags can't be read is left out rather than promised."""
    if not _open or path in _open[-1].before:
        return
    try:
        tags, _save = open_tags(path)
        _open[-1].before[path] = copy.deepcopy(tags)
    except Exception as exc:                 # noqa: BLE001 (never let this stop a write)
        log.info("no undo kept for %s: %s", path, exc)


def note_moves(moves: dict) -> None:
    """Keep where renamed files came from, `moves` being each file's old path →
    the one it has now, so the rename goes back with the rest of the action.
    Does nothing outside `undoable`, and a file renamed twice within one action
    is remembered from the name it had when the action started. One call's
    moves all happen at once — two files can swap names — so they are chained
    onto what is already kept, not onto each other."""
    if not _open:
        return
    kept = _open[-1].moves
    kept.update({new: kept.pop(old, old) for old, new in moves.items()})


def _prune() -> None:
    """Drop the oldest entries until the journal is back inside its caps. The
    file cap counts the tag snapshots, which are what hold the memory: a
    remembered rename is two paths. The newest entry is kept whatever its
    size, so the last thing the user did can always be taken back — a big
    edit is the one they most want back, not the one to forget first."""
    while len(_journal) > _UNDO_EDITS or (
            len(_journal) > 1 and sum(len(e.before) for e in _journal) > _UNDO_FILES):
        _journal.pop(0)


def history() -> list[Edit]:
    """What can still be taken back, newest first."""
    return list(reversed(_journal))


def forget() -> None:
    """Drop the journal (a library rescan, a test)."""
    _journal.clear()


def _untouched(edit: Edit, key: str, path: str) -> bool:
    """True unless something has written to `path` since the edit was made.
    `key` is where the file was when the edit finished, which is what was
    stamped; after a rename is taken back that is no longer where it lives."""
    stamp = edit.stamp.get(key)
    try:
        return stamp is None or os.path.getmtime(path) == stamp
    except OSError:
        return False


def _undo_moves(edit: Edit) -> tuple[set, list[str]]:
    """Put renamed files back under the names they had, through the same
    two-phase rename that moved them, so the files beside them, their plays,
    their book positions and the saved queue all follow them back. A name that
    is taken again is left alone rather than written over. Returns (the paths
    put back, the ones that couldn't be), and forgets the moves it undid so a
    second try only takes on what is left."""
    from backtrack.id3.bulk_ops import rename_files
    from backtrack.music_library import live_library
    going = {now: was for now, was in edit.moves.items() if _untouched(edit, now, now)}
    failed = []
    for now in edit.moves:
        if now not in going:
            log.warning("%s has changed since: left under its new name", now)
            failed.append(now)
    pairs = []
    for now, was in going.items():
        # A name taken again is left alone, unless what holds it is on its way
        # out in this same undo: that is the swap the two-phase rename is for.
        if os.path.exists(was) and was not in going:
            log.warning("%s is taken again: %s left under its new name", was, now)
            failed.append(now)
        else:
            pairs.append((now, was))
    if not pairs:
        return set(), failed
    bad: list[str] = []

    def _note(kind, change, _text) -> None:
        if kind == 'error':
            bad.append(change.path)

    rename_files(pairs, live_library() or [], on_event=_note)   # no sync running: no entries to follow
    for now, _was in pairs:
        if now not in bad:
            edit.moves.pop(now, None)
    failed += bad
    return {was for now, was in pairs if now not in bad}, failed


def undo(edit: Edit) -> tuple[int, list[str]]:
    """Put every file in `edit` back as it was — under the name it had, holding
    the tags it held — and bring the library's entry for each one up to date.
    Returns (files put back, the paths that couldn't be), and the entry is kept
    when any of them couldn't, so it can be tried again once whatever stopped
    it is out of the way.

    A file something else has written to since is left alone rather than
    rolled back over: undo takes back this app's edit, not someone else's.
    """
    from backtrack.music_library import live_library, refresh_library_entry
    at = edit.at
    # Names first: the snapshots below are keyed by the path each file had
    # before the action, which is where it lives again once this is done.
    done, failed = _undo_moves(edit) if edit.moves else (set(), [])
    for path, snap in edit.before.items():
        try:
            if not _untouched(edit, at.get(path, path), path):
                log.warning("%s has changed since: left as it is", path)
                failed.append(path)
                continue
            tags, save = open_tags(path)
            tags.clear()
            for key in snap.keys():
                tags[key] = snap[key]
            save()
            done.add(path)
        except Exception as exc:             # noqa: BLE001 (one unwritable file isn't the rest)
            log.warning("couldn't put %s back: %s", path, exc)
            failed.append(path)
            continue
        try:
            refresh_library_entry(live_library(), path)
        except Exception as exc:             # noqa: BLE001 (the sync picks it up anyway)
            log.info("library entry not refreshed for %s: %s", path, exc)
    if not failed and edit in _journal:
        _journal.remove(edit)
    return len(done), failed


def _is_placeholder(value) -> bool:
    """A name the app derives rather than stores (see id3.tag_handler)."""
    from backtrack.id3.tag_handler import is_placeholder_name
    return is_placeholder_name(value)


@dataclass
class WriteResult:
    written: list[str] = field(default_factory=list)          # fields actually written
    skipped_existing: list[str] = field(default_factory=list)  # chosen but already had a value
    error: str | None = None
    unsupported: bool = False
    skipped_format: bool = False   # e.g. an MP4 cover that isn't JPEG/PNG
    skipped_placeholder: list[str] = field(default_factory=list)  # derived-only names

    @property
    def changed(self) -> bool:
        """True if any field was actually written."""
        return bool(self.written)


def is_writable(path: str) -> bool:
    """True if the path's format keeps tags this writer can set. Raw .aac (ADTS)
    plays and scans, but has nowhere to keep them."""
    return format_kind(path) != 'unsupported'


def writable_fields(path: str) -> set:
    """Fields that can actually be written for this file's format: MP4 has no
    standard disc-subtitle atom, so the plan/preview mustn't claim that write."""
    kind = format_kind(path)
    return {f for f in FIELDS if has_home(kind, f)} if kind != 'unsupported' else set()


def _num(v) -> str:
    """A track or disc number as written. A fractional disc ('1.5', kept by
    reflow on purpose) stays as it is."""
    f = float(v)
    return str(int(f)) if f.is_integer() else str(f)


# ---------------------------------------------------------------------------
# Reading current field presence (to honour fill-blanks-only)
# ---------------------------------------------------------------------------

def _present(tags) -> dict[str, bool]:
    """Which fields already have a non-empty value in these tags, keyed by field name."""
    out = {f: bool(texts(tags, f)) for f in FIELDS if f not in ('track', 'disc')}
    for f in ('track', 'disc'):
        p = pair(tags, f)
        out[f] = bool(p and p[0] and p[0] != '0')
    out['compilation'] = compilation_flag(tags)
    return out


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def present_fields(path: str) -> dict[str, bool]:
    """Which of :data:`FIELDS` already have a non-empty value on disk.

    Used to build the preview (write vs skip) without modifying the file.
    Returns all-False if the file can't be read or isn't writable.
    """
    with quietly():
        return _present(open_tags(path)[0])
    return {f: False for f in FIELDS}


def read_number_pairs(path: str) -> dict:
    """The track/disc numbering currently stored in the file itself.

    Returns ``{'track', 'total_tracks', 'disc', 'total_discs'}`` as strings, with
    ``''`` for anything absent.  Read from disk rather than the library cache,
    because the cache is exactly what is stale in the case that matters most:
    a disc you have just renumbered by hand, before the next re-scan.  The disc
    value keeps any fraction (``'1.5'``), which is how a disc gets parked between
    two others ahead of a reflow.
    """
    out = {'track': '', 'total_tracks': '', 'disc': '', 'total_discs': ''}
    with quietly():
        tags = open_tags(path)[0]
        for f, tot in (('track', 'total_tracks'), ('disc', 'total_discs')):
            if (p := pair(tags, f)) is not None:
                out[f], out[tot] = p
    return out


def write_fields(path: str, values: dict, apply_fields, overwrite: bool = False) -> WriteResult:
    """Write the chosen fields to ``path``.

    ``values`` is a parser dict keyed by :data:`FIELDS` (plus ``total_tracks``,
    ``total_discs``, ``compilation`` and ``'<base>_sort'``).
    ``apply_fields`` is the subset of :data:`FIELDS` the user opted into.
    Only fields with a derived value are written; existing values are preserved
    unless ``overwrite`` is True.
    """
    kind = format_kind(path)
    if kind == 'unsupported':
        return WriteResult(unsupported=True)

    apply_fields = set(apply_fields)
    res = WriteResult()

    try:
        tags, save = open_tags(path)
        present = _present(tags)

        for f in FIELDS:
            if f not in apply_fields or not has_home(kind, f):
                continue                    # e.g. no MP4 disc-subtitle atom
            val = values.get(f)
            if val is None or (isinstance(val, str) and not val.strip()):
                continue                    # nothing derived for this field
            if f in ('artist', 'album_artist', 'composer') and _is_placeholder(val):
                # "Various Artists" and friends are derived by the app, not stored.
                res.skipped_placeholder.append(f)
                continue
            if present.get(f) and not overwrite:
                res.skipped_existing.append(f)
                continue
            if f in ('track', 'disc'):
                total = values.get(f'total_{f}s')
                set_pair(tags, f, _num(val), _num(total) if total else '')
            else:
                set_text(tags, f, [str(val)])
            res.written.append(f)

        # Compilation flag rides along with the album artist when detected.
        if values.get('compilation') and 'album_artist' in apply_fields:
            if overwrite or not present.get('compilation'):
                set_compilation(tags, True)
                res.written.append('compilation')

        # Sort-order tags ride with a base field *actually written* this run, so
        # the sort string always matches the value we wrote (not a skipped one).
        if 'sort' in apply_fields:
            written_now = set(res.written)
            for base, sort_field in _SORT_MAP.items():
                sval = values.get(f'{base}_sort')
                if base in written_now and sval:   # none needed for e.g. "Radiohead"
                    set_text(tags, sort_field, [str(sval)])
                    res.written.append(f'{base}_sort')

        if res.written:
            note(path)                  # what the file holds, before the save lands
            save()                      # ID3 is v2.4 iff a multi-value frame is present
    except Exception as e:                  # never let one bad file abort a bulk run
        return WriteResult(error=str(e))

    return res


def clear_fields(path: str, fields) -> WriteResult:
    """Remove the chosen fields from ``path`` entirely, whatever its kind.

    `write_fields` can only *set* a value (it skips anything empty), so removing
    a tag needs its own path. Fields already absent aren't reported as written, so
    a no-op file isn't rewritten.
    """
    if format_kind(path) == 'unsupported':
        return WriteResult(unsupported=True)

    res = WriteResult()
    try:
        tags, save = open_tags(path)
        res.written = [f for f in fields if delete(tags, f)]
        if res.written:
            note(path)
            save()
    except Exception as e:                  # never let one bad file abort a bulk run
        return WriteResult(error=str(e))

    return res


def write_replaygain(path: str, gain_db: float, peak: float) -> None:
    """Store a track's ReplayGain (gain in dB, linear peak) where its kind keeps
    it; ID3 also gets an RVA2 frame, which players that ignore the text read."""
    note(path)
    tags, save = open_tags(path)
    set_text(tags, 'replaygain_track_gain', [f"{gain_db:+.2f} dB"])
    set_text(tags, 'replaygain_track_peak', [f"{peak:.6f}"])
    if format_kind(path) == 'id3':
        from backtrack.id3.tag_handler import create_frame
        tags.delall('RVA2')
        if (rva2 := create_frame('RVA2', {'__rva2__': True, 'gain': gain_db})) is not None:
            tags.add(rva2)
    save()


def stale_length_tags(path: str) -> tuple[bool, bool]:
    """(has_tlen, has_stale_tdly) for path. MP3 only: nothing else has frames that go stale on a cut.

    TLEN (track length, ms) is suspect the instant a file is cut by any means,
    including outside backtrack. TDLY (playlist delay, ms) is equally suspect
    after a head cut, but a zero value still means "no delay" and isn't stale.
    """
    if not is_mp3(path):
        return (False, False)
    audio = load_id3(path)
    has_tlen = bool(audio.getall('TLEN'))
    has_tdly = any(t.text and str(t.text[0]) != '0' for t in audio.getall('TDLY'))
    return (has_tlen, has_tdly)


# ---------------------------------------------------------------------------
# Album art (APIC / covr), used by the per-file album-art bulk op
# ---------------------------------------------------------------------------

def has_cover(path: str) -> bool:
    """Whether the file already carries embedded album art. False on read errors
    so a bad file is treated as blank (and the fill-blanks preview offers to fill)."""
    return embedded_cover(path) is not None


def retype_cover(path: str, pic_type: int) -> WriteResult:
    """Set the *picture type* of the art already on ``path``, keeping the image.

    ID3 only (MP3/WAV/AIFF): MP4's ``covr`` atom has no picture-type field, so
    anything else comes back `unsupported`. Frames already carrying `pic_type`
    aren't rewritten, so a second run over the same files is a no-op.
    """
    if format_kind(path) != 'id3':
        return WriteResult(unsupported=True)

    res = WriteResult()
    try:
        from backtrack.id3.tag_handler import create_apic_frame
        audio = load_id3(path)
        frames = audio.getall('APIC')
        stale = [f for f in frames if int(getattr(f, 'type', 3)) != int(pic_type)]
        if not stale:
            return res
        note(path)
        for frame in stale:
            rebuilt = create_apic_frame(getattr(frame, 'data', b''),
                                        getattr(frame, 'mime', 'image/jpeg'),
                                        int(pic_type),
                                        getattr(frame, 'desc', '') or '')
            if rebuilt is None:
                return WriteResult(error='could not build the APIC frame')
            # Delete by the frame's own key: mutagen keys APIC by description.
            audio.delall(getattr(frame, 'HashKey', 'APIC'))
            audio.add(rebuilt)
            res.written.append('cover_type')
        save_id3(audio, path)
    except Exception as e:                         # never abort a bulk run
        return WriteResult(error=str(e))

    return res


def write_cover(path: str, data: bytes, mime: str, *, pic_type: int = 3,
                desc: str = '', overwrite: bool = False) -> WriteResult:
    """Embed ``data`` as album art on ``path`` (an ID3 APIC, an MP4 ``covr``, or
    a FLAC/Ogg picture), as its only cover.

    Honours fill-blanks: a file that already has art is left untouched unless
    ``overwrite`` is set (reported via ``skipped_existing``). MP4 ``covr`` only
    holds JPEG/PNG: anything else returns ``skipped_format=True`` rather than
    silently writing nothing.
    """
    kind = format_kind(path)
    if kind == 'unsupported':
        return WriteResult(unsupported=True)
    if not isinstance(data, bytes) or not data:
        return WriteResult(error='empty image data')

    res = WriteResult()
    try:
        if not overwrite and has_cover(path):
            res.skipped_existing.append('cover')
            return res

        note(path)                      # the art it had, before this one goes on
        if not set_picture(path, data, mime, pic_type, desc):
            return WriteResult(skipped_format=True)
    except Exception as e:
        return WriteResult(error=str(e))

    res.written.append('cover')
    return res


def remove_cover(path: str) -> WriteResult:
    """Remove every embedded picture from ``path``."""
    kind = format_kind(path)
    if kind == 'unsupported':
        return WriteResult(unsupported=True)
    if not has_cover(path):
        return WriteResult()
    try:
        note(path)
        set_picture(path, None)
    except Exception as e:
        return WriteResult(error=str(e))
    return WriteResult(written=['cover'])




def copy_tags(src: str, dst: str) -> None:
    """Every tag of `src` written to `dst`, whatever either's format (a
    re-encode's copy): each library field and number pair where the new kind
    has a home for it, the compilation flag, the people credited, the cover
    (the front one first), and the lyrics, synced kept synced. Between two
    files of one kind (FLAC → Opus), every raw tag besides, so what no field
    names (MusicBrainz ids, say) comes too."""
    from backtrack.id3.tag_formats import (PAIR_HOMES, TAG_HOMES, credits, embedded_pictures, kv_items,
                                           kv_set, set_credits, tags_kind)
    from backtrack.lyrics import files as lyric_files

    source, _ = open_tags(src)
    tags, save = open_tags(dst)
    k_src, k = tags_kind(source), tags_kind(tags)
    if k_src == k and k != 'id3':
        for key, values in kv_items(source):
            with quietly():
                kv_set(tags, key, values)
    elif k_src == k == 'id3':
        for frame in source.values():
            if frame.FrameID not in ('APIC', 'SYLT', 'USLT'):      # pictures and lyrics below
                tags.add(frame)
    for f in TAG_HOMES:
        if f != 'lyrics' and has_home(k, f) and (values := texts(source, f)):
            set_text(tags, f, values)
    for f in PAIR_HOMES:
        if has_home(k, f) and (p := pair(source, f)) is not None:
            set_pair(tags, f, *p)
    if compilation_flag(source):
        set_compilation(tags, True)
    if people := credits(source):
        set_credits(tags, people)
    save()

    pictures = sorted(embedded_pictures(src), key=lambda p: p[1] != 3)     # the front cover first
    if pictures:
        data, pic_type, desc = pictures[0]
        write_cover(dst, data, picture_mime(data), pic_type=pic_type, desc=desc, overwrite=True)
    rows, _source = lyric_files.track_lyrics(src)
    if rows:
        lyric_files.write_rows(dst, rows, alone=True)

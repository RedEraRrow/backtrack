"""The plan/apply core behind the bulk operations.

Every one of these operations has the same five steps: read the files, work out
what each one becomes, show it, write the ticked rows, say what happened.

This module owns the halves that are not a screen: a `plan_*` reads the files and
returns what each one would become, and `apply_changes` writes a plan. The bulk
menu supplies the preview between them; the CLI supplies flags. Neither owns the
logic, so they cannot disagree about what an operation does.

Per the house recipe (docs/DEVELOPER.md), the transforms themselves stay in the
pure modules: `bulk_pattern` for numbering, `filename_parser` for derivation,
`file_namer` for names, `cover_matcher` for art. This layer is the file I/O
either side of them.
"""
from __future__ import annotations

import functools
import os
from dataclasses import dataclass, field
from typing import Callable

import mutagen.id3
from mutagen.id3 import ID3

from backtrack import bulk_pattern as bp
from backtrack.id3 import tag_writer as tw
from backtrack.id3.tag_handler import apply_bulk_edit, load_id3, picture_type_name, save_id3
from backtrack.id3.tag_formats import (field_of_frame, has_home, kind as format_kind, open_tags,
                                       set_text, texts)
from backtrack.music_library import refresh_library_entry, first_text
from backbone import ui
from backbone.log import log, quietly


@dataclass
class Change:
    """What one file would become.

    `why` is the one-line reason shown in the preview ("disc 1/1 → -"); an empty
    `why` means this file is a candidate the operation leaves alone, which is
    still listed (unticked) so the selection is visibly complete rather than
    silently filtered. `fields` is the same decision as data, for `--json` and
    `--dry-run`.
    """
    path: str
    why: str = ""
    fields: dict = field(default_factory=dict)

    @property
    def changed(self) -> bool:
        """Whether this file would actually be written."""
        return bool(self.why)


@dataclass
class Plan:
    """Every candidate file for one operation, in the order it will be shown.

    `skipped` counts files the operation cannot touch at all (wrong format).
    `message` is set when the plan cannot proceed (no writable files, or nothing
    that needs changing) and carries the sentence to show instead of a preview.
    """
    changes: list[Change] = field(default_factory=list)
    skipped: int = 0
    message: str | None = None

    @property
    def changed(self) -> list[Change]:
        """The subset that would actually be written."""
        return [c for c in self.changes if c.changed]

    def __bool__(self) -> bool:
        """Truthy when there is something to preview."""
        return self.message is None and bool(self.changed)


@dataclass
class Applied:
    """What a run of `apply_changes` actually did.

    `kept` and `unsupported` come straight off `tag_writer.WriteResult`: a file
    that already had a value under fill-blanks, and one whose format cannot hold
    what was asked (an MP4 cover that isn't JPEG/PNG). Counted here rather than
    in each operation, because every operation that writes through `tag_writer`
    can produce them and most were quietly folding them into "written".
    """
    written: int = 0
    errors: int = 0
    skipped: int = 0
    kept: int = 0
    unsupported: int = 0
    stopped: bool = False          # the user stopped it part-way (ui.stop_asked)


def _gather(paths: list, reader: Callable[[str], dict],
            accepts: Callable[[str], bool]) -> tuple[list, int]:
    """Read every acceptable file into a song dict; count the rest as skipped.

    Numbering is always read from the files rather than the library cache: these
    operations are what you reach for right after hand-numbering a disc, when the
    cache has not caught up. A stale cache flattened a multi-disc selection into
    one group and wrote a single continuous run over every disc.
    """
    songs = []
    for p in ui.progress_iter(paths, "Reading tags", name=os.path.basename):
        if not accepts(p):
            continue
        try:
            songs.append(reader(p))
        except (OSError, mutagen.id3.ID3NoHeaderError):  # type: ignore[reportPrivateImportUsage]
            continue
    return songs, len(paths) - len(songs)


def _shows_progress(verb: str, count: Callable[..., int]):
    """A bulk writer that, given no `on_event` (the app's own screens; the CLI
    passes its own), shows a progress box over the screen, moved on as each
    file is done, so a long write is never a screen that just sits there.
    `count(*args, **kwargs)` is how many files the call will report on."""
    def wrap(fn):
        @functools.wraps(fn)
        def run(*args, on_event=None, **kwargs):
            total = count(*args, **kwargs) if on_event is None else 0
            if total < 2:
                return fn(*args, on_event=on_event, **kwargs)
            done = [0]

            from backbone import tasks
            job = tasks.start(verb, total, cancellable=True)

            def tick(_kind, change, _detail):
                done[0] += 1
                job.done, job.detail = done[0], os.path.basename(change.path)
                ui.print_inline_progress(f"{verb} · {os.path.basename(change.path)}", done[0] / total)
            ui.print_inline_progress(verb, 0.0)
            try:
                # Esc between files, so a long write is never a screen you
                # have to sit through; what it did write still counts.
                with ui.listening_for_stop():
                    return fn(*args, on_event=tick, job=job, **kwargs)
            finally:
                job.finish()
                ui.clear_inline_progress()
        return run
    return wrap


def _changes_count(plan, _library, _writer, *, selected=None, **_kw) -> int:
    sel = selected if selected is not None else {c.path for c in plan.changed}
    return sum(1 for c in plan.changes if c.path in sel)


@_shows_progress("Writing tags", _changes_count)
def apply_changes(plan: Plan, library: list, writer: Callable[[Change], object], *,
                  selected: set | None = None, what: str = "Bulk tag edit", job=None,
                  on_event: Callable[[str, Change, str], None] | None = None) -> Applied:
    """Write the selected changes, refreshing the library entry for each one.

    `writer` performs one file's write and returns a `tag_writer.WriteResult`, or
    None when it wrote by some other route (raising on failure). `selected`
    defaults to every changed file. `on_event` is called as
    `(kind, change, detail)` with kind `'written'`, `'skipped'` or `'error'`: it
    is how progress reaches a terminal and how `--json` emits one line per file.

    The whole run is one thing the user can take back (`tag_writer.undoable`),
    called `what` in Activity: every bulk operation writes through here, so
    none of them has to remember to.

    A failed library refresh is swallowed: the tag write already succeeded, and
    the background sync will pick the file up regardless.
    """
    sel = selected if selected is not None else {c.path for c in plan.changed}
    out = Applied(skipped=plan.skipped)
    with tw.undoable(f"{what} \u00b7 {ui.plural(len(sel), 'file')}"):
        return _apply_each(plan, library, writer, sel, out, on_event, job)


def _apply_each(plan: Plan, library: list, writer, sel: set, out: Applied, on_event, job) -> Applied:
    """apply_changes' loop, inside the undo entry it opened. Esc between files
    stops it: what it wrote stands, and the rest is left alone."""
    for change in plan.changes:
        if change.path not in sel:
            continue
        if ui.stop_asked(job):
            out.stopped = True
            break
        try:
            result = writer(change)
        except Exception as exc:
            out.errors += 1
            _emit(on_event, 'error', change, str(exc))
            continue
        failure = getattr(result, 'error', None)
        if failure:
            out.errors += 1
            _emit(on_event, 'error', change, str(failure))
        elif getattr(result, 'skipped_format', False):
            out.unsupported += 1
            _emit(on_event, 'unsupported', change, change.why)
        elif getattr(result, 'skipped_existing', None) and not getattr(result, 'written', None):
            out.kept += 1
            _emit(on_event, 'kept', change, change.why)
        elif getattr(result, 'written', True):
            out.written += 1
            with quietly():
                refresh_library_entry(library, change.path)
            _emit(on_event, 'written', change, change.why)
        else:
            _emit(on_event, 'skipped', change, change.why)
    return out


def _emit(on_event, kind: str, change: Change, detail: str) -> None:
    """Report one file's outcome, if anyone is listening."""
    if on_event is not None:
        on_event(kind, change, detail)


def summarise(applied: Applied, verb: str, noun: str = "file",
              skipped_note: str = "unsupported skipped",
              kept_note: str = "already set, so kept",
              unsupported_note: str = "skipped: the format can't hold it") -> str:
    """The one-line report every operation ends with: "Renumbered 12 files.
    2 unsupported skipped. 1 error."
    """
    from backbone import ui
    msg = f"{verb} {ui.plural(applied.written, noun)}."
    if applied.stopped:
        msg += " Stopped part-way."
    if applied.kept:
        msg += f" {applied.kept} {kept_note}."
    if applied.unsupported:
        msg += f" {applied.unsupported} {unsupported_note}."
    if applied.skipped:
        msg += f" {applied.skipped} {skipped_note}."
    if applied.errors:
        msg += f" {ui.plural(applied.errors, 'error')}."
    return msg


# ---------------------------------------------------------------------------
# The plans. Each reads the files, asks `bulk_pattern` what the numbering
# becomes, and describes the difference. No terminal output, no prompting.
# ---------------------------------------------------------------------------

def read_numbering(paths: list) -> tuple[list, int]:
    """Every writable file's stored track/disc numbering, in disc/track order.

    Returns `(ordered, skipped)`. Split from the plans because a preview screen
    re-plans every time it is shown: the numbering is read once, and changing
    the mode then costs no disc I/O.
    """
    songs, skipped = _gather(
        paths,
        lambda p: dict(tw.read_number_pairs(p), path=p),
        tw.is_writable)
    return bp.order_tracks(songs), skipped


def plan_renumber(ordered: list, skipped: int, mode: str) -> Plan:
    """Renumber track numbers continuously across the album or per disc.

    `mode` is 'continuous' or 'per_disc'. MP3 and MP4 both write.
    """
    if not ordered:
        return Plan(skipped=skipped, message="No taggable tracks to renumber.")

    numbering = bp.renumber_tracks(ordered, mode)
    changes = []
    for s in ordered:
        trk, total = numbering[s['path']]
        was = str(s.get('track', '') or '?')
        changes.append(Change(
            path=s['path'],
            why=f"{was} → {trk}/{total}",
            fields={'track': trk, 'total_tracks': total}))
    return Plan(changes=changes, skipped=skipped)


def plan_reflow(ordered: list, skipped: int, *, renumber: bool = True,
                disc_totals: bool = True, track_totals: bool = False) -> Plan:
    """Re-flow disc numbering onto a dense 1…N and fix the totals.

    Renumbering the distinct disc values handles an inserted `1.5`, a deleted
    disc and an appended one with the same rule. Rows the reflow leaves exactly
    as they were are listed with no `why`, so they stay visible but unticked.
    """
    if not ordered:
        return Plan(skipped=skipped, message="No taggable tracks to reflow.")

    runs = bp.disc_ranges(ordered)
    flowed = bp.reflow_discs(ordered, renumber=renumber,
                             disc_totals=disc_totals, track_totals=track_totals)

    def _old(s: dict, cur: str, tot: str) -> str:
        """The track's existing 'n/N' for a pair field, as stored."""
        raw = str(s.get(cur, '') or '').strip()
        if '/' in raw:
            return raw
        total = str(s.get(tot, '') or '').strip()
        return f"{raw or '?'}/{total}" if total else (raw or '?')

    def _new(f: dict, cur: str, tot: str) -> str:
        """The planned 'n/N' for a pair field."""
        return f"{f[cur]}/{f[tot]}" if tot in f else str(f[cur])

    changes = []
    for s in ordered:
        f = flowed[s['path']]
        bits = []
        d_old, d_new = _old(s, 'disc', 'total_discs'), _new(f, 'disc', 'total_discs')
        if d_old != d_new:
            bits.append(f"disc {d_old} → {d_new}")
        if track_totals:
            t_old, t_new = _old(s, 'track', 'total_tracks'), _new(f, 'track', 'total_tracks')
            if t_old != t_new:
                bits.append(f"track {t_old} → {t_new}")
        changes.append(Change(path=s['path'], why=' · '.join(bits), fields=f))

    plan = Plan(changes=changes, skipped=skipped)
    if not plan.changed:
        # Already dense with the right totals: say so, rather than showing an
        # all-unticked preview that ends in "No tracks selected".
        plan.message = (f"Disc numbering is already 1…{len(runs)} with matching "
                        "totals: nothing to do.")
    return plan


def plan_strip_single_disc(ordered: list, skipped: int) -> Plan:
    """Remove the disc number from tracks that are disc 1 of 1.

    A single-disc release doesn't need a disc tag: "1/1" is noise that shows up
    as a disc header in browse lists and in names derived from tags. A bare "1"
    with no total counts too, but only when nothing else in the selection sits on
    another disc: on a real multi-disc album an untotalled "1" is meaningful.
    """
    if not ordered:
        return Plan(skipped=skipped, message="No taggable tracks to change.")

    single_disc = not {str(s['disc']).strip() for s in ordered} - {'', '1'}

    changes = []
    for s in ordered:
        disc = str(s['disc']).strip()
        total = str(s['total_discs']).strip()
        if not disc:
            why = ""                                   # nothing to remove
        elif total == '1':
            why = f"disc {disc}/{total} → -"
        elif not total and disc == '1' and single_disc:
            why = "disc 1 → -"
        else:
            why = ""
        stored = disc + (f"/{total}" if total else "")
        changes.append(Change(
            path=s['path'], why=why,
            fields={'clear': ['disc'], 'was': stored} if why else {'keeps': stored}))

    plan = Plan(changes=changes, skipped=skipped)
    if not plan.changed:
        plan.message = "No tracks are disc 1 of 1, nothing to remove."
    return plan


def read_length_tags(paths: list) -> tuple[list, int]:
    """Every MP3's stale-length-tag state: `([{path, tags}], skipped)`."""
    return _gather(
        paths,
        lambda p: {'path': p, 'tags': tw.stale_length_tags(p)},
        lambda p: tw.is_mp3(p))


def plan_strip_length_tags(songs: list, skipped: int) -> Plan:
    """Remove stale TLEN (track length) and non-zero TDLY (playlist delay).

    Both hold millisecond values nothing recomputes once a file is cut by any
    means, including a trim done outside backtrack. MP3 only: neither frame has
    an MP4 analogue.
    """
    if not songs:
        return Plan(skipped=skipped, message="No MP3 tracks to check.")

    changes = []
    for s in songs:
        tlen, tdly = s['tags']
        stale = [name for name, present in (('TLEN', tlen), ('TDLY', tdly)) if present]
        changes.append(Change(path=s['path'], why=' · '.join(stale),
                              fields={'delete': stale}))

    plan = Plan(changes=changes, skipped=skipped)
    if not plan.changed:
        plan.message = "No stale TLEN/TDLY tags found."
    return plan


def strip_length_writer(change: Change) -> None:
    """Delete the stale frames named in a `plan_strip_length_tags` change.

    Not a `tag_writer` call: `write_fields` can only set a value, and these are
    raw ID3 frames with no cross-format equivalent.
    """
    audio = ID3(change.path)
    for frame in change.fields.get('delete', ()):
        apply_bulk_edit(audio, frame, 'delete')
    tw.note(change.path)                 # inside apply_changes' undo entry
    save_id3(audio, change.path)


def plan_import_lyrics(paths: list) -> Plan:
    """Each track's lyrics file beside it (`<name>.lrc`, else a subtitle or
    Whisper .json, else `.txt`: lyric_files.sidecar) read into its tags: timed lines as SYLT, the words alone as USLT.
    MP3, WAV and AIFF only (the lyrics frames are ID3's)."""
    from backtrack.lyrics import files as lyric_files
    tagged = [p for p in paths if tw.format_kind(p) == 'id3']
    changes = []
    for path in ui.progress_iter(tagged, "Looking for lyrics files", name=os.path.basename):
        source = lyric_files.sidecar(path)
        why = ""
        if source:
            with quietly():
                entries = [(t, ms) for t, ms in lyric_files.read_file(source) if t]
                if entries:
                    frame = 'SYLT' if any(ms is not None for _t, ms in entries) else 'USLT'
                    why = f"{os.path.basename(source)} → {frame} · {len(entries)} lines"
        changes.append(Change(path=path, why=why, fields={'from': source}))
    plan = Plan(changes=changes, skipped=len(paths) - len(tagged))
    if not tagged:
        plan.message = "Lyrics go into MP3, WAV or AIFF files, and there are none here."
    elif not plan.changed:
        plan.message = "No lyrics files beside these tracks (<name>.lrc, .vtt, .srt, .json, .ass or .txt)."
    return plan


def import_lyrics_writer(change: Change) -> None:
    """Read one `plan_import_lyrics` change's file into its track."""
    from backtrack.lyrics import files as lyric_files
    if not lyric_files.import_file(change.path, change.fields['from'])[0]:
        raise ValueError("nothing usable in the lyrics file")


def plan_export_lyrics(paths: list, fmt: str) -> Plan:
    """Each track's lyrics (SYLT, else USLT; any format's tags) written beside
    it as `<name>.<fmt>`."""
    from backtrack.lyrics import files as lyric_files
    changes = []
    for path in ui.progress_iter(paths, "Reading lyrics", name=os.path.basename):
        with quietly():
            rows, source = lyric_files.track_lyrics(path)
        why = ""
        if rows:
            target = os.path.splitext(path)[0] + f".{fmt}"
            why = (f"{len(rows)} {source} lines → {os.path.basename(target)}"
                   + (" (replaces it)" if os.path.exists(target) else ""))
        changes.append(Change(path=path, why=why, fields={'format': fmt}))
    plan = Plan(changes=changes)
    if not plan.changed:
        plan.message = "None of these tracks has lyrics."
    return plan


def export_lyrics_writer(change: Change) -> None:
    """Write one `plan_export_lyrics` change's lyrics file."""
    from backtrack.lyrics import files as lyric_files
    if not lyric_files.export_file(change.path, change.fields['format'])[0]:
        raise ValueError("no lyrics to write")


def read_picture_types(paths: list) -> tuple[list, int]:
    """Every MP3 in `paths` that has embedded art, with the types it carries.

    Read on its own because the picture-type picker's header shows what is
    already in the selection ("Other ×495 · Cover (front) ×411") before asking
    what to change it to, so the read happens before the question, not after.
    """
    art = []
    for path in ui.progress_iter(paths, "Reading covers", name=os.path.basename):
        if tw.format_kind(path) != 'id3':
            continue
        try:
            tags = load_id3(path)
        except (OSError, ValueError, mutagen.MutagenError):  # type: ignore[reportPrivateImportUsage]
            continue
        frames = [tags[k] for k in tags if k.startswith('APIC')]
        if frames:
            art.append({'path': path,
                        'types': [int(getattr(f, 'type', 3)) for f in frames]})
    return art, len(paths) - len(art)


def plan_set_picture_type(art: list, skipped: int, pic_type: int) -> Plan:
    """Retype embedded art without touching the image itself.

    Rippers routinely tag a front cover as "Other" (type 0), which anything
    looking specifically for a front cover then misses. MP3 only: MP4's `covr`
    atom has no type field.
    """
    _name = picture_type_name
    if not art:
        return Plan(skipped=skipped,
                    message="No MP3/WAV/AIFF files with embedded art in this selection.")

    changes = []
    for a in art:
        stale = [t for t in a['types'] if t != pic_type]
        was = ' · '.join(_name(t) for t in a['types'])
        changes.append(Change(
            path=a['path'],
            why=f"{was} → {_name(pic_type)}" if stale else "",
            fields={'picture_type': pic_type, 'was': a['types']}))

    plan = Plan(changes=changes, skipped=skipped)
    if not plan.changed:
        plan.message = f"Every image is already {_name(pic_type)}."
    return plan


def position_rows(plan: Plan) -> list[tuple[int, str, str]]:
    """`(position, basename, why)` per change: the preview's three columns.

    Shared so the bulk menu's table and the CLI's table cannot drift apart in
    what they show or the order they show it in.
    """
    return [(i + 1, os.path.basename(c.path), c.why)
            for i, c in enumerate(plan.changes)]


# ---------------------------------------------------------------------------
# Derivation. `filename_parser` does the parsing; these decide what of it is
# actually written, which is the half the preview and the CLI both need.
# ---------------------------------------------------------------------------

def _num_pair(num, total) -> str:
    """Format a "num/total" string, or just "num" when total is falsy."""
    return f"{num}/{total}" if total else f"{num}"


def _sort_value(base_id: str, raw: str) -> str | None:
    """Top smart sort-order candidate for a value, or None when none is needed.

    Reuses the sort engine (name-inversion for artists, article-move for
    album/title). "Various Artists" sorts as itself, so no tag is generated.
    """
    from backtrack.id3.tag_handler import is_placeholder_name
    if not raw or is_placeholder_name(raw):
        return None                     # derived names sort as themselves
    from backtrack.id3.browser import _sort_candidates
    cands = _sort_candidates(base_id, str(raw))
    return cands[0] if cands else None


def sort_base() -> list[tuple[str, str]]:
    """base field -> sort frame id, for the fields a derive run produces.

    The `auto` rows of the canonical table, so composer (never derived from a
    filename) is not among them.
    """
    from backtrack.id3 import tag_registry as _reg
    return [(t.field, t.frame) for t in _reg.SORT_TAGS if t.auto]


def augment_sort(vals: dict, apply_fields: set) -> dict:
    """Add '<base>_sort' entries for the derived fields being written."""
    for base, frame in sort_base():
        if base in apply_fields and vals.get(base):
            sv = _sort_value(frame, str(vals[base]))
            if sv:
                vals[f'{base}_sort'] = sv
    return vals


def plan_write(derived, apply_fields: set, overwrite: bool,
               present: dict, path: str) -> dict:
    """Fields that would actually be written for one file: {field: value_str}.

    Honours fill-blanks (skip fields already present unless overwrite), only
    includes fields with a derived value, and only fields the file's *format*
    can store (so the preview never claims a write it can't perform, e.g. disc
    subtitle on MP4). Pure: used for the preview and tests.
    """
    supported = tw.writable_fields(path)
    d = derived.as_dict()
    planned: dict = {}
    for f in tw.FIELDS:
        if f not in apply_fields or f not in supported:
            continue
        val = d.get(f)
        if val is None or (isinstance(val, str) and not val.strip()):
            continue
        if present.get(f) and not overwrite:
            continue
        if f == 'track':
            planned[f] = _num_pair(d['track'], d.get('total_tracks'))
        elif f == 'disc':
            planned[f] = _num_pair(d['disc'], d.get('total_discs'))
        else:
            planned[f] = str(val)
    return planned


def plan_derive(paths: list, apply_fields: set, *, overwrite: bool = False,
                template: str | None = None, regex: str | None = None,
                regex_base: str | None = None) -> tuple[Plan, dict]:
    """Derive tags from file and folder names for every writable file.

    Returns `(plan, derived)`: the plan drives the preview and the write, and
    the raw `derived` mapping is kept because the detail view shows what was
    parsed, including the fields the plan then declines to write.
    """
    from backtrack.id3 import filename_parser as fp

    writable = [p for p in paths if tw.is_writable(p)]
    skipped = len(paths) - len(writable)
    if not writable:
        return Plan(skipped=skipped, message="No taggable tracks to derive from."), {}

    derived = fp.derive_all(writable, template=template, regex=regex,
                            regex_base=regex_base)
    present = {p: tw.present_fields(p) for p in writable}
    changes = []
    for p in writable:
        planned = plan_write(derived[p], apply_fields, overwrite, present[p], p)
        changes.append(Change(
            path=p,
            why=' · '.join(f"{f}={v}" for f, v in planned.items()),
            fields=planned))

    plan = Plan(changes=changes, skipped=skipped)
    if not plan.changed:
        plan.message = ("Nothing to write: selected fields are already set "
                        "(try Overwrite).")
    return plan, derived


def derive_writer(derived: dict, apply_fields: set, overwrite: bool) -> Callable:
    """A writer for `apply_changes` that writes one file's whole derivation.

    The full derived value set is written rather than the planned subset, so
    `tag_writer` keeps its own fill-blanks and placeholder handling; the plan is
    what decides whether the file is offered at all.
    """
    def _write(change: Change):
        """Write one derived file, adding sort orders when they were asked for."""
        vals = derived[change.path].as_dict()
        if 'sort' in apply_fields:
            augment_sort(vals, apply_fields)
        return tw.write_fields(change.path, vals, apply_fields, overwrite=overwrite)
    return _write


# ---------------------------------------------------------------------------
# Writes that are not a `tag_writer` field set: renaming the file itself, art,
# and raw ID3 frames.
# ---------------------------------------------------------------------------

@_shows_progress("Renaming", lambda pairs, *_a, **_k: len(pairs))
def rename_files(pairs: list, library: list, *, job=None,
                 on_event: Callable[[str, Change, str], None] | None = None) -> Applied:
    """Rename `(old, new)` pairs collision-safely, keeping the library in step.

    Two phases, because a target can be another selected file's current name:
    every source moves to a unique temp name first, then each temp to its final
    name. A failure in phase two rolls that one file back rather than leaving it
    parked under a dot-name. What is kept by path follows each file: the files
    beside it under its name, its plays, its book position, the saved queue.
    """
    import tempfile

    out = Applied()
    staged: list[tuple[str, str, str]] = []
    moves: dict[str, str] = {}
    for orig, final in pairs:
        # Esc stops it here, in the staging phase, where nothing is half-done:
        # what has been staged still goes on to its final name below. Between
        # the two phases there is no safe place to stop, so it isn't offered.
        if ui.stop_asked(job):
            out.stopped = True
            break
        try:
            fd, tmp = tempfile.mkstemp(prefix='.rn_', dir=os.path.dirname(orig),
                                       suffix=os.path.splitext(orig)[1])
            os.close(fd)
            os.replace(orig, tmp)
            staged.append((orig, tmp, final))
        except OSError as exc:
            out.errors += 1
            _emit(on_event, 'error', Change(path=orig), str(exc))

    for orig, tmp, final in staged:
        try:
            os.replace(tmp, final)
        except OSError as exc:
            out.errors += 1
            _emit(on_event, 'error', Change(path=orig), str(exc))
            try:
                os.replace(tmp, orig)   # roll this one back
            except OSError:
                pass
            continue
        out.written += 1
        for track in library:
            if track.get('path') == orig:
                track['path'] = final
                break
        with quietly():
            refresh_library_entry(library, final)
        _emit(on_event, 'written', Change(path=orig, why=os.path.basename(final)),
              os.path.basename(final))
        moves[orig] = final
    tw.note_moves(moves)
    _carry_sidecars(moves)
    from backtrack import books, history
    from backtrack.playback.session import repoint_saved_queue
    history.repoint(moves)
    books.repoint(moves)
    repoint_saved_queue(moves)
    return out


def _carry_sidecars(moves: dict) -> None:
    """Rename the files kept beside each renamed track under its name (its
    lyrics archive, .lrc, …) to its new name, never over another file."""
    for orig, final in moves.items():
        d, stem = os.path.dirname(orig), os.path.splitext(os.path.basename(orig))[0]
        new_stem = os.path.splitext(os.path.basename(final))[0]
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            base, ext = os.path.splitext(name)
            src, dst = os.path.join(d, name), os.path.join(os.path.dirname(final), new_stem + ext)
            if base != stem or src in moves or src in moves.values() or os.path.exists(dst):
                continue
            try:
                os.rename(src, dst)
            except OSError as exc:
                log.warning("couldn't rename %s beside its renamed track: %s", name, exc)


@_shows_progress("Embedding covers", lambda covers, *_a, selected=None, **_k: sum(
    1 for p, image in covers.items() if image and (selected is None or p in selected)))
def apply_covers(covers: dict, library: list, *, overwrite: bool = False,
                 selected: set | None = None, job=None,
                 on_event: Callable[[str, Change, str], None] | None = None) -> Applied:
    """Embed `{track path: image path}`, reading each image at most once.

    An album's tracks nearly all share one cover, so the read is cached; without
    it a 40-track album would decode the same JPEG 40 times.
    """
    from backtrack.id3 import cover_matcher as cm

    out = Applied()
    cache: dict[str, tuple | None] = {}
    for path, image in covers.items():
        if not image or (selected is not None and path not in selected):
            continue
        if ui.stop_asked(job):
            out.stopped = True
            break
        if image not in cache:
            cache[image] = cm.read_image(image)
        read = cache[image]
        change = Change(path=path, why=os.path.basename(image),
                        fields={'cover': image})
        if not read:
            out.errors += 1
            _emit(on_event, 'error', change, f"could not read {image}")
            continue
        data, mime = read
        result = tw.write_cover(path, data, mime, pic_type=3, desc='',
                                overwrite=overwrite)
        if result.skipped_format:
            out.unsupported += 1
            _emit(on_event, 'unsupported', change, "cover needs JPEG/PNG")
        elif result.skipped_existing:
            out.kept += 1
            _emit(on_event, 'kept', change, "already has art")
        elif result.error:
            out.errors += 1
            _emit(on_event, 'error', change, str(result.error))
        elif result.written:
            out.written += 1
            with quietly():
                refresh_library_entry(library, path)
            _emit(on_event, 'written', change, os.path.basename(image))
    return out


@_shows_progress("Writing tags", lambda per_path, *_a, **_k: len(per_path))
def apply_frame_writes(per_path: dict, library: list, *,
                       overwrite: bool = True, job=None,
                       on_event: Callable[[str, Change, str], None] | None = None) -> Applied:
    """Write raw frames: `{path: [(frame_id, value), …]}`, named by their ID3
    frame but written wherever the file keeps that field.

    The shared tail of *Assign by range/schedule* and *Apply sort orders*, which
    both replace whole frames rather than writing a `tag_writer` field. Under
    fill-blanks a frame that already holds text is left alone. An MP3 takes any
    frame; another format takes the ones tag_formats has a home for (a sort
    order, a title) and quietly keeps the rest for the MP3s.
    """
    from backtrack.id3.tag_handler import create_frame

    out = Applied()
    with tw.undoable(f"Wrote tags \u00b7 {ui.plural(len(per_path), 'file')}"):
        return _frame_writes(per_path, library, overwrite, on_event, create_frame, out, job)


def _frame_writes(per_path: dict, library: list, overwrite: bool, on_event, create_frame,
                  out: Applied, job) -> Applied:
    """apply_frame_writes' loop, inside the undo entry it opened. Esc between
    files stops it; what it wrote stands."""
    for path, writes in per_path.items():
        if ui.stop_asked(job):
            out.stopped = True
            break
        change = Change(path=path,
                        why=' · '.join(f"{fid}={val}" for fid, val in writes),
                        fields={fid: val for fid, val in writes})
        try:
            k = format_kind(path)
            tags, save = open_tags(path)
            changed = False
            for frame_id, value in writes:
                field = field_of_frame(frame_id)
                if k == 'id3':
                    if not overwrite and first_text(tags.get(frame_id)):
                        continue
                    frame = create_frame(frame_id, value)
                    if frame is None:
                        continue
                    tags.delall(frame_id)
                    tags.add(frame)
                else:
                    if field is None or not has_home(k, field):
                        continue              # nowhere in this file to put it
                    if not overwrite and texts(tags, field):
                        continue
                    set_text(tags, field, [value])
                changed = True
            if not changed:
                out.kept += 1
                _emit(on_event, 'kept', change, change.why)
                continue
            tw.note(path)
            save()
        except Exception as exc:
            out.errors += 1
            _emit(on_event, 'error', change, str(exc))
            continue
        out.written += 1
        with quietly():
            refresh_library_entry(library, path)
        _emit(on_event, 'written', change, change.why)
    return out

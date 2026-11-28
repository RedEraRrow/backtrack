"""The activity centre: the jobs running (backbone.tasks), how far each has got,
and the last few that finished, each with its log; above them, while either
has anything in, what has gone wrong this session and the log kept on disk of
tracks whose lyrics lookups failed; and the edits of this session that can
still be taken back."""
from __future__ import annotations

import functools
import os
import time

from backbone import keys, prompt, tasks, ui
from backbone.prompt import core as pc
from backbone.prompt import disable_mouse, enable_mouse
from backbone.ui import Colors as C

keys.define("activity", "Activity", [
    ("stop", ("x", "DELETE", "BACKSPACE"),
     "stop the job highlighted, take back the edit, or clear the failure log"),
], within=("list", "global"))

_MARKS = {"done": "✓", "failed": "✘", "cancelled": "–"}


class _Problems(tasks.Task):
    """What has gone wrong this session, shown as a finished job: its log the
    warnings and errors, newest first."""


class _Kept(tasks.Task):
    """A failure log kept on disk, shown as a finished job: its lines the log,
    its path the detail."""


class _Undoable(tasks.Task):
    """An edit that can still be taken back, shown as a finished job: its log
    the files it touched, a renamed one under both names, `edit` the entry
    itself (tag_writer.Edit)."""
    edit = None


def _undoable() -> list:
    """This session's edits, newest first, while they can still be undone."""
    from backtrack.id3 import tag_writer as tw
    out = []
    for e in tw.history():
        moved = set(e.moves.values())
        rows = [(True, f"{os.path.basename(was)} \u2192 {os.path.basename(now)}")
                for now, was in e.moves.items()]
        rows += [(True, os.path.basename(p)) for p in e.before if p not in moved]
        job = _Undoable(e.what, state="done", started=e.when, ended=e.when, log=rows)
        job.edit = e
        out.append(job)
    return out


@functools.lru_cache(maxsize=2)
def _problem_log(_count: int, last: float) -> _Problems:
    """Built per (count, newest), so the panel has the same object to compare
    against while nothing more goes wrong."""
    from backbone.log import problems
    lines = problems()
    rows = [(False, f"{time.strftime('%H:%M:%S', time.localtime(when))}  "
                    f"{'' if level == 'WARNING' else level.lower() + ': '}{msg}"
                    f"{f'  \u00d7{times}' if times > 1 else ''}")
            for when, level, msg, times in reversed(lines)]
    return _Problems("What has gone wrong", state="failed", log=rows,
                     started=lines[0][0] if lines else last, ended=last)


def _problems() -> list:
    """The warnings and errors so far, while there are any."""
    from backbone.log import problems
    lines = problems()
    return [_problem_log(len(lines), lines[-1][0])] if lines else []


@functools.lru_cache(maxsize=2)
def _kept_log(path: str, mtime: float) -> _Kept:
    from backtrack.lyrics import online
    rows = [(False, f"{track}: {why} ({when})") for when, track, why in online.failures()]
    return _Kept("Lyrics lookups that failed", state="failed", log=rows, detail=path, started=mtime, ended=mtime)


def _kept() -> list:
    """The failure log, while there is one: it stays listed until every track
    in it comes right or it's cleared."""
    from backtrack.lyrics import online
    path = str(online.failure_log())
    try:
        return [_kept_log(path, os.path.getmtime(path))]
    except OSError:
        return []


def _ago(t: float) -> str:
    s = max(0, int(time.time() - t))
    return "just now" if s < 60 else f"{s // 60} min ago" if s < 3600 else f"{s // 3600} h ago"


def _took(t: tasks.Task) -> str:
    s = int((t.ended or time.time()) - t.started)
    return f"{s}s" if s < 60 else f"{s // 60}m {s % 60:02d}s"


def _row(t: tasks.Task, width: int, chosen: bool) -> str:
    """One job: running, its beacon, count, bar and the item it's on;
    finished, how it ended, what failed, when and how long it took."""
    if isinstance(t, _Problems):
        line = (f"✘ {t.title}  {C.DIM}{ui.plural(len(t.log), 'line')}"
                f" · last {_ago(t.ended)}{C.RESET}")
    elif isinstance(t, _Kept):
        line = (f"✘ {t.title}  {C.DIM}{ui.plural(len(t.log), 'track')} · updated {_ago(t.ended)}"
                f" · {os.path.basename(t.detail)}{C.RESET}")
    elif isinstance(t, _Undoable):
        line = (f"↶ {t.title}  {C.DIM}{ui.plural(len(t.log), 'file')} · {_ago(t.ended)}"
                f" · can be taken back{C.RESET}")
    elif t.running:
        count = f"{t.done}%" if t.percent else f"{t.done}/{t.total}" if t.total else ""
        bar = ui.get_progress_bar(t.progress(), 16) if t.total else ""
        line = f"{ui.pulse_circle()} {t.title}  {C.DIM}{count}{C.RESET}  {bar}  {C.DIM}{t.detail}{C.RESET}"
    else:
        failed = f" · {t.failures} failed" if t.failures else ""
        line = (f"{_MARKS.get(t.state, ' ')} {t.title}  {C.DIM}{t.state}{failed} · {_ago(t.ended)}"
                f" · took {_took(t)}{C.RESET}")
    line = ui.truncate_text(line, width)
    return ui.on_bar(line, width, C.BAR) if chosen else line


def _show_log(t: tasks.Task) -> None:
    """A job's log, a line per item, failures marked: to read, then close."""
    lines = [f"{'✓' if ok else '✘'} {line}" for ok, line in t.log] or ["Nothing logged."]
    about = (t.detail if isinstance(t, _Kept) else
             f"{ui.plural(len(t.log), 'line')} · last {_ago(t.ended)}" if isinstance(t, _Problems) else
             f"{ui.plural(len(t.log), 'file')} · {_ago(t.ended)}" if isinstance(t, _Undoable) else
             f"{t.state} · took {_took(t)}")
    prompt.show_lines(t.title, lines, about)


def _undo(job) -> None:
    """Put the files of one edit back as they were, once the user says so."""
    from backtrack.id3 import tag_writer as tw
    e = job.edit
    back = ("the names and the tags they had" if e.before and e.moves else
            "the names they had" if e.moves else "what they held before")
    if not prompt.confirm(f"Take back \u201c{job.title}\u201d? "
                          f"{ui.plural(len(job.log), 'file')} go back to {back}."):
        return
    done, failed = tw.undo(job.edit)
    if failed:
        ui.show_error(f"put {ui.plural(done, 'file')} back; "
                      f"{ui.plural(len(failed), 'file')} couldn't be written")
    else:
        ui.show_status(f"Put {ui.plural(done, 'file')} back.")


def activity_centre() -> None:
    """A live panel of jobs, running and recent. Opens from Settings or by
    clicking the status-bar ● beacon. ↑ ↓ pick a job, ↵ opens its log, x
    stops a running one that can stop; Esc / b / q close it."""
    import sys
    from backbone.terminal_input import raw_mode, get_key_non_blocking

    hint_cells: dict = {}
    w = pc._Widget(sys.stdin.fileno())
    at = 0

    def _draw(listed: list) -> None:
        width = ui.get_terminal_width() - 2 * ui.MARGIN_H - 6
        running = sum(t.running for t in listed)
        body = [f"  {C.DIM}{running} running{C.RESET}" if running else f"  {C.DIM}Nothing running right now.{C.RESET}", ""]
        body += [f"  {_row(t, width, i == at)}" for i, t in enumerate(listed)]
        pairs = [(keys.label("list.up", "list.down"), "move"), (keys.label("list.choose", first=True), "log")]
        if listed and listed[at].running and listed[at].cancellable:
            pairs.append((keys.label("activity.stop", first=True), "stop"))
        elif listed and isinstance(listed[at], _Undoable):
            pairs.append((keys.label("activity.stop", first=True), "undo"))
        elif listed and isinstance(listed[at], (_Kept, _Problems)):
            pairs.append((keys.label("activity.stop", first=True), "clear"))
        pairs.append((keys.label("list.back", most=2), "back"))
        lines, _dx = prompt.boxed_chrome(body, "Activity", pairs, hint_cells, help_key=True)
        w.render(lines)

    with raw_mode(sys.stdin):
        enable_mouse()
        try:
            last = None
            pc.screen_takeover_next()           # paint over the screen before, no flash
            while True:
                listed = _problems() + _kept() + _undoable() + tasks.recent()
                at = max(0, min(at, len(listed) - 1))
                if ui.consume_resize():
                    ui.clear_screen()
                    w.anchor_reset()
                    last = None
                # Re-key on the pulse frame only while active, so an idle panel is static.
                frame = int(time.time() * 6) if ui.has_background_tasks() else int(time.time() / 30)
                sig = (tuple((t.title, t.state, t.done, t.detail, len(t.log)) for t in listed), at, frame)
                if sig != last:
                    _draw(listed)
                    last = sig
                key = get_key_non_blocking()
                if key:
                    # Transport keys and clicks (on the hints or the now-playing box)
                    # act here, like every other screen; a clicked `esc/b`
                    # comes back as its key.
                    _ch = prompt.consume_chrome(key, hint_cells)
                    if _ch in (prompt.CHROME_HANDLED, prompt.CHROME_REDRAW):
                        if _ch is prompt.CHROME_REDRAW:
                            w.anchor_reset()
                        last = None                     # repaint
                        continue
                    if _ch is not None:
                        key = _ch
                    elif key.startswith('MOUSE_CLICK:'):
                        key = ''
                    act = keys.action(key, 'activity') or keys.action(key, 'list')
                    if act in ('list.back', 'list.quit'):
                        break
                    if act == 'list.up':
                        at = max(0, at - 1)
                    elif act == 'list.down':
                        at = min(len(listed) - 1, at + 1)
                    elif act == 'list.choose' and listed:
                        _show_log(listed[at])
                        pc.screen_takeover_next()
                        w.anchor_reset()
                        last = None
                    elif act == 'activity.stop' and listed and isinstance(listed[at], _Undoable):
                        _undo(listed[at])
                        pc.screen_takeover_next()
                        w.anchor_reset()
                        last = None
                    elif act == 'activity.stop' and listed and isinstance(listed[at], _Problems):
                        if prompt.confirm(f"Clear {ui.plural(len(listed[at].log), 'line')}"
                                          " of warnings and errors?"):
                            from backbone.log import forget_problems
                            forget_problems()
                        pc.screen_takeover_next()
                        w.anchor_reset()
                        last = None
                    elif act == 'activity.stop' and listed and isinstance(listed[at], _Kept):
                        if prompt.confirm(f"Clear the list of {ui.plural(len(listed[at].log), 'track')}"
                                          " whose lyrics lookups failed?"):
                            from backtrack.lyrics import online
                            online.note_outcomes({p: (True, "") for _w, p, _y in online.failures()})
                        pc.screen_takeover_next()
                        w.anchor_reset()
                        last = None
                    elif act == 'activity.stop' and listed and listed[at].running and listed[at].cancellable:
                        listed[at].cancel()
                        ui.show_status(f"Stopping {listed[at].title} after the file it's on.")
                pc._wait_for_keypress(0.08)             # the shared tick: the miniplayer when too small
        finally:
            disable_mouse()                 # the app's screen keeps it on (ui.enter_alt_screen)
            sys.stdout.flush()
    ui.clear_screen()

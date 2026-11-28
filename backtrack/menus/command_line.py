"""The `:` command line: any `backtrack` command, run on this window's library
and session. One line of output is a toast; more opens in a list to read."""
from __future__ import annotations

import os
from contextlib import nullcontext

from backbone import output as out
from backbone import prompt, ui
from backbone.log import log

_HISTORY_KEPT = 200          # commands remembered between runs, newest last


def _history_file():
    from backtrack.config import CONFIG_DIR
    return CONFIG_DIR / "command_history"


def _history() -> list[str]:
    """The commands run before, oldest first (none when there's no file yet)."""
    try:
        return _history_file().read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    except OSError as exc:
        log.warning("command history unreadable: %s", exc)
        return []


def _remember(line: str) -> None:
    """Add a command to the history (not again straight after itself), best effort."""
    from backbone.files import write_text_atomic
    kept = [h for h in _history() if h]
    if kept[-1:] != [line]:
        kept.append(line)
    try:
        write_text_atomic(_history_file(), "\n".join(kept[-_HISTORY_KEPT:]) + "\n")
    except OSError as exc:
        log.warning("command history not saved: %s", exc)


def _complete_path(word: str) -> list[str]:
    """Tab on a word that is a path (starts with /, ~ or ., or has a / in
    it): the files and folders it could be, a folder with its / on."""
    if not word.startswith(('/', '~', '.')) and '/' not in word:
        return []
    return [m + os.sep if os.path.isdir(m) else m for m in prompt.path_completions(word)]


def command_line(library_ref: list, around=None) -> bool:
    """Ask for a command in a box over the screen, run it, show what it said.
    Returns whether that opened a screen (more than a line to show), which
    opens inside `around()` (the player steps out of view for it)."""
    from backtrack import cli
    line = prompt.overlay_text("backtrack command", hint="↵ run · ⇥ path · ↑↓ history · esc",
                               placeholder="track list --artist Eagles", complete=_complete_path, history=_history())
    if not line or not line.strip():
        return False
    _remember(line.strip())
    code, text = cli.run_in_app(line, library_ref[0])
    if code != out.OK:
        log.info("command line: %r exited %s", line, out.code_name(code))
    lines = [l.rstrip() for l in text.rstrip().splitlines()]
    if len(lines) <= 1:
        said = lines[0].strip() if lines else ""
        if said or code == out.OK:
            ui.show_status(said or "Done.")
        else:
            ui.show_error(f"the command exited {out.code_name(code)}")
        return False
    with (around or nullcontext)():
        prompt.select("", choices=[prompt.Choice(title=l or " ", value=i) for i, l in enumerate(lines)],
                      header=prompt.PanelTitle(f": {line.strip()}",
                                               None if code == out.OK else f"exited {out.code_name(code)}"),
                      choose_label="Close")
    return True

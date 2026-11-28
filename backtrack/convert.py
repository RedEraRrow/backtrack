"""Re-encoding: tracks made again in another format beside them, the originals
left as they are. ffmpeg encodes the audio alone (no tags, no cover stream);
then the tags, cover and lyrics are written afresh the new format's own way
(tag_writer.copy_tags). A job runs in the background, in Activity
(backbone.tasks), and can be stopped between files."""
from __future__ import annotations

import functools
import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from backbone import tasks
from backbone.log import log
from backtrack import tuning as tune


@dataclass(frozen=True)
class Format:
    label: str
    ext: str
    encoders: tuple                # ffmpeg encoders, best first: the first this ffmpeg has is used
    args: tuple = ()
    lossless: bool = False


# Bit depth for PCM: 24-bit sources stay 24-bit (pcm_*24*), the rest 16.
FORMATS = {
    'flac':      Format("FLAC", ".flac", ("flac",), ("-compression_level", "8"), lossless=True),
    'alac':      Format("ALAC (Apple Lossless, .m4a)", ".m4a", ("alac",), lossless=True),
    'wav':       Format("WAV", ".wav", ("pcm_s16le",), lossless=True),
    'aiff':      Format("AIFF", ".aiff", ("pcm_s16be",), lossless=True),
    'mp3-v0':    Format("MP3 V0 (VBR, about 245 kbps)", ".mp3", ("libmp3lame",), ("-q:a", "0")),
    'mp3-320':   Format("MP3 320 kbps", ".mp3", ("libmp3lame",), ("-b:a", "320k")),
    'aac-256':   Format("AAC 256 kbps (.m4a)", ".m4a", ("aac_at", "libfdk_aac", "aac"), ("-b:a", "256k")),
    'opus-160':  Format("Opus 160 kbps", ".opus", ("libopus",), ("-b:a", "160k")),
    'vorbis-q6': Format("Ogg Vorbis q6 (about 192 kbps)", ".ogg", ("libvorbis",), ("-q:a", "6")),
}
_LOSSLESS_SOURCES = ('.flac', '.wav', '.aif', '.aiff', '.alac')


def _ffmpeg() -> str | None:
    from backtrack.trim.engine import FFMPEG_PATH
    return FFMPEG_PATH


@functools.cache
def _encoders() -> frozenset:
    """The audio encoders this ffmpeg has."""
    ffmpeg = _ffmpeg()
    if not ffmpeg:
        return frozenset()
    try:
        out = subprocess.run([ffmpeg, '-hide_banner', '-encoders'], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("couldn't list ffmpeg's encoders: %s", exc)
        return frozenset()
    return frozenset(line.split()[1] for line in out.splitlines() if line.strip().startswith('A') and len(line.split()) > 1)


def available() -> dict:
    """FORMATS this ffmpeg can make, by name."""
    have = _encoders()
    return {name: f for name, f in FORMATS.items() if any(e in have for e in f.encoders)}


def is_lossless(path: str) -> bool:
    """Whether a file holds lossless audio (by its codec, for an .m4a)."""
    ext = os.path.splitext(path)[1].lower()
    if ext == '.m4a':
        from backtrack.music_library import library_entry
        return 'ALAC' in str((library_entry(path) or {}).get('format') or '').upper()
    return ext in _LOSSLESS_SOURCES


def target(path: str, fmt: Format) -> str:
    return os.path.splitext(path)[0] + fmt.ext


def _command(src: str, out: str, fmt: Format) -> list:
    """ffmpeg's command: the first audio stream alone, no tags, `fmt`'s encoder."""
    encoder = next(e for e in fmt.encoders if e in _encoders())
    if encoder.startswith('pcm_'):
        from backtrack.music_library import library_entry
        if int((library_entry(src) or {}).get('bit_depth') or 16) > 16:
            encoder = encoder.replace('16', '24')
    return [_ffmpeg(), '-nostdin', '-hide_banner', '-v', 'error', '-y', '-i', src,
            '-map', '0:a:0', '-map_metadata', '-1', '-c:a', encoder, *fmt.args, out]


def convert_one(src: str, fmt: Format) -> tuple[bool, str]:
    """`src` made again as `fmt` beside it: (whether it worked, a line saying
    what happened). Written to a temporary file first and moved into place
    only once encoded and tagged; one there already is never replaced."""
    dst, name = target(src, fmt), os.path.basename(src)
    if dst == src:
        return False, f"{name}: it's already {fmt.ext}"
    if os.path.exists(dst):
        return False, f"{name}: {os.path.basename(dst)} is there already"
    tmp = os.path.splitext(dst)[0] + '.part' + fmt.ext
    try:
        done = subprocess.run(_command(src, tmp, fmt), capture_output=True, text=True)
        if done.returncode:
            raise RuntimeError(done.stderr.strip()[-300:] or f"ffmpeg exited {done.returncode}")
        from backtrack.id3.tag_writer import copy_tags
        copy_tags(src, tmp)
        os.replace(tmp, dst)
    except Exception as exc:                 # noqa: BLE001 (one bad file never stops the rest)
        log.warning("convert %s to %s failed: %s", src, fmt.label, exc)
        if os.path.exists(tmp):
            os.remove(tmp)
        return False, f"{name}: {exc}"
    return True, f"{name} → {os.path.basename(dst)}"


def run(paths: list, fmt: Format, task: tasks.Task) -> None:
    """Convert each of `paths`, a few at once, moving `task` on and logging
    each; files not yet started are left when it's asked to stop."""
    lock = threading.Lock()

    def one(path: str) -> None:
        if task.cancelled:
            return
        task.at(os.path.basename(path))
        ok, line = convert_one(path, fmt)
        with lock:
            task.record(ok, line)
            task.step(os.path.basename(path))

    with ThreadPoolExecutor(max_workers=tune.CONVERT_AT_ONCE) as pool:
        list(pool.map(one, paths))


def start(paths: list, fmt: Format, library: list | None = None) -> tasks.Task:
    """Convert in the background: the job, in Activity. When it ends, the
    library looks for the new files."""
    def then(task: tasks.Task) -> None:
        if library is not None:
            from backtrack.music_library import start_background_sync
            start_background_sync(library)
        from backbone import ui
        ui.show_status(f"{task.title}: {task.done - task.failures} made"
                       + (f", {task.failures} not" if task.failures else "") + " (Activity has the details)")

    return tasks.in_background(f"Converting to {fmt.label.split(' (')[0]}", lambda task: run(paths, fmt, task),
                               total=len(paths), cancellable=True, then=then)


def convert_op(paths: list, library: list, header) -> None:
    """The bulk editor's Convert: pick a format, see what will be made, and
    start it in the background (Activity follows it)."""
    from backbone import prompt, ui
    formats = available()
    if not formats:
        ui.show_error("this ffmpeg can't make any of the formats offered")
        return
    name = prompt.select("Make each track again as:",
                         choices=[prompt.Choice(title=f.label, value=n, cells=[f.label, "lossless" if f.lossless else "lossy"])
                                  for n, f in formats.items()],
                         header=header("Convert"),
                         columns=[prompt.Column(style='primary', flex=True), prompt.Column(style='dynamic-dim')])
    if not name:
        return
    fmt = formats[name]
    todo = [p for p in paths if target(p, fmt) != p and not os.path.exists(target(p, fmt))]
    if not todo:
        ui.show_status(f"Nothing to make: each track is {fmt.ext} or has one beside it already.")
        return
    lossy = sum(not is_lossless(p) for p in todo)
    notes = []
    if len(todo) < len(paths):
        notes.append(f"{len(paths) - len(todo)} skipped, being {fmt.ext} already or having one beside them")
    if lossy and fmt.lossless:
        notes.append(f"{lossy} {'is' if lossy == 1 else 'are'} lossy: a lossless copy is only bigger, not better")
    elif lossy:
        notes.append(f"{lossy} lossy already: each lossy re-encode loses a little more")
    note = f" ({'; '.join(notes)})" if notes else ""
    if not prompt.confirm(f"Make {ui.plural(len(todo), 'track')} as {fmt.label} beside the originals?{note}"):
        return
    start(todo, fmt, library)
    ui.show_status("Converting in the background: Activity shows how it's going.")

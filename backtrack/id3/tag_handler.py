"""ID3 frame creation, value prompts and the cover picker, plus apply_bulk_edit:
the one set/rename/delete every bulk path shares (apply_bulk_operation_to_files
is the CLI's file loop around it)."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Callable, Optional
from mutagen.id3 import ID3
from mutagen.id3._frames import USLT, TXXX, WXXX, COMM  # type: ignore[reportPrivateImportUsage]
from mutagen.id3._frames import APIC, EQU2, RVA2, POPM, PCNT, RBUF
from mutagen.id3._frames import Frame  # type: ignore[reportPrivateImportUsage]

from backtrack.id3.tag_registry import (TAG_REGISTRY, parse_composite_tag_id, get_tag_info, get_tag_category,
                                        get_preferred_tag_name)
from backtrack.id3.tag_formats import load_id3, picture_mime, save_id3  # noqa: F401 (re-exported)
from backtrack.id3.languages import CODES, LANGUAGES
from backtrack.music_library import refresh_library_entry, format_value_list

import functools
import mutagen.id3
import os
import re
import time
from backbone import keys, prompt, ui
from backtrack.config import setting
from backbone.log import quietly



_EXT_TO_MIME: dict[str, str] = {
    '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
    '.png': 'image/png', '.gif': 'image/gif',
    '.bmp': 'image/bmp', '.webp': 'image/webp',
}


keys.define("tags", "Tag editor", [
    ("add", ("a",), "add a tag, or a person"),
    ("trim", ("t",), "trim the audio"),
    ("lyrics", ("L",), "find this track's lyrics online"),
    ("details", ("d",), "the row's details: description, cover, preview"),
], within=("list", "global"))


def _prompt_for_image_file() -> bytes | None:
    """Prompt for an image path and return its raw bytes, or None if cancelled/unreadable."""
    img_path = prompt.path("Path to image:")
    if not img_path or not os.path.isfile(img_path):
        return None

    try:
        with open(img_path, 'rb') as f:
            return f.read()
    except Exception:
        return None


# Sentinel returned by pick_nearby_cover when the user chooses "no art here".
CLEAR_COVER = object()

_COVER_PICK_COLUMNS = [
    prompt.Column(style='primary', flex=True),                          # image name
    prompt.Column(style='dynamic-dim', align='right', max_width=10, priority=1),  # size, drops first when narrow
    prompt.Column(style='dynamic-dim', align='right', pin=True),  # confidence / current (kept)
]


def _cover_size(path: str) -> str:
    """Human-readable file size ("N KB"/"N.N MB") for a cover image, or '' on error."""
    try:
        kb = os.path.getsize(path) / 1024
    except OSError:
        return ''
    return f"{kb/1024:.1f} MB" if kb >= 1024 else f"{kb:.0f} KB"


def cover_label(image_path: str, track_dir: str) -> str:
    """Image name, prefixed with its subfolder when it isn't beside the track."""
    d = os.path.dirname(os.path.abspath(image_path))
    if os.path.abspath(track_dir) != d:
        return f"{os.path.basename(d)}/{os.path.basename(image_path)}"
    return os.path.basename(image_path)


def pick_nearby_cover(file_path: str, *, tokens: dict | None = None,
                      images: list | None = None, current: str | None = None,
                      allow_none: bool = False, header=None,
                      title: str | None = None):
    """Ranked picker of cover images sitting next to ``file_path``.

    Lists the candidate images best-guess first (an exact name match, then a
    track-number match, then a title match), with a size and confidence hint,
    plus a "Type a path…" escape. Returns the chosen image *path*, ``None`` if
    cancelled, or :data:`CLEAR_COVER` when ``allow_none`` and the user picks
    "no art for this file". Falls straight through to a manual path prompt when
    there are no nearby images.
    """
    from backtrack.id3 import cover_matcher as cm
    from backtrack.id3 import file_namer as fnm

    track_dir = os.path.dirname(os.path.abspath(file_path))
    if tokens is None:
        tokens = fnm.read_tokens(file_path) if fnm.is_supported(file_path) else {}
    if images is None:
        images = cm.find_images_for_track(file_path)

    def _manual() -> str | None:
        """Fall back to a free-typed image path when no candidates are shown/chosen."""
        p = prompt.path("Path to image:")
        if p and os.path.isfile(p):
            return p
        if p:
            ui.show_status("File not found.")
        return None

    if not images:
        return _manual()

    ranked = cm.rank_candidates(file_path, tokens, images)
    choices: list = []
    cur_idx = 0
    for i, (score, img) in enumerate(ranked):
        hint = cm.confidence(score)
        if current and os.path.abspath(img) == os.path.abspath(current):
            hint = 'current'
            cur_idx = i
        choices.append(prompt.Choice(
            title=os.path.basename(img), value=img,
            cells=[cover_label(img, track_dir), _cover_size(img), hint]))
    choices.append(prompt.separator())
    choices.append(prompt.Choice(title="Type a path…", value='__manual__',
                                 cells=["Type a path…", '', '']))
    if allow_none:
        choices.append(prompt.Choice(title="No art for this file", value='__none__',
                                     cells=["No art for this file", '', '']))

    msg = title or "Album art, best guess first:"
    hdr = header(ui.plural(len(ranked), "candidate")) if header else None
    sel = prompt.select(msg, choices=choices, columns=_COVER_PICK_COLUMNS,
                        header=hdr, index=cur_idx)
    if sel is None:
        return None
    if sel == '__manual__':
        return _manual()
    if sel == '__none__':
        return CLEAR_COVER
    return sel


# APIC picture types offered when embedding art: (ID3 type byte, label).
_PICTURE_TYPES = [(3, "Cover (front)"), (4, "Cover (back)"),
                  (8, "Artist"), (0, "Other")]

_IMAGE_META_COLUMNS = [
    prompt.Column(style='primary'),                                   # type + [n]
    prompt.Column(style='dynamic-dim', flex=True, priority=1),        # description
]


def picture_type_name(pic_type) -> str:
    """Human label for an APIC picture-type byte ("Cover (front)", "Other"…)."""
    return dict(_PICTURE_TYPES).get(int(pic_type), f"type {pic_type}")


def _prompt_for_picture_type(*, initial: int = 3, header=None) -> int | None:
    """Pick just the APIC picture type. Returns the type byte, or None if cancelled."""
    choices, index = [], 0
    for i, (pt, label) in enumerate(_PICTURE_TYPES):
        if pt == initial:
            index = i
        choices.append(prompt.Choice(f"{label}  [{pt}]", pt))
    sel = prompt.select("Picture type:", choices=choices, index=index,
                        header=header() if header else None)
    return sel if isinstance(sel, int) else None


def _prompt_for_image_metadata(*, initial_type: int = 3, initial_desc: str = '',
                               header=None) -> tuple[int, str] | None:
    """Pick the picture type and its description on ONE screen.

    Prefilled with Cover (front) and no description, the usual case, so Enter
    accepts immediately. `d` edits the description in place, without leaving
    the list.

    Returns (pic_type, description) or None if cancelled.
    """
    desc = initial_desc

    def _desc_cell() -> str:
        """The description column's text, or a placeholder when it's blank."""
        return desc if desc else "(no description)"

    choices, index = [], 0
    for i, (pt, label) in enumerate(_PICTURE_TYPES):
        if pt == initial_type:
            index = i
        choices.append(prompt.Choice(f"{label}  [{pt}]", pt,
                                     cells=[f"{label}  [{pt}]", _desc_cell()]))

    def _edit_desc(_row) -> None:
        """Prompt for a description and restamp it onto every row's cells."""
        nonlocal desc
        new_desc = prompt.text("Description:", default=desc)
        if new_desc is None:
            return
        desc = new_desc.strip()
        for ch in choices:
            ch.cells[1] = _desc_cell()

    sel = prompt.select("Picture type:",
                        choices=choices, columns=_IMAGE_META_COLUMNS, index=index,
                        header=header() if header else None,
                        row_actions={'tags.details': _edit_desc},
                        row_action_hints={'tags.details': 'description'})
    if not isinstance(sel, int):
        return None
    return sel, desc


# "Various Artists" is *derived*, never stored: the app works it out from the
# compilation flag and the tracks (see music_library.album_credit) and shows it
# wherever a compilation has no single artist. Writing it into a tag turns an inference into
# data that then has to be maintained, and it hides the real per-track artists.
# The compilation flag (TCMP) is the thing worth storing.
_PLACEHOLDER_NAMES = frozenset({
    'various artists', 'various', 'va', 'v.a.', 'v/a', 'unknown', 'unknown artist',
    'unknown album', 'no artist', 'n/a', 'none',
})
# Fields this applies to: names of people or acts, and their sort tags.
_NAME_FIELD_IDS = ('TPE1', 'TPE2', 'TPE3', 'TPE4', 'TCOM', 'TSOP', 'TSO2', 'TSOC')


def is_placeholder_name(value: Any) -> bool:
    """True for a name the app derives rather than stores ("Various Artists")."""
    return str(value or '').strip().lower() in _PLACEHOLDER_NAMES


def strip_placeholder_names(tag_id: str, values: list[str]) -> list[str]:
    """Drop derived-only names from a name field's values (other fields pass through)."""
    base = str(tag_id or '').split(':')[0].upper()
    if base not in _NAME_FIELD_IDS:
        return values
    return [v for v in values if not is_placeholder_name(v)]


def _as_value_list(value: Any) -> list[str]:
    """Normalise a text-frame value into a list of non-empty strings.

    A plain string becomes a one-element list; a list (multi-value) is
    stripped of blank entries. Order is preserved."""
    if isinstance(value, (list, tuple)):
        return [s for s in (str(v).strip() for v in value) if s]
    s = str(value).strip()
    return [s] if s else []


def people_to_text(pairs) -> str:
    """Credits as editable text, one "role: name" per line: the form the plain
    editor and the clipboard use, and people_from_text reads back."""
    return "\n".join(f"{r}: {n}" for r, n in pairs)


def people_from_text(text: str) -> list:
    """[[role, name], …] from people_to_text's "role: name" lines (a line with
    no ": " is a name with no role). Split at the first ": " only: a role can
    hold commas ("Sundry Ruffians, Publishers")."""
    pairs = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        role, sep, name = line.partition(": ")
        pairs.append([role.strip(), name.strip()] if sep else ["", line])
    return pairs


def create_frame(tag_id: str, value: Any) -> Frame | None:
    """Create the correct mutagen frame for tag_id from value, or None on failure."""
    if value is None:
        return None

    info = get_tag_info(tag_id)
    if not info:
        return None

    parsed_base, parsed_desc, parsed_lang = parse_composite_tag_id(tag_id)

    try:
        # Structured frames build from the payload their own editor produced.
        st = _STRUCTURED.get(parsed_base)
        if st is not None and st.build is not None:
            return st.build(value)

        # APIC is a BINARY frame but its UI category is 'image', so test that.
        if info.ui_category == 'image':
            if isinstance(value, dict) and value.get('__image__'):
                data = value.get('data') or b''
                if not isinstance(data, bytes) or not data:
                    return None
                return APIC(encoding=3, mime=picture_mime(data),
                            type=int(value.get('type', 3)), desc=str(value.get('desc', '')),
                            data=data)
            if isinstance(value, bytes) and len(value) > 0:
                return APIC(encoding=3, mime=picture_mime(value), type=3, desc='', data=value)
            return None

        if info.frame_type == 'TEXT':
            frame_class = info.mutagen_class

            # COMM/USLT carry a single (possibly multi-line) body from the
            # system-editor path: keep them scalar.
            if frame_class in [COMM, USLT]:
                text_val = str(value).strip()
                if not text_val:
                    return None
                clean_lang = str(parsed_lang).strip() if parsed_lang else 'eng'
                if len(clean_lang) != 3:
                    clean_lang = 'eng'
                return frame_class(encoding=3, lang=clean_lang, desc=parsed_desc, text=text_val)

            # Multi-value text frames: value may be a list of strings.
            vals = strip_placeholder_names(tag_id, _as_value_list(value))
            if not vals:
                return None

            if frame_class in [TXXX, WXXX]:
                return frame_class(encoding=3, desc=parsed_desc, text=vals)

            return frame_class(encoding=3, text=vals)

        elif info.frame_type == 'URL':
            # W*** frames store a single URL; WXXX also carries a description.
            url_val = str(value).strip()
            if not url_val:
                return None
            if info.mutagen_class is WXXX:
                return WXXX(encoding=3, desc=parsed_desc, url=url_val)
            return info.mutagen_class(url=url_val)

        elif info.format_spec == 'ISO8601':
            date_val = str(value).strip()
            if not date_val or not any(c.isdigit() for c in date_val):
                return None
            return info.mutagen_class(encoding=3, text=[date_val])

        elif info.frame_type == 'FRACTIONAL':
            frac_val = str(value).strip()
            if not frac_val or not any(c.isdigit() for c in frac_val):
                return None
            return info.mutagen_class(encoding=3, text=[frac_val])

        elif info.frame_type == 'NUMERIC':
            num_val = str(value).strip()
            if not num_val or not any(c.isdigit() for c in num_val):
                return None
            return info.mutagen_class(encoding=3, text=[num_val])

        elif info.frame_type == 'LIST':
            # People frames (TMCL/TIPL): a list of (role, name) pairs.
            if info.ui_category == 'people':
                if isinstance(value, list) and value:
                    people_list = [(str(item[0]).strip(), str(item[1]).strip())
                                   for item in value
                                   if isinstance(item, (tuple, list)) and len(item) == 2]
                    if not people_list:
                        return None
                    return info.mutagen_class(encoding=3, people=people_list)
                return None
            # Text-list frames (genre TCON, language TLAN): a plain string or,
            # for multi-value, a list of strings.
            vals = _as_value_list(value)
            if not vals:
                return None
            return info.mutagen_class(encoding=3, text=vals)

        elif info.frame_type == 'DATE':
            val = str(value).strip()
            if '-' in val:
                parts = val.split('-')
                if len(parts) == 3:
                    val = parts[2].zfill(2) + parts[1].zfill(2)
            if not val or not any(c.isdigit() for c in val):
                return None
            return info.mutagen_class(encoding=3, text=[val])

        elif info.frame_type == 'YEAR':
            val = str(value).strip()
            if '-' in val:
                val = val.split('-')[0]
            if not val or not any(c.isdigit() for c in val):
                return None
            return info.mutagen_class(encoding=3, text=[val])

        elif info.frame_type == 'TIME':
            val = str(value).strip()
            if ':' in val:
                parts = val.split(':')
                val = parts[0].zfill(2) + (parts[1].zfill(2) if len(parts) > 1 else "00")
            if not val or not any(c.isdigit() for c in val):
                return None
            return info.mutagen_class(encoding=3, text=[val])

        # SYLT and other unhandled kinds have no create path (edited elsewhere).
        return None

    except (ValueError, TypeError, AttributeError):
        return None


def create_apic_frame(data: bytes, mime: str = '', pic_type: int = 3, desc: str = '') -> APIC | None:
    """
    Create APIC (album art) frame with explicit metadata.
    Falls back to magic-byte detection if mime not provided.
    """
    if not isinstance(data, bytes) or len(data) == 0:
        return None

    if not mime:
        mime = picture_mime(data)

    if not isinstance(pic_type, int):
        pic_type = 3

    try:
        return APIC(encoding=3, mime=mime, type=pic_type, desc=desc, data=data)
    except Exception:
        return None


def rename_would_replace(audio_obj: ID3, new_id: str) -> bool:
    """Whether the file already has a frame with id `new_id`: adding the
    renamed frame would replace it, so a rename onto it is refused."""
    return bool(audio_obj.getall(new_id)) or new_id in audio_obj


def rename_frame(audio_obj: ID3, old_frame, new_id: str) -> bool:
    """Rename a frame while preserving type and value.

    Callers pop `old_frame` out of `audio_obj` before calling, so the old id is
    read from the frame itself (`HashKey`/`FrameID`) rather than searched for in
    the object (which no longer holds it). The new frame is added on success; on
    failure the caller re-adds the original.
    """
    old_id = getattr(old_frame, 'HashKey', None) or getattr(old_frame, 'FrameID', None)
    if not old_id:
        return False
    if rename_would_replace(audio_obj, new_id):
        return False                  # never silently overwrite a frame already there

    old_info = get_tag_info(old_id)
    new_info = get_tag_info(new_id)
    if not old_info or not new_info or old_info.ui_category != new_info.ui_category:
        return False

    if old_info.ui_category == 'image':
        return False

    if hasattr(old_frame, 'people'):
        value = old_frame.people
    elif hasattr(old_frame, 'text'):
        # Preserve every value for multi-value frames, not just the first.
        value = list(old_frame.text) if len(old_frame.text) > 1 else (
            old_frame.text[0] if old_frame.text else None)
    elif hasattr(old_frame, 'url'):
        value = old_frame.url
    else:
        value = str(old_frame)

    if value is None:
        return False

    new_frame = create_frame(new_id, value)
    if not new_frame:
        return False

    try:
        audio_obj.pop(old_id, None)   # normally already popped by the caller
        audio_obj.add(new_frame)
        return True
    except (AttributeError, KeyError):
        return False


def _prompt_for_equalisation(current_value: Any) -> dict | None:
    """Interactive graphic equaliser for an EQU2 frame."""
    existing: list[tuple[float, float]] = []
    if current_value is not None and hasattr(current_value, 'adjustments'):
        existing = [(float(freq), float(gain)) for freq, gain in current_value.adjustments]

    adjustments = prompt.equaliser_edit("Equalisation: boost/cut per frequency band:", existing)
    if adjustments is None:
        return None
    return {'__eq__': True, 'adjustments': sorted(adjustments)}


def _prompt_for_rva2(current_value: Any) -> dict | None:
    """Interactive gain meter for a single-channel RVA2 frame."""
    cur = float(current_value.gain) if (current_value is not None and hasattr(current_value, 'gain')) else 0.0
    gain = prompt.rva2_edit("Master volume adjustment:", gain=cur)
    if gain is None:
        return None
    return {'__rva2__': True, 'gain': gain}


# POPM rating: 0-5 stars ↔ 0-255 byte (Windows Media Player convention). Writing
# uses the canonical byte per star; reading maps any byte to the nearest star via
# WMP's boundaries so ratings written by other players display sensibly.
#
# The write bytes are not the midpoints of the read boundaries (196 in
# particular is a WMP-ism, not 192), so byte→stars→byte is lossy for a value
# another app wrote near a boundary. That is inherent to showing a 256-value
# field as six stars; what stops it mattering is that `_prompt_for_rating` only
# emits a canonical byte for a star the user actually changed, and otherwise
# hands back the byte it read.
_POPM_STAR_BYTES = (0, 1, 64, 128, 196, 255)
DEFAULT_POPM_EMAIL = "Windows Media Player 9 Series"


def popm_stars_to_byte(stars: int) -> int:
    """Map a 0-5 star rating to its canonical WMP POPM byte value."""
    return _POPM_STAR_BYTES[max(0, min(5, int(stars)))]


def popm_byte_to_stars(rating: int) -> int:
    """Map any POPM byte rating to the nearest 0-5 stars, per WMP's boundaries."""
    r = int(rating)
    if r <= 0:
        return 0
    if r < 32:
        return 1
    if r < 96:
        return 2
    if r < 160:
        return 3
    if r < 224:
        return 4
    return 5


def _prompt_for_rating(current_value: Any) -> dict | None:
    """Star-rating editor (0-5) + play count + rater email for a POPM frame.

    A rating the user didn't touch is written back as the exact byte that was
    read. Stars are a 6-value view of a 0-255 field, so re-deriving the byte
    from the stars would quietly rewrite any value another player stored between
    our canonical ones: editing only the play count on a track rated 100 by
    another app would move it to 128. Only a star the user actually changed
    takes the canonical byte for its new rating.
    """
    stars = count = 0
    email = DEFAULT_POPM_EMAIL
    orig_byte: int | None = None
    if current_value is not None and hasattr(current_value, 'rating'):
        orig_byte = int(getattr(current_value, 'rating', 0) or 0)
        stars = popm_byte_to_stars(orig_byte)
        count = int(getattr(current_value, 'count', 0) or 0)
        email = str(getattr(current_value, 'email', '') or DEFAULT_POPM_EMAIL)
    res = prompt.rating_edit("Rating (POPM):", stars=stars, count=count, email=email)
    if res is None:
        return None
    new_stars = int(res['stars'])
    rating = orig_byte if (orig_byte is not None and new_stars == stars) \
        else popm_stars_to_byte(new_stars)
    return {'__popm__': True, 'rating': rating,
            'count': int(res['count']), 'email': str(res['email'] or DEFAULT_POPM_EMAIL)}


def _prompt_for_playcount(current_value: Any) -> dict | None:
    """Simple non-negative integer editor for a PCNT play-counter frame."""
    cur = int(getattr(current_value, 'count', 0) or 0) if current_value is not None else 0
    n = prompt.number_edit("Play count (PCNT):", value=cur, minimum=0)
    if not isinstance(n, int):          # None (cancel) or MODE_TOGGLE
        return None
    return {'__pcnt__': True, 'count': int(n)}


def _current_text(current_value: Any) -> str:
    """The current single value as a string, from a mutagen frame or a raw value."""
    if current_value is None:
        return ''
    if hasattr(current_value, 'text') and current_value.text:
        return str(current_value.text[0])
    return str(current_value)


# Musical keys for TKEY (ID3: ground keys A-G, ♯, minor 'm', off-key 'o').
# The 12 chromatic notes: (ID3 value with '#', pretty display with ♯, flat enharmonic).
# The tag stores plain ASCII ('C#'); the picker shows the ♯ glyph and full names.
_KEY_NOTES = (
    ('C', 'C', None), ('C#', 'C♯', 'D♭'), ('D', 'D', None), ('D#', 'D♯', 'E♭'),
    ('E', 'E', None), ('F', 'F', None), ('F#', 'F♯', 'G♭'), ('G', 'G', None),
    ('G#', 'G♯', 'A♭'), ('A', 'A', None), ('A#', 'A♯', 'B♭'), ('B', 'B', None),
)

_KEY_COLUMNS = [
    prompt.Column(style='primary', min_width=4),        # pretty key code
    prompt.Column(style='dynamic-dim', flex=True),      # full readable name
]

# Common TMED media types: (label shown, code stored). Codes follow the ID3v2.4
# media-type table; a custom entry is always available for anything unusual.
_MEDIA_TYPES = (
    ('CD', 'CD'), ('Digital / file', 'DIG'), ('Vinyl', 'VIN'), ('Cassette', 'MC'),
    ('DAT', 'DAT'), ('MiniDisc', 'MD'), ('DVD', 'DVD'), ('Laserdisc', 'LD'),
    ('Reel', 'REE'), ('Radio', 'RAD'), ('Television', 'TV'), ('Telephone', 'TEL'),
    ('Analogue (other)', 'ANA'),
)

_ISRC_RE = re.compile(r'^[A-Za-z]{2}[A-Za-z0-9]{3}\d{2}\d{5}$')


def _prompt_for_musical_key(current_value: Any) -> str | None:
    """Pick the initial musical key (TKEY) from a grouped, labelled picker (major /
    minor / other, with ♯ glyphs and full names), or type a custom value."""
    cur = _current_text(current_value)
    choices: list = [prompt.separator("Major")]
    for val, sym, flat in _KEY_NOTES:
        name = f"{sym} / {flat} major" if flat else f"{sym} major"
        choices.append(prompt.Choice(title=sym, value=val, cells=[sym, name]))
    choices.append(prompt.separator("Minor"))
    for val, sym, flat in _KEY_NOTES:
        name = f"{sym} / {flat} minor" if flat else f"{sym} minor"
        choices.append(prompt.Choice(title=f"{sym}m", value=f"{val}m", cells=[f"{sym}m", name]))
    choices.append(prompt.separator("Other"))
    choices.append(prompt.Choice(title="off-key", value="o", cells=["o", "off-key / atonal"]))
    choices.append(prompt.Choice(title="Type custom…", value="__custom__",
                                 cells=["Type custom…", "any ID3 key string"]))

    idx = next((i for i, c in enumerate(choices) if getattr(c, 'value', None) == cur), 0)
    sel = prompt.select("Initial key:", choices=choices, columns=_KEY_COLUMNS, index=idx)
    if sel is None:
        return None
    if sel == '__custom__':
        raw = prompt.text("Key:", default=cur, placeholder="F#m")
        return raw or None
    return sel


def _prompt_for_media_type(current_value: Any) -> str | None:
    """Pick the media type (TMED) from common options, or type a custom code."""
    cur = _current_text(current_value)
    choices = [prompt.Choice(title=label, value=code, cells=[label, code]) for label, code in _MEDIA_TYPES]
    choices += [prompt.separator(), prompt.Choice(title='Type custom…', value='__custom__')]
    idx = next((i for i, (_, code) in enumerate(_MEDIA_TYPES) if code == cur), 0)
    sel = prompt.select("Media type:", choices=choices, index=idx)
    if sel is None:
        return None
    if sel == '__custom__':
        raw = prompt.text("Media type code:", default=cur, placeholder="VIN/33")
        return raw or None
    return sel


def _prompt_for_isrc(current_value: Any) -> str | None:
    """ISRC (TSRC) with light validation: normalise to 12 chars and warn if the
    shape isn't CC-RRR-YY-NNNNN, but let the user save anyway."""
    cur = _current_text(current_value)
    raw = prompt.text("ISRC:", default=cur, placeholder="CC-RRR-YY-NNNNN")
    if not raw:
        return None
    norm = re.sub(r'[\s-]', '', raw).upper()
    if not _ISRC_RE.match(norm):
        if not prompt.confirm(f"'{norm}' doesn't look like a valid ISRC. Save anyway?"):
            return None
    return norm


def _prompt_for_compilation(current_value: Any) -> str | None:
    """Yes/No toggle for the TCMP compilation flag (stored as '1'/'0')."""
    cur = _current_text(current_value).strip()
    is_comp = cur not in ('', '0')
    sel = prompt.select("Part of a various-artists compilation?",
                        choices=[prompt.Choice(title='Yes', value='1'),
                                 prompt.Choice(title='No', value='0')],
                        index=0 if is_comp else 1)
    return sel  # '1' / '0' / None


def _prompt_for_rbuf(current_value: Any) -> dict | None:
    """Numeric editor for the RBUF recommended-buffer-size frame (bytes)."""
    cur = int(getattr(current_value, 'size', 0) or 0) if current_value is not None else 0
    n = prompt.number_edit("Recommended buffer size in bytes:", value=cur, minimum=0)
    if not isinstance(n, int):
        return None
    return {'__rbuf__': True, 'size': int(n)}


# ---------------------------------------------------------------------------
# Structured frames: one row per structured frame, with its editor, its builder
# and its summary. prompt_for_value, create_frame and summarize_tag_value all
# look it up here.
#
# `marker` is the key the editor stamps on its payload dict, so `build` can tell
# a real payload from whatever else might reach it.
# ---------------------------------------------------------------------------

# format_spec → the suffix its plain-text field shows. Membership doubles as the
# answer to "does this spec have a real widget behind Ctrl-T?": the specs listed
# here are exactly the ones whose smart editor differs from a plain text field,
# so `has_widget_toggle` reads the same table the widget dispatch does instead of
# repeating the list. INT_BIG adds no suffix of its own (its hint depends on the
# frame's category) but it does get a numeric spinner, so it belongs here.
_FORMAT_HINTS = {
    'FRACTIONAL': ' (n/total)',
    'ISO8601':    ' (ISO 8601)',
    'DDMM':       ' (DD-MM or ISO)',
    'YYYY':       ' (year)',
    'HHMM':       ' (HH:MM)',
    'INT_BIG':    '',
}


@dataclass(frozen=True)
class _Structured:
    """What the app knows about one structured frame."""
    editor: Optional[Callable[[Any], Any]] = None       # collects a new value
    build: Optional[Callable[[Any], Optional[Frame]]] = None   # value → frame
    summary: Optional[Callable[[Any], str]] = None      # frame → short display
    refuse: Optional[str] = None                        # shown when uneditable


def _build_equ2(v: Any) -> Optional[Frame]:
    if isinstance(v, dict) and v.get('__eq__'):
        return EQU2(method=0, desc='', adjustments=list(v.get('adjustments', [])))
    return None


def _build_rva2(v: Any) -> Optional[Frame]:
    if isinstance(v, dict) and v.get('__rva2__'):
        return RVA2(desc='', channel=1, gain=float(v['gain']), peak=0.0)
    return None


def _build_popm(v: Any) -> Optional[Frame]:
    if isinstance(v, dict) and v.get('__popm__'):
        return POPM(email=str(v.get('email') or DEFAULT_POPM_EMAIL),
                    rating=int(v.get('rating', 0)), count=int(v.get('count', 0)))
    return None


def _build_pcnt(v: Any) -> Optional[Frame]:
    # A bare int is accepted for convenience (a play count is just a number).
    if isinstance(v, dict) and v.get('__pcnt__'):
        return PCNT(count=int(v.get('count', 0)))
    if isinstance(v, int):
        return PCNT(count=max(0, v))
    return None


def _build_rbuf(v: Any) -> Optional[Frame]:
    if isinstance(v, dict) and v.get('__rbuf__'):
        return RBUF(size=int(v.get('size', 0)))
    if isinstance(v, int):
        return RBUF(size=max(0, v))
    return None


def _summary_popm(fr: Any) -> str:
    stars = popm_byte_to_stars(getattr(fr, 'rating', 0) or 0)
    cnt = int(getattr(fr, 'count', 0) or 0)
    return '★' * stars + '☆' * (5 - stars) + (f"  ({cnt} plays)" if cnt else "")


def _summary_tcmp(fr: Any) -> str:
    txt = getattr(fr, 'text', None)
    val = str(txt[0]).strip() if txt else ''
    return 'Yes' if val not in ('', '0') else 'No'


_STRUCTURED: dict[str, _Structured] = {
    # Audio-adjustment frames carry structured payloads from their own editors.
    'EQU2': _Structured(editor=_prompt_for_equalisation, build=_build_equ2),
    'RVA2': _Structured(editor=_prompt_for_rva2,         build=_build_rva2),
    'POPM': _Structured(editor=_prompt_for_rating,       build=_build_popm,
                        summary=_summary_popm),
    'PCNT': _Structured(editor=_prompt_for_playcount,    build=_build_pcnt,
                        summary=lambda fr: f"{int(getattr(fr, 'count', 0) or 0)} plays"),
    'RBUF': _Structured(editor=_prompt_for_rbuf,         build=_build_rbuf,
                        summary=lambda fr: f"{int(getattr(fr, 'size', 0) or 0)} bytes"),
    'RVRB': _Structured(refuse="Reverb (RVRB) isn't editable in Backtrack."),
    # Enum / bool text frames: a dedicated picker instead of a free-text field.
    # They store plain text, so they need no builder or summary of their own.
    'TKEY': _Structured(editor=_prompt_for_musical_key),
    'TMED': _Structured(editor=_prompt_for_media_type),
    'TSRC': _Structured(editor=_prompt_for_isrc),
    'TCMP': _Structured(editor=_prompt_for_compilation, summary=_summary_tcmp),
}


def prompt_for_value(tag_id: str, current_value: Any = None, initial_people: list | None = None,
                     force_plain: bool | None = None, file_path: str | None = None) -> Any | None:
    """Prompt for a new value for tag_id, dispatching to the right editor for its category
    (structured binary frames, image picker, people list, plain/smart text, etc.)."""
    info = get_tag_info(tag_id)
    if not info:
        return None

    label = get_preferred_tag_name(tag_id)
    ui_cat = info.ui_category
    fmt = info.format_spec
    base_id, _, _ = parse_composite_tag_id(tag_id)

    # Structured frames (binary payload editors, and the enum/bool pickers
    # further down the same table) dispatch to the editor named for them.
    st = _STRUCTURED.get(base_id)
    if st is not None:
        if st.refuse:
            ui.show_status(st.refuse)
            return None
        if st.editor is not None:
            return st.editor(current_value)

    # Other structured BINARY frames (UFID/MCDI/GEOB/PRIV/ETCO/MLLT/SEEK/…) have
    # no meaningful free-text form and create_frame can't build them, so refuse
    # them here rather than accept a value the save path would silently drop.
    if info.frame_type == 'BINARY' and ui_cat not in ('image', 'audio adjustment', 'lyrics'):
        ui.show_status(f"{base_id} is a structured binary frame and isn't editable in Backtrack.")
        return None

    # Extract editor-ready defaults from whatever current_value is.
    # It may be a raw mutagen frame (single-file edit), a summary string
    # (bulk edit path), or None (new tag).
    # Multi-value candidates: plain text frames the registry doesn't flag
    # single-only (e.g. genre, artist, composer, conductor, mood, language).
    multivalue = (ui_cat == 'text' and info.frame_type in ('TEXT', 'LIST')
                  and not info.single_only)

    default_vals: list[str] = []
    if current_value is None:
        default_val = ""
    elif hasattr(current_value, 'people'):
        # People frame (TIPL, TMCL)
        if initial_people is None:
            initial_people = list(current_value.people) if current_value.people else []
        default_val = ""
    elif hasattr(current_value, 'text'):
        txt = current_value.text
        # USLT and USER carry a single scalar string, not the value *list* every
        # other text frame uses, so it must not be iterated into characters.
        if isinstance(txt, str):
            default_vals = [txt] if txt else []
        else:
            default_vals = [str(t) for t in txt] if txt else []
        default_val = default_vals[0] if default_vals else ""
    else:
        # Already a plain string (bulk edit summary: multi-values joined by '; ').
        default_val = str(current_value)
        default_vals = [s for s in (p.strip() for p in default_val.split('; ')) if s]

    # Power-user option: edit values as raw text instead of the smart
    # widget, via the config default, or flipped per-edit with Ctrl-T. Binary/
    # asset frames (image, SYLT, EQU2, RVA2) have no raw-text form, so no toggle.
    if force_plain is not None:
        plain = force_plain
    else:
        try:
            from backtrack.config import load_config
            plain = bool(setting(load_config(), 'plain_text_editing'))
        except Exception:
            plain = False

    # Single-mode structural editors (no raw-text equivalent).
    if ui_cat == 'image':
        # With a known file, recommend the most likely cover sitting next to it
        # (ranked, best-guess first) and let the user pick or type a path. Without
        # one (some bulk paths), fall back to a plain path prompt.
        if file_path:
            img_path = pick_nearby_cover(file_path)
            if not isinstance(img_path, str):     # None (cancelled); CLEAR only with allow_none
                ui.show_status("Cancelled")
                return None
            from backtrack.id3 import cover_matcher as cm
            read = cm.read_image(img_path)
            if not read:
                ui.show_error("couldn't read that image")
                return None
            img_data = read[0]
        else:
            img_data = _prompt_for_image_file()
            if not img_data:
                ui.show_status("Cancelled")
                return None
        meta = _prompt_for_image_metadata()
        if not meta:
            ui.show_status("Cancelled")
            return None
        pic_type, desc = meta
        return {'__image__': True, 'data': img_data, 'type': pic_type, 'desc': desc}
    if ui_cat == 'lyrics':
        ui.show_status("SYLT comes from a lyrics file: add it in a track's tag editor, "
                       "or use Automation → Import lyrics from files.")
        return None
    if ui_cat == 'multiline text':
        return prompt.multiline(f"{label}:", default_val or "")

    def _edit_once(as_plain: bool):
        """Run a single edit pass: plain text/list field, or the format-specific widget."""
        if ui_cat == 'people':
            if as_plain:
                lines = people_to_text(initial_people or [])
                template = "# One 'role: name' per line\n" + (f"{lines}\n" if lines else "")
                txt = prompt.multiline(f"{label}:", template)
                if txt is None:
                    return None
                return people_from_text(txt)
            return prompt.list_edit(f"{label}:", initial_people or [], ("ROLE", "NAME"))

        # Multi-value text frames: a simple single-line field by default,
        # with Ctrl-T expanding to the structured list editor.
        # `as_plain` is the text field; the list is the "widget" side. mv_vals
        # carries the current values across a toggle (see the run loop below).
        if multivalue:
            if as_plain:
                return prompt.text(f"{label}:", default=(mv_vals[0] if mv_vals else ""))
            return prompt.list_edit(f"{label} values:", list(mv_vals), ("VALUE",))

        if as_plain:
            hint = _FORMAT_HINTS.get(fmt or '', '')
            if fmt == 'INT_BIG' and ui_cat == 'duration':
                hint = ' (milliseconds)'
            return prompt.text(f"{label}{hint}:", default=default_val)

        if fmt == 'ISO8601':
            return prompt.datetime_edit(f"{label}:", initial=default_val)
        if fmt == 'DDMM':
            cal_init = default_val
            if len(default_val) == 4 and default_val.isdigit():
                year = time.localtime().tm_year
                cal_init = f"{year}-{default_val[2:]}-{default_val[:2]}"
            return prompt.calendar_select(f"{label}:", initial=cal_init)
        if fmt == 'YYYY':
            cal_init = f"{default_val}-01-01" if len(default_val) == 4 and default_val.isdigit() else default_val
            result = prompt.calendar_select(f"{label}:", initial=cal_init)
            if result is prompt.MODE_TOGGLE or result is None:
                return result
            return result[:4]
        if fmt == 'HHMM':
            init = f"{default_val[:2]}:{default_val[2:]}:00" if len(default_val) == 4 and default_val.isdigit() else default_val
            return prompt.time_edit(f"{label}:", initial=init or "00:00:00")
        if fmt == 'FRACTIONAL':
            b_id, _, _ = parse_composite_tag_id(tag_id)
            result = prompt.fraction_edit(f"Edit {label}:", tag=b_id, value=default_val)
            if result is prompt.MODE_TOGGLE or result is None:
                return result
            # A value can come back None when that half "varies" (bulk); the
            # single-file path never sets `varies`, but stay defensive.
            curr = (result.get('current') or '').strip()
            tot = (result.get('total') or '').strip()
            if curr and tot:
                return f"{curr}/{tot}"
            return curr or None
        if fmt == 'INT_BIG':
            try:
                cur_int = int(str(default_val).strip() or 0)
            except ValueError:
                cur_int = 0
            unit = "ms" if ui_cat == 'duration' else ""
            return prompt.number_edit(f"{label}:", value=cur_int, minimum=0, unit=unit)
        # Default: plain text (TEXT_UTF8, URL, LIST_STRING, etc.)
        return prompt.text(f"{label}:", default=default_val)

    # The raw↔widget toggle is only meaningful when the smart editor
    # actually differs from a plain text field. For plain-text/URL frames the
    # "smart widget" IS prompt.text(), so a toggle would be a no-op; don't
    # advertise it there.
    has_widget_toggle = (multivalue or ui_cat == 'people' or fmt in _FORMAT_HINTS)

    # Multi-value frames: edit as a simple text field by default,
    # Ctrl-T expands to the list editor. Open straight into the list when the
    # frame already holds 2+ values (a single field can't show them). mv_vals is
    # the working set carried across toggles.
    mv_vals = list(default_vals)
    if multivalue and force_plain is None:
        plain = len(mv_vals) < 2

    def _widget():
        """The smart side, taking over whatever was half-typed on the raw one
        so expanding a field into the list editor doesn't lose it."""
        carry = prompt.toggle_carry()
        if multivalue and carry is not None:
            mv_vals[:] = [carry.strip()] if carry.strip() else []
        return _edit_once(False)

    if not has_widget_toggle:               # the "widget" here *is* the text field
        return _edit_once(plain)
    return prompt.with_raw_fallback(_widget, lambda: _edit_once(True), plain=plain,
                                    label='values' if multivalue else 'widget')


def display_tag_id(tag_id: str) -> str:
    """Human-facing form of a frame key: drop a trailing ':' from an empty
    descriptor (e.g. mutagen's "APIC:" / "TXXX:" key → "APIC" / "TXXX")."""
    return tag_id[:-1] if tag_id.endswith(':') else tag_id


def tag_facts(kind: str, key: str) -> tuple[str, str, str, str | None]:
    """How to show and edit one tag, whatever kind of tag block it sits in:
    (what to print as its id, its friendly name, its UI category, and the ID3
    frame the registry describes it by — None for a key no field knows).

    An MP4 atom or a Vorbis key is matched to its library field and the field
    to its ID3 frame (tag_formats.field_of_key → home), so one tag reads and
    edits the same way whichever format it is sitting in. The registry stays
    the source of names and categories; it just stops being the gate."""
    from backtrack.id3.tag_formats import (CREDIT_KEYS, PAIR_HOMES, TOTAL_FIELDS, field_of_key,
                                           home, label_for, splits_pair)
    if kind == 'id3':
        info = get_tag_info(key)
        # A frame keyed by a descriptor is named by that descriptor, not by
        # the generic "Custom frame": a TXXX:TRANSCRIPTION is a transcription
        # here exactly as its Vorbis and MP4 counterparts are.
        name = (label_for('id3', key) if ':' in key and field_of_key('id3', key)
                else (info.name[0] if info else ''))
        return display_tag_id(key), name, get_tag_category(key), key
    if kind == 'vorbis' and key.upper() in CREDIT_KEYS:
        # A credit is a key of its own here rather than a row of ID3's one
        # people frame, so no single field holds it: named from the key.
        return key, key.capitalize(), 'people', None
    field = field_of_key(kind, key)
    if field in TOTAL_FIELDS:
        return key, label_for(kind, key), 'number', None
    frame = home(field, 'id3') if field else ''
    info = get_tag_info(frame) if frame else None
    if info is None:
        return key, label_for(kind, key), '', None
    category = get_tag_category(frame)
    if field in PAIR_HOMES and splits_pair(kind, field):
        category = 'number'               # the total is a key of its own here
    name = label_for(kind, key) if ':' in frame else info.name[0]
    return key, name, category, frame


def summarize_tag_value(tag_id: str, raw_frame, display: bool = False) -> str:
    """Short display string for a frame's value, tailored to its category (people count, image size,
    star rating, band/gain count, or joined text)."""
    info = get_tag_info(tag_id)
    if not info:
        return str(raw_frame)

    # PEOPLE
    if info.ui_category == 'people':
        people = getattr(raw_frame, 'people', [])
        return f"{len(people)} people"

    # IMAGE
    if info.ui_category == 'image':
        img_data = getattr(raw_frame, 'data', b'')
        mime = getattr(raw_frame, 'mime', '').split("/")[-1].upper()
        b = len(img_data)
        return f"image [{mime}] ({b / 1024:.0f} KB)"

    # LYRICS (SYLT)
    if info.ui_category == 'lyrics':
        sylt_data = getattr(raw_frame, 'text', [])
        return f"{len(sylt_data)} lines"

    # Structured frames render through the summary named alongside their editor
    # and builder. The `rating` fallback stays: a POPM written under a composite
    # id, or any frame carrying a rating, should still read as stars.
    st = _STRUCTURED.get(info.tag_id)
    if st is not None and st.summary is not None:
        return st.summary(raw_frame)
    if hasattr(raw_frame, 'rating'):
        return _summary_popm(raw_frame)

    # AUDIO ADJUSTMENT (EQU2 / RVA2)
    if info.official_category == 'AUDIO_ADJUSTMENT' or hasattr(raw_frame, 'adjustments') or (hasattr(raw_frame, 'gain') and hasattr(raw_frame, 'channel')):
        if hasattr(raw_frame, 'adjustments'):
            bands = getattr(raw_frame, 'adjustments', [])
            n = len(bands)
            return f"{n} band{'s' if n != 1 else ''}"
        if hasattr(raw_frame, 'gain') and hasattr(raw_frame, 'channel'):
            return f"{getattr(raw_frame, 'gain', 0):+g} dB"
        return "-"

    # Generic text. Multi-values join with the storage separator by default,
    # because this summary also seeds editors and the clipboard where it has to
    # round-trip; `display=True` renders them as a list for the screen instead.
    if hasattr(raw_frame, 'text'):
        # COMM/USLT/USER carry a single scalar string, not a value list:
        # iterating one walks its characters (see the matching guard in
        # create_frame). Keep it a one-element list so it summarizes whole.
        raw_text = raw_frame.text
        text_items = [raw_text] if isinstance(raw_text, str) else raw_text
        vals = [ui.one_line(str(t), "\\") for t in text_items]
        text = format_value_list(vals) if display else "; ".join(vals)
        return text[:100]

    return str(raw_frame)[:100]



def apply_bulk_edit(
    audio: ID3,
    tag_id: str,
    operation: str,
    new_value: Any = None,
    new_tag_id: str | None = None
) -> bool:
    """Apply one set/rename/delete operation to a tag on an already-open ID3 object."""
    try:
        if operation == 'set':
            if new_value is None:
                return False
            new_frame = create_frame(tag_id, new_value)
            if not new_frame:
                return False              # an invalid value keeps the old frame
            audio.delall(tag_id)
            audio.add(new_frame)
            return True

        elif operation == 'rename':
            if not new_tag_id or new_tag_id == tag_id:
                return False

            old_info = get_tag_info(tag_id)
            new_info = get_tag_info(new_tag_id)
            if not old_info or not new_info or old_info.ui_category != new_info.ui_category:
                return False

            if tag_id not in audio:
                return False

            old_frame = audio.pop(tag_id)
            if not rename_frame(audio, old_frame, new_tag_id):
                audio.add(old_frame)
                return False
            return True

        elif operation == 'delete':
            audio.delall(tag_id)
            return True

        return False

    except (KeyError, AttributeError, ValueError):
        return False


def apply_bulk_operation_to_files(
    file_paths: list[str],
    operation: str,
    tag_ids: list[str],
    target_value: Any = None,
    library: list | None = None
) -> tuple[int, int]:
    """Apply one set/rename/delete operation across multiple files, saving and refreshing
    the library cache for each one changed. Returns (success_count, fail_count)."""
    from backtrack.id3 import tag_writer as _tw
    success_count = 0
    fail_count = 0

    with _tw.undoable(f"{operation.title()} {', '.join(tag_ids)} "
                      f"\u00b7 {ui.plural(len(file_paths), 'file')}"):
        for path in file_paths:
            try:
                audio = load_id3(path)
                changed = False

                for tag_id in tag_ids:
                    if operation == 'set':
                        if apply_bulk_edit(audio, tag_id, 'set', target_value):
                            changed = True
                            success_count += 1
                        else:
                            fail_count += 1
                    elif operation == 'rename':
                        if apply_bulk_edit(audio, tag_id, 'rename', new_tag_id=target_value):
                            changed = True
                            success_count += 1
                        else:
                            fail_count += 1
                    elif operation == 'delete':
                        if apply_bulk_edit(audio, tag_id, 'delete'):
                            changed = True
                            success_count += 1
                        else:
                            fail_count += 1

                if changed:
                    _tw.note(path)
                    save_id3(audio, path)
                    if library is not None:
                        with quietly():
                            refresh_library_entry(library, path)
            except (mutagen.id3.ID3NoHeaderError, OSError, ValueError, mutagen.MutagenError):  # type: ignore[reportPrivateImportUsage]
                fail_count += len(tag_ids)

    return success_count, fail_count


# --- typing a tag's id (adding or renaming one) --------------------------------
# Suggested as it's typed, checked before it's taken: only ids a frame can be
# built from, with a description or language only where the frame has one.

_DESC_FRAMES = {'TXXX', 'WXXX', 'COMM', 'USLT', 'SYLT'}   # what a frame is given a description in
_LANG_FRAMES = {'COMM', 'USLT', 'SYLT'}                   # and a language (SYLT: from its lyrics file)
_NEEDS_DESC = {'TXXX', 'WXXX'}
_COMMON_DESCS = {
    'TXXX': ("Mood", "Catalog Number", "Barcode", "Release Type", "Script", "Original Year",
             "MusicBrainz Album Id", "MusicBrainz Artist Id", "REPLAYGAIN_TRACK_GAIN", "REPLAYGAIN_ALBUM_GAIN"),
    'WXXX': ("Homepage", "Purchase", "Wikipedia"),
}
_SAMPLE = {'TEXT': "x", 'URL': "https://example.com", 'FRACTIONAL': "1/2", 'NUMERIC': "1",
           'LIST': ["x"], 'DATE': "0101", 'YEAR': "2020", 'TIME': "1200"}
_ID_FORM = re.compile(r'^([A-Za-z0-9]{1,4})(?:\[([^\]]*)\]?|(?::([^:]*))?(?::([^:]*))?)$')


@functools.lru_cache(maxsize=None)
def _creatable(base: str) -> bool:
    """Whether a frame `base` can be built from a value typed for it: asks
    create_frame with a sample of its kind, so this never says yes to a frame
    saving would then refuse (binary frames)."""
    info = get_tag_info(base)
    st = _STRUCTURED.get(base)
    if info is None:
        return False
    if (st is not None and st.build is not None) or info.ui_category == 'image' or base == 'SYLT':
        return True                      # SYLT: filled from a lyrics file (browser._import_tag)
    sample = [("role", "name")] if info.ui_category == 'people' else _SAMPLE.get(info.frame_type, "2020")
    with quietly():
        return create_frame(base + (":x" if base in _NEEDS_DESC else ""), sample) is not None


def _id_parts(text: str):
    """(base, desc, lang, bracketed) of a typed id, or None when it isn't one's shape."""
    m = _ID_FORM.match(text.strip())
    if not m:
        return None
    base, bracket, desc, lang = m.groups()
    if bracket is not None:
        return base.upper(), "", bracket, True
    return base.upper(), desc or "", lang or "", False


def check_tag_id(text: str, like: str | None = None) -> str | None:
    """What's wrong with a typed tag id, or None. `like`: renaming that
    frame, so the new id must hold the same kind of value."""
    parts = _id_parts(text)
    if parts is None:
        return "not a tag ID"
    base, desc, lang, _b = parts
    if len(base) != 4:
        return "a frame ID has four letters or digits"
    if get_tag_info(base) is None:
        return f"{base} isn't a frame backtrack knows"
    if not _creatable(base):
        return f"{base} can't be typed in"
    if desc and base not in _DESC_FRAMES:
        return f"{base} has no description"
    if lang and base not in _LANG_FRAMES:
        return f"{base} has no language"
    if lang and lang.lower() not in CODES:
        return f"{lang} isn't a language code"
    if base in _NEEDS_DESC and not desc.strip():
        return f"{base} needs a description"
    if like and get_tag_category(like) != get_tag_category(base):
        return f"{base} holds a different kind of value from {parse_composite_tag_id(like)[0]}"
    return None


def could_be_tag_id(text: str) -> bool:
    """Whether typing could still make `text` a tag id check_tag_id takes:
    a key that would take it anywhere else isn't let through."""
    if text != text.lstrip():
        return False
    head, sep, rest = text.partition('[') if '[' in text else text.partition(':')
    if not sep:
        return any(_creatable(k) and k.startswith(head.upper()) for k in TAG_REGISTRY)
    base = head.upper()
    if not (len(base) == 4 and _creatable(base)):
        return False
    if sep == '[':
        if base not in _LANG_FRAMES:
            return False
        lang, close, after = rest.partition(']')
        return _could_be_language(lang) and not after and (not close or lang.lower() in CODES)
    if base not in _DESC_FRAMES and base not in _LANG_FRAMES:
        return False
    desc, colon, lang = rest.partition(':')
    if colon and (base not in _LANG_FRAMES or ':' in lang):
        return False
    return _could_be_language(lang)


def _could_be_language(typed: str) -> bool:
    return any(c.startswith(typed.lower()) for c in CODES)


def could_be_tag_key(text: str, kind: str) -> bool:
    """Whether typing could still make `text` a key check_tag_key takes."""
    if kind == 'vorbis':
        return re.fullmatch(r'[\x20-\x3c\x3e-\x7d]*', text) is not None
    if text.startswith('-'):                          # a freeform ----:mean:name
        return '----:'.startswith(text) or re.fullmatch(r'----:[^:]*(:.*)?', text) is not None
    return len(text) <= 4 and ':' not in text


def normalise_tag_id(text: str) -> str:
    """A checked id in the form the rest of the app reads: the frame upper
    case, the language lower."""
    base, desc, lang, bracketed = _id_parts(text)
    if bracketed:
        return f"{base}[{lang.lower()}]"
    return base + (f":{desc}" if desc or lang else "") + (f":{lang.lower()}" if lang else "")


def suggest_tag_ids(text: str, descs: dict | None = None) -> list[tuple[str, str]]:
    """Completions for a tag id as it's typed: frames (by id),
    then a description (the file's own first, then common ones), then a
    language. `descs`: base → descriptions already in use."""
    t = text.lstrip()
    if '[' in t:
        base, _, typed = t.partition('[')
        base, typed = base.upper(), typed.rstrip(']').lower()
        if base not in _LANG_FRAMES:
            return []
        return [(f"{base}[{c}]", name) for c, name in LANGUAGES
                if c.startswith(typed)]
    parts = t.split(':')
    base = parts[0].upper()
    if len(parts) == 1:
        q = parts[0].strip().lower()
        if not q:
            return []
        return [(k + (":" if k in _NEEDS_DESC else ""), info.name[0]) for k, info in TAG_REGISTRY.items()
                if k.lower().startswith(q) and _creatable(k)]
    if len(parts) == 2 and base in _DESC_FRAMES:
        typed = parts[1].lower()
        known = list(dict.fromkeys([*(descs or {}).get(base, ()), *_COMMON_DESCS.get(base, ())]))
        out = [(f"{base}:{d}", "in this file" if d in (descs or {}).get(base, ()) else "")
               for d in known if d and d.lower().startswith(typed) and d.lower() != typed]
        if base in _LANG_FRAMES:
            out.append((f"{base}:{parts[1]}:eng", "with a language"))
        return out
    if len(parts) == 3 and base in _LANG_FRAMES:
        typed = parts[2].lower()
        return [(f"{base}:{parts[1]}:{c}", name) for c, name in LANGUAGES
                if c.startswith(typed) and c != typed]
    return []


def tag_id_input(message: str, audio=None, like: str | None = None, default: str = "") -> str | None:
    """Ask for a tag id: suggested as it's typed, checked before it's taken
    (check_tag_id), returned in the app's form; None when cancelled. `audio`:
    the file's tags, whose descriptions are suggested first."""
    descs: dict = {}
    for key in (getattr(audio, 'keys', lambda: [])() if audio is not None else []):
        base, desc, _lang = parse_composite_tag_id(str(key))
        if desc:
            descs.setdefault(base, []).append(desc)
    raw = prompt.text(message, default, suggest=lambda t: suggest_tag_ids(t, descs),
                      check=lambda t: check_tag_id(t, like), allow=could_be_tag_id, placeholder="TXXX:Mood")
    return normalise_tag_id(raw) if raw and raw.strip() and not check_tag_id(raw, like) else None


# Vorbis comments and MP4 atoms name their tags freely: checked for what the
# format allows, suggested from the fields the app knows for it.

def check_tag_key(text: str, kind: str) -> str | None:
    key = text.strip()
    if kind == 'vorbis':
        if not re.fullmatch(r'[\x20-\x3c\x3e-\x7d]+', key):
            return "a key can't have = in it"
        return None
    if key.startswith('----'):
        return None if re.fullmatch(r'----:[^:]+:.+', key) else "a freeform key is ----:mean:name"
    return None if len(key) == 4 else "an MP4 key has four characters"


def suggest_tag_keys(text: str, kind: str) -> list[tuple[str, str]]:
    from backtrack.id3.tag_formats import PAIR_HOMES, TAG_HOMES, home, label_for
    q = text.strip().lower()
    if not q:
        return []
    keys_: list = []
    for field in (*TAG_HOMES, *PAIR_HOMES):
        where = home(field, kind)
        keys_ += list(where) if isinstance(where, tuple) else ([where] if where else [])
    keys_ = list(dict.fromkeys(k for k in keys_ if isinstance(k, str)))
    hits = [k for k in keys_ if k.lower().startswith(q)] + [k for k in keys_ if not k.lower().startswith(q)
                                                         and q in label_for(kind, k).lower()]
    return [(k, label_for(kind, k)) for k in hits]


def tag_key_input(message: str, kind: str) -> str | None:
    """Ask for a Vorbis or MP4 tag key: suggested, checked; None when cancelled."""
    raw = prompt.text(message, suggest=lambda t: suggest_tag_keys(t, kind),
                      check=lambda t: check_tag_key(t, kind), allow=lambda t: could_be_tag_key(t, kind),
                      placeholder="COMPOSER" if kind == 'vorbis' else "\xa9wrt")
    if not raw or not raw.strip() or check_tag_key(raw, kind):
        return None
    return raw.strip().upper() if kind == 'vorbis' else raw.strip()

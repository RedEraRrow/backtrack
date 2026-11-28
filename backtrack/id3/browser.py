"""Per-file ID3 tag browser and editor UI, plus the sort-order name engine
(name splitting and sort suggestions) that bulk sort uses."""
from __future__ import annotations

from io import BytesIO
from backtrack.id3.tag_formats import is_mp3, kind as tag_kind
import os
import re
import tempfile
import pyperclip

from backbone import procs, prompt
from backtrack.lyrics.editor import lyrics_editor
from backtrack.lyrics.sync_doc import find_lyrics
from backtrack.lyrics import formats as _lyrics
from backtrack.lyrics import files as lyric_files
from backtrack.trim import engine as _trim
from backtrack.trim.editor import trim_editor
from mutagen.id3 import ID3
import mutagen.id3
from mutagen.id3._frames import APIC

from backbone import ui
from backbone.prompt.core import _visible_rows
from backbone.ui import Colors as C, get_terminal_width
from backtrack.playback.player_art import cover_box, fill_art, image_cells
from backtrack.album_art import decode_image, picture_file
from backtrack.music_library import (drop_moved, format_label, library_entry, refresh_library_entry,
                                    track_title, first_text)

from backtrack.id3.tag_handler import (
    get_tag_info, get_tag_category, display_tag_id, summarize_tag_value, prompt_for_value,
    create_frame, rename_frame, rename_would_replace, people_to_text, people_from_text,
    save_id3, load_id3, create_apic_frame, pick_nearby_cover, _EXT_TO_MIME,
    _prompt_for_image_metadata, parse_composite_tag_id, tag_facts,
)
from backtrack.id3 import tag_registry as _reg
from backtrack.id3 import tag_writer as tw
from backtrack.config import setting
from backbone.log import quietly
from backtrack import tuning as tune
from backtrack.id3.tag_handler import picture_type_name, tag_id_input, tag_key_input

# Structured columns for the tag list. Column 1 holds the tag id AND the friendly
# name as two styled segments (TAG bright + friendly dim) in a single column.
_TAG_COLUMNS = [
    prompt.Column(style='primary'),                       # TAG (friendly)
    prompt.Column(style='dynamic-dim', priority=1),       # type / category, drops first when narrow
    prompt.Column(style='normal', flex=True),             # value (takes the rest, kept)
]


# sort frame → the text frame it orders, and the sort frames where full
# name-splitting applies (artists/composers); the rest just strip articles.
# Both come from the canonical table in tag_registry.
_SORT_SOURCES: dict[str, str] = dict(_reg.SORT_SOURCE_OF)
_NAME_SORT_TAGS = _reg.NAME_SORT_FRAMES

# Articles in English + major European languages.
# Longer strings first so prefix matching is unambiguous.
_ARTICLE_MAP: dict[str, str] = {
    # English
    'the': 'The', 'an': 'An', 'a': 'A',
    # French
    'les': 'Les', 'le': 'Le', 'la': 'La', "l'": "L'",
    # Spanish / Portuguese
    'los': 'Los', 'las': 'Las', 'el': 'El', 'os': 'Os', 'as': 'As',
    # German
    'die': 'Die', 'der': 'Der', 'das': 'Das', 'den': 'Den', 'dem': 'Dem',
    # Italian
    'gli': 'Gli', 'lo': 'Lo', 'il': 'Il',
    # Dutch
    'het': 'Het', 'de': 'De',
    # Swedish / Norwegian / Danish
    'den': 'Den', 'det': 'Det',
}

# Spacing surname prefixes: the prefix + following word(s) form the compound surname.
# "van Beethoven" → surname is "van Beethoven".
_SPACING_PREFIXES: frozenset[str] = frozenset({
    'von', 'van', 'de', 'del', 'della', 'degli', 'dei', 'di', 'da', 'du',
    'le', 'la', 'les', 'bin', 'ibn', 'al', 'af', 'av', 'zu', 'ter', 'ten',
    'uit', 'den', 'het',
})

# Joining prefixes: merged (no space) with the following word to form one surname token.
# "O' Connor" → "O'Connor",  "Mc Gregor" → "McGregor".
_JOINING_PREFIXES: frozenset[str] = frozenset({"o'", "ó'", 'mc', 'mac', "m'"})

# Leading honorifics/titles moved to the end of the sort name ("Dr. Dre" → "Dre,
# Dr.", "MC Solaar" → "Solaar, MC"). A small fixed pattern set, no data corpus.
_HONORIFICS: frozenset[str] = frozenset({
    'dr', 'prof', 'sir', 'dame', 'mr', 'mrs', 'ms', 'miss', 'mx', 'rev', 'fr',
    'st', 'maestro', 'dj', 'mc', 'lady', 'lord', 'master', 'madam', 'madame',
    'herr', 'frau', 'signor', 'signora', 'don', 'doña', 'sri', 'sheikh', 'imam',
    'rabbi', 'capt', 'col', 'gen', 'sgt', 'lt', 'hon',
})

# Trailing generational/ordinal suffixes kept with the surname ("James Brown Jr."
# → "Brown, James Jr."). Also a fixed pattern set. NB the roman numerals here also
# usefully leave a two-token stage name like "Sammy V" un-inverted: stripping the
# suffix leaves one word, so the engine returns the name unchanged.
_NAME_SUFFIXES: frozenset[str] = frozenset({
    'jr', 'sr', 'jnr', 'snr', 'ii', 'iii', 'iv', 'v', 'vi', 'vii',
    'phd', 'md', 'esq',
})

# An ensemble is a body, not a person: it sorts under its own first word, with
# only a leading article moved. "Orchestra, Berlin Philharmonic" files a real
# orchestra under a word that is not its name. None of these double as parts of
# a personal name, so a generous list costs nothing.
_ENSEMBLE_WORDS: frozenset[str] = frozenset({
    'orchestra', 'orchestras', 'orchestre', 'orquesta', 'philharmonic',
    'philharmonia', 'symphony', 'symphonietta', 'sinfonia', 'sinfonietta',
    'band', 'bigband', 'quartet', 'quartette', 'quintet', 'sextet', 'septet',
    'octet', 'trio', 'duo', 'ensemble', 'choir', 'chorus', 'chorale', 'choral',
    'singers', 'players', 'consort', 'collective', 'camerata', 'academy',
    'capella', 'cappella', 'soloists', 'allstars', 'all-stars', 'society',
    'club', 'brass', 'quire', 'orchestrina',
})

# Single-letter initial pattern: "J." or "J" alone.
_INITIAL_RE = re.compile(r'^[A-Za-zÀ-ÖØ-öø-ÿ]\.$')

# Delimiters that separate multiple artists in a single tag value.
# NOTE: "and his/her/their" is NOT a delimiter: a *possessive* names a backing
# ensemble belonging to the lead artist ("Paul Tremaine And His Aristocrats").
# "& The …" IS split, though: "The Mildred Snitzer Orchestra" is a named act in
# its own right, so "Jeff Goldblum & The Mildred Snitzer Orchestra" sorts as
# "Goldblum, Jeff/Mildred Snitzer Orchestra, The" rather than being inverted
# whole into "Orchestra, Jeff Goldblum & The Mildred Snitzer".
# The ampersand is kept apart from the rest because it is the one delimiter that
# is often part of a name rather than between two: see _DUO_RE.
_AMP_ALTS = (
    r'(?<!\w)&(?!\s*(?:his|her|their)\b)'          # & but not "& His/Her/Their"
    r'|\band(?=\s+\w)(?!\s+(?:his|her|their)\b)'  # "and X" but not "and his/her/their"
)
_OTHER_ALTS = (
    r'\|'
    r'|;'                                          # the usual written list ("A; B"), never part of a name
    r'|[/\\]'
    r'|\bfeaturing\b|\bfeat\.?\b|\bft\.?\b'
    r'|\bwith(?=\s+\w)(?!\s+(?:his|her|their)\b)'
    r'|\bvs\.?\b'
    r'|\+'
)
_LIST_SPLIT_RE  = re.compile(rf'\s*(?:{_AMP_ALTS}|{_OTHER_ALTS})\s*', re.IGNORECASE)
_AMP_SPLIT_RE   = re.compile(rf'\s*(?:{_AMP_ALTS})\s*', re.IGNORECASE)
_OTHER_SPLIT_RE = re.compile(rf'\s*(?:{_OTHER_ALTS})\s*', re.IGNORECASE)

# "Blank & Jones", "Hall & Oates", "Above & Beyond": an ampersand between two
# single words is the name of one act, and it sorts under its own first word.
# Two artists collaborating are credited by their full names either side
# ("Ariana Grande & Justin Bieber"), which is what tells them apart. Two mononyms
# who really are collaborating are read as an act and so get no sort tag at all:
# the safe way to be wrong, since nothing incorrect is written.

_DUO_RE = re.compile(r'^[^\s&/]+\s*(?:&|\band\b)\s*[^\s&/]+$', re.IGNORECASE)


# Integers (1-99) that benefit from zero-padding when used as ordinals.
_ORDINAL_RE = re.compile(r'(?<!\d)([1-9]\d?)(?!\d)')


def _pad_ordinals(s: str) -> str:
    """'Series 1' → 'Series 01'; leaves two-digit numbers unchanged."""
    def _pad(m: re.Match) -> str:
        """Zero-pad a single-digit match; leave two-digit numbers as-is."""
        n = int(m.group(1))
        return str(n).zfill(2) if n < 10 else m.group(1)
    return _ORDINAL_RE.sub(_pad, s)


def _merge_initials(words: list[str]) -> list[str]:
    """Merge space-separated single-letter initials: ['J.', 'S.', 'Bach'] → ['J.S.', 'Bach']."""
    result: list[str] = []
    i = 0
    while i < len(words):
        if _INITIAL_RE.match(words[i]):
            group = [words[i]]
            j = i + 1
            while j < len(words) and _INITIAL_RE.match(words[j]):
                group.append(words[j])
                j += 1
            result.append(''.join(group))
            i = j
        else:
            result.append(words[i])
            i += 1
    return result


def _merge_joining_prefixes(words: list[str]) -> list[str]:
    """Merge Celtic/Irish prefix tokens with the following word without a space.
    ['Sinéad', "O'", 'Connor'] → ['Sinéad', "O'Connor"]
    ['Ewan', 'Mc', 'Gregor'] → ['Ewan', 'McGregor']

    Does NOT merge all-uppercase 'MC' (hip-hop prefix): that is an honorific,
    handled separately by the honorific-stripping step.
    """
    result: list[str] = []
    i = 0
    while i < len(words):
        w = words[i]
        wl = w.lower()
        # Only merge if it looks like a Celtic prefix (mixed/lower case), not
        # an all-caps abbreviation like "MC" or "MAC" used as a stage prefix.
        is_celtic = wl in _JOINING_PREFIXES and not w.isupper()
        if is_celtic and i + 1 < len(words):
            result.append(w + words[i + 1])
            i += 2
        else:
            result.append(w)
            i += 1
    return result


# A comma does two jobs in a name tag, and which one it is depends on the
# company it keeps: it separates people ("Emerson, Lake & Palmer") and it marks
# a name already written in sort order ("Ahlert, Fred E.").
_COMMA_SPLIT_RE = re.compile(r'\s*,\s*')
_STRAY_LEAD_RE  = re.compile(r'^[^\w\s]+')
# "E." / "J.S.": a forename side made only of these is a strong sign the comma
# before it inverted a name rather than separated two people.
_INITIALS_RE = re.compile(r'^[A-Za-zÀ-ÖØ-öø-ÿ](?:\.[A-Za-zÀ-ÖØ-öø-ÿ])*\.?$')


def _clean_part(part: str) -> str:
    """Trim the stray punctuation delimiter tokenisation leaves behind (the "." of "Feat.").

    A trailing "." straight after a letter is kept: that is an initial or an
    abbreviation ("Ahlert, Fred E.", "J.S.", "Jr."), not debris.
    """
    part = _STRAY_LEAD_RE.sub('', part).strip()
    while part and not part[-1].isalnum() and not (
            part[-1] == '.' and len(part) > 1 and part[-2].isalpha()):
        part = part[:-1].rstrip()
    return part


# "Al Jackson, Jr.": this comma is punctuation inside one name, neither a list
# separator nor an inversion, so it goes before either question is asked.
_SUFFIX_COMMA_RE = re.compile(
    r',\s*(?=(?:' + '|'.join(sorted(_NAME_SUFFIXES, key=len, reverse=True)) + r')\b\.?)',
    re.IGNORECASE,
)


def _forename_is_initials(part: str) -> bool:
    """Whether the side after the comma is nothing but initials ("Bach, J.S.")."""
    right = part.partition(',')[2].strip()
    return bool(right) and all(_INITIALS_RE.match(w) for w in right.split())


def _looks_inverted(part: str) -> bool:
    """Whether one part reads as a single name already in "Surname, Forename" order.

    One comma, and a forename side short enough to *be* a forename: "Ahlert,
    Fred E." inverts, but "Miles Davis, John Coltrane" (two full names either
    side) is two people who happen to be separated by a comma.
    """
    left, sep, right = part.partition(',')
    if not sep or ',' in right:
        return False
    left, right = left.strip(), right.strip()
    if not left or not right:
        return False
    return not (len(left.split()) >= 2 and len(right.split()) >= 2)


def _name_readings(raw: str) -> list[list[str]]:
    """The plausible ways to read a value as a list of people, best first.

    Splitting on "&"/"and"/"feat." is unambiguous; the comma is not, so it is
    read from context:

    * "Somebody, Somebody Else & A Third Person": one part has a comma and
      another does not, which is how English writes a list. Three people.
    * "Bach, Johann Sebastian & Mozart, Wolfgang Amadeus": *every* part carries
      one comma and each reads as inverted. Two people, already sorted.
    * "Lennon, John" on its own: one inverted name, left exactly as it is.
    * "Miles Davis, John Coltrane": a full name either side of the comma, so a
      list of two despite there being no other delimiter.

    Where a value reads both ways ("Bach, J.S. & Handel" is a list of three under
    the first rule and a pair under the second), both readings come back and the
    editor offers each; a part left holding its comma is already in sort order
    and is passed through untouched rather than inverted again.
    """
    raw = _SUFFIX_COMMA_RE.sub(' ', raw)
    # Everything but the ampersand splits first; each piece is then broken on the
    # ampersand *unless* it is a duo's name, so "Blank & Jones feat. Bernard
    # Sumner" is the act and its guest rather than three artists.
    split: list = []
    for piece in _OTHER_SPLIT_RE.split(raw):
        if _DUO_RE.match(piece.strip()):
            split.append(piece)
        else:
            split.extend(_AMP_SPLIT_RE.split(piece))
    if len(split) == 1 and ',' not in raw:
        # Nothing was tokenised, so there is no delimiter debris to tidy, and a
        # value that is all punctuation ("!!!") keeps every bit of it.
        return [[raw.strip()]] if raw.strip() else []
    parts = [p for p in (_clean_part(x) for x in split) if p]
    if not parts:
        return []
    if len(parts) == 1 and ',' not in raw:
        # Tidying dropped everything but one person, so the delimiter was part of
        # the name after all ("...And You Will Know Us by the Trail of Dead"):
        # hand back the value whole rather than the tidied fragment.
        return [[raw.strip()]]

    with_comma = [p for p in parts if ',' in p]
    if not with_comma:
        return [parts]

    def _by_comma(items: list[str]) -> list[str]:
        """Break every part on its commas too."""
        return [c for p in items
                for c in (_clean_part(x) for x in _COMMA_SPLIT_RE.split(p)) if c]

    all_inverted = len(with_comma) == len(parts) and all(map(_looks_inverted, parts))
    if len(parts) > 1:
        if all_inverted:
            return [parts]                       # a list of already-sorted names
        # A comma beside a comma-less part is a list: that is what the mix
        # means, and second-guessing it flags half a library as ambiguous.
        # Initials are the one thing that outweighs it: "J.S." is a forename and
        # never a person in a list, so "Bach, J.S. & Handel" really is a pair,
        # and only there is the other reading worth offering as well.
        if all(map(_looks_inverted, with_comma)) and any(map(_forename_is_initials, with_comma)):
            return [parts, _by_comma(parts)]
        return [_by_comma(parts)]

    return [parts] if all_inverted else [_by_comma(parts)]


def _is_ensemble(words: list[str]) -> bool:
    """Whether a name reads as a group rather than a person."""
    return any(w.strip('.,()').lower() in _ENSEMBLE_WORDS for w in words)


def split_options(raw: str) -> list[list[str]]:
    """Every plausible way to read one tag value as a list of names, best first.

    The engine's own reading leads; then the value whole, as a single name; then
    the maximal split, every delimiter honoured (duos, backing bands and commas
    included). A heuristic that guessed wrong is then overruled by picking one of
    these rather than by retyping the names, which is what the split-verification
    step in bulk cycles through.
    """
    out: list[list[str]] = []

    def _add(people: list) -> None:
        """Append a splitting if it is new and non-empty."""
        cleaned = [p for p in (_clean_part(x) for x in people) if p]
        if cleaned and cleaned not in out:
            out.append(cleaned)

    for reading in _name_readings(raw):
        _add(reading)
    _add([raw])
    flat = _SUFFIX_COMMA_RE.sub(' ', raw)
    _add([c for part in _LIST_SPLIT_RE.split(flat) for c in _COMMA_SPLIT_RE.split(part)])
    return out or [[raw]]


def _sort_single_name(name: str) -> list[str]:
    """
    Return sort-order candidates for a single name string, ordered by confidence.

    Pure heuristics, no name corpus. A simple name (one/two words, or a leading
    article) resolves to a single candidate; an ambiguous multi-word name yields
    several (the positional "last word = surname" split first) that the user
    picks from, or overrides with "type custom".

    Pipeline:
    1. Merge space-separated initials ('J. S.' → 'J.S.')
    2. Merge Celtic joining prefixes ("O' Connor" → "O'Connor")
    3. Leading article → move to end ('The Beatles' → 'Beatles, The')
    4. Strip a leading honorific ('Dr. Dre' → 'Dre, Dr.')
    5. Strip a trailing ordinal suffix ('James Brown Jr.' → suffix kept on surname)
    6. Spacing surname prefixes (von/van/de/…) start the surname
    7. All right-splits, last-word-as-surname first (the positional default)
    """
    words = _merge_joining_prefixes(_merge_initials(name.split()))
    if len(words) <= 1:
        return [name]

    # ── Article ────────────────────────────────────────────────────────────
    if words[0].lower() in _ARTICLE_MAP:
        art  = _ARTICLE_MAP[words[0].lower()]
        rest = ' '.join(words[1:])
        return [f"{rest}, {art}"]

    # ── Ensemble / duo ─────────────────────────────────────────────────────
    # A group sorts as itself: no surname to bring to the front. (Any leading
    # article was already moved above, so "The E Street Band" got there first.)
    if _is_ensemble(words) or _DUO_RE.match(name.strip()):
        return [name]

    candidates: list[str] = []
    seen: set[str] = set()

    def _add(firstname: str, surname: str) -> None:
        """Append a "Surname, Firstname" candidate (with honorific/suffix folded in) if new."""
        fn = ' '.join(filter(None, [honorific, firstname]))
        sn = ' '.join(filter(None, [surname, suffix]))
        c  = f"{sn}, {fn}" if fn else sn
        if c and c not in seen:
            seen.add(c)
            candidates.append(c)

    # ── Honorific ──────────────────────────────────────────────────────────
    honorific = ''
    if words[0].rstrip('.').lower() in _HONORIFICS:
        honorific = words[0]
        words = words[1:]
        if len(words) == 1:
            # e.g. "Dr. Dre" → "Dre, Dr." / "MC Solaar" → "Solaar, MC"
            return [f"{words[0]}, {honorific}"]
        if not words:
            return [name]

    # ── Trailing suffix ────────────────────────────────────────────────────
    suffix = ''
    if words[-1].rstrip('.').lower() in _NAME_SUFFIXES:
        suffix = words[-1]
        words = words[:-1]
        if len(words) <= 1:
            return [name]

    # ── Spacing surname prefixes (von/van/de/…) ─────────────────────────────
    # A prefix mid-name starts the surname ("Ludwig van Beethoven" →
    # "van Beethoven, Ludwig"), offered before the plain right-splits.
    for i, w in enumerate(words):
        if i == 0:
            continue
        if w.lower() in _SPACING_PREFIXES and i < len(words) - 1:
            _add(' '.join(words[:i]), ' '.join(words[i:]))

    # ── All right-splits (last word as surname first = the positional default) ─
    for n in range(1, len(words)):
        _add(' '.join(words[:len(words) - n]), ' '.join(words[len(words) - n:]))

    return candidates if candidates else [name]


def _sort_candidates(base_id: str, raw: str) -> list[str]:
    """
    Generate sort-order candidates for a raw tag value.
    Returns candidates ordered by confidence, excluding the raw value itself.
    """
    candidates: list[str] = []
    seen: set[str] = {raw}

    def _add(c: str) -> None:
        """Append a candidate if non-empty and not already seen."""
        if c and c not in seen:
            seen.add(c)
            candidates.append(c)

    if base_id in _NAME_SORT_TAGS:
        readings = _name_readings(raw)

        if len(readings) == 1 and len(readings[0]) == 1:
            # A single person: offer the full ranked list of splits to pick from.
            # One already in sort order ("Ahlert, Fred E.") sorts as itself, so it
            # yields only the raw value and is dropped as redundant below.
            only = readings[0][0]
            for c in ([only] if _looks_inverted(only) else _sort_single_name(only)):
                _add(c)
        else:
            # One candidate per reading: sort each person, join with the
            # configured delimiter. A person still holding a comma is already
            # inverted and passes through as-is.
            from backtrack.config import load_config
            delim = setting(load_config(), 'sort_list_delimiter')
            for people in readings:
                _add(delim.join(p if _looks_inverted(p)
                                else (_sort_single_name(p) or [p])[0]
                                for p in people))
    else:
        # Title / album: strip leading article only.
        words = raw.split()
        if words and words[0].lower() in _ARTICLE_MAP:
            art  = _ARTICLE_MAP[words[0].lower()]
            rest = ' '.join(words[1:])
            _add(f"{rest}, {art}")

    # Ordinal-padded variants of every candidate plus the raw value.
    for base in list(candidates) + [raw]:
        padded = _pad_ordinals(base)
        _add(padded)

    return candidates


def _prompt_sort_order(base_id: str, audio: ID3) -> str | None:
    """
    If base_id is a sort tag and its source tag has a value, show sort-order
    suggestions and return the chosen prefill (or None to skip / type custom).
    Returns None immediately for non-sort tags.
    """
    source_id = _SORT_SOURCES.get(base_id)
    if not source_id:
        return None
    frame = audio.get(source_id)
    if not frame or not getattr(frame, 'text', None):
        return None
    # A source frame can hold several values (TCOM takes one composer each) while
    # the sort frame is single: join them on the configured delimiter, which is
    # also what the engine splits them back on.
    from backtrack.config import load_config
    delim = setting(load_config(), 'sort_list_delimiter')
    raw = delim.join(v for v in (str(t).strip() for t in frame.text) if v)
    if not raw:
        return None

    cands = _sort_candidates(base_id, raw)
    if not cands:
        return raw  # nothing to suggest: just prefill with the raw value

    if len(cands) == 1:
        return cands[0]

    # Multiple suggestions: let the user pick, or type their own.
    _CUSTOM = "Type custom…"
    picked = prompt.select(
        f'Sort order for “{raw}”: pick a suggestion:',
        choices=cands + [prompt.separator(), _CUSTOM],
    )
    if picked is None or picked == _CUSTOM:
        return None
    return picked


def _get_image_from_apic(apic_frame: APIC) -> tuple:
    """Decode an APIC frame's embedded image data; returns (image, mime, raw_bytes)."""
    img_data = getattr(apic_frame, 'data', b"")
    mime_type = getattr(apic_frame, 'mime', "image/jpeg")
    if not img_data:
        return None, mime_type, b""
    return decode_image(img_data), mime_type, img_data


def _open_apic_preview(apic_frame: APIC) -> bool:
    """Write the APIC image to a temp file and open it in the OS's default viewer."""
    image, mime_type, img_bytes = _get_image_from_apic(apic_frame)

    if not img_bytes or (hasattr(img_bytes, 'size') and img_bytes.size == 0) or not len(img_bytes):
        return False

    try:
        ext = {
            'image/jpeg': '.jpg', 'image/jpg': '.jpg',
            'image/png': '.png', 'image/gif': '.gif',
        }.get(mime_type, '.jpg')

        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
            data_to_write = img_bytes.tobytes() if hasattr(img_bytes, 'tobytes') else img_bytes
            tmp.write(data_to_write)
            tmp_path = tmp.name

        why = procs.open_url(tmp_path)
        if why:
            ui.show_error(f"couldn't open the preview: {why}")
            return False
        return True
    except OSError as e:
        ui.show_error(f"couldn't open the preview: {e}")
        return False



# What a tag can be read from and written to, besides lyrics (lyric_files.FORMATS):
# extension → what's in such a file.
_TEXT_FORMATS = {'txt': "Plain text"}
_PEOPLE_FORMATS = {'txt': "Plain text: a \"role: name\" line each",
                   'csv': "CSV: a role column and a name column"}


def _tag_formats(tag_id: str, category: str) -> dict | None:
    """The file types `tag_id` can be imported from and exported to; None for
    a tag it makes no sense for (a picture has its own Manage)."""
    if tag_id.startswith(('USLT', 'SYLT')):
        return lyric_files.FORMATS
    if category == 'people':
        return _PEOPLE_FORMATS
    if category == 'multiline text':
        return _TEXT_FORMATS
    return None


def _tag_file_name(file_path: str, tag_id: str, fmt: str) -> str:
    """The file a tag goes to by default, beside the track: lyrics as
    `<name>.lrc` (what players look for), anything else as `<name>.<tag>.<fmt>`."""
    stem = os.path.splitext(file_path)[0]
    if tag_id.startswith(('USLT', 'SYLT')):
        return f"{stem}.{fmt}"
    return f"{stem}.{tag_id.split(':')[0].lower()}.{fmt}"


def _lyric_rows(frame) -> list:
    """A lyrics frame's lines as (text, ms), ms None for unsynced words."""
    if frame.FrameID == 'SYLT':
        return [(text, ms) for text, ms in frame.text]
    text = _lyrics.normalize_lyric_newlines(str(frame.text))
    return [(line.strip(), None) for line in text.split("\n") if line.strip()]


def _export_tag(file_path: str, tag_id: str, frame, category: str) -> None:
    """Save one tag's contents to a file: its type picked when there's a choice."""
    import csv
    import io
    formats = _tag_formats(tag_id, category) or {}
    if len(formats) == 1:
        fmt = next(iter(formats))
    else:
        fmt = prompt.select("Save as:", choices=[prompt.Choice(title=f".{k}  {C.DIM}{v}{C.RESET}", value=k)
                                                 for k, v in formats.items()])
        if not fmt:
            return
    target = prompt.path("Save to:", default=_tag_file_name(file_path, tag_id, fmt))
    if not target:
        ui.show_status("Cancelled.")
        return
    target = os.path.expanduser(target)
    if os.path.exists(target) and not prompt.confirm(f"Replace {os.path.basename(target)}?"):
        ui.show_status("Cancelled.")
        return
    if tag_id.startswith(('USLT', 'SYLT')):
        rows = _lyric_rows(frame)
        text, count = lyric_files.render(rows, fmt, file_path), len(rows)
    elif category == 'people':
        pairs = [list(p) for p in getattr(frame, 'people', [])]
        if fmt == 'csv':
            buf = io.StringIO()
            csv.writer(buf).writerows([["role", "name"], *pairs])
            text = buf.getvalue().rstrip("\n")
        else:
            text = people_to_text(pairs)
        count = len(pairs)
    else:
        text = "\n".join(str(t) for t in frame.text) if isinstance(frame.text, list) else str(frame.text)
        count = len(text.splitlines())
    try:
        with open(target, 'w', encoding='utf-8') as handle:
            handle.write(text + "\n")
    except OSError as exc:
        ui.show_error(f"couldn't save {os.path.basename(target)}: {exc.strerror or exc}")
        return
    ui.show_status(f"Saved {ui.plural(count, 'credit' if category == 'people' else 'line')} "
                   f"to {os.path.basename(target)}.")


def _import_tag(file_path: str, audio, tag_id: str, category: str) -> bool:
    """Fill one tag (replacing what it holds, if it's there) from a file:
    lyrics from any lyrics, subtitle or Whisper JSON file (lyric_files.READS:
    a SYLT tag takes the timed lines, a USLT the words), credits from .txt or
    .csv, text from .txt. Whether the file changed."""
    import csv
    formats = _tag_formats(tag_id, category) or {}
    lyrics = tag_id.startswith(('USLT', 'SYLT'))
    beside = [_tag_file_name(file_path, tag_id, fmt) for fmt in formats]
    default = ((lyric_files.sidecar(file_path) if lyrics else None)
               or next((f for f in beside if os.path.isfile(f)), beside[0]))
    source = prompt.path("Read from:", default=default)
    if not source:
        ui.show_status("Cancelled.")
        return False
    source = os.path.expanduser(source)
    if not os.path.isfile(source):
        ui.show_status("File not found.")
        return False
    readable = lyric_files.READS if lyrics else formats
    if os.path.splitext(source)[1].lower().lstrip('.') not in readable:
        ui.show_error(f"this tag reads {', '.join('.' + k for k in readable)} files")
        return False
    if tag_id in audio and not prompt.confirm(f"Replace {display_tag_id(tag_id)} with {os.path.basename(source)}?"):
        return False
    try:
        if lyrics:
            base, desc, lang = parse_composite_tag_id(tag_id)
            written, count = lyric_files.import_file(file_path, source, into=base, desc=desc, lang=lang or 'eng')
            if written:
                ui.show_status(f"Imported {ui.plural(count, 'line')} into {display_tag_id(tag_id)}.")
            elif base == 'SYLT' and lyric_files.read_file(source):
                ui.show_status("That file has no timings, and a SYLT tag needs them: import it into USLT.")
            else:
                ui.show_status("No usable lines in that file.")
            return bool(written)
        with open(source, encoding='utf-8-sig', errors='replace') as handle:
            raw = handle.read()
        if category == 'people':
            if source.lower().endswith('.csv'):
                rows = [r for r in csv.reader(raw.splitlines()) if r and any(c.strip() for c in r)]
                if rows and [c.strip().lower() for c in rows[0][:2]] == ["role", "name"]:
                    rows = rows[1:]
                value = [[(r[0] if len(r) > 1 else "").strip(), r[-1].strip()] for r in rows]
            else:
                value = people_from_text(raw)
        else:
            value = raw.rstrip("\n")
        frame = create_frame(tag_id, value) if value else None
        if frame is None:
            ui.show_status("Nothing in that file fits this tag.")
            return False
        audio.delall(tag_id)
        audio.add(frame)
        with tw.undoable(f"Imported {tag_id} into {os.path.basename(file_path)}"):
            tw.note(file_path)
            save_id3(audio, file_path)
    except OSError as exc:
        ui.show_error(f"couldn't read {os.path.basename(source)}: {exc.strerror or exc}")
        return False
    ui.show_status(f"Imported {os.path.basename(source)} into {display_tag_id(tag_id)}.")
    return True


# Cover-art actions: (value, label, dim note). Plain sentence-case labels, "…"
# when the row opens a further prompt.
_APIC_ACTIONS = [
    ('open',    "Open in image viewer",  "the system default app"),
    ('replace', "Replace image…",        "pick a nearby file or type a path"),
    ('meta',    "Type and description…", None),          # note = current type
    ('export',  "Save a copy…",          None),          # note = file size
    ('remove',  "Remove image",          "deletes this frame"),
]

_APIC_ACTION_COLUMNS = [
    prompt.Column(style='primary', flex=True),                    # action
    prompt.Column(style='dynamic-dim', align='right', pin=True),  # what it does
]


_ART_BREATHING_ROWS = 0          # rows left free below the art box
# Below this the picture is mush; the facts line says more than it would.
_MIN_ART_ROWS = 6
# The facts beside the art need this many columns, or the art has the box.
_FACTS_MIN_W = 18


def _art_rows_available(reserved_rows: int) -> int:
    """Rows the art box may occupy: what's left after the chrome."""
    return _visible_rows() - reserved_rows - 2 - _ART_BREATHING_ROWS   # -2 box edges


def _art_lines_boxed(apic_frame: APIC, reserved_rows: int = 0, title: str = "") -> list[str]:
    """The picture in a box as wide as the screen's other boxes, `title` in its
    top border: the whole picture in its own shape, an image where the
    terminal shows them (a prompt.Pane carrying it), else text art, with what
    the image is beside it."""
    avail_rows = _art_rows_available(reserved_rows)
    path = picture_file(getattr(apic_frame, 'data', b"") or b"")
    if avail_rows < _MIN_ART_ROWS or not path:
        # Not enough height left for art worth looking at (or nothing that
        # decodes): the facts line in the header carries the detail instead.
        why = "window too short" if path else "no picture to show"
        return [f"{' ' * ui.MARGIN_H}{C.DIM}(art hidden: {why}){C.RESET}"]

    inner = max(12, get_terminal_width() - 2 * ui.MARGIN_H - 4)
    room = inner - _FACTS_MIN_W - 3                                 # " │ " before the facts
    # The picture's own shape, whole, as big as the rows and the room beside
    # the facts allow (the whole width when there's no room for them).
    cols, rows = cover_box(path, room if room >= 12 else inner, avail_rows)
    image = image_cells(path, cols, rows)
    art = image[0] if image else fill_art(path, cols, rows)
    facts_w = inner - cols - 3
    facts = [f"{C.DIM}{k:<7}{C.RESET}{ui.truncate_text(v, max(1, facts_w - 7))}"
             for k, v in _apic_fact_rows(apic_frame)] if facts_w >= _FACTS_MIN_W else []
    side = [f" {C.FRAME}│{C.RESET} " + (facts[i] if i < len(facts) else "") for i in range(rows)] if facts else []
    pad = " " * ui.MARGIN_H
    name = f" {ui.truncate_text(title, max(1, inner - 2))} " if title else ""
    lines = ([f"{pad}{C.FRAME}╭─{C.RESET}{C.ACCENT2}{name}{C.RESET}"
              f"{C.FRAME}{'─' * (inner + 1 - ui.visual_len(name))}╮{C.RESET}"]
             + [f"{pad}{C.FRAME}│{C.RESET} {row}{' ' * (inner - ui.visual_len(row))} {C.FRAME}│{C.RESET}"
                for row in (line + (side[i] if side else "") for i, line in enumerate(art))]
             + [f"{pad}{C.FRAME}╰{'─' * (inner + 2)}╯{C.RESET}"]
             + [""] * _ART_BREATHING_ROWS)
    # The image over the art's cells: under the top border, inside "│ ".
    pictures = [(1, len(pad) + 2, rows, (path, cols), image[1], cols)] if image else []
    return prompt.Pane(lines, pictures)


def _apic_fact_rows(apic_frame: APIC) -> list[tuple[str, str]]:
    """What the image is, as (label, value) rows, most useful first."""
    from PIL import Image
    _image, mime, img_data = _get_image_from_apic(apic_frame)
    try:
        with Image.open(BytesIO(img_data)) as img:
            size, mode = img.size, img.mode
    except (OSError, ValueError, Image.DecompressionBombError):
        size = mode = None
    rows = [("Size", f"{size[0]}×{size[1]} px")] if size else []
    rows += [("Format", (mime or "").removeprefix("image/").upper() or "?"),
             ("Weight", f"{len(img_data) / 1024:.0f} KB")]
    if mode:
        rows.append(("Colour", {"L": "greyscale", "LA": "greyscale", "RGB": "RGB", "RGBA": "RGBA",
                                "CMYK": "CMYK", "P": "palette"}.get(mode, mode)))
    return rows


def _apic_facts(apic_frame: APIC, budget: int = 999) -> str:
    """What the image *is*, on one line: size, format, weight, colour mode.

    Least useful facts drop first (colour mode, then format, then weight) so the
    line fits `budget` columns instead of wrapping.
    """
    bits = [v for _k, v in _apic_fact_rows(apic_frame)]
    while bits and len(" · ".join(bits)) > budget:
        bits.pop()
    return " · ".join(bits)


def _edit_apic_tag(audio_obj: ID3, tag_name: str, apic_frame: APIC,
                   file_path: str = "") -> bool:
    """View and edit one APIC (cover art) frame. Returns True if anything changed.

    One screen: the art with a facts line above it and the actions below. Saving
    is left to the caller, which also refreshes the library entry.
    """
    changed = False
    # mutagen keys an APIC frame by its description ("APIC:Back sleeve"), so the
    # key moves whenever the description changes. Track it, or a second edit
    # deletes by a stale key and leaves the earlier frame behind.
    key = tag_name

    # Rows this screen spends on anything but the art: the boxed header (3 + a
    # blank), the prompt message, the actions and the hint bar. The art gets
    # what's left.
    _CHROME_ROWS = 4 + 1 + len(_APIC_ACTIONS) + 2

    def _apic_header() -> list[str]:
        """One boxed line of everything the image is, then the centred art."""
        pic_type = picture_type_name(getattr(apic_frame, 'type', 3))
        desc = (getattr(apic_frame, 'desc', '') or "").strip()

        # The base frame id only: mutagen keys APIC frames by description, so
        # display_tag_id(tag_name) would print the description a second time.
        tag_txt = parse_composite_tag_id(key)[0] or "APIC"
        detail = f" · {pic_type}" + (f" · “{desc}”" if desc else "")
        left_plain = tag_txt + detail

        inner = max(12, get_terminal_width() - 2 * ui.MARGIN_H - 4)
        toggle_w = prompt.help_toggle_width() + 2           # the room the header keeps for the toggle
        art = _art_lines_boxed(apic_frame, _CHROME_ROWS) if _visible_rows() >= 14 else None
        shown = isinstance(art, prompt.Pane)                 # the facts are beside it
        lines = prompt.rounded_header(
            tag_txt, detail,
            "" if shown else _apic_facts(apic_frame, max(0, inner - len(left_plain) - 2 - toggle_w)))
        if art:
            pictures = [(len(lines) + p[0], *p[1:]) for p in getattr(art, 'pictures', ())]
            return prompt.Pane(lines + list(art), pictures)
        return lines

    def _replace_frame(data: bytes, mime: str, pic_type: int, desc: str) -> bool:
        """Swap this frame for a rebuilt one, re-keying it (mutagen keys APIC
        frames by description, so editing `.desc` in place left a stale key)."""
        nonlocal apic_frame, key
        new_frame = create_apic_frame(data, mime, pic_type, desc)
        if new_frame is None:
            ui.show_error("couldn't build the image frame")
            return False
        audio_obj.delall(key)
        audio_obj.add(new_frame)
        apic_frame = new_frame
        key = getattr(new_frame, 'HashKey', key)     # follow the frame's new key
        return True

    while True:
        kb = len(getattr(apic_frame, 'data', b"") or b"") / 1024
        notes = {'meta': picture_type_name(getattr(apic_frame, 'type', 3)),
                 'export': f"{kb:.0f} KB"}
        choices = [prompt.Choice(title=label, value=value,
                                 cells=[label, note or notes.get(value, "")])
                   for value, label, note in _APIC_ACTIONS]

        action = prompt.select("Cover art:", choices=choices,
                               columns=_APIC_ACTION_COLUMNS, header=_apic_header)

        if not action:
            return changed

        if action == 'open':
            if _open_apic_preview(apic_frame):
                ui.show_status("Opening…")
            else:
                ui.show_error("couldn't open the image")

        elif action == 'replace':
            # The same ranked picker the tag editor's image field uses: nearby
            # covers first, with a "type a path" escape.
            img_path = pick_nearby_cover(file_path) if file_path else prompt.path("Image file:")
            if not isinstance(img_path, str) or not img_path:
                continue
            if not os.path.isfile(img_path):
                ui.show_status("File not found.")
                continue
            try:
                with open(img_path, 'rb') as f:
                    new_data = f.read()
            except OSError as e:
                ui.show_error(f"couldn't read the image: {e}")
                continue
            mime = _EXT_TO_MIME.get(os.path.splitext(img_path)[1].lower(), 'image/jpeg')
            # Keep the type and description; only the picture changes.
            if _replace_frame(new_data, mime,
                              getattr(apic_frame, 'type', 3),
                              getattr(apic_frame, 'desc', '') or ''):
                changed = True
                ui.show_status("Image replaced.")

        elif action == 'meta':
            meta = _prompt_for_image_metadata(
                initial_type=getattr(apic_frame, 'type', 3),
                initial_desc=getattr(apic_frame, 'desc', '') or '',
                header=_apic_header)
            if meta is None:
                continue
            pic_type, desc = meta
            if _replace_frame(getattr(apic_frame, 'data', b""),
                              getattr(apic_frame, 'mime', 'image/jpeg'),
                              pic_type, desc):
                changed = True
                ui.show_status(f"{picture_type_name(pic_type)} · "
                                     f"{desc if desc else 'no description'}")

        elif action == 'export':
            data = getattr(apic_frame, 'data', b"") or b""
            mime = getattr(apic_frame, 'mime', 'image/jpeg')
            ext = next((e for e, m in _EXT_TO_MIME.items() if m == mime), '.jpg')
            default = os.path.join(os.path.dirname(file_path) if file_path else os.getcwd(),
                                   f"cover{ext}")
            dest = prompt.path("Save the image to:", default=default)
            if not dest:
                continue
            dest = os.path.abspath(os.path.expanduser(dest))
            if os.path.exists(dest) and not prompt.confirm(
                    f"Overwrite {os.path.basename(dest)}?"):
                continue
            try:
                with open(dest, 'wb') as f:
                    f.write(data)
                ui.show_status(f"Saved to {os.path.basename(dest)}.")
            except OSError as e:
                ui.show_error(f"couldn't save the image: {e}")

        elif action == 'remove':
            if prompt.confirm(f"Remove {display_tag_id(key)}? It can't be undone."):
                audio_obj.delall(key)
                ui.show_status("Image removed.")
                return True


def _file_facts(file_path: str, library_metadata: dict | None) -> tuple[float, str]:
    """The file's length and its audio's format label, from the library (else
    the file): read once per editor visit, not per render (the header is
    redrawn on every keypress/resize)."""
    entry = library_metadata if (library_metadata or {}).get("format") else library_entry(file_path)
    try:
        dur = float(entry.get("duration") or 0.0)
    except (TypeError, ValueError):
        dur = 0.0
    return dur, format_label(entry)


def _file_header(file_path: str, title: str, artist: str, duration: float, fmt: str = "") -> list[str]:
    """The boxed title/artist/format/duration/size header of a tag editor screen."""
    ext = fmt or os.path.splitext(file_path)[1].upper().lstrip('.')
    try:
        size_str = f"  {os.path.getsize(file_path) / (1024*1024):.1f} MB"
    except OSError:
        size_str = ""
    dur_str = f"  {ui.format_time(int(duration))}" if duration else ""
    return prompt.rounded_header(title or track_title(file_path), f" · {artist}" if artist else "",
                                 f"{ext}{dur_str}{size_str}")


def _refresh_entry(file_path: str, library: list | None, library_metadata: dict | None) -> None:
    """Bring the in-memory library entry up to date after a tag save."""
    if library is None:
        return
    try:
        fresh = refresh_library_entry(library, file_path)
        if library_metadata is not None:
            library_metadata.update(fresh)
    except (OSError, KeyError) as e:
        ui.show_error(f"couldn't update the library cache: {e}")


_LYRICS_SHORTCUT = {'tags.lyrics': '__fetch_lyrics__'}
_LYRICS_HINT = {'tags.lyrics': 'lyrics online'}


def _fetch_lyrics(file_path: str, library: list | None, library_metadata: dict | None) -> bool:
    """L: pick the track's lyrics from LRCLIB's candidates. Whether they changed."""
    from backtrack.lyrics import online
    ui.clear_screen()
    changed = online.choose(file_path)
    ui.clear_screen()
    if changed:
        _refresh_entry(file_path, library, library_metadata)
    return changed


def _filepath_row():
    """The read-only "File path" row heading a tag editor's list."""
    return prompt.Choice(title="File path", value="__filepath__",
                         cells=[[("File path", 'primary'), (" (filesystem)", 'dynamic-dim')], "", ""])


def _show_filepath(file_path: str) -> None:
    """The file path row's screen: where the file is, and copying it."""
    header = lambda: prompt.path_box(file_path, "File path")   # noqa: E731 (re-wrapped at each width)
    if prompt.select("", choices=["Copy path to clipboard"], header=header) == "Copy path to clipboard":
        pyperclip.copy(file_path)
        ui.show_status("File path copied.")


def inspect_tag_loop(
    file_path: str,
    library_metadata: dict | None = None,
    library: list | None = None
) -> None:
    """The tag editor, for any file with somewhere to keep tags: every tag it
    holds, named and categorised the same way whatever kind of tag block it
    sits in (tag_handler.tag_facts), with the actions that kind can carry out.

    An ID3 file (MP3, WAV, AIFF) keeps the frame-level actions its tags need —
    renaming a frame, the structured editors, importing lyrics — because those
    describe things only ID3 has. Everything else reads and writes through
    tag_formats, which knows where each field lives in an MP4 atom or a Vorbis
    comment."""
    from backtrack.id3 import cover_matcher as cm
    from backtrack.id3 import tag_formats as tf

    kind = tag_kind(file_path)
    if kind == 'unsupported':
        ui.show_status("This file type has nowhere to keep tags.", duration=tune.STATUS_WARNING_S)
        return
    if not drop_moved([file_path]):
        return
    id3 = kind == 'id3'

    _cached_dur, _fmt = _file_facts(file_path, library_metadata)

    from backtrack.config import load_config
    _cfg = load_config()
    # The sync editor times lines into SYLT, which only an ID3 tag holds. A
    # FLAC's or an m4a's words are an ordinary tag row, edited as prose there.
    _has_lyrics = id3 and setting(_cfg, "show_lyrics_editor") and bool(find_lyrics(file_path))
    _has_trim = _trim.HAS_FFMPEG and is_mp3(file_path)        # a frame-exact MPEG cut

    def _commit(save, what: str = "Tag edit") -> bool:
        """Persist the tags `save` closes over and refresh this file's library
        entry, keeping what the file held so the edit can be taken back from
        Activity. `what` names it there. False when it couldn't be written."""
        try:
            with tw.undoable(f"{what} in {os.path.basename(file_path)}"):
                tw.note(file_path)          # read from disk: the save hasn't landed yet
                save()
        except (ValueError, OSError, mutagen.MutagenError) as e:
            ui.show_error(f"not saved: {e}")
            return False
        _refresh_entry(file_path, library, library_metadata)
        return True

    def _store(tags, save, key: str, values: list[str] | None, done: str) -> None:
        """Set a raw key to `values`, or delete it when they come to nothing."""
        if values is None:
            return
        values = [v for v in values if v.strip()]
        try:
            tf.kv_set(tags, key, values) if values else tf.kv_delete(tags, key)
        except (ValueError, OSError, mutagen.MutagenError) as e:
            ui.show_error(f"not saved: {e}")
            return
        if _commit(save, f"{'Set' if values else 'Deleted'} {key}"):
            ui.show_status(done)

    # Categories whose own editor beats a plain line: a calendar for a date,
    # the fraction editor for a number pair, the text box for prose. Plain text
    # is left out on purpose — the line and list editors below already suit it,
    # and a Vorbis field's several values survive them.
    _OWN_EDITOR = ('timestamp', 'date', 'date/time', 'year', 'time', 'duration', 'multiline text')

    def _edit_values(key: str, values: list[str]) -> list[str] | None:
        """New values for a raw key. One the registry knows is edited the way
        its ID3 frame would be, so a FLAC's release date gets the same calendar
        an MP3's does; anything else is one line, several in a list, or prose
        in the text box."""
        _id, _label, category, frame = tag_facts(kind, key)
        if category == 'number':
            # A count on its own (a Vorbis TRACKTOTAL, or a number whose total
            # is a key of its own): a spinner, not the fraction editor.
            first = values[0].strip() if values else ''
            n = prompt.number_field(f"{key}:", value=int(first) if first.isdigit() else 0)
            return None if n is None else [str(n)]
        # An MP4 pair atom holds the number and its total together, so the
        # fraction editor suits it; nowhere else does.
        own = _OWN_EDITOR + (('fraction',) if kind == 'mp4' else ())
        if frame and category in own:
            new = prompt_for_value(frame, current_value="; ".join(values), file_path=file_path)
            if new is None:
                return None
            return [str(v) for v in new] if isinstance(new, list) else [str(new)]
        if any("\n" in v for v in values) or key.upper() in ('LYRICS', 'UNSYNCEDLYRICS', '\xa9LYR'):
            text = prompt.multiline(f"{key}:", "\n".join(values))
            return None if text is None else [text.rstrip("\n")]
        if len(values) > 1:
            rows = prompt.list_edit(f"{key}:", list(values), ("VALUE",))
            return None if rows is None else [str(r) for r in rows]
        new = prompt.text(f"{key}:", default=values[0] if values else "")
        return None if new is None else [new]

    def _main_header(tags) -> list[str]:
        """The boxed title/artist/format/duration/size header, read live from
        whatever tags the file has, falling back to the cached library entry
        and only then to the filename."""
        meta = library_metadata or {}
        _PLACEHOLDERS = {"", "Unknown Artist", "Unknown Album", "Unknown Genre", "Unknown Year"}

        def _of(field: str, meta_key: str) -> str:
            with quietly():
                vals = [v for v in tf.texts(tags, field) if v.strip()]
                if vals:
                    return vals[0]
            val = str(meta.get(meta_key, "")).strip()
            return "" if val in _PLACEHOLDERS else val

        title = _of('title', "title")
        artist = _of('artist', "artist") or _of('album_artist', "album_artist")
        return _file_header(file_path, title, artist, _cached_dur, _fmt)

    while True:
        try:
            tags, save = tf.open_tags(file_path)
        except (OSError, ValueError, mutagen.MutagenError) as e:
            ui.show_error(f"couldn't open the file: {e}")
            break
        # One row per tag the file actually holds. An ID3 frame summarises
        # itself (stars, "N people", an image's size); a raw key is its values.
        items: dict = ({k: None for k in sorted(tags.keys())} if id3
                       else dict(tf.kv_items(tags)))

        def _cells(key: str, values) -> list:
            shown, label, category, _frame = tag_facts(kind, key)
            value = (summarize_tag_value(key, tags[key], display=True) if values is None
                     else "; ".join(ui.one_line(v, "\\") for v in values))
            return [[(shown, 'primary'), (f" ({label})" if label else "", 'dynamic-dim')], category, value]

        # Rows that aren't tags: this one track's path, its lyrics, and — where
        # the pictures aren't keys of their own — its cover.
        extra = [_filepath_row()]
        if not id3:
            extra.append(prompt.Choice(
                title="Cover art", value="__cover__",
                cells=[[("Cover art", 'primary'), (" (picture)", 'dynamic-dim')], "image",
                       "embedded" if tw.has_cover(file_path) else ui.stand_in("none")]))
        if _has_lyrics:
            # Lyrics/transcript sync has its own editor (lyrics_editor), reached
            # here rather than as a separate top-level track action.
            extra.append(prompt.Choice(
                title="Lyrics", value="__lyrics__",
                cells=[[("Lyrics", 'primary'), (" (sync editor)", 'dynamic-dim')], "", ""]))
        tag_choices = extra + [prompt.separator()] + [
            prompt.Choice(title=k, value=k, cells=_cells(k, v)) for k, v in items.items()
        ]

        _shortcuts = {'tags.add': 'Add Tag', **_LYRICS_SHORTCUT}
        _extra_hints = {'tags.add': 'add tag', **_LYRICS_HINT}
        if _has_trim:
            # A keyboard shortcut rather than a row: "Trim" as a row here would
            # read like a tag, not an action, so the footer hint spells it out.
            _shortcuts['tags.trim'] = '__trim__'
            _extra_hints['tags.trim'] = 'trim audio'

        choice = prompt.select(
            "Select tag to manage:",
            choices=tag_choices,
            header=lambda: _main_header(tags),
            shortcuts=_shortcuts,
            extra_hints=_extra_hints,
            columns=_TAG_COLUMNS,
        )

        if choice == "__lyrics__":
            ui.clear_screen()
            lyrics_editor(file_path)
            ui.clear_screen()
            continue

        if choice == "__fetch_lyrics__":
            if _fetch_lyrics(file_path, library, library_metadata):
                _has_lyrics = id3 and setting(_cfg, "show_lyrics_editor") and bool(find_lyrics(file_path))
            continue

        if choice == "__trim__":
            ui.clear_screen()
            trim_editor(file_path, library)
            ui.clear_screen()
            # A commit changes the file's duration: refresh the cached value
            # this screen's header reads, same as a tag write does.
            if library is not None:
                with quietly():
                    fresh = refresh_library_entry(library, file_path)
                    if library_metadata is not None:
                        library_metadata.update(fresh)
                    _cached_dur = float(fresh.get("duration") or 0.0)
            continue

        if choice == "__filepath__":
            _show_filepath(file_path)
            continue

        if choice == "__cover__":
            act = prompt.select("Cover art:", choices=["Replace", "Remove"])
            if act == "Replace":
                picked = pick_nearby_cover(file_path)
                read = cm.read_image(picked) if isinstance(picked, str) else None
                res = tw.write_cover(file_path, read[0], read[1], overwrite=True) if read else None
                if res is not None and res.changed:
                    ui.show_status("Cover replaced.")
                elif res is not None:
                    ui.show_error("MP4 covers must be JPEG or PNG" if res.skipped_format
                                  else f"not saved: {res.error}")
            elif act == "Remove" and prompt.confirm("Remove the cover?"):
                res = tw.remove_cover(file_path)
                if res.error:
                    ui.show_error(f"not saved: {res.error}")
                else:
                    ui.show_status("Cover removed.")
            if act:
                _refresh_entry(file_path, library, library_metadata)
            continue

        if choice == "Add Tag":
            if not id3:
                key = tag_key_input("Tag key:", kind) or ""
                if key in items or (kind == 'vorbis' and key.upper() in items):
                    ui.show_status(f"{key} is already set: edit it instead.")
                elif key:
                    _store(tags, save, key, _edit_values(key, []), f"Added {key}.")
                continue
            tag_id = tag_id_input("Tag ID:", tags)
            if not tag_id:
                continue

            # Resolve the base frame of a composite id
            base_id, _, _ = parse_composite_tag_id(tag_id)
            info = get_tag_info(base_id)

            if base_id in ('SYLT', 'USLT'):
                # Lyrics come from a file (the lyric editor times them afterwards).
                if _import_tag(file_path, tags, tag_id, get_tag_category(base_id)):
                    _refresh_entry(file_path, library, library_metadata)
                continue
            if info:
                value = prompt_for_value(base_id, current_value=_prompt_sort_order(base_id, tags),
                                         file_path=file_path)
            else:
                value = prompt.text(f"Value for {tag_id}:")

            if value is not None:
                new_frame = create_frame(tag_id, value)
                if new_frame:
                    tags.add(new_frame)
                    if _commit(save, f"Added {tag_id}"):
                        ui.show_status(f"Added {tag_id}.")
                else:
                    ui.show_error(f"couldn't create {tag_id}")
            continue

        if not choice:
            break

        while True:
            try:
                tags, save = tf.open_tags(file_path)
            except (OSError, ValueError, mutagen.MutagenError) as e:
                ui.show_error(f"couldn't open the file: {e}")
                break
            held = ({k: None for k in tags.keys()} if id3 else dict(tf.kv_items(tags)))
            if choice not in held:
                break
            values = held[choice]
            raw_val = tags[choice] if id3 else None
            shown, label, category, _frame = tag_facts(kind, choice)
            tag_title = f"{shown} ({label})" if label else shown

            def _tag_header() -> list[str]:
                """The single-tag screen's header, over the actions' box: the
                picture, or the people, in a box titled with the tag."""
                if category == 'image':
                    # header + message + indicators + up to 6 action rows + the
                    # boxes' edges + hints. A literal, not len(actions): this
                    # closure is defined before that list is built.
                    return _art_lines_boxed(raw_val, 1 + 2 + 6 + 4 + 2, tag_title)
                cols = ui.get_terminal_width() - 2 * ui.MARGIN_H - 4      # inside the box
                people = [list(p) for p in getattr(raw_val, 'people', [])]
                lines = prompt.table_lines(("ROLE", "NAME"), people, cols, count=8)   # as the editor shows them
                if len(people) > 8:
                    lines.append(f" {C.DIM}… +{len(people) - 8} more{C.RESET}")
                return prompt.box_lines(lines, cols + 4, len(lines) + 2, tag_title)

            actions = ["Copy", "Paste", "Edit", "Rename", "Delete"]
            if id3:
                # Reading a tag out to a file, and back in from one, is written
                # per frame kind; the other formats keep the plain actions.
                if _tag_formats(choice, category):
                    actions[:0] = ["Import…", "Export…"]
                if category == 'image':
                    actions.remove("Edit")
                    actions.insert(0, "Manage")
                if choice.startswith('SYLT'):
                    actions.remove("Edit")

            action = prompt.select("Action:", choices=actions,
                                   header=(_tag_header if id3 and category in ('image', 'people')
                                           else prompt.PanelTitle(shown, label)))

            if action == "Manage" and category == 'image':
                if _edit_apic_tag(tags, choice, raw_val, file_path):
                    _commit(save, "Cover art")
                break

            elif action == "Import…":
                if _import_tag(file_path, tags, choice, category):
                    _refresh_entry(file_path, library, library_metadata)
                break

            elif action == "Export…":
                _export_tag(file_path, choice, raw_val, category)

            elif action == "Copy":
                if not id3:
                    text = "\n".join(values)
                elif category == 'people':
                    text = people_to_text(getattr(raw_val, 'people', []))
                else:
                    text = summarize_tag_value(choice, raw_val)
                pyperclip.copy(text)
                ui.show_status("Copied to clipboard.")

            elif action == "Paste":
                clipboard = pyperclip.paste()
                if clipboard and prompt.confirm(f"Replace {choice}?"):
                    if not id3:
                        _store(tags, save, choice, [clipboard], "Updated.")
                        break
                    # Credits were copied as "role: name" lines: read them back.
                    value = people_from_text(clipboard) if category == 'people' else clipboard
                    new_frame = create_frame(choice, value)
                    if new_frame:                 # only then drop the old one
                        tags.delall(choice)
                        tags.add(new_frame)
                        if _commit(save, f"Set {choice}"):
                            ui.show_status("Updated.")
                    else:
                        ui.show_error("that value doesn't fit this tag")

            elif action == "Rename":
                if not id3:
                    new_key = tag_key_input("New tag key:", kind) or ""
                    if new_key in held or (kind == 'vorbis' and new_key.upper() in held):
                        ui.show_status(f"{new_key} is already set on this file: "
                                       "delete or edit it instead.")
                    elif new_key and new_key != choice:
                        try:
                            tf.kv_set(tags, new_key, values)
                            tf.kv_delete(tags, choice)
                        except (ValueError, OSError, mutagen.MutagenError) as e:
                            ui.show_error(f"not saved: {e}")
                            break
                        if _commit(save, f"Renamed {choice} to {new_key}"):
                            ui.show_status(f"Renamed to {new_key}.")
                    break
                new_id = tag_id_input("New tag ID:", tags, like=choice)
                if new_id and new_id != choice:
                    old_frame = tags.pop(choice)
                    if rename_frame(tags, old_frame, new_id):
                        if _commit(save, f"Renamed {choice} to {new_id}"):
                            ui.show_status(f"Renamed to {new_id}.")
                    else:
                        tags.add(old_frame)
                        ui.show_status(
                            f"{new_id} is already set on this file: delete or edit it instead."
                            if rename_would_replace(tags, new_id) else "Rename failed.")
                    break

            elif action == "Edit":
                if not id3:
                    _store(tags, save, choice, _edit_values(choice, values), "Updated.")
                    break
                new_value = prompt_for_value(choice, current_value=tags.get(choice),
                                             file_path=file_path)
                if new_value is not None:
                    new_frame = create_frame(choice, new_value)
                    if new_frame:
                        tags.add(new_frame)
                        if _commit(save, f"Set {choice}"):
                            ui.show_status("Updated.")
                    else:
                        ui.show_error("that value doesn't fit this tag")
                    break

            elif action == "Delete":
                if prompt.confirm(f"Delete {choice}?"):
                    if not id3:
                        _store(tags, save, choice, [], f"Deleted {choice}.")
                        break
                    try:
                        tags.pop(choice)
                        if _commit(save, f"Deleted {choice}"):
                            ui.show_status(f"Deleted {choice}.")
                    except KeyError:
                        ui.show_error(f"couldn't delete {choice}")
                    break

            elif not action:
                break

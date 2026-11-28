"""The Settings screen and the editors it opens: music directories, tag name preferences, the Browse menu, rescans."""
from __future__ import annotations
import os
from backbone import prompt
from backbone import keys, tasks, ui
from backbone.nav import QuitToTerminal
from backbone.ui import Colors as C
from backtrack.music_library import (
    build_library, save_library_cache, start_background_sync, sort_options,
)
from backtrack import theme
from backtrack.lyrics import files as lyric_files
from backtrack.history import get_history, clear_history
from backtrack.config import load_config, music_dirs, set_music_dirs, library_name, update_config, changed_keys
from backtrack.id3.tag_registry import TAG_REGISTRY
from backtrack.menus.activity import activity_centre
from backtrack.menus.common import BROWSE_CATEGORIES, DEFAULT_BROWSE_MENU, _commit, _menu_header, browse_menu_keys
from backtrack.menus.sorting import _chain_summary, _pick_chain
from backtrack.config import setting


def _words_setting(current: list) -> list | None:
    """The sort-ignore words as a row each, with the comma-separated line
    behind them on ^t. None if the user backed out."""
    question = "Words ignored at the start of names"

    def _rows():
        rows = prompt.list_edit(question, [[w] for w in current], ("WORD",),
                                note="One word or phrase a row.")
        if rows is None or rows is prompt.MODE_TOGGLE:
            return rows
        return [w for w in (str(r[0] if isinstance(r, (list, tuple)) else r).strip() for r in rows) if w]

    def _raw():
        text = prompt.text(f"{question}, separated by commas:", default=", ".join(current))
        if text is None or text is prompt.MODE_TOGGLE:
            return text
        return [w.strip() for w in text.split(",") if w.strip()]

    return prompt.with_raw_fallback(_rows, _raw, label='list')


def _handle_tag_name_preferences() -> None:
    """Settings sub-screen: edit preferred friendly names for tags via list_edit."""
    config = load_config()
    prefs: dict = dict(setting(config, 'tag_name_preferences'))
    initial: list = [(tag_id, prefs.get(tag_id, "")) for tag_id in TAG_REGISTRY]

    def _tag_pref_hints(col: int, row: list) -> list:
        """Suggest the tag registry's default display name as a hint for the preferred-name column."""
        if col != 1:
            return []
        tag_id = row[0].strip() if row else ""
        info = TAG_REGISTRY.get(tag_id)
        return info.name if info else []

    result = prompt.list_edit(
        "Tag names",
        initial_items=initial,
        headers=("TAG", "PREFERRED NAME"),
        note="A blank name uses the tag's own.",
        col_hints=_tag_pref_hints,
        fixed_rows=True,
        locked_cols={0},
    )
    if result is None:
        return

    new_prefs: dict = {}
    for row in result:
        cols = list(row) if isinstance(row, (list, tuple)) else [str(row), ""]
        while len(cols) < 2:
            cols.append("")
        tag_id, name = str(cols[0]).strip(), str(cols[1]).strip()
        if tag_id and name and tag_id in TAG_REGISTRY:
            new_prefs[tag_id] = name

    changed = sum(1 for k, v in new_prefs.items() if prefs.get(k) != v) + \
              sum(1 for k in prefs if k not in new_prefs)
    config['tag_name_preferences'] = new_prefs
    _commit(config, 'tag_name_preferences')
    ui.show_status(f"Tag names saved: {changed} changed.")


def _rescan_library(config: dict, library_ref: list) -> int:
    """Rebuild the cache from every configured directory and restart the sync."""
    ui.show_status("Re-scanning library…")
    new_lib = build_library(
        music_dirs(config),
        ignore_hidden=setting(config, "ignore_hidden_files"),
    )
    if ui.was_stopped():
        # Half a scan written over the cache would look like half the library
        # had gone. Leave what's there; the sync picks up real changes anyway.
        ui.show_status("Re-scan stopped. The library is as it was.")
        return len(library_ref[0])
    save_library_cache(new_lib, _async=False)
    existing = library_ref[0]
    existing.clear()
    existing.extend(new_lib)
    start_background_sync(existing)
    return len(new_lib)


def _is_books_dir(config: dict, d: str) -> bool:
    return (config.get("library_media_types") or {}).get(d) == "audiobooks"


def _music_dirs_menu(config: dict, library_ref: list) -> None:
    """Add / remove the directories the library is built from.

    Several roots are supported (a local folder plus an external drive, say);
    they may nest, and a root that is temporarily missing keeps its tracks in the
    cache rather than losing them.
    """
    _cursor = 0
    while True:
        dirs = music_dirs(config)
        _choices: list = [prompt.Choice(title="+  Add a directory…", value="__add__")]
        for d in dirs:
            missing = "" if os.path.isdir(d) else "  (not available)"
            if _is_books_dir(config, d):
                missing += "  · audiobooks"
            _choices.append(prompt.Choice(title=f"{library_name(config, d)}  {d}{missing}", value=d,
                                          cells=[library_name(config, d), f"{d}{missing}"]))
        if dirs:
            _choices.append(prompt.separator())
            _choices.append(prompt.Choice(title="Re-scan now", value="__rescan__"))

        choice = prompt.select("", choices=_choices,
                               header=_menu_header("Music directories", ui.plural(len(dirs), "directory", "directories")),
                               columns=prompt.SETTINGS_COLUMNS, index=_cursor)
        if not choice:
            return

        _cursor = prompt.index_of(_choices, choice)

        if choice == "__add__":
            new_root = prompt.path("Directory to add:")
            if not new_root:
                continue
            full = os.path.abspath(os.path.expanduser(new_root))
            if not os.path.isdir(full):
                ui.show_status("Not a directory.")
                continue
            if any(os.path.normcase(full) == os.path.normcase(d) for d in dirs):
                ui.show_status("Already in the list.")
                continue
            set_music_dirs(config, dirs + [full])
            _commit(config, "music_directories", "music_directory")
            n = _rescan_library(config, library_ref)
            ui.show_status(f"Added. The library has {ui.plural(n, 'track')}.")
            continue

        if choice == "__rescan__":
            n = _rescan_library(config, library_ref)
            ui.show_status(f"Re-scanned. The library has {ui.plural(n, 'track')}.")
            continue

        # An existing directory row: rename it, give it its own sort order, or
        # remove it (its tracks leave the library).
        if choice in dirs:
            name = library_name(config, choice)
            own = choice in sort_options(config)['libraries']
            act = prompt.select("", choices=[
                prompt.Choice(title="Name…", value="name", cells=["Name…", name]),
                prompt.Choice(title="Sort order…", value="sort",
                              cells=["Sort order…", _chain_summary(sort_options(config)['libraries'][choice])
                                     if own else "shared"]),
                prompt.Choice(title="Media type…", value="media",
                              cells=["Media type…", "Audiobooks" if _is_books_dir(config, choice) else "Music"]),
                prompt.Choice(title="Remove…", value="remove", cells=["Remove…", ""]),
            ], columns=prompt.SETTINGS_COLUMNS, header=_menu_header(name, choice))
            if act == "name":
                new = prompt.text("Name shown in Browse:", default=name)
                if new is not None:
                    names = dict(config.get("library_names") or {})
                    if new.strip() and new.strip() != os.path.basename(choice.rstrip(os.sep)):
                        names[choice] = new.strip()
                    else:
                        names.pop(choice, None)          # blank → back to the folder name
                    config["library_names"] = names
                    _commit(config, "library_names")
                continue
            if act == "sort":
                _pick_chain(config, choice, _menu_header(name, choice), allow_shared=True)
                continue
            if act == "media":
                # Audiobooks: chapters, speed and a saved place per book, and kept out of shuffles.
                kind = prompt.select("", choices=[prompt.Choice(title="Music", value="music"),
                                                  prompt.Choice(title="Audiobooks", value="audiobooks")],
                                     header=_menu_header(name, "Media type"),
                                     index=1 if _is_books_dir(config, choice) else 0)
                if kind:
                    types = {k: v for k, v in (config.get("library_media_types") or {}).items() if k != choice}
                    if kind == "audiobooks":
                        types[choice] = kind
                    config["library_media_types"] = types
                    _commit(config, "library_media_types")
                continue
            if act != "remove":
                continue
            if len(dirs) == 1 and not prompt.confirm(
                    "That's the only directory. Remove it and empty the library?"):
                continue
            if len(dirs) > 1 and not prompt.confirm(f"Remove {os.path.basename(choice) or choice}?"):
                continue
            set_music_dirs(config, [d for d in dirs if d != choice])
            # Its name and own sort order go with it, not left behind in config.
            config["library_names"] = {k: v for k, v in (config.get("library_names") or {}).items()
                                       if k != choice}
            config["library_sort_levels"] = {k: v for k, v in
                                             (config.get("library_sort_levels") or {}).items()
                                             if k != choice}
            config["library_media_types"] = {k: v for k, v in
                                             (config.get("library_media_types") or {}).items()
                                             if k != choice}
            _commit(config, "music_directories", "music_directory",
                    "library_names", "library_sort_levels", "library_media_types")
            n = _rescan_library(config, library_ref)
            ui.show_status(f"Removed. The library has {ui.plural(n, 'track')}.")


# Settings rows that are on/off switches: space flips them, like ↵ does.
_SETTINGS_TOGGLES = {"history", "meta_editor", "lyrics_editor",
                     "plain_text", "sort_tags", "hidden", "key_hints", "inline_art", "debug",
                     "player_meta", "player_tabs", "nerd_icons", "columns", "preview", "by_letter", "people_all"}


def _themes() -> dict:
    """Every theme Settings offers: backbone's, then backtrack's own."""
    return {**ui.THEMES, **theme.THEMES}


def _theme_cells(config: dict):
    """The Theme row's state: the chosen theme's colours and its name, worked
    out each time the row is drawn (Album art's change with the track)."""
    name = setting(config, "theme")

    def cells() -> list:
        over = theme.overrides(name, _now_playing_path())
        return prompt.theme_sample(name, over) + ["  " + _themes().get(name, ui.THEMES[ui.DEFAULT_THEME])]
    return cells


def _accent_cells(config: dict) -> list:
    """The Accent colours row's state: the two chosen, each named in itself."""
    return _named_accent(config, "accent_colour") + [" · "] + _named_accent(config, "accent_colour_2")


def _pick_accents(config: dict) -> None:
    """Settings → Accents: Terminal's two, from the terminal's own
    colours; each applies and saves as it's picked."""
    place = prompt.ListPlace()
    rows = (("accent_colour", "Accent", "the cursor, key letters, what's playing"),
            ("accent_colour_2", "Second accent", "titles, the active tab"))
    while True:
        choice = prompt.select("", choices=[
            prompt.Choice(title=label, value=key, cells=[label, lambda key=key: _named_accent(config, key)])
            for key, label, _what in rows],
            columns=prompt.SETTINGS_COLUMNS, place=place,
            header=_menu_header("Accents", " · ".join(f"{label}: {what}" for _k, label, what in rows)))
        if not choice:
            return
        label = next(lb for k, lb, _w in rows if k == choice)

        def _use(name: str, key: str = choice) -> None:
            config[key] = name
            _commit(config, key)
            theme.apply(_now_playing_path(), config)
        prompt.pick_terminal_accent(label, setting(config, choice), _use)


def _named_accent(config: dict, key: str) -> list:
    """An accent setting's colour, named in itself."""
    label, code = ui.TERMINAL_ACCENTS.get(setting(config, key)) or ui.TERMINAL_ACCENTS[ui.DEFAULT_ACCENTS[0]]
    return [(f"{code}{label}{C.RESET}", 'normal')] if C.RESET else [label]


def _now_playing_path() -> str | None:
    from backtrack.playback.session import current_now_playing
    return (current_now_playing() or {}).get('file_path')


def _pick_theme(config: dict) -> None:
    """Settings → Theme: picking one applies it and saves it at once (a track
    changing meanwhile applies the saved theme), esc when it looks right."""
    def _use(name: str) -> None:
        config["theme"] = name
        _commit(config, "theme")
        theme.apply(_now_playing_path(), config)

    prompt.pick_theme(setting(config, "theme"), _use,
                      extra={theme.ALBUM_ART: (theme.THEMES[theme.ALBUM_ART],
                                               lambda: theme.overrides(theme.ALBUM_ART, _now_playing_path()))})


_AFTER_PICK = {
    "stop":  "Stop after it",
    "list":  "Play the rest of its list",
    "queue": "Carry on with the queue",
}
_QUEUE_END = {
    "stop":         "Stop",
    "random_album": "Play an album picked at random",
}


def _option(config: dict, key: str, options: dict) -> str:
    """A setting with a fixed set of values: its value, or the default when it's not one of them."""
    value = setting(config, key)
    return value if value in options else setting({}, key)


def _pick_option(config: dict, key: str, options: dict, question: str, title: str) -> None:
    """Choose one of a setting's fixed values; the current one is marked."""
    picked = prompt.pick_option(question, options, _option(config, key, options), title)
    if picked:
        config[key] = picked


def _devices(config: dict) -> dict:
    """The outputs to pick from (name → description), the one chosen kept
    in the list while it isn't connected."""
    from backtrack.playback.libmpv import device_choices
    options = dict(device_choices()) or {"auto": "System default"}
    chosen = setting(config, "audio_device")
    if chosen not in options:
        options[chosen] = f"{chosen.split('/', 1)[-1]} (not connected)"
    return options


def _device_label(config: dict) -> str:
    """The Output device row's right column: the chosen one's description."""
    chosen = setting(config, "audio_device")
    return "System default" if chosen == "auto" else _devices(config).get(chosen, chosen)


def _pick_device(config: dict) -> None:
    _pick_option(config, "audio_device", _devices(config), "Play through:", "Output device")


def _load_key_screens() -> None:
    """Import every screen that defines keys, so the Key bindings page lists
    them all, not just the ones opened so far this run."""
    import backtrack.playback.player_ui    # noqa: F401
    import backtrack.lyrics.editor_view    # noqa: F401
    import backtrack.trim.editor           # noqa: F401
    import backtrack.menus.common          # noqa: F401
    import backtrack.menus.play            # noqa: F401
    import backtrack.menus.search          # noqa: F401
    import backtrack.menus.sorting         # noqa: F401
    import backtrack.id3.tag_handler       # noqa: F401


def _key_bindings_state() -> str:
    _load_key_screens()
    n = sum(keys.changed(a.id) for a in keys.actions())
    return f"{n} changed" if n else ui.stand_in("default")


def handle_settings(library_ref: list) -> None:
    """Run the interactive settings menu loop, applying and persisting each toggled option."""
    import copy
    _cursor = 0

    while True:
        # A fresh copy each time round, and only what this action changed is
        # saved (update_config), never the whole dict back over newer changes.
        config = load_config()
        _before = copy.deepcopy(config)

        def _bool(key: str) -> str:
            """Right-column glyph for an on/off setting."""
            return prompt.state_glyph(setting(config, key))

        _tasks = len(tasks.running())
        _prefs = len(config.get("tag_name_preferences") or {})
        _hist = len(get_history(limit=10 ** 9))

        # (value, label, current state); separators are plain strings.
        _rows: list = [
            prompt.separator("Playback"),
            ("after_pick",   "After a pick…",        _AFTER_PICK[_option(config, "after_pick", _AFTER_PICK)]),
            ("queue_end",    "Queue end…",           _QUEUE_END[_option(config, "queue_end", _QUEUE_END)]),
            prompt.separator("Sound"),
            ("output",       "Output device…",       _device_label(config)),
            ("takeover",     "DAC Takeover",         _bool("takeover")),
            prompt.separator("Lyrics"),
            ("lyrics_from",  "Lyrics from…",         lyric_files.SOURCES[_option(config, "lyrics_source", lyric_files.SOURCES)]),
            ("show_early",   "Lyrics early by…",     f"{float(setting(config, 'lyrics_show_early')):g}s"),
            prompt.separator("Player"),
            ("player_meta",  "Track details",        _bool("player_show_metadata")),
            ("people_all",   "All credits in People", _bool("player_people_all_credits")),
            ("player_tabs",  f"Tab bar · {keys.label('player.tabs')}", _bool("player_show_tabs")),
            ("inline_art",   "Art as image (iTerm2)", _bool("art_inline_images")),
            ("nerd_icons",   "Nerd Font icons",      _bool("player_nerd_font_icons")),
            prompt.separator("Appearance"),
            ("theme",        "Theme…",               _theme_cells(config)),
            *([("accents",   "Accents…",             _accent_cells(config))]
              if setting(config, "theme") in theme.ACCENTED else []),
            ("scroll_bpm",   "Scroll speed…",        f"{setting(config, 'scroll_bpm'):g} bpm"),
            prompt.separator("Browse"),
            ("columns",      f"Columns · {keys.label('list.columns')}", prompt.state_glyph(prompt.columns_shown())),
            ("preview",      f"Preview · {keys.label('list.preview')}", prompt.state_glyph(prompt.preview_shown())),
            ("by_letter",    f"Long lists by letter · {keys.label('library.letters')}", _bool("browse_by_letter")),
            ("browse_menu",  "Browse menu…",         f"{len(browse_menu_keys(config))} of {len(BROWSE_CATEGORIES)} shown"),
            prompt.separator("Library"),
            ("music_dirs",   "Music directories…",   ui.plural(len(music_dirs(config)), "directory", "directories")),
            ("hidden",       "Skip hidden files",    _bool("ignore_hidden_files")),
            ("activity",     "Activity…",            f"{_tasks} running" if _tasks else "idle"),
            prompt.separator("Sorting"),
            ("sort_order",   "Sort order…",          _chain_summary(sort_options(config)['levels'])),
            ("sort_tags",    "Sort tags",            _bool("sort_use_tags")),
            ("sort_words",   "Ignored words…",       ", ".join(config.get("sort_ignore_words") or []) or "none"),
            prompt.separator("Editors"),
            ("meta_editor",  "Metadata editor",      _bool("show_metadata_editor")),
            ("lyrics_editor", "Lyrics editor",       _bool("show_lyrics_editor")),
            ("plain_text",   f"Plain text · {keys.label('global.raw_text')}", _bool("plain_text_editing")),
            ("lead_in",      "Tap lead-in…",         f"{float(config['lyric_lead_in']):g}s"),
            ("tag_names",    "Tag names…",           ui.plural(_prefs, "override") if _prefs else ui.stand_in("none")),
            ("delimiter",    "Name separator…",      setting(config, "sort_list_delimiter")),
            prompt.separator("History"),
            ("history_list", "History…",             ui.plural(_hist, "entry", "entries")),
            ("history",      "Keep history",         _bool("history_enabled")),
            ("clear_history", "Clear history…",      ""),
            prompt.separator("App"),
            ("key_bindings", "Key bindings…",        _key_bindings_state()),
            ("key_hints",    f"[{keys.label('global.help', first=True)}] Help visible",
             prompt.state_glyph(prompt.help_toggle_shown())),
            ("debug",        "Diagnostics log",      _bool("debug")),
            ("exit",         "Quit",                 "q"),
        ]
        _labels = {r[0]: r[1] for r in _rows if isinstance(r, tuple)}
        _choices = [r if not isinstance(r, tuple)
                    else prompt.Choice(title=r[1], value=r[0], cells=[r[1], r[2]])
                    for r in _rows]

        choice = prompt.select(
            "",
            choices=_choices,
            columns=prompt.SETTINGS_COLUMNS,
            header=_menu_header("Settings"),
            index=_cursor,
            extra_hints={"list.toggle": "toggle"},
            allow_back=False,                    # the tab's top: back goes nowhere
            **prompt.space_toggles(_SETTINGS_TOGGLES),
        )

        if not choice:
            break
        if isinstance(choice, tuple):              # space on an on/off row
            choice = choice[1]

        # Stay on the row that was just acted on, rather than jumping to the top.
        _cursor = prompt.index_of(_choices, choice, _cursor)

        def _toggled(key: str, note: str = "") -> None:
            """Flip an on/off setting and report its new state the same way everywhere."""
            config[key] = not setting(config, key)
            glyph = prompt.state_glyph(config[key])
            ui.show_status(f"{_labels[choice]} {glyph}{note}")

        if choice == "activity":
            activity_centre()

        elif choice == "history":
            _toggled("history_enabled")

        elif choice == "clear_history":
            if _hist == 0:
                ui.show_status("History is already empty.")
            elif prompt.confirm(f"Delete all {ui.plural(_hist, 'history entry', 'history entries')}? It can't be undone."):
                ui.show_status("History cleared." if clear_history()
                                     else "Couldn't clear the history.")

        elif choice == "debug":
            from backbone.log import configure, log_path
            _toggled("debug", f", writing to {log_path().parent}" if not config.get("debug") else "")
            configure(bool(config.get("debug")))

        elif choice == "inline_art":
            _toggled("art_inline_images")
            if (config.get("art_inline_images") and os.environ.get("TERM_PROGRAM") != "iTerm.app"
                    and os.environ.get("LC_TERMINAL") != "iTerm2"):
                ui.show_status("On, but this isn't iTerm2, so the player keeps the text art.")

        elif choice == "key_hints":
            # Whether `[?] help` is drawn at all; `?` still shows and hides the hints.
            prompt.set_help_toggle_shown(not prompt.help_toggle_shown())

        elif choice == "history_list":
            from backtrack.menus.history import handle_history
            handle_history(library_ref[0])

        elif choice == "exit":
            raise QuitToTerminal()

        elif choice == "columns":
            # The levels above beside Browse's lists.
            prompt.set_columns_shown(not prompt.columns_shown())

        elif choice == "preview":
            # The highlighted row's details beside Browse's lists.
            prompt.set_preview_shown(not prompt.preview_shown())

        elif choice == "key_bindings":
            _load_key_screens()
            prompt.keys_editor()

        elif choice == "lyrics_from":
            _pick_option(config, "lyrics_source", lyric_files.SOURCES, "Where the player's lyrics come from:",
                         "Lyrics from")

        elif choice == "after_pick":
            _pick_option(config, "after_pick", _AFTER_PICK, "After a track picked from a list:",
                         "After a pick")

        elif choice == "queue_end":
            _pick_option(config, "queue_end", _QUEUE_END, "When the queue plays to its end:",
                         "Queue end")

        elif choice == "output":
            _pick_device(config)
        elif choice == "takeover":
            _toggled("takeover", ": the volume keys now set the output's own volume" if not setting(config, "takeover")
                     else "")

        elif choice == "player_meta":
            _toggled("player_show_metadata")
        elif choice == "player_tabs":
            _toggled("player_show_tabs")
        elif choice == "people_all":
            _toggled("player_people_all_credits")
        elif choice == "by_letter":
            _toggled("browse_by_letter")

        elif choice == "nerd_icons":
            _toggled("player_nerd_font_icons")

        elif choice == "theme":
            _pick_theme(config)

        elif choice == "accents":
            _pick_accents(config)

        elif choice == "show_early":
            seconds = prompt.number_field("Show each line this many seconds before it's sung (0: on its first word):",
                                          value=float(setting(config, 'lyrics_show_early')),
                                          minimum=0.0, maximum=2.0, step=0.05, decimals=2, unit="s")
            if seconds is not None:
                config["lyrics_show_early"] = seconds
                ui.show_status(f"Lyrics show {seconds:g}s early.")

        elif choice == "lead_in":
            seconds = prompt.number_field("Move tapped timings this many seconds earlier, for reaction time:",
                                          value=float(config["lyric_lead_in"]),
                                          minimum=0.0, maximum=5.0, step=0.05, decimals=2, unit="s")
            if seconds is not None:
                config["lyric_lead_in"] = seconds
                ui.show_status(f"Tap lead-in set to {seconds:g}s.")

        elif choice == "scroll_bpm":
            bpm = prompt.number_field("Scrolling text speed, in beats a minute:",
                                      value=int(setting(config, 'scroll_bpm')),
                                      minimum=1, maximum=600, unit="bpm")
            if bpm is not None:
                config["scroll_bpm"] = bpm
                ui.set_marquee_bpm(bpm)
                ui.show_status(f"Scrolling text at {bpm} bpm.")

        elif choice == "meta_editor":
            _toggled("show_metadata_editor")

        elif choice == "lyrics_editor":
            _toggled("show_lyrics_editor")

        elif choice == "plain_text":
            _toggled("plain_text_editing")

        elif choice == "tag_names":
            _handle_tag_name_preferences()
            config = load_config()  # pick up changes written by the sub-handler
            continue

        elif choice == "delimiter":
            current = setting(config, "sort_list_delimiter")
            picked = prompt.select(
                f"Separator between names in a sort value, now {current}:",
                choices=["/ (slash)", "| (pipe)", "; (semicolon)", ", (comma)"],
            )
            if picked:
                delim = picked.split()[0]
                config["sort_list_delimiter"] = delim
                ui.show_status(f"Names in sort values are now separated by {delim}")

        elif choice == "browse_menu":
            _edit_browse_menu(config)

        elif choice == "sort_order":
            _pick_chain(config, None, _menu_header("Sort order"))

        elif choice == "sort_tags":
            _toggled("sort_use_tags")

        elif choice == "sort_words":
            words = _words_setting(config.get("sort_ignore_words") or [])
            if words is not None:
                config["sort_ignore_words"] = words

        elif choice == "music_dirs":
            _music_dirs_menu(config, library_ref)

        elif choice == "hidden":
            # Both states need a re-scan before the library reflects the change.
            _toggled("ignore_hidden_files", ", re-scan to apply.")

        if changed_keys(_before, config):
            update_config(changed_keys(_before, config))
            if {"takeover", "audio_device"} & set(changed_keys(_before, config)):
                import threading
                from backtrack.playback.session import active_session
                # The track playing takes it now, not from the next; in the
                # background, as mpv takes a moment to switch outputs.
                threading.Thread(target=active_session().reload, name='reload', daemon=True).start()


def _edit_browse_menu(config: dict) -> None:
    """Settings → Browse menu: ↵ or space shows or hides a category, J/K move a
    shown one. Shown ones are listed first, in menu order; changes save as
    they're made."""
    cursor = 0
    follow = None          # the row to keep the cursor on once the list reorders

    def _move(key: str, delta: int) -> bool:
        shown = browse_menu_keys(config)
        if key not in shown:
            return False
        i = shown.index(key)
        j = i + delta
        if not 0 <= j < len(shown):
            return False
        shown[i], shown[j] = shown[j], shown[i]
        config["browse_menu"] = shown
        _commit(config, "browse_menu")
        return True

    while True:
        shown = browse_menu_keys(config)
        hidden = [k for k in BROWSE_CATEGORIES if k not in shown]
        choices: list = [prompt.Choice(title=BROWSE_CATEGORIES[k][0], value=k,
                                       cells=[BROWSE_CATEGORIES[k][0], prompt.ON_GLYPH]) for k in shown]
        if hidden:
            choices.append(prompt.separator("Hidden"))
            choices += [prompt.Choice(title=BROWSE_CATEGORIES[k][0], value=k,
                                      cells=[BROWSE_CATEGORIES[k][0], prompt.OFF_GLYPH]) for k in hidden]
        choices += [prompt.separator(), prompt.Choice(title="Reset to default", value="__reset__")]
        if follow:
            cursor, follow = prompt.index_of(choices, follow, cursor), None
        sel = prompt.select("", choices=choices, columns=prompt.SETTINGS_COLUMNS,
                            header=_menu_header("Browse menu", f"{len(shown)} of {len(BROWSE_CATEGORIES)} shown"),
                            index=cursor, extra_hints={"list.toggle": "show/hide"}, on_move=_move,
                            **prompt.space_toggles(set(BROWSE_CATEGORIES)))
        if not sel:
            return
        if sel == "__reset__":
            config["browse_menu"] = list(DEFAULT_BROWSE_MENU)
            _commit(config, "browse_menu")
            continue
        key = sel[1] if isinstance(sel, tuple) else sel
        shown = browse_menu_keys(config)             # J/K may have reordered it
        if key not in shown:
            shown.append(key)                        # shown again, at the end
        elif len(shown) > 1:
            shown.remove(key)
        else:
            ui.show_status("Browse needs at least one category.")
        config["browse_menu"] = shown
        _commit(config, "browse_menu")
        follow = key

"""The lyrics editor's keys: what each key does in each mode (the line and
word lists, TAP, AUDITION, the timestamp editor), plus the mouse, the review
walkthrough and the shared player transport. Mixed into the editor session,
whose state and actions these read and call."""
from __future__ import annotations
import copy
from backtrack.id3.tag_formats import load_id3
import os
from backtrack.music_library import format_value_list
from backbone import keys, ui
from backbone.prompt import disable_mouse, enable_mouse
from backbone.prompt.core import _set_raw, _restore_term_attrs
from backbone.prompt import text as _prompt_text
from backbone.prompt.core import FOOTER_ACTIONS, footer_click_action
from backbone import prompt as _promptmod
from backbone.prompt import chrome as _prompt_chrome
from backtrack.lyrics import bkts, text as _lt
from backtrack.lyrics.md_overlay import _SD_SCOPES, _sd_scope, mid_line_direction
from backtrack.lyrics.time_fields import _EDIT_END, _EDIT_START, _ts_parts
from backtrack.lyrics.sync_doc import SOURCE_TRANSCRIPT, _clear_seg_timing, _make_stage_dir, _seg_timed
from backtrack.lyrics.verify import _make_dead_air
from backtrack.lyrics.editor_view import AUDITION, EDIT, SEG, TAP, WORD, _AUD_COARSE, _AUD_STEP, _HAS_AUDIO
from backbone.log import log
from backbone.nav import QuitToTerminal
from backtrack import tuning as tune

def _np_transport(action: str) -> None:
    """Drive the shared session behind the now-playing box from within the
    editor, through the app's transport handler (see main._wire_playback)."""
    if _prompt_chrome._transport_handler is not None:
        _prompt_chrome._transport_handler(action)


_QUIT = object()     # a key handler's "leave the editor" (Esc; q quits the app)

# Seconds each nudge moves a timestamp in the line and word lists, and each
# seek moves TAP's audio. AUDITION moves the whole line by ear.
_LIST_NUDGES = {'lyrics.back_025': -0.25, 'lyrics.fwd_025': 0.25, 'lyrics.back_01': -0.1,
                'lyrics.fwd_01': 0.1, 'lyrics.back_1': -1.0, 'lyrics.fwd_1': 1.0}
_TAP_SEEKS = {'lyrics_tap.back_5': -5.0, 'lyrics_tap.fwd_5': 5.0,
              'lyrics_tap.back_1': -1.0, 'lyrics_tap.fwd_1': 1.0}
_AUD_SHIFTS = {'lyrics_audition.back_step': -_AUD_STEP, 'lyrics_audition.fwd_step': _AUD_STEP,
               'lyrics_audition.back_coarse': -_AUD_COARSE, 'lyrics_audition.fwd_coarse': _AUD_COARSE}


class _KeyHandlers:
    """Key handling for `lyrics_editor._Session`."""

    # Now-playing box (shared session) transport from the editor: Ctrl-P/N/B,
    # and Ctrl-O to open the full player over the editor, typed or
    # clicked in the hint bar (replayed below).
    def _transport(self, key) -> bool:
        act = keys.action(key, 'global')
        if act in ('global.playpause', 'global.next', 'global.prev'):
            _np_transport(act.split('.')[1])
            return True
        if act == 'global.player' and _prompt_chrome._player_opener is not None:
            _prompt_chrome._player_opener()
            enable_mouse()
            self.w.anchor_reset()
            return True
        return False

    def _on_key(self, key: str) -> object:
        """One key: the shared transport and hint keys, the mouse, the review
        walkthrough, then whatever the current mode does with it. Returns _QUIT
        to leave the editor."""
        if self.mode != TAP and self._transport(key):      # tap sync has those keys for its own audio
            return
        if _promptmod.is_hints_key(key, key_free=self.mode != EDIT):
            _promptmod.toggle_hints()
            self.w.anchor_reset()
            return

        # Mouse: scroll navigates; a click positions the cursor on a row.
        if key in ('SCROLL_UP', 'SCROLL_DOWN'):
            scope = 'lyrics_audition' if self.mode == AUDITION else 'lyrics'
            bound = keys.of(f"{scope}.{'up' if key == 'SCROLL_UP' else 'down'}")
            if not bound:
                return
            key = bound[0]
        elif key.startswith(('MOUSE_CLICK:', 'MOUSE_RELEASE:')):
            # A click on the now-playing box drives the shared session: the
            # ⏯/⏭ icons play-pause/skip, elsewhere opens the full player.
            if key.startswith('MOUSE_CLICK:'):
                _mp = key.split(':')
                _mr = int(_mp[2]) if len(_mp) > 2 else 0
                _mc = int(_mp[3]) if len(_mp) > 3 else 1
                _act = footer_click_action(_mr, _mc)
                if _act in FOOTER_ACTIONS:
                    _np_transport(_act); return
                if _act == 'open':
                    if _prompt_chrome._player_opener is not None:
                        _prompt_chrome._player_opener()
                        enable_mouse()
                        self.w.anchor_reset()
                    return
            # Only the press acts; the paired release is swallowed so one
            # physical click is one logical action.  A click on a footer-hint
            # glyph replays that key through the switch below; otherwise
            # `hit_map` (from the last _draw) maps a rendered line index to its
            # item (the widget draws line[i] at row w.row + top_margin() + i, so
            # invert that). Clicking the ALREADY-current line opens its word
            # view; a not-yet-current line is made current first (double-click).
            _hk = None
            if key.startswith('MOUSE_CLICK:') and self.w.row is not None:
                parts = key.split(':')
                r = int(parts[2]) if len(parts) > 2 else 0
                col = int(parts[3]) if len(parts) > 3 else 1
                line_idx = r - self.w.row - ui.top_margin()
                _hk = self.hint_cells.get((line_idx, col))
                # A click on AUDITION's progress bar moves the playhead there:
                # the clip queue is abandoned (the clicked point is nobody's
                # boundary) and playback runs on open-ended from that spot.
                if _hk is None and self.prog_geo is not None and self.total_s > 0:
                    _pl, _pc, _pw = self.prog_geo
                    # the '[' / ']' caps count as the two ends
                    if line_idx == _pl and _pc - 1 <= col <= _pc + _pw:
                        _frac = (col - _pc) / (_pw - 1) if _pw > 1 else 0.0
                        self.aud_queue = []
                        self.aud_now = None
                        # stop just shy of the end, like SESSION.seek does, so
                        # clicking the far right doesn't run the track out
                        self.do_preview(min(max(0.0, min(1.0, _frac)) * self.total_s,
                                       max(0.0, self.total_s - tune.SEEK_END_MARGIN_S)))
                        return
                if _hk is None and self.mode in (SEG, WORD):
                    target = self.hit_map.get(line_idx)
                    if target is not None:
                        _t = self.segs[target] if target < len(self.segs) else {}
                        if self.mode == SEG and target == self.cursor:
                            if self.source == SOURCE_TRANSCRIPT and _t.get("words"):
                                self.seg_cursor = target
                                self.mode = WORD; self.cursor = 0; self.viewport = 0
                            elif _t.get("kind") == "dead_air" and _t.get("start") is not None:
                                self.do_recategorise(target)
                        else:
                            self.cursor = target
            if _hk is None:
                return
            key = _hk           # replay the clicked hint's key through the switch
            if self._transport(key):
                return
            if _promptmod.is_hints_key(key, key_free=False):
                _promptmod.toggle_hints()
                self.w.anchor_reset()
                return

        # Review walkthrough (layered over SEG): Tab/⇧Tab step between flagged
        # lines, Esc leaves review; every other key falls through so you fix
        # the current line in place with the normal editing keys.
        if self.review_phase and self.mode == SEG:
            act = keys.action(key, 'lyrics_lines')
            if act == 'lyrics_lines.review_next':
                self._review_advance(1); return
            if act == 'lyrics_lines.review_prev':
                self._review_advance(-1); return
            if act == 'lyrics.back':
                self.review_phase = None
                self.review_program = None
                ui.show_status("Left review.")
                return

        if self.mode == EDIT:
            return self._keys_edit(key)
        if self.mode == TAP:
            return self._keys_tap(key)
        if self.mode == AUDITION:
            return self._keys_audition(key)
        return self._keys_list(key)

    def _keys_edit(self, key: str) -> object:
        """Keys in the timestamp editor."""
        if keys.pressed(key, 'field.cancel'):
            self.mode = self.prev_mode
        elif keys.pressed(key, 'field.submit'):
            self._edit_apply()
            self.mode = self.prev_mode
        elif keys.pressed(key, 'lyrics_edit.playhead'):
            # Grab the live audio playhead into the focused start/end bound.
            _pm, _ps, _pms = _ts_parts(round(self.play_pos, 3))
            _bound = _EDIT_START if self.edit['fi'] < 3 else _EDIT_END
            for _fk, _v in zip(_bound, (_pm, _ps, _pms)):
                self.edit['fields'][_fk] = list(_v)
            self.edit['fresh'] = False
        else:
            self._edit_field_key(key)
        return

    def _keys_tap(self, key: str) -> object:
        """Keys in TAP mode: space/↵ stamps the current line as the audio reaches it."""
        n = len(self.segs)
        act = keys.action(key, 'lyrics_tap')
        if key == 'CTRL_C' or act == 'lyrics_tap.quit':
            if not self._may_quit(): return
            self.do_stop(); raise QuitToTerminal()
        elif act == 'lyrics_tap.save':
            self.do_save()
        elif act == 'lyrics_tap.undo':
            self.do_undo()
        elif act == 'lyrics_tap.back':
            self.mode = SEG; self.do_stop()
        elif act == 'lyrics_tap.play':
            if self.playing:
                self.do_stop()
            else:
                self.do_preview(self.play_pos)  # resume from where we paused
        elif act == 'lyrics_tap.stamp' and self.cursor < n:
            old_start    = self.segs[self.cursor].get("start")
            old_prev_end = self.segs[self.cursor - 1].get("end") if self.cursor > 0 else None
            corrected    = round(self.play_pos + self.tap_offset_s, 3)
            self.segs[self.cursor]["start"] = max(0.0, corrected)
            # The line before ends where this starts, unless it has an end of
            # its own (not just the one an earlier tap of this line gave it).
            if self.cursor > 0 and old_prev_end in (None, old_start):
                self.segs[self.cursor - 1]["end"] = self.segs[self.cursor]["start"]
            self.undo_stack.append(('tap', self.cursor, old_start, old_prev_end))
            self.dirty = True
            if self.cursor < n - 1:
                self.cursor += 1
            else:
                self.mode = SEG; self.do_stop()  # reached end: done
        elif act in _TAP_SEEKS:
            self.tap_seek(_TAP_SEEKS[act])
        elif act == 'lyrics_tap.line_back' and self.cursor > 0:
            self.cursor -= 1
            self.do_preview(self.tap_lead(self.cursor))
        elif act == 'lyrics_tap.skip' and self.cursor < n - 1:
            self.cursor += 1
        return

    def _keys_audition(self, key: str) -> object:
        """Keys in AUDITION: hear a line's start and end, and move it by ear."""
        n = len(self.segs)
        if self.aud_editing:
            # inline timestamp editor at the bottom of the audition view
            if key == 'CTRL_C' or keys.pressed(key, 'lyrics_audition.quit'):
                if not self._may_quit(): return
                self.aud_editing = False; self.do_stop(); raise QuitToTerminal()
            elif keys.pressed(key, 'field.cancel'):
                self.aud_editing = False                 # cancel, keep listening
            elif keys.pressed(key, 'field.submit'):
                self._edit_apply(); self.aud_editing = False
                self._aud_clips('line')                  # hear the line in context
            else:
                self._edit_field_key(key)
            return
        act = keys.action(key, 'lyrics_audition')
        if key == 'CTRL_C' or act == 'lyrics_audition.quit':
            if not self._may_quit(): return
            self.do_stop(); raise QuitToTerminal()
        elif act == 'lyrics_audition.back':
            self.mode = SEG; self.do_stop(); self.aud_now = None
        elif act == 'lyrics_audition.up':
            self.cursor = max(0, self.cursor - 1); self._aud_clips('line')
        elif act == 'lyrics_audition.down':
            self.cursor = min(n - 1, self.cursor + 1); self._aud_clips('line')
        elif act == 'lyrics_audition.whole':
            self._aud_clips('line')          # play the whole line
        # move the whole line by ear (both timestamps together):
        elif act in _AUD_SHIFTS:
            self._aud_shift(_AUD_SHIFTS[act])
        elif act == 'lyrics_audition.hear_start':
            self._aud_clips('start')         # hear the start boundary (no change)
        elif act == 'lyrics_audition.hear_end':
            self._aud_clips('end')           # hear the end boundary (no change)
        elif act == 'lyrics_audition.undo':
            self.do_undo(); self._aud_clips('line')
        elif act == 'lyrics_audition.edit':
            # open the inline timestamp editor for this line
            if self.segs and self.cursor < len(self.segs):
                self.do_stop(); self.aud_now = None
                self.prev_mode   = SEG       # audition edits the line (a seg)
                self.aud_editing = True
                self._edit_prefill()
        elif act == 'lyrics_audition.play':
            if self.playing: self.do_stop(); self.aud_now = None
            else:       self._aud_clips('line')
        return

    def _keys_list(self, key: str) -> object:
        """Keys in the line list (SEG) and the word list (WORD)."""
        items = self.segs if self.mode == SEG else self.cur_words()
        n_i   = len(items)

        act = keys.action(key, 'lyrics_lines' if self.mode == SEG else 'lyrics_words')
        name = act.split('.', 1)[1] if act and act.startswith(('lyrics.', 'lyrics_lines.', 'lyrics_words.')) else None
        line = act.startswith('lyrics_lines.') if act else False

        if key == 'CTRL_C' or act == 'lyrics.quit':
            if not self._may_quit(): return
            if self.playing: self.do_stop()
            raise QuitToTerminal()
        elif act == 'lyrics.back' and self.mode == SEG:      # back to the tag editor
            if not self._may_quit(): return
            if self.playing: self.do_stop()
            return _QUIT
        elif act == 'lyrics.back':                           # words: back to the lines
            self.mode = SEG; self.cursor = self.seg_cursor; self.viewport = max(0, self.seg_cursor - 2)
        elif line and name == 'more':      # the full key list, or back to the short one
            self.show_hints = not self.show_hints
        elif act == 'lyrics.save':
            self.do_save()
        elif act == 'lyrics.write' and self.source == SOURCE_TRANSCRIPT:
            return self._commit_to_transcript()
        elif act == 'lyrics.verify' and self.source == SOURCE_TRANSCRIPT:
            self.do_verify()
        elif line and name == 'speaker_split' and self.source == SOURCE_TRANSCRIPT:
            self.do_speaker_split()
        elif act == 'lyrics.undo':
            self.do_undo()
        elif act == 'lyrics.up':
            self.cursor = max(0, self.cursor - 1)
        elif act == 'lyrics.down':
            self.cursor = min(n_i - 1, max(0, self.cursor + 1))
        elif line and name == 'mark':
            self.selected.symmetric_difference_update({self.cursor})
        elif line and name == 'credits':
            return self._add_credits()
        elif line and name == 'export' and self.source == SOURCE_TRANSCRIPT:
            return self._export()
        elif line and name == 'dead_air':
            return self._add_gap()
        elif line and name == 'delete':
            return self._delete_inserted()
        elif line and name == 'label':
            return self._relabel()
        elif line and name == 'air_dir':
            self.do_recategorise(self.cursor)
        elif line and name in ('review', 'review_dirs', 'review_long'):
            self._review_enter({'review': 'issues', 'review_dirs': 'dirs', 'review_long': 'long'}[name])
        elif line and name == 'split':
            self.do_smart_split()
        elif line and name == 'kind':
            return self._cycle_direction()
        elif line and name == 'fill_gaps':
            return self._fill_gaps()
        elif line and name == 'shift_all':
            return self._shift_all()
        elif line and name == 'clear':
            self._clear_timings(sorted(self.selected) if self.selected else [self.cursor])
        elif line and name == 'clear_all':
            return self._clear_all_timings()
        elif line and name == 'overlay':
            return self._toggle_overlay()
        elif line and name == 'commit_dirs':
            return self._commit_directions()
        elif line and name == 'tap':
            if _HAS_AUDIO and self.segs:
                self.tap_begin()
        elif line and name == 'audition':
            if _HAS_AUDIO and self.mp is not None and self.segs:
                self.mode = AUDITION
                self._aud_clips('line')   # landing on a line plays it whole
            elif not _HAS_AUDIO:
                ui.show_error("audition needs mpv")
        elif line and name == 'words' and self.source == SOURCE_TRANSCRIPT:
            if self.segs and self.cursor < len(self.segs) and self.segs[self.cursor].get("words"):
                self.seg_cursor = self.cursor
                self.mode = WORD; self.cursor = 0; self.viewport = 0
        elif act == 'lyrics.edit':
            return self._open_editor()
        elif act == 'lyrics.play':
            return self._play_toggle()
        elif line and name in ('move_up', 'move_down'):
            self._move_line(-1 if name == 'move_up' else 1)
        elif line and name == 'join':
            return self._join_next()
        elif act == 'lyrics_words.split':
            return self._split_at_word()
        elif act in _LIST_NUDGES:
            if self.mode == SEG:
                tgts = sorted(self.selected) if self.selected else [self.cursor]
                if self.segs[self.cursor].get("start") is None:
                    ui.show_status(f"No timestamp set: press {keys.label('lyrics.edit', first=True)} to enter one.")
                else:
                    self.apply_segs(tgts, _LIST_NUDGES[act])
            else:
                self.apply_word(self.seg_cursor, self.cursor, _LIST_NUDGES[act])

    def _move_line(self, delta: int) -> None:
        """J/K: swap the line under the cursor with the one above (-1) or below (+1)."""
        j = self.cursor + delta
        if self.segs and 0 <= j < len(self.segs):
            self.undo_stack.append(('snapshot', list(self.segs)))
            self.segs[self.cursor], self.segs[j] = self.segs[j], self.segs[self.cursor]
            self.cursor = j
            self.dirty = True
            self.refresh_overlay()

    def _commit_to_transcript(self) -> object:
        """W: after a y/N, write the spoken words back to the transcript JSON (and .srt)."""
        _restore_term_attrs(self.fd, self.old)
        disable_mouse()                 # the app's screen keeps it on (ui.enter_alt_screen)
        _ans = _prompt_text(
            f"Write the transcript to {bkts.label(self.aux['jpath'])}? (y/N)")
        _set_raw(self.fd)
        enable_mouse()
        self.w.anchor_reset()
        if not (_ans or "").strip().lower().startswith("y"):
            ui.show_status("Cancelled.")
        elif self.do_commit():  # writes transcript.json + refreshes fingerprint;
            self.do_save()      # False (with its reason shown) if it couldn't
            ui.show_status(f"Written to {bkts.label(self.aux['jpath'])}.")

    def _export(self) -> object:
        """E: the dialogue as it shows (speakers, manner, stage directions, these
        segments, saved or not) written as the track's SYLT tag or a lyrics file
        beside it; or a .bkts's script and transcript as loose files."""
        from backtrack.lyrics import files as lyric_files
        from backtrack.lyrics.formats import _find_markdown_for_audio, save_sylt_entries
        md = self.md_path or _find_markdown_for_audio(self.mp3_path)
        if not md:
            ui.show_status("There's no script to take speakers and directions from.")
            return None
        packed = bkts.source_of(self.aux['jpath'])
        options = {'sylt': "SYLT tag on this track",
                   **{fmt: f".{fmt} beside the track ({desc})" for fmt, desc in lyric_files.FORMATS.items()},
                   **({'unpack': "Its script and transcript, as loose .md and .json"} if packed else {})}
        _restore_term_attrs(self.fd, self.old)
        disable_mouse()                 # the app's screen keeps it on (ui.enter_alt_screen)
        try:
            what = _promptmod.pick_option("Export the lyrics as:", options, None, "Export")
            if not what:
                return None
            stem = os.path.splitext(self.mp3_path)[0]
            if what == 'unpack':
                targets = [(stem + '.md', md), (stem + '.json', self.aux['jpath'])]
                there = [t for t, _src in targets if os.path.exists(t)]
                if there and not (_prompt_text(f"Replace {' and '.join(os.path.basename(t) for t in there)}? (y/N)")
                                  or "").strip().lower().startswith("y"):
                    return None
                for target, src in targets:
                    with open(src, encoding='utf-8') as fh:
                        text = fh.read()
                    with open(target, 'w', encoding='utf-8') as fh:
                        fh.write(text)
                ui.show_status(f"Wrote {os.path.basename(stem)}.md and .json"
                               + (": edits not yet written with W aren't in them" if self.dirty else ""))
                return None
            rows = lyric_files.dialogue_rows(self.segs, md, self.aux.get('meta', {}).get('direction_kinds'))
            if what == 'sylt':
                if load_id3(self.mp3_path).getall('SYLT') and not (
                        _prompt_text("Replace the track's synced lyrics (SYLT)? (y/N)") or "").strip().lower().startswith("y"):
                    return None
                save_sylt_entries(self.mp3_path, rows)
                ui.show_status(f"Wrote {ui.plural(len(rows), 'line')} to the SYLT tag.")
                return None
            target = f"{stem}.{what}"
            if os.path.exists(target) and not (
                    _prompt_text(f"Replace {os.path.basename(target)}? (y/N)") or "").strip().lower().startswith("y"):
                return None
            written, n = lyric_files.export_file(self.mp3_path, what, rows=rows)
            ui.show_status(f"Wrote {ui.plural(n, 'line')} to {os.path.basename(written)}.")
        except Exception as exc:
            log.warning("export from the lyric editor failed: %s", exc)
            ui.show_error(f"couldn't export: {exc}")
        finally:
            _set_raw(self.fd)
            enable_mouse()
            self.w.anchor_reset()
        return None

    def _add_credits(self) -> object:
        """c: append the composer and lyricist tags as credit lines (shown, never exported)."""
        try:
            from mutagen.id3 import ID3
            _aud = load_id3(self.mp3_path)
            _credits: list[str] = []
            _tcom = _aud.getall('TCOM')
            if _tcom:
                _credits.append("Music by: " + format_value_list(list(_tcom)))
            _text = _aud.getall('TEXT')
            if _text:
                _credits.append("Words by: " + format_value_list(list(_text)))
            if _credits:
                for _cl in _credits:
                    # Mark as 'credit' so it's shown but excluded from the
                    # spoken-word transcript.json export (do_commit).
                    self.segs.append({"text": _cl, "kind": "credit"})
                self.cursor = len(self.segs) - 1
                self.dirty = True
                self.refresh_overlay()  # seg count changed: re-derive before_si
            else:
                ui.show_status("No composer or lyricist tags found.")
        except Exception as _ce:
            ui.show_error(f"couldn't read tags: {_ce}")

    def _add_gap(self) -> object:
        """a: insert dead air, or a stage direction, at the cursor or before the first line."""
        _restore_term_attrs(self.fd, self.old)
        disable_mouse()                 # the app's screen keeps it on (ui.enter_alt_screen)
        # At position 0 offer inserting before the first item (track intro)
        # whenever it starts after 0:00, including before an initial stage
        # direction, so you can place silence ahead of it.
        _insert_before = (self.cursor == 0 and self.segs
                          and (self.segs[0].get("start") or 0) > 0)
        if _insert_before:
            _where = _prompt_text("Insert before first segment (b) or after cursor (a)?")
            _insert_before = (_where or "").strip().lower().startswith("b")
        _dur_s = _prompt_text("Dead air, in seconds:")
        _label = _prompt_text("Stage direction, or blank for silence:")
        _set_raw(self.fd)
        enable_mouse()
        self.w.anchor_reset()
        if _dur_s is not None:
            try:
                _dur = float(_dur_s.strip())
                if _dur > 0:
                    if _insert_before:
                        _end   = round(float(self.segs[0].get("start") or 0), 3)
                        _start = max(0.0, _end - _dur)
                        _air   = _make_dead_air(_start, _end, (_label or "").strip())
                        self.segs.insert(0, _air)
                        # cursor stays at 0, which is now the new dead air
                    else:
                        _ref   = self.segs[self.cursor].get("end") if self.segs and self.cursor < len(self.segs) else None
                        _start = round(float(_ref or 0), 3)
                        _air   = _make_dead_air(_start, _start + _dur, (_label or "").strip())
                        self.segs.insert(self.cursor + 1, _air)
                        self.cursor += 1
                    self.dirty = True
                    self.refresh_overlay()
            except ValueError:
                ui.show_status("That isn't a number of seconds.")

    def _delete_inserted(self) -> object:
        """d: delete the dead air or stage direction under the cursor."""
        if self.segs and self.cursor < len(self.segs) and self.segs[self.cursor].get("kind") in ("dead_air", "stage_dir"):
            self.undo_stack.append(('delete', self.cursor, self.segs[self.cursor]))
            self.segs.pop(self.cursor)
            self.cursor = min(self.cursor, len(self.segs) - 1)
            self.dirty = True
            self.refresh_overlay()
        else:
            ui.show_status("Only dead air / stage direction segments can be deleted here.")

    def _relabel(self) -> object:
        """l: retype the text of the dead air or stage direction under the cursor."""
        if self.segs and self.cursor < len(self.segs) and self.segs[self.cursor].get("kind") in ("dead_air", "stage_dir"):
            _cur_lbl = self.segs[self.cursor].get("text", "")
            _restore_term_attrs(self.fd, self.old)
            disable_mouse()                 # the app's screen keeps it on (ui.enter_alt_screen)
            _prompt = ("Stage direction text:" if self.segs[self.cursor].get("kind") == "stage_dir"
                       else "Stage direction, or blank for silence:")
            _new_lbl = _prompt_text(_prompt, default=_cur_lbl)
            _set_raw(self.fd)
            enable_mouse()
            self.w.anchor_reset()
            if _new_lbl is not None:
                self.segs[self.cursor]["text"] = _new_lbl.strip()
                self.dirty = True
                self.refresh_overlay()  # text changed: re-reconcile the overlay
        else:
            ui.show_status("Cursor is not on a dead air or stage direction segment.")

    def _cycle_direction(self) -> object:
        """x: cycle the stage direction under the cursor through inline / tone /
        external; on a line, flip the mid-line direction just above it between
        tone and action."""
        _sd = self.segs[self.cursor] if (self.segs and self.cursor < len(self.segs)) else None
        _mid = mid_line_direction(self.md_overlay, self.cursor)
        if not (_sd and _sd.get('kind') == 'stage_dir') and _mid:
            kinds = self.aux.setdefault('meta', {}).setdefault('direction_kinds', {})
            kinds[_lt.norm(_mid['text'])] = 'action' if _mid['tone'] else 'tone'
            self.dirty = True
            self.refresh_overlay()
            ui.show_status(f"({_mid['text']}): {'action' if _mid['tone'] else 'tone'}")
        elif not (_sd and _sd.get('kind') == 'stage_dir'):
            ui.show_status("The cursor isn't on a stage direction.")
        else:
            _next = _SD_SCOPES[(_SD_SCOPES.index(_sd_scope(_sd)) + 1) % len(_SD_SCOPES)]
            self.undo_stack.append(('snapshot', list(self.segs)))
            self.segs[self.cursor] = {**_sd, 'scope': _next}
            self.dirty = True
            self.refresh_overlay()
            ui.show_status(f"Stage direction is now {_next}")

    def _clear_timings(self, idxs: list[int]) -> bool:
        """The lines' timings gone, words' too: untimed, for tap sync to stamp
        again. One undo. Whether any had one."""
        timed = [i for i in idxs if i < len(self.segs) and _seg_timed(self.segs[i])]
        if not timed:
            ui.show_status("No timing to clear there.")
            return False
        self.undo_stack.append(('snapshot', copy.deepcopy(self.segs)))
        for i in timed:
            _clear_seg_timing(self.segs[i])
        self.dirty = True
        ui.show_status(f"Cleared the timing of {ui.plural(len(timed), 'line')}: "
                       f"{keys.label('lyrics.undo', first=True)} undoes it.")
        return True

    def _clear_all_timings(self) -> object:
        """Z: every line's timing cleared, after a confirm screen."""
        timed = [i for i, seg in enumerate(self.segs) if _seg_timed(seg)]
        if not timed:
            ui.show_status("No line has a timing to clear.")
            return None
        _restore_term_attrs(self.fd, self.old)
        disable_mouse()                 # the app's screen keeps it on (ui.enter_alt_screen)
        try:
            sure = _promptmod.confirm(f"Clear the timings of all {ui.plural(len(timed), 'line')}? "
                                      "Nothing is saved until you save.")
        finally:
            _set_raw(self.fd)
            enable_mouse()
            self.w.anchor_reset()
        if sure:
            self._clear_timings(timed)
        return None

    def _shift_all(self) -> object:
        """o: move every timed line, words and all, by a number of seconds
        typed in (negative: earlier), no further back than 0:00. One undo."""
        timed = [i for i, seg in enumerate(self.segs) if seg.get("start") is not None]
        if not timed:
            ui.show_status("No line has a timestamp to shift.")
            return None
        _restore_term_attrs(self.fd, self.old)
        disable_mouse()                 # the app's screen keeps it on (ui.enter_alt_screen)
        try:
            ans = _prompt_text("Shift every line by how many seconds? (e.g. 1.5 later, -0.3 earlier)")
        finally:
            _set_raw(self.fd)
            enable_mouse()
            self.w.anchor_reset()
        if not (ans or "").strip():
            return None
        try:
            delta = float(ans.strip().replace(",", ".").removesuffix("s"))
        except ValueError:
            ui.show_error(f"“{ans.strip()}” isn't a number of seconds")
            return None
        earliest = min(t for i in timed for t in (self.segs[i]["start"],
                       *(w["start"] for w in self.segs[i].get("words", []) if w.get("start") is not None)))
        held = earliest + delta < 0
        delta = round(max(delta, -earliest), 3)
        if not delta:
            ui.show_status("Nothing moved: the first line is at 0:00 already.")
            return None
        self.apply_segs(timed, delta)
        ui.show_status(f"Moved {ui.plural(len(timed), 'line')} {abs(delta):g}s {'later' if delta > 0 else 'earlier'}"
                       + (" (as far as 0:00)" if held else "") + f": {keys.label('lyrics.undo', first=True)} undoes it.")
        return None

    def _fill_gaps(self) -> object:
        """r: fill the gaps between timed lines with dead air, and time any untimed
        stage direction that sits between two timed lines."""
        _restore_term_attrs(self.fd, self.old)
        disable_mouse()                 # the app's screen keeps it on (ui.enter_alt_screen)
        _inserted = 0; _timed = 0
        _i = 0
        _new_segs: list[dict] = []
        while _i < len(self.segs):
            _cur = self.segs[_i]
            # Auto-time an untimed stage_dir that sits between two timed segs
            if (_cur.get("kind") == "stage_dir" and _cur.get("start") is None):
                _prev_t = _new_segs[-1].get("end") if _new_segs else None
                _next_t = next((self.segs[j].get("start") for j in range(_i + 1, len(self.segs))
                                if self.segs[j].get("start") is not None), None)
                if _prev_t is not None and _next_t is not None:
                    _cur = dict(_cur)
                    _cur["start"] = round(float(_prev_t), 3)
                    _cur["end"]   = round(float(_next_t), 3)
                    _timed += 1
            _new_segs.append(_cur)
            _nxt = self.segs[_i + 1] if _i + 1 < len(self.segs) else None
            _skip_kinds = ("dead_air", "stage_dir")
            if (_nxt is not None
                    and _cur.get("end") is not None
                    and _nxt.get("start") is not None
                    and _nxt["start"] - _cur["end"] >= tune.LYRIC_AIR_THRESHOLD_S
                    and _nxt.get("kind") not in _skip_kinds
                    and _cur.get("kind") not in _skip_kinds):
                _gap_start = float(_cur["end"])
                _gap_end   = float(_nxt["start"])
                _gap       = round(_gap_end - _gap_start, 3)
                if self.mp is not None:
                    _play_from = max(0.0, _gap_start - 0.3)
                    self.mp.play_from(_play_from)
                _lbl = _prompt_text(
                    f"A {_gap}s gap. Stage direction? (blank for silence, skip to leave it):")
                if self.mp is not None and self.mp.is_playing():
                    self.mp.pause()
                if _lbl is not None and _lbl.strip().lower() != 'skip':
                    _new_segs.append(_make_dead_air(_gap_start, _gap_end, _lbl.strip()))
                    _inserted += 1
            _i += 1
        self.segs[:] = _new_segs
        if _inserted:
            self.refresh_overlay()
        _set_raw(self.fd)
        enable_mouse()
        self.w.anchor_reset()
        if _inserted or _timed:
            self.dirty = True
            _msg = []
            if _inserted: _msg.append(f"{_inserted} dead air added")
            if _timed:    _msg.append(f"{_timed} stage dir timed")
            ui.show_status(", ".join(_msg))
        else:
            ui.show_status("No gaps above threshold found.")

    def _toggle_overlay(self) -> object:
        """m: lay the markdown transcript over the list, or take it off again."""
        if self.md_overlay is not None:
            self.md_overlay = self.md_quality = self.md_path = None
            self.viewport   = 0
            ui.show_status("Transcript overlay removed.")
        else:
            from backtrack.lyrics.formats import _find_markdown_for_audio
            _md_path = _find_markdown_for_audio(self.mp3_path)
            if _md_path is None:
                ui.show_status("No transcript.md found next to this file.")
            else:
                try:
                    self.md_path    = _md_path
                    self.refresh_overlay()
                    self.viewport   = 0
                    ui.show_status(
                        f"Overlay: {len(self.md_overlay)} annotations from {os.path.basename(_md_path)}"
                    )
                except Exception as _exc:
                    self.md_path = None
                    ui.show_error(f"couldn't load the transcript overlay: {_exc}")

    def _commit_directions(self) -> object:
        """M: make the overlay's stage directions real lines of the document."""
        # Materialise the overlay's stage directions as real (untimed)
        # segs so they can be timed and saved.  Speakers are display-only
        # and are never committed: they stay derived from the overlay, so
        # there is only ever one source for a speaker header and nothing
        # can duplicate.  After inserting, refresh_overlay() re-derives:
        # the new stage_dir segs are now "materialised" and drop out of the
        # overlay, making a second M a no-op (idempotent).
        if not self.md_overlay:
            ui.show_status("No stage directions to commit: press m first.")
        else:
            _sdir_items = [ov for ov in self.md_overlay if ov['kind'] == 'stage_dir']
            if not _sdir_items:
                ui.show_status("No stage directions in the overlay to commit.")
            else:
                self.undo_stack.append(('snapshot', list(self.segs)))
                # md_overlay is in ascending (before_si, order); inserting in
                # reverse keeps earlier indices valid and preserves the order
                # of directions that share a before_si.
                for _ov in reversed(_sdir_items):
                    self.segs.insert(_ov['before_si'], _make_stage_dir(_ov['text']))
                _committed = len(_sdir_items)
                self.refresh_overlay()
                self.viewport = 0
                self.dirty    = True
                ui.show_status(
                    f"Committed {_committed} stage direction{'s' if _committed != 1 else ''}.")

    def _open_editor(self) -> object:
        """e: open the timestamp editor on the line or word under the cursor."""
        if self.mode == SEG:
            item = self.segs[self.cursor] if (self.segs and self.cursor < len(self.segs)) else None
        else:
            words = self.cur_words()
            item  = words[self.cursor] if self.cursor < len(words) else None
        if item is not None:
            self.prev_mode = self.mode
            self.mode      = EDIT
            self._edit_prefill()

    def _play_toggle(self) -> object:
        """p: stop, or play from the word or line under the cursor."""
        if self.playing:
            self.do_stop()
        elif self.mode == WORD:
            words = self.cur_words()
            if self.cursor < len(words):
                ww = words[self.cursor]
                self.do_preview(ww.get("start") or 0.0)
        elif self.segs and self.cursor < len(self.segs):
            self.do_preview(self.segs[self.cursor].get("start") or 0.0)

    def _join_next(self) -> object:
        """j: join the line under the cursor with the next one."""
        if self.segs and self.cursor < len(self.segs) - 1:
            seg_a  = self.segs[self.cursor]
            seg_b  = self.segs[self.cursor + 1]
            if seg_a.get("kind") in ("dead_air", "stage_dir") or \
               seg_b.get("kind") in ("dead_air", "stage_dir"):
                ui.show_status("Dead air and stage directions can't be joined.")
                return
            merged = {
                "start": seg_a.get("start"),
                "end":   seg_b.get("end"),
                "text":  (seg_a.get("text", "").strip() + " " +
                          seg_b.get("text", "").strip()).strip(),
                "words": seg_a.get("words", []) + seg_b.get("words", []),
            }
            if seg_a.get("line_ref"):   # keep the pinned MD line through the join
                merged["line_ref"] = seg_a["line_ref"]
            self.undo_stack.append(('join', self.cursor, seg_a, seg_b))
            self.segs[self.cursor:self.cursor + 2] = [merged]
            self.dirty = True
            self.refresh_overlay()

    def _split_at_word(self) -> object:
        """x (words): split the open line into two at the word under the cursor."""
        words = self.cur_words()
        if 0 < self.cursor < len(words):
            seg = self.segs[self.seg_cursor]
            w_a, w_b = words[:self.cursor], words[self.cursor:]
            boundary = (w_b[0].get("start") or w_a[-1].get("end")
                        or round((seg.get("start", 0) + seg.get("end", 0)) / 2, 3))
            seg_a = {"start": seg.get("start"), "end": round(boundary, 3),
                     "text": " ".join(ww["word"] for ww in w_a), "words": w_a}
            seg_b = {"start": round(boundary, 3), "end": seg.get("end"),
                     "text": " ".join(ww["word"] for ww in w_b), "words": w_b}
            if seg.get("line_ref"):    # both halves stay on the split line's MD line
                seg_a["line_ref"] = seg_b["line_ref"] = seg["line_ref"]
            self.undo_stack.append(('split', self.seg_cursor, seg))
            self.segs[self.seg_cursor:self.seg_cursor + 1] = [seg_a, seg_b]
            self.dirty = True; self.mode = SEG; self.cursor = self.seg_cursor + 1
            self.viewport = max(0, self.cursor - 2)
            self.refresh_overlay()

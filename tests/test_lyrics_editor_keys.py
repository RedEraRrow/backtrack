"""The lyrics editor driven by keys, end to end: session, key handlers and
screen wired together, checked by what it saves."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from mutagen.id3 import ID3, SYLT

import backtrack.lyrics.editor_keys as keys_mod
import backtrack.lyrics.editor as le
from backbone import ui


def _word(w, s, e):
    return {'word': w, 'start': s, 'end': e}


SEGS = [
    {'text': 'Hello there', 'start': 1.0, 'end': 2.0, 'words': [_word('Hello', 1.0, 1.4), _word('there', 1.5, 2.0)]},
    {'text': 'How are you', 'start': 3.0, 'end': 4.0, 'words': [_word('How', 3.0, 3.3), _word('are', 3.4, 3.6), _word('you', 3.7, 4.0)]},
    {'text': 'Goodbye', 'start': 5.0, 'end': 6.0, 'words': [_word('Goodbye', 5.0, 6.0)]},
]


class _Screen:
    row = 1
    def __init__(self, fd): pass
    def render(self, lines): pass
    def clear(self): pass
    def anchor_reset(self): pass


def run_editor(keys, answers=(), sylt=False, confirm=False, track=None):
    """Run the editor on a fresh track with scripted keys and prompt answers;
    returns (the saved working copy or None, the track's SYLT text, status lines).
    `confirm` answers the confirm screens; the track's path goes on `track`."""
    d = tempfile.mkdtemp()
    mp3 = os.path.join(d, 'Ep.mp3')
    with open(mp3, 'wb') as f:
        f.write(b'\xff\xfb\x90\x00' * 64)
    if sylt:
        tags = ID3()
        tags.add(SYLT(encoding=3, lang='eng', desc='', format=2, type=1,
                      text=[(s['text'], int(s['start'] * 1000)) for s in SEGS]))
        tags.save(mp3)
    else:
        with open(os.path.join(d, 'Ep.json'), 'w') as f:
            json.dump({'segments': SEGS}, f)
    feed, replies, status = iter(keys), iter(answers), []

    def read_key(fd):
        return next(feed)
    fakes = {'_read_key': read_key, '_wait_for_keypress': lambda t: True, '_set_raw': lambda fd: None,
             '_restore_term_attrs': lambda fd, o: None, '_get_term_attrs': lambda fd: None,
             '_Widget': _Screen, '_prompt_text': lambda *a, **k: next(replies, '')}
    real = sys.stdout
    with ExitStack() as stack:
        for mod in (le, keys_mod):
            for name, fake in fakes.items():
                if hasattr(mod, name):
                    stack.enter_context(patch.object(mod, name, fake))
        stack.enter_context(patch.object(le, 'clip', lambda path: None))
        stack.enter_context(patch.object(keys_mod._promptmod, 'confirm', lambda *a, **k: confirm))
        stack.enter_context(patch.object(sys.stdin, 'fileno', lambda: 0))
        stack.enter_context(patch.object(ui, 'consume_resize', lambda: False))
        stack.enter_context(patch.object(ui, 'show_status', lambda m, **k: status.append(m)))
        sys.stdout = io.StringIO()
        try:
            le.lyrics_editor(mp3)
        finally:
            sys.stdout = real
    side = os.path.join(d, 'Ep.sync.json')
    saved = None
    if os.path.exists(side):
        with open(side) as f:
            saved = json.load(f)['segments']
    frames = ID3(mp3).getall('SYLT') if sylt else []
    if track is not None:
        track.append(mp3)
    return saved, (frames[0].text if frames else None), status


class _Playing:
    """A player 30 s into the track."""
    def length(self): return 100.0
    def is_playing(self): return True
    def position(self): return 30.0


def _following(mode, segs):
    """Where the cursor goes from line 0 as the audio plays on, in `mode`."""
    session = object.__new__(le._Session)
    session.mp, session.segs, session.mode, session.cursor = _Playing(), segs, mode, 0
    session.playing, session.play_until, session.play_pos, session.aud_queue = True, float('inf'), 0.0, []
    session.need_redraw = False
    session._tick()
    return session.cursor


class CursorFollowTest(unittest.TestCase):
    def test_untimed_lines_are_never_reached_and_tap_moves_only_by_tapping(self):
        untimed = [{'text': t} for t in ('One', 'Two', 'Three')]
        self.assertEqual(_following(le.TAP, untimed), 0)
        self.assertEqual(_following(le.SEG, untimed), 0)
        mixed = [{'text': 'a', 'start': 1.0}, {'text': '(laughs)'}, {'text': 'b', 'start': 20.0},
                 {'text': 'c', 'start': 40.0}]
        self.assertEqual(_following(le.SEG, mixed), 2)          # over the untimed line to the last reached
        self.assertEqual(_following(le.TAP, mixed), 0)


class _Clip:
    """The tap audio: where it was last played from."""
    def __init__(self): self.played = []
    def play_from(self, s): self.played.append(s)
    def pause(self): pass
    def is_playing(self): return False


def _tapping(segs):
    """A session over `segs`, gone into tap sync."""
    session = object.__new__(le._Session)
    session.mp, session.segs, session.cursor, session.total_s = _Clip(), segs, 0, 100.0
    session.playing, session.play_pos, session.undo_stack, session.dirty = False, 0.0, [], False
    session.tap_offset_s = 0.0
    session.tap_begin()
    return session


class TapSyncTest(unittest.TestCase):
    def test_it_starts_at_the_first_untimed_line_from_the_end_of_the_one_before(self):
        segs = [{'text': 'a', 'start': 1.0, 'end': 4.0}, {'text': 'b', 'start': 5.0, 'end': None},
                {'text': 'c', 'start': None}, {'text': 'd', 'start': None}]
        s = _tapping(segs)
        self.assertEqual((s.mode, s.cursor, s.mp.played), (le.TAP, 2, [5.0]))     # b has no end: its start
        segs[1]['end'] = 7.5
        self.assertEqual(_tapping(segs).mp.played, [7.5])
        self.assertEqual((_tapping([{'text': 'x'}]).cursor, _tapping([{'text': 'x'}]).mp.played), (0, [0.0]))
        timed = [{'text': 'a', 'start': 1.0}, {'text': 'b', 'start': 2.0}, {'text': 'Music by: X', 'kind': 'credit'}]
        self.assertEqual(_tapping(timed).cursor, 0)                               # all timed: the first line

    def test_going_back_to_a_line_overlapped_by_the_one_before_plays_from_its_start(self):
        s = _tapping([{'text': 'a', 'start': 10.0, 'end': 20.0}, {'text': 'b', 'start': 15.0}, {'text': 'c'}])
        s._keys_tap('\x02')                                      # from c back to b
        self.assertEqual((s.cursor, s.mp.played[-1]), (1, 15.0))

    def test_its_keys_seek_the_audio_and_go_back_or_skip_a_line(self):
        s = _tapping([{'text': 'a', 'start': 10.0, 'end': 12.0}, {'text': 'b'}, {'text': 'c'}])
        s._keys_tap('LEFT')                                      # back 5s from 12
        self.assertEqual(s.mp.played[-1], 7.0)
        s._keys_tap('.')
        self.assertEqual(s.mp.played[-1], 8.0)
        s._keys_tap('\x0e')                                      # skip b
        self.assertEqual(s.cursor, 2)
        s._keys_tap('\x02'); s._keys_tap('\x02')                  # back to a: from the top
        self.assertEqual((s.cursor, s.mp.played[-1]), (0, 0.0))

    def test_tapping_a_line_again_moves_the_end_it_gave_the_line_before(self):
        s = _tapping([{'text': 'a'}, {'text': 'b'}])
        for at in (3.0, 6.0):
            s.cursor, s.play_pos = 1 if at == 6.0 else 0, at
            s._keys_tap('SPACE')
        s.cursor, s.play_pos = 1, 5.0
        s._keys_tap('SPACE')                                     # b again, earlier
        self.assertEqual(s.segs[0]['end'], 5.0)
        s.do_undo()
        self.assertEqual((s.segs[0]['end'], s.segs[1]['start']), (6.0, 6.0))


class LyricsEditorKeysTest(unittest.TestCase):
    def test_z_clears_a_line_and_Z_every_line_after_a_confirm(self):
        saved, _, _ = run_editor(['DOWN', 'z', 's', 'ESC'])
        self.assertEqual([(x['start'], x['words'][0]['start']) for x in saved],
                         [(1.0, 1.0), (None, None), (5.0, 5.0)])
        saved, _, _ = run_editor(['Z', 's', 'ESC'])                          # not confirmed
        self.assertEqual([x['start'] for x in saved], [1.0, 3.0, 5.0])
        saved, _, _ = run_editor(['Z', 's', 'ESC'], confirm=True)
        self.assertEqual([x['start'] for x in saved], [None, None, None])
        saved, _, _ = run_editor(['Z', 'u', 's', 'ESC'], confirm=True)
        self.assertEqual([x['start'] for x in saved], [1.0, 3.0, 5.0])

    def test_a_sylt_track_keeps_its_untimed_lines_through_a_save(self):
        from backtrack.lyrics.sync_doc import _load
        track = []
        _, sylt, _ = run_editor(['DOWN', 'z', 's', 'ESC'], sylt=True, track=track)
        self.assertEqual(sylt, [('Hello there', 1000), ('Goodbye', 5000)])
        segs, _source, _aux = _load(track[0])
        self.assertEqual([(x['text'], x['start']) for x in segs],
                         [('Hello there', 1.0), ('How are you', None), ('Goodbye', 5.0)])
        self.assertIsNone(segs[0]['end'])                    # tap sync plays from its start, not past the gap
        track.clear()
        run_editor(['Z', 's', 'ESC'], sylt=True, confirm=True, track=track)
        self.assertEqual(ID3(track[0]).getall('SYLT'), [])
        self.assertEqual([(x['text'], x['start']) for x in _load(track[0])[0]],
                         [('Hello there', None), ('How are you', None), ('Goodbye', None)])

    def test_nudge_moves_the_line_and_s_saves(self):
        saved, _, _ = run_editor(['DOWN', 'LEFT', 's', 'ESC'])
        self.assertEqual(saved[1]['start'], 2.75)          # ← is −0.25 s
        self.assertEqual(saved[0]['start'], 1.0)

    def test_o_shifts_every_line_no_earlier_than_zero_and_undoes(self):
        saved, _, _ = run_editor(['o', 's', 'ESC'], answers=['1.5'])
        self.assertEqual([(s['start'], s['words'][0]['start']) for s in saved], [(2.5, 2.5), (4.5, 4.5), (6.5, 6.5)])
        saved, _, status = run_editor(['o', 's', 'ESC'], answers=['-3'])
        self.assertEqual([s['start'] for s in saved], [0.0, 2.0, 4.0])         # held at 0:00
        self.assertIn("as far as 0:00", status[0])
        saved, _, _ = run_editor(['o', 'u', 's', 'ESC'], answers=['2'])
        self.assertEqual([s['start'] for s in saved], [1.0, 3.0, 5.0])

    def test_j_k_reorder_and_undo(self):
        saved, _, _ = run_editor(['DOWN', 'J', 's', 'ESC'])
        self.assertEqual([s['text'] for s in saved], ['How are you', 'Hello there', 'Goodbye'])
        saved, _, _ = run_editor(['K', 'u', 's', 'ESC'])
        self.assertEqual([s['text'] for s in saved], ['Hello there', 'How are you', 'Goodbye'])

    def test_unsaved_changes_are_asked_about(self):
        saved, _, _ = run_editor(['LEFT', 'ESC', 'ESC'], answers=['n', 'y'])   # first Esc refused
        self.assertIsNone(saved)                            # quit without saving

    def test_q_quits_the_app_and_esc_goes_back(self):
        from backbone.nav import QuitToTerminal
        with self.assertRaises(QuitToTerminal):
            run_editor(['DOWN', 'q'])
        saved, _, _ = run_editor(['DOWN', 'LEFT', 'ESC', 'ESC'], answers=['y'])  # leave without saving
        self.assertIsNone(saved)

    def test_timestamp_editor(self):
        saved, _, _ = run_editor(['e', 'TAB', '0', '9', 'ENTER', 's', 'ESC'])   # tab to seconds
        self.assertAlmostEqual(saved[0]['start'], 9.0)

    def test_sylt_track_saves_back_to_its_tag(self):
        _, sylt, status = run_editor(['DOWN', 'RIGHT', 's', 'ESC'], sylt=True)
        self.assertEqual(sylt[1], ('How are you', 3250))
        self.assertTrue(any(s.startswith('Saved') for s in status), status)


if __name__ == "__main__":
    unittest.main()

"""Lyrics in time with what's heard: the playback clock carried on smoothly
between mpv's uneven readings, and lines that change on their timestamp when
asked to."""
import unittest
from unittest import mock

from backtrack.lyrics.lyric_pane import Beat, LINE, Timeline
from backtrack.playback import session as sess


class _MP:
    def __init__(self):
        self.time_pos, self.core_idle = 10.0, False


class ClockTest(unittest.TestCase):
    def setUp(self):
        self.s = sess.PlaybackSession()
        self.s.mp = _MP()
        self.now = [100.0]
        self._p = mock.patch.object(sess.time, 'monotonic', lambda: self.now[0])
        self._p.start()

    def tearDown(self):
        self._p.stop()

    def test_runs_on_between_readings_and_eases_to_them(self):
        self.assertEqual(self.s.elapsed(), 10.0)                 # the first reading: as it is
        self.now[0] += 0.2
        self.assertAlmostEqual(self.s.elapsed(), 10.2)           # mpv hasn't moved on: the clock has
        self.s.mp.time_pos = 10.4                                # a reading 0.2 s ahead of the clock
        self.assertAlmostEqual(self.s.elapsed(), 10.2 + 0.2 * sess.tune.CLOCK_EASE)

    def test_a_jump_or_a_pause_is_taken_at_once(self):
        self.s.elapsed()
        self.s.mp.time_pos = 60.0                                # a seek
        self.assertEqual(self.s.elapsed(), 60.0)
        self.now[0] += 1.0
        self.s.mp.core_idle = True
        self.assertEqual(self.s.elapsed(), 60.0)                 # paused: no running on


class EndedClockTest(unittest.TestCase):
    """What Resume picks up. mpv stops reporting a position the moment the
    file unloads — the track ended, it failed, mpv itself went away — and
    the session is still holding that track, so where it got to has to be the
    last place mpv reported and not the start of it."""

    def setUp(self):
        self.s = sess.PlaybackSession()
        self.s.mp = _MP()

    def test_it_holds_where_mpv_last_was_when_mpv_stops_reporting(self):
        self.s.mp.time_pos = 137.0
        self.assertEqual(self.s.elapsed(), 137.0)
        self.s.mp.time_pos = None                      # the file unloaded under it
        self.assertEqual(self.s.elapsed(), 137.0)

    def test_before_any_reading_it_is_where_the_track_was_loaded_to_start(self):
        self.s._clock[:] = [300.0, 0.0, None]          # loaded at 300 s, mpv not in yet
        self.s.mp.time_pos = None
        self.assertEqual(self.s.elapsed(), 300.0)

    def test_the_queue_is_saved_at_that_moment_not_at_zero(self):
        import json
        import tempfile
        from pathlib import Path
        self.s.queue, self.s.titles, self.s.index = ["/music/a.mp3"], ["A"], 0
        self.s.file_path = "/music/a.mp3"
        self.s.mp.time_pos = 92.5
        self.s.elapsed()                               # mpv's last word before it went
        self.s.mp.time_pos = None
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "queue.json"
            with mock.patch.object(sess, '_queue_file', lambda: out), \
                 mock.patch.object(sess, 'is_client', lambda: False):
                self.s._save_queue()
            self.assertEqual(json.loads(out.read_text())["elapsed"], 92.5)

    def test_a_new_track_does_not_inherit_the_last_one_s_moment(self):
        self.s.mp.time_pos = 137.0
        self.s.elapsed()
        with mock.patch.object(sess, 'player_tags', lambda p: None), \
             mock.patch.object(sess, 'get_song_duration', lambda p: 200.0), \
             mock.patch.object(sess, 'library_entry', lambda p: {}), \
             mock.patch.object(sess, 'is_audiobook', lambda p: False):
            self.s._begin("/music/b.mp3")
        self.s.mp.time_pos = None                      # mpv hasn't reported the new one yet
        self.assertEqual(self.s.elapsed(), 0.0)


class RunUpTest(unittest.TestCase):
    def test_no_run_up_changes_on_the_timestamp(self):
        beats = [Beat(start=1.0, end=3.0, kind=LINE, text="a"), Beat(start=3.0, end=5.0, kind=LINE, text="b")]
        self.assertEqual(Timeline(beats, 10.0, lead=0.0).beats[2].start, 3.0)        # [0] the wait before the first
        self.assertAlmostEqual(Timeline(beats, 10.0, lead=0.35).beats[2].start, 2.65)


if __name__ == '__main__':
    unittest.main()

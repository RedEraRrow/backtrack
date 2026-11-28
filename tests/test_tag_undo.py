"""Taking an edit back: what the file held is kept before the write, where it
was is kept before the rename, one entry per thing the user did, and undo puts
every file in it back under the name it had."""
import os
import shutil
import tempfile
import unittest

from backtrack.id3 import bulk_ops as bo
from backtrack.id3 import tag_formats as tf
from backtrack.id3 import tag_writer as tw
from _media import make_audio, needs_ffmpeg, png_bytes


@needs_ffmpeg
class UndoTest(unittest.TestCase):
    KINDS = ('mp3', 'flac', 'm4a')

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        tw.forget()
        self.addCleanup(tw.forget)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _track(self, ext, name="t", **values):
        path = make_audio(self.tmp, ext, name)
        tw.write_fields(path, {'title': 'First', 'artist': 'A', 'album': 'Alb',
                               'track': '3', 'total_tracks': '9', **values},
                        ('title', 'artist', 'album', 'track'), overwrite=True)
        tw.forget()                      # the setup write isn't what's under test
        return path

    @staticmethod
    def _read(path, field):
        return tf.texts(tf.open_tags(path)[0], field)

    def test_a_write_outside_an_action_is_not_kept(self):
        path = self._track('mp3')
        tw.write_fields(path, {'title': 'Second'}, ('title',), overwrite=True)
        self.assertEqual(tw.history(), [])

    def test_one_write_goes_back_whatever_the_format(self):
        for ext in self.KINDS:
            with self.subTest(ext):
                tw.forget()
                path = self._track(ext, ext)
                with tw.undoable(f"Set title in {ext}"):
                    tw.write_fields(path, {'title': 'Second'}, ('title',), overwrite=True)
                self.assertEqual(self._read(path, 'title'), ['Second'])
                edit, = tw.history()
                self.assertEqual((edit.what, edit.files), (f"Set title in {ext}", 1))
                done, failed = tw.undo(edit)
                self.assertEqual((done, failed), (1, []))
                self.assertEqual(self._read(path, 'title'), ['First'])
                self.assertEqual(tw.history(), [])      # taken back, so no longer offered

    def test_a_tag_the_write_added_is_taken_away_again(self):
        path = self._track('flac')
        with tw.undoable("Set genre"):
            tw.write_fields(path, {'disc_subtitle': 'Series 1'}, ('disc_subtitle',), overwrite=True)
        self.assertEqual(self._read(path, 'disc_subtitle'), ['Series 1'])
        tw.undo(tw.history()[0])
        self.assertEqual(self._read(path, 'disc_subtitle'), [])

    def test_a_cleared_tag_comes_back(self):
        path = self._track('mp3')
        with tw.undoable("Cleared the album"):
            tw.clear_fields(path, ['album'])
        self.assertEqual(self._read(path, 'album'), [])
        tw.undo(tw.history()[0])
        self.assertEqual(self._read(path, 'album'), ['Alb'])

    def test_a_number_and_its_total_come_back_together(self):
        path = self._track('m4a')
        with tw.undoable("Renumbered"):
            tw.write_fields(path, {'track': '7', 'total_tracks': '7'}, ('track',), overwrite=True)
        self.assertEqual(tf.pair(tf.open_tags(path)[0], 'track'), ('7', '7'))
        tw.undo(tw.history()[0])
        self.assertEqual(tf.pair(tf.open_tags(path)[0], 'track'), ('3', '9'))

    def test_the_cover_a_write_replaced_comes_back(self):
        path = self._track('mp3')
        tw.write_cover(path, png_bytes(), 'image/png', overwrite=True)
        was = tf.embedded_cover(path)
        tw.forget()
        with tw.undoable("New cover"):
            tw.remove_cover(path)
        self.assertIsNone(tf.embedded_cover(path))
        tw.undo(tw.history()[0])
        self.assertEqual(tf.embedded_cover(path), was)

    def test_many_files_are_one_thing_to_take_back(self):
        paths = [self._track('mp3', f"t{i}") for i in range(3)]
        with tw.undoable("Set the album on 3 files"):
            for p in paths:
                tw.write_fields(p, {'album': 'Other'}, ('album',), overwrite=True)
        edit, = tw.history()
        self.assertEqual(edit.files, 3)
        self.assertEqual(tw.undo(edit), (3, []))
        for p in paths:
            self.assertEqual(self._read(p, 'album'), ['Alb'])

    def test_a_file_written_twice_goes_back_to_before_the_action(self):
        path = self._track('mp3')
        with tw.undoable("Two passes"):
            tw.write_fields(path, {'title': 'Second'}, ('title',), overwrite=True)
            tw.write_fields(path, {'title': 'Third'}, ('title',), overwrite=True)
        self.assertEqual(tw.history()[0].files, 1)      # one snapshot, not two
        tw.undo(tw.history()[0])
        self.assertEqual(self._read(path, 'title'), ['First'])

    def test_a_write_that_changed_nothing_leaves_no_entry(self):
        path = self._track('mp3')
        with tw.undoable("Fill blanks only"):
            tw.write_fields(path, {'title': 'Second'}, ('title',))   # title is already set
        self.assertEqual(tw.history(), [])

    def test_nested_actions_are_one_entry(self):
        path = self._track('mp3')
        with tw.undoable("The outer one"):
            with tw.undoable("The inner one"):
                tw.write_fields(path, {'title': 'Second'}, ('title',), overwrite=True)
        self.assertEqual([e.what for e in tw.history()], ["The outer one"])

    def test_the_newest_is_offered_first_and_the_oldest_drops_off(self):
        path = self._track('mp3')
        for i in range(tw._UNDO_EDITS + 3):
            with tw.undoable(f"Edit {i}"):
                tw.write_fields(path, {'title': f"T{i}"}, ('title',), overwrite=True)
        kept = [e.what for e in tw.history()]
        self.assertEqual(len(kept), tw._UNDO_EDITS)
        self.assertEqual(kept[0], f"Edit {tw._UNDO_EDITS + 2}")      # newest first
        self.assertNotIn("Edit 0", kept)                             # oldest gone

    def test_a_missing_file_is_reported_and_the_entry_stays(self):
        paths = [self._track('mp3', f"t{i}") for i in range(2)]
        with tw.undoable("Set the album"):
            for p in paths:
                tw.write_fields(p, {'album': 'Other'}, ('album',), overwrite=True)
        os.remove(paths[1])
        done, failed = tw.undo(tw.history()[0])
        self.assertEqual((done, failed), (1, [paths[1]]))
        self.assertEqual(self._read(paths[0], 'album'), ['Alb'])
        self.assertEqual(len(tw.history()), 1)          # kept, so it can be tried again

    def test_a_file_written_to_since_is_left_alone(self):
        import time as _time
        path = self._track('mp3')
        with tw.undoable("Set the title"):
            tw.write_fields(path, {'title': 'Second'}, ('title',), overwrite=True)
        _time.sleep(0.01)
        tw.write_fields(path, {'title': 'Someone else'}, ('title',), overwrite=True)  # outside undo
        done, failed = tw.undo(tw.history()[0])
        self.assertEqual((done, failed), (0, [path]))
        self.assertEqual(self._read(path, 'title'), ['Someone else'])   # not rolled back over


    def test_a_bulk_run_is_one_entry_named_for_what_it_did(self):
        paths = [self._track('mp3', f"t{i}") for i in range(2)]
        plan = bo.Plan(changes=[bo.Change(path=p, why="album=Other") for p in paths])
        bo.apply_changes(plan, [], lambda c: tw.write_fields(c.path, {'album': 'Other'},
                                                             ('album',), overwrite=True),
                         what="Set the album")
        edit, = tw.history()
        self.assertIn("Set the album", edit.what)
        self.assertEqual(edit.files, 2)
        tw.undo(edit)
        self.assertEqual([self._read(p, 'album') for p in paths], [['Alb'], ['Alb']])

    def test_a_bulk_run_keeps_only_the_files_it_wrote(self):
        written, left = self._track('mp3', 'a'), self._track('mp3', 'b')
        plan = bo.Plan(changes=[bo.Change(path=p, why="album") for p in (written, left)])
        bo.apply_changes(plan, [], lambda c: (tw.write_fields(c.path, {'album': 'Other'},
                                                              ('album',), overwrite=True)
                                              if c.path == written else tw.WriteResult()),
                         what="Set the album")
        edit, = tw.history()
        self.assertEqual(list(edit.before), [written])


class CapTest(unittest.TestCase):
    """What the journal holds on to when it is full."""

    def setUp(self):
        tw.forget()
        self.addCleanup(tw.forget)

    @staticmethod
    def _entry(what, files):
        e = tw.Edit(what)
        e.before = {f"/x/{what}-{i}.mp3": {} for i in range(files)}
        tw._journal.append(e)
        tw._prune()
        return e

    def test_an_edit_over_the_file_cap_can_still_be_taken_back(self):
        self._entry("Big", tw._UNDO_FILES + 400)
        self.assertEqual([e.what for e in tw.history()], ["Big"])

    def test_it_pushes_the_older_ones_off_to_make_room(self):
        self._entry("Old", 1)
        self._entry("Big", tw._UNDO_FILES + 1)
        self.assertEqual([e.what for e in tw.history()], ["Big"])

    def test_edits_inside_the_cap_all_stay(self):
        for i in range(3):
            self._entry(f"Edit{i}", 10)
        self.assertEqual([e.what for e in tw.history()], ["Edit2", "Edit1", "Edit0"])

    def test_the_oldest_still_drops_off_once_the_newest_is_small_again(self):
        self._entry("Big", tw._UNDO_FILES + 1)
        self._entry("Small", 1)
        self.assertEqual([e.what for e in tw.history()], ["Small"])


@needs_ffmpeg
class RenameUndoTest(unittest.TestCase):
    """A rename moves the file and drags what is kept by path along with it,
    so taking one back has to move all of it home again."""

    def setUp(self):
        from pathlib import Path
        from backtrack import music_library as ml
        self.tmp = tempfile.mkdtemp()
        self._cache = (ml.CACHE_DIR, ml.CACHE_PATH)
        ml.CACHE_DIR = Path(self.tmp) / "cache"
        ml.CACHE_PATH = ml.CACHE_DIR / "library_cache.json"
        ml.CACHE_DIR.mkdir()
        tw.forget()
        self.addCleanup(tw.forget)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.addCleanup(setattr, ml, 'CACHE_PATH', self._cache[1])
        self.addCleanup(setattr, ml, 'CACHE_DIR', self._cache[0])

    def _file(self, name="a"):
        return make_audio(self.tmp, 'mp3', name)

    def _at(self, name):
        return os.path.join(self.tmp, name)

    def _rename(self, pairs, library=None, what="Renamed"):
        with tw.undoable(what):
            bo.rename_files(pairs, library if library is not None else [])

    def test_a_rename_outside_an_action_is_not_kept(self):
        a = self._file()
        bo.rename_files([(a, self._at("b.mp3"))], [])
        self.assertEqual(tw.history(), [])

    def test_a_rename_goes_back_to_the_name_it_had(self):
        a = self._file()
        new = self._at("01 - A.mp3")
        self._rename([(a, new)])
        self.assertTrue(os.path.exists(new))
        edit, = tw.history()
        self.assertEqual(edit.files, 1)
        self.assertEqual(tw.undo(edit), (1, []))
        self.assertTrue(os.path.exists(a))
        self.assertFalse(os.path.exists(new))
        self.assertEqual(tw.history(), [])          # taken back, so no longer offered

    def test_the_library_entry_follows_it_home(self):
        from backtrack import music_library as ml
        a = self._file()
        moved = self._at("01 - A.mp3")
        library = [{'path': a, 'title': 'A'}]
        was = ml._sync_state.get("library")
        ml._sync_state["library"] = library
        self.addCleanup(ml._sync_state.__setitem__, "library", was)
        self._rename([(a, moved)], library)
        self.assertEqual(library[0]['path'], moved)
        tw.undo(tw.history()[0])
        self.assertEqual(library[0]['path'], a)

    def test_what_is_kept_by_path_comes_home_too(self):
        import json
        from pathlib import Path
        from unittest.mock import patch
        from backtrack import config as cfg, history as hist
        a = self._file()
        new = self._at("01 A.mp3")
        conf = Path(self.tmp) / "config"
        conf.mkdir()
        open(self._at("a.bkts"), "w").close()
        (conf / "history.log").write_text(f"2026-01-01 10:00:00 | 60s | {a}\n")
        (conf / "books.json").write_text(json.dumps({a: {'path': a, 'elapsed': 5}}))
        with patch.object(cfg, "CONFIG_DIR", conf), patch.object(hist, "HISTORY_FILE", conf / "history.log"):
            self._rename([(a, new)])
            tw.undo(tw.history()[0])
        self.assertTrue(os.path.exists(self._at("a.bkts")))
        self.assertIn(a, (conf / "history.log").read_text())
        self.assertEqual(json.loads((conf / "books.json").read_text()), {a: {'path': a, 'elapsed': 5}})

    def test_a_whole_batch_is_one_thing_to_take_back(self):
        files = [self._file(f"t{i}") for i in range(3)]
        news = [self._at(f"{i:02d} new.mp3") for i in range(3)]
        self._rename(list(zip(files, news)), what="Renamed \u00b7 3 files")
        edit, = tw.history()
        self.assertEqual(edit.files, 3)
        self.assertEqual(tw.undo(edit), (3, []))
        self.assertTrue(all(os.path.exists(p) for p in files))
        self.assertFalse(any(os.path.exists(p) for p in news))

    def test_a_swap_goes_back_without_clobbering_either(self):
        a, b = self._file("a"), self._file("b")
        tw.write_fields(a, {'title': 'A'}, ('title',), overwrite=True)
        tw.write_fields(b, {'title': 'B'}, ('title',), overwrite=True)
        tw.forget()
        self._rename([(a, b), (b, a)])
        self.assertEqual(tf.texts(tf.open_tags(a)[0], 'title'), ['B'])
        self.assertEqual(tw.undo(tw.history()[0]), (2, []))
        self.assertEqual(tf.texts(tf.open_tags(a)[0], 'title'), ['A'])
        self.assertEqual(tf.texts(tf.open_tags(b)[0], 'title'), ['B'])

    def test_renamed_twice_in_one_action_goes_back_to_the_first_name(self):
        a = self._file()
        mid, end = self._at("mid.mp3"), self._at("end.mp3")
        with tw.undoable("Two passes"):
            bo.rename_files([(a, mid)], [])
            bo.rename_files([(mid, end)], [])
        edit, = tw.history()
        self.assertEqual(edit.files, 1)             # one file, not two
        tw.undo(edit)
        self.assertTrue(os.path.exists(a))

    def test_a_name_taken_again_since_is_left_alone(self):
        a = self._file()
        new = self._at("01 - A.mp3")
        self._rename([(a, new)])
        open(a, "w").close()                        # something else took the old name
        done, failed = tw.undo(tw.history()[0])
        self.assertEqual((done, failed), (0, [new]))
        self.assertEqual(os.path.getsize(a), 0)     # not written over
        self.assertTrue(os.path.exists(new))
        self.assertEqual(len(tw.history()), 1)      # kept, so it can be tried again

    def test_a_file_written_to_since_is_left_under_its_new_name(self):
        import time as _time
        a = self._file()
        new = self._at("01 - A.mp3")
        self._rename([(a, new)])
        _time.sleep(0.01)
        tw.write_fields(new, {'title': 'Someone else'}, ('title',), overwrite=True)
        done, failed = tw.undo(tw.history()[0])
        self.assertEqual((done, failed), (0, [new]))
        self.assertTrue(os.path.exists(new))

    def test_a_part_that_went_back_is_not_tried_again(self):
        a, b = self._file("a"), self._file("b")
        na, nb = self._at("na.mp3"), self._at("nb.mp3")
        self._rename([(a, na), (b, nb)])
        open(b, "w").close()                        # b's old name is taken, a's is free
        edit = tw.history()[0]
        self.assertEqual(tw.undo(edit), (1, [nb]))
        self.assertEqual(list(edit.moves), [nb])    # a's move is done with
        os.remove(b)
        self.assertEqual(tw.undo(edit), (1, []))
        self.assertTrue(os.path.exists(b))
        self.assertEqual(tw.history(), [])

    def test_a_rename_costs_the_journal_no_snapshots(self):
        files = [self._file(f"t{i}") for i in range(tw._UNDO_FILES + 5)]
        self._rename([(p, self._at(f"n{i}.mp3")) for i, p in enumerate(files)])
        edit, = tw.history()                        # not pruned away: it holds no tags
        self.assertEqual(edit.files, tw._UNDO_FILES + 5)
        self.assertEqual(edit.before, {})

    def test_tags_and_names_in_one_action_both_go_back(self):
        a = self._file()
        new = self._at("01 - A.mp3")
        tw.write_fields(a, {'title': 'First'}, ('title',), overwrite=True)
        tw.forget()
        with tw.undoable("Retagged and renamed"):
            tw.write_fields(a, {'title': 'Second'}, ('title',), overwrite=True)
            bo.rename_files([(a, new)], [])
        edit, = tw.history()
        self.assertEqual(edit.files, 1)             # one file, both things
        self.assertEqual(tw.undo(edit), (1, []))
        self.assertTrue(os.path.exists(a))
        self.assertEqual(tf.texts(tf.open_tags(a)[0], 'title'), ['First'])


if __name__ == "__main__":
    unittest.main()

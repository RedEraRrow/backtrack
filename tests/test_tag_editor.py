"""One tag editor for every format: the same rows, names and categories for an
MP3, an m4a and a FLAC, and edits that land wherever the file keeps them.

The screen is driven by scripting the prompts rather than keys, so what each
test asserts is the rows the editor built and the file it left behind."""
import os
import shutil
import tempfile
import unittest
from unittest import mock

from backbone import prompt, ui
from _media import make_audio, needs_ffmpeg
from backtrack.id3 import browser, tag_formats as tf, tag_writer as tw


class _Script:
    """Answers for the prompts the editor asks, in order. An answer of None
    backs out of that screen, which is how each test leaves the editor."""

    def __init__(self, select=(), text=(), confirm=True):
        self.select, self.text, self.confirm = list(select), list(text), confirm
        self.choices = []                 # every row list the editor offered

    def _select(self, _message='', choices=(), **_kw):
        self.choices.append(list(choices))
        return self.select.pop(0) if self.select else None

    def _text(self, *_a, **_kw):
        return self.text.pop(0) if self.text else None

    def __enter__(self):
        self._p = [mock.patch.object(prompt, 'select', self._select),
                   mock.patch.object(prompt, 'text', self._text),
                   mock.patch.object(prompt, 'confirm', lambda *a, **k: self.confirm),
                   mock.patch.object(ui, 'show_status'), mock.patch.object(ui, 'clear_screen')]
        for p in self._p:
            p.start()
        return self

    def __exit__(self, *_exc):
        for p in self._p:
            p.stop()
        return False

    def rows(self):
        """The tag rows of the first screen, as {id: (name, category, value)}."""
        out = {}
        for ch in self.choices[0]:
            cells = getattr(ch, 'cells', None)
            if not cells or not isinstance(cells[0], list):
                continue
            out[ui.strip_ansi(cells[0][0][0])] = (ui.strip_ansi(cells[0][1][0]).strip(" ()"),
                                                  cells[1], cells[2])
        return out


def _tagged(directory, ext):
    """A file of `ext` carrying the same handful of tags, however it keeps them."""
    path = make_audio(directory, ext, name=ext)
    tags, save = tf.open_tags(path)
    tf.set_text(tags, 'title', ['Rio'])
    tf.set_text(tags, 'artist', ['Duran Duran'])
    tf.set_pair(tags, 'track', '2', '9')
    tf.set_text(tags, 'year', ['1982'])
    save()
    return path


@needs_ffmpeg
class EveryFormatTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.addCleanup(tw.forget)

    def test_it_opens_on_every_kind(self):
        for ext in ('mp3', 'wav', 'flac', 'opus', 'm4a'):
            with self.subTest(ext=ext), _Script() as s:
                browser.inspect_tag_loop(_tagged(self.dir, ext))
                self.assertTrue(s.choices, ext)        # it drew a screen

    def test_the_same_tag_reads_the_same_in_every_kind(self):
        seen = {}
        for ext, key in (('mp3', 'TIT2'), ('flac', 'TITLE'), ('m4a', '\xa9nam')):
            with _Script() as s:
                browser.inspect_tag_loop(_tagged(self.dir, ext))
            seen[ext] = s.rows()[key]
        self.assertEqual(len(set(seen.values())), 1, seen)
        self.assertEqual(set(seen.values()), {('Title', 'text', 'Rio')})

    def test_a_flac_row_carries_its_category(self):
        with _Script() as s:
            browser.inspect_tag_loop(_tagged(self.dir, 'flac'))
        rows = s.rows()
        self.assertEqual(rows['DATE'][1], 'date')
        self.assertEqual(rows['TRACKNUMBER'][1], 'number')     # its total is a key of its own
        self.assertEqual(rows['TRACKTOTAL'][1], 'number')
        self.assertEqual(rows['TRACKTOTAL'][0], 'Total tracks')

    def test_a_key_no_field_knows_still_gets_a_row(self):
        path = _tagged(self.dir, 'flac')
        tags, save = tf.open_tags(path)
        tags['MUSICBRAINZ_ALBUMID'] = ['a7f3']
        save()
        with _Script() as s:
            browser.inspect_tag_loop(path)
        self.assertEqual(s.rows()['MUSICBRAINZ_ALBUMID'], ('', '', 'a7f3'))

    def test_the_cover_row_is_offered_where_pictures_are_not_keys(self):
        for ext, wanted in (('flac', True), ('m4a', True), ('mp3', False)):
            with self.subTest(ext=ext), _Script() as s:
                browser.inspect_tag_loop(_tagged(self.dir, ext))
            offered = any(getattr(c, 'value', None) == '__cover__' for c in s.choices[0])
            self.assertEqual(offered, wanted)


@needs_ffmpeg
class EditTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.addCleanup(tw.forget)

    def _title(self, path):
        tags, _save = tf.open_tags(path)
        return tf.texts(tags, 'title')

    def test_an_edit_lands_and_can_be_taken_back(self):
        for ext, key in (('flac', 'TITLE'), ('m4a', '\xa9nam'), ('mp3', 'TIT2')):
            with self.subTest(ext=ext):
                path = _tagged(self.dir, ext)
                with _Script(select=[key, 'Edit'], text=['Hungry Like the Wolf']):
                    browser.inspect_tag_loop(path)
                self.assertEqual(self._title(path), ['Hungry Like the Wolf'])
                tw.undo(tw.history()[0])
                self.assertEqual(self._title(path), ['Rio'])

    def test_a_delete_lands(self):
        for ext, key in (('flac', 'TITLE'), ('m4a', '\xa9nam')):
            with self.subTest(ext=ext):
                path = _tagged(self.dir, ext)
                with _Script(select=[key, 'Delete']):
                    browser.inspect_tag_loop(path)
                self.assertEqual(self._title(path), [])

    def test_backing_out_of_a_row_changes_nothing(self):
        path = _tagged(self.dir, 'flac')
        before = os.path.getsize(path)
        with _Script(select=['TITLE']):
            browser.inspect_tag_loop(path)
        self.assertEqual(self._title(path), ['Rio'])
        self.assertEqual(os.path.getsize(path), before)


if __name__ == "__main__":
    unittest.main()

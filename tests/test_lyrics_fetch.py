"""Lyrics from LRCLIB: the exact lookup, else a search by title and main
artist matched by length; synced lines when there are some."""
import json
import unittest
from unittest import mock

from backtrack.lyrics import online


def _answers(by_endpoint):
    def fetch(url, timeout=None):
        endpoint = url.split('/api/')[1].split('?')[0]
        answer = by_endpoint[endpoint]
        if isinstance(answer, Exception):
            raise answer
        return json.dumps(answer).encode()
    return fetch


class FetchTest(unittest.TestCase):
    def test_search_after_a_miss_takes_the_nearest_length_synced_first(self):
        hits = [{'duration': 250.0, 'plainLyrics': "plain"},
                {'duration': 252.0, 'syncedLyrics': "[00:01.00]Look at me"},
                {'duration': 300.0, 'syncedLyrics': "[00:01.00]Another song"}]
        fetch = _answers({'get': OSError("404 Not Found"), 'search': hits})
        with mock.patch.object(online, 'fetch', fetch):
            record = online.find("Misty", "Jeff Goldblum Feat. Melody Gardot", "Night Blooms", 251)
        self.assertEqual(online.rows(record), [("Look at me", 1000)])

    def test_candidates_put_the_track_length_first_synced_before_plain(self):
        hits = [{'id': 1, 'duration': 300.0, 'syncedLyrics': "[00:01.00]x"},
                {'id': 2, 'duration': 251.0, 'plainLyrics': "x"},
                {'id': 3, 'duration': 252.5, 'syncedLyrics': "[00:01.00]x"}]
        exact = {'id': 2, 'duration': 251.0, 'plainLyrics': "x"}                 # also found by the search
        with mock.patch.object(online, 'fetch', _answers({'get': exact, 'search': hits})):
            got = online.candidates("T", "A", "B", 251)
        self.assertEqual([r['id'] for r in got], [3, 2, 1])                      # once each

    def test_fetch_one_keeps_lyrics_there_and_looks_only_when_asked(self):
        from backtrack.lyrics import files
        entry = {'title': "T", 'artist': "A", 'duration': 100}
        with mock.patch.object(files, 'track_lyrics', lambda p: ([("Old", None)], 'USLT')), \
                mock.patch('backtrack.music_library.library_entry', lambda p: entry), \
                mock.patch.object(online, 'find', lambda *a: {'syncedLyrics': "[00:01.00]Hi"}):
            self.assertEqual(online.fetch_one("x.mp3")[1], 'has lyrics')
            self.assertEqual(online.fetch_one("x.mp3", force=True, write=False)[1:], (
                'synced', "Would write 1 synced lines", {'lines': 1}))

    def test_plain_and_instrumental(self):
        self.assertEqual(online.rows({'plainLyrics': "One\n\nTwo"}), [("One", None), ("Two", None)])
        self.assertEqual(online.rows({'instrumental': True, 'plainLyrics': "x"}), [])
        self.assertEqual(online.rows(None), [])

    def test_a_server_error_is_asked_again(self):
        calls = []
        def fetch(url, timeout=None):
            calls.append(url)
            if len(calls) == 1:
                raise OSError("503 Service Unavailable")
            return b'[]' if '/search' in url else b'{"duration": 100, "syncedLyrics": "[00:02.00]Hi"}'
        with mock.patch.object(online, 'fetch', fetch), mock.patch.object(online.time, 'sleep', lambda s: None):
            self.assertEqual(online.rows(online.find("T", "A", "B", 100)), [("Hi", 2000)])



class AloneTest(unittest.TestCase):
    def test_new_lyrics_put_in_alone_replace_both_kinds(self):
        import os, shutil, tempfile
        from _media import HAVE_FFMPEG, make_audio
        if not HAVE_FFMPEG:
            self.skipTest("needs ffmpeg")
        from mutagen.id3 import ID3, SYLT, USLT
        from backtrack.lyrics import files
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = make_audio(tmp, 'mp3')
        tags = ID3(path)
        tags.add(SYLT(encoding=3, lang='eng', desc='', format=2, type=1, text=[("Old", 1000)]))
        tags.save(path)
        files.write_rows(path, [("New words", None)], alone=True)
        tags = ID3(path)
        self.assertEqual((len(tags.getall('SYLT')), str(tags.getall('USLT')[0])), (0, "New words"))


if __name__ == '__main__':
    unittest.main()

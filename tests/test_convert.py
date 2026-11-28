"""Re-encoding: a track made again in another format beside it, its tags,
cover and synced lyrics carried across; one there already never replaced."""
import os
import shutil
import tempfile
import unittest

from _media import HAVE_FFMPEG, make_audio


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class ConvertTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_flac_to_mp3_and_opus_keep_tags_cover_and_synced_lyrics(self):
        import mutagen
        from mutagen.flac import Picture
        from backtrack import convert
        from backtrack.id3.tag_formats import embedded_pictures, open_tags, texts
        from backtrack.lyrics.files import track_lyrics, write_rows
        src = make_audio(self.tmp, 'flac', name='song')
        f = mutagen.File(src)
        f.tags.update({'TITLE': ['Song'], 'ARTIST': ['Ann'], 'TRACKNUMBER': ['3'], 'TRACKTOTAL': ['9'],
                       'MUSICBRAINZ_TRACKID': ['abc']})
        pic = Picture()
        pic.type, pic.mime, pic.data = 3, 'image/png', b'\x89PNG\r\n\x1a\n' + b'0' * 64
        f.add_picture(pic)
        f.save()
        write_rows(src, [("One", 0), ("Two", 500)])
        for name in ('mp3-v0', 'opus-160'):
            fmt = convert.available().get(name)
            if not fmt:
                continue
            ok, line = convert.convert_one(src, fmt)
            self.assertTrue(ok, line)
            dst = convert.target(src, fmt)
            tags = open_tags(dst)[0]
            self.assertEqual((texts(tags, 'title'), texts(tags, 'artist')), (['Song'], ['Ann']), name)
            self.assertEqual(embedded_pictures(dst)[0][0], pic.data, name)
            self.assertEqual(track_lyrics(dst), ([("One", 0), ("Two", 500)], 'SYLT'), name)
            self.assertFalse(convert.convert_one(src, fmt)[0])                   # never over one there
        if 'opus-160' in convert.available():                                      # Vorbis to Vorbis: raw tags too
            self.assertEqual(open_tags(convert.target(src, convert.FORMATS['opus-160']))[0]['MUSICBRAINZ_TRACKID'], ['abc'])
        self.assertFalse(any(n.endswith(('.part.mp3', '.part.opus')) for n in os.listdir(self.tmp)))


if __name__ == '__main__':
    unittest.main()

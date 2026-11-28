"""The key/value tag model behind the editor for m4a and FLAC/Ogg/Opus files."""
import shutil
import tempfile
import unittest

from backtrack.id3 import tag_handler as th

import mutagen
from mutagen.mp4 import MP4, MP4FreeForm

from _media import make_audio, needs_ffmpeg, png_bytes
from backtrack.id3 import tag_formats as tf
from backtrack.id3 import tag_writer as tw


@needs_ffmpeg
class KeyValueTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_vorbis(self):
        for ext in ('flac', 'ogg', 'opus'):
            path = make_audio(self.dir, ext)
            tw.write_cover(path, png_bytes(), 'image/png')
            tags, save = tf.open_tags(path)
            tf.kv_set(tags, 'genre', ['Jazz', 'Blues'])
            tf.kv_set(tags, 'ALBUMARTIST', ['A'])
            save()
            items = dict(tf.kv_items(tf.open_tags(path)[0]))
            self.assertEqual((items['GENRE'], items['ALBUMARTIST']), (['Jazz', 'Blues'], ['A']), ext)
            self.assertFalse(any('PICTURE' in k for k in items), ext)          # the cover has its own row
            self.assertEqual(tf.label_for('vorbis', 'ALBUMARTIST'), 'Album artist')
            tags, save = tf.open_tags(path)
            tf.kv_delete(tags, 'GENRE')
            save()
            self.assertNotIn('GENRE', dict(tf.kv_items(tf.open_tags(path)[0])), ext)
            self.assertTrue(tw.has_cover(path), ext)

    def test_mp4_values_keep_their_types(self):
        path = make_audio(self.dir, 'm4a')
        f = MP4(path)
        f.update({'trkn': [(3, 12)], 'tmpo': [120], 'cpil': True,
                  '----:com.apple.iTunes:LYRICIST': [MP4FreeForm(b'Ly')]})
        f.save()
        tags, save = tf.open_tags(path)
        items = dict(tf.kv_items(tags))
        self.assertEqual((items['trkn'], items['tmpo'], items['cpil'], items['----:com.apple.iTunes:LYRICIST']),
                         (['3/12'], ['120'], ['1'], ['Ly']))
        tf.kv_set(tags, 'trkn', ['4/10'])
        tf.kv_set(tags, 'tmpo', ['99'])
        tf.kv_set(tags, 'cpil', ['0'])
        tf.kv_set(tags, '----:com.apple.iTunes:LYRICIST', ['New'])
        save()
        f = MP4(path)
        self.assertEqual((f['trkn'], f['tmpo'], f['cpil'], bytes(f['----:com.apple.iTunes:LYRICIST'][0])),
                         ([(4, 10)], [99], False, b'New'))
        with self.assertRaises(ValueError):
            tf.kv_set(f.tags, 'trkn', ['three'])
        self.assertEqual(tf.label_for('mp4', 'trkn'), 'Track')

    def test_cli_tag_read_lists_a_flac(self):
        import io
        from contextlib import redirect_stdout
        from backtrack.cli_commands import _tag_rows
        path = make_audio(self.dir, 'flac')
        f = mutagen.File(path)
        f.tags['TITLE'] = ['Song']
        f.save()
        rows = {r['tag']: r for r in _tag_rows(path)}
        self.assertEqual((rows['TITLE']['name'], rows['TITLE']['value']), ('Title', 'Song'))

    @needs_ffmpeg
    def test_the_same_tag_is_named_the_same_whatever_the_file(self):
        from backtrack.cli_commands import _tag_rows
        from backtrack.id3 import tag_formats as tf
        names = {}
        for ext, key in (('mp3', 'TPE1'), ('flac', 'ARTIST'), ('m4a', '\xa9ART')):
            path = make_audio(self.dir, ext, name=ext)
            tags, save = tf.open_tags(path)
            tf.set_text(tags, 'artist', ['Duran Duran'])
            save()
            row = next(r for r in _tag_rows(path) if r['tag'] == key)
            names[ext] = (row['name'], row['value'])
        self.assertEqual(set(names.values()), {('Artist', 'Duran Duran')}, names)


class TagFactsTest(unittest.TestCase):
    """One tag reads the same way whichever format it sits in: the registry's
    name and category reach an MP4 atom and a Vorbis key through the field
    table, so a FLAC's rows are no longer nameless and uncategorised."""

    def test_the_same_field_is_named_the_same_in_every_kind(self):
        for field, keys in (('artist', (('id3', 'TPE1'), ('mp4', '\xa9ART'), ('vorbis', 'ARTIST'))),
                            ('track', (('id3', 'TRCK'), ('mp4', 'trkn'), ('vorbis', 'TRACKNUMBER'))),
                            ('year', (('id3', 'TDRC'), ('mp4', '\xa9day'), ('vorbis', 'DATE')))):
            names = {th.tag_facts(k, key)[1] for k, key in keys}
            with self.subTest(field=field):
                self.assertEqual(len(names), 1, names)

    def test_a_number_whose_total_is_a_key_of_its_own_is_not_a_fraction(self):
        """An ID3 frame and an MP4 `trkn` carry the number and its total
        together, so a fraction describes them. A Vorbis comment keeps the
        total in TRACKTOTAL, and an MP4 movement has an atom each, so there
        the number is a count and so is the total."""
        for k, key in (('id3', 'TRCK'), ('mp4', 'trkn'), ('id3', 'TPOS')):
            self.assertEqual(th.tag_facts(k, key)[2], 'fraction', key)
        for k, key in (('vorbis', 'TRACKNUMBER'), ('vorbis', 'TRACKTOTAL'),
                       ('vorbis', 'DISCNUMBER'), ('vorbis', 'DISCTOTAL'), ('mp4', '\xa9mvi')):
            self.assertEqual(th.tag_facts(k, key)[2], 'number', key)

    def test_a_vorbis_key_gets_the_registry_name_and_category(self):
        self.assertEqual(th.tag_facts('vorbis', 'TRACKNUMBER')[1:3], ('Track number', 'number'))
        self.assertEqual(th.tag_facts('vorbis', 'DATE')[2], 'date')

    def test_the_keys_a_vorbis_file_spells_differently_are_known(self):
        self.assertEqual(th.tag_facts('vorbis', 'WRITER')[1], 'Lyricist')          # ID3's text writer
        self.assertEqual(th.tag_facts('vorbis', 'LABEL')[1], 'Publisher')
        self.assertEqual(th.tag_facts('vorbis', 'RADIOSTATION')[3], 'TRSN')

    def test_a_frame_keyed_by_a_descriptor_is_named_by_it(self):
        """A custom text frame is a TXXX with a descriptor, an iTunes freeform
        atom, or a Vorbis key of that name. Calling all three "Custom frame"
        said nothing; the descriptor is the name."""
        for k, key in (('vorbis', 'TRANSCRIPTION'), ('id3', 'TXXX:TRANSCRIPTION'),
                       ('mp4', '----:com.apple.iTunes:TRANSCRIPTION')):
            shown, name, category, frame = th.tag_facts(k, key)
            self.assertEqual((name, category, frame), ('Transcription', 'text', 'TXXX:TRANSCRIPTION'), key)
        self.assertEqual(th.tag_facts('vorbis', 'REPLAYGAIN_TRACK_GAIN')[1], 'ReplayGain track gain')
        self.assertEqual(th.tag_facts('id3', 'TXXX:REPLAYGAIN_TRACK_GAIN')[1], 'ReplayGain track gain')

    def test_a_custom_frame_no_field_knows_is_still_a_custom_frame(self):
        self.assertEqual(th.tag_facts('id3', 'TXXX:Mood')[1], 'Custom frame')
        self.assertEqual(th.tag_facts('vorbis', 'MUSICBRAINZ_ALBUMID')[1], '')

    def test_a_credit_key_is_named_and_reads_as_people(self):
        for key in ('PERFORMER', 'PRODUCER', 'CONDUCTOR', 'ARRANGER'):
            shown, name, category, frame = th.tag_facts('vorbis', key)
            self.assertEqual((shown, name, category, frame),
                             (key, key.capitalize(), 'people', None))

    def test_a_key_no_field_knows_has_no_name_or_category(self):
        shown, name, category, frame = th.tag_facts('vorbis', 'MUSICBRAINZ_ALBUMID')
        self.assertEqual((shown, name, category, frame), ('MUSICBRAINZ_ALBUMID', '', '', None))

    def test_an_id3_frame_is_unchanged(self):
        self.assertEqual(th.tag_facts('id3', 'TPE1'), ('TPE1', 'Artist', 'text', 'TPE1'))
        self.assertEqual(th.tag_facts('id3', 'TXXX:Mood')[2], 'text')     # the old fallback


if __name__ == "__main__":
    unittest.main()

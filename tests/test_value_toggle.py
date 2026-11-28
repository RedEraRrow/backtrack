"""^t between a field's widget and a plain text field: the tag editor's own
multi-value frames, and the Settings screen's numbers and word list."""
import unittest
from unittest import mock

from backbone import prompt
from backbone.prompt import chrome
from backtrack.id3 import tag_handler as th


class TagEditorToggleTest(unittest.TestCase):
    """TPE1 is multi-value: one value opens as a field, ^t expands it to the
    list editor, and ^t again comes back."""

    def _run(self, text_returns, list_returns, **kw):
        texts, lists = iter(text_returns), iter(list_returns)
        seen: dict = {'lists': [], 'toggle_on': []}

        def _text(*_a, **_k):
            seen['toggle_on'].append(chrome._value_toggle_enabled)
            return next(texts)

        def _list(_msg, items=(), *_a, **_k):
            seen['lists'].append([list(r) if isinstance(r, (list, tuple)) else [r] for r in items])
            return next(lists)

        with mock.patch.object(th.prompt, 'text', _text), \
             mock.patch.object(th.prompt, 'list_edit', _list):
            return th.prompt_for_value('TPE1', **kw), seen

    def test_the_field_expands_to_the_list_and_back(self):
        got, seen = self._run([prompt.MODE_TOGGLE, "typed later"],
                              [prompt.MODE_TOGGLE], current_value="Solo")
        self.assertEqual(got, "typed later")
        self.assertEqual(len(seen['lists']), 1)             # field → list → field

    def test_what_was_half_typed_reaches_the_list(self):
        def _raw():
            chrome._toggle_carry = "Half Typed"
            return prompt.MODE_TOGGLE

        with mock.patch.object(th.prompt, 'text', lambda *a, **k: _raw()), \
             mock.patch.object(th.prompt, 'list_edit', lambda _m, items=(), *a, **k: list(items)):
            got = th.prompt_for_value('TPE1', current_value="Solo")
        self.assertEqual(got, ["Half Typed"])

    def test_the_toggle_is_live_inside_and_put_away_after(self):
        _got, seen = self._run(["just this"], [], current_value="Solo")
        self.assertEqual(seen['toggle_on'], [True])
        self.assertFalse(chrome._value_toggle_enabled)

    def test_a_plain_text_frame_offers_no_toggle(self):
        # TCOP is plain text: its "widget" would be the same field, so ^t is
        # never advertised and the field runs on its own.
        with mock.patch.object(th.prompt, 'text',
                               lambda *a, **k: chrome._value_toggle_enabled):
            self.assertFalse(th.prompt_for_value('TCOP', current_value="x"))


class SettingsFieldsTest(unittest.TestCase):
    def test_a_number_setting_clamps_what_was_typed_raw(self):
        with mock.patch('backbone.prompt.values.number_edit', lambda *a, **k: prompt.MODE_TOGGLE), \
             mock.patch('backbone.prompt.values.text', lambda *a, **k: "9"):
            self.assertEqual(prompt.number_field("Seconds:", value=0.5, minimum=0.0,
                                                 maximum=2.0, step=0.05, decimals=2), 2.0)

    def test_a_number_setting_keeps_the_places_it_asked_for(self):
        with mock.patch('backbone.prompt.values.number_edit', lambda *a, **k: prompt.MODE_TOGGLE), \
             mock.patch('backbone.prompt.values.text', lambda *a, **k: "0.375"):
            self.assertEqual(prompt.number_field("Seconds:", value=0, minimum=0, maximum=2,
                                                 step=0.05, decimals=2), 0.38)

    def test_nonsense_typed_raw_leaves_the_setting_alone(self):
        with mock.patch('backbone.prompt.values.number_edit', lambda *a, **k: prompt.MODE_TOGGLE), \
             mock.patch('backbone.prompt.values.text', lambda *a, **k: "soon"), \
             mock.patch('backbone.ui.show_status'):
            self.assertIsNone(prompt.number_field("Seconds:", value=1, minimum=0))

    def test_the_sort_words_list_and_its_comma_line_agree(self):
        from backtrack.menus import settings
        with mock.patch.object(settings.prompt, 'list_edit',
                               lambda *a, **k: [["The"], ["  A  "], [""]]):
            self.assertEqual(settings._words_setting(["The", "A"]), ["The", "A"])
        with mock.patch.object(settings.prompt, 'list_edit', lambda *a, **k: prompt.MODE_TOGGLE), \
             mock.patch.object(settings.prompt, 'text', lambda *a, **k: " The , A ,, An "):
            self.assertEqual(settings._words_setting(["The"]), ["The", "A", "An"])


if __name__ == "__main__":
    unittest.main()


class SettingsScreenTest(unittest.TestCase):
    """Drive the Settings rows that ask for a value, so a field whose call
    doesn't match its widget is caught here rather than on the screen."""

    def _row(self, choice, answer):
        from backtrack.menus import settings
        picks = iter([choice, None])
        asked: dict = {}

        def _field(message, **kw):
            asked.update(kw, message=message)
            return answer

        with mock.patch.object(settings.prompt, 'select', lambda *a, **k: next(picks)), \
             mock.patch.object(settings.prompt, 'number_field', _field), \
             mock.patch.object(settings.prompt, 'list_edit', lambda *a, **k: answer), \
             mock.patch.object(settings, 'update_config', lambda d: dict(d)), \
             mock.patch.object(settings.ui, 'show_status'), \
             mock.patch.object(settings.ui, 'set_marquee_bpm'):
            settings.handle_settings([[]])
        return asked

    def test_the_seconds_rows_ask_for_a_bounded_number_with_places(self):
        for row, top in (("show_early", 2.0), ("lead_in", 5.0)):
            asked = self._row(row, 0.25)
            self.assertEqual((asked['minimum'], asked['maximum'], asked['decimals'], asked['unit']),
                             (0.0, top, 2, "s"), row)
            self.assertLess(asked['step'], 1, row)

    def test_the_bpm_row_asks_for_a_whole_number_of_at_least_one(self):
        asked = self._row("scroll_bpm", 120)
        self.assertEqual((asked['minimum'], asked['unit']), (1, "bpm"))
        self.assertEqual(asked.get('decimals', 0), 0)

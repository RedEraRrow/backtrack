"""What has gone wrong, on the Activity screen: the row only exists while
something has, it reads newest first, and a fault that repeats every frame
counts up instead of burying everything else."""
import unittest

from backbone import log as logmod, ui
from backtrack.menus import activity as act


class ProblemRowTest(unittest.TestCase):
    def setUp(self):
        logmod.forget_problems()
        act._problem_log.cache_clear()
        self.addCleanup(act._problem_log.cache_clear)
        self.addCleanup(logmod.forget_problems)

    @staticmethod
    def _lines():
        row, = act._problems()
        return [text for _ok, text in row.log]

    def test_nothing_has_gone_wrong_so_there_is_no_row(self):
        self.assertEqual(act._problems(), [])

    def test_the_row_says_how_many_and_how_long_ago(self):
        logmod.log.warning("the disc wouldn't eject")
        row, = act._problems()
        said = ui.strip_ansi(act._row(row, 76, chosen=False))
        self.assertIn("What has gone wrong", said)
        self.assertIn("1 line", said)
        self.assertIn("just now", said)

    def test_the_newest_is_at_the_top(self):
        for m in ("first", "second", "third"):
            logmod.log.warning("%s", m)
        self.assertEqual([l.split("  ")[-1] for l in self._lines()],
                         ["third", "second", "first"])

    def test_a_fault_on_every_frame_is_one_line_that_counts_up(self):
        for _ in range(40):
            logmod.log.warning("row 3 painted too wide")
        lines = self._lines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].endswith("×40"), lines[0])

    def test_an_error_is_marked_and_a_warning_is_not(self):
        logmod.log.warning("the disc wouldn't eject")
        logmod.log.error("mpv exited with status 2")
        newest, older = self._lines()
        self.assertIn("error: mpv exited", newest)
        self.assertNotIn("warning:", older)

    def test_the_panel_has_the_same_row_until_something_else_goes_wrong(self):
        logmod.log.warning("the disc wouldn't eject")
        first, = act._problems()
        self.assertIs(act._problems()[0], first)        # nothing new: no repaint
        logmod.log.warning("and the drive is busy")
        self.assertIsNot(act._problems()[0], first)

    def test_clearing_them_takes_the_row_away(self):
        logmod.log.warning("the disc wouldn't eject")
        self.assertEqual(len(act._problems()), 1)
        logmod.forget_problems()
        self.assertEqual(act._problems(), [])

    def test_the_log_it_opens_is_titled_by_how_many(self):
        logmod.log.warning("the disc wouldn't eject")
        row, = act._problems()
        self.assertEqual(len(row.log), 1)
        self.assertEqual(row.state, "failed")


if __name__ == "__main__":
    unittest.main()

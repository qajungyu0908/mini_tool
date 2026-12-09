import unittest

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from mini_core.smooth_progress import SmoothProgressBar


class SmoothProgressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_progress_uses_intermediate_values_and_repeated_targets_do_not_restart_animation(self):
        bar = SmoothProgressBar()
        try:
            bar.advance(80, 100, phase='prepare')
            QTest.qWait(80)
            self.assertGreater(bar.value(), 0)
            self.assertLess(bar.value(), 80)
            elapsed = bar.animation.currentTime()
            bar.advance(80, 100, phase='prepare')
            self.assertGreaterEqual(bar.animation.currentTime(), elapsed)
            bar.advance(90, 100, phase='prepare')
            QTest.qWait(300)
            self.assertEqual(bar.value(), 90)
            bar.setRange(0, 100)
            bar.setValue(100)
            QTest.qWait(300)
            self.assertEqual(bar.value(), 100)
        finally:
            bar.deleteLater()

    def test_busy_mode_and_phase_changes_stop_previous_animation(self):
        bar = SmoothProgressBar()
        try:
            bar.advance(50, 100, phase='prepare')
            bar.advance(0, 0, phase='work')
            QTest.qWait(300)
            self.assertEqual(bar.maximum(), 0)
            bar.advance(5, 10, phase='work')
            QTest.qWait(300)
            self.assertEqual(bar.value(), 5)
            self.assertEqual(bar.maximum(), 10)
        finally:
            bar.deleteLater()

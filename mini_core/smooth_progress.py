"""Animate between measured progress values without inventing work."""
from PySide6.QtCore import QEasingCurve, QPropertyAnimation
from PySide6.QtWidgets import QProgressBar


class SmoothProgressBar(QProgressBar):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.phase = None
        self.target = None
        self.animation = QPropertyAnimation(self, b'value', self)
        self.animation.setDuration(250)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic)

    def setRange(self, minimum, maximum):
        self.animation.stop()
        self.target = None
        super().setRange(minimum, maximum)

    def setValue(self, value):
        self.animation.stop()
        self.target = None
        super().setValue(value)

    def advance(self, value, total, text='%p%', phase='work'):
        value = max(0, min(value, total))
        changed = self.phase != phase or self.maximum() != total
        self.setFormat(text)
        if changed:
            self.animation.stop()
            super().setRange(0, total)
            super().setValue(0)
            self.target = None
            self.phase = phase
        if total == 0:
            return
        if value == self.target:
            return  # Repeated heartbeat events must not restart the same animation.
        self.animation.stop()
        self.target = value
        self.animation.setStartValue(max(0, self.value()))
        self.animation.setEndValue(value)
        self.animation.start()

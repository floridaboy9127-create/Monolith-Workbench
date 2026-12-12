"""Reliable, shared numeric stepper controls for Monolith dialogs.

Qt's native spin-box sub-controls can lose the upper button's clickable
rectangle on Windows once the spin-box body is styled, even though the arrow
continues to paint.  Monolith therefore hides the native sub-controls and uses
two ordinary push buttons wired to ``stepUp`` and ``stepDown``.  Keeping that
construction here gives every themed dialog the same keyboard-safe,
hold-to-repeat behavior without duplicating platform workarounds.
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractSpinBox, QDoubleSpinBox, QHBoxLayout, QPushButton, QSpinBox,
    QVBoxLayout, QWidget,
)


def wrap_with_steppers(box):
    """Return a holder containing ``box`` and reliable up/down buttons."""
    box.setButtonSymbols(QAbstractSpinBox.NoButtons)
    box.setMinimumHeight(30)

    up = QPushButton("\u25B2")
    down = QPushButton("\u25BC")
    up.setAccessibleName("Increase value")
    down.setAccessibleName("Decrease value")
    up.setToolTip("Increase")
    down.setToolTip("Decrease")
    for button, slot in ((up, box.stepUp), (down, box.stepDown)):
        button.setFixedWidth(24)
        button.setAutoRepeat(True)
        button.setFocusPolicy(Qt.NoFocus)
        button.setStyleSheet("QPushButton { padding: 0px; }")
        button.clicked.connect(slot)

    steppers = QVBoxLayout()
    steppers.setContentsMargins(0, 0, 0, 0)
    steppers.setSpacing(1)
    steppers.addWidget(up)
    steppers.addWidget(down)

    holder = QWidget()
    row = QHBoxLayout(holder)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(4)
    row.addWidget(box, 1)
    row.addLayout(steppers)
    return holder


def make_int_stepper(default, minimum, maximum):
    """Return ``(QSpinBox, holder)`` for a range-bound integer value."""
    box = QSpinBox()
    box.setRange(minimum, maximum)
    box.setValue(default)
    return box, wrap_with_steppers(box)


def make_double_stepper(default, minimum, maximum, step, decimals):
    """Return ``(QDoubleSpinBox, holder)`` for a decimal value."""
    box = QDoubleSpinBox()
    box.setRange(minimum, maximum)
    box.setSingleStep(step)
    box.setDecimals(decimals)
    box.setValue(default)
    return box, wrap_with_steppers(box)


__all__ = ("wrap_with_steppers", "make_int_stepper", "make_double_stepper")

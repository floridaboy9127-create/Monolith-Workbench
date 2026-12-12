"""Math inspector view: immutable state in, validated command values out."""

import weakref
import shiboken6
from PySide6.QtCore import Qt, QEvent, QTimer, QSignalBlocker
from PySide6.QtGui import QShortcut, QKeySequence
from PySide6.QtWidgets import (
    QFrame,
    QVBoxLayout,
    QHBoxLayout,
    QFormLayout,
    QScrollArea,
    QWidget,
    QLabel,
    QPushButton,
    QLineEdit,
    QComboBox,
    QCheckBox,
    QSpinBox,
)
from monolith_core import models
from monolith_core.model_atoms import SCALE_POINTS_PT
from monolith_core.math_alphabets import ROMAN, SANS, TYPEWRITER
from monolith_core.math_glyph_edit import (
    changes_for,
    ReplaceGlyphCharacter,
    SetGlyphScale,
    SetGlyphBold,
    SetGlyphFamily,
    SetGlyphColor,
    SetGlyphLayoutMode,
)
from monolith_qt.chrome_kit import DraggableFrameMixin, cycle_tab_focus


class MathInspector(DraggableFrameMixin, QFrame):
    def __init__(self, bridge, parent):
        super().__init__(parent)
        self._bridge = weakref.ref(bridge)
        self._token = None
        self._state = None
        self._init_drag_state()
        self.setObjectName("MathInspector")
        self.setAccessibleName("Math inspector")
        self._clamp_timer = QTimer(self)
        self._clamp_timer.setSingleShot(True)
        self._clamp_timer.timeout.connect(self._place)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 10, 12, 10)
        strip = QHBoxLayout()
        title = QLabel("Math Inspector")
        strip.addWidget(title)
        strip.addStretch(1)
        self.close_button = QPushButton("Close")
        self.close_button.setAccessibleName("Close math inspector")
        self.close_button.clicked.connect(self.close)
        strip.addWidget(self.close_button)
        outer.addLayout(strip)
        self.mode_label = QLabel()
        self.mode_label.setWordWrap(True)
        outer.addWidget(self.mode_label)
        body = QWidget()
        form = QFormLayout(body)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.char = QLineEdit()
        self.char.setAccessibleName("Selected glyph character")
        self.char.editingFinished.connect(self._character)
        self.scale = QComboBox()
        self.scale.setAccessibleName("Selected glyph size")
        self.scale.currentIndexChanged.connect(self._scale)
        self.bold = QCheckBox("Bold")
        self.bold.setAccessibleName("Selected glyph bold")
        self.bold.checkStateChanged.connect(self._bold)
        self.family = QComboBox()
        self.family.setAccessibleName("Selected glyph family")
        self.family.currentIndexChanged.connect(self._family)
        self.color = QLineEdit()
        self.color.setAccessibleName("Selected glyph color")
        self.color.editingFinished.connect(self._color)
        color_row = QWidget()
        color_layout = QHBoxLayout(color_row)
        color_layout.setContentsMargins(0, 0, 0, 0)
        color_layout.addWidget(self.color)
        self.default_color = QPushButton("Default")
        self.default_color.setAccessibleName("Use default glyph color")
        self.default_color.clicked.connect(lambda: self._property(SetGlyphColor(None)))
        color_layout.addWidget(self.default_color)
        self.layout_mode = QComboBox()
        self.layout_mode.setAccessibleName("Selected glyph layout")
        self.layout_mode.currentIndexChanged.connect(self._layout_mode)
        self.direction = QComboBox()
        self.direction.setAccessibleName("Script direction")
        self.direction.currentIndexChanged.connect(self._script)
        self.depth = QSpinBox()
        self.depth.setRange(0, 4)
        self.depth.setAccessibleName("Exact script depth")
        self.depth.valueChanged.connect(self._script)
        for text, widget in [
            ("Character", self.char),
            ("Size", self.scale),
            ("Style", self.bold),
            ("Family", self.family),
            ("Color", color_row),
            ("Layout", self.layout_mode),
            ("Script direction", self.direction),
            ("Script depth", self.depth),
        ]:
            label = QLabel(text)
            label.setWordWrap(True)
            if widget is not color_row:
                label.setBuddy(widget)
            else:
                label.setBuddy(self.color)
            form.addRow(label, widget)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(body)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        outer.addWidget(scroll)
        script_row = QHBoxLayout()
        self.raise_button = QPushButton("Raise")
        self.lower_button = QPushButton("Lower")
        self.raise_button.setAccessibleName("Raise script level")
        self.lower_button.setAccessibleName("Lower script level")
        self.raise_button.clicked.connect(lambda: self._step("raise"))
        self.lower_button.clicked.connect(lambda: self._step("lower"))
        script_row.addWidget(self.raise_button)
        script_row.addWidget(self.lower_button)
        outer.addLayout(script_row)
        self.suggestions = QPushButton("Math Suggestions")
        self.suggestions.setAccessibleName("Open math suggestions")
        self.suggestions.clicked.connect(self._suggestions)
        outer.addWidget(self.suggestions)
        self.grid_controls = QWidget()
        grid_controls_layout = QVBoxLayout(self.grid_controls)
        grid_controls_layout.setContentsMargins(0, 0, 0, 0)
        grid_label = QLabel("Structure")
        grid_controls_layout.addWidget(grid_label)
        self._grid_buttons = {}
        for row in (
            (("grid:row_before", "Row above"),
             ("grid:row_after", "Row below"),
             ("grid:row_remove", "Remove row")),
            (("grid:column_before", "Column left"),
             ("grid:column_after", "Column right"),
             ("grid:column_remove", "Remove column")),
        ):
            line = QHBoxLayout()
            for action_id, label in row:
                button = QPushButton(label)
                button.setAccessibleName(label + " in current math structure")
                button.clicked.connect(
                    lambda checked=False, value=action_id: self._grid_action(value)
                )
                self._grid_buttons[action_id] = button
                line.addWidget(button)
            grid_controls_layout.addLayout(line)
        self.grid_controls.hide()
        outer.addWidget(self.grid_controls)
        self.message = QLabel()
        self.message.setWordWrap(True)
        self.message.setAccessibleName("Math inspector status")
        outer.addWidget(self.message)
        self._escape = QShortcut(QKeySequence("Escape"), self)
        self._escape.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._escape.activated.connect(self.close)
        bridge.stateChanged.connect(self.render_state)
        bridge.statusChanged.connect(self.message.setText)
        bridge.targetChanged.connect(self._target_changed)
        if parent is not None:
            parent.installEventFilter(self)
        self.apply_theme()
        self.hide()

    def bridge(self):
        value = self._bridge()
        return value if value is not None and shiboken6.isValid(value) else None

    def apply_theme(self):
        self.setStyleSheet(f"""QFrame#MathInspector {{ background:{models.STUDIO_RIBBON_BG}; border:1px solid {models.STUDIO_FAINT}; border-radius:8px; }}
            QLabel,QCheckBox {{color:{models.STUDIO_RIBBON_FG};}}
            QLineEdit,QComboBox,QSpinBox {{background:{models.STUDIO_FIELD_BG};color:{models.STUDIO_RIBBON_FG};}}
            QPushButton {{color:{models.STUDIO_ACCENT};background:{models.STUDIO_RIBBON_BG};padding:4px;}}""")
        self._clamp_timer.start(0) if self.isVisible() else None

    def _place(self):
        parent = self.parentWidget()
        if parent is None or not self.isVisible():
            return
        available = parent.screen().availableGeometry()
        width = max(1, min(parent.width() - 16, available.width() - 16))
        height = max(1, min(parent.height() - 16, available.height() - 16))
        self.setMaximumSize(width, height)
        desired = max(300, self.fontMetrics().horizontalAdvance("M") * 30)
        self.resize(
            min(width, desired), min(height, max(360, self.sizeHint().height()))
        )
        if not self._user_moved:
            self.move(
                max(0, parent.width() - self.width() - 12),
                min(16, max(0, parent.height() - self.height())),
            )
        else:
            self.move(
                min(max(0, self.x()), max(0, parent.width() - self.width())),
                min(max(0, self.y()), max(0, parent.height() - self.height())),
            )

    def event(self, event):
        result = super().event(event)
        timer = getattr(self, "_clamp_timer", None)
        if (
            timer is not None
            and self.isVisible()
            and event.type()
            in (
                QEvent.Type.FontChange,
                QEvent.Type.ApplicationFontChange,
                QEvent.Type.StyleChange,
                QEvent.Type.DevicePixelRatioChange,
                QEvent.Type.ScreenChangeInternal,
            )
        ):
            timer.start(0)
        return result

    def eventFilter(self, obj, event):
        if obj is self.parentWidget() and event.type() in (
            QEvent.Type.Resize,
            QEvent.Type.Show,
            QEvent.Type.Move,
        ):
            if self.isVisible():
                self._clamp_timer.start(0)
        return super().eventFilter(obj, event)

    def showEvent(self, event):
        super().showEvent(event)
        self._clamp_timer.start(0)

    def hideEvent(self, event):
        self._clamp_timer.stop()
        super().hideEvent(event)
        bridge = self.bridge()
        if bridge is not None:
            bridge.release_if_idle()

    def closeEvent(self, event):
        bridge = self.bridge()
        # Return focus while the owning surface is still visible. Hiding first
        # can send focusChanged(None), invalidating a legitimate input level.
        if bridge is not None:
            bridge.finish_focus(True)
        self.hide()
        event.accept()

    def focusNextPrevChild(self, forward):
        return cycle_tab_focus(self, forward) or super().focusNextPrevChild(forward)

    def focus_first_control(self):
        self.close_button.setFocus(Qt.FocusReason.OtherFocusReason)

    def _fill_combo(self, combo, values, state):
        combo.clear()
        if state is None:
            combo.addItem("Unavailable", "__unavailable__")
            return
        if state.mixed:
            combo.addItem("Mixed", "__mixed__")
        for label, value in values:
            combo.addItem(label, value)
        if not state.mixed:
            index = combo.findData(state.value)
            if index < 0:
                combo.addItem(str(state.value) + " (existing)", state.value)
                index = combo.count() - 1
                combo.model().item(index).setEnabled(False)
            combo.setCurrentIndex(index)

    def _target_changed(self, token):
        self._token = token

    def render_state(self, state):
        self._state = state
        widgets = (
            self.char,
            self.scale,
            self.bold,
            self.family,
            self.color,
            self.layout_mode,
            self.direction,
            self.depth,
        )
        blockers = [QSignalBlocker(widget) for widget in widgets]
        props = state.properties or {}
        self.mode_label.setText(
            ("Selected glyphs: " + str(state.count))
            if state.selected
            else "Input level and inherited properties"
        )
        self.message.setText(state.message)
        for w in (
            self.scale,
            self.bold,
            self.family,
            self.color,
            self.default_color,
            self.layout_mode,
        ):
            w.setEnabled(state.available and state.editable)
        self.char.setEnabled(state.available and state.editable and state.count == 1)
        char = props.get("char")
        self.char.setText("" if char is None or char.mixed else char.value)
        self.char.setModified(False)
        self.char.setPlaceholderText("Mixed" if char is not None and char.mixed else "")
        scale = props.get("scale_idx")
        override = props.get("size_pt_override")
        values = [
            (f"{point:g} pt", index) for index, point in enumerate(SCALE_POINTS_PT)
        ]
        if override is not None and (override.mixed or override.value is not None):
            self.scale.clear()
            self.scale.addItem(
                "Mixed" if override.mixed else f"Custom ({override.value:g} pt)",
                "__custom__",
            )
            for label, value in values:
                self.scale.addItem(label, value)
        else:
            self._fill_combo(self.scale, values, scale)
        bold = props.get("bold")
        self.bold.setTristate(bold is not None and bold.mixed)
        self.bold.setCheckState(
            Qt.CheckState.PartiallyChecked
            if bold is not None and bold.mixed
            else Qt.CheckState.Checked
            if bold is not None and bold.value
            else Qt.CheckState.Unchecked
        )
        self._fill_combo(
            self.family,
            [
                ("Default", None),
                ("Roman", ROMAN),
                ("Sans", SANS),
                ("Monospace", TYPEWRITER),
            ],
            props.get("family"),
        )
        color = props.get("color")
        self.color.setText(
            "" if color is None or color.mixed or color.value is None else color.value
        )
        self.color.setModified(False)
        self.color.setPlaceholderText(
            "Mixed" if color is not None and color.mixed else "Default"
        )
        self._fill_combo(
            self.layout_mode,
            [("Margin", "margin"), ("Edge", "edge")],
            props.get("layout_mode"),
        )
        self.direction.clear()
        if state.script_mixed:
            self.direction.addItem("Mixed", None)
        for label, value in [("Baseline", 0), ("Upper", 1), ("Lower", -1)]:
            self.direction.addItem(label, value)
        level = state.input_level
        if level is not None:
            self.direction.setCurrentIndex(
                self.direction.findData(0 if level == 0 else 1 if level > 0 else -1)
            )
        self.depth.setSpecialValueText("Mixed" if state.script_mixed else "0")
        self.depth.setValue(abs(level) if level is not None else 0)
        self.direction.setEnabled(
            state.available and (not state.selected or state.editable)
        )
        self.depth.setEnabled(
            self.direction.isEnabled() and (state.script_mixed or level != 0)
        )
        self.raise_button.setEnabled(self.direction.isEnabled())
        self.lower_button.setEnabled(self.direction.isEnabled())
        self.suggestions.setEnabled(state.available)
        bridge = self.bridge()
        available_actions = {
            action.id: action for action in (bridge.actions() if bridge is not None else ())
            if action.kind == "grid"
        }
        self.grid_controls.setVisible(bool(available_actions))
        for action_id, button in self._grid_buttons.items():
            button.setVisible(action_id in available_actions)
            button.setEnabled(action_id in available_actions and state.available)
        del blockers

    def _grid_action(self, action_id):
        bridge = self.bridge()
        if bridge is None:
            return
        action = next((item for item in bridge.actions()
                       if item.id == action_id and item.kind == "grid"), None)
        if action is not None:
            bridge.dispatch(action, self._token)

    def _property(self, command):
        bridge = self.bridge()
        if bridge is None or self._state is None or not self._state.editable:
            return False
        try:
            changes_for(command)
        except (TypeError, ValueError) as exc:
            self.message.setText(str(exc))
            return False
        bridge.apply_property(command, self._token)
        return True

    def _character(self):
        if self.char.isModified() and self._property(
            ReplaceGlyphCharacter(self.char.text())
        ):
            self.char.setModified(False)

    def _scale(self, index):
        value = self.scale.currentData()
        if type(value) is int:
            self._property(SetGlyphScale(value))

    def _bold(self, state):
        if state != Qt.CheckState.PartiallyChecked:
            self._property(SetGlyphBold(state == Qt.CheckState.Checked))

    def _family(self, index):
        value = self.family.currentData()
        if value is None or value in (ROMAN, SANS, TYPEWRITER):
            self._property(SetGlyphFamily(value))

    def _color(self):
        if not self.color.isModified():
            return
        if self._property(SetGlyphColor(self.color.text().strip() or None)):
            self.color.setModified(False)

    def _layout_mode(self, index):
        value = self.layout_mode.currentData()
        if value in ("margin", "edge"):
            self._property(SetGlyphLayoutMode(value))

    def _script(self, *unused):
        bridge = self.bridge()
        direction = self.direction.currentData()
        depth = self.depth.value()
        if bridge is None or type(direction) is not int:
            return
        if direction != 0 and depth == 0:
            self.depth.setEnabled(True)
            self.message.setText("Choose an exact script depth.")
            return
        bridge.apply_script("exact", direction * depth if direction else 0, self._token)

    def _step(self, action):
        bridge = self.bridge()
        if bridge is not None:
            bridge.apply_script(action, None, self._token)

    def _suggestions(self):
        bridge = self.bridge()
        if bridge is not None:
            bridge.open_suggestions()

"""The math Help cheat sheet and its brief Introduction mention."""
from html import escape

MATH_EDITING_OPENING = (
    "Place the cursor in the part of the equation you want to edit, "
    "such as a numerator or a matrix cell."
)
EDITING_CONTROLS = (
    ("Math Mode on/off", "Ctrl+M"),
    ("Equation editing in document text", "Single-click the part you want to edit"),
    ("Floating equation editing", "Double-click to begin; single-click between its parts afterward"),
    ("Equation editing in a text box", "Enter the text box’s text, then click the equation"),
    ("Equation editing in the Figure Editor", "Select the equation → Enter or F2"),
    ("Character selection", "Drag or Shift+Left/Right within one equation part"),
    ("Character movement", "Left / Right"),
    ("Movement between equation parts", "Tab / Shift+Tab"),
    ("Movement above or below", "Up / Down"),
    ("Selection collapse", "Left moves to its beginning; Right moves to its end"),
    ("Surrounding structure selection", "Esc; repeat to move outward and leave editing"),
    ("Character deletion", "Backspace / Delete"),
    ("Undo", "Ctrl+Z"),
    ("Redo", "Ctrl+Y or Ctrl+Shift+Z"),
)
COMMAND_CONTROLS = (
    ("Math Suggestions", "Ctrl+K, then search by name"),
    ("Search result selection", "Up/Down or PageUp/PageDown"),
    ("Apply selected result", "Enter"),
    ("Close suggestions", "Esc"),
    ("Insert a structure", "With nothing selected, choose it from suggestions"),
    ("Wrap selected content", "Select characters → Ctrl+K → choose fraction, square root, indexed root, vector, or brace"),
    ("Add parentheses", "Select the whole structure → Ctrl+K → Add parentheses to selection"),
    ("Remove a wrapper", "Select the whole structure → Ctrl+K → Unwrap content, when offered"),
)
INSPECTOR_CONTROLS = (
    ("Replace one character", "Character — requires one selected character"),
    ("Character size", "Size"),
    ("Bold", "Bold"),
    ("Font family", "Default / Roman / Sans / Monospace"),
    ("Character color", "Color; Default restores the normal color"),
    ("Character layout", "Margin / Edge"),
    ("Superscript or subscript", "Upper / Lower, then depth 1–4"),
    ("Normal writing height", "Baseline"),
    ("Adjust one script level", "Raise / Lower"),
    ("Script level for subsequent typing", "With nothing selected, choose direction and depth"),
    ("Return subsequent typing to baseline", "Right Arrow"),
    ("Temporary script input", "Hold backtick, use Up/Down, and type; release to restore the previous level"),
    ("Literal backtick", "Tap backtick"),
    ("Panel navigation", "Tab / Shift+Tab"),
    ("Close the panel", "Esc or Close"),
)
GRID_CONTROLS = (
    ("Add or remove rows", "Click a cell → Ctrl+K → choose the row action"),
    ("Add or remove columns", "In a Matrix or Array → Ctrl+K → choose the column action"),
    ("Structure controls in the Inspector", "Open Math Inspector while editing a supported grid"),
    ("Spreadsheet paste", "Copy a rectangle → click the top-left destination cell → Ctrl+V"),
)
INSERT_CONTROLS = (
    ("Fraction", "Alt+F"), ("Radical", "Alt+R"), ("Integral", "Alt+I"),
    ("Sum", "Alt+S"), ("Product", "Alt+P"), ("Limit", "Alt+L"),
    ("Matrix", "Alt+M"), ("Cases", "Alt+C"), ("Vector", "Alt+V"),
    ("Differential", "Alt+D"),
)
OTHER_CONTROLS = (
    ("Symbol Palette", "Math Editor → Symbol or Sidebar → SYM"),
    ("Equation numbering", "Math Editor → Number Equation"),
    ("Equation reference", "Math Editor → Cross-Reference"),
    ("Footnote", "Ctrl+Alt+F"), ("Margin note", "Ctrl+Alt+M"),
    ("Edit a note after its marker", "Ctrl+Alt+N"),
    ("Check Notation", "F8"), ("Complete shortcut reference", "Ctrl+/"),
)
MATH_EDITING_HELP_ROWS = (
    ("text", MATH_EDITING_OPENING),
    ("head", "Editing and navigation"), ("table", EDITING_CONTROLS),
    ("head", "Math commands"), ("table", COMMAND_CONTROLS),
    ("text", "Search terms include frac, sqrt, matrix, piecewise, sigma, and derivative. Entries ending in … open a setup dialog. Recently used structures appear first."),
    ("head", "Math Inspector"),
    ("text", "Open with Ctrl+K → Math Inspector. Select characters before changing their formatting."),
    ("table", INSPECTOR_CONTROLS),
    ("text", "Mixed means the selected characters have different settings. Changing one property preserves the others. ^ and _ are literal characters unless optional script aliases are enabled."),
    ("head", "Matrices and equation rows"), ("table", GRID_CONTROLS),
    ("text", "The copied block must fit the existing grid. Add rows or columns first if needed. Monolith asks before overwriting content or removing occupied rows or columns."),
    ("text", "Cases, Aligned, and Gathered support row changes. The final row or column cannot be removed."),
    ("head", "Insert structures"),
    ("text", "Available through Math Editor → Math Expressions or Ctrl+K."),
    ("table", INSERT_CONTROLS),
    ("text", "Use Ctrl+K for Continued Fraction, Nested Radical, General Matrix, Array, Aligned, Gathered, and Brace. Line Break is a document command and cannot be inserted inside an equation."),
    ("head", "Symbols, numbering, and notes"), ("table", OTHER_CONTROLS),
)
MATH_STRUCTURE_REFERENCE = (
    "Fraction", "Continued Fraction", "Radical (Square Root)", "Nested Radical",
    "Integral", "Sum", "Product", "Limit", "Matrix", "General Matrix", "Array",
    "Cases", "Aligned", "Gathered", "Vector", "Brace", "Differential", "Line Break",
)
MATH_SHORTCUT_REFERENCE = (
    EDITING_CONTROLS + COMMAND_CONTROLS + INSPECTOR_CONTROLS + GRID_CONTROLS
    + INSERT_CONTROLS + OTHER_CONTROLS
)
MATH_INTRODUCTION = "Build and edit advanced mathematics directly on the page."


def math_help_html(text_color="#d6deec", heading_color="#ffffff", header_color="#151e31"):
    """Render the approved two-column reference using Qt's rich-text tables."""
    parts = [
        '<html><head><style>body { font-family: Helvetica; font-size: 10pt; color: '
        + escape(text_color) + '; } h2 { font-size: 12pt; color: '
        + escape(heading_color) + '; margin-top: 14px; margin-bottom: 6px; } '
        + 'p { margin-top: 6px; margin-bottom: 8px; }</style></head><body>'
    ]
    for kind, content in MATH_EDITING_HELP_ROWS:
        if kind == "head":
            parts.append('<h2>' + escape(content) + '</h2>')
        elif kind == "text":
            parts.append('<p>' + escape(content) + '</p>')
        else:
            parts.append('<table width="96%" border="0" cellspacing="0" cellpadding="4">'
                         '<tr bgcolor="' + escape(header_color) + '">'
                         '<th align="left" width="42%">Feature</th>'
                         '<th align="left" width="58%">Control</th></tr>')
            for feature, control in content:
                parts.append('<tr><td valign="top" width="42%">' + escape(feature)
                             + '</td><td valign="top" width="58%">'
                             + escape(control) + '</td></tr>')
            parts.append('</table>')
    parts.append('</body></html>')
    return ''.join(parts)

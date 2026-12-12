"""
monolith_core.symbols -- the single, toolkit-agnostic source of truth for the
math/text symbol palette vocabulary.

The categorised symbol list lived in monolith_qt.symbol_panel; it is pure data
(category name -> tuple of unicode characters) with no Qt dependency, so it
belongs on the core side of the stack where every consumer can share ONE copy.
Both the floating Symbol Palette panel (monolith_qt.symbol_panel) and the
canvas right-click "Insert Symbol" submenu (monolith_qt.page_view) import
CATEGORIES from here, so the two can never drift -- adding, removing or
reordering a symbol happens in exactly one place.

No Qt.  No import of the document model.  Pure data, so models.py and the Qt
layer alike can import it without a cycle.  The tuple is transcribed verbatim
from the original panel definition (a value-equality guardrail in the shipping
process asserts it is unchanged).
"""

# The twelve categories: (category name, tuple of unicode symbol characters).
# Transcribed verbatim from the original ui_ribbon.SymbolPanel / symbol_panel.
CATEGORIES = (
    ("Greek lowercase",
     ("α", "β", "γ", "δ", "ε", "ζ", "η", "θ",
      "ι", "κ", "λ", "μ", "ν", "ξ", "ο", "π",
      "ρ", "σ", "τ", "υ", "φ", "χ", "ψ", "ω")),
    ("Greek uppercase",
     ("Α", "Β", "Γ", "Δ", "Ε", "Ζ", "Η", "Θ",
      "Ι", "Κ", "Λ", "Μ", "Ν", "Ξ", "Ο", "Π",
      "Ρ", "Σ", "Τ", "Υ", "Φ", "Χ", "Ψ", "Ω")),
    ("Variant Greek",
     ("ϵ", "ϑ", "ϖ", "ϱ", "ς", "ϕ", "ϰ", "ϴ")),
    ("Number sets",
     ("ℝ", "ℕ", "ℤ", "ℚ", "ℂ", "ℙ", "ℵ", "℘")),
    ("Relations",
     ("=", "≠", "≈", "≡", "∼", "≃", "≅",
      "<", ">", "≤", "≥", "≪", "≫",
      "≺", "≻", "⪯", "⪰", "∝", "⊥", "∥")),
    ("Set theory",
     ("∈", "∉", "∋", "∌",
      "⊂", "⊃", "⊆", "⊇", "⊊", "⊋",
      "∪", "∩", "∅", "∖", "⊔", "⊓")),
    ("Logic",
     ("∀", "∃", "∄", "¬", "∧", "∨",
      "⇒", "⇐", "⇔", "⊢", "⊨", "∴", "∵")),
    ("Operators",
     ("+", "-", "±", "∓", "×", "·", "÷", "∗",
      "⊕", "⊖", "⊗", "⊙", "⊘",
      "∑", "∏", "∐", "∫", "∮", "∬", "∭",
      "√", "∛", "∜", "∇", "∂", "∆")),
    ("Misc math",
     ("∞", "∠", "∡", "∢",
      "′", "″", "‴",
      "…", "⋯", "⋮", "⋱",
      "ℓ", "ℏ", "ℜ", "ℑ")),
    ("Arrows",
     ("→", "←", "↑", "↓", "↔", "↕",
      "⇒", "⇐", "⇑", "⇓", "⇔", "⇕",
      "↦", "↪", "↩", "⇌",
      "↗", "↘", "↙", "↖",
      "↣", "↠", "⟶", "⟵")),
    ("Punctuation",
     ("(", ")", "[", "]", "{", "}",
      "⟨", "⟩", "⌊", "⌋", "⌈", "⌉",
      ".", ",", ";", ":", "!", "?",
      "'", "\"", "`", "~", "/", "\\",
      "|", "‖", "_", "—", "–")),
    ("Currency & misc",
     ("$", "€", "£", "¥", "¢", "₩", "₿",
      "§", "¶", "†", "‡", "•", "°", "©", "®", "™")),
)

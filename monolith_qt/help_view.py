"""
monolith_qt.help_view — the in-app Help overlay (Qt port of
ui_ribbon.HelpView + its data-driven HELP_PAGES).

A read-only, non-modal tool window opened by the one-click Help button
(SHOW_HELP). It lists every command, ribbon control, sidebar button,
keyboard gesture, and symbol-panel category across a left page-list and a
right content pane, exactly like the source. The window is independent of
the Symbol/Stats floaters — opening Help does not close them and vice
versa — and is idempotent open-or-raise (a second SHOW_HELP raises the
existing window). It owns keyboard focus while open (the source's
keeps_focus), so the page is not refocused when Help opens.

HELP_PAGES is the comprehensive reference: sixteen categories, each shown as
one entry in the left page-list, whose topics, commands, interface paths,
shortcuts, notes, and troubleshooting entries populate the right content pane
when the category is selected. Topic pages use ("head", ...) sub-headers and
("entry", name, desc) items. The shortcut reference resolves the shared
keybindings table when displayed, including live user rebindings, so Help and
the shortcut sheet describe the same assignments. Topic-page chord examples
describe the shipped defaults.

The four font bands match the source (Helvetica, within the 9-12 pt
readability band): page-list 10 / active 10 bold, sub-header (head) 12
bold, entry name 11 bold, entry description 10, size annotation 10 italic.
The window is 720x560 at 0.96 opacity with a 168 px left page-list column.
The Tk SmoothScroller has no port — Qt's QTextEdit scrolls natively with
the wheel and Up/Down/PageUp/PageDown/Home/End.
"""

from PySide6.QtCore import Qt
from PySide6.QtGui import (
    QFont, QFontMetrics, QColor, QTextCharFormat, QTextBlockFormat, QTextCursor,
)
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QPushButton, QButtonGroup, QFrame,
    QTextEdit,
)

from monolith_core.models import (
    STUDIO_BG_CHARCOAL_DEEP, STUDIO_RIBBON_FG, STUDIO_RIBBON_HOVER,
    STUDIO_TYPE_WHITE,
)
from monolith_qt.ui_highlight import hover_bg, checked_bg
from monolith_qt.math_editing_reference import MATH_EDITING_HELP_ROWS, math_help_html
from monolith_qt.dialog_keys import attach_click_away_close
from monolith_qt.chrome_kit import ThemedTitleBar, FramelessResizer

# Studio palette tokens, imported from the core single source of truth
# (monolith_core.models, now theme-driven) so this view follows the active
# theme. The Charcoal values are identical so nothing changes on screen.
from monolith_core.models import (
    STUDIO_SIDEBAR_BUTTON_BG,
    STUDIO_CANVAS_SHADOW,
    STUDIO_ACCENT,
)


# ============================================================================
# HELP_PAGES — the comprehensive in-app reference.
# ============================================================================
#
# Each page is (page_name, rows); a row is either ("head", subsection_title)
# for an in-page sub-header, or ("entry", name, desc[, size_pt]) for an item.
# A page's rows may also be a zero-argument callable resolved at show time
# (the shortcut reference resolves the current shared bindings this way).
def _shortcut_help_rows():
    """Render the live binding table without maintaining another shortcut map."""
    from monolith_qt.keybindings import CATEGORY_ORDER, effective_bindings

    bindings = effective_bindings()
    rows = [("entry", "Current shortcuts",
             "Window and action shortcuts include your saved customizations. "
             "Canvas and context gestures apply only on the surface named in "
             "their description. The math editing controls are available by "
             "default; ^ and _ are literal characters unless the optional "
             "script aliases are enabled. The Keyboard control opens the shortcut sheet "
             "and shortcut editor.")]
    for category in CATEGORY_ORDER:
        entries = tuple(binding for binding in bindings if binding.category == category)
        if not entries:
            continue
        rows.append(("head", category))
        for binding in entries:
            keys = binding.keys or "Unassigned"
            rows.append(("entry", keys, binding.label))
    return tuple(rows)


HELP_PAGES = (
    ("Start Here", (
        ("entry", "Categories",
         "The Help page lists sixteen categories on the left. Select a category to show its topics, explanations, commands, interface paths, shortcuts, context notes, related references, and troubleshooting entries in the reading pane on the right."),
        ("entry", "How entries read",
         "Each entry pairs what an action does with its keyboard command, where to find it in the interface, and any context that applies. Topic-page shortcut examples use the shipped defaults. Open Shortcuts & Input Reference for the current keyboard map, including saved customizations."),
        ("entry", "Theme",
         "Help follows the active Monolith Workbench theme selected with the Theme Picker. Its colors, contrast, controls, and interaction states follow the application's existing theme behavior; Help does not introduce a separate theme setting."),
        ("head", "Quick Reference"),
        ("entry", "Open", "Opens a saved .mono project. Shortcut: Ctrl+O. Where: Home \u2192 Open or Sidebar \u2192 OPEN."),
        ("entry", "Save", "Saves the current project and records a version. Shortcut: Ctrl+S. Where: Home \u2192 Save or Sidebar \u2192 SAVE."),
        ("entry", "Undo", "Reverses the latest document action. Shortcut: Ctrl+Z. Where: Home \u2192 Undo or Sidebar \u2192 UNDO."),
        ("entry", "Redo", "Restores the latest undone action. Shortcut: Ctrl+Y or Ctrl+Shift+Z. Where: Home \u2192 Redo or Sidebar \u2192 REDO."),
        ("entry", "Find", "Locates text in the document. Shortcut: Ctrl+F. Where: Home \u2192 Find or Sidebar \u2192 FIND."),
        ("entry", "Replace", "Locates and replaces text. Shortcut: Ctrl+H. Where: Find & Replace bar."),
        ("entry", "Insert Fraction", "Inserts a fraction structure. Shortcut: Alt+F. Where: Math Editor \u2192 Math Expressions \u2192 Fraction."),
        ("entry", "Insert Radical", "Inserts a radical structure. Shortcut: Alt+R. Where: Math Editor \u2192 Math Expressions \u2192 Radical."),
        ("entry", "Symbol Palette", "Opens the symbol collection. No default shortcut. Where: Math Editor \u2192 Symbol or Sidebar \u2192 SYM."),
        ("entry", "Check Document", "Compiles and reviews the document. Shortcut: F7. Where: Command Palette or shortcut."),
        ("entry", "Check Notation", "Reviews mathematical notation consistency. Shortcut: F8. Where: Command Palette or shortcut."),
        ("entry", "Import Image", "Imports a PNG, JPEG, WebP, TIFF, BMP or SVG image, or one page of a PDF, from a file as a floating object. A format is offered where this computer has its image decoder. No default shortcut. Where: Home \u2192 Import or Command Palette."),
        ("entry", "Import Document", "Imports a Word document (.docx, .docm, .dotx, .dotm), an OpenDocument text document (.odt, .ott), a PDF (.pdf) as its pages, as the text read from them or as the text recognized in its page images, a Markdown file (.md, .markdown and their variants), a plain text file (.txt, .text) or a Monolith import-IR file (.monoir) as a new project or into the current document, after a preview of what will be kept. No default shortcut. Where: Home \u2192 Import or Command Palette."),
        ("entry", "Import LaTeX Project", "Imports a LaTeX document -- a single .tex or .ltx file, read alone, a project archive (an Overleaf-style .zip), or a project folder, read as the root file you choose and the files it includes from inside that folder or archive, never anything outside it -- as a new project or into the current document, after a preview of what will be kept. When a single file you choose uses other files in its own folder, Monolith asks whether to read the folder with it rather than leave them out. When the components the project needs are installed, Monolith also compiles a reference copy of it, on a private copy and never in your folder; when that copy compiles, you may import the project as Compiled pages instead of an Editable document. No default shortcut. Where: Home \u2192 Import (LaTeX File, which also opens a .zip archive, or LaTeX Project Folder) or Command Palette."),
        ("entry", "Attach Source File", "Keeps any file with the project, unconverted, as one step Undo removes. No default shortcut. Where: Command Palette."),
        ("entry", "Imported Sources", "Lists the sources the project keeps, saves a copy of any of them, shows a converted import's report, and compares a PDF read as text or by OCR with its pages. No default shortcut. Where: Command Palette."),
        ("entry", "Check Accessibility", "Reviews the document for images missing alt text and for footnotes and margin notes with no text; choosing an empty note in the results opens it for typing. No default shortcut. Where: Command Palette."),
        ("entry", "Select Next Image", "Moves to the next placed image in document order -- on each page its floating images, then its inline images in text order -- so the Menu key or Shift+F10 opens its actions. A floating image is selected; for an inline image the text cursor is placed just before it. No default shortcut. Where: Command Palette."),
        ("entry", "Export PDF", "Produces the PDF representation. No default shortcut. Where: Home \u2192 Export PDF or Sidebar \u2192 PDF."),
        ("entry", "Shortcuts", "Opens the complete shortcut sheet. Shortcut: Ctrl+/. Where: Keyboard control."),
        ("entry", "Command Palette", "Finds and runs a command by name. Shortcut: Ctrl+K. Where: Keyboard shortcut."),
        ("head", "Your first document"),
        ("entry", "Create or open",
         "Begin with a new document or open an existing .mono project. The canvas is the working surface: click to place the caret, type to add text, and use the ribbon or keyboard to insert structured content. Open a project: Ctrl+O \u00b7 Home \u2192 Open \u00b7 Sidebar \u2192 OPEN. Save a project: Ctrl+S \u00b7 Home \u2192 Save \u00b7 Sidebar \u2192 SAVE."),
        ("entry", "Type and select",
         "Typing places characters at the caret using the current font, size, weight, and color. Click to move the caret. Drag across content to create a selection. Arrow keys move through the document; Home and End move to the beginning and end of a line; Ctrl+Home and Ctrl+End move to the beginning and end of the document."),
        ("entry", "Correct an action",
         "Use Undo when an edit does not produce the intended result; use Redo to restore an action that was undone. Undo: Ctrl+Z. Redo: Ctrl+Y or Ctrl+Shift+Z."),
        ("entry", "Add mathematics",
         "Open Math Editor \u2192 Math Expressions and choose a structure, or use one of the Alt shortcuts listed under Mathematics & Technical Notation. Click in a numerator, under a root, or in a matrix cell to edit that part. Ctrl+K opens math suggestions; see Mathematics & Technical Notation for the full guide."),
        ("entry", "Add a page",
         "Use Math Editor \u2192 New Page, Sidebar \u2192 PAGE, or the page-break command. The new page becomes part of the same document and follows the active page setup."),
        ("entry", "Check and export",
         "Run Check Document before final export. Review any entries in the Diagnostics panel, then choose Export PDF. Check Document: F7. Export PDF: Home \u2192 Export PDF or Sidebar \u2192 PDF."),
        ("head", "Protecting your work"),
        ("entry", "Autosave",
         "Autosave preserves document progress at the interval selected in Preferences. It supplements ordinary saving; it does not replace a deliberate Ctrl+S save before closing or delivering a project. Settings: Ctrl+, \u2192 Autosave."),
        ("entry", "Recovery",
         "If Monolith Workbench detects unsaved recoverable work, it presents a recovery prompt. Choose Restore to open the recovered document or Don't restore to continue without it."),
        ("entry", "Version History",
         "Each save can record a dated version. Open the version timeline to review earlier states and restore the one you need. Shortcut: Ctrl+Shift+H. Related: Save, Autosave, Recovery."),
    )),
    ("Writing & Editing", (
        ("head", "Text and navigation"),
        ("entry", "Move caret", "Moves one position or line. Keys: Arrow keys. Context: canvas focused."),
        ("entry", "Start/end of line", "Moves to the line boundary. Keys: Home / End. Context: canvas focused."),
        ("entry", "Start/end of document", "Moves to the document boundary. Keys: Ctrl+Home / Ctrl+End. Context: canvas focused."),
        ("entry", "New line", "Begins a new line with the active pen style. Key: Enter. Context: canvas focused."),
        ("entry", "Delete backward", "Removes content before the caret. Key: Backspace. Context: canvas focused."),
        ("entry", "Delete forward", "Removes content after the caret. Keys: Delete or Shift+Delete. Context: canvas focused."),
        ("entry", "Go to page", "Jumps directly to a page number. Key: Ctrl+G. Context: document open."),
        ("head", "Clipboard and history"),
        ("entry", "Cut", "Removes selected content and places it on the clipboard. Key: Ctrl+X. Where: selection context menu."),
        ("entry", "Copy", "Places selected content on the clipboard. Key: Ctrl+C. Where: selection context menu."),
        ("entry", "Paste", "Inserts clipboard content at the caret or clicked position. Key: Ctrl+V. Where: canvas context menu."),
        ("entry", "Undo", "Reverses the latest document action. Key: Ctrl+Z. Where: Home or sidebar."),
        ("entry", "Redo", "Restores an undone action. Keys: Ctrl+Y or Ctrl+Shift+Z. Where: Home or sidebar."),
        ("entry", "Rich content",
         "Selections may include formatted text and supported structured objects. Rich document content keeps its available structure and formatting when copied through Monolith Workbench."),
        ("head", "Find and replace"),
        ("entry", "Find",
         "Find opens a non-modal search bar and highlights matching text as you type. Shortcut: Ctrl+F. Location: Home \u2192 Find or Sidebar \u2192 FIND. While the bar is focused: Enter finds the next match, Shift+Enter finds the previous match, and Esc closes the bar."),
        ("entry", "Replace",
         "Replace opens the Find & Replace form for locating and revising repeated text. Shortcut: Ctrl+H. Related: Find, Find Next, Find Previous."),
        ("head", "Writing assistance"),
        ("entry", "Autocomplete",
         "When a suggestion appears, press Tab to accept it. Press Esc or Enter to dismiss it and continue typing without the suggestion."),
        ("entry", "Bullets and lists",
         "Open the text right-click menu and choose Bullets to set or remove the current line's marker, style, continuation behavior, and marker size."),
        ("entry", "Spellcheck",
         "Misspelled words are available through the word's context menu. Choose a suggestion to replace the word, Add to Dictionary to retain it as accepted vocabulary, or Ignore to skip it for the current session. Settings: Ctrl+, \u2192 Spellcheck. Related: Check Document, Diagnostics."),
    )),
    ("Mathematics & Technical Notation", MATH_EDITING_HELP_ROWS),
    ("Typography & Formatting", (
        ("head", "Character formatting"),
        ("entry", "Bold", "Toggles bold for the selected text, or for the text you type next when nothing is selected. Shortcut: Ctrl+B. Path: Edit Page \u2192 Bold."),
        ("entry", "Italic", "Toggles italic for the selected text, or for the text you type next when nothing is selected; turning it off sets the text upright. Shortcut: Ctrl+I. Path: Edit Page \u2192 Italic."),
        ("entry", "Size", "Selects the active point-size preset. Shortcut: Ctrl+0 through Ctrl+9. Path: persistent Size strip."),
        ("entry", "Font", "Selects an available document font. No default shortcut. Path: Edit Page \u2192 LaTeX Font."),
        ("entry", "Color", "Selects the active text color. No default shortcut. Path: Edit Page \u2192 Color."),
        ("entry", "Size presets",
         "The size presets range from the smallest preset at Ctrl+0 to the largest at Ctrl+9; the normal body-text default occupies the middle of the scale."),
        ("head", "Line alignment"),
        ("entry", "Alignment",
         "Choose Left, Center, Right, or Full Justification from the Caret Position menu on the Home tab; the mode in force is checked when the menu opens. Ctrl+E cycles through the same alignment sequence for the current line."),
        ("head", "Format Painter"),
        ("entry", "Format Painter",
         "Copy formatting from a selection or the character before the caret, then apply it to the next selection. Copy formatting: Ctrl+Shift+C. Apply formatting: Ctrl+Shift+V. Location: Edit Page \u2192 Format Painter."),
    )),
    ("Page Design & Navigation", (
        ("head", "Page Setup"),
        ("entry", "Page Setup",
         "Page Setup controls the document's page size, side margins, top and bottom margins, line height, and paragraph gap. Location: Edit Page \u2192 Page Setup. Related: Page Border, Line Break, Full Page."),
        ("head", "Full Page"),
        ("entry", "Full Page",
         "Full Page switches the current line between the standard centered writing column and the full printable width. Shortcut: Alt+Delete. Location: Edit Page \u2192 Full Page."),
        ("head", "Page borders and section breaks"),
        ("entry", "Borders and breaks",
         "Open Page Setup to choose a Page Border or styled Line Break. The collections are organized into Academic, Fiction, and Nonfiction groups."),
        ("head", "Zoom"),
        ("entry", "Zoom in", "Enlarges the document view. Shortcut: Ctrl+=."),
        ("entry", "Zoom out", "Reduces the document view. Shortcut: Ctrl+-."),
        ("entry", "Fit page", "Fits the complete page in the viewport. Shortcut: Ctrl+Shift+0."),
        ("entry", "Fit width", "Fits the printable width in the viewport. Where: Zoom menu."),
        ("entry", "Preset percentage", "Applies the selected zoom percentage. Where: Zoom menu."),
        ("entry", "Zoom scope", "Zoom changes the view, not the document's true point sizes."),
        ("head", "Page Rail"),
        ("entry", "Page Rail",
         "The Page Rail displays page thumbnails for visual navigation through longer documents. Shortcut: Ctrl+Shift+P."),
        ("head", "Non-Printing Marks"),
        ("entry", "Non-Printing Marks",
         "Show or hide spaces, paragraph marks, and page breaks without changing exported output. Shortcut: Ctrl+Shift+8."),
    )),
    ("Tables, Figures & Objects", (
        ("head", "Tables"),
        ("entry", "Insert and edit",
         "Use Math Editor \u2192 Table to choose a row and column count and insert a floating table. Double-click or enter the table's editing mode to work with cell content."),
        ("entry", "Cell menu",
         "Right-click a table cell to insert a row above or below, insert a column to the left or right, delete the current row, or delete the current column. Row or column deletion remains unavailable when it would remove the table's final row or column."),
        ("head", "Diagrams and figures"),
        ("entry", "Diagram/Editor",
         "Open Math Editor \u2192 Diagram/Editor to create and edit a figure. Figures are placed on the page's floating-object layer and retain their visual structure for canvas display and export."),
        ("head", "Text boxes"),
        ("entry", "Text boxes",
         "Insert a text box from the persistent Text Box control. A text box may include text, a label, border styling, fill styling, and transparency. Right-click to reopen its style controls; double-click to edit its text."),
        ("head", "Images"),
        ("entry", "Insert an image",
         "Imports a PNG, JPEG, WebP, TIFF, BMP or SVG image, or one page of a PDF, from a file and places it as a floating object. The format is detected by the file's content signature, not its extension. For a multi-page TIFF or PDF a preview window shows each page before you choose one: the arrow keys move through the pages, Enter imports the selected page, and Esc cancels (the status line names the page imported). Pasting or dropping such a file imports its first page. An animated WebP or PNG is not supported. An image whose embedded colour profile is larger than 16 megabytes (16,777,216 bytes) is refused. An SVG must be a self-contained static drawing: scripts, event handlers and references to files or web addresses outside it are refused. WebP, TIFF and BMP images are converted losslessly to PNG in the exported PDF; SVG drawings and PDF pages stay vector. An image is placed either floating (positioned freely on the page) or inline (inside a line of text, sitting on the baseline and moving with the text). To move a floating image into the text, click in the text where it should go, then right-click the image and choose Place inline at text cursor; right-click an inline image and choose Make floating image to free it where it stands (it stays inside the page margins, like any floating image). Each is one undoable step, and the image keeps its size, crop, alt text and other properties (a rotated floating image cannot be placed inline). Inline images export at their exact size on their line, and Check Accessibility reports an inline image that lacks alt text. Colours are shown and exported in sRGB: an image with its own colour profile (a wide-gamut phone photo, an Adobe RGB image, a CMYK image with its printer profile) is converted once, so the canvas and the exported PDF show the same colours, and a CMYK image appears in the PDF as its RGB rendering. The original file is kept unchanged in the project. Importing never freezes the window: a slow file (a large image, a network drive, or a cloud file that downloads when opened) shows a progress bar after a quarter of a second, and Cancel -- or Esc -- stops the import with the document unchanged. Starting a new project, opening one or restoring a version while an import is being read stops it the same way, so nothing read for the document you left is placed in the one that replaced it. Only ordinary files are imported: a folder, a named pipe or a device is refused at once. A picture format is offered only when this computer has the image decoder that shows it: the file picker lists only those, and any other is refused with a message saying why. Where: Home \u2192 Import or Command Palette."),
        ("entry", "Paste an image",
         "Pastes an image copied to the clipboard, or one or more image files copied from the file manager, each as a floating object. Pasting several files is a single undoable step. Shortcut: Ctrl+V. Where: canvas context menu, Paste."),
        ("entry", "Drag and drop",
         "Drags image files, or image data, from another application onto the page. Each dropped image is placed as a floating object at the point it is released; dropping several is a single undoable step."),
        ("entry", "Replace image source",
         "Replaces a placed image's file while keeping its position and width -- a floating image stays where it is on the page, an inline image stays at its place in the text -- with the height following the new image's proportions. Right-click the image (or press the Menu key or Shift+F10, as for Image properties) and choose Replace image source, then select the new image file (PNG, JPEG, WebP, TIFF, BMP, SVG or PDF; for a multi-page file you choose the page in the same page preview). One undoable step."),
        ("entry", "Image properties",
         "Sets an image's alt text, marks it decorative, and sets its size and crop -- all from the keyboard. Right-click the image and choose Image properties. From the keyboard, press the Menu key or Shift+F10 with a floating image selected, or with the text cursor just before an inline image (move it there with the arrow keys); Select Next Image in the Command Palette reaches either kind. This works the same for floating and inline images; an inline image stays at its place in the text. A decorative image needs no alt text; a non-decorative image with no alt text is reported by Check Accessibility. Screen readers announce each placed image by its alt text (an image without alt text is announced as having none) and skip images marked decorative; every field of this dialog is announced by name. Size is the image's box in points; with Keep aspect ratio set, changing one side follows the other. An inline image made larger than the printable area is scaled down to fit it, keeping its proportions. Crop trims a percentage from each edge of the image as it is displayed; changing the crop keeps the image at the same scale on the page, and Reset crop shows the whole image again. The canvas and the exported PDF show exactly the cropped region, at full resolution. All changes are one undoable step."),
        ("entry", "Resize an image",
         "Drag an image's handles to resize it with its aspect ratio preserved. An image larger than the printable area is fitted to it when inserted, and every image is kept within the page margins."),
        ("head", "Documents"),
        ("entry", "Import a document",
         "Import Document reads a document file into Monolith. This build imports Word documents (.docx, .docm, .dotx, .dotm), OpenDocument text documents and templates (.odt, .ott), PDF files (.pdf) as their pages, as the text read from them or as the text recognized in their page images, Markdown files (.md, .markdown, .mdown, .mkd, .mkdn, .mdwn, .mdtxt, .mdtext), plain text files (.txt, .text) and Monolith import-IR files (.monoir). A Word, OpenDocument, PDF or import-IR file is recognized by its content, not its name; Markdown and plain text have no signature of their own, so they are recognized by their extension together with content that reads as text (a file with no extension at all is read as plain text when it is UTF-8 or begins with a byte order mark). The file is read by a separate, restricted reader process, and nothing changes until you confirm. A preview then shows how many elements will be kept and how, and notes everything that changes or cannot be kept. Choose A new project (recommended) to open the document as a new, unsaved project -- you are asked to save or discard unsaved work first -- or Insert at the text cursor to add it to the current document as one step that Undo removes. Enter imports; Esc cancels. The original file is kept inside the project when it is saved. A file of a format this build does not offer is refused before it is read, with a message naming its format; a project that already holds content imported from it still opens, saves and exports."),
        ("entry", "PDF pages",
         "A PDF records where every mark on a page is, not what the marks mean, so Import Document imports its pages as they are: each page you choose becomes a whole page of the document -- the original page itself, never a reconstruction of it -- and the original file is kept inside the project when it is saved, each page naming its page of it. In the preview, Pages as chooses how the pages are used: Fixed pages (the default) are the original pages, printed as they are, and hold nothing of their own; Backgrounds to write on print beneath the text and objects you place on the page; References to write over are shown beneath what you write on the page, faded, and are never printed. Pages chooses which pages: all, or page numbers and ranges such as 1-3, 7. The preview names every page size, and says where the pages land in the mode you choose: a page keeps its true size, centred, when it fits the document's page, and a larger one is scaled down to fit, keeping its proportions -- it is never enlarged. A new project takes the page size the pages all have when it is one of Monolith's page sizes (within a point); otherwise it keeps its default size. Inserting places the pages where the text cursor is, as a page break there would: an empty page is replaced by them, and a cursor inside the text moves the text after it onto a page after them. The canvas and the exported PDF show the same page in the same place; the export places the original page, so its text and drawings stay as sharp as in the file. Annotations -- links, comments, highlights, form fields -- are not part of a placed page, and the preview counts them. Scripts, actions, forms, attached files, links and multimedia in the PDF are never run or opened: the preview names each, and they stay in the project's saved copy of the file. A page the reader does not accept (one with no resources, an empty page box, or a rotation that is not a quarter turn) is named with the reason and not imported; an encrypted (password-protected) PDF is declined. Right-click an imported page to take its source page away: Remove this page for a fixed page, or Remove the page's background (or reference) to keep what you wrote on it; Undo restores it. A fixed page holds no text: typing, pasting and inserting do nothing there. A placed page is a picture of the original page, so a screen reader cannot read its text: Check Accessibility lists every printed PDF page (fixed or background) as a page without readable text. To import a PDF's text instead of its pages, see PDF text."),
        ("entry", "PDF text",
         "In the Import Document preview, Read the file as: Text and structure reads the text of the chosen pages and reconstructs its structure as editable content (Pages as does not apply then): paragraphs and headings, with bold, italic, underline, strike-through, superscripts, subscripts, languages and links; lists and their items; quotations; code; tables; footnotes, placed where their mark stands; and figures. A reconstruction is never exact, and the preview names the basis it used. A tagged PDF -- one whose author declared its structure, as many programs can when exporting -- is read from that structure: its elements are at best Normalized, and a table keeps its rows, cells, spans and header rows; text the structure leaves out is reconstructed from where it stands and placed after the page's structured text, and the preview counts it. A PDF without declared structure is reconstructed from where its text stands on the page -- its columns, reading order, paragraphs, headings (by their size), lists (by their markers) and notes (by their raised marks) -- and every element is Approximated; running heads, running feet and page numbers are left out and counted, and a table found this way is read as one paragraph per cell, row by row. Right-to-left text (Hebrew, Arabic) is put in reading order by the Unicode bidirectional algorithm. A glyph whose text the file does not make knowable reads as the replacement character (\ufffd), counted in the preview. A picture on the page is a figure that is not converted; the project's saved copy of the file keeps it. Invisible text over a page -- such as a layer an earlier text recognition left over a scanned page -- is read as text, and the preview counts it. A scanned page holds a picture of its text, which this reading does not read: the preview names such a page, and a PDF with no text to read is declined; to read such pages, see PDF scanned pages (OCR). In Imported Sources, Compare with Source shows a PDF read as text beside its pages: every element read, in reading order, outlined and numbered on the page it was read from -- solid blue when the file declared it, dashed orange when inferred from the layout, dotted green when its text was recognized in the page image -- with its basis, its unreadable glyphs, the recognition's confidence and how it was kept. The arrow keys move through the elements, and Esc closes."),
        ("entry", "PDF scanned pages (OCR)",
         "In the Import Document preview, Read the file as: Text recognized from the page images (OCR) reads a PDF's text as Text and structure does, except that each chosen page with no visible text of its own -- a scanned page, a picture of its text -- is drawn at 300 dpi (less for a page too large to draw at that resolution, which the preview names) and its text recognized by the Tesseract OCR engine, in the languages you check under Languages to recognize (the languages Tesseract has installed, in the order listed; at least one). A page with visible text of its own is read from that text, never recognized, and the preview names such pages; invisible text over a recognized page -- an earlier recognition's layer -- is replaced by the new recognition, and counted. The recognized text is reconstructed as the file's own text is, from where it stands on the page: columns, reading order, paragraphs, headings by their size, lists by their markers, tables, notes by their raised marks, and running heads, running feet and page numbers left out; a page fed in askew is read along its skew, and a line turned a quarter turn along its own direction. Recognition is never exact: every element is Approximated, and it carries the engine's confidence in it, which the preview gives page by page and Compare with Source element by element (outlined dotted green). Recognition reads characters, not their style: recognized text is neither bold nor italic, a subscript reads on its line, and a misread character stays as it was read -- a bullet read as another sign leaves its list read as paragraphs, and a note's small raised mark read as punctuation leaves the note read as a paragraph where it stands. A word on a turned line is placed as a whole: the engine does not place its characters on the page. A picture on a scanned page is not separated from it; the project's saved copy of the file keeps every page. Recognizing takes a few seconds a page: the progress window names each page, Cancel stops at once with nothing imported, and choosing other pages or reading choices in the preview recognizes only pages not yet recognized in the languages chosen. Text recognition needs Tesseract installed and on your PATH; without it, the choice is shown disabled, with the reason. Nothing in the file is run, and the recognition runs in a separate, restricted process that may start Tesseract and nothing else."),
        ("entry", "OpenDocument text documents",
         "From an OpenDocument text document or template (.odt, .ott) -- as LibreOffice, Collabora, OnlyOffice and others save them -- this build converts the same things it converts from a Word document, read as the OpenDocument standard (version 1.3) states. Headings keep their outline level (a level past 9 is shown at 9, and reported); paragraphs keep their alignment and direction, and text its bold, italic, underline, strikethrough, superscript and subscript, including formatting from the document's styles. Formatting Monolith does not carry is reported where it differs from the document's default paragraph style, and every font is reported with the font used instead. Numbered and bulleted lists keep their nesting, and each item its number exactly as the document shows it -- continued and restarted lists, multilevel numbers, Roman numerals and letters included; numbered headings keep their numbers. A number in another format is shown in digits and reported. Page styles become sections, with their page size, orientation, margins and columns, and a change of page style starts a new page; headers and footers are read and reported. When the document names no page style for its first page, its default page style is used, as LibreOffice uses it. Links keep their text and address, bookmarks and cross-references are read, and every field keeps the text it last showed -- it is never updated or run, and nothing it names outside the file is fetched. Footnotes and endnotes, comments, tables (with merged cells, header rows and nested tables), pictures (with their size, crop, rotation and alt text), text boxes, simple shapes, charts (read from the data saved with them), embedded objects (shown by their preview picture, never opened), formulas (as Monolith's own math) and citations with their sources are read as they are from a Word document. A document with tracked changes is imported in the view you choose in the preview -- every change accepted, or every change rejected -- and the content the view leaves out is listed as omitted. Anything this build does not convert is kept exactly in the project's saved copy of the source and named in the report. Macros are never run, and nothing outside the file is ever fetched. An encrypted (password-protected) document is declined."),
        ("entry", "LaTeX documents",
         "From LaTeX (Import, then LaTeX File or LaTeX Project Folder), Monolith reads the root file and the files it includes from inside the folder you chose -- never anything outside it -- and reading them runs nothing in the project (the reference copy described below is compiled separately, on a private copy). A whole project can also be chosen as an archive: LaTeX File opens a project .zip (an Overleaf-style \"Download Source\" archive), whose root file you choose if it holds more than one, and it is read as exactly the same files unpacked into a folder would be -- an archive with an unsafe member name, a case or Unicode-normalization name collision, encryption, or a member past a size budget is refused whole before anything is read. When you choose a single .tex or .ltx file (LaTeX File) that refers to other files sitting beside it in its folder -- chapters it inputs, pictures it includes, a bibliography database, or a class or package file of its own -- Monolith asks, before reading anything, whether to read the folder with it (the default) or the file on its own; reading the folder with it is the same as choosing that folder with this file as the root, and a self-contained file is never asked. Standard editor magic comments at the head of a file are honoured: % !TEX root = <file> names the project's real root (so choosing a chapter that carries it reads the whole project, rooted at the file it names, when that file sits in the same folder and is itself a root), and % !TEX program = pdflatex or xelatex names the engine kept LaTeX is set for (a directive naming an engine this build does not run, such as lualatex, is noted and the import continues). Monolith converts headings, paragraphs, text styles, accented characters, lists, quotations, verbatim code, math (its exact source kept), labels, references and citations, footnotes (set at the foot of the page their mark lands on, numbered as LaTeX numbers them -- per chapter in the report and book classes -- and set as LaTeX sets them, a note too long for its page continuing on the next; a formula Monolith cannot read, or a construct other than text, a formula or a citation, inside a note is listed in the report and kept in the source); margin notes (\\marginpar, set beside the line they stand in, in the right margin, or the left under \\reversemarginpar with the note's own left-hand text, and moved down when they would overlap the note above, as LaTeX sets them), figures with their pictures (sized against the page the source lays out, a PDF at the page it names), tables with their spans and header rows, the bibliography databases the document cites, and the numbers LaTeX gives sections, equations, figures, tables, theorems, list items and footnotes (for the article, report and book classes: headings and captions carry their numbers, and references read them); a display the math reader does not read, a multi-line display, and a numbered display are kept as LaTeX blocks rendered in their document with LaTeX's numbers, so no display equation is lost; a formula in the text the math reader does not read is kept the same way in its line, set on the baseline exactly as LaTeX set it (as one unit, so a line does not break inside it), so no formula is lost; any other LaTeX in the text that stands on its own -- the author's own commands, and commands Monolith does not convert -- is kept the same way in its line, where LaTeX sets nothing occupying nothing (references and citations LaTeX has not numbered, lone special characters, pictures Monolith cannot read, and pieces of TeX programming are kept only in the report); the author's own macros (\\newcommand and its relatives, \\DeclareMathOperator, \\def, \\let) are expanded exactly as LaTeX expands them, and a macro that does TeX programming is kept as written; formulas are read in LaTeX's own equal spellings (\\le as \\leq, amsmath's \\lvert as |, \\hat x as \\hat{x}, \\dots as the dots amsmath chooses) wherever LaTeX makes them the same; calligraphic capitals (\\mathcal) are Monolith's own math letters, set with TeX's widths and drawn with TeX's own glyphs; every environment it does not yet convert becomes a LaTeX block holding its exact source, rendered in the document it came from (that document's preamble, among its own files), and every other construct it does not yet convert is kept as its exact LaTeX and named in the report. Before the preview, Monolith reads the components the project declares it needs -- its document class, the packages it loads and its bibliography style -- and checks which are not installed in your TeX distribution (any class or style file the project ships with itself counts as present); each one not installed is listed under Dependencies in the import preview. This is advisory only: the imported text is fully editable whichever components are installed, and checking them installs, fetches and compiles nothing -- a missing component matters only to the reference copy described next and when you later export or compile. Where no TeX distribution is found at all, no component is checked and none is reported. When every component the project needs is installed and an engine is available, Monolith also compiles a reference copy of the project with your own TeX distribution -- on a private copy, never in your folder, nothing installed, fetched or run beyond the engine the project is set for (pdflatex, or xelatex where its % !TEX program names it or it loads a package that needs it, such as fontspec) and BibTeX, with shell escape off and reads confined to the project and the distribution -- and the preview says whether that reference copy compiled, in how many pages and passes. This is only a reference: the editable document above it is always what is imported, whether or not the reference copy compiles, and a build that fails or takes too long is simply noted and stopped. When the copy fails to compile and the import's own reading shows exactly one environment or one group left open at the very end of a file, and closing it there leaves nothing else open, Monolith closes it in the private copy only -- never in your files or the editable import -- and compiles again, keeping the correction only if the corrected copy compiles; the preview says so, and its technical details list the correction. Cancelling the import stops the build at once. When the reference copy compiles, Monolith offers a choice before the preview: import the project as an Editable document (the default -- the converted text and math) or as Compiled pages. As compiled pages, nothing is converted to editable content: the exact compiled PDF is placed as fixed pages, and the LaTeX project itself is kept with the project as an attached source, both committed as one step that a single Undo removes together. The preserved LaTeX project is then listed in Imported Sources, where Save a Copy writes it back byte for byte. The choice is offered only when a reference copy compiled; where none did, the editable import is the only faithful one and no choice is shown. To help the choice, Monolith measures how complete the editable conversion is -- the share of the document's body content (its text, math, footnotes, tables and the rest) that became editable content rather than being kept as raw LaTeX -- and shows it, for example “The editable conversion holds 94% of this document's content.” When that share is low, importing as compiled pages is recommended for an exact copy; the measurement is advisory and the choice remains yours."),
        ("entry", "Word documents",
         "From a Word document this build converts headings (by their outline level), paragraphs with their alignment and direction, and text with bold, italic, underline, superscript and subscript, including formatting that comes from the document's styles; line, column and page breaks; and each section's page size, orientation, margins and columns. Headers and footers are read and reported. Numbered and bulleted lists are converted with their nesting, and each item keeps its number exactly as Word shows it -- continued and restarted numbering, multilevel numbers such as 1.2, Roman numerals and letters included; a number in another format (such as 1st, or a number in words) is shown in digits and reported. The numbers are kept as text, so they do not renumber as you edit. A bullet Monolith has is kept as it is; any other bullet, such as a symbol-font or picture bullet, becomes a standard bullet and is reported. Character and paragraph formatting Monolith does not carry -- such as size, colour, strikethrough and indentation -- is reported where it differs from the document's normal text, and every font is reported with the font used instead. A link's text is kept and its address is listed in the report, and bookmarks and cross-references are read. A field -- a page number, a date, a cross-reference -- keeps the text it last showed, which will not update; it is never run, and nothing it names outside the file is fetched. Footnotes become Monolith footnotes: each mark stands where it stood, numbered as the document numbers them (in the format it declares), and its note -- its paragraphs, with their bold, italic and scripts, formulas and citations -- is set at the foot of the page its mark lands on, as LaTeX sets a footnote, the page's text making room for it; a note too long for its page continues at the foot of the next. A picture, list or table inside a note is not set there, and is listed in the report and kept in the source. Endnotes are placed at the end of the document as text: each mark and each note's number is text, so they do not renumber as you edit. Comments are read with their text and listed in the report; Monolith does not show them, and they stay in the project's saved copy of the source. Content controls, custom XML elements and smart tags keep their content, and a table of contents inside a content control is read like any other; the control itself is listed in the report. A control showing only its prompt text (such as \"Click here to enter text.\") is left empty, the prompt not being content; one linked to data keeps its current text. Tables are read with their merged cells, header rows and nested tables. Monolith's table cells hold plain text, so each cell shows its text in its own column -- a list as its items after their labels, a nested table as its cells' text, a link or field as its text -- and the merges, header rows and table formatting are listed in the report. Pictures are imported at their size, with their crop and alt text; a picture placed on the page is placed in the text where it is anchored, and its rotation, flips and effects are listed in the report. A picture linked to a file outside the document is never fetched, and a format Monolith cannot read is listed rather than converted. A text box's text is placed right after the paragraph it is anchored in, and pictures inside groups are imported at their size; the box itself is listed in the report. Charts are read from the data saved with them: a pie, a column chart and a scatter chart become Monolith charts with their values and colours, a column chart of several series shows its bars in one row labelled by category and series, and a kind of chart Monolith does not draw is listed with the reason; a chart's embedded spreadsheet is never opened. Lines, arrows and unfilled shapes with straight sides, and unfilled ellipses, become Monolith drawings at their size, drawn in ink; their colour and arrowhead style, if any, are listed in the report. A filled shape, a curved one, or a shape inside a group is kept in the source and listed with the reason. A SmartArt diagram's text is placed as a bulleted list, nested as the diagram nests it, right after the paragraph it is anchored in; its layout is listed in the report. An embedded object (a spreadsheet, a document, a file shown as an icon) is shown by the preview picture saved with it, labelled in the report; the object itself is kept in the project's saved copy of the source, never opened or run, and a linked one is never fetched. A preview in a format Monolith cannot read (EMF or WMF) is listed instead. A document with tracked changes is imported in the view you choose in the preview -- as it now reads, every change accepted (the default), or as it read before, every change rejected -- and the report counts every change the view resolved; the content the view leaves out is listed as omitted. Changing the choice reads the document again and shows its new preview before anything is imported. Inserted, deleted and merged table cells are kept as they stand, and reported. Citations become Monolith citations of the sources the document's bibliography holds, which are imported with them; a citation's page, volume and suffix follow it as text. The bibliography the document displayed is not imported as text: Monolith generates it from the cited sources, at the end of the document (a heading above it is kept as written). Text in any script is kept exactly, and exports as the editor shows it -- characters Latin Modern lacks (Chinese, Japanese, Korean, Hebrew, Arabic, combining accents) in the font the editor draws them with, which switches the export to XeLaTeX. Monolith does not yet lay out right-to-left text: Hebrew and Arabic show in the order they are stored, and Arabic letters unjoined, and the report says so wherever such text occurs. Equations become Monolith's own math -- fractions, roots, sums, products and integrals, limits, matrices, cases, aligned and gathered rows, accents and braces -- editable like any equation you insert. An equation Word displays on its own line is placed on a line of its own, centred. Wherever Monolith's version differs from the original, the report names the difference: for example, scripts on the line are set as raised text, spacing beside a structure is Monolith's own, and brackets that grow with plain content are set at their normal size. An equation holding something Monolith's math cannot represent -- such as a boxed or phantom expression, an underline, a dot accent, a fraction without a bar, a script before its base, or scripts nested inside a structure -- is not converted: it is kept in the project's saved copy of the source, and the report's details give its LaTeX, which you can paste into a LaTeX block. Hidden text is kept, not shown. Macros are never run, and nothing outside the file is ever fetched. A password-protected document, or a legacy .doc file, is declined."),
        ("entry", "Markdown files",
         "A Markdown file is read as Monolith Markdown 1 -- CommonMark 0.31.2 with the GitHub extensions (tables, strikethrough, task lists and web addresses that link themselves), footnotes, TeX math between $ and $$, and YAML front matter; the report names this profile. Headings become bold text at a heading size, and paragraphs, block quotes, hard line breaks, bold, italic and strikethrough are converted. Lists keep their nesting, and a numbered item keeps its number as written (so it does not renumber as you edit); a task list item shows an open box, or a check mark when it is done. Code blocks and code in a line are kept as plain text, the block's language noted in the report. Tables are read with their header row and column alignment; their cells hold plain text. A link's text is kept and its address listed in the report. Footnotes become Monolith footnotes; a second reference to the same note shows its number. TeX math becomes Monolith's own math; a formula it cannot represent is listed in the report, and the report's details give its LaTeX, which you can paste into a LaTeX block. Front matter is never shown as text: its title, author and language are read and listed in the report (Monolith does not keep a document's title or author), as is anything else it holds. HTML is never interpreted, a picture is never fetched from its address (the address and description are listed), and a horizontal rule has no counterpart: each is listed in the report and stays in the project's saved copy of the source. The file's encoding is found as for plain text, and can be chosen in the preview."),
        ("entry", "Plain text files",
         "A plain text file is decoded by its byte order mark when it has one (UTF-8, UTF-16 or UTF-32), else as UTF-8 when it is valid UTF-8, else as Windows-1252 -- which the preview says, so you can choose another encoding there if its characters look wrong. The preview also asks what makes a paragraph -- lines separated by blank lines (the default), or every line -- and, within a paragraph of several lines, whether its lines are joined into one (wrapped text, the default) or each kept on a line of its own. Changing a choice reads the file again and shows its new preview before anything is imported. Every line ending (CR LF, LF or CR) ends a line, and a file mixing them is noted; a form feed begins a new page. A file that is not text -- one holding a NUL byte without a byte order mark, as a UTF-16 file without its mark does -- is not recognized."),
        ("entry", "Reading the import report",
         "Every element of the source is counted once. Exact: kept without meaningful change. Normalized: the same meaning in a standard form. Approximated: kept, with the difference named in the notes. Kept as source: retained as written, not editable as Monolith content. Omitted: left out by choice. Not converted: not in the document, but kept in the project's saved copy of the source. Unreadable: could not be interpreted in the source format."),
        ("entry", "Attach a source file",
         "Attach Source File keeps a file of any format with the project without converting it -- nothing is added to the document and the file's content is never read as a document. It is one step that Undo removes, and the file is kept inside the project when it is saved."),
        ("entry", "Imported sources",
         "Imported Sources lists every source the project keeps -- each imported document and attached file, with its name, size and how it arrived (inserted, imported as a new project, or attached, not converted). Save a Copy writes the original file back to disk, byte for byte, and checks it against the recorded fingerprint first; View Report shows a converted import's report again; Compare with Source, for a PDF read as text, shows what was read outlined on the pages it was read from (see PDF text). Arrow keys choose a source, Enter saves a copy, Esc closes."),
        ("entry", "Import conflicts",
         "When a document is inserted into the current one, a citation key that already exists is renamed so both works are kept, formatting is carried as direct formatting, and labels become anchors. If an import fails, a message names the step it stopped at and why, and nothing is changed."),
        ("head", "Floating objects"),
        ("entry", "Selection", "Select a floating object before using its object commands."),
        ("entry", "Remove", "Removes the selected object. Keys: Delete or Backspace."),
        ("entry", "Bring forward", "Moves the object one layer forward. Key: Ctrl+]."),
        ("entry", "Send backward", "Moves the object one layer backward. Key: Ctrl+[."),
        ("entry", "Bring to front", "Moves the object to the front layer. Key: Ctrl+Shift+]."),
        ("entry", "Send to back", "Moves the object to the back layer. Key: Ctrl+Shift+[."),
        ("head", "LaTeX and package blocks"),
        ("entry", "Package / LaTeX Block",
         "Use Package / LaTeX Block when a document requires LaTeX content or package capabilities beyond the built-in visual tools. Raw LaTeX Block adds controlled LaTeX source to the document. Package Insertion adds a specialized package to the document's export requirements. Related: Package Catalog, Source Validation, Export PDF."),
    )),
    ("Research, Citations & References", (
        ("head", "Research Panel"),
        ("entry", "Research Panel",
         "The Research Panel gathers scholarly search and citation work in one place. Focus it with Ctrl+Shift+F, enter a query, review the returned records, and clear the result set when beginning a new search."),
        ("entry", "Sources",
         "Available research sources include arXiv, Crossref, DBLP, DOAJ, Europe PMC, HAL, OpenAIRE, OpenAlex, PubMed, Semantic Scholar, Unpaywall, and Zenodo."),
        ("head", "Citations"),
        ("entry", "Citations",
         "Place the text cursor where the source is being cited, select a research result or an available bibliography record, and choose Insert. Monolith places a short inline citation marker at that exact cursor position. It does not place the full bibliography entry in the paragraph. The marker remains associated with its citation key and source record, so its displayed number or author and year can stay consistent as the document changes. Related: Research Panel, Bibliography Records, Export PDF."),
        ("head", "References"),
        ("entry", "References",
         "For every source cited in the text, Monolith maintains the full bibliography entry once in the consolidated References section at the end of the document. Citing the same source again adds another inline marker where it is needed without duplicating that source in References. If body content is added after the section, References moves below that content so the canvas keeps the same natural document order as the exported PDF. Equation cross references are separate and are managed from Math Editor \u2192 Cross Reference."),
    )),
    ("Review & Diagnostics", (
        ("head", "Check Document"),
        ("entry", "Check Document",
         "Check Document compiles and reviews the current work, opens the Diagnostics panel, and marks relevant canvas locations. Shortcut: F7."),
        ("head", "Diagnostics Panel"),
        ("entry", "Diagnostics Panel",
         "Diagnostics are grouped by severity as errors, warnings, and informational messages. Select a diagnostic to identify the affected part of the document, then correct the content and run Check Document again."),
        ("head", "Check Notation"),
        ("entry", "Check Notation",
         "Check Notation identifies inconsistent mathematical forms, including alternate forms used for the same notation. Shortcut: F8."),
        ("head", "Check Accessibility"),
        ("entry", "Check Accessibility",
         "Check Accessibility reviews the document for images that are not marked decorative and have no alt text, and lists them in the Diagnostics panel. Opening an inline image's finding (click it, or Tab to the list and press Enter) puts the text cursor just before the image; press Esc to close the list and return to the page, and the Menu key or Shift+F10 then opens the image's menu, where Image properties adds the alt text. No default shortcut; run it from the Command Palette. Related: Image properties, Check Document."),
        ("head", "Fonts and packages"),
        ("entry", "Fonts and packages",
         "If a diagnostic reports an unavailable font or package, use the LaTeX Font controls or package tools to review the missing requirement before exporting again."),
    )),
    ("Projects, Recovery & History", (
        ("head", "Project files"),
        ("entry", "Project files",
         "Monolith Workbench stores editable projects as .mono files. Use the project browser to open an existing project or begin a new one. A project holding imported pictures or kept source files is saved as a package, which keeps those files inside the .mono file. The first time a project saved without them is saved as a package -- by Save or by autosave -- its .mono file is first copied, unchanged, to the .backups folder beside it, under a folder named after the project and with the date and time (UTC) of the copy in its name; the copy is checked against the original before the original is replaced, and the save stops if it does not match. Open: Ctrl+O. Save: Ctrl+S."),
        ("head", "Autosave and recovery"),
        ("entry", "Autosave and recovery",
         "Autosave cadence is controlled in Preferences. If recoverable unsaved work is found at startup, the recovery prompt allows that work to be restored before normal editing continues."),
        ("head", "Version History"),
        ("entry", "Version History",
         "Open the version timeline to inspect dated save snapshots and restore an earlier state. Shortcut: Ctrl+Shift+H. Related: Save, Autosave, Recovery."),
        ("head", "Visual Diff"),
        ("entry", "Compare a draft or snapshot",
         "Open Home \u2192 Visual Diff, or select a snapshot in Version History and choose Compare. Pick an earlier snapshot, last save, or autosave to compare with the open draft, including its unsaved edits."),
        ("entry", "Find a recovery copy or another file",
         "Choose Unsaved Work to show available recovery copies and the latest autosave. Use Browse… to pick a .mono project or a PDF. For a PDF file, use the Compiled PDF view."),
        ("entry", "Choose a view",
         "Choose Document to see the canvas, Compiled PDF to check the finished pages, or Source to see changes to content, formatting, objects, and settings. In the page views, pick a page, adjust zoom, and toggle Show highlights."),
        ("entry", "Read the highlights",
         "Green marks matches and red marks changes. In Source, − marks a changed row on the earlier side and + marks one on the current side. Visual Diff is read-only. To roll back a local draft, use Restore in Version History."),
        ("entry", "Compare a shared revision",
         "Open Live Collab \u2192 Revision history and use Compare to compare a shared version with your draft, the current shared version, or another selected revision. Save shared LaTeX source… exports the shared version's source and assets as a ZIP."),
    )),
    ("Live Collaboration", (
        ("head", "Sign in and join"),
        ("entry", "Open Live Collab",
         "Click Live Collab below Help or press Ctrl+Shift+L. Choose Connect. Enter your email and the newest code in the browser, then return to Workbench. A fixed green Online light appears after the connection succeeds. Check all mail folders, including Spam or Junk, if the code is missing."),
        ("entry", "Start or join a shared project",
         "After connecting, the Project list shows collaboration projects, not files on your computer. Click Create Project… if your account can create one, or choose an existing project and click Join Project. To join someone else's project, open the invitation, sign in with the invited email address, and choose Accept invitation. Then connect with that email in Workbench and use Project Settings… \u2192 Refresh projects if needed."),
        ("entry", "Invite or manage a member",
         "As the owner, open Project Settings… \u2192 Project members…, enter the invitee's email, choose Editor or Viewer, and click Send invitation. Use Copy invite link to send it directly if needed. In Members, select a member to change their role or remove project access. In Pending invitations, select an invitation to revoke it before it is accepted."),
        ("entry", "Set your display tag",
         "After joining, use Project Settings… \u2192 Display tag…. Enter up to 25 characters, click Save, and confirm the exact tag. Everyone in the project can see it in Project members and Conversation. You can set it once for each project."),
        ("entry", "Know what each role can do",
         "Owners manage membership. Owners and Editors can create shared documents, post in Conversation, and publish revisions. Viewers can read the conversation and open or compare shared revisions for review."),
        ("head", "Share and review"),
        ("entry", "Create or open a shared document",
         "After joining, the Document list shows documents already shared in that collaboration project; it does not list local Workbench files. Select a revision and click Open Working Copy… to edit it. Revision Tools… \u2192 Refresh revisions reloads the list. Create Blank Shared Document… is available there for an intentionally empty shared record."),
        ("entry", "Import a document",
         "Join a project and click Import Document…. Choose Current Canvas to include the canvas exactly as it is now, including unsaved edits, or Existing .mono File to import a saved Monolith document without replacing the canvas. Enter its shared name. Workbench automatically creates the shared document, publishes revision 1, and selects it. Use Publish Revision… for later changes. Transfer Actions offers Retry transfer and Cancel transfer when available."),
        ("entry", "Compare revisions",
         "Select one revision and use Compare to compare it with your draft or the current shared revision. Select two with Ctrl-click to Compare selected revisions. Use Revision Tools… \u2192 Earlier revisions to load older entries. Visual Diff offers Document, Compiled PDF, and Source. Use Compare \u2192 Cancel comparison to stop a download, or close Visual Diff to stop its preview."),
        ("entry", "Work on a protected copy",
         "Choose Open Working Copy… to edit prose and LaTeX while keeping the original revision and its equations, drawings, and media. Use Preview page, Save or Save As…, Export PDF…, or Save LaTeX source…. Reopen a saved .mono copy with Revision Tools… → Open saved working copy…. Preview and export run in isolation."),
        ("head", "Room and revision history"),
        ("entry", "Chat and point to a revision",
         "Open Conversation after joining the project. Type a message and click Send. To point to a version, select it in Revision history and use Revision Tools… \u2192 Attach to conversation…. Use the Conversation history menu to move between earlier and latest messages. Select a card with a revision and click Go to revision to locate it in Revision history."),
        ("entry", "Review and reconcile alternates",
         "If someone publishes from the same base first, your revision can be kept as an Alternate. Compare the versions, select the alternates you want to resolve, and use Revision Tools… \u2192 Reconcile selected alternates…. Work the changes you want into the current version and choose Publish reconciliation…."),
        ("entry", "Restore an earlier shared revision",
         "Select a prior revision and use Revision Tools… \u2192 Restore selected revision as new…. Confirm the exact version to republish. The restore creates a new revision and keeps the earlier history."),
        ("entry", "Leave and return",
         "Leave Project exits the active project but keeps the account connected so you can immediately choose another project. Disconnect ends the authenticated collaboration session. Closing Live Collab through its X or Esc also stops any live canvas and returns the collaboration session to Offline."),
    )),
    ("Collaboration / Edit", (
        ("head", "Fast path — start editing together"),
        ("entry", "1 — Connect and join",
         "Open Live Collab, choose Connect, select the collaboration project, and click Join Project. Both people join the same project with Owner or Editor access."),
        ("entry", "2 — Choose the shared document",
         "Select an existing shared document with a published revision. To begin with local work instead, use Import Document… → Current Canvas or Existing .mono File; to begin empty, create a blank shared document and publish its first revision."),
        ("entry", "3 — Open the same canvas live",
         "Both people select that document and click Open Live. Protect any unsaved canvas when prompted, then wait for “Live editing is ready” or the status that says the document is current."),
        ("entry", "4 — Edit, leave, and publish",
         "Work on different free logical lines at the same time. A red line belongs to another active editor: place the caret there, request your turn, and wait without interrupting them. When the shared result should become durable history, choose Leave Live and then Publish Revision…. Save or Save As makes only a local .mono copy."),

        ("head", "Open, connect, and choose a project"),
        ("entry", "Open the collaboration workspace",
         "Click Live Collab below Help, or press Ctrl+Shift+L. The panel keeps the project tools, Revision history, Conversation, and live-edit status together. It is modeless, so you can return to the canvas and back without closing your work."),
        ("entry", "Connect and read the Online state",
         "Choose Connect; a source checkout using its staging pilot says Connect to Staging. While browser sign-in is pending, the button says Signing in…. Complete the email sign-in in the browser, using the newest code, and return to Workbench. A fixed green Online light means the authenticated session is ready; it does not by itself mean that a project has been joined. Disconnect ends the account session. If a code is missing, check every mail folder, including Spam or Junk."),
        ("entry", "Select, create, or refresh a project",
         "The Project list contains collaboration projects, not folders or files on this computer. Choose an existing project, or use Create Project… when your account is allowed to create one. Before a project is joined, Refresh projects may appear as a direct button instead of a menu item; use it after accepting an invitation or whenever the list is out of date."),
        ("entry", "Join or leave a project",
         "Select a project and click Join Project. While that request is pending, the same control says Cancel Join. Joining opens its room, shared-document list, roles, revisions, and Conversation. Leave Project exits that room but keeps the account connected, so you can immediately choose another project. Leaving a project also stops any active live-edit session and releases its editing turn."),
        ("entry", "Understand the changing action buttons",
         "Project Settings…, Compare, Revision Tools…, and Transfer Actions… adapt to what is currently possible. If exactly one action is visible, the control becomes that direct action with no drop-down arrow. With two or more actions, it becomes a menu and keeps their normal order. A disabled action stays disabled; one click never runs an action twice."),

        ("head", "People, invitations, and roles"),
        ("entry", "Open Project members",
         "After joining, use Project Settings… → Project members…. Active members can read the Members roster; Owners can also use Pending invitations, the Viewer / Editor / Owner role selector, Change role…, Remove selected member…, Revoke selected invitation…, and Refresh members or Refresh members and invitations. An Owner cannot alter their own row through this dialog, and the project must retain at least one Owner. Membership changes take effect at the service, not merely in the current window."),
        ("entry", "Invite another person",
         "As an Owner, enter the person's email, choose Editor or Viewer, and choose Send invitation. Use Copy invite link when you need to deliver the private link yourself. Workbench distinguishes a submitted invitation from delivery unconfirmed, invalid email, unavailable portal, paused invitations, and other failures; an unconfirmed delivery keeps the copy-link fallback. The recipient opens the invitation, signs in with the invited email, chooses Accept invitation, then connects in Workbench and refreshes the project list if necessary."),
        ("entry", "Know the roles",
         "Owners manage membership and can do everything Editors can. Owners and Editors can create or import shared documents, post to Conversation, publish revisions, and edit supported documents live. Viewers can read Conversation, history, revisions, comparisons, and protected working copies, and can open a supported live document read-only; they cannot post, publish, acquire an editing turn, or mutate the live canvas."),
        ("entry", "Change access or remove someone",
         "An Owner can change an active member's role to Viewer, Editor, or Owner, or remove their project access. The project must always retain at least one Owner. Use Pending invitations to revoke an invitation that has not been accepted. Workbench rechecks current membership for project requests; removing or demoting someone does not depend on their old window closing first."),
        ("entry", "Set a display tag",
         "Use Project Settings… → Display tag… after joining. Enter from 1 through 25 visible characters, save, and confirm the exact value. The tag helps collaborators recognize you in Project members and Conversation. It can be set once for each project, so review it before confirming. Live lock labels currently use a short editor identifier instead of the display tag."),

        ("head", "Choose, create, or import a document"),
        ("entry", "Use the Document list",
         "The Document list contains shared document records in the joined project; it does not browse local files. Selecting a document loads its revision history and makes it the target for Compare, working copies, publication, Conversation cards, and Open Live. Refresh revisions reloads the selected document's current history."),
        ("entry", "Create a blank shared document",
         "Choose Revision Tools… → Create Blank Shared Document…, enter a shared name from 1 through 120 visible characters, and select it. This creates an intentionally empty shared record. It has no live starting point until an immutable revision is published, so use Publish Revision… before Open Live."),
        ("entry", "Import the current canvas",
         "Choose Import Document… → Current Canvas when the document already open in Workbench is what you want to share. This includes the canvas exactly as it is now, including unsaved edits. Give the shared document a name from 1 through 120 visible characters. Workbench creates the record, publishes revision 1, and selects it without turning the local file itself into a shared folder."),
        ("entry", "Import an existing .mono file",
         "Choose Import Document… → Existing .mono File to publish a normal native Monolith project without replacing the canvas you are currently editing. Select the file, give the new shared document a name from 1 through 120 visible characters, and continue. Workbench verifies and uploads that file as revision 1, then selects the new shared record. A protected working-copy .mono intentionally is not accepted as a new native import; reconnect it to its recorded origin with Revision Tools… → Open saved working copy…. If creation of the shared record is left unconfirmed, cancel that attempt and refresh the document list before importing again."),
        ("entry", "Understand the local/shared exchange",
         "A shared revision is an immutable verified copy, not a live link to a file on someone's disk. Import or Publish sends an exact revision to the project. Open Working Copy downloads an exact revision into a protected local editor. Open Live adopts the current verified revision on the main canvas and then exchanges ordered supported edits. These paths are deliberate so a local draft cannot silently overwrite shared history."),

        ("head", "Publish and read revision history"),
        ("entry", "Publish Revision…",
         "Use Publish Revision… when the current canvas should become a durable shared version. Confirm the project, document, and established publication base before sending. The exact canvas bytes are uploaded and verified. A successful publication becomes the current revision when its base is still current; if someone published first from the same base, your work is preserved as an Alternate instead of being discarded."),
        ("entry", "Follow a transfer",
         "The status reports preparation, upload, verification, and publication. While a transfer exists, Transfer Actions appears and offers the Retry transfer and Cancel transfer actions that are enabled for that state. Retry reuses the same staged bytes and operation identity so it cannot create a duplicate publication. Cancel stops the unfinished local transfer—it never deletes an already committed revision. The final receipt says whether the work was Published as the current shared revision, Published as an alternate, or Published as the current shared revision with the selected alternates reconciled."),
        ("entry", "Read the revision list",
         "Revision history labels entries Published as current, Alternate, or Reconciled alternate, with date/time and revision identity. Select an entry to use Compare, Open Working Copy…, Attach to conversation…, Reconcile, or Restore as appropriate. Revision Tools… → Earlier revisions loads older entries without changing the current canvas."),

        ("head", "Compare and work on protected copies"),
        ("entry", "Choose a comparison",
         "Select one revision and use Compare with my draft or Compare with current shared. Ctrl-click two revisions to use Compare selected revisions. Compare keeps its comparison actions together and enables the ones valid for the current selection. Cancel comparison stops an in-progress download or preview."),
        ("entry", "Read Visual Diff",
         "Visual Diff is read-only. Document shows the rendered canvases, Compiled PDF checks the finished pages, and Source shows content, formatting, objects, and settings. Choose pages, adjust zoom, and toggle highlights. Green marks matches and red marks changes; Source uses − for the earlier side and + for the current side. Save shared LaTeX source… writes the selected shared version's source and assets as a ZIP."),
        ("entry", "If a shared preview cannot render",
         "The installed Workbench uses its packaged preview worker and bundled TeX runtime. A source checkout uses the source preview worker. The complete Windows desktop bundle already includes tools/PreviewMiKTeX-v2 beside monolith_core and monolith_qt; extract that bundle as one unit and Document and Compiled PDF find the runtime automatically. The standalone runtime ZIP is a repair payload for an existing extraction and must produce that same folder layout. MONOLITH_PREVIEW_MIKTEX may instead name the exact PreviewMiKTeX-v2 folder. A system TeX installation is not substituted. Source view does not compile TeX and remains available for inspecting a verified shared version; Save shared LaTeX source… asks the preview worker to build the source archive and reports an unavailable runtime instead of opening the shared .mono directly."),
        ("entry", "Open a working copy",
         "Select a revision and click Open Working Copy…. Workbench downloads and verifies that exact version, then opens it in the protected editor with its shared origin attached. Prose and LaTeX source fields are editable there while equations, drawings, and media are retained. Use Document or PDF preview and its page selector; Save or Save As…; Export PDF…; or Save LaTeX source… as a ZIP without replacing the main canvas. A five-second protected autosave supports startup recovery, and closing unsaved work asks Save, Discard, or Cancel. Publish Revision… inside that editor sends its current edits back through a confirmed shared publication."),
        ("entry", "Reopen a saved working copy",
         "Use Revision Tools… → Open saved working copy… to choose a protected .mono file you saved earlier. Workbench validates its shared origin before enabling publication. If the project, document, role, or base no longer permits that publication, the publish control stays disabled rather than guessing at a new destination."),
        ("entry", "Exchange a protected .mono file with another collaborator",
         "Open Working Copy… from the shared revision, then use Save or Save As… in that protected editor. Send the resulting .mono file through the external file-sharing channel you trust. The recipient first connects, joins the same origin project, and selects the same shared document, then uses Revision Tools… → Open saved working copy… to restore the collaboration-aware Publish control. The file carries a verified service, project, document, and source-revision origin: it cannot be retargeted to another room. Opening it through the ordinary File → Open path still protects it, but that standalone protected editor has no Live Collab publication controls; reopen it from the joined collaboration panel when publication is intended."),

        ("head", "Conversation and revision cards"),
        ("entry", "Send a project message",
         "Open the Conversation tab after joining. An Owner or Editor can send a plain-text project message of at most 1,024 UTF-8 bytes; a Viewer reads the room. Conversation belongs to the whole project, so everyone with current access can catch up after reconnecting. If a send is not confirmed, Workbench preserves that exact pending text and shows Retry send. Conversation history → Earlier and Latest move through room activity without changing the selected document."),
        ("entry", "Attach a revision",
         "Select a revision in Revision history and choose Revision Tools… → Attach to conversation…. Add the message you want collaborators to see; use Remove reference if you decide to send the message without its revision card. The resulting card points to that committed revision; it does not duplicate or mutate the document. Conversation cannot attach an arbitrary local file—exchange a protected .mono through your trusted file-sharing channel, or attach a committed revision reference here."),
        ("entry", "Read publication events",
         "A publication also appears in Conversation as a revision event. Current at publication identifies the revision that was promoted when the event was written; Alternate revision identifies work retained as an alternate. These labels record the publication outcome at that moment rather than silently rewriting the event later."),
        ("entry", "Follow a revision card",
         "Select a Conversation card and choose Go to revision. Workbench returns to Revision history and pages backward through older history until it locates the referenced version or reports that it is unavailable. From there you can compare it, open a protected working copy, or review its place in the document's history."),

        ("head", "Alternates, reconciliation, and restore"),
        ("entry", "Why an Alternate exists",
         "Two people may publish from the same earlier head. The first valid publication becomes current; later valid work is retained as an Alternate instead of overwriting it or disappearing. Compare the current revision with each alternate before deciding what to keep."),
        ("entry", "Reconcile selected alternates",
         "Select from one through sixteen unresolved alternates and choose Revision Tools… → Reconcile selected alternates…. Workbench opens the current head—not an alternate—as the protected working copy, so compare the alternates first and manually carry the desired changes into that copy. Then choose Publish Reconciliation…. The selected alternates are marked reconciled only if that new publication becomes current."),
        ("entry", "Restore an earlier revision",
         "Select one earlier revision and choose Revision Tools… → Restore selected revision as new…. Workbench downloads and verifies that revision, then shows a confirmation naming the Source revision and Publication base; use Compare first if you want a visual review. Confirm the exact target. Restore publishes those earlier bytes as a new revision; it does not erase the revisions that came after them."),

        ("head", "Real-time edit: before you begin"),
        ("entry", "What Collaboration / Edit does",
         "This is the real-time editing side of collaboration. Everyone who opens the same shared document live works on the ordinary main canvas; there is no second or replacement editor to learn. Conversation, revision history, Compare, Visual Diff, and protected working copies remain available for the jobs they already do."),
        ("entry", "Make sure the room is ready",
         "Both people need a configured Workbench installation whose project room supports live canvas editing. Sign in, join the same project, and select the same shared document. An Owner or Editor can edit live. If the status says “Chat and revisions are available; this room does not support live canvas editing,” that room is not ready for Collaboration / Edit."),
        ("entry", "Begin from a published revision",
         "A live document starts from its current verified, immutable revision. If the document has no published revision yet, publish one before opening it live. Workbench will say “Publish an immutable revision before opening this document live” when that starting point is missing."),
        ("entry", "Know the initial live support boundary",
         "Live mode supports the ordinary first page and its non-empty automatic overflow pages. Before any live mutation, it refuses later manual pages, source or fixed pages, page-relative floating objects, and an ambiguous empty multi-page flow. The document remains safe and usable outside live mode when one of those topologies is present."),

        ("head", "Open the shared canvas"),
        ("entry", "1 — Join and select",
         "Open Live Collab, connect, choose the project, and click Join Project. In Revision history, choose the shared document you and the other editor intend to work on. Both editors must select that same document."),
        ("entry", "2 — Choose Open Live",
         "Click Open Live beside the live status. Workbench downloads the current revision, verifies its identity and contents, and prepares it on the main canvas. While that work is in progress, the button reads Cancel Open."),
        ("entry", "3 — Protect the canvas already in front of you",
         "If your current canvas has unsaved work, Workbench uses the normal Save / Discard / Cancel protection before replacing it. Save keeps that work, Discard intentionally replaces it, and Cancel leaves your canvas exactly where it was."),
        ("entry", "4 — Wait until the document is current",
         "Read the status beside the button. It tells you when Workbench is opening, catching up, ready, current, waiting for a turn, reconnecting, read-only, or stopped. Begin editing when it reports that live editing is ready or current. The button then reads Leave Live."),

        ("head", "Edit together"),
        ("entry", "Type on a free line",
         "Place the caret and type normally. Workbench privately obtains authority for that logical line, sends the exact operation, and changes the canvas only after the service returns the ordered echo. That brief confirmation is intentional: a refused edit never has to be rolled back from your document."),
        ("entry", "Work on different lines at the same time",
         "Yes—several people can edit different logical lines simultaneously. One person's active line does not freeze the whole document. Each editor sees the other confirmed changes in the same service-assigned order."),
        ("entry", "Know what a logical line means",
         "A hard newline or a hard page-break character ends a logical line. Text that merely wraps because of the window width, zoom, font, or page layout is still the same line. Inserting a hard break creates the next line identity; deleting one touches both lines being merged. A selection spanning several lines needs authority for every affected line. That stable definition keeps the lock attached to the writing, not to one computer's current layout."),
        ("entry", "Move to another line",
         "One collaboration identity holds one editing turn per document; windows signed in as that same identity share the limit. When you edit somewhere else, Workbench releases the previous turn and requests the new line. Keystrokes made during a quick, uncontested switch are kept only while the caret and requested region remain exactly valid; Workbench never guesses after the document changes."),
        ("entry", "Edit structured content",
         "Existing in-flow math, inline tables, inline figures, footnotes, and margin notes use reviewed live adapters: supported math insertion and editing, inline table editing and structure changes, inline figure insertion/editing/resizing, and note-text editing become ordered operations. A whole structured atom can have a tight editing region, so its red lock need not cover unrelated objects on the same visual row."),
        ("entry", "Treat citations and References as protected while live",
         "Existing citation markers and the generated References section remain visible, save normally, and export normally while Live is open. Inserting or removing a citation changes the document bibliography as well as the text, and that combined operation is not part of the current live protocol. Workbench therefore protects citation markers, full reference entries, and the structural separators that keep References at the end of the document. Choose Leave Live before adding, removing, or revising a citation or its source, then publish the completed revision before collaborators reopen it live."),
        ("entry", "Know which durable edits are not live yet",
         "Floating text boxes and other floating structures, generic Paste and Cut, citation or bibliography changes, whole-document settings, manual-page changes, snapshot Undo/Redo, checkpoint restore, reference regeneration, asset-transfer mutations, collection-changing insertions without a reviewed adapter, and unknown future commands fail closed. Workbench reports that the action is not available while editing live and tells you to Leave Live rather than approximating the edit."),

        ("head", "When a line is red"),
        ("entry", "Read the lock",
         "A line being edited elsewhere is tinted translucent red, hatched, bordered, and labelled “LOCKED · Editor <short identifier> editing.” A second window using your own collaboration identity is labelled “LOCKED · Another window editing.” The pattern and label make the state understandable without relying on color, and the same state is exposed to accessibility tools. The overlay is temporary; it is never saved, printed, or exported."),
        ("entry", "What you can still do",
         "You may place the caret, select, read, and Copy locked material. Caret movement, Find, page navigation, zoom, local Save, export, document checks, Help, Conversation, revision reading, and Visual Diff remain available. Workbench blocks only the durable mutation that would collide with the active editor or lacks a complete live operation."),
        ("entry", "Request your turn",
         "Put the caret on the locked line; Request Turn appears only while the caret is inside a region another editor holds. Click it to join the first-in, first-out queue. Trying to type there also requests a turn, but the attempted input is discarded. A request cannot interrupt the current editor or steal the line. One window has one outstanding line request, so while it is queued it cannot begin editing a different line; use Leave Live if you need to cancel the wait. The attempted edit will not suddenly appear later—when the status says your turn was granted, type it again."),
        ("entry", "No one is forced off the line",
         "The active editor keeps the turn while working. Four seconds of local inactivity makes Workbench release it voluntarily; a disconnected or crashed holder is bounded by the service's fifteen-second expiry. While you wait, Workbench refreshes your private request automatically, and an abandoned request expires after ten seconds so a dead window cannot clog the queue."),

        ("head", "Leave, publish, and recover"),
        ("entry", "Leave Live safely",
         "Click Leave Live when you are finished or need an ordinary local-only command. Workbench releases your line, cancels any queued request, stops live polling, removes the temporary overlays, and leaves the synchronized document on the main canvas at a fresh local undo baseline."),
        ("entry", "Publish the synchronized main canvas",
         "Open Live adopts the checkpoint without keeping its old local file path, so Save or Save As creates a local .mono copy and never publishes. To publish the synchronized main canvas safely, first choose Leave Live; then click Publish Revision… to turn it into the next immutable shared checkpoint. A separate protected working copy can still publish through its own confirmed control; that creates a new checkpoint, invalidates the old live epoch, and makes live editors reopen. Chat, local saving, and comparison do not replace the publication boundary."),
        ("entry", "Reconnect without guessing",
         "After a brief connection loss, Workbench reopens the exact live epoch, refreshes the current locks, and catches up the ordered operations before accepting more edits. If another revision has replaced the shared checkpoint, Workbench stops live mode and asks you to reopen instead of mixing two histories."),
        ("entry", "Use an unavailable feature safely",
         "If Workbench says an action “is not available while editing live,” nothing was partially applied. Choose Leave Live, use that feature in ordinary local mode, and publish a revision when you are ready. Snapshot undo/redo, checkpoint restore, reconciliation, document-wide settings, manual-page changes, floating-object edits, and collaborative undo are examples that remain fail-closed until they have complete live operations."),
        ("entry", "Know which panel controls pause while live",
         "While Open Live is active, Workbench keeps the selected project and document fixed. Create Blank Shared Document…, Import Document…, Publish Revision…, reconciliation, restore, and document switching pause so they cannot replace the live epoch underneath another editor. Conversation, revision reading, Compare, selection, copying, local save, and export remain available. Choose Leave Live before using a paused publishing or document-management action."),

        ("head", "Quick troubleshooting"),
        ("entry", "A project or invitation is missing",
         "Confirm that you connected with the exact invited email and accepted the invitation before refreshing. Use Refresh projects, then select the project and Join Project. If it still does not appear, the invitation may be expired or revoked, or an Owner may have removed that membership."),
        ("entry", "A button is disabled",
         "Check the state around the button rather than clicking repeatedly. Common requirements are: Online for project refresh, Joined for documents and Conversation, Owner for membership changes, Owner or Editor for publication, a selected revision for Compare and working copies, two selected revisions for Compare selected revisions, and Leave Live for document-changing or publishing actions."),
        ("entry", "A publish or import is unfinished",
         "Read the transfer status and open Transfer Actions. Retry transfer continues the same verified operation when retry is safe; Cancel transfer abandons only the unfinished transfer. Refresh revisions after completion if another window changed the selected document at the same time."),
        ("entry", "A saved working copy cannot publish",
         "The protected editor enables publication only when its recorded project, document, source revision, and current account still form a safe target. Rejoin the correct project, refresh revisions, and confirm your role. If the base has moved, compare with the current shared revision and create a deliberate reconciliation instead of stripping the saved copy's origin."),
        ("entry", "Open Live is disabled or does not start",
         "If the button is disabled, confirm that you are connected, have joined a project, selected a shared document, and are not already publishing or importing it. The room must support live canvas editing. If Open Live can be clicked but reports that an immutable revision is required, publish the document's starting revision first."),
        ("entry", "Your typing did not appear",
         "Look at the live status before trying again. Workbench never applies a shared edit optimistically. It may still be acquiring a free line, catching up, or waiting behind another editor. On a locked line, the attempted input is intentionally discarded; type again only after your turn is granted."),
        ("entry", "The checkpoint changed",
         "Messages such as “The shared checkpoint changed. Reopen Live to continue” or “A new shared checkpoint is available. Reopen Live to continue” mean another immutable revision became current. Choose Open Live again so every editor resumes from the same verified checkpoint."),
        ("entry", "Live mode stopped",
         "Read the full status before reopening. Leaving the project, selecting another project or account, closing Live Collab through its X or Esc, losing project access, receiving invalid live data, or shutting down Workbench stops live mode and cleans up its turn. Closing the panel also returns the collaboration account session to Offline. A role change from Editor to Viewer can instead leave the current document live but read-only. Reconnect, rejoin, and use Open Live only after any underlying failure is resolved."),
    )),
    ("Export & Fidelity", (
        ("head", "Export PDF"),
        ("entry", "Export PDF",
         "Export PDF produces the document's final PDF representation. If PDF construction cannot be completed, Monolith Workbench can offer the generated .tex source as a fallback. Location: Home \u2192 Export PDF or Sidebar \u2192 PDF. Before exporting: save the project and run F7."),
        ("head", "Bidirectional fidelity"),
        ("entry", "How the canvas and export align",
         "The canvas and export are two representations of the same document. Monolith Workbench aligns them through canvas-to-PDF layout fidelity, canvas-to-LaTeX structural fidelity, TFM font-metric fidelity, page-size and margin fidelity, typography fidelity, mathematical-layout fidelity, and figure, table, text-box, and floating-object placement fidelity."),
        ("entry", "What each side preserves",
         "The canvas honors the layout and metrics expected by PDF and LaTeX output. Export, in turn, preserves the layout, structure, margins, typography, mathematics, and object placement established on the canvas."),
        ("entry", "Images",
         "A placed image is embedded in the exported PDF as a raster at its on-canvas size and position, preserved through the same floating-object placement fidelity as figures, tables, and text boxes."),
        ("head", "LaTeX package failsafe"),
        ("entry", "LaTeX package failsafe",
         "When the built-in visual tools cannot provide the sophistication or complexity a document requires, use LaTeX package insertion. Package support keeps the broader LaTeX ecosystem available for specialized and beautifully typeset work while the rest of the document remains in the Monolith Workbench visual workflow. Location: Package / LaTeX Block. Related: Raw LaTeX Block, Package Catalog, Source Validation."),
    )),
    ("Voice & Reading", (
        ("head", "Dictation"),
        ("entry", "Dictation",
         "Use the Voice control to start or stop dictation. Recognized speech is inserted into the document at the active writing position. Opening a modal dialog stops active dictation."),
        ("head", "Read Aloud"),
        ("entry", "Start or pause", "Starts reading or pauses the active reading session. Shortcut: Ctrl+Shift+R."),
        ("entry", "Stop", "Ends the reading session. Shortcut: Ctrl+Shift+S."),
        ("entry", "Faster", "Increases reading speed. Shortcut: Ctrl+Alt+."),
        ("entry", "Slower", "Decreases reading speed. Shortcut: Ctrl+Alt+,"),
        ("entry", "Voice settings", "Opens voice and speed selection. Shortcut: Ctrl+Alt+R."),
        ("entry", "Speed & Voice", "The Speed & Voice menu, under Read Aloud at the top right, lists the reading speeds from Slowest to Fastest with the speed in force checked; choosing one applies it at the next sentence and keeps it for the next launch. Voice and Language at the foot of the menu opens voice and speed selection."),
    )),
    ("Workspace & Personalization", (
        ("head", "Ribbon and sidebar"),
        ("entry", "Ribbon and sidebar",
         "The ribbon starts with Home, Math Editor, Edit Page, and Custom Keyboard. Visual Diff is on Home. Live Collab is below Help in the top-right controls. Import sits beside Export PDF on the Home tab. The compact sidebar mirrors Open, Save, Undo, Redo, Page, Symbol, Zoom, Find, Statistics, PDF, and Clear."),
        ("head", "Command Palette"),
        ("entry", "Command Palette",
         "Open the Command Palette and type a command name to locate it. Shortcut: Ctrl+K. While open: Up and Down move through results, PageUp and PageDown jump through the list, Enter runs the highlighted command, and Esc closes the palette."),
        ("head", "Statistics"),
        ("entry", "Statistics",
         "Statistics displays live word, character, page, and line counts. Location: Home \u2192 Stats or Sidebar \u2192 STAT."),
        ("head", "Focus Mode"),
        ("entry", "Focus Mode",
         "Focus Mode hides nonessential workspace chrome for a distraction-reduced document view. Shortcut: Ctrl+Shift+D."),
        ("head", "Themes"),
        ("entry", "Themes",
         "Open the theme chooser to select the interface theme and canvas appearance. Shortcut: Ctrl+Shift+T."),
        ("head", "Preferences"),
        ("entry", "Preferences",
         "Preferences contains autosave cadence, spellcheck, reduced-motion, and notification-duration settings. Shortcut: Ctrl+,."),
        ("head", "Keyboard customization"),
        ("entry", "Keyboard customization",
         "Open the shortcut sheet with Ctrl+/. Open the shortcut editor with Ctrl+Shift+K to change supported window-level and action shortcuts, reset one binding, or restore all defaults. Canvas and context-specific keys remain fixed because they belong to the editing surface that handles them."),
    )),
    ("Shortcuts & Input Reference", _shortcut_help_rows),
    ("Troubleshooting & Glossary", (
        ("head", "Troubleshooting"),
        ("entry", "The document does not compile",
         "Save the project, run F7, and review the Diagnostics panel. Resolve the first reported error before rechecking, because later messages may result from the same earlier condition. Review raw LaTeX blocks, inserted packages, and export-font availability when they appear in the diagnostic location."),
        ("entry", "A PDF was not produced",
         "Run Check Document and review compiler diagnostics. If PDF construction remains unavailable, save the generated .tex fallback and preserve the .mono project before continuing."),
        ("entry", "A font is unavailable",
         "Open Edit Page \u2192 LaTeX Font and use the font checking or installation controls. Select an available family or install the required export font, then check the document again."),
        ("entry", "A package is unavailable",
         "Open the Package / LaTeX Block tools and verify the package selection and name. Remove an unnecessary requirement or make the required package available to the LaTeX environment before exporting again."),
        ("entry", "Recovered work appears",
         "Choose Restore to open the recovered state. Save it as a normal project after confirming its content. Choose Don't restore only when the recovered work is not needed."),
        ("entry", "A shortcut does not respond",
         "Confirm that the correct surface has focus. Some shortcuts apply only to the canvas, Find bar, Command Palette, a dialog, mathematical editing, or a selected floating object. Open Ctrl+/ to verify the active binding and Ctrl+Shift+K to review customizable shortcuts."),
        ("entry", "Voice or Read Aloud is unavailable",
         "Confirm that the relevant voice feature is enabled and that the operating system exposes an available input or reading voice. Reopen the voice settings with Ctrl+Alt+R for Read Aloud configuration."),
        ("head", "Glossary"),
        ("entry", "Canvas", "The visual page surface on which document content is written, arranged, and reviewed."),
        ("entry", "Caret", "The insertion position for text and structured content."),
        ("entry", "Display equation", "A mathematical expression placed and optionally numbered as a separate centered line."),
        ("entry", "Floating object", "A figure, table, text box, or other object positioned independently on a page layer."),
        ("entry", "LaTeX package", "An extension that adds specialized commands or typesetting capabilities to LaTeX output."),
        ("entry", ".mono project", "The editable Monolith Workbench document format."),
        ("entry", "Non-printing mark", "A visible editing aid, such as a space or paragraph mark, that is not included in final output."),
        ("entry", "Structure slot", "An editable field inside a mathematical structure."),
        ("entry", "TFM metric", "A TeX font measurement used to align canvas typography with typeset output."),
        ("entry", "Version snapshot", "A dated saved state that can be reviewed and restored."),
        ("head", "Staying oriented"),
        ("entry", "Help while you work",
         "Monolith Workbench is designed so that help is not a separate lesson that must be memorized. This reference remains available while you work: to explain an unfamiliar feature, confirm a familiar command, locate a shortcut, or connect one part of the authoring process to the next."),
    )),
)

# Geometry / appearance — preserved from the source HelpView.
PANEL_W_PX = 720
PANEL_H_PX = 560
ALPHA = 0.96
NAV_W_PX = 168
NAV_PADDING_X = 10


def _wrap_nav_label(label, metrics):
    """Fit the full label at the active button's bold font weight."""
    available_width = NAV_W_PX - 2 * NAV_PADDING_X
    lines = []
    line = ""
    for word in label.split():
        candidate = f"{line} {word}" if line else word
        if line and metrics.horizontalAdvance(candidate) > available_width:
            lines.append(line)
            line = word
        else:
            line = candidate
    lines.append(line)
    # Qt treats a single ampersand in button text as a keyboard mnemonic.
    return "\n".join(lines).replace("&", "&&")


def _qss():
    """Built from current colour globals; rebuilt per call so a live theme
    switch (which rebinds those globals) yields fresh QSS on the next open."""
    return (
    f"QWidget#HelpRoot {{ background: {STUDIO_BG_CHARCOAL_DEEP};"
    f" border: 1px solid {STUDIO_CANVAS_SHADOW}; }}"
    f"QWidget#HelpNav {{ background: {STUDIO_BG_CHARCOAL_DEEP}; }}"
    # Page-list buttons. The active page is re-skinned per-button in
    # _show_page (the bg/fg flip mirrors the source's active highlight).
    f"QPushButton#HelpNavBtn {{ background: {STUDIO_SIDEBAR_BUTTON_BG};"
    f" color: {STUDIO_ACCENT}; border: 0; padding: 2px {NAV_PADDING_X}px;"
    f" text-align: left; }}"
    f"QPushButton#HelpNavBtn:hover {{ background: {hover_bg(STUDIO_ACCENT)};"
    f" color: {STUDIO_TYPE_WHITE}; }}"
    f"QTextEdit#HelpContent {{ background: {STUDIO_BG_CHARCOAL_DEEP};"
    f" color: {STUDIO_RIBBON_FG}; border: 0; }}"
)

def _nav_qss_off():
    """Built from current colour globals; rebuilt per call so a live theme
    switch (which rebinds those globals) yields fresh QSS on the next open."""
    return (
    f"QPushButton#HelpNavBtn {{ background: {STUDIO_SIDEBAR_BUTTON_BG};"
    f" color: {STUDIO_ACCENT}; }}"
)
def _nav_qss_on():
    """Built from current colour globals; rebuilt per call so a live theme
    switch (which rebinds those globals) yields fresh QSS on the next open.
    The ACTIVE page uses the shared checked accent fade
    (monolith_qt.ui_highlight) -- the same "on" language as the ribbon's
    checked controls -- honouring the active theme instead of the old flat
    charcoal fill; the crisp-white text is kept for contrast."""
    return (
    f"QPushButton#HelpNavBtn {{ background: {checked_bg(STUDIO_ACCENT)};"
    f" color: {STUDIO_TYPE_WHITE}; }}"
)


class HelpView(QWidget):
    """Read-only Help overlay. Independent of the Symbol/Stats floaters;
    idempotent open-or-raise via bring_to_front(); owns focus while open."""

    def __init__(self, anchor_window=None):
        # Qt.Tool: a floating utility window that stays above its parent.
        super().__init__(anchor_window, Qt.Tool)
        self._anchor = anchor_window
        self._open = True
        self._active_page = None
        self._page_buttons = []
        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)

        self.setObjectName("HelpRoot")
        self.setWindowTitle("Help Page")
        # Frameless with our themed title bar (accent close) plus the shared
        # FramelessResizer so this Help window's close button honours the active
        # theme and it keeps native edge/corner resizing.
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.resize(PANEL_W_PX, PANEL_H_PX)
        try:
            self.setWindowOpacity(ALPHA)
        except Exception:
            pass
        self.setStyleSheet(_qss())

        self._make_formats()
        self._build_body()
        self._resizer = FramelessResizer(self)
        self._position_overlay()
        # Show the first page.
        self._show_page(0)
        # Pressing outside the panel closes it, like every other window; the
        # action is close() (a QWidget has no reject()), identical to the X.
        attach_click_away_close(self)

    # -- text formats (the four font bands) ----------------------------

    def _make_formats(self):
        def char_fmt(size, bold, italic, color):
            f = QTextCharFormat()
            qf = QFont("Helvetica", size)
            qf.setBold(bool(bold))
            qf.setItalic(bool(italic))
            f.setFont(qf)
            f.setForeground(QColor(color))
            return f

        # head 12 bold, name 11 bold, desc 10, size 10 italic — matching
        # the source's HEAD_FONT / NAME_FONT / DESC_FONT / SIZE_FONT.
        self._cf_head = char_fmt(12, True, False, STUDIO_TYPE_WHITE)
        self._cf_name = char_fmt(11, True, False, STUDIO_TYPE_WHITE)
        self._cf_desc = char_fmt(10, False, False, STUDIO_RIBBON_FG)
        self._cf_size = char_fmt(10, False, True, STUDIO_RIBBON_FG)

        def block_fmt(top, bottom, left):
            b = QTextBlockFormat()
            b.setTopMargin(float(top))
            b.setBottomMargin(float(bottom))
            b.setLeftMargin(float(left))
            return b

        # Spacing mirrors the source tags: head spacing1=12 / spacing3=6;
        # name spacing1=4; desc indented lmargin=16 with a gap below each
        # entry to reproduce the source's blank-line separation.
        self._bf_head = block_fmt(12, 6, 0)
        self._bf_name = block_fmt(6, 0, 0)
        self._bf_desc = block_fmt(0, 8, 16)

    # -- construction --------------------------------------------------

    def _build_body(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(4)

        # Themed title bar: the branded window title (left) + a theme-accent
        # close button (right). Replaces the old hand-rolled title/Close row
        # with the shared chrome, so the close button honours the active theme
        # like every other window and the duplicate title-bar code is gone.
        self._title_bar = ThemedTitleBar(self, "MONOLITH  --  HELP")
        self._title_bar.closeRequested.connect(self.close)
        root.addWidget(self._title_bar)

        # Divider.
        divider = QFrame()
        divider.setFrameShape(QFrame.HLine)
        divider.setFixedHeight(1)
        divider.setStyleSheet(
            f"background: {STUDIO_RIBBON_HOVER}; border: 0;")
        root.addWidget(divider)

        # Body: left page-list + right content pane.
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(8)

        # Left: fixed-width page list.
        nav = QWidget()
        nav.setObjectName("HelpNav")
        nav.setFixedWidth(NAV_W_PX)
        nav_lay = QVBoxLayout(nav)
        nav_lay.setContentsMargins(0, 0, 0, 0)
        nav_lay.setSpacing(2)
        bold_nav_font = QFont("Helvetica", 10)
        bold_nav_font.setBold(True)
        bold_nav_metrics = QFontMetrics(bold_nav_font, nav)
        for idx, (page_name, _rows) in enumerate(HELP_PAGES):
            b = QPushButton(_wrap_nav_label(page_name, bold_nav_metrics))
            b.setObjectName("HelpNavBtn")
            b.setAccessibleName(page_name)
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.setFont(QFont("Helvetica", 10))
            b.setStyleSheet(_nav_qss_off())
            b.clicked.connect(lambda _checked=False, i=idx: self._show_page(i))
            nav_lay.addWidget(b)
            self._nav_group.addButton(b, idx)
            self._page_buttons.append(b)
        nav_lay.addStretch(1)
        body.addWidget(nav)

        # Thin vertical divider between nav and content.
        vline = QFrame()
        vline.setFrameShape(QFrame.VLine)
        vline.setFixedWidth(1)
        vline.setStyleSheet(
            f"background: {STUDIO_RIBBON_HOVER}; border: 0;")
        body.addWidget(vline)

        # Right: read-only content pane.
        self._text = QTextEdit()
        self._text.setObjectName("HelpContent")
        self._text.setReadOnly(True)
        self._text.setLineWrapMode(QTextEdit.WidgetWidth)
        body.addWidget(self._text, 1)

        root.addLayout(body, 1)

    def _position_overlay(self):
        # Roughly centered over the anchor window, mirroring the source.
        if self._anchor is None:
            return
        try:
            geo = self._anchor.frameGeometry()
            x = geo.x() + max(0, (geo.width() - PANEL_W_PX) // 2)
            y = geo.y() + max(40, (geo.height() - PANEL_H_PX) // 2)
            self.move(x, y)
        except Exception:
            pass

    # -- page selection ------------------------------------------------

    def _reskin_nav(self):
        """Re-skin every nav button for the current active page from the current
        colour globals: the active one gets the (accent-free) on-state, the rest
        the accent off-state. Shared by _show_page and apply_theme so a live
        theme switch recolours the accent nav buttons on command without
        repopulating the content pane."""
        idx = self._active_page
        for i, b in enumerate(self._page_buttons):
            try:
                if i == idx:
                    f = QFont("Helvetica", 10)
                    f.setBold(True)
                    b.setFont(f)
                    b.setStyleSheet(_nav_qss_on())
                else:
                    b.setFont(QFont("Helvetica", 10))
                    b.setStyleSheet(_nav_qss_off())
            except Exception:
                pass

    def apply_theme(self):
        """Live-theme hook. This overlay is kept alive (hidden) between opens
        rather than rebuilt, so a live switch re-applies its sheets here. Both
        _qss() and the nav re-skin are rebuilt from the freshly rebound colour
        globals, so the accent-bearing controls (Close, inactive nav buttons)
        track the theme on command instead of only after the next open."""
        self.setStyleSheet(_qss())
        self._reskin_nav()
        self._title_bar.apply_theme()

    def _show_page(self, idx):
        """Select page `idx`: highlight its nav button and repopulate the
        content pane."""
        if not (0 <= idx < len(HELP_PAGES)):
            return
        self._active_page = idx
        self._page_buttons[idx].setChecked(True)
        self._reskin_nav()
        try:
            rows = HELP_PAGES[idx][1]
            if rows is MATH_EDITING_HELP_ROWS:
                self._text.setHtml(math_help_html(
                    STUDIO_RIBBON_FG, STUDIO_TYPE_WHITE, STUDIO_SIDEBAR_BUTTON_BG))
                self._text.moveCursor(QTextCursor.Start)
                self._text.verticalScrollBar().setValue(0)
                return
            if callable(rows):
                rows = rows()
            self._populate(rows)
        except Exception:
            import sys
            import traceback
            traceback.print_exc(file=sys.stderr)

    def _populate(self, rows):
        """Rewrite the content pane with one page's rows. Stacked layout:
        each entry is a bold name line followed by an indented description;
        ("head", ...) rows render as sub-headers. When a section heading and
        its immediately following entry have the same label, the heading is
        the label and the redundant entry-name line is omitted. The entry's
        description and optional size annotation are retained, so every Help
        feature has one visible label without losing content."""
        text = self._text
        text.clear()
        cursor = text.textCursor()
        cursor.movePosition(QTextCursor.Start)
        self._first_block = True

        def begin_block(block_fmt):
            if self._first_block:
                cursor.setBlockFormat(block_fmt)
                self._first_block = False
            else:
                cursor.insertBlock(block_fmt)

        previous_head = None
        for row in rows:
            if not row:
                continue
            if row[0] == "head":
                begin_block(self._bf_head)
                cursor.insertText(row[1], self._cf_head)
                previous_head = str(row[1]).strip().casefold()
                continue
            if row[0] != "entry":
                continue
            name = row[1]
            desc = row[2]
            size_pt = row[3] if len(row) >= 4 else None
            duplicate_heading = (
                previous_head is not None
                and str(name).strip().casefold() == previous_head)
            if not duplicate_heading:
                begin_block(self._bf_name)
                cursor.insertText(name, self._cf_name)
            begin_block(self._bf_desc)
            cursor.insertText(desc, self._cf_desc)
            if size_pt is not None:
                cursor.insertText(f"   ({size_pt} pt)", self._cf_size)
            previous_head = None

        try:
            text.moveCursor(QTextCursor.Start)
            text.verticalScrollBar().setValue(0)
        except Exception:
            pass

    # -- show / hide ---------------------------------------------------

    def bring_to_front(self):
        if not self._open:
            return
        try:
            self.show()
            self.raise_()
            self.activateWindow()
        except Exception:
            pass

    def closeEvent(self, event):
        self._open = False
        super().closeEvent(event)

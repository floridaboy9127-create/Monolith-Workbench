"""
Import preview and report (monolith_qt) -- pipeline step 9 of the document
import: "present preview and ImportReport summary".

Before anything is committed, :func:`preview_import` shows what an import will
do -- first a plain summary (:func:`plain_summary`: what became editable
content, what is kept in its original form, what is not converted, counted in
plain words), then every note the report carries in plain words -- with the
technical detail one click away, behind "Show details" (the adapter that read
it, how every element fared in the seven report dispositions, each note's
code, values and source location, and a reference build's record) -- and asks
how to import it:

* **New project** (the default, the specification's preferred mode): the
  document becomes a new, unsaved project;
* **Insert at the text cursor**: one undoable insertion into the current
  document, under the conflict policy the dialog states.

When the report shows the document has tracked changes, the preview also asks
which view to import (the ``revisions`` option: as the document now reads, or
as it read before); choosing the other one turns Import into **Re-read**, and
the document is read again under it and previewed anew before anything is
committed -- the choice is never made silently. A text format's reading
choices -- the encoding its bytes are decoded in and, for plain text, what
makes a paragraph and what becomes of a wrapped line's break -- are offered
the same way: the values each allows are its adapter's own (``OPTIONS``,
through ``import_registry``), and choosing another re-reads the file. A
PDF's choices -- its pages placed whole, its text and structure read, or
its text recognized from the page images by OCR, and, as pages, how they
are used -- are offered the same way; a choice that applies only under
another (:data:`_READING_DEPENDS`) is disabled while it does not, keeping
the value it was read under. Read by OCR, the languages to recognize are
chosen from those the OCR engine has installed (checkable, in the order
listed; at least one); without the engine, reading by OCR is offered
disabled, with the reason.

:func:`show_import_report` shows a saved import's report again, read-only,
through the same summary.

:func:`show_import_failure` presents a failed import: the stage it failed at
and why. Both render diagnostics through :data:`MESSAGES`, the one catalog that
turns every diagnostic code the import pipeline, mapper and worker emit into a
sentence (a diagnostic stores a stable code and parameters, never a message);
a code this build does not know -- a newer adapter's -- is shown as its code
and parameters rather than hidden. The technical line behind "Show details"
(:func:`describe_technical`) is generated from the code and parameters
themselves, so no wording is held twice.

Presentation only: the report, the pipeline and the commit are
``monolith_core``'s. Keyboard-complete (Tab, arrows, Enter imports, Esc
cancels), every control named for assistive technology, and focus drawn in the
active theme's accent at the same border width, so the high-contrast theme
applies and nothing changes size.
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup, QComboBox, QDialog, QGridLayout, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QPushButton, QRadioButton,
    QVBoxLayout, QWidget)

from monolith_core import import_registry
from monolith_core.import_adapter import PageSetOption
from monolith_core import models as _models
from monolith_core.import_report import DISPOSITIONS
from monolith_qt.chrome_kit import wear_themed_titlebar
from monolith_qt.dialog_keys import (
    exec_nonmodal_dismissable, set_confirm_default)


MODE_NEW_PROJECT = "new_project"
MODE_INSERT = "insert"

# The report codes stating that the document has tracked changes, and the
# view it was read in (their ``view`` parameter).
_REVISION_VIEW_CODES = frozenset(("docx.revisions.view", "odt.revisions.view"))

# A text encoding's name in words (the ``encoding`` choices of the text
# formats, and the encodings their diagnostics name).
_ENCODING_WORDS = {
    "auto": "Automatic (byte order mark, else UTF-8, else Windows-1252)",
    "utf-8": "UTF-8",
    "windows-1252": "Windows-1252 (Western European)",
    "iso-8859-1": "ISO 8859-1 (Latin-1)",
    "utf-16-le": "UTF-16 (little-endian)",
    "utf-16-be": "UTF-16 (big-endian)",
    "utf-32-le": "UTF-32 (little-endian)",
    "utf-32-be": "UTF-32 (big-endian)",
}

# The reading choices a text format offers, in the order shown: each
# option's heading, how its values read, and what the control does. The
# values offered are the adapter's own; one this table does not word reads
# as itself.
_READING_OPTIONS = (
    ("encoding", "Text encoding", _ENCODING_WORDS,
     "The encoding the file's bytes are decoded in."),
    ("paragraphs", "Paragraphs", {
        "blank_lines": "Separated by blank lines",
        "lines": "Every line is a paragraph",
    }, "What makes a paragraph of the file's lines."),
    ("line_breaks", "Lines within a paragraph", {
        "joined": "Joined into one line (wrapped text)",
        "kept": "Each kept on a line of its own",
    }, "What becomes of the break between two lines of one paragraph."),
    ("import_as", "Read the file as", {
        "pages": "Whole pages (the original pages, as they are)",
        "text": "Text and structure (reconstructed, editable)",
        "ocr": "Text recognized from the page images (OCR; reconstructed, "
               "editable)",
    }, "Whether the file's pages are placed whole, or their text and its "
       "structure are read from them as editable content -- the file's own "
       "text, or, on a page that is a picture of its text, the text an OCR "
       "engine recognizes in it."),
    ("pages_as", "Pages as", {
        "fixed": "Fixed pages (the original pages, printed as they are)",
        "background": "Backgrounds to write on (printed beneath your text)",
        "reference": "References to write over (shown, never printed)",
    }, "How each imported page of the file is used."),
)

# A reading choice that applies only while another is chosen a certain way:
# the option, and the option and value it depends on. While that value is
# not chosen, its control is shown disabled -- its value is kept, unused.
_READING_DEPENDS = {
    "pages_as": ("import_as", "pages"),
    "ocr_languages": ("import_as", "ocr"),
}

# The option holding the languages text is recognized in, and the value of
# ``import_as`` that recognizes text (``import_adapter_pdf``).
_OCR_LANGUAGES = "ocr_languages"
_OCR_READING = ("import_as", "ocr")
# Why reading by OCR is offered disabled: no OCR engine is installed.
OCR_UNAVAILABLE_TEXT = (
    "Text recognized from the page images needs the Tesseract OCR engine, "
    "which is not installed here (it was not found on PATH).")

# The page-set choices a fixed-layout format offers (an option the adapter
# declares as a PageSetOption): the option, its heading, and what it does.
_PAGE_SET_OPTIONS = (
    ("pages", "Pages",
     "Which pages of the file are imported: all, or page numbers and ranges "
     "such as 1-3, 7."),
)

# How each report disposition reads to the user: a label and what it means.
DISPOSITION_TEXT = {
    "exact": ("Exact", "kept without meaningful change"),
    "normalized": ("Normalized", "the same meaning in a standard form"),
    "approximated": ("Approximated", "kept, with a difference noted below"),
    "preserved_raw": ("Kept as source", "retained as written, not editable "
                      "as Monolith content"),
    "omitted_by_user": ("Omitted", "left out by choice"),
    "unsupported": ("Not converted", "not in the document; kept in the "
                    "project's saved copy of the source"),
    "invalid_source": ("Unreadable", "could not be interpreted in the "
                       "source format"),
}

# The stage a failed import stopped at, as the user reads it.
STAGE_TEXT = {
    "stage": "while copying the file",
    "probe": "while recognizing its format",
    "parse": "while reading it",
    "validate": "while checking what was read",
    "map": "while converting it",
    "commit": "while adding it to the document",
}

# Every diagnostic code the import pipeline, mapper and worker can emit.
MESSAGES = {
    # mapper: how an element was carried into the document
    "import.bibliography.fields_dropped":
        "A bibliography entry's fields {fields} are not kept.",
    "import.bibliography.uncited":
        "The bibliography entry \"{key}\" is not cited, so it is not added.",
    "latex.accent.unsupported":
        "An accent on a character that cannot be composed is kept in its "
        "original form.",
    "latex.bibliography.formatted_entries":
        "A bibliography this import cannot set as the document's reference "
        "list is kept in its original form.",
    "latex.bibliography.repeated":
        "A second reference list ({command}) is not set: the document has "
        "one reference list.",
    "latex.bibliography.no_style":
        "The document names no bibliography style; its reference list is "
        "set in the {style} style.",
    "latex.bibliography.style_missing":
        "The bibliography style {style} is not found, so the reference list "
        "is not set.",
    "latex.bibliography.style_failed":
        "BibTeX stopped on the bibliography style {style} ({detail}), so the "
        "reference list is not set.",
    "latex.bibliography.list_not_set":
        "The reference list is not set: the document's setup reads or "
        "writes files, so its blocks cannot be compiled.",
    "latex.bibliography.list_set":
        "The reference list is set as LaTeX sets it: {items} entries in the "
        "{style} style.",
    "latex.character.special":
        "A special character outside math is kept in its original form.",
    "latex.citation.empty":
        "A citation that names no source is kept in its original form.",
    "latex.citation.command_as_cite":
        "A citation written with {command}, which the document does not set "
        "as natbib does, is set as LaTeX's own \\cite.",
    "latex.citation.unreadable":
        "A citation written with {command} in a form its package does not "
        "take is kept in its original form.",
    "latex.citation.package_not_kept":
        "Citations are set as LaTeX's own \\cite sets them: the {package} "
        "package's citation style is not kept.",
    "latex.citation.option_unknown":
        "The natbib option {option} is not one natbib knows; it sets nothing.",
    "latex.citation.option_not_kept":
        "natbib's {option} option, which merges citations, is not kept.",
    "latex.citation.style_in_text":
        "A citation style set in the text ({command}) is not kept: the "
        "document's citations print in the style its preamble sets.",
    "latex.command.unregistered":
        "A command Monolith does not convert is kept in its original form.",
    "latex.comment_environment.dropped":
        "A commented-out passage is not content and is left out.",
    "latex.document.no_body":
        "The file has no document body, so it has no content to import.",
    "latex.environment.unregistered":
        "A part of the document Monolith does not convert is kept in its "
        "original form.",
    "latex.file.encoding":
        "The file {path} is read as {encoding}.",
    "latex.formatting.dropped":
        "A formatting command is not kept.",
    "latex.spacing.fixed":
        "A space of a set width is kept at its width.",
    "latex.spacing.approximated":
        "A space of a set width is kept at the nearest width Monolith sets "
        "({set} em where the source sets {requested} em).",
    "latex.spacing.dropped":
        "A space {reason} is left out.",
    "latex.spacing.as_interword":
        "A space {reason} becomes an ordinary space between words.",
    "latex.spacing.stretch_dropped":
        "A space's ability to stretch and shrink is not kept; it keeps its "
        "usual width.",
    "latex.heading.run_in":
        "A run-in heading is kept as bold text opening its paragraph, as the "
        "source sets it; it is not a heading in the document's outline.",
    "latex.part.page_layout_not_kept":
        "A part's title is kept at the top of a page of its own; the space "
        "the source sets around it on that page is not kept.",
    "latex.page.blank_page_not_kept":
        "The source starts some pages on a right-hand page, adding an empty "
        "page where needed; those empty pages are not added.",
    "latex.page.break_without_content":
        "A page break before any content, or after all of it, starts no "
        "page, as in the source.",
    "latex.command.kept_as_block":
        "A \\{command}, which sets paragraphs, a rule or a note of its own, "
        "is kept as a LaTeX block, shown as the document sets it.",
    "latex.paragraph.kept_as_block":
        "A paragraph made only of commands Monolith keeps as written is kept "
        "as one LaTeX block, shown as the document sets it.",
    "latex.break.penalty_dropped":
        "A \\{command} with a strength below 4 only suggests a line break; "
        "the lines break where the paragraph's own breaking puts them.",
    "latex.footnote.unpaired":
        "A footnote mark or footnote text with no partner of the same number "
        "is kept in its original form.",
    "latex.title.authors_stacked":
        "The title's {authors} authors are set one under another, each "
        "centred, rather than side by side.",
    "latex.title.date_fixed":
        "The title shows no date of its own, so it shows the import's date "
        "({date}), as the source would print the day it is compiled; it "
        "does not change after this.",
    "latex.text.today_fixed":
        "Today's date is shown as the import's date ({date}); it does not "
        "change after this.",
    "latex.page.class_typesetting_unknown":
        "The page setup of the document class {document_class} is not known "
        "here, so the page keeps Monolith's own setup.",
    "latex.page.length_not_read":
        "The page length {length} ({value}) is not read, so its class "
        "value is kept.",
    "latex.page.penalty_not_read":
        "The page-break penalty \\{penalty} is set to a value that is not "
        "read, so LaTeX's own value is kept.",
    "latex.page.stretch_part_not_read":
        "The stretch of the page length {length} ({value}) is not read, so "
        "its class stretch is kept.",
    "latex.page.running_head_not_kept":
        "The {style} page style's running heads are not kept; the page "
        "number is printed at the foot of the page.",
    "latex.page.stretch_not_read":
        "The line spacing factor ({stretch}) is not read, so the class's "
        "line spacing is kept.",
    "latex.page.style_not_kept":
        "The page style {style} is not known here; the page number is printed "
        "at the foot of the page.",
    "latex.text.color_definition_unread":
        "A colour definition (\\{command}) is not read; text in that colour "
        "keeps the default colour.",
    "latex.text.color_unknown":
        "The colour {color} is not defined by the document; its text keeps "
        "the default colour.",
    "latex.text.color_without_package":
        "The colour {color} is used though the document loads no colour "
        "package; its text keeps the default colour.",
    "latex.text.font_approximated":
        "The font {font} is not one Monolith sets, so the nearest it sets "
        "is used.",
    "latex.text.leading_not_kept":
        "A line spacing of {baselineskip}pt for {size}pt text is not one the "
        "document's class sets, so the class's spacing for that size is "
        "used.",
    "latex.text.size_unknown_class":
        "A text size ({size}) is not known for the document class "
        "{document_class}, so the text keeps the size around it.",
    "import.section.page_setup_new_project_only":
        "The source's page setup ({fields}) applies to a new project made "
        "from the import; inserted into an open document, the document "
        "keeps its own page.",
    "latex.reference.list_kept":
        "A reference to several labels at once ({label}) is kept in its "
        "original form.",
    "latex.reference.name_empty":
        "A reference by name to a label with no heading or caption before it "
        "prints nothing, as in the source.",
    "latex.reference.number_empty":
        "A reference to a label that stands before anything numbered has no "
        "number to print, so it prints nothing, as in the source.",
    "latex.reference.name_not_text":
        "A reference's name holds a footnote or a note the reference would "
        "set again, so the reference is kept in its original form.",
    "latex.reference.name_unknown":
        "The name a reference prints is not known here, so the reference is "
        "kept in its original form.",
    "latex.reference.names_customised":
        "The document sets its own reference names or formats, so a "
        "reference that prints one is kept in its original form.",
    "latex.reference.names_language":
        "The document's references print names in another language, so a "
        "reference that prints one is kept in its original form.",
    "latex.reference.page_unknown":
        "A page reference prints ?? in bold, as in the source before it is "
        "compiled: the page is only known from the compiled document.",
    "latex.reference.type_unknown":
        "What a reference names is not known here, so the reference is kept "
        "in its original form.",
    "latex.caption.centred":
        "A caption is centred, as the source centres a caption that fits on "
        "one line; a longer caption the source sets as an ordinary "
        "paragraph.",
    "latex.generated.dropped":
        "Content that is made only when the document is compiled is left out.",
    "latex.heading.short_title_dropped":
        "A heading's short title is not kept.",
    "latex.label.duplicate":
        "A reference name is defined more than once; references go to the "
        "first.",
    "latex.link.as_text":
        "A link becomes its text.",
    "latex.list.content_before_item":
        "Content before a list's first item is not kept.",
    "latex.list.labels_unknown":
        "A {environment} list whose labels are defined in a way this import "
        "cannot set is shown with plain markers instead of its own labels.",
    "latex.list.option_not_kept":
        "A list's options ({options}) are not kept: the list is set without "
        "them.",
    "latex.logo.as_text":
        "A typeset logo becomes plain text.",
    "latex.page.layout_unknown":
        "The document sets its own page size, so sizes given against the page "
        "are not kept.",
    "latex.preamble.not_imported":
        "A setup command (used {count} times) sets the document up and is not "
        "content.",
    "latex.project.file_excluded":
        "The file {path} in the project folder was left out ({reason}).",
    "latex.reference.undefined":
        "A reference to something the document never names prints ?? in "
        "bold, as in the source.",
    "latex.equation.number_not_shown":
        "An equation is numbered in the source; its number is not shown here, "
        "though references to it read it.",
    "latex.heading.number_as_text":
        "The heading's number ({number}) is kept as text, as the source "
        "numbered it.",
    "latex.numbering.unknown_class":
        "Numbers are not read for this kind of document; references to them "
        "are kept in their original form.",
    "latex.engine.unsupported":
        "The project names a typesetting engine Monolith does not run; it is "
        "read for one that Monolith runs instead.",
    "latex.engine.directive_conflict":
        "The project names a typesetting engine other than the one its "
        "packages suit; it is read for the engine it names, as asked.",
    "latex.dependency.missing":
        "The project needs the {kind} {file}, which is not installed in your "
        "TeX distribution; the imported text is fully editable, but exporting "
        "or compiling it may need {file} added.",
    "latex.reference.as_text":
        "A reference is kept as its number, as text.",
    "latex.reference.kind_not_supported":
        "A reference command whose package the document does not load is kept "
        "in its original form.",
    "latex.reference.number_unknown":
        "A reference's number is not known here, so the reference is kept in "
        "its original form.",
    "latex.number.from_build":
        "A reference's number ({number}) comes from the compiled document.",
    "latex.number.build_disagreement":
        "A number is {imported} here but {compiled} in the compiled document; "
        "the imported number is kept.",
    "latex.build.corrected":
        "To compile the reference copy, a part of {file} left open at its end "
        "was closed; only that copy was changed, never the project or the "
        "editable import.",
    "latex.equation.kept_multiline":
        "A display of several lines is kept as a LaTeX block, shown as the "
        "document sets it: its full-width alignment has no native form.",
    "latex.equation.kept_numbered":
        "A numbered display is kept as a LaTeX block, shown as the document "
        "sets it, with its numbers.",
    "latex.equation.number_unchecked":
        "The numbers of a display kept as a LaTeX block are not known here: "
        "the block counts them itself, and they may differ.",
    "latex.macro.not_expanded":
        "A use of one of the author's own commands is kept in its original "
        "form: it cannot be read here.",
    "latex.source.macro_definition":
        "A definition of one of the author's own commands cannot be read; its "
        "uses are kept in their original form.",
    "latex.macro.kept_as_block":
        "A use of one of the author's own commands is kept as a LaTeX block, "
        "shown as the document sets it: what it makes is not all converted.",
    "latex.macro.kept_as_written":
        "A use of one of the author's own commands is kept in its original "
        "form: what it stands for is not all converted.",
    "latex.source.include_cycle":
        "A file includes itself; the repeated include is kept in its original "
        "form.",
    "latex.source.include_case":
        "A file was found by ignoring capital letters in its name; a "
        "computer that tells them apart would not find it.",
    "latex.source.include_depth":
        "An included file is nested deeper than files can be included; it is "
        "kept in its original form.",
    "latex.source.include_missing":
        "An included file is not in the project; where it is included is kept "
        "in its original form.",
    "latex.source.include_outside":
        "An included file lies outside the project folder; where it is "
        "included is kept in its original form.",
    "latex.source.unclosed_environment":
        "A part of the document that is opened is never ended.",
    "latex.source.unclosed_group":
        "A group opened with a brace is never closed.",
    "latex.source.unclosed_math":
        "A piece of math is never closed.",
    "latex.source.undecodable":
        "A file is not UTF-8 and declares no encoding; it is read as Latin-1.",
    "latex.source.unmatched_close":
        "A closing brace matches nothing.",
    "latex.source.unmatched_end":
        "An end marker ends nothing that is open.",
    "latex.text.color_dropped":
        "Text colour is not kept; the text is.",
    "latex.text.declaration_dropped":
        "A text setting is not kept.",
    "latex.text.style_dropped":
        "A text style is not kept; its text is.",
    "latex.title.as_paragraphs":
        "The title block becomes centred paragraphs.",
    "latex.value.text_only":
        "Only the text of a title, author, marker or note is kept.",
    "latex.url.approximated":
        "A URL is set as url.sty sets one, but {reason}.",
    "latex.verbatim.as_text":
        "Inline code text is kept as plain text.",
    "latex.verbatim.unclosed":
        "A code passage is never ended; the rest of the file is its text.",
    "latex.verbatim.unregistered":
        "An inline code command is kept in its original form.",
    "latex.text.encoding_as_t1":
        "The document's text is in the {encoding} encoding; it is set in "
        "Latin Modern's T1 fonts, so the characters that encoding sets "
        "otherwise (OT1's < > | and \" among them) and its own ligatures "
        "and kerns may differ.",
    "latex.vertical.code_spacing":
        "The space around a {environment} environment is set as LaTeX's "
        "verbatim sets it, which may differ from that environment's own.",
    "latex.vertical.length_not_read":
        "The length \"{value}\" given to \\{command} cannot be read, so that "
        "space is not set.",
    "latex.vertical.package_spacing":
        "The packages {packages} set vertical space in their own way; the "
        "space between paragraphs, lists and headings is set as the "
        "document's class sets it.",
    "latex.vertical.reference_list":
        "The space around the reference list is set as the document sets "
        "it, not as the source's list does.",
    "latex.list.label_own_line":
        "A list item that does not open with text has its label set on a "
        "line of its own; LaTeX sets the label on the line where the item's "
        "first text begins.",
    "import.vertical.not_placed":
        "Spacing the source sets inside a note, a table cell or another "
        "text of its own is not kept there; that text is set with the "
        "document's own spacing.",
    "import.vertical.settings_not_placed":
        "A paragraph that holds no text does not keep how its source sets "
        "its lines (their line spacing, and what a page break between them "
        "costs); it is set as the document sets them.",
    "latex.block.context_refused":
        "The document's setup reads or writes files, so content kept in its "
        "original form is not shown as a LaTeX block.",
    "latex.bibliography.database_missing":
        "The bibliography database {file} is not in the project folder.",
    "latex.bibliography.duplicate_key":
        "A bibliography entry's key is used twice; the first entry is kept.",
    "latex.bibliography.missing_crossref":
        "A bibliography entry refers to another entry the database does not "
        "hold.",
    "latex.bibliography.read":
        "The bibliography database {file} gave {entries} entries.",
    "latex.bibliography.syntax":
        "A bibliography entry is not well formed and is left out.",
    "latex.bibliography.undefined_macro":
        "A bibliography abbreviation is defined nowhere; it reads as empty.",
    "latex.caption.short_dropped":
        "A caption's short form is not kept.",
    "latex.figure.kept_raw":
        "A figure holding more than pictures, a caption and a label is kept "
        "in its original form.",
    "latex.float.placement_dropped":
        "A figure's or table's placement preference is not kept.",
    "latex.graphics.bounding_box":
        "A picture given explicit bounds is kept in its original form.",
    "latex.graphics.format_unsupported":
        "The picture {file} is in a format Monolith does not read; it is kept "
        "in its original form.",
    "latex.graphics.missing":
        "The picture {file} is not in the project folder; where it is placed "
        "is kept in its original form.",
    "latex.graphics.option_not_kept":
        "A picture's setting is not kept; the picture is.",
    "latex.graphics.outside":
        "The picture {file} lies outside the project folder; where it is "
        "placed is kept in its original form.",
    "latex.table.column_spec":
        "A table whose column layout Monolith does not read is kept in its "
        "original form.",
    "latex.table.kept_raw":
        "A table figure holding more than one table, a caption and a label is "
        "kept in its original form.",
    "latex.table.kept_spans":
        "A table whose cells span columns or rows is kept as a LaTeX block, "
        "shown as the document sets it.",
    "latex.table.kept_formatted":
        "A table whose cells hold more than plain text (math, formatting, a "
        "size or a line break of their own) is kept as a LaTeX block, shown "
        "as the document sets it.",
    "latex.table.longtable_parts":
        "A long table with separate first-page heading or footing rows is "
        "kept in its original form.",
    "latex.table.rules_dropped":
        "A table's rules are not kept; its cells are.",
    "import.raw.as_latex_block":
        "A part of the document Monolith does not convert is kept as a "
        "LaTeX block, exactly as written, and shown as its own document "
        "shows it.",
    "import.equation.as_latex_block":
        "An equation Monolith cannot convert is kept as a LaTeX block, "
        "shown as its own document shows it.",
    "import.equation.as_latex_block_number_unchecked":
        "A numbered equation Monolith cannot convert is kept as a LaTeX "
        "block; its number is not checked and may differ.",
    "import.raw.as_inline_latex_block":
        "Something in the text Monolith does not convert is kept as a "
        "LaTeX block in its line, shown as its own document shows it, and "
        "taking no space where its document shows nothing; it is one unit, "
        "so a line cannot break inside it.",
    "import.equation.as_inline_latex_block":
        "A formula in the text Monolith cannot convert is kept as a LaTeX "
        "block in its line, shown as its own document shows it; it is one "
        "unit, so a line cannot break inside it.",
    "import.bookmark.dropped": "The bookmark \"{name}\" is not kept.",
    "import.break.approximated":
        "A {kind} break is shown as a line or page break.",
    "import.caption.as_paragraph": "A caption becomes an ordinary paragraph.",
    "import.citation.affixes_as_text":
        "A citation's surrounding words are kept as plain text.",
    "import.citation.no_record":
        "The citation \"{key}\" has no bibliography entry.",
    "import.code_block.approximated":
        "A code block is kept as plain text (language: {language}).",
    "import.cross_reference.as_text":
        "A cross-reference to \"{target}\" is kept as plain text.",
    "import.direction.rtl_not_supported":
        "Right-to-left text direction is not kept.",
    "import.document.metadata_dropped":
        "Document information ({fields}) is not kept.",
    "import.text.right_to_left":
        "Right-to-left letters are shown in the order they are stored, left "
        "to right, and Arabic letters unjoined: Monolith does not yet lay "
        "out right-to-left text.",
    "import.equation.approximated":
        "An equation is converted to Monolith's math; {difference}.",
    "import.space.approximated":
        "A space of a set width is shown {set} em wide where the source sets "
        "{requested} em.",
    "import.equation.not_converted":
        "An equation holds something Monolith's math cannot represent; it "
        "is kept in the source, and the details give it written out for a "
        "LaTeX block, ready to paste into one.",
    "docx.equation.not_converted":
        "An equation holds something that cannot be written in LaTeX "
        "({construct}); it is kept in the source.",
    "docx.equation.formatting_dropped":
        "Some formatting of an equation's text is not kept: {fields}.",
    "docx.equation.empty":
        "An equation holds nothing to show; it is kept in the source.",
    "docx.equation.alignment":
        "A displayed equation aligned {alignment} is centred.",
    "import.equation.unsupported":
        "An equation ({syntax}) is not converted.",
    "import.figure.asset_unavailable":
        "An image is not available, so it is not placed.",
    "import.footer.unsupported": "A page footer ({scope}) is not converted.",
    "import.footnote.unsupported": "A note ({note}) is not converted.",
    "import.endnote.as_text":
        "An endnote is placed at the end of the document as text: its "
        "number and its mark are text, so they do not renumber as you edit, "
        "and no separator line is drawn above the notes.",
    "latex.footnote.number_style_unknown":
        "This document changes how footnote numbers are printed; they are "
        "shown as 1, 2, 3.",
    "docx.note.number_format":
        "The document's {note}s are numbered in a format ({format}) Monolith "
        "does not show; they are shown as 1, 2, 3.",
    "docx.note.number_letters":
        "The document's {note}s are numbered with letters; past z, where Word "
        "goes on with aa, bb, Monolith shows numbers.",
    "docx.note.format_varies":
        "The document's {note}s are numbered in different formats in "
        "different sections; one format is used throughout.",
    "docx.note.numbering_start":
        "The document's {note}s start at {start} or restart ({restart}); "
        "Monolith numbers them from 1 through the document.",
    "import.footnote.content_not_placed":
        "A footnote holds something that is not text ({kind}); the rest of "
        "the note is set, and that part is kept in the source.",
    "import.margin_note.content_not_placed":
        "A margin note holds something that is not text ({kind}); the rest "
        "of the note is set, and that part is kept in the source.",
    "import.margin_note.in_note":
        "A margin note stands inside another note, which its own document "
        "cannot set either; it is not set, and it is kept in the source.",
    "latex.marginpar.no_line_before":
        "A margin note stands before any line in its part of the document; "
        "compiled, it is set beside the line before it, and here beside the "
        "line after it.",
    "import.field.bibliography_generated":
        "The bibliography the document displayed is not imported as text: "
        "Monolith generates it from the cited sources, at the end of the "
        "document.",
    "import.field.result_as_text":
        "A field ({type}) is kept as the text it displayed; it will not "
        "update.",
    "import.field.unsupported":
        "A field ({type}) displays nothing, so it is not converted.",
    "import.region.not_kept":
        "A {construct} ({type}) is not kept; its content is.",
    "import.comment.unsupported":
        "A comment by {author} is not converted.",
    "import.header.unsupported": "A page header ({scope}) is not converted.",
    "import.heading.approximated":
        "A level-{level} heading becomes bold text at a heading size.",
    "import.hyperlink.target_dropped":
        "A link's text is kept; its address ({target}) is not.",
    "import.list.numbering_as_text":
        "List numbers are kept as text and will not renumber.",
    "import.list.bullet_substituted":
        "A list bullet ({marker}) is shown as a {bullet} bullet.",
    "import.list.bullet_equivalent":
        "A list marker ({marker}) is shown as the {bullet} bullet.",
    "import.quotation.approximated": "A quotation is kept without indenting.",
    "import.raw.unsupported":
        "A passage of {syntax} source is not converted.",
    "import.section.page_setup_not_applied":
        "The source's page setup ({fields}) is not applied.",
    "import.span.control_characters_dropped":
        "Invisible control characters are removed from the text.",
    "import.span.formatting_dropped":
        "Some text formatting ({fields}) is not kept.",
    "import.image.unavailable":
        "A picture ({media}) is not shown: {reason}.",
    "import.image.fallback_used":
        "A vector picture ({media}) is shown by the copy saved with it: "
        "{reason}.",
    "import.image.rotation_not_kept":
        "A picture's rotation ({degrees} degrees) is not kept: a picture in "
        "the text does not rotate.",
    "import.shape.unsupported":
        "A shape is not converted -- {reason} -- and is kept in the source.",
    "import.shape.properties_dropped":
        "A shape is drawn as an outline in ink; not kept: {fields}.",
    "import.chart.unsupported":
        "A chart ({type}) is not converted -- {reason} -- and is kept in the "
        "source.",
    "import.chart.clusters_flattened":
        "A chart's {series} series are shown as one row of bars, each "
        "labelled with its category and series; its legend is not kept.",
    "import.chart.legend_not_kept":
        "A chart's {series} series share one plot; its legend is not kept.",
    "import.chart.automatic_colours":
        "A chart's automatic colours are not kept; its slices are drawn "
        "without them.",
    "import.object.as_preview":
        "An embedded {program} object is shown by its preview ({aspect}); "
        "the object itself is kept in the source, unopened.",
    "import.object.unsupported":
        "An embedded {program} object has no preview Monolith can show; it "
        "is kept in the source, unopened.",
    "import.diagram.as_list":
        "A diagram ({layout}) is placed as a list after the paragraph it is "
        "anchored in; its layout is not kept.",
    "import.text_frame.as_paragraphs":
        "A text box's text is placed after the paragraph it is anchored in; "
        "the box itself is not kept.",
    "import.table.list_as_text":
        "A list in a table cell becomes text in the cell, each item after "
        "its label.",
    "import.table.nested_as_text":
        "A table inside a table cell becomes the text of its cells, in "
        "reading order.",
    "import.table.cell_content_dropped":
        "Content in a table cell ({kind}) is not kept.",
    "import.table.cell_formatting_dropped":
        "Formatting in a table cell ({fields}) is not kept.",
    "import.table.header_as_body":
        "A table's header rows become ordinary rows.",
    "import.table.no_rows": "A table with no rows becomes one empty row.",
    "import.table.ragged_row":
        "A table row has {cells} cells for {columns} columns.",
    "import.table.span_flattened": "Merged table cells are separated.",
    # Word (DOCX) adapter
    "docx.font.substituted":
        "Text in the font {font} ({runs} run(s)) is shown in {chosen}.",
    "docx.run.formatting_dropped":
        "Some character formatting ({fields}) is not kept.",
    "docx.paragraph.formatting_dropped":
        "Some paragraph formatting ({fields}) is not kept.",
    "docx.run.hidden": "Hidden text is kept in the source, not shown.",
    "docx.style.cycle":
        "The style \"{style}\" is based on itself; the loop is broken.",
    "docx.style.duplicate_id":
        "The style id \"{style}\" is defined twice; the first definition is "
        "used.",
    "docx.macros.inert":
        "The document's macros ({parts} part(s)) are kept as inert data and "
        "never run.",
    "docx.external.not_fetched":
        "{count} link(s) to outside the document were not followed.",
    "docx.construct.preserved":
        "{count} Word element(s) of type {construct} are kept in the source, "
        "not converted.",
    "docx.section.negative_margin":
        "A negative {side} page margin is read as its size.",
    "docx.hyperlink.target_missing":
        "A link's address ({id}) is missing; its text is kept.",
    "docx.hyperlink.location_ignored":
        "A link's {fields} is ignored, as the link names an address.",
    "docx.hyperlink.attributes_dropped":
        "A link's {fields} is not kept.",
    "docx.hyperlink.nested":
        "A link inside another link is kept as the outer link's text.",
    "docx.bookmark.duplicate":
        "The bookmark \"{name}\" is defined twice; references use the first.",
    "docx.field.malformed":
        "A field's markup is incomplete ({detail}); what it shows is kept.",
    "docx.field.nested_instruction":
        "A field's ({type}) code contains another field, kept in braces.",
    "docx.field.reference_unresolved":
        "A field ({type}) refers to a bookmark (\"{bookmark}\") that is "
        "not in the document.",
    "docx.citation.display_switches":
        "A citation's display options ({switches}) are not kept.",
    "docx.citation.no_tag":
        "A citation names no source; it is kept as the text it displayed.",
    "docx.bibliography.unreadable":
        "A data part of the document ({part}) could not be read ({detail}); "
        "a bibliography in it is not imported.",
    "docx.bibliography.untagged":
        "A bibliography source has no tag, so nothing can cite it; it is not "
        "imported.",
    "docx.bibliography.duplicate":
        "A bibliography source repeats the tag \"{key}\" of an earlier one; "
        "only the first is imported.",
    "docx.revisions.view":
        "Tracked changes are shown {view}: {inserted} insertion(s) and "
        "{deleted} deletion(s) (a move counts as both), {formatting} "
        "formatting change(s), {paragraph_marks} paragraph mark change(s) and "
        "{rows} table row change(s).",
    "docx.revision.mark_kept":
        "A paragraph whose mark this view removes is kept as a paragraph of "
        "its own: {reason}.",
    "docx.revision.definitions_current":
        "{count} formatting change(s) recorded in the document's styles or "
        "numbering are shown as they now are.",
    "docx.field.switches_dropped":
        "A field's ({type}) {switches} is not kept.",
    "docx.field.form_data":
        "A form field's ({type}) settings are not kept; its text is.",
    "docx.note.missing":
        "A {note} reference names no {note} ({id}); it is kept in the source.",
    "docx.note.repeated":
        "A {note} ({id}) is referenced again; the repeat is kept in the "
        "source.",
    "docx.note.unreferenced":
        "{count} {note}(s) are never referenced; they are kept in the source.",
    "docx.comment.missing":
        "A comment reference names no comment ({id}); it is kept in the "
        "source.",
    "docx.comment.repeated":
        "A comment ({id}) is referenced again; the repeat is kept in the "
        "source.",
    "docx.comment.unreferenced":
        "{count} comment(s) are never referenced; they are kept in the "
        "source.",
    "docx.comment.range_not_kept":
        "A comment by {author} is attached where it is referenced; the text "
        "it comments on is not marked.",
    "docx.image.anchored":
        "A picture placed on the page (wrap: {wrap}) is placed in the text "
        "where it is anchored.",
    "docx.image.properties_dropped":
        "Some properties of a picture are not kept: {fields}.",
    "docx.image.linked":
        "A picture linked to a file outside the document ({target}) is not "
        "fetched; it is kept in the source.",
    "docx.image.missing":
        "A picture refers to an image the document does not contain; it is "
        "kept in the source.",
    "docx.markup.fallback_used":
        "Content is read from the simpler version saved with it; its richer "
        "version needs features Monolith does not read ({requires}).",
    "docx.object.linked":
        "An object linked from outside the document ({target}) is not "
        "fetched.",
    "docx.object.no_preview":
        "An embedded {program} object has no preview picture in the "
        "document.",
    "docx.object.control":
        "A form or ActiveX control is kept in the source; it is never run.",
    "docx.object.unrecognized":
        "An embedded object of an unknown form is kept in the source.",
    "docx.altchunk.not_converted":
        "Content in another format ({content_type}) is kept in the source, "
        "not converted.",
    "docx.diagram.unreadable":
        "A diagram's content could not be read; it is kept in the source.",
    "docx.diagram.repeated_points":
        "A diagram names {count} of its nodes more than once; each is read "
        "once.",
    "docx.diagram.empty_nodes":
        "{count} empty diagram node(s) -- unfilled prompts -- are left out.",
    "docx.shape.not_converted":
        "A shape is not converted -- {reason} -- and is kept in the source.",
    "docx.chart.no_cache":
        "A chart's data is only in its embedded workbook, which is not read; "
        "the chart is kept in the source.",
    "docx.chart.unreadable":
        "A chart could not be read; it is kept in the source.",
    "docx.chart.properties_dropped":
        "Some parts of a chart are not kept: {fields}.",
    "docx.drawing.anchored":
        "A drawing placed on the page (wrap: {wrap}) is placed in the text "
        "where it is anchored.",
    "docx.textbox.properties_dropped":
        "Some properties of a text box are not kept: {fields}.",
    "docx.textbox.linked":
        "A text box continues the text of another; that text is read with "
        "the first box.",
    "docx.drawing.not_converted":
        "A drawing ({graphic}) is not converted yet; it is kept in the "
        "source.",
    "docx.table.formatting_dropped":
        "Some table formatting is not kept: {fields}.",
    "docx.table.grid_widened":
        "A table's rows reach past its {declared} declared columns; it has "
        "{columns}.",
    "docx.table.merge_invalid":
        "A cell continues a vertical merge that does not start directly "
        "above it; it is kept as its own cell.",
    "docx.table.merged_content":
        "A cell merged into the one above still holds content; it is kept "
        "in the source, not shown.",
    "docx.table.region_read_through":
        "A {construct} around table rows or cells is not kept; the rows and "
        "cells are.",
    "docx.table.tracked":
        "A table has tracked changes to its cells ({fields}); the cells are "
        "shown as they stand.",
    "docx.table.content_not_read":
        "Something in a table outside its cells ({name}) is kept in the "
        "source, not converted.",
    "docx.region.placeholder":
        "A {construct} shows only its prompt text, which is not imported.",
    "docx.region.data_binding":
        "A {construct} is linked to data; its current text is kept, the link "
        "is not.",
    "docx.region.properties_dropped":
        "Some properties of a {construct} are not kept: {fields}.",
    "docx.numbering.definition_missing":
        "List numbering {num} is not defined, so a paragraph is not "
        "numbered.",
    "docx.numbering.level_missing":
        "Level {level} of list numbering {num} is not defined, so a paragraph "
        "is not numbered.",
    "docx.numbering.style_link_cycle":
        "The numbering style \"{style}\" refers back to itself, so a "
        "paragraph is not numbered.",
    "docx.numbering.style_level_unresolved":
        "No list level is linked to the style \"{style}\"; the first level is "
        "used.",
    "docx.numbering.format_approximated":
        "A list number in the format {formats} is shown in decimal digits.",
    "docx.numbering.picture_bullet": "A picture bullet is shown as a bullet.",
    "docx.numbering.duplicate_id":
        "Two numbering definitions ({kind}) share the id {id}; the first is "
        "used.",
    # Office Open XML package
    "ooxml.relationships.malformed":
        "A part's links ({part}) could not be read: {detail}",
    "ooxml.relationship.target_missing":
        "A link in {part} names a missing part ({detail}).",
    "ooxml.part.no_content_type":
        "The package part {part} has no declared type.",
    "ooxml.core_properties.malformed":
        "The document properties ({part}) could not be read: {detail}",
    # pipeline: why an import stopped
    "import.stage.limit":
        "The file is too large ({resource}: {observed}; the limit is "
        "{allowed}).",
    "import.stage.unreadable": "The file could not be read: {detail}",
    "import.probe.unrecognized":
        "\"{filename}\" is not in a format this build can import.",
    "import.probe.invalid_reply":
        "Recognizing the format produced an invalid result: {detail}",
    "import.probe.not_released":
        "\"{filename}\" is a {adapter} file, a format not offered here. A "
        "format in preview is offered once Media and document import "
        "(preview) is turned on in Preferences.",
    "import.validate.limit":
        "What was read exceeds a limit ({resource}: {observed}; the limit is "
        "{allowed}).",
    "import.validate.invalid_ir":
        "What was read is not a valid document: {detail}",
    "import.validate.identity_mismatch":
        "What was read does not match the file ({fields}).",
    "import.map.limit":
        "Converting it exceeds a limit ({resource}: {observed}; the limit is "
        "{allowed}).",
    "import.map.failed": "Converting it failed: {detail}",
    "import.map.unreconciled":
        "{count} element(s) could not be accounted for.",
    "import.commit.failed": "Adding it to the document failed: {detail}",
    "import.commit.source_changed":
        "The file changed while it was being imported.",
    "import.commit.source_unstorable":
        "The original file could not be kept with the project: {detail}",
    "import.worker.timeout":
        "Reading the file took too long and was stopped.",
    "import.worker.launch_failed":
        "The import reader could not be started: {detail}",
    "import.worker.failed": "The import reader failed ({outcome}): {detail}",
    "import.worker.reply_incomplete":
        "The import reader's reply is incomplete ({key}).",
    # worker: what the confined reader reported
    "import.ocr.unavailable":
        "Text recognition needs the Tesseract OCR engine, which is not "
        "installed here (it was not found on PATH).",
    "import.ocr.limit":
        "A page is too large to draw for text recognition ({resource}: "
        "{observed}, allowed {allowed}).",
    "import.ocr.render_invalid":
        "Page {page} could not be drawn for text recognition.",
    "import.ocr.reply_invalid":
        "The text recognized could not be read: {detail}",
    "import.ocr.no_renderer":
        "Text recognition needs the page drawing helper, which this import "
        "was not given.",
    "import.ocr.plan_invalid":
        "The pages to recognize could not be read: {detail}",
    "import.ocr.bundle_failed":
        "The file and its recognized text could not be prepared for "
        "reading: {detail}",
    "worker.input.limit":
        "The file exceeds a limit ({resource}: {observed}; the limit is "
        "{allowed}).",
    "worker.input.memory":
        "Reading the file needed more than the {allowed}-byte memory limit.",
    "worker.input.io": "The file could not be read: {detail}",
    "worker.input.invalid": "The file is not valid: {detail}",
    "worker.confinement":
        "The import reader tried something it is not allowed to: {detail}",
    "worker.internal": "The import reader failed: {detail}",
    "worker.task.unknown": "The import reader does not know the task {task}.",
    "markdown.profile":
        "Read as {profile}: {grammar}.",
    "markdown.front_matter.read":
        "The front matter's fields ({fields}) are the document's details.",
    "markdown.front_matter.kept":
        "The front matter holds more than the document's details ({others}); "
        "details read from it: {fields}.",
    "markdown.html.kept":
        "HTML {block} is never interpreted by an import.",
    "markdown.thematic_break.kept":
        "A horizontal rule has no counterpart in Monolith.",
    "markdown.code.info_dropped":
        "A code block's info string is \u201c{info}\u201d; only its first "
        "word, the language, is kept.",
    "markdown.list.task":
        "A task list item is shown {checked}.",
    "markdown.code_span.style_dropped":
        "Code in a line is kept as plain text, without its typewriter face.",
    "markdown.image.not_fetched":
        "A picture is not fetched: an import never reads an address "
        "(address: {target}; description: {alt}).",
    "markdown.link.no_target":
        "A link with no address is kept as its text.",
    "markdown.link.title_dropped":
        "A link's title (\u201c{title}\u201d) is not kept; the link is.",
    "markdown.math.empty":
        "An empty {display} formula is left out; it shows nothing.",
    "markdown.footnote.repeated":
        "A second reference to footnote {number} is shown as its number.",
    "markdown.footnote.unused":
        "Footnote [^{label}] is defined but never referenced, so it is not "
        "shown.",
    "markdown.footnote.undefined":
        "A reference to footnote [^{label}], which is never defined, is kept "
        "as its text.",
    "text.encoding.bom":
        "The file names its encoding, {encoding}, by a byte order mark.",
    "text.encoding.assumed":
        "The file is not UTF-8, so it is read as {encoding}; choose another "
        "encoding below if its characters look wrong.",
    "text.encoding.chosen":
        "The file is read as {encoding}, as chosen.",
    "text.encoding.replaced":
        "{count} byte sequence(s) are not valid {encoding} and show as "
        "\ufffd.",
    "text.line_endings.mixed":
        "The file mixes line endings ({crlf} CR LF, {lf} LF, {cr} CR); each "
        "ends a line.",
    "text.nul_characters":
        "The text holds {count} NUL character(s).",
    "text.lines_joined":
        "In {paragraphs} paragraph(s), wrapped lines are joined into one.",
    "odt.revisions.view":
        "Tracked changes are shown {view}: {inserted} insertion(s), "
        "{deleted} deletion(s), {formatting} formatting change(s) and "
        "{undefined} change(s) of a kind the standard does not define (their "
        "content is kept).",
    "odt.revision.formatting_current":
        "{count} formatting change(s) record no earlier formatting, so the "
        "current formatting is shown in this view too.",
    "odt.revision.unknown_change":
        "A change mark names no recorded change ({change}); the text around "
        "it is kept.",
    "odt.revision.undefined_kind":
        "A change of a kind the standard does not define ({change}) is kept "
        "as the text now reads.",
    "odt.revision.unended":
        "A tracked change is marked at one end only ({change}); its text is "
        "kept as it now reads.",
    "odt.revision.duplicate_id":
        "Two tracked changes share the id {change}; only the first is used.",
    "odt.revision.crosses_structure":
        "A tracked change ({change}) joins or splits different structures; "
        "they are kept apart.",
    "odt.style.cycle":
        "A style inherits from itself ({detail}); the inheritance is cut "
        "there.",
    "odt.style.missing_parent":
        "A style inherits from a style that does not exist ({detail}).",
    "odt.style.duplicate":
        "Two styles share a name ({detail}); the first is used.",
    "odt.style.font_face_conflict":
        "The font \"{detail}\" is declared differently in two places; the "
        "first declaration is used.",
    "odt.style.relative_size_without_base":
        "A relative font size has no size to be relative to ({detail}).",
    "odt.style.missing":
        "Text uses a {family} style \"{name}\" that does not exist; the "
        "default formatting is used.",
    "odt.package.convention":
        "The package breaks a packaging convention: {detail}.",
    "odt.macros.inert":
        "The document contains {parts} macro or signature part(s); they are "
        "never run or read.",
    "odt.font.substituted":
        "The font \"{font}\" ({runs} span(s)) is shown in {chosen}.",
    "odt.construct.preserved":
        "{count} {construct} element(s) are not converted; each is kept in "
        "the source.",
    "odt.external.not_fetched":
        "{count} reference(s) to content outside the file are never fetched.",
    "odt.link.external":
        "{count} link(s) point outside the document; their addresses are "
        "kept, never visited.",
    "odt.external.dde":
        "A field shows data linked from another program; it is never "
        "fetched, and keeps the text it last showed.",
    "odt.index.read":
        "{count} table(s) of contents or index(es) are imported as the text "
        "they display; they will not update.",
    "odt.index_mark.not_kept":
        "{count} index mark(s) carry no text and are not kept.",
    "odt.bookmark.duplicate":
        "Two bookmarks are named \"{name}\"; references go to the first.",
    "odt.paragraph.formatting_dropped":
        "Paragraph formatting Monolith does not carry is not kept: {fields}.",
    "odt.span.formatting_dropped":
        "Text formatting Monolith does not carry is not kept: {fields}.",
    "odt.heading.level":
        "A heading of level {level} is shown at level 9, the deepest Monolith "
        "has.",
    "odt.text.hidden": "Hidden text is kept in the source, not shown.",
    "odt.field.placeholder":
        "A placeholder field shows prompt text, which is not content; it is "
        "left empty.",
    "odt.macro.field_inert":
        "A field that runs a macro keeps its text; the macro is never run.",
    "odt.field.hidden_paragraph":
        "A paragraph that the document hides under a condition is shown; the "
        "condition is not evaluated.",
    "odt.ruby.text_dropped":
        "Ruby annotation text is not kept; the text it annotates is.",
    "odt.note.numbering_start":
        "The {note}s' numbering starts or restarts other than at 1 "
        "({start} {restart}); Monolith numbers them from 1.",
    "odt.note.custom_citation":
        "A note is marked \"{label}\" rather than numbered; Monolith numbers "
        "it.",
    "odt.comment.range_not_kept":
        "A comment by {author} applies to a range of text; the comment is "
        "kept, the range is not.",
    "odt.citation.no_identifier":
        "A citation has no identifier, so it cites nothing; it is kept in the "
        "source.",
    "odt.bibliography.conflicting_entry":
        "Two citations of \"{key}\" describe the source differently; the "
        "first is imported.",
    "odt.list.continue_unknown":
        "A list continues a list \"{list}\" that does not exist; it is "
        "numbered from its start.",
    "odt.list.cached_label_differs":
        "A list item's saved number \"{cached}\" differs from the number its "
        "list gives it, \"{computed}\", which is used.",
    "odt.list.image_bullet": "A picture bullet is shown as a bullet.",
    "odt.list.number_format":
        "A list number ({value}) in the format \"{format}\" is shown in "
        "digits.",
    "odt.table.widened":
        "A table row reaches past the table's {columns} column(s); the table "
        "is widened to {width}.",
    "odt.table.formatting_dropped":
        "Table formatting Monolith does not carry is not kept: {fields}.",
    "odt.table.covered_content":
        "A table cell covered by a merged cell holds content; it is kept in "
        "the source.",
    "odt.section.properties_dropped":
        "A section's {fields} is not kept; its text is.",
    "odt.drawing.anchored":
        "A picture or drawing anchored to the {anchor} is placed in the text "
        "where it is anchored.",
    "odt.frame.content_kept":
        "A frame showing {construct} is kept in the source.",
    "odt.image.inline":
        "A picture stored inside the document's text is kept in the source.",
    "odt.image.linked":
        "A picture linked to a file outside the document is never fetched; "
        "it is kept in the source.",
    "odt.image.missing":
        "A picture names a file the document does not contain; it is kept in "
        "the source.",
    "odt.image.properties_dropped":
        "Picture properties Monolith does not carry are not kept: {fields}.",
    "odt.text_frame.box":
        "A text box's {fields} is not kept; its text is.",
    "odt.shape.in_group":
        "A shape inside a group is kept in the source.",
    "odt.shape.coordinate_default":
        "{count} line(s) omit a coordinate the standard requires; it is read "
        "as 0, as LibreOffice writes one.",
    "odt.shape.kept":
        "A shape ({reason}) is kept in the source.",
    "odt.shape.properties_dropped":
        "Shape properties Monolith does not carry are not kept: {fields}.",
    "odt.object.inline":
        "An object stored inside the document's text is kept in the source.",
    "odt.object.missing":
        "An object names content the document does not contain; it is kept "
        "in the source.",
    "odt.object.embedded":
        "An embedded object ({type}) is shown by its preview picture; it is "
        "never opened or run.",
    "odt.equation.no_mathml":
        "A formula object holds no MathML; it is kept in the source.",
    "odt.equation.formatting_dropped":
        "Formula formatting Monolith does not carry is not kept: {fields}.",
    "odt.equation.empty": "An empty formula is not imported.",
    "odt.equation.not_converted":
        "A formula holds {construct}, which cannot be written in LaTeX here; "
        "it is kept in the source.",
    "odt.chart.no_data":
        "A chart has no data of its own; it is kept in the source.",
    "odt.chart.properties_dropped":
        "Chart parts Monolith does not draw are not kept: {fields}.",
    "odt.page.master_unstated":
        "The document names no page style for its first page, and has no "
        "default one; Monolith's page is used.",
    "odt.page.master_missing":
        "A page style \"{master}\" does not exist; Monolith's page is used.",
    "odt.page.next_master":
        "Pages after the first in page style \"{master}\" use another page "
        "style (\"{next}\"); the first one's setup is used.",
    # PDF (import_adapter_pdf) and the pages it gives (the mapper)
    "pdf.pages":
        "The PDF has {pages} page(s); {chosen} are imported as {role}.",
    "pdf.page.size":
        "Page(s) {pages} measure {width_pt} \u00d7 {height_pt} pt.",
    "pdf.page.invalid":
        "Page {page} cannot be placed ({reason}); it is not imported.",
    "pdf.active_content":
        "The PDF contains {feature}: kept in the project's saved copy of the "
        "file, never run, and not part of a placed page.",
    "pdf.annotations.not_placed":
        "{count} annotation(s) on the pages -- links, comments, highlights, "
        "form fields -- are not part of a placed page.",
    # PDF read as text (import_adapter_pdf, pdf_structure, pdf_layout)
    "pdf.text.pages":
        "The PDF has {pages} page(s); the text of {chosen} is read and its "
        "structure reconstructed.",
    "pdf.text.basis": "The text's structure is {basis}.",
    "pdf.text.page_refused":
        "Page {page} cannot be read ({reason}); its text is not imported.",
    "pdf.text.page_problem": "Page {page} is not read in full: {problem}.",
    "pdf.text.no_text":
        "Page {page} has no text to read; a scanned page holds a picture of "
        "its text, which is not read.",
    "pdf.text.active_content":
        "The PDF contains {feature}: kept in the project's saved copy of the "
        "file, and never run.",
    "pdf.text.annotations":
        "The PDF has {count} annotation(s) -- links, comments, highlights, "
        "form fields -- which are not imported; a link the file's structure "
        "declares becomes a link in the text.",
    "pdf.text.structure_unreadable":
        "The structure the file declares cannot be read ({reason}); its text "
        "is reconstructed from where it stands on the pages instead.",
    "pdf.text.structure_type_unknown":
        "{count} element(s) of the file's structure have the type "
        "\"{role}\", which maps to no standard type; each is read as a group "
        "of what it holds.",
    "pdf.text.structure_form_content":
        "{count} part(s) of the file's structure name text drawn within a "
        "reusable drawing (a form) on its page; it is read in its place.",
    "pdf.text.artifacts":
        "On page {page}, {glyphs} glyph(s) the file marks as page furniture "
        "(artifacts) are not read.",
    "pdf.text.furniture":
        "On page {page}, {glyphs} glyph(s) of running heads, running feet or "
        "page numbers are not read.",
    "pdf.text.outside":
        "On page {page}, {glyphs} glyph(s) outside the page's visible area "
        "are not read.",
    "pdf.text.untagged":
        "On page {page}, {glyphs} glyph(s) are outside the structure the "
        "file declares; their text is reconstructed from where it stands, "
        "after the page's structured text.",
    "pdf.text.table_as_paragraphs":
        "A table of {rows} row(s) and {columns} column(s) on page {page} is "
        "read as one paragraph per cell, row by row.",
    "pdf.text.figure_not_converted":
        "A figure on page {page} is not converted; the project's saved copy "
        "of the file keeps it.",
    "pdf.text.unmapped":
        "{unmapped} of the {glyphs} glyph(s) of a paragraph have no knowable "
        "text; each reads as \ufffd.",
    "pdf.text.reordered":
        "A paragraph's characters are put in reading order from their order "
        "on the page by the Unicode bidirectional algorithm.",
    "pdf.text.hyphen_kept":
        "{count} hyphen(s) ending a line before the rest of a word are kept: "
        "whether one belongs to the word cannot be known.",
    "pdf.text.invisible":
        "On page {page}, {glyphs} glyph(s) of invisible text -- such as a "
        "layer an earlier text recognition left over a scanned page -- are "
        "read as text.",
    # PDF read by OCR (import_adapter_pdf, pdf_ocr, ocr_engine)
    "pdf.ocr.engine":
        "Text is recognized from the pages without text of their own by "
        "{engine}, in {languages}.",
    "pdf.ocr.read_from_file":
        "Page(s) {pages} have text of their own, which is read from the file "
        "rather than recognized.",
    "pdf.ocr.page":
        "Page {page}: {glyphs} character(s) recognized at {dpi} dpi, the "
        "engine's mean confidence {confidence} out of 100.",
    "pdf.ocr.resolution_reduced":
        "Page {page} is too large to draw at {wanted} dpi for recognition; "
        "it is recognized at {dpi} dpi.",
    "pdf.ocr.nothing_recognized":
        "No text was recognized on page {page}.",
    "pdf.ocr.layer_replaced":
        "On page {page}, {glyphs} glyph(s) of invisible text (an earlier "
        "recognition's layer) are replaced by the text recognized now.",
    "pdf.ocr.styles_unknown":
        "Text recognition reads characters, not their style: recognized "
        "text is neither bold nor italic, and a subscript reads on its "
        "line.",
    "import.source_page.malformed":
        "A source page names {images} page(s) of its file instead of one; it "
        "is not placed.",
    "import.source_page.unavailable":
        "Page {page} of the file could not be prepared ({reason}); it is not "
        "placed.",
    "import.source_page.with_text":
        "Page {page} of the file cannot stand inside text it did not "
        "interrupt in its source; it is not placed.",
    "import.source_page.no_standard_size":
        "The {pages} page(s) are not all one of Monolith's page sizes, so a "
        "new project keeps its default page size.",
}


# The words a parameter's value stands for, where a diagnostic names a
# construct by its IR token rather than as the user reads it.
_PARAM_WORDS = {
    "encoding": {name: words for name, words in _ENCODING_WORDS.items()
                 if name != "auto"},
    "construct": {
        "content_control": "content control",
        "custom_xml": "custom XML element",
        "smart_tag": "smart tag",
    },
}


# Why a picture is not available, by the reason ingestion gives.
_IMAGE_REASONS = {
    "invalid": "its format is not supported, or it is damaged",
    "limit": "it is beyond an image size limit",
    "too_large": "it is larger than the per-file limit",
    "io": "it could not be read",
    "unextracted": "its data could not be read from the document",
    "no_store": "there is no asset store to keep it in",
    "unavailable": "it is not available",
}
# Why a shape is not converted, by the reason given.
_SHAPE_REASONS = {
    "filled": "Monolith's drawings are outlines, and it is filled",
    "no outline": "it has no outline to draw",
    "rotated ellipse": "a rotated ellipse is not drawn",
    "curved outline": "its outline is curved",
    "in a group": "it is part of a group, whose layout is kept together",
    "geometry": "its geometry could not be computed",
    "no geometry": "it has no geometry",
}
# The kinds of active content a PDF can hold (``pdf_probe.ACTIVE_FEATURES``),
# as the user reads them.
_ACTIVE_FEATURES = {
    "javascript": "scripts",
    "open_action": "an action run when it opens",
    "document_actions": "actions run on document events",
    "page_actions": "actions run when a page opens or closes",
    "annotation_actions": "actions run by annotations",
    "launch_actions": "actions that start programs or open files",
    "links_to_files": "links to other files",
    "web_links": "links to web addresses",
    "form": "a fillable form",
    "xfa_form": "an XML (XFA) form",
    "form_actions": "actions that submit or import form data",
    "embedded_files": "attached files",
    "multimedia": "sound, video or 3D content",
}
# The same, for one code's parameter only, where the parameter's name means
# different things in different codes (``kind``: a break's, a node's).
_CODE_PARAM_WORDS = {
    "import.probe.not_released": {
        "adapter": {
            "docx": "Word", "odt": "OpenDocument", "pdf": "PDF",
            "latex": "LaTeX", "markdown": "Markdown", "text": "plain text",
            "monolith_ir": "Monolith import-IR",
        },
    },
    "import.table.cell_content_dropped": {
        "kind": {
            "raw_block": "preserved source", "raw_inline": "preserved source",
            "figure": "image", "equation": "equation", "footnote": "note",
            "comment": "comment", "citation": "citation", "image": "picture",
            "chart": "chart", "shape": "shape", "diagram": "diagram",
            "embedded_object": "embedded object",
        },
    },
    "import.image.unavailable": {"reason": _IMAGE_REASONS},
    # Why a URL is not set exactly as its source sets it.
    "latex.url.approximated": {
        "reason": {
            "xurl_face": "under the xurl package it is set in a face "
                         "whose letters join into ligatures and kerns, "
                         "which LaTeX sets across the places xurl lets it "
                         "break",
            "non_ascii": "it holds characters beyond ASCII, which url.sty "
                         "sets byte by byte from its source file, as the "
                         "characters of those bytes",
            "ot1_specials": "the document's OT1 encoding has url.sty set "
                            "some of its characters (a tilde, and in a "
                            "face other than the typewriter's < > _ | { } "
                            "and backslash) as other glyphs",
            "escaped_brace": "it writes an unpaired \\{ or \\}, which "
                             "hyperref reads as part of the address, so "
                             "where the address ends may differ",
        },
    },
    "latex.dependency.missing": {
        "kind": {"class": "document class", "package": "package",
                 "bibstyle": "bibliography style"},
    },
    # Why a file under a LaTeX project's root is left out of its package
    # (``latex_project.EXCLUDED_REASONS``; a file of a type LaTeX does not
    # read is never reported).
    "latex.project.file_excluded": {
        "reason": {
            "outside_root": "it leads outside the project folder",
            "linked_directory": "it is a linked folder, which is never "
                                "followed",
            "not_a_file": "it is not an ordinary file",
            "unsafe_name": "its name is not one that can be kept safely",
            "too_deep": "it is nested in too many folders",
            "case_collision": "its name differs from another file's only in "
                              "capital letters",
            "normalization_collision": "its name matches another file's "
                                       "once accents are written one way",
            "unreadable": "it could not be read",
        },
    },
    # The encodings a LaTeX file is read in, by the Python codec that reads
    # it (``latex_reader.INPUTENC_CODECS``' codecs, and Latin-1, the
    # fallback).
    "latex.file.encoding": {
        "encoding": {
            "utf-8": "UTF-8",
            "latin-1": "Latin-1 (ISO 8859-1)",
            "iso8859-15": "Latin-9 (ISO 8859-15)",
            "iso8859-2": "Latin-2 (ISO 8859-2, Central European)",
            "cp1252": "Windows-1252 (Western European)",
            "cp1250": "Windows-1250 (Central European)",
            "mac_roman": "Mac OS Roman",
            "cp850": "DOS code page 850 (Western European)",
            "cp437": "DOS code page 437 (United States)",
            "ascii": "ASCII",
        },
    },
    "import.code_block.approximated": {"language": {"": "none stated"}},
    "import.shape.unsupported": {"reason": _SHAPE_REASONS},
    "docx.shape.not_converted": {"reason": _SHAPE_REASONS},
    "import.chart.unsupported": {
        "type": {
            "bar": "bar", "line": "line", "line_3d": "3-D line",
            "bar_3d": "3-D bar", "pie_3d": "3-D pie", "area": "area",
            "area_3d": "3-D area", "doughnut": "doughnut",
            "pie_of_pie": "pie of pie", "radar": "radar", "bubble": "bubble",
            "stock": "stock", "surface": "surface",
            "surface_3d": "3-D surface", "combination": "combination",
            "pie": "pie", "scatter": "scatter",
        },
        "reason": {
            "category axis": "a line over named categories is not drawn",
            "3-D": "3-D charts are not drawn",
            "chart type": "this kind of chart is not drawn",
            "several chart types": "a chart of several kinds is not drawn",
            "horizontal bars": "horizontal bars are not drawn",
            "stacked bars": "stacked bars are not drawn",
            "no data": "it has no data",
        },
    },
    "import.image.fallback_used": {"reason": _IMAGE_REASONS},
    "import.equation.approximated": {"difference": {
        "display_style": "a fraction or large operator in it is shown at "
                         "display size",
        "nested_fraction": "a fraction inside a fraction is shown at full "
                           "size",
        "fixed_delimiters": "brackets that grow with their content are "
                            "shown at their normal size",
        "wide_accent": "an accent is shown in its wide form",
        "bold_math": "bold is not kept on the line",
        "operator_name_italic": "a function name inside a structure or a "
                                "script is shown in italic",
        "operator_class": "a named function inside a structure or a script "
                          "is spaced as ordinary letters",
        "script_placement": "a script inside a structure is set at a height "
                            "that differs from TeX's",
        "radicand_spacing": "a structure inside a root is set a thin space "
                            "from what comes before it",
        "script_structure": "a structure inside a limit, script or label is "
                            "shown scaled down rather than in script style",
        "accent_skew": "an accent over a Greek letter is centred, where "
                       "TeX shifts it by the letter's slant",
        "delimiter_class": "a bar written as \\lvert or \\rvert is spaced "
                           "as a plain bar",
        "script_on_group": "a script on several symbols is placed after "
                           "the last",
        "text_as_math": "text inside a structure is shown as math",
        "spacing_dropped": "explicit spacing is not kept",
        "display_in_line": "a displayed equation inside a link or region "
                           "stays in the line",
        "line_scripts": "its scripts are set as raised text, beside the "
                        "symbol they follow",
        "structure_spacing": "the spacing beside a structure in it is "
                             "Monolith's own",
        "text_spacing": "the spacing beside text in it is Monolith's own",
    }},
    "docx.revisions.view": {"view": {
        "current": "as the document now reads, every change accepted",
        "original": "as the document read before, every change rejected",
    }},
    "pdf.pages": {"role": {
        "fixed": "fixed pages",
        "background": "backgrounds to write on",
        "reference": "references that are not printed",
    }},
    "pdf.active_content": {"feature": _ACTIVE_FEATURES},
    "pdf.text.active_content": {"feature": _ACTIVE_FEATURES},
    "pdf.text.basis": {"basis": {
        "tagged": "read from the structure the file declares (a tagged "
                  "PDF), so its elements are at best normalized",
        "layout": "reconstructed from where the text stands on the pages, "
                  "so every element is approximated",
        "ocr": "reconstructed from where the text recognized in the page "
               "images stands, so every element is approximated and "
               "carries the recognition's confidence",
    }},
    "odt.revisions.view": {"view": {
        "current": "as the document now reads, every change accepted",
        "original": "as the document read before, every change rejected",
    }},
    "import.list.bullet_equivalent": {"bullet": {
        "box": "open square", "check": "check mark",
    }},
    "markdown.front_matter.kept": {"fields": {"": "none"},
                                   "others": {"": "fields that are not "
                                              "plain values"}},
    "markdown.html.kept": {"block": {True: "(a block)", False: "(in a line)"}},
    "markdown.list.task": {"checked": {
        True: "checked, by a check mark", False: "unchecked, by an open box",
    }},
    "markdown.math.empty": {"display": {True: "displayed", False: "inline"}},
    "docx.revision.mark_kept": {"reason": {
        "section": "its mark ends a section",
        "no_paragraph": "no paragraph follows it",
    }},
    "latex.spacing.dropped": {"reason": {
        "negative": "that draws text together",
        "zero": "of no width",
    }},
    "latex.spacing.as_interword": {"reason": {
        "fill": "that fills the rest of its line",
        "length": "whose width cannot be worked out here",
    }},
}


class _Params(dict):
    """A diagnostic's parameters for ``str.format_map``: a parameter the
    diagnostic does not carry reads as a question mark, never an error."""

    def __missing__(self, key):
        return "?"


def describe(diagnostic):
    """The sentence the user reads for ``diagnostic`` (an ImportDiagnostic).
    An unknown code is shown as the code and its parameters."""
    code_words = _CODE_PARAM_WORDS.get(diagnostic.code, {})
    params = _Params(
        (key, code_words.get(key, {}).get(
            value, _PARAM_WORDS.get(key, {}).get(value, value)))
        for key, value in dict(diagnostic.params).items())
    template = MESSAGES.get(diagnostic.code)
    if template is None:
        detail = ", ".join("%s=%s" % item for item in sorted(params.items()))
        return "%s%s" % (diagnostic.code, (" (%s)" % detail) if detail else "")
    return template.format_map(params)


def describe_technical(diagnostic):
    """The technical line for ``diagnostic`` (an ImportDiagnostic): its stable
    code, every parameter exactly as stored (``name=value``, by name), and
    where in the source it arose -- the detail its plain sentence
    (:func:`describe`) leaves out, shown behind the report's details."""
    parts = [diagnostic.code]
    params = dict(diagnostic.params)
    if params:
        parts.append(", ".join("%s=%s" % (name, params[name])
                               for name in sorted(params)))
    location = diagnostic.location
    if location is not None:
        if location.line is not None:
            parts.append("%s, line %d" % (location.part, location.line))
        else:
            parts.append("%s, %s %d" % (
                location.part,
                "byte" if location.unit == "byte" else "character",
                location.start))
    return " \u00b7 ".join(parts)


def _grouped_messages(diagnostics, render=None):
    """Each distinct sentence once, in first-seen order, with its count --
    each diagnostic read through ``render`` (:func:`describe` by default,
    :func:`describe_technical` for the report's details)."""
    render = describe if render is None else render
    order = []
    counts = {}
    for diagnostic in diagnostics:
        text = render(diagnostic)
        if text not in counts:
            order.append(text)
            counts[text] = 0
        counts[text] += 1
    return ["%s  (\u00d7%d)" % (t, counts[t]) if counts[t] > 1 else t
            for t in order]


def import_dialog_qss():
    """The stylesheet every import dialog shares (the preview, the report,
    the failure message, Imported Sources), from the active theme's colours
    read at call time -- so the high-contrast theme applies, and focus is drawn
    in the accent at the same border width."""
    m = _models
    return (
        "QDialog { background: %s; }"
        "QLabel { color: %s; }"
        "QLabel#ImportHeading { color: %s; font-weight: 600; }"
        "QListWidget { background: %s; color: %s; border: 1px solid %s; }"
        "QListWidget:focus { border: 1px solid %s; }"
        "QRadioButton { color: %s; }"
        "QRadioButton:focus { color: %s; }"
        "QComboBox { background: %s; color: %s; border: 1px solid %s;"
        " padding: 2px 6px; }"
        "QComboBox:focus { border: 1px solid %s; }"
        "QPushButton#ImportBtn { background: %s; color: %s;"
        " padding: 5px 16px; }"
        "QPushButton#ImportBtn:focus { text-decoration: underline; }"
        % (m.STUDIO_BG_CHARCOAL_DEEP, m.STUDIO_TYPE_WHITE, m.STUDIO_ACCENT,
           m.STUDIO_SIDEBAR_BG, m.STUDIO_TYPE_WHITE,
           m.STUDIO_SIDEBAR_BUTTON_BG, m.STUDIO_ACCENT,
           m.STUDIO_TYPE_WHITE, m.STUDIO_ACCENT,
           m.STUDIO_SIDEBAR_BG, m.STUDIO_TYPE_WHITE,
           m.STUDIO_SIDEBAR_BUTTON_BG, m.STUDIO_ACCENT,
           m.STUDIO_SIDEBAR_BUTTON_BG, m.STUDIO_ACCENT))


def _count(number, singular, plural, *, start=False):
    """``number`` with the noun it counts, as the summary words a count:
    "one" for one ("One" to start a sentence), digits for any other."""
    if number == 1:
        return "%s %s" % ("One" if start else "one", singular)
    return "%d %s" % (number, plural)


def _elements(number, one, many):
    """A sentence about ``number`` elements: "One element" with the verb
    phrase ``one``, or "N elements" with ``many``."""
    return "%s %s" % (_count(number, "element", "elements", start=True),
                      one if number == 1 else many)


def plain_summary(report, dependency=()):
    """The plain-language summary that heads an import's report (A11): one
    sentence per kind of outcome that occurred, each counted -- what became
    editable content and how much of it with a small difference, what is kept
    in its original form, not converted, left out by choice or unreadable;
    how many reference numbers come from the compiled document, and how many
    differ from it; and how many components ``dependency`` (diagnostics,
    ``latex_dependencies``) says the project needs that are not installed.
    No code, parameter or source name appears: those are the details'."""
    counts = report.disposition_counts
    converted = (counts["exact"] + counts["normalized"]
                 + counts["approximated"])
    approximated = counts["approximated"]
    sentences = []
    if report.element_count == 0:
        sentences.append("The file holds nothing to import.")
    if converted:
        sentence = _elements(converted, "is converted to editable content",
                             "are converted to editable content")
        if approximated and converted == 1:
            sentence += ", with a small difference"
        elif approximated:
            sentence += "; %s with a small difference" % (
                "one of them" if approximated == 1
                else "%d of them" % approximated)
        sentences.append(sentence + ".")
    for disposition, one, many in (
            ("preserved_raw", "is kept in its original form.",
             "are kept in their original form."),
            ("unsupported", "is not converted; it stays in the project's "
                            "saved copy of the source.",
             "are not converted; they stay in the project's saved copy of "
             "the source."),
            ("omitted_by_user", "is left out by choice.",
             "are left out by choice."),
            ("invalid_source", "could not be read.", "could not be read.")):
        if counts[disposition]:
            sentences.append(_elements(counts[disposition], one, many))
    codes = [diagnostic.code for diagnostic in report.diagnostics]
    from_build = codes.count("latex.number.from_build")
    if from_build:
        sentences.append("%s %s from the compiled document." % (
            _count(from_build, "number", "numbers", start=True),
            "comes" if from_build == 1 else "come"))
    differing = codes.count("latex.number.build_disagreement")
    if differing:
        sentences.append("%s %s from the compiled document; the imported "
                         "%s kept." % (
                             _count(differing, "number", "numbers",
                                    start=True),
                             "differs" if differing == 1 else "differ",
                             "number is" if differing == 1
                             else "numbers are"))
    if dependency:
        sentences.append("The project needs %s that %s not installed." % (
            _count(len(dependency), "component", "components"),
            "is" if len(dependency) == 1 else "are"))
    return sentences


def _add_plain_summary(root, report, dependency=()):
    """Add ``report``'s plain summary (:func:`plain_summary`) to ``root``,
    first, one sentence per line; returns the label."""
    summary = QLabel("\n".join(plain_summary(report, dependency)))
    summary.setWordWrap(True)
    summary.setAccessibleName("Summary")
    root.addWidget(summary)
    return summary


def _add_notes(root, report):
    """Add ``report``'s notes to ``root`` -- each diagnostic as its plain
    sentence (:func:`describe`), the same sentence once with its count --
    and return the list."""
    notes_heading = QLabel("Notes")
    notes_heading.setObjectName("ImportHeading")
    root.addWidget(notes_heading)
    notes = QListWidget()
    notes.setAccessibleName("Import notes")
    notes.setAccessibleDescription(
        "What the import changes or cannot keep, one note per line.")
    notes.addItems(_grouped_messages(report.diagnostics)
                   or ["Nothing to note: every element is kept as it is."])
    notes.setMinimumHeight(120)
    root.addWidget(notes)
    return notes


class _DetailsPanel(QWidget):
    """An import report's technical detail, closed until asked for (A11): a
    "Show details" button that opens and closes it, and in it the source
    line (the adapter that read it, its version and the format it read), the
    seven disposition counts with their meanings (:attr:`count_labels`),
    every note as its technical line (:func:`describe_technical`: code,
    parameters, source location) -- the report's notes and the ``dependency``
    diagnostics -- and, for a reference ``build``, its record
    (:func:`_build_technical_lines`). Keyboard-complete: the button is on the
    Tab chain, Space or Enter on it opens and closes the panel, and its
    name and description say what it holds."""

    def __init__(self, report, *, dependency=(), build=None, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        self.toggle = QPushButton("Show details")
        self.toggle.setObjectName("ImportBtn")
        self.toggle.setCheckable(True)
        self.toggle.setAccessibleName("Technical details")
        self.toggle.setAccessibleDescription(
            "Shows or hides the import's technical detail: the reader and "
            "format, the elements counted by outcome, each note's code, "
            "values and place in the source, and the reference build's "
            "record.")
        row = QHBoxLayout()
        row.addWidget(self.toggle)
        row.addStretch(1)
        layout.addLayout(row)
        self.body = QWidget(self)
        body = QVBoxLayout(self.body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(10)
        source = QLabel("Read by %s (version %d) as %s \u00b7 %d element(s)"
                        % (report.adapter, report.adapter_version,
                           report.detected_format, report.element_count))
        source.setWordWrap(True)
        body.addWidget(source)
        counts = QGridLayout()
        counts.setHorizontalSpacing(12)
        self.count_labels = {}
        for row_index, disposition in enumerate(DISPOSITIONS):
            label, meaning = DISPOSITION_TEXT[disposition]
            number = report.disposition_counts[disposition]
            name = QLabel(label)
            value = QLabel(str(number))
            value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            explanation = QLabel(meaning)
            explanation.setWordWrap(True)
            value.setAccessibleName("%s: %d, %s" % (label, number, meaning))
            counts.addWidget(name, row_index, 0)
            counts.addWidget(value, row_index, 1)
            counts.addWidget(explanation, row_index, 2)
            self.count_labels[disposition] = value
        body.addLayout(counts)
        heading = QLabel("Technical notes")
        heading.setObjectName("ImportHeading")
        body.addWidget(heading)
        self.technical = QListWidget()
        self.technical.setAccessibleName("Technical notes")
        self.technical.setAccessibleDescription(
            "Each note's code, its values, and where in the source it arose, "
            "one note per line.")
        self.technical.addItems(
            _grouped_messages(tuple(report.diagnostics) + tuple(dependency),
                              describe_technical)
            or ["No notes."])
        self.technical.setMinimumHeight(100)
        body.addWidget(self.technical)
        self.build_record = None
        lines = _build_technical_lines(build)
        if lines:
            record_heading = QLabel("Reference build record")
            record_heading.setObjectName("ImportHeading")
            body.addWidget(record_heading)
            self.build_record = QLabel("\n".join(lines))
            self.build_record.setWordWrap(True)
            self.build_record.setAccessibleName("Reference build record")
            body.addWidget(self.build_record)
        layout.addWidget(self.body)
        self.body.setVisible(False)
        self.toggle.toggled.connect(self._shown)

    def _shown(self, shown):
        self.body.setVisible(shown)
        self.toggle.setText("Hide details" if shown else "Show details")
        window = self.window()
        if window is not None and window is not self:
            window.adjustSize()


def _add_report_summary(root, report):
    """Add ``report``'s summary to the layout ``root`` -- its plain summary
    (:func:`plain_summary`), its notes in plain words, and its technical
    detail behind "Show details" (:class:`_DetailsPanel`) -- and return
    ``(count_labels, notes_list)``. The saved report view's summary; the
    preview composes the same parts around its own sections."""
    _add_plain_summary(root, report)
    notes = _add_notes(root, report)
    details = _DetailsPanel(report)
    root.addWidget(details)
    return details.count_labels, notes


def _build_summary_line(build):
    """The one plain sentence a :class:`~monolith_core.latex_build.
    BuildEvidence` reads as, or None when there is nothing to show. Advisory
    throughout: every wording says the editable import is unaffected. The
    engine, its passes and exit codes and the build's own reason are the
    technical record's (:func:`_build_technical_lines`)."""
    from monolith_core.latex_build import (
        STATUS_FAILED, STATUS_SUCCEEDED, STATUS_TIMED_OUT, STATUS_UNAVAILABLE)
    if build is None:
        return None
    if build.status == STATUS_SUCCEEDED:
        pages = _count(build.pdf_pages or 0, "page", "pages")
        if build.corrections:
            return ("A reference copy of the document compiled (%s) after %s "
                    "to that copy. The editable import above is what is "
                    "imported." % (pages, _count(len(build.corrections),
                                                 "correction", "corrections")))
        return ("A reference copy of the document compiled (%s). The "
                "editable import above is what is imported." % pages)
    if build.status == STATUS_TIMED_OUT:
        return ("Compiling a reference copy took too long and was stopped; "
                "the editable import is unaffected.")
    if build.status == STATUS_UNAVAILABLE:
        return ("No reference copy was compiled here; the editable import is "
                "unaffected.")
    if build.status == STATUS_FAILED:
        return ("A reference copy could not be compiled; the editable import "
                "is unaffected.")
    return None


def _build_technical_lines(build):
    """The reference ``build``'s technical record, one line each: its status,
    engine and the engine's version line; every tool it ran with its exit
    code (or "killed"), time and output size; why its passes stopped; its own
    reason for a non-success; the PDF's page count and SHA-256; any read
    outside its folder; and each correction of its ledger as its technical
    line (:func:`describe_technical`) with the file's SHA-256 before and
    after. Empty when there is no build."""
    from monolith_core.latex_build import correction_diagnostics
    if build is None:
        return []
    lines = ["status %s \u00b7 engine %s \u00b7 %s" % (
        build.status, build.engine or "none",
        build.engine_version or "no version line")]
    if build.passes:
        lines.append("passes: " + "; ".join(
            "%s exit %s, %d ms, %d bytes of output"
            % (tool, "killed" if code is None else code, duration, output)
            for tool, code, duration, output in build.passes))
    if build.convergence:
        lines.append("convergence: %s" % build.convergence)
    if build.detail:
        lines.append("reason: %s" % build.detail)
    if build.pdf_sha256 is not None:
        lines.append("PDF: %s page(s), SHA-256 %s" % (
            "?" if build.pdf_pages is None else build.pdf_pages,
            build.pdf_sha256))
    if build.foreign_reads:
        lines.append("reads outside the build folder: %d"
                     % build.foreign_reads)
    for entry, diagnostic in zip(build.corrections,
                                 correction_diagnostics(build.corrections)):
        lines.append("%s \u00b7 SHA-256 %s before, %s after" % (
            describe_technical(diagnostic), entry.before_sha256[:16],
            entry.after_sha256[:16]))
    return lines


def _add_build_section(root, build):
    """Add a "Reference build" line to ``root`` for a
    :class:`~monolith_core.latex_build.BuildEvidence` (``latex_build``, carried
    beside the report, never in it), followed by its correction ledger (A10)
    -- each correction made to the build's copy, one sentence each through
    :func:`describe` (``latex_build.correction_diagnostics``). Nothing is added
    when there is no build to report, so an import with no build shows exactly
    the summary it always did. Returns the label, or None."""
    from monolith_core.latex_build import correction_diagnostics
    line = _build_summary_line(build)
    if line is None:
        return None
    ledger = _grouped_messages(correction_diagnostics(build.corrections))
    if ledger:
        line = "\n".join([line] + ledger)
    heading = QLabel("Reference build")
    heading.setObjectName("ImportHeading")
    root.addWidget(heading)
    label = QLabel(line)
    label.setWordWrap(True)
    label.setAccessibleName("Reference build")
    root.addWidget(label)
    return label


def _add_dependency_section(root, dependency):
    """Add a "Dependencies" section to ``root`` for the diagnostics
    ``dependency`` -- the TeX components this machine does not provide
    (``latex_dependencies``, carried beside the report, never in it) -- each
    rendered through :func:`describe` like any note. Nothing is added when
    ``dependency`` is empty (every component present or shipped, nothing to
    check, or the probe did not run), so an import with no missing component
    shows exactly the summary it always did. Returns the list widget, or None
    when no section was added."""
    if not dependency:
        return None
    heading = QLabel("Dependencies")
    heading.setObjectName("ImportHeading")
    root.addWidget(heading)
    listed = QListWidget()
    listed.setAccessibleName("Missing dependencies")
    listed.setAccessibleDescription(
        "TeX components the project needs that are not installed here; the "
        "imported text is fully editable regardless.")
    listed.addItems(_grouped_messages(dependency))
    listed.setMinimumHeight(70)
    root.addWidget(listed)
    return listed


def _has_revisions(report):
    """Whether ``report`` states that its document has tracked changes."""
    return any(d.code in _REVISION_VIEW_CODES for d in report.diagnostics)


class ImportPreviewDialog(QDialog):
    """The report summary and the choice of how to import: the mode, and --
    for a document with tracked changes read under the ``revisions`` option
    -- the view."""

    def __init__(self, parent, *, filename, report, options=None, mode=None,
                 source_pages=(), page_sizes=None, ocr_languages=None,
                 dependency=(), build=None, attached_source=None,
                 fidelity=None):
        super().__init__(parent)
        self.setWindowTitle("Import Document")
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setModal(True)
        self.setStyleSheet(import_dialog_qss())
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        heading = QLabel("Import \u201c%s\u201d" % filename)
        heading.setObjectName("ImportHeading")
        root.addWidget(heading)
        # The plain summary first (A11), then the notes in plain words; the
        # technical detail waits behind "Show details", below the sections.
        self._summary = _add_plain_summary(root, report, dependency)
        self._notes = _add_notes(root, report)
        self._dependency = _add_dependency_section(root, dependency)
        self._build = _add_build_section(root, build)
        # How complete the editable conversion is (A9 fidelity), when it was
        # measured and there was enough content to judge: one plain line. It
        # describes the import; it never changes what is imported.
        self._fidelity = None
        if fidelity is not None and getattr(fidelity, "assessable", False):
            self._fidelity = QLabel(
                "The editable conversion holds %d%% of this document's "
                "content." % fidelity.percent)
            self._fidelity.setWordWrap(True)
            self._fidelity.setAccessibleName("Editable completeness")
            root.addWidget(self._fidelity)
        # When a second source is preserved alongside this import (A7 "Pages as
        # compiled" keeps the LaTeX project beside its compiled PDF), say so:
        # the attachment is kept with the project, converting nothing.
        self._attached = None
        if attached_source:
            self._attached = QLabel(
                "\u201c%s\u201d will be kept with the project as an attached "
                "source." % attached_source)
            self._attached.setWordWrap(True)
            self._attached.setAccessibleName("Attached source")
            root.addWidget(self._attached)
        self._details = _DetailsPanel(report, dependency=dependency,
                                      build=build)
        root.addWidget(self._details)
        self._count_labels = self._details.count_labels

        mode_heading = QLabel("Import as")
        mode_heading.setObjectName("ImportHeading")
        root.addWidget(mode_heading)
        self._new_project = QRadioButton("A new project (recommended)")
        self._new_project.setAccessibleDescription(
            "The imported document becomes a new, unsaved project.")
        self._insert = QRadioButton("Insert at the text cursor")
        self._insert.setAccessibleDescription(
            "The imported content is inserted into the current document as "
            "one step that Undo removes.")
        self._modes = QButtonGroup(self)
        self._modes.addButton(self._new_project)
        self._modes.addButton(self._insert)
        if mode == MODE_INSERT:
            self._insert.setChecked(True)
        else:
            self._new_project.setChecked(True)
        root.addWidget(self._new_project)
        root.addWidget(self._insert)
        policy = QLabel(
            "When inserting: a citation key already in this document is "
            "renamed so both works are kept; formatting is carried as direct "
            "formatting; labels become anchors. Anything not converted stays "
            "in the project's saved copy of the source file.")
        policy.setWordWrap(True)
        policy.setAccessibleName("Import policy")
        root.addWidget(policy)
        # Where whole pages from the file land: the one placement rule the
        # canvas and the export apply (SourcePage.box_on), on the page size
        # each mode gives them, restated when the mode changes.
        self._source_pages = tuple(source_pages or ())
        self._page_sizes = dict(page_sizes or {})
        self._placement = None
        if self._source_pages and self._page_sizes:
            self._placement = QLabel()
            self._placement.setWordWrap(True)
            self._placement.setAccessibleName("Page placement")
            root.addWidget(self._placement)
            self._modes.buttonToggled.connect(self._sync_placement)
            self._sync_placement()

        self._options = dict(options or {})
        self._current = self._original = None
        if "revisions" in self._options and _has_revisions(report):
            view_heading = QLabel("Tracked changes")
            view_heading.setObjectName("ImportHeading")
            root.addWidget(view_heading)
            self._current = QRadioButton(
                "As the document now reads (every change accepted)")
            self._current.setAccessibleDescription(
                "Insertions are kept and deletions left out.")
            self._original = QRadioButton(
                "As the document read before (every change rejected)")
            self._original.setAccessibleDescription(
                "Deletions are kept and insertions left out.")
            self._views = QButtonGroup(self)
            self._views.addButton(self._current)
            self._views.addButton(self._original)
            if self._options["revisions"] == "original":
                self._original.setChecked(True)
            else:
                self._current.setChecked(True)
            root.addWidget(self._current)
            root.addWidget(self._original)
        self._reading_widgets = {}
        self._unavailable = set()
        self._reading = self._add_reading_choices(root, report)
        self._languages = self._add_language_choices(root, report,
                                                     ocr_languages)
        self._page_sets = self._add_page_set_choices(root, report)
        self._page_set_note = QLabel()
        self._page_set_note.setWordWrap(True)
        self._page_set_note.setAccessibleName("Notes on the choices")
        self._page_set_note.setVisible(bool(self._page_sets))
        root.addWidget(self._page_set_note)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.setObjectName("ImportBtn")
        cancel.clicked.connect(self.reject)
        self._ok = QPushButton("Import")
        self._ok.setObjectName("ImportBtn")
        self._ok.clicked.connect(self.accept)
        buttons.addWidget(cancel)
        buttons.addWidget(self._ok)
        root.addLayout(buttons)
        if self._current is not None:
            self._views.buttonToggled.connect(self._sync_confirm)
        if self._languages is not None:
            self._languages.itemChanged.connect(self._sync_confirm)
        for control in self._reading.values():
            if isinstance(control, QComboBox):
                control.currentIndexChanged.connect(self._sync_reading)
                control.currentIndexChanged.connect(self._sync_confirm)
            else:
                control.buttonToggled.connect(self._sync_reading)
                control.buttonToggled.connect(self._sync_confirm)
        self._sync_reading()
        for field in self._page_sets.values():
            field.textChanged.connect(self._sync_confirm)
        self._sync_confirm()
        wear_themed_titlebar(self, root)
        set_confirm_default(self._ok, cancel, self._details.toggle)
        self._new_project.setFocus()

    def _add_reading_choices(self, root, report):
        """The controls of the reading choices (:data:`_READING_OPTIONS`)
        the file was read under, added to ``root``: an option's control
        offers the values the adapter that read it allows, the one read
        under selected. Returns ``{option: control}`` -- a combo box, or a
        button group whose buttons carry their values."""
        chosen = [entry for entry in _READING_OPTIONS
                  if entry[0] in self._options]
        if not chosen:
            return {}
        try:
            allowed = import_registry.adapter_named(report.adapter).OPTIONS
        except ValueError:
            return {}
        heading = QLabel("Reading the file")
        heading.setObjectName("ImportHeading")
        root.addWidget(heading)
        controls = {}
        for name, label, words, description in chosen:
            values = allowed.get(name, ())
            if self._options[name] not in values:
                continue
            caption = QLabel(label)
            root.addWidget(caption)
            widgets = self._reading_widgets[name] = [caption]
            if len(values) > 2:
                combo = QComboBox()
                combo.setAccessibleName(label)
                combo.setAccessibleDescription(description)
                for value in values:
                    combo.addItem(words.get(value, value), value)
                combo.setCurrentIndex(values.index(self._options[name]))
                caption.setBuddy(combo)
                root.addWidget(combo)
                widgets.append(combo)
                controls[name] = combo
                continue
            group = QButtonGroup(self)
            for value in values:
                button = QRadioButton(words.get(value, value))
                button.setAccessibleDescription(description)
                button.setProperty("option_value", value)
                button.setChecked(value == self._options[name])
                group.addButton(button)
                root.addWidget(button)
                widgets.append(button)
            controls[name] = group
        if not controls:
            heading.hide()
        return controls

    def _add_language_choices(self, root, report, installed):
        """The languages text is recognized in, when the file's adapter
        reads by OCR (its ``ocr_languages`` option): a list of the
        languages the OCR engine has (``installed``; None when it has none,
        or none is installed), each checkable, those read under checked (a
        language read under that is not installed listed after them, as
        not installed); added to ``root``, or None. Without an engine,
        reading by OCR is disabled and the reason shown."""
        if _OCR_LANGUAGES not in self._options:
            return None
        try:
            allowed = import_registry.adapter_named(report.adapter).OPTIONS
        except ValueError:
            return None
        if _OCR_LANGUAGES not in allowed:
            return None
        option, value = _OCR_READING
        if not installed and option in self._reading and \
                self._options.get(option) != value:
            self._unavailable.add(_OCR_READING)
            reason = QLabel(OCR_UNAVAILABLE_TEXT)
            reason.setWordWrap(True)
            reason.setAccessibleName("Text recognition unavailable")
            root.addWidget(reason)
        caption = QLabel("Languages to recognize")
        root.addWidget(caption)
        languages = QListWidget()
        languages.setAccessibleName("Languages to recognize")
        languages.setAccessibleDescription(
            "The languages the page images' text is recognized in, in the "
            "order listed: the arrow keys move, Space checks or unchecks; at "
            "least one is needed.")
        current = self._options[_OCR_LANGUAGES].split("+")
        names = list(installed or ()) + [name for name in current
                                         if name not in (installed or ())]
        for name in names:
            text = name if name in (installed or ()) else \
                "%s (not installed)" % name
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, name)
            item.setData(Qt.AccessibleTextRole, text)
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable |
                          Qt.ItemIsSelectable)
            item.setCheckState(Qt.Checked if name in current
                               else Qt.Unchecked)
            languages.addItem(item)
        caption.setBuddy(languages)
        languages.setMaximumHeight(120)
        root.addWidget(languages)
        self._reading_widgets[_OCR_LANGUAGES] = [caption, languages]
        return languages

    def _language_value(self):
        """The languages checked, in the order listed, joined by ``+``;
        None when none is checked."""
        checked = []
        for row in range(self._languages.count()):
            item = self._languages.item(row)
            if item.checkState() == Qt.Checked:
                checked.append(item.data(Qt.UserRole))
        return "+".join(checked) if checked else None

    def _reading_value(self, name):
        """The value the reading choice ``name``'s control holds."""
        control = self._reading[name]
        if isinstance(control, QComboBox):
            return control.currentData()
        checked = control.checkedButton()
        if checked is None:
            return self._options[name]
        return checked.property("option_value")

    def _reading_applies(self, name):
        """Whether the reading choice ``name`` applies to the reading as
        chosen (:data:`_READING_DEPENDS`)."""
        dependency = _READING_DEPENDS.get(name)
        if dependency is None:
            return True
        other, value = dependency
        if other in self._reading:
            return self._reading_value(other) == value
        return self._options.get(other) == value

    def _sync_reading(self, *_args):
        """Enable each reading choice only while it applies -- a value this
        build cannot read (:attr:`_unavailable`) never."""
        for name, widgets in self._reading_widgets.items():
            applies = self._reading_applies(name)
            for widget in widgets:
                widget.setEnabled(applies)
        for name, value in self._unavailable:
            control = self._reading.get(name)
            if isinstance(control, QComboBox):
                index = control.findData(value)
                if index >= 0:
                    control.model().item(index).setEnabled(False)
            elif control is not None:
                for button in control.buttons():
                    if button.property("option_value") == value:
                        button.setEnabled(False)

    def _add_page_set_choices(self, root, report):
        """The text fields of the page-set choices (:data:`_PAGE_SET_OPTIONS`)
        the file was read under -- options its adapter declares as a
        ``PageSetOption`` -- added to ``root``, each holding the pages read.
        Returns ``{option: field}``."""
        chosen = [entry for entry in _PAGE_SET_OPTIONS
                  if entry[0] in self._options]
        if not chosen:
            return {}
        try:
            allowed = import_registry.adapter_named(report.adapter).OPTIONS
        except ValueError:
            return {}
        self._page_count = _source_page_count(report)
        fields = {}
        for name, label, description in chosen:
            if not isinstance(allowed.get(name), PageSetOption):
                continue
            caption = QLabel(label)
            root.addWidget(caption)
            field = QLineEdit(self._options[name])
            field.setAccessibleName(label)
            field.setAccessibleDescription(description)
            caption.setBuddy(field)
            root.addWidget(field)
            fields[name] = field
        return fields

    def _page_set_value(self, name):
        """The canonical page set the field ``name`` holds, or None with the
        reason shown beneath it when it names no page set, or a page past the
        file's last."""
        spec = PageSetOption()
        try:
            value = spec.normalize(self._page_sets[name].text())
            if self._page_count is not None:
                spec.pages(value, self._page_count)
        except ValueError as ex:
            self._page_set_note.setText("Pages: %s." % ex)
            return None
        return value

    def _sync_placement(self, *_args):
        """State where the file's whole pages land in the chosen mode: how
        many keep their true size and how many are scaled down to fit that
        mode's page (and the smallest scale), by the rule the canvas and the
        export share."""
        mode = self.chosen_mode()
        size = self._page_sizes.get(mode)
        if size is None:
            self._placement.setText("")
            return
        width, height = size
        scales = [page.box_on(width, height)[4] for page in self._source_pages]
        kept = sum(1 for scale in scales if scale >= 1.0)
        fitted = [scale for scale in scales if scale < 1.0]
        where = ("this document's pages" if mode == MODE_INSERT
                 else "the new project's pages")
        text = "On %s (%s \u00d7 %s pt): %d page(s) at their true size" % (
            where, _pt(width), _pt(height), kept)
        if fitted:
            text += ", %d scaled down to fit (the smallest to %.2f%%)" % (
                len(fitted), min(fitted) * 100.0)
        self._placement.setText(text + ".")

    def _sync_confirm(self, *_args):
        """Name the confirm button for what it does: Import, or -- when the
        chosen view is not the one the preview shows -- Re-read; and disable
        it while a page set names no pages it can import."""
        valid = all(self._page_set_value(name) is not None
                    for name in self._page_sets)
        problem = None
        if valid and self._languages is not None and \
                self._reading_applies(_OCR_LANGUAGES) and \
                self._language_value() is None:
            problem = "Languages: choose at least one to recognize."
        if valid:
            self._page_set_note.setText(problem or "")
        self._page_set_note.setVisible(bool(self._page_sets)
                                       or problem is not None)
        valid = valid and problem is None
        self._ok.setEnabled(valid)
        if not valid:
            return
        if self.chosen_options() != self._options:
            self._ok.setText("Re-read")
            self._ok.setAccessibleDescription(
                "Reads the document again as chosen and shows its preview; "
                "nothing is imported yet.")
        else:
            self._ok.setText("Import")
            self._ok.setAccessibleDescription(
                "Imports the document as previewed.")

    def chosen_mode(self):
        return MODE_INSERT if self._insert.isChecked() else MODE_NEW_PROJECT

    def chosen_options(self):
        """The options chosen: those the preview was read under, with the
        view of the tracked changes and the reading choices as chosen -- a
        choice that does not apply keeping the value it was read under."""
        chosen = dict(self._options)
        if self._current is not None:
            chosen["revisions"] = ("original" if self._original.isChecked()
                                   else "current")
        for name in self._reading:
            if self._reading_applies(name):
                chosen[name] = self._reading_value(name)
        for name in self._page_sets:
            value = self._page_set_value(name)
            if value is not None:
                chosen[name] = value
        if self._languages is not None and \
                self._reading_applies(_OCR_LANGUAGES):
            value = self._language_value()
            if value is not None:
                chosen[_OCR_LANGUAGES] = value
        return chosen


def _source_page_count(report):
    """The page count a fixed-layout source's report states (its
    ``pdf.pages`` or ``pdf.text.pages`` diagnostic), or None when it states
    none."""
    for diagnostic in report.diagnostics:
        if diagnostic.code in ("pdf.pages", "pdf.text.pages"):
            pages = dict(diagnostic.params).get("pages")
            if isinstance(pages, int) and not isinstance(pages, bool):
                return pages
    return None


def _pt(value):
    """A length in points to a hundredth, the trailing zeros dropped."""
    return ("%.2f" % value).rstrip("0").rstrip(".")


def preview_import(parent, *, filename, report, options=None, mode=None,
                   source_pages=(), page_sizes=None, ocr_languages=None,
                   dependency=(), build=None, attached_source=None,
                   fidelity=None):
    """Show the preview for ``report`` -- read under ``options``, the
    ``mode`` preselected when given -- and return ``(mode, options)``: the
    chosen mode (:data:`MODE_NEW_PROJECT` or :data:`MODE_INSERT`) and the
    chosen options, which differ from ``options`` when the user asks to
    re-read the document in another view; or None when the user cancels.
    ``source_pages`` are the whole pages the import places, and
    ``page_sizes`` the page size (``(width_pt, height_pt)``) each mode
    places them on, for the placement summary; ``ocr_languages`` the
    languages the OCR engine has installed (None when there is no engine),
    offered when the file can be read by OCR. ``dependency`` are diagnostics
    about components the source needs that are not installed here (a LaTeX
    project's class, packages or bibliography style -- ``latex_dependencies``,
    carried beside the report, never in it); when any, they are shown in their
    own section, and they never affect what is imported. ``build`` is the
    reference-build evidence (``latex_build.BuildEvidence``, also beside the
    report); when present it is shown as one plain line, and it too never
    affects what is imported. ``attached_source`` (optional) is the display
    name of a second source that will be preserved with the project alongside
    this import (A7 "Pages as compiled" keeps the LaTeX project beside its
    compiled PDF); when given it is noted in one line, and it changes nothing
    about what is read. ``fidelity`` (optional, a
    ``monolith_core.import_fidelity`` FidelityResult) states how much of the
    document's body content the editable conversion holds; when it was
    measured and assessable it is shown in one line, and it too never affects
    what is imported."""
    dialog = ImportPreviewDialog(parent, filename=filename, report=report,
                                 options=options, mode=mode,
                                 source_pages=source_pages,
                                 page_sizes=page_sizes,
                                 ocr_languages=ocr_languages,
                                 dependency=dependency, build=build,
                                 attached_source=attached_source,
                                 fidelity=fidelity)
    try:
        if exec_nonmodal_dismissable(dialog) == QDialog.Accepted:
            return dialog.chosen_mode(), dialog.chosen_options()
        return None
    finally:
        dialog.deleteLater()


class ImportReportDialog(QDialog):
    """A saved import's report, read-only (from Imported Sources)."""

    def __init__(self, parent, *, filename, report):
        super().__init__(parent)
        self.setWindowTitle("Import Report")
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setModal(True)
        self.setStyleSheet(import_dialog_qss())
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)
        heading = QLabel("Import report for \u201c%s\u201d" % filename)
        heading.setObjectName("ImportHeading")
        root.addWidget(heading)
        self._count_labels, self._notes = _add_report_summary(root, report)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        close = QPushButton("Close")
        close.setObjectName("ImportBtn")
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        root.addLayout(buttons)
        wear_themed_titlebar(self, root)
        close.setDefault(True)
        self._notes.setFocus()


def show_import_report(parent, *, filename, report):
    """Show the saved ``report`` of the import of ``filename``."""
    dialog = ImportReportDialog(parent, filename=filename, report=report)
    try:
        exec_nonmodal_dismissable(dialog)
    finally:
        dialog.deleteLater()


class ImportFailureDialog(QDialog):
    """Why an import stopped: its stage and its diagnostics."""

    def __init__(self, parent, *, filename, stage, diagnostics):
        super().__init__(parent)
        self.setWindowTitle("Import Document")
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setModal(True)
        self.setStyleSheet(import_dialog_qss())
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)
        heading = QLabel("\u201c%s\u201d could not be imported %s."
                         % (filename, STAGE_TEXT.get(stage, "")))
        heading.setObjectName("ImportHeading")
        heading.setWordWrap(True)
        root.addWidget(heading)
        self._reasons = QListWidget()
        self._reasons.setAccessibleName("Reasons")
        self._reasons.addItems(_grouped_messages(diagnostics)
                               or ["No further detail is available."])
        self._reasons.setMinimumHeight(90)
        root.addWidget(self._reasons)
        note = QLabel("Nothing was changed.")
        root.addWidget(note)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        close = QPushButton("Close")
        close.setObjectName("ImportBtn")
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        root.addLayout(buttons)
        wear_themed_titlebar(self, root)
        close.setDefault(True)
        close.setFocus()


def show_import_failure(parent, *, filename, stage, diagnostics):
    """Show why the import of ``filename`` stopped at ``stage``."""
    dialog = ImportFailureDialog(parent, filename=filename, stage=stage,
                                 diagnostics=diagnostics)
    try:
        exec_nonmodal_dismissable(dialog)
    finally:
        dialog.deleteLater()

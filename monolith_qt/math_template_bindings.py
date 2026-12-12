"""Qt bindings for the Core math operation catalog; dialogs load on demand."""

from monolith_core.math_templates import MATH_TEMPLATES, build_template


def dialog_class(dialog_id):
    from monolith_qt.math_dialogs import math_dialog_for

    return math_dialog_for(dialog_id)


def figure_math_tools():
    def builder(template_id):
        return lambda fields, size_pt: build_template(template_id, fields, size_pt)

    return {
        e.figure_tool: (dialog_class(e.dialog_id), builder(e.id))
        for e in MATH_TEMPLATES.menu_entries()
    }

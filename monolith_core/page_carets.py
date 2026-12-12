"""Pure page-caret identity helpers shared by model and persistence.

This leaf module knows only about sequences and object identity.  It keeps
the remembered-caret encoding used by live page topology and by serialized
page records in one acyclic owner, without either owner depending on the
other's implementation module.
"""


def held_offsets(glyphs, held):
    """Return offsets immediately after the identity-held glyphs.

    ``held`` is a page's remembered-caret glyph sequence.  Results retain
    page order, and a held glyph absent from ``glyphs`` contributes no
    offset.
    """
    offsets = []
    if held:
        wanted = {id(glyph) for glyph in held}
        for index, glyph in enumerate(glyphs):
            key = id(glyph)
            if key in wanted:
                wanted.discard(key)
                offsets.append(index + 1)
                if not wanted:
                    break
    return offsets


__all__ = ("held_offsets",)

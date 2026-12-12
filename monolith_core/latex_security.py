"""Single source of truth for pdfLaTeX process confinement.

This module owns security policy only.  It deliberately does not run a process:
the compiler, validator, fidelity probes, and format builder retain their distinct
execution and result semantics while consuming the same immutable arguments and
environment policy.
"""

import os


PDFLATEX_SECURITY_ARGS = ("-no-shell-escape",)


def hardened_tex_environment(base=None):
    """Return an isolated environment with a paranoid file I/O policy -- in
    Kpathsea's terms and in MiKTeX's -- AND a search path that cannot be
    redirected outside the compile job.

    ``base`` is copied and never mutated.  When omitted, the current process
    environment is copied.  Three settings, because they close three
    independent gaps:

    - Kpathsea's ``p`` policy on ``openin_any``/``openout_any`` rejects a
      FILENAME that is itself absolute or contains a ``..`` parent-directory
      component.  Measured directly: a literal ``\\input`` of an absolute path
      outside the job directory is refused under this policy alone.
    - That policy says nothing about WHERE Kpathsea's own SEARCH looks for a
      bare, unqualified filename.  Measured directly: with ``TEXINPUTS``
      inherited unmodified from the host process, ``\\input{canary.tex}`` --
      no absolute path, no ``..``, nothing the ``p`` policy or the lexical
      scanner in this module has any reason to flag -- was resolved through
      that inherited ``TEXINPUTS`` to a file OUTSIDE the job directory, and
      its content was disclosed into the compiled PDF.  ``TEXINPUTS`` (and
      the sibling ``TEXMF*``/``TEXMFCNF`` variables Kpathsea also consults for
      its own search-path and configuration-file location) must therefore
      never be forwarded from the host process: every one is dropped here, so
      Kpathsea falls back to its own compiled-in defaults -- the installed TeX
      distribution's own trees -- rather than whatever the launching
      environment happens to carry.  Measured directly, too: a same-job-
      directory ``\\input`` still resolves correctly with every one of these
      removed, because Kpathsea always searches the current working directory
      first regardless of ``TEXINPUTS`` -- and the compiler always launches
      pdflatex with ``cwd`` set to the job's own directory -- so nothing a
      self-contained block or a staged figure legitimately needs is lost.
    - MiKTeX reads neither ``openin_any`` nor ``openout_any``: its engines
      ask its own ``[Core]AllowUnsafeInputFiles`` / ``AllowUnsafeOutputFiles``
      whether a file name outside the working directory, or one starting
      with ``.``, may be opened (MiKTeX ``WebAppInputLine::AllowFileName``,
      ``Utils::IsSafeFileName``) -- and the ``miktex.ini`` it ships allows
      every input file. Measured directly, on MiKTeX 25.12: with only the
      Kpathsea policy set, a literal ``\\input`` of an absolute path outside
      the job directory was read. MiKTeX looks a setting up under each of
      the running program's application tags in turn, the last of which is
      always ``miktex``, reading for each the environment variable
      ``MIKTEX_<TAG>_<SECTION>_<VALUE>`` before that tag's registry value
      and configuration file (MiKTeX ``SessionImpl::GetSessionValue``,
      ``PushAppName``) -- so both are set here, under the ``miktex`` tag,
      to ``false``: the read above was then refused, and a same-job-
      directory ``\\input`` still built. On any other distribution the two
      variables name nothing and are read by no one.
    """
    env = dict(os.environ if base is None else base)
    env.update({"openin_any": "p", "openout_any": "p",
                "MIKTEX_MIKTEX_CORE_ALLOWUNSAFEINPUTFILES": "false",
                "MIKTEX_MIKTEX_CORE_ALLOWUNSAFEOUTPUTFILES": "false"})
    for name in list(env):
        if name == "TEXINPUTS" or name.startswith("TEXMF"):
            del env[name]
    return env


class ExternalIOError(ValueError):
    """Raised when raw LaTeX to be compiled uses a file-I/O or code-execution
    control sequence that has no place in a self-contained typesetting block.
    A ``ValueError`` subclass so existing "bad input" handlers catch it, but a
    distinct type so a caller that wants to report the security refusal
    specifically can.
    """


# The control characters this scanner reasons about, referenced by codepoint
# so the module's own source carries no backslash-escaping ambiguity.
_BACKSLASH = chr(92)
_PERCENT = chr(37)
_NEWLINE = chr(10)
_AT = chr(64)
_WHITESPACE = (chr(32), chr(9), chr(13), chr(10))  # space, tab, CR, LF
_WHITESPACE_STR = "".join(_WHITESPACE)
_CARET = chr(94)
# Exactly TeX's own rule (TeXbook, "How TeX reads what you type"): the
# two-hex-digit ^^ form recognizes ONLY lowercase a-f. An uppercase hex
# digit here is not part of that form at all -- confirmed directly against
# real pdfTeX (2026-09-07 verification): ``^^5C`` does NOT resolve to
# ``^^5c`` (0x5c); the uppercase ``C`` fails the two-digit form entirely and
# ^^ falls through to the SINGLE-character form on ``5`` alone (giving
# ``u``), leaving the ``C`` as an untouched literal character.
_LOWER_HEX_DIGITS = frozenset("0123456789abcdef")


def _normalize_caret_notation(source):
    r"""Resolve TeX's own ``^^`` character notation into the literal
    characters it represents, so this module's scanners see exactly what
    pdfTeX's own tokenizer will see -- NOT the un-normalized spelling a
    block's author typed.  P2-M-01 (2026-09-07 audit, Part 2): TeX applies
    this substitution at the LOWEST level of its input processing --
    character by character, as each source line is read -- strictly BEFORE
    catcode-based comment recognition or control-word tokenization ever
    runs.  ``reject_external_io``'s scanners previously ran directly on the
    un-normalized text, so the caret spelling of ``\input`` (``^^5cinput``)
    reached the compiler unrecognized: MiKTeX/pdfTeX resolved ``^^5c`` to a
    literal backslash and executed the real ``\input`` primitive, exactly
    as the audit reproduced.

    Implements both of TeX's two ``^^`` forms, for the default,
    un-reassigned catcode-7 circumflex every Monolith-assembled document
    uses (``passthrough_export.py``'s preamble never issues a ``\catcode``
    change for ``^``); each verified directly against real pdfTeX
    (2026-09-07 verification) rather than assumed from documentation alone:

      * ``^^xy`` -- exactly two LOWERCASE hex digits -- is the character
        with that hex code (``^^5c`` is a literal backslash, confirmed to
        drive a real ``\input`` when compiled).  An uppercase hex digit in
        either position is NOT part of this form (confirmed: ``^^5C`` is
        NOT this form -- see ``_LOWER_HEX_DIGITS``).
      * ``^^c`` -- any other single character whose code is below 128 -- is
        the character reached by flipping bit 6 of its code (``ord(c) ^
        64``): codes 0-63 gain 64, codes 64-127 lose it (confirmed:
        ``x^^2y`` compiles to the three characters ``x``, ``r``, ``y``).

    Scans strictly left to right and never re-examines text it just
    produced, matching TeX's own single left-to-right pass: a newly
    substituted character can never itself start a fresh ``^^`` sequence
    with input that already lay to its right.  A trailing, unmatched
    ``^^`` -- fewer characters available than either form needs -- is left
    exactly as written (confirmed: ``abc^^`` at end of input compiles
    unchanged): TeX itself would need more input to resolve it too.

    Deliberately narrower than the general TeX-catcode problem this
    module's own docstring already scopes out ("an active-character
    trick... remains out of scope"): this resolves the SAME two fixed forms
    every default-catcode TeX engine resolves for the ``^`` character
    specifically, nothing a ``\catcode`` change elsewhere could redirect
    onto some other character.
    """
    if not source:
        return source
    out = []
    i = 0
    n = len(source)
    while i < n:
        if (source[i] == _CARET and i + 1 < n and source[i + 1] == _CARET
                and i + 2 < n):
            rest = source[i + 2:]
            two = rest[:2]
            if len(two) == 2 and two[0] in _LOWER_HEX_DIGITS \
                    and two[1] in _LOWER_HEX_DIGITS:
                out.append(chr(int(two, 16)))
                i += 4
                continue
            one = rest[:1]
            if one and ord(one) < 128:
                out.append(chr(ord(one) ^ 64))
                i += 3
                continue
        out.append(source[i])
        i += 1
    return "".join(out)


# Control WORDS (a backslash followed by letters) that read a file, write a
# file, or execute code.  None has a legitimate use inside a self-contained
# Monolith block: content is authored through the WYSIWYG surface; a raw block
# declares packages and typesets math / formatting, it never touches the
# filesystem or a shell.  Matched as whole control words, so "input" (the
# primitive) is caught while "inputlineno" is not.
_FORBIDDEN_CONTROL_WORDS = frozenset({
    # read / include another file
    "input", "include", "includeonly",
    "InputIfFileExists", "IfFileExists",
    "openin", "read", "readline", "newread",
    "lstinputlisting", "verbatiminput",
    "import", "subimport", "includefrom", "subincludefrom",
    "subfile", "subfileinclude",
    # write a file
    "openout", "newwrite", "write",
    # execute code
    "directlua", "latelua", "ShellEscape", "pdfshellescape",
})




def _strip_tex_comments(source):
    """Return ``source`` with TeX line comments removed, so a commented-out
    control word is never mistaken for a live one.

    A percent starts a comment unless it is escaped by a backslash; everything
    from an unescaped percent to end of line is inert and dropped.  A backslash
    escapes the next character (so an escaped percent is literal text and does
    NOT open a comment).  Only genuine comments are removed, so this can never
    hide live code -- it can only make the scan see less commentary.
    """
    out = []
    for line in source.split(_NEWLINE):
        i = 0
        n = len(line)
        cut = None
        while i < n:
            ch = line[i]
            if ch == _BACKSLASH:
                i += 2          # skip the escaped next character
                continue
            if ch == _PERCENT:
                cut = i
                break
            i += 1
        out.append(line if cut is None else line[:cut])
    return _NEWLINE.join(out)


def _iter_control_words(source):
    """Yield each TeX control WORD (a backslash followed by one or more letters)
    in ``source``, skipping control SYMBOLS (a backslash followed by a single
    non-letter, e.g. a backslash-backslash line break, an escaped percent, an
    escaped dollar).  Skipping the symbol form is what distinguishes the
    ``input`` primitive from the literal text "input" after a backslash-
    backslash line break, so the latter is not misread as file I/O.
    """
    i = 0
    n = len(source)
    while i < n:
        if source[i] == _BACKSLASH:
            j = i + 1
            if j < n and source[j].isalpha():
                k = j
                while k < n and source[k].isalpha():
                    k += 1
                yield source[j:k]
                i = k
            else:
                i = j + 1       # control symbol: consume backslash + one char
        else:
            i += 1


def _iter_at_control_words(source):
    """Yield each backslash-@ control word: a backslash immediately followed by
    a run of letters and @ that STARTS with @ (e.g. ``@input``, ``@@input``).

    These are the LaTeX-INTERNAL command names that ``_iter_control_words``
    skips -- @ is not a letter, so it treats a leading ``\\@`` as a control
    symbol and never sees the name.  A block that runs ``\\makeatletter`` makes
    @ a letter, so ``\\@input`` resolves to the file-read primitive; catching
    the raw ``\\@name`` here closes that path.  The base ``\\input`` primitive is
    still handled by the letter-only scan, so widening the character class here
    (rather than there) cannot turn ``\\input@foo`` -- which TeX reads as
    ``\\input`` plus text -- into a missed word.
    """
    i = 0
    n = len(source)
    while i < n:
        if source[i] == _BACKSLASH and i + 1 < n and source[i + 1] == _AT:
            j = i + 1
            while j < n and (source[j].isalpha() or source[j] == _AT):
                j += 1
            yield source[i + 1:j]
            i = j
        else:
            i += 1


def _iter_csname_literals(source):
    """Yield the LITERAL name built by each ``\\csname <name>\\endcsname`` whose
    body is a plain run of letters/@ (optionally surrounded by whitespace).

    ``\\csname`` constructs a control sequence BY NAME, so
    ``\\csname input\\endcsname`` is the ``\\input`` primitive spelled with no
    literal control word -- invisible to both control-word scans.  Only a
    literal name is matched: ``\\csname \\foo\\endcsname`` or
    ``\\csname #1\\endcsname`` (dynamic construction) yields nothing here --
    those are refused outright by ``_iter_csname_nonliteral`` instead, so
    legitimate csname use that builds a NON-forbidden LITERAL name is the only
    thing left unaffected by this function.
    """
    for _start, _end, body in _iter_csname_bodies(source):
        name = _literal_csname_name(body)
        if name:
            yield name


def _iter_csname_bodies(source):
    """Yield ``(body_start, body_end, body)`` for every ``\\csname ...
    \\endcsname`` pair in ``source``, ``body`` the exact text between them.

    Paired by the first ``\\endcsname`` found after each ``\\csname`` --
    ``\\csname`` does not nest, so this is the correct boundary for
    well-formed input.  A ``\\csname`` with no later ``\\endcsname`` anywhere
    in the source cannot construct a control sequence at all (TeX would never
    finish reading it either) and is left unmatched.
    """
    csname = _BACKSLASH + "csname"
    endcsname = _BACKSLASH + "endcsname"
    i = 0
    while True:
        start = source.find(csname, i)
        if start < 0:
            return
        body_start = start + len(csname)
        end = source.find(endcsname, body_start)
        if end < 0:
            return
        yield body_start, end, source[body_start:end]
        i = end + len(endcsname)


def _literal_csname_name(body):
    """The name ``body`` spells when it is nothing but letters/@ around
    optional leading/trailing whitespace -- else "".  Internal whitespace,
    a backslash, a digit, ``#``, or anything else disqualifies it: those are
    exactly the shapes a macro, ``\\string``, ``\\detokenize``, a parameter,
    or any other expandable construction would leave in the body, so a
    non-empty result here is a genuine literal spelling, never an
    expansion this scanner merely failed to unwind."""
    stripped = body.strip(_WHITESPACE_STR)
    if not stripped:
        return ""
    for ch in stripped:
        if not (ch.isalpha() or ch == _AT):
            return ""
    return stripped


def _iter_csname_nonliteral(source):
    """Yield the raw body of every ``\\csname ... \\endcsname`` pair whose
    body is NOT a plain literal name (see ``_literal_csname_name``) -- i.e.
    every dynamically-constructed control-sequence name, spelled by a macro,
    ``\\string``, ``\\detokenize``, a parameter, catcode tricks, or any other
    expansion.  A self-contained Monolith block never has a legitimate reason
    to build a control-sequence name this way -- content is authored through
    the WYSIWYG surface, and a raw block declares packages and typesets math
    or formatting, never programmatically assembles a command name -- so
    every one found here is refused outright regardless of what name it would
    resolve to, rather than only the ones this module can prove are
    forbidden.  This is what actually closes the gap the module's own
    docstring used to describe as permanently out of scope: an indirectly
    (rather than literally) spelled ``\\csname\\empty input\\endcsname`` no
    longer needs to be recognised as spelling ``input`` specifically to be
    refused."""
    for _start, _end, body in _iter_csname_bodies(source):
        if not _literal_csname_name(body):
            yield body


def _raise_forbidden(where, cs_display):
    raise ExternalIOError(
        "%s uses the forbidden control sequence %s; file I/O and code "
        "execution are not permitted in compiled LaTeX" % (where, cs_display))


def _raise_dynamic_csname(where, body):
    raise ExternalIOError(
        "%s builds a control sequence name dynamically "
        "(\\csname%s\\endcsname); a self-contained LaTeX block may only "
        "name a control sequence literally" % (where, body))


def reject_external_io(source, *, where="LaTeX block"):
    """Reject raw LaTeX that would read a file, write a file, or run code.

    Defense-in-depth ABOVE the Kpathsea ``openin_any`` / ``openout_any`` policy
    and the search-path removal in ``hardened_tex_environment``: it refuses the
    naive disclosure / exfiltration / shell vectors (input, openin, read,
    openout, write, directlua, ShellEscape, ...) before the source ever reaches
    ``pdflatex``, on ANY TeX distribution -- closing the gap where a
    distribution's own policy is permissive.  The source is first run through
    ``_normalize_caret_notation`` -- P2-M-01 (2026-09-07 audit, Part 2):
    resolving TeX's own ``^^`` character notation BEFORE comment-stripping and
    scanning, exactly the order pdfTeX's own tokenizer applies it in, so a
    control word spelled partly or wholly in caret notation (``^^5cinput``,
    confirmed against real pdfTeX to compile to a genuine ``\\input``) is
    scanned as the control word it actually is, not the un-normalized text
    that hid it.  Four scans then run over the normalized, comment-stripped
    source: the plain control words, their LaTeX-internal ``\\@name`` forms
    (reached via ``\\makeatletter``), a literal ``\\csname
    <name>\\endcsname`` construction of one, and -- unconditionally, regardless
    of what name it would resolve to -- any ``\\csname ... \\endcsname`` whose
    body is NOT a plain literal name.  That last scan is what closes the
    dynamic-construction gap: a self-contained Monolith block has no
    legitimate reason to build a control-sequence name by macro expansion,
    ``\\string``, ``\\detokenize``, a parameter, or any other indirection, so
    every one is refused outright rather than only the ones this module can
    prove spell a forbidden word.  It is still NOT a complete sandbox: a
    ``\\catcode`` change redirecting the ``^^`` mechanism onto some other
    character, or a driver ``\\special`` escape, remains out of scope and
    stays bounded by the environment policy and OS-level isolation, which
    this complements rather than replaces.  Comments are ignored (after
    normalization, so a comment character itself smuggled in via ``^^25``
    is caught rather than silently swallowing the scan's view of what
    follows); a block that merely TYPESETS one of these words (e.g. inside
    verbatim) is refused rather than risk missing a live use.
    """
    if not isinstance(source, str) or not source:
        return
    stripped = _strip_tex_comments(_normalize_caret_notation(source))
    for name in _iter_control_words(stripped):
        if name in _FORBIDDEN_CONTROL_WORDS:
            _raise_forbidden(where, _BACKSLASH + name)
    for at_name in _iter_at_control_words(stripped):
        if at_name.lstrip(_AT) in _FORBIDDEN_CONTROL_WORDS:
            _raise_forbidden(where, _BACKSLASH + at_name)
    for cs_name in _iter_csname_literals(stripped):
        if cs_name.lstrip(_AT) in _FORBIDDEN_CONTROL_WORDS:
            _raise_forbidden(
                where,
                _BACKSLASH + "csname " + cs_name + _BACKSLASH + "endcsname")
    for body in _iter_csname_nonliteral(stripped):
        _raise_dynamic_csname(where, body)


__all__ = (
    "PDFLATEX_SECURITY_ARGS", "hardened_tex_environment",
    "ExternalIOError", "reject_external_io",
)

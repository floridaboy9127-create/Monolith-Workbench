"""Autosave + crash recovery (Qt UI layer).

Owns a ``QTimer`` that periodically persists the document so work survives a
crash or an unclean exit. Two behaviours, keyed off whether the document is
bound to a saved project (its path lives inside the Projects folder):

  * **Bound** -- silently re-writes that ``.mono`` atomically and marks the
    document clean (equivalent to a manual Save), and ensures no stale
    recovery file lingers.
  * **Untitled** -- writes a recovery copy to its own
    ``Projects/.recovery/recovery.<pid>-<nonce>.mono`` (pid-plus-session-
    nonce owned since the H-02 2026-09-07 audit -- pid alone since QA-H3
    2026-09-06 -- so two independently running controllers -- two
    Monolith processes sharing one Projects folder, or one process whose
    pid the OS later reassigns to a new Monolith run before an old,
    still-unrestored recovery file is ever offered -- can never remove or
    overwrite each other's recovery file) and leaves the document dirty (a
    safety net, not a real save), but ONLY when the document actually holds
    work (at least one glyph, floating object or imported source page on some
    page, or an imported or attached source the project keeps -- see
    ``_doc_has_content``). A dirty-but-empty canvas -- everything just deleted
    from a project holding no imported source -- writes no recovery file and
    clears any stale one, so an emptied document never triggers a launch
    prompt.

After launch, once New or Open has produced the live painted editor, the window
calls :meth:`offer_recovery`: it scans the shared ``.recovery`` directory for
files left behind by OTHER processes (this process's own pid-named file cannot
exist yet) and, if the most recently modified one carries real content, asks
whether to restore it; restoring loads it in place, re-marks the document dirty
(the work is still unsaved), then scrolls the caret into view and refocuses the
canvas so editing resumes exactly where it left off. A contentless or
unparseable recovery file is discarded without prompting. Once the user
chooses Restore or Don't restore, older records for that same project are moved
out of startup rotation under ``.acknowledged`` names (bytes preserved), so one
project-level decision does not become a sequence of indistinguishable prompts
across later launches.

An untitled document has no project to save into, so its recovery file is the
only place its work persists across a close; the close-time :meth:`flush` writes
it (via the same gated tick) rather than removing it, so untitled work survives
a normal quit and can be restored next launch. The blank-canvas case the user
must never see -- a "restore unsaved work" prompt when there is no work -- is
handled by two gates, NOT by deleting files on exit: the write gate never
creates a recovery file for an empty document (and clears a stale one when the
canvas becomes empty), and the launch guard never offers a file whose payload
has no content. Together they guarantee the prompt appears only when a real,
non-empty recovery file exists.

A periodic tick never holds the GUI thread (the Sub-100 ms Latency Hardening
build sheet, its 7.3): its write -- the bound project, or the recovery copy --
is a session of the window's save coordinator (monolith_qt.save_session): the
document's snapshot taken at once, serialised a slice at a time, written on the
shared writer's thread, and confirmed when the session ends.  The close-time
flush finishes every save under way first and then writes at once
(save_session: FINISHING NOW).  The idle warm-up of the document's saved form
is a slice job of the pagination pump's, of the warming class.

Everything is routed through the command context (repaint/status) and the
document's own public API, so this layer stays decoupled from the canvas
internals. Every operation is guarded so autosave can never crash the app or
interrupt editing.
"""

import datetime
import glob
import hashlib
import os
import uuid

from PySide6.QtCore import Qt, QObject, QThread, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QDialog, QLabel, QPushButton, QHBoxLayout, QVBoxLayout)

from monolith_core import Document, DEFAULT_DOCUMENT_RESOURCE_POLICY
from monolith_core import process_identity
from monolith_core.build_scheduler import SLICE_P4_WARM, SliceJob, SliceKey
from monolith_core.resumable import (
    STEP_DONE, STEP_MORE, STEP_PARKED, Budget, advance)
from monolith_core.doc_store import (
    read_json_bounded_with_retry, write_json_atomic, CoalescingDocWriter,
    BOUND_WRITE_WAIT_TIMEOUT_S)
# Workbench media import: a document holding assets writes its crash-recovery
# file as a project package (bytes preserved), read back at launch by the same
# package machinery -- reused, not re-implemented.
from monolith_core.project_package import (
    looks_like_package, load_package, read_package_document,
    write_package, persisted_manifest)
from monolith_core.import_limits import DEFAULT_IMPORT_LIMITS
from monolith_qt.commands import projects_dir, _is_in_projects_dir
from monolith_qt.bulk_pump import SLICE_TARGET_NS
from monolith_qt.save_session import (
    AUTOSAVE as _AUTOSAVE_KIND, RECOVERY as _RECOVERY_KIND, SaveCoordinator)


DEFAULT_INTERVAL_MS = 30000
# The warm-up of the document's saved form (Document.persistence_warm_steps --
# each page keeps its own): once the document has been quiet this long, the
# serialisation the next save would otherwise do -- every page of a
# just-opened document or a just-pasted stretch -- is done a slice at a time,
# as a slice job of the pagination pump's, of the warming class
# (build_scheduler.SLICE_P4_WARM: after every other kind of work).  The
# warm-up yields to editing (Phase 7 of the infinite-document build sheet): a
# document change pauses a warm-up under way until the document has been
# quiet this long again, and it then goes on from where it stood (a page
# changed after it was warmed is simply warmed again by the next one or by the
# save); a change that comes while none is under way starts the quiet wait
# for the next.  Without a pump (a headless context), its slices run on a
# timer of the controller's own, this gap apart.
PERSIST_WARM_QUIET_MS = 1000
PERSIST_WARM_GAP_MS = 10
RECOVERY_DIRNAME = ".recovery"
RECOVERY_FILENAME_PREFIX = "recovery."
RECOVERY_FILENAME_SUFFIX = ".mono"
RECOVERY_GLOB_PATTERN = (
    RECOVERY_FILENAME_PREFIX + "*" + RECOVERY_FILENAME_SUFFIX)
# M-17 (2026-09-11 audit) fix: appended to a candidate's real name once
# offer_recovery has exclusively claimed it (see _claim_recovery_file).
# Ends in neither ".mono" nor anything RECOVERY_GLOB_PATTERN matches, so a
# claimed file is invisible to every other/future scan of the shared
# directory for as long as the claim holds -- the atomic half of "verify
# owner liveness, atomically claim eligible records" the finding asked for.
RECOVERY_CLAIM_SUFFIX = ".claiming"
# A recovery superseded by an explicit Restore / Don't restore decision is
# retained under this suffix but excluded from future startup scans.  This is
# recoverable retirement rather than deletion of other historical records.
RECOVERY_ACKNOWLEDGED_SUFFIX = ".acknowledged"


def recovery_dir():
    """Absolute path of the shared crash-recovery directory. Does NOT create
    it (uses projects_dir(create=False)); the atomic writer creates it on
    first write."""
    return os.path.join(projects_dir(create=False), RECOVERY_DIRNAME)


def recovery_path(owner_id):
    """Absolute path of THIS controller's own crash-recovery file.

    QA-H3 (2026-09-06 audit): every controller previously shared one fixed
    ``recovery.mono`` name, so a clean, unrelated controller's write-gate
    clear (see ``_tick``) could remove a dirty controller's recovery file,
    and two dirty untitled controllers could overwrite each other's --
    reproduced as two independently constructed ``AutosaveController``
    instances, which in the shipped app corresponds to two separate
    Monolith processes running against the same Projects folder (the app
    itself only ever constructs one window, and therefore one controller,
    per process).

    H-02 (2026-09-07 audit): a bare pid is unique only among CURRENTLY
    LIVE processes, not across time -- and a clean exit deliberately
    leaves an untitled document's recovery file on disk (that persistence
    is what makes "restore on next launch" work), so a pid the OS later
    reuses for a new Monolith process could collide with an old, still-
    unrestored file under the pid-only scheme. ``owner_id`` is therefore
    this process's pid PLUS a per-controller session nonce minted once at
    construction (see ``AutosaveController.__init__``), making the
    write/remove target exclusive to this controller for the life of the
    machine, not merely the life of the process, so no sibling controller
    -- in this process, in another live process, or in a future process
    that inherits a reused pid -- can ever step on it.
    """
    return os.path.join(
        recovery_dir(),
        f"{RECOVERY_FILENAME_PREFIX}{owner_id}{RECOVERY_FILENAME_SUFFIX}")


def _recovery_candidates(exclude_path):
    """Every existing recovery file in the shared directory except
    ``exclude_path`` (this controller's own -- which, being named from this
    process's own pid, cannot yet exist the first time this is called),
    newest-modified first.

    Used by :meth:`offer_recovery` to find the newest file a prior process left
    behind, and after a decision to consolidate older records for the same
    project. Every candidate is still checked for live ownership and claimed
    atomically before it is read or retired."""
    try:
        paths = glob.glob(os.path.join(recovery_dir(), RECOVERY_GLOB_PATTERN))
    except Exception:
        return []
    exclude_abs = os.path.abspath(exclude_path)
    paths = [p for p in paths if os.path.abspath(p) != exclude_abs]
    try:
        paths.sort(key=os.path.getmtime, reverse=True)
    except Exception:
        pass
    return paths


def _iso_now():
    """Timezone-aware UTC timestamp string, matching the Save path's format."""
    try:
        return datetime.datetime.now(datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return ""


def _safe_remove(path):
    """Remove ``path`` if present; never raise."""
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def _recovery_group_key(payload):
    """Stable identity of the project represented by a recovery payload.

    Bound documents group by their normalised original path.  Untitled
    documents share one group because the application has no persisted project
    identity for them; this matches the single generic "unsaved work" decision
    presented by the startup dialog.
    """
    try:
        original = payload.get("original_path")
    except Exception:
        original = None
    if isinstance(original, str) and original.strip():
        try:
            return ("bound", os.path.normcase(os.path.abspath(original)))
        except Exception:
            return ("bound", original.strip())
    return ("untitled", "")


def _read_recovery_document_only(path):
    """Read only the document payload needed to classify a recovery record."""
    if looks_like_package(path):
        return read_package_document(
            path, max_bytes=DEFAULT_DOCUMENT_RESOURCE_POLICY.max_file_bytes)
    return read_json_bounded_with_retry(
        path, max_bytes=DEFAULT_DOCUMENT_RESOURCE_POLICY.max_file_bytes)


def comparison_recoveries(bound_path, owned_path):
    """List recoveries for the bound project, or the current untitled lineage.

    Reads metadata without claiming or modifying a recovery file. Untitled
    copies from other sessions have no identity tying them to this draft.
    """
    candidates = [owned_path] if owned_path else []
    if bound_path:
        expected = _recovery_group_key({"original_path": bound_path})
        for path in _recovery_candidates(owned_path or ""):
            try:
                payload = _read_recovery_document_only(path)
                if (isinstance(payload, dict) and payload.get("recovery")
                        and _recovery_group_key(payload) == expected):
                    candidates.append(path)
            except (OSError, ValueError, RecursionError):
                continue
    results = []
    for path in candidates:
        try:
            results.append((os.path.getmtime(path), path))
        except OSError:
            continue
    return sorted(results, reverse=True)


def _acknowledge_recovery_file(claimed_path, canonical_path):
    """Retire a claimed recovery from prompting while preserving its bytes."""
    target = canonical_path + RECOVERY_ACKNOWLEDGED_SUFFIX
    if os.path.exists(target):
        target = target + "." + uuid.uuid4().hex[:8]
    try:
        os.replace(claimed_path, target)
        return True
    except OSError:
        _release_claim(claimed_path, canonical_path)
        return False


def _quarantine_recovery_file(path, canonical_path=None):
    """Take a confirmed-invalid recovery file out of rotation without
    destroying it outright -- the M-18 (2026-09-11 audit) fix.

    Renames ``path`` with a trailing ``.invalid`` suffix rather than
    deleting it. RECOVERY_GLOB_PATTERN (``recovery.*.mono``) requires a
    name ending in ``.mono``; appending ``.invalid`` means the renamed
    file no longer matches it, so _recovery_candidates never lists or
    offers it again -- while the bytes remain on disk for manual
    inspection or recovery instead of being silently destroyed. No other
    code anywhere reads the recovery directory by any pattern other than
    that one glob, so a quarantined file can never resurface or interfere
    with anything else.

    ``canonical_path`` (M-17, 2026-09-11 audit fix): the ``.invalid``
    suffix is appended to this name instead of ``path`` itself when given.
    Needed once a candidate can be read from its CLAIMED name (``path`` ==
    ``recovery.<owner>.mono.claiming``, see _claim_recovery_file) -- the
    quarantined file should read as ``recovery.<owner>.mono.invalid``, not
    stack a second suffix onto the claim marker. Defaults to ``path`` so
    every other, unclaimed caller keeps its exact original naming.

    Falls back to a plain best-effort remove if the rename itself fails
    (e.g. a concurrent cleanup already won the race), so a file this call
    cannot quarantine is not left permanently nagging every future launch
    either. Returns a typed disposition: "quarantined", "removed", or
    "failed" -- never raises."""
    quarantine_path = (canonical_path if canonical_path is not None
                        else path) + ".invalid"
    try:
        os.replace(path, quarantine_path)
        return "quarantined"
    except OSError:
        pass
    try:
        if os.path.exists(path):
            os.remove(path)
            return "removed"
    except Exception:
        pass
    return "failed"


def _host_identity_token(host):
    """Filesystem-safe identity of one host, without exposing its name."""
    return hashlib.sha256(str(host).encode("utf-8")).hexdigest()[:16]


def _owner_record_from_path(path):
    """Return ``(owner_record, legacy)`` encoded in a recovery filename.

    New names carry PID, operating-system process-start token, host token and
    nonce.  Legacy ``pid-nonce`` names remain readable but conservative: their
    missing start identity means a live reused PID continues to defer them.
    An unparseable or foreign-host name returns ``(None, False)`` and is never
    considered safe to claim.
    """
    name = os.path.basename(path)
    if not (name.startswith(RECOVERY_FILENAME_PREFIX)
            and name.endswith(RECOVERY_FILENAME_SUFFIX)):
        return None, False
    owner_id = name[len(RECOVERY_FILENAME_PREFIX):-len(RECOVERY_FILENAME_SUFFIX)]
    parts = owner_id.split("-")
    if len(parts) == 2:
        pid_part, nonce_part = parts
        if (not pid_part.isdigit() or len(nonce_part) != 8
                or any(char not in "0123456789abcdef" for char in nonce_part)):
            return None, False
        try:
            pid = int(pid_part)
        except ValueError:
            return None, False
        if pid <= 0:
            return None, False
        return {"pid": pid}, True
    if len(parts) != 4:
        return None, False
    pid_part, start_part, host_part, nonce_part = parts
    if (not pid_part.isdigit() or not start_part.isdigit()
            or len(host_part) != 16 or len(nonce_part) != 8
            or any(char not in "0123456789abcdef"
                   for char in host_part + nonce_part)):
        return None, False
    try:
        pid = int(pid_part)
    except ValueError:
        return None, False
    current = process_identity.current_owner()
    if (pid <= 0
            or _host_identity_token(current["host"]) != host_part):
        return None, False
    return {"host": current["host"], "pid": pid,
            "start": None if start_part == "0" else start_part}, False


def _owner_pid_from_path(path):
    """Compatibility helper returning only the parsed positive PID."""
    owner, _legacy = _owner_record_from_path(path)
    return owner.get("pid") if owner is not None else None


def _recovery_owner_is_live(path):
    """Whether a recovery owner is live or cannot safely be disproved.

    Only a definitive ``DEAD`` result permits claiming.  This is the point at
    which PID reuse is distinguished: a live process with the recorded PID but
    a different start token is the audit finding's dead original owner.
    """
    owner, legacy = _owner_record_from_path(path)
    if owner is None:
        return True
    if legacy:
        return _pid_is_alive(owner["pid"])
    return process_identity.owner_state(owner) != process_identity.DEAD


def _pid_is_alive(pid):
    """True iff a process with exactly this pid is currently running --
    the M-17 (2026-09-11 audit) fix's owner-liveness check.

    Windows (the shipped build target): opens the process with the
    minimal PROCESS_QUERY_LIMITED_INFORMATION right via kernel32, the same
    ctypes/WinDLL idiom monolith_core.compiler's _WindowsJob already uses
    for process ownership -- no new dependency (e.g. psutil) introduced.
    A successful open means the pid is live. ERROR_ACCESS_DENIED (5) means
    a live process exists but this call lacks rights to query it (must
    never be read as "gone"); any other failure means no such pid exists.

    POSIX (this sandbox, and any non-Windows dev run, mirroring the
    os.name branch monolith_core.process_jobs._attach_process_tree already
    uses): os.kill(pid, 0) sends no signal, only probes existence --
    ProcessLookupError means dead, PermissionError means alive but owned
    by another user, and any other failure fails safe as alive so a probe
    error can never lead to touching a file whose owner status is
    genuinely unknown.

    Known, accepted boundary: a pid the OS has already reused for an
    unrelated process reads as alive here, deferring that orphaned
    candidate rather than offering it -- never destroying it. The nonce
    half of owner_id (recovery_path's own H-02 fix) exists for exactly
    this pid-reuse case but only disambiguates THIS controller's own
    write target, not another process's liveness from the outside; this
    is a delayed-recovery-offer limitation, not a data-loss one, since
    every path in this module still only ever removes a candidate once it
    is confirmed dead."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = (
            wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if handle:
            kernel32.CloseHandle(handle)
            return True
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    else:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except Exception:
            return True


def _claim_recovery_file(path):
    """Atomically take exclusive ownership of a confirmed-dead-owner
    candidate before it is ever read -- the M-17 (2026-09-11 audit) fix
    for "atomically claim eligible records", closing the race where two
    launches scanning at nearly the same moment could both act on the
    same file.

    Renames ``path`` to a RECOVERY_CLAIM_SUFFIX sibling using the same
    atomic os.replace + break-the-glob-pattern technique
    _quarantine_recovery_file already uses: the renamed file no longer
    matches RECOVERY_GLOB_PATTERN, so no concurrent or future
    _recovery_candidates scan -- by this process or any other -- can see
    or claim it while this claim holds. Returns the new (claimed) path on
    success, or None if the rename failed for any reason (another process
    already claimed or removed this exact file, or a transient sharing
    violation) -- the caller must treat this candidate as unavailable and
    move on to the next one rather than retry or assume ownership it does
    not actually hold."""
    claimed_path = path + RECOVERY_CLAIM_SUFFIX
    try:
        os.replace(path, claimed_path)
        return claimed_path
    except OSError:
        return None


def _release_claim(claimed_path, original_path):
    """Undo a claim from _claim_recovery_file when this launch decides NOT
    to consume the file after all -- the M-17 (2026-09-11 audit) fix's
    other half: a claim must never be a one-way trip to invisibility for a
    file this launch did not actually finish acting on.

    Renames ``claimed_path`` back to ``original_path`` so a later scan
    (this process's next launch, or a sibling process) can see and
    reconsider it again -- exactly preserving M-18's existing "a transient
    failure leaves the file for a later launch to recover" guarantee,
    which claiming-before-reading would otherwise silently break. Used
    when the claimed file turns out to be transiently unreadable, when the
    restore prompt itself could not be shown, or when a confirmed restore
    attempt fails -- never when the content has been read and judged
    (quarantined as invalid, discarded as empty, or successfully adopted),
    since those are final dispositions on purpose. Best-effort and
    guarded; a release that itself fails leaves the file claimed (inert,
    not lost -- its bytes are untouched) rather than raising."""
    try:
        os.replace(claimed_path, original_path)
    except OSError:
        pass


class _RecoveryPackageWrite:
    """A recovery copy written as a project package, as a self-writing
    payload for CoalescingDocWriter: ``write_package`` exactly as the
    recovery has always written one -- no conflict check and no backup, the
    recovery file being this controller's own -- from a document snapshot
    and the narrowed asset manifest taken on the GUI thread (immutable
    descriptors; the bytes streamed from the session's asset repository).
    It reports no revision (``logical_revision`` None): nothing compares
    against a recovery file's."""

    logical_revision = None

    def __init__(self, document_json, manifest, blob_source):
        self._document_json = document_json
        self._manifest = manifest
        self._blob_source = blob_source

    def perform_bound_write(self, path, expected_revision):
        write_package(path, self._document_json, self._manifest,
                      self._blob_source, created_by="Monolith-recovery")


def _doc_has_content(doc):
    """True iff ``doc`` holds real work -- on ANY page at least one glyph, at
    least one floating object, or a page of an imported source (a PDF page
    shown as a whole page, which holds no glyphs of its own); or, in the
    project, at least one imported or attached source, whose original the
    project keeps (an attached file inserts nothing on any page).

    This is the single source of truth for "is there anything worth
    recovering", used both by the periodic write gate and by the launch-time
    restore guard, so the two can never disagree. It is deliberately a
    recovery-policy check living in this controller rather than a document
    invariant: emptiness for recovery purposes means "no glyphs, no floats, no
    source pages AND no imported sources", which is a stricter notion than the
    model's glyph-only ``is_document_empty()``.

    Read entirely through the document's public surface (``doc.page_count`` /
    ``doc.page_at`` -> each page's ``glyphs`` / ``floats`` lists and
    ``source``; ``doc.imports``, the import ledger) and fully guarded: a document missing that surface, or any
    malformed page, is treated as having no content, so a probe can never crash
    autosave or the launch prompt. Returns a plain bool."""
    try:
        count = int(doc.page_count())
    except Exception:
        return False
    if count <= 0:
        return False
    # Page by page (Document.page_at, O(log N)), stopping at the first page
    # holding work -- never building the whole page list, so the check costs
    # what it reads, not the document's length.
    for idx in range(count):
        try:
            page = doc.page_at(idx)
        except Exception:
            return False
        try:
            if len(page.glyphs) > 0:
                return True
        except Exception:
            pass
        try:
            if len(page.floats) > 0:
                return True
        except Exception:
            pass
        try:
            if page.source is not None:
                return True
        except Exception:
            pass
    try:
        return len(doc.imports) > 0
    except Exception:
        return False


def _recovery_icon():
    """The Monolith app icon (the quill-and-inkwell ``monolith_icon.ico``,
    resolved next to this module exactly as the main window resolves it), as a
    QIcon, or ``None`` if the asset is missing. Shown in the restore prompt's
    themed title bar so the recovery window carries the same brand mark as the
    application, on the same dark field as the splash and welcome pages (the
    icon's own background). Fully guarded: a missing or unreadable asset simply
    yields no icon, and the prompt still opens."""
    try:
        path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "monolith_icon.ico")
        if os.path.isfile(path):
            icon = QIcon(path)
            if not icon.isNull():
                return icon
    except Exception:
        pass
    return None


def _place_recovery_prompt(dlg, parent):
    """Centre ``dlg`` horizontally and place its centre at 72% of ``parent``.

    The welcome artwork occupies the visual centre while its project buttons
    sit below it.  Qt's default child-dialog placement centres the recovery
    question over that artwork; this deliberate lower anchor instead covers the
    action area.  The final rectangle is clamped to the screen's available
    geometry, so the same rule remains fully visible on short displays and with
    non-default taskbar placement.  A missing or unusual parent leaves Qt's
    normal placement untouched.
    """
    if parent is None:
        return
    try:
        dlg.adjustSize()
        origin = parent.mapToGlobal(parent.rect().topLeft())
        center_x = origin.x() + parent.width() / 2.0
        center_y = origin.y() + parent.height() * 0.72
        x = int(round(center_x - dlg.width() / 2.0))
        y = int(round(center_y - dlg.height() / 2.0))
        screen = parent.screen() or dlg.screen()
        if screen is not None:
            available = screen.availableGeometry()
            x = max(available.left(),
                    min(x, available.right() - dlg.width() + 1))
            y = max(available.top(),
                    min(y, available.bottom() - dlg.height() + 1))
        dlg.move(x, y)
    except Exception:
        pass


def _prompt_restore(parent, detail):
    """Ask whether to restore recovered work, in a frameless dialog that wears
    the shared themed title bar -- so its top-right close button honours the
    active colour theme exactly like every other converted window, and its title
    bar carries the app icon. Returns True to restore, False to decline.

    This replaces the former ``QMessageBox.question`` (whose native title bar and
    close button no colour theme could recolour). Behaviour is preserved: the
    accent close, Esc, and the "Don't restore" button all decline (``reject``);
    "Restore" is the default button; the dialog is modal to ``parent``. It may
    raise if it cannot be shown at all -- the sole caller keeps its existing
    guard, which releases the recovery-file claim on failure rather than
    stranding it."""
    dlg = QDialog(parent)
    dlg.setWindowTitle("Restore unsaved work")
    # Themed studio styling (background, message text, accent buttons), matching
    # every other converted dialog; degrade gracefully to unstyled if the shared
    # sheet cannot be imported -- the frameless themed title bar still applies.
    try:
        from monolith_qt.format_bar import _bar_qss
        dlg.setStyleSheet(_bar_qss())
    except Exception:
        pass
    lay = QVBoxLayout(dlg)
    from monolith_qt.chrome_kit import wear_themed_titlebar
    wear_themed_titlebar(dlg, lay, icon=_recovery_icon())

    msg = QLabel(f"Monolith found unsaved work{detail}.\n\nRestore it?", dlg)
    msg.setWordWrap(True)
    lay.addWidget(msg)

    btns = QHBoxLayout()
    btns.addStretch(1)
    btn_no = QPushButton("Don't restore", dlg)
    btn_yes = QPushButton("Restore", dlg)
    btn_no.setFocusPolicy(Qt.NoFocus)
    btn_no.clicked.connect(dlg.reject)
    btn_yes.clicked.connect(dlg.accept)
    btn_yes.setDefault(True)
    btn_yes.setAutoDefault(True)
    btns.addWidget(btn_no)
    btns.addWidget(btn_yes)
    lay.addLayout(btns)

    btn_yes.setFocus()
    # Run after exec() maps the top-level dialog, when its decorated size is
    # final.  This prevents the window manager's default centring pass from
    # overwriting the lower welcome-action placement.
    QTimer.singleShot(0, lambda: _place_recovery_prompt(dlg, parent))
    return dlg.exec() == QDialog.Accepted


class AutosaveController(QObject):
    """Periodically persists the document; offers crash recovery on launch.

    Ownership contract with a bound project file: this controller's
    ``_tick`` and SaveDocCommand both write to the same bound ``.mono``
    path, through the one shared CoalescingDocWriter, keyed on
    (persist_generation, path) -- the highest generation for a path is the
    one that ends on disk, whichever caller submitted it (M-07, Q12-N-01) --
    and, for the sessions of the window's save coordinator, one write per
    path at a time (save_session: ONE WRITE PER PATH AT A TIME).  Each save
    marks saved exactly the state its snapshot holds (Document.mark_saved),
    so a write confirmed after the document moved on never marks the newer
    state clean.
    """

    def __init__(self, document, command_ctx,
                 interval_ms=DEFAULT_INTERVAL_MS, parent=None, writer=None):
        super().__init__(parent)
        self._doc = document
        self._ctx = command_ctx
        self._last_error = None
        self._recovery_preserved = False
        # A recovery record the user has accepted is consumed immediately.
        # Keep the restored document dirty (it still has no real project save),
        # but do not manufacture the same recovery record again merely because
        # the window later closes.  This identity is cleared as soon as any
        # persistence-relevant edit changes the restored state.
        self._acknowledged_recovery_state = None
        # M-07 (2026-09-11 audit) fix: shares one CoalescingDocWriter (and
        # its one background worker) with SaveDocCommand -- previously
        # this controller's periodic tick ran Document.to_dict(), JSON
        # encoding, fsync, and os.replace synchronously on the GUI thread
        # (measured: 2.175s total on a 200,000-glyph document in a
        # OneDrive-backed workspace) with no coordination beyond both
        # being guaranteed to run on the GUI thread with no mid-write
        # yield -- see _tick's own docstring for the invariant this
        # replaces, not merely relaxes. writer is owned by, and torn down
        # by, the window (see app.py) -- this instance is only ever a
        # CONSUMER of it. None (no writer supplied -- e.g. a standalone
        # caller) falls back to a private CoalescingDocWriter of this
        # instance's own, preserving the exact same interface regardless
        # of which case this is; see stop() for the matching ownership
        # split on teardown.
        self._writer = writer or CoalescingDocWriter()
        self._owns_writer = writer is None
        # M-07 (2026-09-11 audit) fix: a periodic tick's deferred
        # confirmation (_bound_saved / _recovery_saved, called when its save
        # session ends -- possibly on a coordinator this controller does not
        # own) checks this FIRST, so a confirmation that lands after the
        # controller has been stopped is a clean no-op rather than a
        # touch-after-teardown on a possibly-dead document/status setter --
        # the same discipline StatusReadouts/StatView already apply to
        # their own async result callbacks.
        self._detached = False
        # QA-H3 (2026-09-06 audit): pid-derived, so this instance's own
        # recovery file can never collide with another LIVE controller's.
        # H-02 (2026-09-07 audit): a bare pid is unique only among
        # currently-live processes, not across time -- and this module
        # deliberately leaves an untitled document's recovery file on disk
        # after a clean exit (that persistence is the entire mechanism
        # that makes "restore on next launch" work). If the OS later
        # reuses this same pid for a new Monolith process before that file
        # is ever restored, the new controller's path would collide with
        # the old, not-yet-restored one -- reproducing the exact
        # clobber/delete symptoms QA-H3 already fixed for the
        # concurrent-process case, through pid reuse across time instead.
        # A per-controller session nonce, appended once here and never
        # recomputed, makes this instance's path unique for the life of
        # the machine rather than only the life of the process, so pid
        # reuse can never collide with a still-unrestored recovery file.
        # See fidelity_autosave_recovery_parity.py for the verification
        # (test_pid_reuse_collision_reproduces_on_baseline proves the
        # mechanism this closes; test_real_init_produces_distinct_paths_
        # under_same_pid proves this exact line closes it).
        owner = process_identity.current_owner()
        start = owner.get("start")
        # Windows and Linux expose the audit-grade start identity.  Platforms
        # without one retain conservative PID liveness with a ``0`` sentinel;
        # they never claim an owner merely because its identity is unknown.
        start = str(start) if start is not None and str(start).isdigit() else "0"
        self._owner_id = "%d-%s-%s-%s" % (
            owner["pid"], start, _host_identity_token(owner["host"]),
            uuid.uuid4().hex[:8])
        self._recovery_path = recovery_path(self._owner_id)
        self._comparison_recovery_lineage = None
        self._comparison_autosave = None

        # The saves of the window (monolith_qt.save_session): the command
        # context's coordinator when the window attached one, else a private
        # one of this controller's own over the same writer (and the
        # context's pump, if any) -- torn down by stop(), exactly as a
        # private writer is.
        coordinator = getattr(command_ctx, "save_coordinator", None)
        self._owns_coordinator = coordinator is None
        if coordinator is None:
            coordinator = SaveCoordinator(
                document, self._writer,
                getattr(command_ctx, "bulk_pump", None), parent=self)
        self._coordinator = coordinator
        self._timer = QTimer(self)
        self._timer.setInterval(int(interval_ms))
        self._timer.timeout.connect(self._tick)
        # The idle warm-up of the document's saved form (see
        # PERSIST_WARM_QUIET_MS): this single-shot timer -- restarted by every
        # document event -- ends the quiet wait; the warm-up itself is the
        # generator _warm_steps, run by the slice job _warm_job (or, without
        # a pump, a slice per firing of this timer), and _warm_paused holds
        # it while the document is not quiet.
        self._warm_timer = QTimer(self)
        self._warm_timer.setSingleShot(True)
        self._warm_timer.timeout.connect(self._warm_quiet)
        self._warm_steps = None
        self._warm_job = None
        self._warm_paused = False
        self._subscribed = False
        try:
            self._doc.draft_buffer.subscribe(self._on_document_event)
            self._subscribed = True
        except Exception:
            self._subscribed = False

    def comparison_work(self):
        """Confirmed unsaved work that belongs to this document lineage."""
        lineage = self._doc.persist_lineage()
        recovery = (self._recovery_path
                    if self._comparison_recovery_lineage == lineage else None)
        autosave = self._comparison_autosave
        if autosave is not None:
            path, saved_lineage, stamp = autosave
            try:
                valid = (lineage == saved_lineage and path == self._bound_path()
                         and os.stat(path).st_mtime_ns == stamp)
            except OSError:
                valid = False
            autosave = path if valid else None
        return recovery, autosave

    def _remember_comparison_autosave(self, path, lineage):
        try:
            self._comparison_autosave = path, lineage, os.stat(path).st_mtime_ns
        except OSError:
            self._comparison_autosave = None

    # -- lifecycle -----------------------------------------------------
    def start(self):
        self._timer.start()
        self._schedule_warm()

    def set_interval_ms(self, ms):
        """Retune the autosave cadence on the RUNNING timer. QTimer.setInterval
        applies to an active timer without stopping it, so persistence never
        pauses across a Preferences change. Guarded and floored at 1 s so a bad
        value can never make the timer spin."""
        try:
            self._timer.setInterval(max(1000, int(ms)))
        except Exception:
            pass

    @property
    def last_error(self):
        return self._last_error

    @property
    def recovery_preserved(self):
        return self._recovery_preserved

    def stop(self):
        """Stop the periodic timer and the warm-up and, only if this
        instance privately owns them, shut down the save coordinator and the
        background writer. Also marks this controller detached (M-07,
        2026-09-11 audit fix) so a periodic tick's deferred confirmation --
        a save session of the window's coordinator ending after this call --
        becomes a clean no-op, rather than touching a torn-down document or
        status setter. Called from the window's
        closeEvent AFTER flush() has already resolved the bound path
        synchronously (see flush's own docstring), so no confirmation for
        the bound path should still be outstanding by the time this runs
        in ordinary operation; this guard exists for the rare case
        (a very slow write) where one still is."""
        self._detached = True
        errors = []

        for timer in (self._timer, self._warm_timer):
            try:
                timer.stop()
            except Exception as exc:
                errors.append(exc)
        try:
            self._end_warm()
        except Exception as exc:
            errors.append(exc)
        if self._owns_coordinator:
            try:
                self._coordinator.shutdown()
            except Exception as exc:
                errors.append(exc)
        if self._subscribed:
            try:
                self._doc.draft_buffer.unsubscribe(self._on_document_event)
            except Exception as exc:
                errors.append(exc)
            else:
                self._subscribed = False
        if self._owns_writer:
            try:
                if self._writer.shutdown() is not True:
                    raise RuntimeError(
                        "private autosave writer did not stop during shutdown")
            except Exception as exc:
                errors.append(exc)

        if errors:
            raise ExceptionGroup("autosave shutdown failed", errors)

    def shutdown_complete(self):
        """Whether every resource this controller owns has stopped.

        Shared coordinators and writers are deliberately outside this
        controller's ownership and are verified by the application boundary.
        """
        try:
            timers_stopped = (not self._timer.isActive()
                              and not self._warm_timer.isActive())
        except RuntimeError:
            # A Qt-owned timer whose wrapper has already been destroyed cannot
            # still deliver a callback to this controller.
            timers_stopped = True
        coordinator_stopped = (not self._owns_coordinator
                               or not self._coordinator.sessions())
        writer_stopped = (not self._owns_writer
                          or self._writer.shutdown_complete())
        return (self._detached and timers_stopped and self._warm_job is None
                and not self._subscribed and coordinator_stopped
                and writer_stopped)

    def flush(self):
        """Persist immediately -- called from the window's closeEvent so the
        latest edits are captured even between timer ticks.

        This is a normal persistence pass, identical to a periodic tick: a bound
        document is saved to its project and marked clean; an untitled document
        WRITES its recovery copy (when it has content) so untitled work survives
        the close and can be restored next launch. An untitled document has no
        project to save into, so its recovery file is the only place its work
        persists -- flushing must therefore WRITE it, never remove it.

        The blank-canvas prompt the user reported is handled entirely by the
        write gate in :meth:`_tick` (an empty document writes no recovery file
        and clears any stale one) and by the content guard in
        :meth:`offer_recovery` (a contentless or unparseable file is discarded
        without prompting). Those two are what make an empty canvas never
        prompt; flush's job is only to capture real work, so it delegates to the
        same gated tick and adds nothing that could destroy untitled work.

        M-07 (2026-09-11 audit) fix: calls ``_tick(wait=True)``, not the
        bare periodic ``_tick()`` -- closeEvent must know SYNCHRONOUSLY
        whether the data is safely durable before deciding whether to warn
        the user or refuse the close, so this path blocks (a plain wait,
        never a Qt event-loop pump -- see CoalescingDocWriter's own
        docstring for why) for its own submission's confirmation, unlike
        the periodic tick, which does not wait.

        Every save already under way -- an explicit Save's, a periodic
        tick's -- is finished first (save_session: FINISHING NOW, the close's
        explicit policy): none is dropped by the close, and the write below
        covers whatever the document holds after them.

        Guarded by ``_tick`` itself. A transient Windows sharing violation may
        consume the persistence layer's bounded retry window. Returns True when
        the requested persistence work completed, False when the document
        remains dirty (with a recovery copy attempted for bound documents)."""
        try:
            if not self._coordinator.finish_all():
                self._last_error = TimeoutError(
                    "a save is still pending; close or replacement is deferred")
                return False
        except Exception as exc:
            self._last_error = exc
            return False
        return self._tick(wait=True)

    # -- idle warm-up of the persistence cache -------------------------
    def _on_document_event(self, _event):
        """Any document change: a warm-up under way pauses, and the quiet
        wait begins again -- once it passes, the warm-up goes on from where
        it stood, or a new one starts (see PERSIST_WARM_QUIET_MS)."""
        if self._detached:
            return
        if (self._acknowledged_recovery_state is not None
                and self._persist_identity()
                != self._acknowledged_recovery_state):
            # The user changed the restored state.  It is recoverable work
            # again, so the next tick/close must write a new record.
            self._acknowledged_recovery_state = None
        self._warm_paused = True
        self._warm_timer.start(PERSIST_WARM_QUIET_MS)

    def _persist_identity(self):
        """The current document identity and persistence generation.

        ``persist_generation`` alone is process-local to a document state and
        does not advance when ``replace_state_from`` adopts another document;
        pairing it with ``persist_lineage`` makes an acknowledgement apply only
        to the exact restored state.  ``None`` fails open: if an unusual test
        double lacks either accessor, normal recovery writing remains enabled.
        """
        try:
            return (self._doc.persist_lineage(),
                    self._doc.persist_generation())
        except Exception:
            return None

    def _schedule_warm(self):
        if self._detached:
            return
        self._warm_timer.start(PERSIST_WARM_QUIET_MS)

    def _pump(self):
        """The command context's pagination pump, or None."""
        return getattr(self._ctx, "bulk_pump", None)

    def _warm_quiet(self):
        """The document has been quiet for PERSIST_WARM_QUIET_MS (or, with
        no pump, the gap after a slice passed): the warm-up goes on -- one
        begun against the document as it stands now when none is under way
        -- as the pump's slice job, or, with no pump, a slice now."""
        if self._detached:
            return
        self._warm_paused = False
        if self._warm_steps is None:
            try:
                self._warm_steps = self._doc.persistence_warm_steps()
            except Exception:
                return
        pump = self._pump()
        if pump is None:
            if self._warm_step(Budget(SLICE_TARGET_NS)) == STEP_MORE:
                self._warm_timer.start(PERSIST_WARM_GAP_MS)
            return
        if self._warm_job is not None:
            pump.wake_slice_job(self._warm_job)
            return
        job = SliceJob(SliceKey(id(self), "persist_warm", 0, None, 0),
                       self._warm_step, priority=SLICE_P4_WARM,
                       kind="persist_warm", on_end=self._warm_ended)
        self._warm_job = job
        pump.submit_slice_job(job)

    def _warm_step(self, budget):
        """One slice of the warm-up: nothing while the document is not
        quiet (parked until it is), else the warm-up advanced within
        ``budget``.  Runs on the GUI thread, the document's; a failure only
        ends the warm-up -- the next save does the work."""
        if self._warm_paused:
            return STEP_PARKED
        steps = self._warm_steps
        if steps is None:
            return STEP_DONE
        try:
            done, _value = advance(steps, budget)
        except Exception:
            done = True
        if done:
            self._warm_steps = None
            return STEP_DONE
        return STEP_MORE

    def _warm_ended(self, job, cause, error):
        """The warm-up's job left the pump's queue: finished, or cancelled
        (the document replaced) -- whatever it held of the document is let
        go."""
        if self._warm_job is not job:
            return
        self._warm_job = None
        if cause is not None:
            self._close_warm_steps()

    def _close_warm_steps(self):
        steps, self._warm_steps = self._warm_steps, None
        if steps is not None:
            try:
                steps.close()
            except Exception:
                pass

    def _end_warm(self):
        """Stop the warm-up: its job withdrawn, its generator closed."""
        job, self._warm_job = self._warm_job, None
        pump = self._pump()
        if job is not None and pump is not None:
            try:
                pump.cancel_slice_job(job)
            except Exception:
                pass
        self._close_warm_steps()
        self._warm_paused = False

    # -- periodic persistence -----------------------------------------
    def _tick(self, wait=False):
        # P2-C-01 (2026-09-07 audit, Part 2, conditional observation),
        # updated for M-07 (2026-09-11 audit): AutosaveController and
        # SaveDocCommand both write to the SAME bound project file.
        # Ordering is now guaranteed not by "both happen to run on one
        # thread with no yield" but by CoalescingDocWriter itself, keyed
        # on (persist_generation, path) -- Q12-N-01 (2026-09-12 audit) fix,
        # was edit_generation() -- whichever submission carries the
        # highest generation for this path is the one that ends up on
        # disk, regardless of which of the two callers submitted it or
        # in what order their submissions arrive. That guarantee lives in
        # CoalescingDocWriter now; this check remains because
        # Document.to_dict() -- the snapshot handed to the writer -- must
        # still be taken on the GUI thread (Document is not safe to read
        # from another thread while it might still be mutated), so this
        # method itself still may never run anywhere else. A real
        # RuntimeError, not a bare assert (assert is compiled out
        # entirely under Python's -O flag, which would make this guard
        # invisible in exactly the build where robustness matters most),
        # so a violation is loud and immediate rather than a
        # silently-reintroduced data race.
        if QThread.currentThread() is not self.thread():
            raise RuntimeError(
                "AutosaveController._tick() must run on its own QObject's "
                "GUI thread -- Document.to_dict() is only safe to call "
                "there")
        # Runs on the GUI thread, so the document is not being mutated
        # concurrently and to_dict() observes a consistent snapshot.
        # A bulk paste still pending -- a paste's run still preparing, or a
        # page still provisional -- is not written mid-way: a provisional
        # page is never written to a file.  A periodic tick waits for the
        # next one; the close flush never meets a pending paste (the
        # window's close waits for it).  An edit's ripple still being laid
        # out is no reason to wait (the Continuous Ripple build sheet's
        # 12.1): the canonical document is written, its pages from the
        # ripple's frontier marked still to be laid out.
        if not wait and self._paste_pending():
            return True
        # A periodic tick while this controller's previous save is still
        # under way (a slow disk) waits for the next: that save is written
        # and confirmed first, and the next tick saves what changed since.
        if not wait and self._save_under_way():
            return True
        self._last_error = None
        self._recovery_preserved = False
        bound = None
        try:
            bound = self._bound_path()
            if bound is not None:
                if self._doc.is_dirty():
                    self._save_bound(bound, wait=wait)
                    if wait:
                        # Confirmed synchronously above (an exception was
                        # raised on failure -- see _save_bound) -- clear
                        # recovery now, exactly as before. M-07
                        # (2026-09-11 audit) fix: for a periodic tick
                        # (wait=False), this does NOT run here --
                        # _bound_saved clears it once the write is
                        # actually CONFIRMED durable, never before.
                        _safe_remove(self._recovery_path)
                else:
                    # Clear recovery only after the bound document is durable.
                    # If replacement fails, an earlier safety copy must
                    # survive. QA-H3: this controller's own file only -- never
                    # another controller's. Nothing was submitted this tick
                    # (the document was already clean), so there is nothing
                    # to wait for -- always safe to clear synchronously.
                    _safe_remove(self._recovery_path)
            else:
                # Untitled document: only recoverable work is worth a recovery
                # file. A dirty-but-EMPTY canvas (e.g. everything was just
                # deleted -- a delete still flags the document dirty) is not
                # unsaved work, so it must neither prompt on the next launch nor
                # leave an older recovery file lingering to resurrect cleared
                # content. Write only when the document actually holds work
                # (_doc_has_content); when it is dirty but empty, clear any
                # stale recovery file so nothing lingers.
                has_content = _doc_has_content(self._doc)
                state = self._persist_identity()
                acknowledged = (
                    state is not None
                    and state == self._acknowledged_recovery_state)
                if (self._doc.is_dirty() and has_content
                        and not acknowledged):
                    self._write_recovery(wait=wait)
                elif not has_content or acknowledged:
                    # Empty work is not recoverable.  An acknowledged restore
                    # is likewise not re-queued until the user edits it: Restore
                    # and Don't restore are both final decisions for that exact
                    # recovery state, not prompts recreated on every launch.
                    _safe_remove(self._recovery_path)
            return True
        except Exception as exc:
            # Autosave must never crash the app or falsely mark the document
            # clean. A bound-save failure gets an independent recovery copy so
            # close-time failure cannot silently discard newer edits.
            self._last_error = exc
            if bound is not None:
                try:
                    self._write_recovery_file(original_path=bound)
                    self._recovery_preserved = True
                except Exception:
                    self._recovery_preserved = False
            if self._recovery_preserved:
                self._status("Autosave failed; a recovery copy was preserved")
            else:
                self._status("Autosave failed; document remains unsaved")
            return False

    def _paste_pending(self):
        """Whether the command context reports a bulk paste pending
        (CommandContext.paste_pending); False for a context without one."""
        pending = getattr(self._ctx, "paste_pending", None)
        if not callable(pending):
            return False
        try:
            return bool(pending())
        except Exception:
            return False

    def _save_under_way(self):
        """Whether a save this controller started (an autosave of the
        bound project, a recovery copy) has not ended yet."""
        return any(session.kind in (_AUTOSAVE_KIND, _RECOVERY_KIND)
                   for session in self._coordinator.sessions())

    def _bound_path(self):
        p = getattr(self._ctx, "_last_save_path", None)
        return p if _is_in_projects_dir(p) else None

    def _payload(self, document_json=None):
        """The JSON payload for this document: ``document_json`` (a
        ``to_dict()`` snapshot the caller already took, so the document is
        serialised once) or a fresh ``to_dict()``, stamped with the ``app``
        and ``saved_at`` metadata every Monolith JSON save carries."""
        payload = (document_json if document_json is not None
                   else self._doc.to_dict())
        payload["app"] = "Monolith"
        payload["saved_at"] = _iso_now()
        return payload

    def _recovery_payload(self, original_path=None, document_json=None,
                          manifest=None):
        """What this document's crash-recovery file holds, as a payload the
        background writer (CoalescingDocWriter) writes: a document whose
        content references media assets as a project PACKAGE
        (_RecoveryPackageWrite), so its bytes are preserved across a crash
        exactly as a save preserves them; any other document as the JSON
        recovery.  The choice is ``project_package.persisted_manifest``, the
        same rule every bound save uses, applied to the one snapshot both
        branches write: ``document_json`` (a completed persistence snapshot,
        with ``manifest``, its asset manifest) or, when omitted, a fresh
        ``to_dict()`` with the document's manifest.  The recovery metadata
        (``recovery``, ``saved_at``, and, for a bound-save failure,
        ``original_path``) rides in the document payload;
        ``Document.from_dict`` ignores those keys on restore, so neither the
        package format nor any Core code learns about recovery.  Built on the
        GUI thread (the document's thread); writing it reads nothing live."""
        if document_json is None:
            document_json = self._doc.to_dict()
        if manifest is None:
            manifest = self._doc.asset_manifest
        assets = persisted_manifest(document_json, manifest)
        if len(assets) > 0:
            document_json["recovery"] = True
            document_json["saved_at"] = _iso_now()
            if original_path is not None:
                document_json["original_path"] = os.path.abspath(original_path)
            return _RecoveryPackageWrite(
                document_json, assets, self._ctx.asset_repository.open_blob)
        payload = self._payload(document_json)
        payload["recovery"] = True
        if original_path is not None:
            payload["original_path"] = os.path.abspath(original_path)
        return payload

    def _write_recovery_file(self, original_path=None):
        """Atomically write this document's crash-recovery file to
        ``self._recovery_path`` now, on this thread (the failure paths of a
        bound save, which must know at once whether a copy was preserved):
        the payload _recovery_payload gives, written as the background
        writer would write it."""
        payload = self._recovery_payload(original_path)
        if isinstance(payload, dict):
            write_json_atomic(self._recovery_path, payload)
        else:
            payload.perform_bound_write(self._recovery_path, None)
        self._comparison_recovery_lineage = self._doc.persist_lineage()

    def _save_bound(self, path, wait=False):
        """Submit this document's current state for ``path`` through the
        shared CoalescingDocWriter -- the M-07 (2026-09-11 audit) fix
        replacing a direct, synchronous ``write_json_atomic`` call here.

        ``wait=True`` (flush -- window close): blocks (a plain wait, never
        a Qt event-loop pump) until a write covering this exact
        generation is confirmed, then marks the document clean and
        reports status synchronously -- raises on failure or timeout so
        ``_tick``'s own except-block runs its existing recovery-copy
        fallback, unchanged.

        ``wait=False`` (the periodic tick): starts a session of the save
        coordinator (save_session: THE SAVE) and returns -- the GUI thread
        never serialises the document or waits for the write (the audit's
        own measured 2.175s freeze on a 200,000-glyph document; the latency
        sheet's 0.9 s save during a 500,000-glyph ripple). The state saved
        is marked and the status shown by :meth:`_bound_saved`, once the
        write is actually CONFIRMED durable -- never at submission time,
        since the document must never be marked clean before its data is
        safely on disk.

        Q12-N-01 (2026-09-12 audit) fix: keyed on persist_generation(),
        not edit_generation() -- see that method's own docstring. A
        change to a field that is persisted but deliberately excluded
        from the undo/edit-history pipeline (show_nonprinting_marks) must
        still tell the writer a fresh write is needed; edit_generation()
        alone cannot see that change at all.

        The payload is chosen by ``CommandContext.build_package_write_operation``
        -- the single package-versus-JSON decision SaveDocCommand also uses --
        so a document whose content references media assets is autosaved as a
        project PACKAGE carrying exactly those assets, its bytes streamed from
        the session's asset repository, and a document that references none as
        the existing JSON payload, unchanged. Writing JSON for a document that
        uses assets would replace the bound package with a file that carries no
        image bytes, losing them once the session ends. The document is
        serialised once: the same snapshot feeds the decision and, when it
        returns ``None``, the JSON payload.

        After a confirmed write -- here for the flush, in
        :meth:`_bound_saved` for the periodic tick -- the writer's record
        of what it wrote becomes the process's conflict-check baseline (see
        :meth:`_adopt_written_revision`), so the next explicit Save never
        mistakes this autosave for another process's change."""
        if not wait:
            self._coordinator.start(
                path, kind=_AUTOSAVE_KIND,
                prepare=lambda session, payload: self._bound_payload(
                    payload, session.snapshot.asset_manifest),
                on_done=self._bound_saved)
            return
        generation = self._doc.persist_generation()
        document_json = self._doc.to_dict()
        write_op = self._ctx.build_package_write_operation(document_json)
        payload = (write_op if write_op is not None
                   else self._payload(document_json))
        ok, err = self._writer.wait_for(
            generation, path, payload,
            timeout=BOUND_WRITE_WAIT_TIMEOUT_S)
        if not ok:
            raise err if err is not None else RuntimeError(
                "bound document write failed")
        self._adopt_written_revision(path)
        lineage = self._doc.persist_lineage()
        self._notify_checkpoint(path, lineage, generation)
        self._remember_comparison_autosave(path, lineage)
        try:
            self._doc.mark_clean()
        except Exception:
            pass
        self._status("Autosaved")

    def _bound_payload(self, document_json, manifest):
        """What a periodic tick's session writes to the bound project for
        ``document_json`` (its completed snapshot) -- the one
        package-versus-JSON decision
        (CommandContext.build_package_write_operation, with ``manifest``, the
        snapshot's asset manifest), as the flush makes it."""
        write_op = self._ctx.build_package_write_operation(
            document_json, manifest=manifest)
        return (write_op if write_op is not None
                else self._payload(document_json))

    def _adopt_written_revision(self, path):
        """Record, as the process's conflict-check baseline for its bound
        project (``CommandContext._last_known_revision``, M-16), the revision
        the shared writer reports it last wrote to ``path``.

        Called only after a write to ``path`` is confirmed. The writer's record
        -- not a revision derived from this controller's own payload -- is what
        is actually on disk, even when this submission was coalesced into, or
        superseded by, another write to the same path. Applied only while
        ``path`` is still the document's bound path, so a confirmation that
        lands after the project was saved elsewhere never touches the new
        path's baseline."""
        if path != getattr(self._ctx, "_last_save_path", None):
            return
        self._ctx._last_known_revision = self._writer.written_revision(path)

    def _notify_checkpoint(self, path, lineage, generation):
        if path == getattr(self._ctx, "_last_save_path", None):
            notify = getattr(self._ctx, "notify_project_checkpoint", None)
            if notify is not None:
                notify("saved", path, lineage, generation)

    def _bound_saved(self, session):
        """A periodic tick's save of the bound project ended (M-07,
        2026-09-11 audit fix: mark_clean's successor and the recovery-file
        clear -- both of which must never happen before the write is
        CONFIRMED durable -- happen here, never at submission time).

        A confirmed write moves the conflict-check baseline to what the
        writer wrote (the disk changed whether or not the document has moved
        on since), and marks saved exactly the state the session's snapshot
        holds (Document.mark_saved) -- Q12-C-01 (2026-09-12 audit): a write
        confirmed after the document advanced is real and durable for its
        own state, never for the newer one, and an Undo landing back on the
        state written reads clean because that state is the savepoint now.
        Only when the document's current state is the one written is the
        recovery copy cleared (QA-H3: this controller's own file only) and
        "Autosaved" shown; otherwise the revision saved is named, and the
        next tick writes the rest.  A failed write gets a recovery copy, as
        a failed tick always has.  Nothing of a document replaced since the
        snapshot (Open, New) is touched, and nothing once this controller
        is stopped."""
        if self._detached:
            return
        path = session.path
        if session.ok:
            self._adopt_written_revision(path)
            if session.replaced:
                return
            self._notify_checkpoint(path, session.snapshot.lineage, session.snapshot.generation)
            self._remember_comparison_autosave(path, session.snapshot.lineage)
            try:
                self._doc.mark_saved(session.snapshot)
                current = not self._doc.is_dirty()
            except Exception:
                current = False
            if current:
                _safe_remove(self._recovery_path)
                self._status("Autosaved")
            else:
                self._status(
                    "Autosaved revision %d (later edits not saved yet)"
                    % session.snapshot.generation)
            return
        if session.replaced:
            return
        self._last_error = session.write_error
        try:
            self._write_recovery_file(original_path=path)
            self._recovery_preserved = True
        except Exception:
            self._recovery_preserved = False
        if self._recovery_preserved:
            self._status("Autosave failed; a recovery copy was preserved")
        else:
            self._status("Autosave failed; document remains unsaved")

    def _write_recovery(self, wait=False):
        """Write this untitled document's recovery copy through the shared
        background writer, so the GUI thread never encodes, writes or syncs
        the document file: ``wait=True`` (flush -- window close) blocks (a
        plain wait, never an event-loop pump) until the write is confirmed
        and raises on failure or timeout, so ``_tick``'s own except-block
        reports it; ``wait=False`` (the periodic tick) starts a session of
        the save coordinator (save_session: THE SAVE) and returns, and a
        failure is reported when the session ends (:meth:`_recovery_saved`).
        Deliberately never marks the document clean: this is a safety net
        for untitled work, not a real save, so the document stays flagged
        unsaved."""
        path = self._recovery_path
        if not wait:
            self._coordinator.start(
                path, kind=_RECOVERY_KIND,
                prepare=lambda session, payload: self._recovery_payload(
                    document_json=payload,
                    manifest=session.snapshot.asset_manifest),
                on_done=self._recovery_saved)
            return
        generation = self._doc.persist_generation()
        payload = self._recovery_payload()
        ok, err = self._writer.wait_for(
            generation, path, payload,
            timeout=BOUND_WRITE_WAIT_TIMEOUT_S)
        if not ok:
            raise err if err is not None else RuntimeError(
                "recovery write failed")
        self._comparison_recovery_lineage = self._doc.persist_lineage()

    def _recovery_saved(self, session):
        """A periodic tick's recovery write ended: nothing to do when it
        succeeded (a recovery copy is not a save -- the document stays dirty
        and no status is shown, exactly as a synchronous write showed none);
        on failure, the error is recorded and reported as ``_tick`` reports
        one.  A no-op once this controller is stopped."""
        if self._detached or session.replaced:
            return
        if session.ok:
            self._comparison_recovery_lineage = session.snapshot.lineage
            return
        self._last_error = session.write_error
        self._status("Autosave failed; document remains unsaved")

    # -- crash recovery ------------------------------------------------
    def offer_recovery(self):
        """If a recovery file exists, ask whether to restore it.

        Called once after a project has entered the painted editor.  Returns
        ``True`` only when a candidate was successfully restored; a decline,
        invalid candidate, transient failure, or absence returns ``False``.

        QA-H3 (2026-09-06 audit): recovery files are now owned per-process
        (see recovery_path), so this controller's OWN path is always empty
        at launch -- nothing has been written under this fresh pid yet.
        This scans the shared recovery directory for files left behind by
        OTHER processes.

        M-17 (2026-09-11 audit) fix: walks candidates newest-first exactly
        as before, but a candidate whose owning process is still alive is a
        live, in-use safety net for that other controller's current work --
        not an abandoned crash artifact -- and is never read, claimed,
        prompted for, or removed; the scan simply moves on to the
        next-most-recent one. This is what closes "a second controller
        removed a first controller's still-current recovery file while the
        first document remained dirty": that removal can now only ever
        happen after this loop has confirmed the owner is dead. The first
        confirmed-dead candidate found is atomically claimed (see
        _claim_recovery_file) before anything reads it, so a second launch
        racing this same scan can never also act on it. Any candidate this
        loop skips over (still-live owner, unparseable name, or lost the
        claim race) is left completely untouched. After an explicit decision,
        older confirmed-dead records for the same project are retired from the
        candidate glob while their bytes remain preserved."""
        for path in _recovery_candidates(self._recovery_path):
            if _recovery_owner_is_live(path):
                continue
            claimed_path = _claim_recovery_file(path)
            if claimed_path is None:
                continue
            return bool(self._offer_claimed_recovery_file(path, claimed_path))
        return False

    def _retire_older_recoveries_for_group(self, group_key, cutoff_mtime):
        """Retire older records covered by the decision just made.

        The startup prompt represents one project-level decision.  Without this
        consolidation, a directory containing several records for the same
        project presents one indistinguishable prompt per launch.  Only records
        whose owners are confirmed dead, whose project identity matches, and
        whose modification time is no newer than the decided record are moved
        out of the candidate glob.  Their bytes remain beside the originals
        under ``.acknowledged`` names for manual recovery if ever needed.
        """
        for path in _recovery_candidates(self._recovery_path):
            try:
                if os.path.getmtime(path) > cutoff_mtime:
                    continue
            except OSError:
                continue
            if _recovery_owner_is_live(path):
                continue
            claimed = _claim_recovery_file(path)
            if claimed is None:
                continue
            try:
                payload = _read_recovery_document_only(claimed)
            except Exception:
                _release_claim(claimed, path)
                continue
            if _recovery_group_key(payload) != group_key:
                _release_claim(claimed, path)
                continue
            _acknowledge_recovery_file(claimed, path)

    def _offer_claimed_recovery_file(self, original_path, claimed_path):
        """Read, validate, and (on confirmation) restore a candidate this
        controller has already exclusively claimed -- split out of
        offer_recovery so the scan loop above stays a plain loop.

        ``original_path`` is the pre-claim ``recovery.<owner>.mono`` name
        (needed so a bail-out can hand the file back to future scans via
        _release_claim, and so a genuine quarantine reads under its
        original name rather than stacking a second suffix -- see
        _quarantine_recovery_file's ``canonical_path``). ``claimed_path``
        is the actual, currently-existing file this method reads and,
        depending on outcome, quarantines, discards, restores from, or
        hands back."""
        manifest_assets = ()
        try:
            if looks_like_package(claimed_path):
                # Package recovery (a document that held media assets): read and
                # validate the package and stage its verified blobs into this
                # session's asset repository so restored media is usable, through
                # project_package.load_package -- the one routine every package
                # reader shares -- taking the document dict (whose
                # recovery/saved_at/original_path keys Document.from_dict
                # ignores) plus the descriptors used to populate the rebuilt
                # document's manifest below.
                data, manifest_assets = load_package(
                    claimed_path, self._ctx.asset_repository,
                    resource_policy=DEFAULT_DOCUMENT_RESOURCE_POLICY,
                    import_limits=DEFAULT_IMPORT_LIMITS)
            else:
                data = read_json_bounded_with_retry(
                    claimed_path,
                    max_bytes=DEFAULT_DOCUMENT_RESOURCE_POLICY.max_file_bytes)
        except PermissionError:
            # M-18 (2026-09-11 audit) fix: a transient I/O failure (an
            # antivirus scan, or OneDrive holding a momentary lock while
            # syncing) is NOT evidence the content is invalid -- it is
            # already retried with bounded backoff inside
            # read_json_bounded_with_retry. Still locked once that budget
            # is exhausted means only "try again another time": the claim
            # is released (M-17, 2026-09-11 audit fix) so the file goes
            # back to its original, glob-visible name instead of being
            # stranded invisibly under its claim suffix -- preserving
            # M-18's existing guarantee that a later launch, once the lock
            # has cleared, can still recover it.
            _release_claim(claimed_path, original_path)
            return False
        except Exception:
            # Genuinely unreadable/corrupt (malformed JSON, oversized, a
            # non-finite number, invalid Unicode) -- confirmed invalid
            # content, not a transient failure. Quarantined under its
            # ORIGINAL name (+ ".invalid"), not the claim name, so the
            # final on-disk name matches exactly what M-18 already
            # produces for this case.
            _quarantine_recovery_file(claimed_path, canonical_path=original_path)
            return False
        # Belt-and-suspenders: parse the payload up front and refuse to prompt
        # for a recovery file that carries no actual work. Combined with the
        # _tick() write gate this means the "unsaved work detected" prompt can
        # only ever appear when there is genuinely something to restore -- a
        # contentless (or unparseable) payload is silently discarded instead of
        # nagging on every launch. The parsed document is passed straight to
        # _restore() so the payload is never parsed twice.
        try:
            new_doc = Document.from_dict(data)
            # Populate the rebuilt document's manifest from a package recovery's
            # descriptors -- an empty tuple for a JSON recovery, so a no-op
            # there; the package's blobs were staged into the session repository
            # during the read above.
            for asset in manifest_assets:
                new_doc.asset_manifest.add(asset)
        except Exception:
            # M-18 (2026-09-11 audit) fix: the bytes read fine (JSON
            # parsed successfully above), but the structure does not
            # match Document's schema -- readable but confirmed invalid,
            # the same reasoning as the read failure above. Quarantined
            # under its original name, not deleted.
            _quarantine_recovery_file(claimed_path, canonical_path=original_path)
            return False
        if not _doc_has_content(new_doc):
            _safe_remove(claimed_path)
            return False
        parent = None
        try:
            parent = self._ctx.parent_window()
        except Exception:
            parent = None
        when = str(data.get("saved_at", "")).strip()
        detail = f" from {when}" if when else ""
        group_key = _recovery_group_key(data)
        try:
            decision_mtime = os.path.getmtime(claimed_path)
        except OSError:
            decision_mtime = float("inf")
        try:
            restore = _prompt_restore(parent, detail)
        except Exception:
            # M-17 (2026-09-11 audit) fix: the dialog itself could not be
            # shown -- nothing has been decided, so release the claim
            # rather than leave a live, unread, unoffered file invisibly
            # stranded under its claim suffix.
            _release_claim(claimed_path, original_path)
            return False
        if restore:
            if self._restore(new_doc, claimed_path, original_path):
                self._retire_older_recoveries_for_group(
                    group_key, decision_mtime)
                return True
            return False
        else:
            # M-17 (2026-09-11 audit) fix: reaching here means the loop in
            # offer_recovery already confirmed this candidate's owner is
            # dead before it was ever claimed or read -- unlike the
            # baseline this replaces, a decline can now never remove a
            # still-live sibling controller's in-use safety net.
            _safe_remove(claimed_path)
            self._retire_older_recoveries_for_group(
                group_key, decision_mtime)
            return False

    def _restore(self, new_doc, claimed_path, original_path):
        """Adopt an already-parsed recovery ``Document`` in place. The payload
        was parsed and content-checked by :meth:`_offer_claimed_recovery_file`,
        so this only moves the state, re-flags it unsaved, and brings the view
        up to date.

        M-17 (2026-09-11 audit) fix: ``claimed_path`` -- the exact file this
        content was read from -- is retired with a plain remove once the
        document has genuinely adopted it, closing "an accepted file
        remained and was offered again to another controller". A failed
        adoption releases the claim instead (``original_path``) rather than
        retiring it, since nothing was actually consumed -- the content
        remains available for a future attempt exactly as it was before
        this claim, matching this module's existing rule that a failure
        must never destroy real, if inconvenient, data."""
        try:
            self._doc.replace_state_from(new_doc)
            # Restored work has never been written to a real project, so it is
            # genuinely unsaved; replace_state_from() leaves it clean.
            self._doc.mark_dirty()
        except Exception:
            _release_claim(claimed_path, original_path)
            self._status("Could not restore unsaved work")
            return False
        # Capture AFTER replace_state_from + mark_dirty.  Closing immediately,
        # or letting a periodic tick run without a subsequent edit, must not
        # write the just-consumed record back under this process's own name.
        # A real edit advances the persistence identity and _on_document_event
        # clears this acknowledgement, restoring normal recovery behavior.
        self._acknowledged_recovery_state = self._persist_identity()
        _safe_remove(claimed_path)
        self._repaint()
        # Land exactly where the work left off: after replace_state_from the
        # model's per-page caret is already correct (it round-trips in the saved
        # data), but the VIEW does not follow automatically -- so scroll the
        # caret into view and hand keyboard focus back to the canvas, mirroring
        # what a normal Open would need. Without this the restored document
        # opens scrolled to the top with the canvas unfocused.
        self._reveal_and_focus()
        self._status("Restored unsaved work")
        return True

    # -- view bridge (decoupled) --------------------------------------
    def _repaint(self):
        try:
            self._ctx.repaint()
        except Exception:
            pass

    def _reveal_and_focus(self):
        """Scroll the caret into view and return keyboard focus to the canvas
        after a restore, through the command context so this controller stays
        decoupled from canvas internals.

        Uses the context's public ``reveal_caret()`` -- which reflows and
        centres the caret in the viewport -- the same primitive Find uses to
        bring a programmatically-moved caret into view; a plain Open only
        repaints and so lands at the top, which is the gap this closes. Focus is
        returned via the page view's ``setFocus()``, the same call the sidebar
        and ribbon use to hand keyboard focus back after an action. Each step is
        guarded independently so a headless context or a missing page view is a
        clean no-op, never an error."""
        try:
            self._ctx.reveal_caret()
        except Exception:
            pass
        try:
            pv = self._ctx.page_view
            if pv is not None:
                pv.setFocus()
        except Exception:
            pass

    def _status(self, msg):
        try:
            self._ctx.status(msg)
        except Exception:
            pass

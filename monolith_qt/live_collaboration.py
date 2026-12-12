"""Authoritative main-canvas live collaboration orchestration.

Opening and adopting the immutable checkpoint stays at the composition root.
This controller begins only after ``/live/open`` confirms that exact checkpoint.
It prepares local intentions without changing the model and applies only the
service-assigned ordered echo.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import time
import uuid

from PySide6.QtCore import QObject, QTimer, Signal

from monolith_core.live_document import (
    LiveDocumentError, LiveDocumentSession, LiveUnsupportedOperation,
    is_live_bibliography_atom,
)
from monolith_core.live_protocol import (
    LiveEpoch, LiveLeaseGrant, LiveOperation, LiveProtocolError,
)


_MAX_SAFE_INTEGER = 9_007_199_254_740_991
_MAX_QUEUED_INTENTS = 128
_POLL_INTERVAL_MS = 1_000
_IDLE_RELEASE_MS = 4_000
_MAX_OPEN_LEASES = 32
_FLOW_TYPES = frozenset(("flow_gap", "flow_span"))
_MISSING = object()

# Reviewed allowlist. Unknown/future commands fail closed while live.
_SAFE_COMMANDS = frozenset({
    "MOVE_CARET", "COPY", "FIND", "GO_TO_PAGE", "SELECT_NEXT_MEDIA",
    "ZOOM", "SET_ZOOM_PRESET", "ZOOM_IN", "ZOOM_OUT", "ZOOM_FIT_WIDTH",
    "ZOOM_FIT_PAGE", "SAVE_DOC", "EXPORT_PDF", "CHECK_DOCUMENT",
    "CHECK_NOTATION", "CHECK_ACCESSIBILITY", "CHECK_LATEX_FONTS",
    "IMPORTED_SOURCES", "STAT", "SYM", "SHOW_HELP", "SHOW_SHORTCUTS",
    "SHOW_SHORTCUT_EDITOR", "SHOW_PREFERENCES", "SHOW_LIVE_COLLAB",
    "VISUAL_DIFF", "MATH_INSPECTOR", "TOGGLE_PAGE_RAIL",
    "TOGGLE_FOCUS_MODE", "READ_ALOUD", "TOGGLE_READ_ALOUD",
    "STOP_READ_ALOUD", "READ_FASTER", "READ_SLOWER",
    "SHOW_READ_ALOUD_SETTINGS", "SET_READ_ALOUD_SPEED", "ASSISTANT_SEARCH",
    "ASSISTANT_FOCUS", "ASSISTANT_CLEAR", "COPY_FORMAT",
    "TOGGLE_FORMAT_PAINTER",
})
_TRANSLATED_COMMANDS = frozenset({
    "INSERT_CHAR", "BACKSPACE", "DELETE_FORWARD", "RETURN",
    "IME_PREEDIT", "IME_COMMIT", "IME_END",
})

# These deterministic commands all finish at commands._place_atom_or_cell;
# that sink must call insert_atom below. Float-only and collection-mutating
# inserts are intentionally absent.
INLINE_ATOM_COMMANDS = frozenset({
    "INSERT_FRACTION", "INSERT_CONTINUED_FRACTION", "INSERT_FIGURE",
    "INSERT_SQRT", "INSERT_NESTED_RADICAL", "INSERT_VECTOR", "INSERT_BRACE",
    "INSERT_INTEGRAL", "INSERT_SUM", "INSERT_PRODUCT", "INSERT_LIMIT",
    "INSERT_MATRIX", "INSERT_ARRAY", "INSERT_ELLIPSIS_MATRIX", "INSERT_CASES",
    "INSERT_ALIGNED", "INSERT_GATHERED", "INSERT_DIFFERENTIAL",
})


def _safe_sequence(value, *, where):
    if type(value) is not int or not 0 <= value <= _MAX_SAFE_INTEGER:
        raise LiveProtocolError("%s is not a safe server sequence" % where)
    return value


def _exact(value, keys, *, where):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise LiveProtocolError("%s has an invalid shape" % where)
    return value


def _response_data(response):
    data = getattr(response, "data", response)
    status = getattr(response, "status", 200)
    if type(status) is not int or not isinstance(data, dict):
        raise LiveProtocolError("live response is malformed")
    return status, data


def _epoch_dict(epoch):
    return epoch.to_dict() if isinstance(epoch, LiveEpoch) \
        else LiveEpoch.from_dict(epoch).to_dict()


def _same_epoch(first, second):
    try:
        return _epoch_dict(first) == _epoch_dict(second)
    except (LiveProtocolError, TypeError, ValueError):
        return False


def _expires_monotonic(lease):
    try:
        text = lease.expires_at
        parsed = datetime.fromisoformat(
            text[:-1] + "+00:00" if text.endswith("Z") else text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        remaining = (parsed.astimezone(timezone.utc)
                     - datetime.now(timezone.utc)).total_seconds()
        return time.monotonic() + max(0.0, remaining)
    except Exception:
        return time.monotonic()


def validate_open_response(response, *, project_id, document_id, epoch):
    """Strictly validate one context-bound ``/live/open`` response."""
    status, data = _response_data(response)
    if status != 200:
        raise LiveProtocolError("live open was not accepted")
    _exact(data, (
        "wire", "version", "project_id", "document_id", "epoch",
        "head_server_seq", "can_write", "lease_ttl_ms", "leases",
    ), where="live open response")
    if (data["wire"] != "monolith.live.open"
            or type(data["version"]) is not int or data["version"] != 1):
        raise LiveProtocolError("unsupported live open response")
    if data["project_id"] != project_id or data["document_id"] != document_id:
        raise LiveProtocolError("live open response addresses another document")
    parsed_epoch = LiveEpoch.from_dict(data["epoch"])
    if parsed_epoch.to_dict() != _epoch_dict(epoch):
        raise LiveProtocolError("live open response changed checkpoint epoch")
    _safe_sequence(data["head_server_seq"], where="head_server_seq")
    if type(data["can_write"]) is not bool:
        raise LiveProtocolError("live open can_write must be boolean")
    ttl = data["lease_ttl_ms"]
    if type(ttl) is not int or not 1_000 <= ttl <= 60_000:
        raise LiveProtocolError("live lease TTL is outside the supported bound")
    values = data["leases"]
    if not isinstance(values, list) or len(values) > _MAX_OPEN_LEASES:
        raise LiveProtocolError("live open leases must be a bounded array")
    leases, identifiers = [], set()
    for value in values:
        if not isinstance(value, dict) or value.get("token", _MISSING) is not None:
            raise LiveProtocolError("live open leaked a lease token")
        lease = LiveLeaseGrant.from_notice_dict(value)
        if (lease.project_id != project_id
                or lease.document_id != document_id
                or lease.epoch != parsed_epoch
                or lease.status not in ("granted", "renewed")):
            raise LiveProtocolError("live open lease changed context")
        if lease.lease_id in identifiers:
            raise LiveProtocolError("live open repeated a lease")
        identifiers.add(lease.lease_id)
        leases.append(lease)
    opened = dict(data)
    opened["leases"] = tuple(leases)
    return opened


@dataclass(frozen=True)
class _Intent:
    kind: str
    name: str
    kwargs: dict
    region: dict
    deleted: tuple[str, ...]
    glyphs: tuple
    atom_id: str | None
    fingerprint: tuple
    created_at: float


class LiveCollaborationController(QObject):
    """One main canvas's explicit real-time session."""

    changed = Signal()

    def __init__(self, context, collaboration_session, registry=None, parent=None):
        super().__init__(parent)
        self.context = context
        self.session = collaboration_session
        self.transport = collaboration_session.transport
        page_view = getattr(context, "page_view", None)
        self.registry = registry or getattr(page_view, "_registry", None)
        self.state = "inactive"
        self.message = "Live editing is not open."
        self._live = None
        self._project_id = self._document_id = self._actor_id = None
        self._can_write = False
        self._lease_ttl_ms = self._head_hint = 0
        self._generation = 0
        self._network_group = self._previous_gate = None
        self._previous_context_live = _MISSING
        self._context_bound = False
        self._lease = None
        self._wait_request = self._pending_after_grant = None
        self._authority_buffering = False
        self._release_pending = None
        self._renewing = False
        self._inflight = None
        self._retry_after_catchup = None
        self._intent_queue = deque()
        self._fetching = False
        self._reopening = False
        self._connected = False
        self._remote_leases = {}
        self._ime_preedit = ""
        self._quarantine_warning = ""

        self._poll_timer = QTimer(self, interval=_POLL_INTERVAL_MS)
        self._poll_timer.timeout.connect(self._poll)
        self._wait_timer = QTimer(self, singleShot=True)
        self._wait_timer.timeout.connect(self._poll_waiter)
        self._idle_timer = QTimer(self, singleShot=True)
        self._idle_timer.timeout.connect(self._idle_release)
        self._retry_timer = QTimer(self, singleShot=True)
        self._retry_timer.timeout.connect(self._retry_inflight)
        self.transport.live_refresh.connect(self._live_refresh)
        self.transport.live_reset.connect(self._live_reset)
        self.transport.live_lease.connect(self._live_lease_notice)
        self.session.changed.connect(self._session_changed)

    @property
    def active(self):
        return self._live is not None

    @property
    def can_request_turn(self):
        if (not self.active or not self._can_write or self._lease is not None
                or self._wait_request is not None or self.state == "syncing"):
            return False
        try:
            region = self._live.flow_gap_at(
                self.context.document.active_idx, self.context.document.caret)
        except Exception:
            return False
        return any(self._regions_conflict(region, lease.region)
                   for lease in self._remote_leases.values())

    @property
    def epoch(self):
        return None if self._live is None else self._live.epoch.to_dict()

    def validate_start(self, project_id, document_id, epoch, open_response):
        """Side-effect-free pre-adoption validation used by the open workflow."""
        if getattr(self.transport, "room_live", False) is not True:
            raise RuntimeError(
                "Real-time editing requires the live-v2 project room. "
                "Chat and revision collaboration remain available.")
        return validate_open_response(
            open_response, project_id=project_id, document_id=document_id,
            epoch=epoch)

    def start(self, project_id, document_id, actor_id, epoch, open_response):
        if self.active:
            raise RuntimeError("a live document is already open")
        opened = self.validate_start(
            project_id, document_id, epoch, open_response)
        self._generation += 1
        self._network_group = object()
        self._project_id, self._document_id, self._actor_id = (
            project_id, document_id, actor_id)
        self._can_write = opened["can_write"]
        self._lease_ttl_ms = opened["lease_ttl_ms"]
        self._head_hint = opened["head_server_seq"]
        try:
            self._live = LiveDocumentSession(
                self.context.document, project_id=project_id,
                document_id=document_id,
                checkpoint_id=opened["epoch"]["checkpoint_id"],
                checkpoint_digest=opened["epoch"]["checkpoint_digest"],
                actor_id=actor_id, checkpoint_server_seq=0,
                dependency_available=self._dependency_available)
            self._install_gate()
            self._bind_context()
            page_view = getattr(self.context, "page_view", None)
            attach = getattr(page_view, "attach_live_collaboration", None)
            if callable(attach):
                attach(self)
        except Exception as exc:
            self._abort_start()
            self.message = "Live editing is unavailable: %s" % exc
            self.changed.emit()
            raise
        # Every open-snapshot lease is redacted.  Even one bearing our actor
        # id belongs to another window because this controller has no token.
        self._remote_leases = {
            lease.lease_id: lease for lease in opened["leases"]
        }
        self._connected = True
        self._poll_timer.start()
        if self._head_hint:
            self._set_state("syncing", "Catching up with live edits…")
            self._catch_up()
        elif self._can_write:
            self._set_state("live", "Live editing is ready.")
        else:
            self._set_state("read_only", "Live document opened read-only.")
        self._refresh_overlays()

    def stop(self, message="Live editing stopped.", release=True):
        """End live mode and restore conventional editing immediately."""
        if not self.active:
            self.state = "inactive"
            self.message = str(message)
            self.changed.emit()
            return
        lease, waiter = self._lease, self._wait_request
        project, document = self._project_id, self._document_id
        # Best effort: send authority cleanup before callbacks are invalidated.
        if release and lease is not None:
            try:
                self.transport.mutate_live_lease(
                    project, document, "release",
                    self._lease_mutation_body(lease), lambda _reply: None)
            except Exception:
                pass
        if release and waiter is not None:
            try:
                self.transport.mutate_live_lease(
                    project, document, "cancel", waiter, lambda _reply: None)
            except Exception:
                pass
        self._generation += 1
        group, self._network_group = self._network_group, None
        if group is not None:
            try:
                self.transport.cancel(group)
            except Exception:
                pass
        for timer in (self._poll_timer, self._wait_timer, self._idle_timer,
                      self._retry_timer):
            timer.stop()
        self._restore_gate()
        page_view = getattr(self.context, "page_view", None)
        attach = getattr(page_view, "attach_live_collaboration", None)
        if callable(attach):
            previous = (None if self._previous_context_live is _MISSING
                        else self._previous_context_live)
            attach(previous)
        self._restore_context()
        live, self._live = self._live, None
        try:
            live.close()
        finally:
            self._project_id = self._document_id = self._actor_id = None
            self._can_write = False
            self._lease_ttl_ms = self._head_hint = 0
            self._lease = None
            self._wait_request = self._pending_after_grant = None
            self._authority_buffering = False
            self._release_pending = None
            self._renewing = False
            self._inflight = None
            self._retry_after_catchup = None
            self._intent_queue.clear()
            self._fetching = False
            self._reopening = False
            self._connected = False
            self._remote_leases.clear()
            self._ime_preedit = ""
            self._quarantine_warning = ""
            self._clear_overlays()
            self.state = "inactive"
            self.message = str(message)
            self.changed.emit()

    def request_turn(self):
        """Join the non-preemptive FIFO queue for the caret's logical line."""
        if not self.can_request_turn:
            return False
        try:
            region = self._live.flow_gap_at(
                self.context.document.active_idx, self.context.document.caret)
            if self._live.flow_gap_is_in_reference_tail(region):
                self._status(
                    "An editing turn cannot be requested inside or after "
                    "the generated References section.")
                return False
            self._request_lease(region, pending=None)
        except (LiveDocumentError, LiveProtocolError, ValueError, IndexError) as exc:
            self._fatal("Could not request an editing turn: %s" % exc)
            return False
        return True

    def replace_atom(self, page_idx, glyph_idx, new_glyph):
        """Consume one whole-outer-atom edit without optimistic mutation.

        Returns true whenever live mode consumed the attempt, including a
        refusal/wait; false means no live session was active.
        """
        if not self.active:
            return False
        if not self._can_write or self.state == "syncing":
            self._status("The structured edit was not applied while Live is read-only or catching up.")
            return True
        try:
            old = self.context.document.page_at(int(page_idx)).glyphs[int(glyph_idx)]
            if (is_live_bibliography_atom(old)
                    or is_live_bibliography_atom(new_glyph)):
                raise LiveUnsupportedOperation(
                    "citations and generated reference lists cannot be edited "
                    "while Live is open")
            identifier = self._live.atom_id_for(old)
            if identifier is None:
                raise ValueError("the edited atom is no longer current")
            if self._live.atom_ids_include_reference_list_owned((identifier,)):
                raise LiveUnsupportedOperation(
                    "citations and generated reference lists cannot be edited "
                    "while Live is open")
            if not self._live.atom_replace_preserves_reference_list(
                    identifier, new_glyph):
                raise LiveUnsupportedOperation(
                    "this edit would invalidate the generated References "
                    "placement while Live is open")
            region = self._live.atom_region(identifier)
            intent = _Intent(
                kind="atom", name="ATOM_REPLACE", kwargs={}, region=region,
                deleted=(), glyphs=(new_glyph,), atom_id=identifier,
                fingerprint=self._fingerprint(), created_at=time.monotonic())
        except (LiveDocumentError, LiveProtocolError, ValueError, IndexError) as exc:
            self._status("Structured edit was not applied: %s" % exc)
            return True
        if self._inflight is not None:
            self._status("Wait for the current live edit before committing this structure.")
            return True
        self._begin_prepared_intent(intent)
        return True

    def insert_atom(self, atom):
        """Consume an inline atom insertion (or selection replacement)."""
        if not self.active:
            return False
        if not self._can_write or self.state == "syncing":
            self._status("The inline object was not inserted while Live is read-only or catching up.")
            return True
        if self._inflight is not None:
            self._status("Wait for the current live edit before inserting another object.")
            return True
        try:
            doc, live = self.context.document, self._live
            page_idx, caret = int(doc.active_idx), int(doc.caret)
            selection = doc.selection
            if selection.active and selection.page_idx == page_idx:
                lo, hi = selection.normalized()
                lo = max(0, min(int(lo), len(doc.page_at(page_idx).glyphs)))
                hi = max(lo, min(int(hi), len(doc.page_at(page_idx).glyphs)))
            else:
                lo = hi = caret
            if lo < hi:
                removed_glyphs = doc.page_at(page_idx).glyphs[lo:hi]
                if (is_live_bibliography_atom(atom)
                        or any(is_live_bibliography_atom(glyph)
                               for glyph in removed_glyphs)):
                    raise LiveUnsupportedOperation(
                        "citations and generated reference lists cannot be "
                        "edited while Live is open")
                region = live.flow_span_at(page_idx, lo, hi)
                deleted = live.atom_ids_in_region(region)
                if live.atom_ids_include_reference_list_owned(deleted):
                    raise LiveUnsupportedOperation(
                        "citations and generated reference lists cannot be "
                        "edited while Live is open")
            else:
                if is_live_bibliography_atom(atom):
                    raise LiveUnsupportedOperation(
                        "citations and generated reference lists cannot be "
                        "edited while Live is open")
                region = live.flow_gap_at(page_idx, caret)
                deleted = ()
            if not live.flow_splice_preserves_reference_list(
                    region, deleted, (atom,)):
                raise LiveUnsupportedOperation(
                    "this edit would invalidate the generated References "
                    "placement while Live is open")
            intent = _Intent(
                kind="flow", name="INSERT_ATOM", kwargs={}, region=region,
                deleted=tuple(deleted), glyphs=(atom,), atom_id=None,
                fingerprint=self._fingerprint(), created_at=time.monotonic())
        except (LiveDocumentError, LiveProtocolError, ValueError, IndexError) as exc:
            self._status("Inline object was not inserted: %s" % exc)
            return True
        self._begin_prepared_intent(intent)
        return True

    def replace_float(self, *_args, **_kwargs):
        if not self.active:
            return False
        self._status("Floating-object edits are blocked until their ordered live applier is enabled.")
        return True

    def reject_unsupported(self, label):
        """Truthfully consume a live action with no ordered protocol form."""
        if not self.active:
            return False
        self._status("%s is not available while Live editing is active."
                     % str(label))
        return True

    def report_operation_failure(self, label):
        """Surface an unexpected fail-closed view-to-live adapter failure."""
        self._status(
            "%s was not applied because Live editing encountered an internal "
            "error; details were recorded." % str(label))
        return True

    # -- command policy -------------------------------------------------

    def _bind_context(self):
        if self._context_bound:
            raise RuntimeError("live collaboration context is already bound")
        self._previous_context_live = getattr(
            self.context, "live_collaboration", _MISSING)
        setattr(self.context, "live_collaboration", self)
        self._context_bound = True

    def _restore_context(self):
        if not self._context_bound:
            return
        previous = self._previous_context_live
        self._previous_context_live = _MISSING
        self._context_bound = False
        if previous is _MISSING:
            try:
                delattr(self.context, "live_collaboration")
            except AttributeError:
                pass
        else:
            setattr(self.context, "live_collaboration", previous)

    def _abort_start(self):
        """Roll back every side effect of a partially completed start."""
        previous = (None if self._previous_context_live is _MISSING
                    else self._previous_context_live)
        page_view = getattr(self.context, "page_view", None)
        attach = getattr(page_view, "attach_live_collaboration", None)
        if callable(attach):
            try:
                attach(previous)
            except Exception:
                pass
        self._restore_context()
        self._restore_gate()
        live, self._live = self._live, None
        if live is not None:
            try:
                live.close()
            except Exception:
                pass
        self._generation += 1
        self._network_group = None
        self._project_id = self._document_id = self._actor_id = None
        self._can_write = False
        self._lease_ttl_ms = self._head_hint = 0
        self._lease = None
        self._wait_request = self._pending_after_grant = None
        self._authority_buffering = False
        self._release_pending = None
        self._renewing = False
        self._inflight = None
        self._retry_after_catchup = None
        self._intent_queue.clear()
        self._fetching = False
        self._reopening = False
        self._connected = False
        self._remote_leases.clear()
        self._ime_preedit = ""
        self._quarantine_warning = ""
        self.state = "inactive"
        self.message = "Live editing could not start."

    def _install_gate(self):
        if self.registry is None or not hasattr(self.registry, "set_execution_gate"):
            live, self._live = self._live, None
            live.close()
            raise RuntimeError("live editing requires a CommandRegistry")
        self._previous_gate = getattr(self.registry, "_execution_gate", None)
        self.registry.set_execution_gate(self.execution_gate)

    def _restore_gate(self):
        if (self.registry is not None
                and getattr(self.registry, "_execution_gate", None)
                == self.execution_gate):
            self.registry.set_execution_gate(self._previous_gate)
        self._previous_gate = None

    def execution_gate(self, name, command, kwargs, rerun, label):
        if not self.active:
            return self._run_previous_gate(name, command, kwargs, rerun, label)
        if name == "MATH_EXECUTE":
            # MATH_EXECUTE is a durable mutation wrapper, not a read-only
            # command and not a top-level insertion command.  Its owning math
            # layer classifies the exact current target using its private typed
            # request/action vocabulary.  Admit only an in-stream replacement
            # of an atom in this controller's active document; every other
            # context stays fail-closed.  The admitted command still reaches
            # PageView._live_replace_atom, so authority is an atom lease and
            # the model changes only when the ordered echo is applied.
            classify = getattr(command, "live_execution_target", None)
            arguments = kwargs or {}
            request = (arguments.get("request")
                       if set(arguments) == {"request"} else None)
            try:
                target = classify(request) if callable(classify) else None
            except Exception:
                target = None
            if target == ("atom_replace", id(self.context.document)):
                return self._run_previous_gate(
                    name, command, kwargs, rerun, label)
            self._status(
                "Math Execute is not available for this target while editing "
                "live. Leave Live to use it safely.")
            return False
        if name in _SAFE_COMMANDS:
            return self._run_previous_gate(name, command, kwargs, rerun, label)
        if name in INLINE_ATOM_COMMANDS:
            # The reviewed command may build values and show status, but its
            # only durable sink is insert_atom. The model gate remains the
            # independent backstop if a future implementation drifts.
            return self._run_previous_gate(name, command, kwargs, rerun, label)
        if name in _TRANSLATED_COMMANDS:
            self._translate_command(name, dict(kwargs or {}))
            return False
        self._status(
            "%s is not available while editing live. Leave Live to use it safely."
            % str(label or name).replace("_", " ").title())
        return False

    def _run_previous_gate(self, name, command, kwargs, rerun, label):
        previous = self._previous_gate
        if previous is None or previous == self.execution_gate:
            return True
        return bool(previous(name, command, kwargs, rerun, label))

    def _translate_command(self, name, kwargs):
        if name == "IME_PREEDIT":
            text = kwargs.get("text", "")
            self._ime_preedit = text if isinstance(text, str) else ""
            self._status("Input composition is local; committed text will be shared.")
            return
        if name == "IME_END":
            self._ime_preedit = ""
            return
        if name == "IME_COMMIT":
            self._ime_preedit = ""
        if not self._can_write:
            self._status("This live document is read-only.")
            return
        if self.state == "syncing":
            self._status("Live edits are catching up. Try again when the canvas is current.")
            return
        if self._inflight is not None:
            self._queue_raw_intent(name, kwargs)
            return
        if self._release_pending is not None:
            if self._release_pending[1] is not None:
                self._queue_raw_intent(name, kwargs)
            else:
                self._status(
                    "That line is locked. Your attempted input was not applied.")
            return
        if self._wait_request is not None:
            if self._authority_buffering:
                self._queue_raw_intent(name, kwargs)
            else:
                self._status(
                    "That line is locked. Your attempted input was not applied; "
                    "your turn remains queued.")
            return
        self._begin_intent(name, kwargs)

    def _queue_raw_intent(self, name, kwargs):
        if len(self._intent_queue) >= _MAX_QUEUED_INTENTS:
            self._status("Live input buffer is full. Wait for authority to settle.")
            return False
        self._intent_queue.append((name, dict(kwargs)))
        return True

    def _begin_intent(self, name, kwargs):
        try:
            intent = self._build_intent(name, kwargs)
        except (LiveDocumentError, LiveProtocolError, ValueError, IndexError) as exc:
            self._status("Live edit was not applied: %s" % exc)
            return
        if intent is not None:
            self._begin_prepared_intent(intent)

    def _begin_prepared_intent(self, intent):
        if self._release_pending is not None:
            self._status("An editing-turn switch is already in progress.")
            return
        lease = self._lease
        if lease is not None and self._lease_covers(lease, intent.region):
            self._submit(intent)
            return
        pending = None if self._has_remote_conflict(intent.region) else intent
        if lease is not None:
            self._release_for_region(intent.region, pending)
        elif self._wait_request is None:
            self._request_lease(intent.region, pending=pending)
        else:
            self._status("That line is locked. Your edit was not applied; your turn remains queued.")

    def _build_intent(self, name, kwargs):
        doc, live = self.context.document, self._live
        page_idx, caret = int(doc.active_idx), int(doc.caret)
        page = doc.page_at(page_idx)
        holds = getattr(doc, "page_holds_content", None)
        if callable(holds) and not holds(page_idx):
            raise ValueError("the active page does not hold editable flow content")
        selection, selected = doc.selection, None
        if selection.active and selection.page_idx == page_idx:
            lo, hi = selection.normalized()
            lo = max(0, min(int(lo), len(page.glyphs)))
            hi = max(lo, min(int(hi), len(page.glyphs)))
            if lo < hi:
                selected = lo, hi
        text = None
        if name == "INSERT_CHAR":
            text = kwargs.get("char", "")
            if not isinstance(text, str) or not text:
                return None
        elif name == "RETURN":
            text = "\n"
        elif name == "IME_COMMIT":
            text = kwargs.get("text", "")
            if not isinstance(text, str) or not text:
                return None
        removed_glyphs = ()
        if selected is not None:
            start, end = selected
            removed_glyphs = page.glyphs[start:end]
            region = live.flow_span_at(page_idx, start, end)
            deleted = live.atom_ids_in_region(region)
            glyphs = tuple(doc.build_pen_glyphs(text, start, end)) \
                if text is not None else ()
        elif text is not None:
            region = live.flow_gap_at(page_idx, caret)
            deleted = ()
            glyphs = tuple(doc.build_pen_glyphs(text, caret, caret))
            if not glyphs:
                return None
        else:
            position = live.global_position(page_idx, caret)
            if name == "BACKSPACE":
                if position <= 0:
                    return None
                start, end = position - 1, position
            elif name == "DELETE_FORWARD":
                if position >= len(live.atom_ids):
                    return None
                start, end = position, position + 1
            else:
                raise ValueError("unsupported translated command")
            region = live.flow_span(start, end)
            deleted, glyphs = live.atom_ids_in_region(region), ()
            removed_glyphs = tuple(
                live.glyph_for_atom_id(identifier) for identifier in deleted)
        if (any(is_live_bibliography_atom(glyph)
                for glyph in removed_glyphs)
                or live.atom_ids_include_reference_list_owned(deleted)):
            raise LiveUnsupportedOperation(
                "citations and generated reference lists cannot be edited "
                "while Live is open")
        if not live.flow_splice_preserves_reference_list(
                region, deleted, glyphs):
            raise LiveUnsupportedOperation(
                "this edit would invalidate the generated References "
                "placement while Live is open")
        return _Intent(
            kind="flow", name=name, kwargs=dict(kwargs), region=region,
            deleted=tuple(deleted), glyphs=tuple(glyphs), atom_id=None,
            fingerprint=self._fingerprint(), created_at=time.monotonic())

    def _fingerprint(self):
        doc, selection = self.context.document, self.context.document.selection
        selected = (selection.page_idx, selection.anchor_idx,
                    selection.end_idx, bool(selection.active))
        page = doc.page_at(doc.active_idx)
        return (id(getattr(page, "_page", page)), int(doc.active_idx),
                int(doc.caret), selected)

    # -- leases ---------------------------------------------------------

    @staticmethod
    def _lease_covers(lease, region):
        held = lease.region
        if held.get("type") in _FLOW_TYPES and region.get("type") in _FLOW_TYPES:
            requested = set(region.get("line_ids", ()))
            return bool(requested) and requested.issubset(held.get("line_ids", ()))
        if held.get("type") == region.get("type") == "atom":
            return held.get("atom_id") == region.get("atom_id")
        return held == region

    @staticmethod
    def _regions_conflict(first, second):
        first_flow = first.get("type") in _FLOW_TYPES
        second_flow = second.get("type") in _FLOW_TYPES
        if first_flow and second_flow:
            return bool(set(first.get("line_ids", ()))
                        & set(second.get("line_ids", ())))
        if first_flow and second.get("type") == "atom":
            return bool(set(first.get("line_ids", ()))
                        & set(second.get("line_ids", ())))
        if second_flow and first.get("type") == "atom":
            return bool(set(second.get("line_ids", ()))
                        & set(first.get("line_ids", ())))
        if first.get("type") == second.get("type") == "atom":
            return first.get("atom_id") == second.get("atom_id")
        return first == second

    def _has_remote_conflict(self, region):
        return any(self._regions_conflict(region, lease.region)
                   for lease in self._remote_leases.values())

    def _lease_request_body(self, region, request_id=None):
        return {
            "wire": "monolith.live.lease.request", "version": 1,
            "request_id": request_id or str(uuid.uuid4()),
            "actor_id": self._actor_id, "epoch": self._live.epoch.to_dict(),
            "region": region,
        }

    def _lease_mutation_body(self, lease):
        return {
            "wire": "monolith.live.lease.mutation", "version": 1,
            "request_id": str(uuid.uuid4()), "actor_id": self._actor_id,
            "lease": lease.to_dict(),
        }

    def _owned_lease(self, value, statuses):
        lease = LiveLeaseGrant.from_dict(value)
        if (lease.project_id != self._project_id
                or lease.document_id != self._document_id
                or lease.holder_actor_id != self._actor_id
                or lease.epoch != self._live.epoch
                or lease.status not in statuses):
            raise LiveProtocolError("lease record does not belong to this session")
        return lease

    def _owned_grant(self, value):
        return self._owned_lease(value, ("granted", "renewed"))

    def _request_lease(self, region, pending):
        if not self.active or self._wait_request is not None:
            return
        body = self._lease_request_body(region)
        self._wait_request, self._pending_after_grant = body, pending
        self._authority_buffering = pending is not None
        generation = self._generation
        self._set_state("waiting", "Requesting the editing turn…")

        def done(response):
            if generation == self._generation and self.active:
                self._lease_response(response, body["request_id"])

        try:
            self.transport.mutate_live_lease(
                self._project_id, self._document_id, "request", body, done,
                group=self._network_group)
        except Exception as exc:
            self._fatal("Live lease request failed: %s" % exc)

    def _lease_response(self, response, expected_request_id=None):
        try:
            status, data = _response_data(response)
            current_request_id = (None if self._wait_request is None else
                                  self._wait_request.get("request_id"))
            if (expected_request_id is not None
                    and current_request_id != expected_request_id):
                # A holder notice may win the race with an older REST reply.
                # Only an exact duplicate of authority already installed is
                # worth refreshing; late waiting/error receipts are inert.
                if status in (200, 201) and data.get("state") == "granted":
                    _exact(data, ("state", "lease"),
                           where="late lease grant response")
                    late = self._owned_grant(data["lease"])
                    if (self._lease is not None
                            and self._lease.lease_id == late.lease_id):
                        self._accept_grant(data["lease"])
                return
            if status in (200, 201) and data.get("state") == "granted":
                _exact(data, ("state", "lease"), where="lease grant response")
                self._accept_grant(data["lease"])
                return
            if status in (200, 202) and data.get("state") == "waiting":
                _exact(data, (
                    "state", "request_id", "ticket", "position",
                    "retry_after_ms",
                ), where="lease waiting response")
                if (self._wait_request is None
                        or data["request_id"] != self._wait_request["request_id"]):
                    raise LiveProtocolError(
                        "live lease queue returned another request")
                for key in ("ticket", "position"):
                    if (type(data[key]) is not int or data[key] < 1
                            or data[key] > _MAX_SAFE_INTEGER):
                        raise LiveProtocolError(
                            "live lease queue returned an invalid receipt")
                retry = data["retry_after_ms"]
                if type(retry) is not int or not 1 <= retry <= 60_000:
                    raise LiveProtocolError(
                        "live lease queue returned an invalid retry delay")
                # Never replay an input after it waited behind another editor.
                self._pending_after_grant = None
                self._authority_buffering = False
                self._intent_queue.clear()
                self._wait_timer.start(max(250, min(5_000, retry)))
                self._set_state(
                    "waiting", "Line locked by another editor. Waiting in position %d; "
                    "your attempted edit was not applied." % data["position"])
                return
            if status == 409 and data.get("error") == "stale_live_epoch":
                self.stop(
                    "The shared checkpoint changed. Reopen Live to continue.",
                    release=False)
                return
            if status == 409 and data.get("error") == "live_lease_request_closed":
                _exact(data, ("error", "lease"),
                       where="closed lease-request response")
                value = data["lease"]
                if (not isinstance(value, dict)
                        or value.get("token", _MISSING) is not None):
                    raise LiveProtocolError(
                        "closed lease request exposed a capability")
                closed = LiveLeaseGrant.from_notice_dict(value)
                requested_region = (None if self._wait_request is None else
                                    self._wait_request.get("region"))
                if (closed.project_id != self._project_id
                        or closed.document_id != self._document_id
                        or closed.holder_actor_id != self._actor_id
                        or closed.epoch != self._live.epoch
                        or closed.region != requested_region
                        or closed.status not in ("released", "expired", "revoked")):
                    raise LiveProtocolError(
                        "closed lease request changed authority context")
                self._wait_request = self._pending_after_grant = None
                self._authority_buffering = False
                self._intent_queue.clear()
                self._wait_timer.stop()
                self._remote_leases.pop(closed.lease_id, None)
                self._refresh_overlays()
                self._set_state(
                    "live" if self._can_write else "read_only",
                    "The queued editing turn closed; request it again if needed.")
                return
        except (LiveProtocolError, TypeError, ValueError) as exc:
            self._fatal("Invalid live lease response: %s" % exc)
            return
        self._fatal("The service did not grant a valid editing lease.")

    def _poll_waiter(self):
        body = self._wait_request
        if not self.active or body is None:
            return
        generation = self._generation

        def done(response):
            if generation == self._generation and self.active:
                self._lease_response(response, body["request_id"])

        try:
            self.transport.mutate_live_lease(
                self._project_id, self._document_id, "request", body, done,
                group=self._network_group)
        except Exception as exc:
            self._fatal("Could not check the editing-turn queue: %s" % exc)

    def _accept_grant(self, value):
        try:
            lease = self._owned_grant(value)
        except (LiveProtocolError, TypeError, ValueError) as exc:
            self._fatal("Invalid live lease grant: %s" % exc)
            return False
        existing = self._lease
        if existing is not None:
            if (existing.lease_id != lease.lease_id
                    or existing.region != lease.region
                    or existing.region_rev != lease.region_rev
                    or existing.token != lease.token):
                self._fatal(
                    "A second live lease arrived while this window already "
                    "held authority.")
                return False
            # REST and the holder-only room notice intentionally carry the
            # same capability. Whichever arrives second is an idempotent
            # receipt, never a second chance to consume pending input.
            if lease.expires_at >= existing.expires_at:
                self._lease = lease
            self._remote_leases.pop(lease.lease_id, None)
            self._refresh_overlays()
            return True
        if (self._wait_request is not None
                and lease.region != self._wait_request.get("region")):
            self._fatal("The editing grant changed the requested region.")
            return False
        self._lease = lease
        self._remote_leases.pop(lease.lease_id, None)
        self._refresh_overlays()
        self._wait_request = None
        self._authority_buffering = False
        self._wait_timer.stop()
        pending, self._pending_after_grant = self._pending_after_grant, None
        self._idle_timer.start(_IDLE_RELEASE_MS)
        self._set_state("live", "Editing turn granted.")
        if (pending is not None
                and pending.fingerprint == self._fingerprint()
                and self._lease_covers(lease, pending.region)):
            self._submit(pending)
        elif pending is not None:
            self._intent_queue.clear()
            self._status(
                "Editing turn granted, but the caret changed; the buffered "
                "input was not applied.")
        elif self._intent_queue:
            # A queued-turn grant never authorizes replay of typing attempted
            # while another editor held the region.
            self._intent_queue.clear()
        return True

    def _release_for_region(self, region, pending):
        lease = self._lease
        if lease is None:
            self._request_lease(region, pending)
            return
        if self._release_pending is not None:
            self._status("An editing-turn switch is already in progress.")
            return
        self._lease = None
        self._release_pending = (region, pending)
        self._idle_timer.stop()
        generation = self._generation

        def done(response):
            if generation != self._generation or not self.active:
                return
            try:
                status, data = _response_data(response)
                if status == 200:
                    _exact(data, ("lease",), where="lease release response")
                    released = self._owned_lease(
                        data["lease"], ("released", "expired", "revoked"))
                    if released.lease_id != lease.lease_id:
                        raise LiveProtocolError(
                            "lease release returned another lease")
                elif status == 409:
                    _exact(data, ("error",), where="stale lease release response")
                    if data["error"] != "stale_live_lease":
                        raise LiveProtocolError(
                            "lease release returned an unexpected conflict")
            except (LiveProtocolError, TypeError, ValueError) as exc:
                self._release_pending = None
                self._intent_queue.clear()
                self._fatal("Invalid lease-release response: %s" % exc)
                return
            if status not in (200, 409):
                self._release_pending = None
                self._intent_queue.clear()
                self._fatal("The previous editing lease could not be released.")
            else:
                self._release_pending = None
                self._request_lease(region, pending)

        try:
            self.transport.mutate_live_lease(
                self._project_id, self._document_id, "release",
                self._lease_mutation_body(lease), done,
                group=self._network_group)
        except Exception as exc:
            self._release_pending = None
            self._intent_queue.clear()
            self._fatal("The previous editing lease could not be released: %s" % exc)

    def _idle_release(self):
        if not self.active or self._lease is None:
            return
        if self._inflight is not None:
            self._renew_lease()
            return
        lease, self._lease = self._lease, None
        try:
            self.transport.mutate_live_lease(
                self._project_id, self._document_id, "release",
                self._lease_mutation_body(lease), lambda _reply: None,
                group=self._network_group)
        except Exception:
            pass
        self._set_state("live", "Editing turn released after inactivity.")

    def _renew_lease(self):
        """Keep authority alive only while an ordered commit is unresolved."""
        if (not self.active or self._lease is None or self._renewing
                or self._inflight is None):
            return
        lease = self._lease
        self._renewing = True
        generation = self._generation

        def done(response):
            if generation != self._generation or not self.active:
                return
            self._renewing = False
            try:
                status, data = _response_data(response)
                if status == 200:
                    _exact(data, ("lease",), where="lease renewal response")
                    renewed = self._owned_grant(data["lease"])
                    if renewed.lease_id != lease.lease_id:
                        raise LiveProtocolError(
                            "lease renewal returned another lease")
                    current = self._lease
                    if current is not None and current.lease_id == lease.lease_id:
                        # Canonical UTC strings sort chronologically; never
                        # replace a later commit-renewal with an older reply.
                        if renewed.expires_at >= current.expires_at:
                            self._lease = renewed
                    self._idle_timer.start(_IDLE_RELEASE_MS)
                    return
                if status == 409 and data.get("error") == "stale_live_lease":
                    if self._inflight is None:
                        self._lease = None
                    else:
                        self._idle_timer.start(_POLL_INTERVAL_MS)
                    return
                if status == 0 or status >= 500:
                    self._idle_timer.start(_POLL_INTERVAL_MS)
                    return
                raise LiveProtocolError("lease renewal was rejected")
            except (LiveProtocolError, TypeError, ValueError) as exc:
                self._fatal("Invalid lease-renewal response: %s" % exc)

        try:
            self.transport.mutate_live_lease(
                self._project_id, self._document_id, "renew",
                self._lease_mutation_body(lease), done,
                group=self._network_group)
        except Exception as exc:
            self._renewing = False
            self._idle_timer.start(_POLL_INTERVAL_MS)
            self._status("Lease renewal will retry: %s" % exc)

    # -- operation submission / replay ---------------------------------

    def _submit(self, intent):
        lease = self._lease
        if lease is None or not self._lease_covers(lease, intent.region):
            self._intent_queue.clear()
            self._status("Live edit lost its editing lease and was not applied.")
            return
        try:
            if intent.kind == "flow":
                operation = self._live.prepare_flow_splice(
                    region=intent.region, delete_atom_ids=intent.deleted,
                    glyphs=intent.glyphs, lease=lease.to_ref())
            elif intent.kind == "atom":
                operation = self._live.prepare_atom_replace(
                    identifier=intent.atom_id, glyph=intent.glyphs[0],
                    lease=lease.to_ref())
            else:
                raise LiveProtocolError("unknown local live intent")
        except (LiveDocumentError, LiveProtocolError, ValueError, TypeError) as exc:
            self._intent_queue.clear()
            self._status("Live edit could not be prepared: %s" % exc)
            return
        self._inflight = operation, intent
        self._commit_inflight()

    def _commit_inflight(self):
        if not self.active or self._inflight is None:
            return
        operation, _intent = self._inflight
        generation = self._generation
        body = {"wire": "monolith.live.batch", "version": 1,
                "operations": [operation.to_dict()]}

        def done(response):
            if generation == self._generation and self.active:
                self._commit_response(response, operation)

        try:
            self.transport.commit_live_operations(
                self._project_id, self._document_id, body, done,
                group=self._network_group)
        except Exception:
            self._retry_timer.start(_POLL_INTERVAL_MS)

    def _retry_inflight(self):
        if self.active and self._inflight is not None:
            self._commit_inflight()

    def _commit_response(self, response, submitted):
        current = self._inflight
        if current is None or current[0].op_id != submitted.op_id:
            return
        intent = current[1]
        try:
            status, data = _response_data(response)
        except (LiveProtocolError, TypeError, ValueError) as exc:
            self._inflight = None
            self._intent_queue.clear()
            self._fatal("Invalid live commit response: %s" % exc)
            return
        if status == 0 or status >= 500:
            self._retry_timer.start(_POLL_INTERVAL_MS)
            self._set_state("syncing", "Confirming the live edit…")
            return
        if status == 409:
            error = data.get("error")
            self._inflight = None
            if error == "stale_live_epoch":
                self._intent_queue.clear()
                self.stop("The shared checkpoint changed. Reopen Live to continue.", release=False)
            elif error == "stale_live_sequence":
                self._retry_after_catchup = intent
                self._set_state(
                    "syncing", "Another edit arrived first. Catching up; "
                    "your unchanged line edit will be safely replanned.")
                self._catch_up()
            elif error == "stale_live_lease":
                self._intent_queue.clear()
                self._lease = None
                self._status("The editing turn ended before confirmation. The edit was not applied.")
            else:
                self._intent_queue.clear()
                self._fatal("The live service rejected the operation.")
            return
        if status not in (200, 201):
            self._inflight = None
            self._fatal("The live service returned an invalid commit response.")
            return
        try:
            _exact(data, (
                "wire", "version", "epoch", "head_server_seq",
                "operations", "leases",
            ), where="live commit response")
            if (data["wire"] != "monolith.live.commit"
                    or type(data["version"]) is not int
                    or data["version"] != 1):
                raise LiveProtocolError("unsupported live commit response")
            if not _same_epoch(data["epoch"], self._live.epoch):
                raise LiveProtocolError("commit response changed epoch")
            head = _safe_sequence(data["head_server_seq"], where="head_server_seq")
            if not isinstance(data["operations"], list) or not data["operations"]:
                raise LiveProtocolError("commit response contains no operations")
            operations = [LiveOperation.from_dict(item)
                          for item in data["operations"]]
            if not any(item.op_id == submitted.op_id for item in operations):
                raise LiveProtocolError("commit response omitted submitted operation")
            if not isinstance(data["leases"], list):
                raise LiveProtocolError("commit leases must be an array")
            renewed = [self._owned_grant(item) for item in data["leases"]]
            operation_lease_ids = {
                item.lease.lease_id for item in operations
            }
            if (len({item.lease_id for item in renewed}) != len(renewed)
                    or any(item.lease_id not in operation_lease_ids
                           for item in renewed)):
                raise LiveProtocolError("commit returned unrelated leases")
            self._apply_operations(operations)
            for lease in renewed:
                if lease.lease_id == getattr(self._lease, "lease_id", None):
                    self._lease = lease
            self._head_hint = max(self._head_hint, head)
        except (LiveDocumentError, LiveProtocolError, TypeError, ValueError) as exc:
            self._inflight = None
            self._fatal("Live commit verification failed: %s" % exc)
            return
        self._inflight = None
        self._idle_timer.start(_IDLE_RELEASE_MS)
        self._set_state("live" if self._can_write else "read_only",
                        "Live edit confirmed.")
        self._drain_intents()

    def _drain_intents(self):
        if not self.active or self._inflight is not None or not self._intent_queue:
            return
        name, kwargs = self._intent_queue.popleft()
        QTimer.singleShot(
            0, self,
            lambda: self.active and self._begin_intent(name, kwargs))

    def _intent_still_current(self, intent):
        """Confirm a stale-base intent still names the user's same target."""
        try:
            live, doc = self._live, self.context.document
            if intent.kind == "atom":
                return live.atom_region(intent.atom_id) == intent.region
            selection = doc.selection
            region_type = intent.region.get("type")
            if region_type == "flow_gap" and not intent.deleted:
                return (not selection.active
                        and live.flow_gap_at(doc.active_idx, doc.caret)
                        == intent.region)
            if selection.active:
                start, end = selection.normalized()
                current = live.flow_span_at(selection.page_idx, start, end)
                return (current == intent.region
                        and live.atom_ids_in_region(current) == intent.deleted)
            start, end = live.region_bounds(intent.region)
            position = live.global_position(doc.active_idx, doc.caret)
            if intent.name == "BACKSPACE":
                caret_matches = position == end
            elif intent.name == "DELETE_FORWARD":
                caret_matches = position == start
            else:
                caret_matches = intent.fingerprint == self._fingerprint()
            return (caret_matches
                    and live.atom_ids_in_region(intent.region) == intent.deleted)
        except (LiveDocumentError, LiveProtocolError, ValueError, IndexError):
            return False

    def _retry_caught_up_intent(self):
        intent, self._retry_after_catchup = self._retry_after_catchup, None
        if intent is None:
            self._drain_intents()
            return
        if not self._intent_still_current(intent):
            self._intent_queue.clear()
            self._status(
                "The edit target changed during catch-up, so the attempted "
                "input was not reapplied.")
            return
        if self._has_remote_conflict(intent.region):
            self._intent_queue.clear()
            self._status(
                "Another editor now holds that line; the attempted input was "
                "not reapplied.")
            return
        if (self._lease is not None
                and _expires_monotonic(self._lease) <= time.monotonic()):
            self._lease = None
        self._begin_prepared_intent(intent)

    def _apply_operations(self, operations):
        inflight = self._inflight
        own_op_id = inflight[0].op_id if inflight is not None else None
        result = self._live.receive_batch_authoritative(operations)
        if result.quarantined:
            count = len(result.quarantined)
            sequences = ", ".join(
                str(item.server_seq) for item in result.quarantined[:4])
            if count > 4:
                sequences += ", …"
            self._quarantine_warning = (
                "Security warning: %d authoritative live operation%s "
                "(sequence%s %s) failed deterministic semantic validation "
                "and was quarantined as a shared no-op."
                % (count, "" if count == 1 else "s",
                   "" if count == 1 else "s", sequences))
            self._status(self._quarantine_warning)
        self._refresh_overlays()
        if own_op_id is not None and own_op_id in result.applied_op_ids:
            page_view = getattr(self.context, "page_view", None)
            arm_caret = getattr(page_view, "arm_document_caret", None)
            if callable(arm_caret):
                arm_caret()
        repaint = getattr(self.context, "repaint", None)
        if callable(repaint):
            repaint()

    # -- durable catch-up / room hints ---------------------------------

    def _refresh_open_snapshot(self):
        """Revalidate authority and replace quiet lease state after reconnect."""
        if not self.active or not self._connected or self._reopening:
            return
        self._reopening = True
        generation = self._generation

        def done(response):
            if generation != self._generation or not self.active:
                return
            self._reopening = False
            try:
                opened = validate_open_response(
                    response, project_id=self._project_id,
                    document_id=self._document_id, epoch=self._live.epoch)
                if opened["head_server_seq"] < self._live.applied_server_seq:
                    raise LiveProtocolError(
                        "live open head moved behind the applied sequence")
            except (LiveProtocolError, TypeError, ValueError) as exc:
                self._fatal("Live reconnect verification failed: %s" % exc)
                return
            leases = {lease.lease_id: lease for lease in opened["leases"]}
            # The parsed collection is complete and context-bound before the
            # visible map changes, so overlays never observe a partial snapshot.
            self._remote_leases = leases
            self._can_write = opened["can_write"]
            self._lease_ttl_ms = opened["lease_ttl_ms"]
            self._head_hint = opened["head_server_seq"]
            self._refresh_overlays()
            if self._live.applied_server_seq < self._head_hint:
                self._catch_up()
            else:
                self._set_state(
                    "live" if self._can_write else "read_only",
                    "Live editing reconnected." if self._can_write else
                    "Live document reconnected read-only.")
                self._drain_intents()

        try:
            self.transport.open_live_document(
                self._project_id, self._document_id,
                self._live.epoch.to_dict(), done, group=self._network_group)
        except Exception as exc:
            self._reopening = False
            self._fatal("Live reconnect could not reopen the document: %s" % exc)

    def _catch_up(self):
        if (not self.active or not self._connected or self._reopening
                or self._fetching):
            return
        self._fetching = True
        after, generation = self._live.applied_server_seq, self._generation

        def done(response):
            if generation != self._generation or not self.active:
                return
            self._fetching = False
            self._catch_up_response(response, after)

        try:
            self.transport.fetch_live_operations(
                self._project_id, self._document_id,
                self._live.epoch.to_dict(), after, done,
                group=self._network_group)
        except Exception as exc:
            self._fetching = False
            self._status("Live catch-up will retry: %s" % exc)

    def _catch_up_response(self, response, requested_after):
        try:
            status, data = _response_data(response)
        except (LiveProtocolError, TypeError, ValueError) as exc:
            self._fatal("Invalid live catch-up response: %s" % exc)
            return
        if status == 409 and data.get("error") == "stale_live_epoch":
            self.stop("The shared checkpoint changed. Reopen Live to continue.", release=False)
            return
        if status == 0 or status >= 500:
            self._set_state("syncing", "Live catch-up interrupted; retrying…")
            return
        if status != 200:
            self._fatal("Live catch-up was not authorized.")
            return
        try:
            _exact(data, (
                "wire", "version", "project_id", "document_id", "epoch",
                "after", "head_server_seq", "can_write", "more", "operations",
            ), where="live operation page")
            if (data["wire"] != "monolith.live.page"
                    or type(data["version"]) is not int
                    or data["version"] != 1):
                raise LiveProtocolError("unsupported live operation page")
            after = _safe_sequence(data["after"], where="after")
            if (data["project_id"] != self._project_id
                    or data["document_id"] != self._document_id
                    or not _same_epoch(data["epoch"], self._live.epoch)
                    or after != requested_after):
                raise LiveProtocolError("live operation page changed context")
            head = _safe_sequence(data["head_server_seq"], where="head_server_seq")
            if type(data["can_write"]) is not bool or type(data["more"]) is not bool:
                raise LiveProtocolError("live operation page flags are invalid")
            if not isinstance(data["operations"], list):
                raise LiveProtocolError("live operations must be an array")
            self._apply_operations(
                [LiveOperation.from_dict(item) for item in data["operations"]])
            self._can_write = data["can_write"]
            self._head_hint = max(self._head_hint, head)
            if data["more"]:
                if self._live.applied_server_seq <= requested_after:
                    raise LiveProtocolError("live operation page made no progress")
                self._catch_up()
                return
            if self._live.applied_server_seq < head:
                raise LiveProtocolError("live operation page ended before its head")
        except (LiveDocumentError, LiveProtocolError, TypeError, ValueError) as exc:
            self._fatal("Live catch-up verification failed: %s" % exc)
            return
        self._set_state(
            "live" if self._can_write else "read_only",
            "Live editing is current." if self._can_write else
            "Live document is current and read-only.")
        self._retry_caught_up_intent()

    def _poll(self):
        if self.active:
            self._prune_remote_leases()
            if self._connected and not self._reopening and not self._fetching:
                self._catch_up()

    def _live_refresh(self, document_id, epoch, head_server_seq):
        if (not self.active or document_id != self._document_id
                or not _same_epoch(epoch, self._live.epoch)):
            return
        try:
            sequence = _safe_sequence(
                head_server_seq, where="head_server_seq")
        except (LiveProtocolError, TypeError, ValueError) as exc:
            self._fatal("Invalid live refresh hint: %s" % exc)
            return
        self._head_hint = max(self._head_hint, sequence)
        if self._live.applied_server_seq < self._head_hint:
            self._catch_up()

    def _live_reset(self, document_id, epoch, head_server_seq):
        if not self.active or document_id != self._document_id:
            return
        if not _same_epoch(epoch, self._live.epoch):
            self.stop("A new shared checkpoint is available. Reopen Live to continue.", release=False)
        else:
            try:
                sequence = _safe_sequence(
                    head_server_seq, where="head_server_seq")
            except (LiveProtocolError, TypeError, ValueError) as exc:
                self._fatal("Invalid live reset hint: %s" % exc)
                return
            if self._live.applied_server_seq < sequence:
                self._catch_up()

    def _live_lease_notice(self, value):
        if not self.active:
            return
        token = value.get("token", _MISSING) if isinstance(value, dict) else _MISSING
        if token is not None:
            # Project-room sockets are actor-scoped, not window/request-scoped.
            # A capability on this channel would be shared with every window
            # for the account. Only the callback for this controller's exact
            # authenticated REST request may install a token-bearing grant.
            self._fatal("The room exposed a lease capability on an advisory channel.")
            return
        try:
            if not isinstance(value, dict) or token is not None:
                raise LiveProtocolError("room lease notice is malformed")
            lease = LiveLeaseGrant.from_notice_dict(value)
            if (lease.project_id != self._project_id
                    or lease.document_id != self._document_id
                    or lease.epoch != self._live.epoch):
                return
        except (LiveProtocolError, TypeError, ValueError):
            self._fatal("The room sent an invalid live lease notice.")
            return
        if lease.lease_id == getattr(self._lease, "lease_id", None):
            if lease.status not in ("granted", "renewed"):
                self._lease = None
                self._idle_timer.stop()
            self._remote_leases.pop(lease.lease_id, None)
            self._refresh_overlays()
            return
        if lease.status in ("granted", "renewed"):
            self._remote_leases[lease.lease_id] = lease
        else:
            self._remote_leases.pop(lease.lease_id, None)
        self._refresh_overlays()

    def _prune_remote_leases(self):
        now = time.monotonic()
        expired = [identifier for identifier, lease in self._remote_leases.items()
                   if _expires_monotonic(lease) <= now]
        for identifier in expired:
            self._remote_leases.pop(identifier, None)
        if expired:
            self._refresh_overlays()

    # -- presentation / lifecycle -------------------------------------

    def _refresh_overlays(self):
        page_view = getattr(self.context, "page_view", None)
        setter = getattr(page_view, "set_live_lock_spans", None)
        if not callable(setter) or self._live is None:
            return
        mapping, stale = {}, []
        # A snapshot at a nonzero head may name atoms/lines introduced by the
        # operations we are still fetching. Absence is not proof of staleness
        # until the local sidecar has reached the advertised head.
        defer_unprojectable = (
            self.state == "syncing" or self._fetching or self._reopening
            or self._live.applied_server_seq < self._head_hint)
        for identifier, lease in self._remote_leases.items():
            try:
                atom_scope = lease.region.get("type") == "atom"
                spans = (self._live.overlay_spans(lease.region) if atom_scope
                         else self._live.line_overlay_spans(lease.region))
            except (LiveDocumentError, LiveProtocolError, ValueError, IndexError):
                if not defer_unprojectable:
                    stale.append(identifier)
                continue
            label = ("Another window" if lease.holder_actor_id == self._actor_id
                     else "Editor %s" % lease.holder_actor_id[:8])
            for page_idx, start, end in spans:
                page = self.context.document.page_at(page_idx)
                mapping.setdefault(page, []).append(
                    (start, end, label, "atom" if atom_scope else "line"))
        for identifier in stale:
            self._remote_leases.pop(identifier, None)
        setter(mapping)

    def _clear_overlays(self):
        clear = getattr(getattr(self.context, "page_view", None),
                        "clear_live_lock_spans", None)
        if callable(clear):
            clear()

    def _session_changed(self):
        if not self.active:
            return
        state = getattr(self.session, "state", None)
        project = getattr(self.session, "project", None)
        project_id = project.get("id") if isinstance(project, dict) else None
        document_id = getattr(self.session, "document_id", None)
        if project_id != self._project_id or document_id != self._document_id:
            self.stop("The active shared document changed.")
            return
        if state in ("joining", "reconnecting"):
            if self._connected:
                self._generation += 1
                group, self._network_group = self._network_group, object()
                if group is not None:
                    try:
                        self.transport.cancel(group)
                    except Exception:
                        pass
            self._lease = None
            self._wait_request = None
            self._pending_after_grant = None
            self._authority_buffering = False
            self._release_pending = None
            self._renewing = False
            self._inflight = None
            self._retry_after_catchup = None
            self._intent_queue.clear()
            self._fetching = False
            self._reopening = False
            self._connected = False
            self._idle_timer.stop()
            self._wait_timer.stop()
            self._retry_timer.stop()
            self._set_state("syncing", "Project room reconnecting; edits are paused.")
        elif state != "joined":
            self.stop("The project room was left.")
        elif getattr(self.transport, "room_live", False) is not True:
            self.stop(
                "This room supports chat and revisions but not real-time editing.",
                release=False)
        else:
            if not self._connected:
                self._connected = True
                self._set_state(
                    "syncing", "Project room reconnected; refreshing live locks…")
                self._refresh_open_snapshot()
            else:
                self._catch_up()

    def _dependency_available(self, digest):
        repository = getattr(self.context, "_asset_repository", None)
        if repository is None:
            return False
        checker = getattr(repository, "contains", None)
        if callable(checker):
            try:
                key = digest[7:] if isinstance(digest, str) \
                    and digest.startswith("sha256:") else digest
                return bool(checker(key))
            except Exception:
                return False
        return False

    def _status(self, message):
        self.message = str(message)
        if (self._quarantine_warning
                and self._quarantine_warning not in self.message):
            self.message += " " + self._quarantine_warning
        status = getattr(self.context, "status", None)
        if callable(status):
            status(self.message)
        self.changed.emit()

    def _set_state(self, state, message):
        self.state = state
        self._status(message)

    def _fatal(self, message):
        # Fatal protocol/network failure does not invalidate authority at the
        # service. Best-effort cleanup must be issued before stop increments
        # the generation and cancels this controller's network group. Epoch
        # reset paths call stop(..., release=False) directly instead.
        self.stop(message, release=True)


__all__ = [
    "INLINE_ATOM_COMMANDS", "LiveCollaborationController",
    "validate_open_response",
]

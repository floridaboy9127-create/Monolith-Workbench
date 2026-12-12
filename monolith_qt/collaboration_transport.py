"""Network resources for an explicitly opened desktop collaboration session."""

import json
import os
import re
import secrets
from dataclasses import dataclass

from PySide6.QtCore import (
    QByteArray, QDateTime, QFile, QIODevice, QObject, QTimer, QUrl,
    QUrlQuery, Signal,
)
from PySide6.QtGui import QDesktopServices
from PySide6.QtNetwork import (
    QHostAddress, QNetworkAccessManager, QNetworkReply, QNetworkRequest,
)
from PySide6.QtNetworkAuth import QOAuth2AuthorizationCodeFlow, QOAuthHttpServerReplyHandler
from PySide6.QtWebSockets import QWebSocket, QWebSocketHandshakeOptions

from .collaboration_download import DownloadSink


_ROOM_PROTOCOL_V2 = "monolith-room-v2"
_ROOM_PROTOCOL_V1 = "monolith-room-v1"
# Room-v2 lease notices may carry the protocol maximum of 4096 logical line
# identifiers.  One MiB bounds that valid envelope while remaining far below
# the REST operation-page bound.
_ROOM_MESSAGE_LIMIT = 1024 * 1024
_LIVE_REQUEST_LIMIT = 2 * 1024 * 1024
_LIVE_RESPONSE_LIMIT = 17 * 1024 * 1024
_SAFE_INTEGER_MAX = 9_007_199_254_740_991
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")


def _room_epoch(value):
    """A strict immutable-checkpoint epoch from a v2 room hint, or None."""
    from .collaboration_protocol import is_id

    if not isinstance(value, dict) or set(value) != {
            "checkpoint_id", "checkpoint_digest"}:
        return None
    checkpoint = value.get("checkpoint_id")
    digest = value.get("checkpoint_digest")
    if not is_id(checkpoint) or not isinstance(digest, str) or _SHA256.fullmatch(digest) is None:
        return None
    return {"checkpoint_id": checkpoint, "checkpoint_digest": digest}


def _server_sequence(value):
    return (value if type(value) is int and 0 <= value <= _SAFE_INTEGER_MAX
            else None)


def _launch_system_browser(url):
    """Hand the intact OAuth URL to the platform's registered browser."""
    return QDesktopServices.openUrl(QUrl(url))


@dataclass(frozen=True)
class CollaborationConfig:
    origin: str
    issuer: str
    client_id: str
    callback_port: int
    connection: str = ""

    @classmethod
    def from_environment(cls):
        return cls.from_settings(os.environ)

    @classmethod
    def from_settings(cls, settings):
        values = [settings.get("MONOLITH_COLLAB_" + key, "") for key in
                  ("ORIGIN", "ISSUER", "CLIENT_ID", "CALLBACK_PORT")]
        connection = settings.get("MONOLITH_COLLAB_CONNECTION", "")
        if not any(values) and not connection:
            return None
        if not all(values):
            raise ValueError("Collaboration sign-in configuration is incomplete.")
        return cls._validated(*values, connection)

    @classmethod
    def staging_pilot(cls):
        """Public OAuth settings for the explicitly labeled staging connection."""
        return cls._validated(
            "https://monolith-collab-staging-f4eaa09d.monolith-collaboration-staging-tools.workers.dev",
            "https://dev-hwz6u1sqdfdxigtw.us.auth0.com",
            "bi0kXg7NPXa45dDUfhJLQpgzmCWhLfLf",
            "38763",
            "email",
        )

    @classmethod
    def _validated(cls, origin, issuer, client_id, port, connection):
        for value in (origin, issuer):
            url = QUrl(value, QUrl.ParsingMode.StrictMode)
            if (not url.isValid() or url.scheme() != "https" or not url.host()
                    or url.authority().find("@") != -1 or url.path() not in ("", "/")
                    or url.hasQuery() or url.hasFragment()):
                raise ValueError("Collaboration requires configured HTTPS origins.")
        if (not client_id or len(port) > 5 or not port.isascii()
                or not port.isdecimal() or not 0 < int(port) < 65536):
            raise ValueError("Collaboration sign-in configuration is incomplete.")
        return cls(origin.rstrip("/"), issuer.rstrip("/"), client_id, int(port), connection)


@dataclass(frozen=True)
class Response:
    status: int
    data: dict

    @property
    def ok(self):
        return 200 <= self.status < 300


class CollaborationTransport(QObject):
    room_opened = Signal()
    room_closed = Signal(int)
    room_refresh = Signal()
    live_refresh = Signal(str, object, int)
    live_reset = Signal(str, object, int)
    live_lease = Signal(object)
    room_pong = Signal()
    sign_in_expired = Signal()

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self._config = config
        self._network = QNetworkAccessManager(self)
        self._network.setRedirectPolicy(QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        self._network.setTransferTimeout(30_000)
        self._replies = {}
        self._token = ""
        self._oauth = None
        self._callback = None
        self._sign_in_done = None
        self._browser_flow = None
        self._socket = None
        self._room_generation = 0
        self.room_timeline = False
        self.room_live = False
        self.room_protocol = ""
        self._auth_timer = QTimer(self, singleShot=True)
        self._auth_timer.timeout.connect(self._sign_in_timeout)
        self._auth_timer_flow = None
        self._expiry = QTimer(self, singleShot=True)
        self._expiry.timeout.connect(self.sign_in_expired)

    def sign_in(self, done):
        if self._oauth is not None or self._token:
            raise RuntimeError("A collaboration sign-in is already active.")
        flow = self._oauth = QOAuth2AuthorizationCodeFlow(self)
        flow.setNetworkAccessManager(self._network)
        flow.setAuthorizationUrl(QUrl(self._config.issuer + "/authorize"))
        flow.setTokenUrl(QUrl(self._config.issuer + "/oauth/token"))
        flow.setClientIdentifier(self._config.client_id)
        flow.setState(secrets.token_urlsafe(32))
        flow.setRequestedScopeTokens({QByteArray(b"openid"), QByteArray(b"email")})
        flow.setPkceMethod(QOAuth2AuthorizationCodeFlow.PkceMethod.S256)
        flow.setAutoRefresh(False)
        handler = self._callback = QOAuthHttpServerReplyHandler(
            QHostAddress.SpecialAddress.LocalHost, self._config.callback_port, flow)
        handler.setCallbackHost("127.0.0.1")
        handler.setCallbackPath("/callback")
        handler.setCallbackText("Return to Monolith Workbench to see your sign-in result.")
        flow.setReplyHandler(handler)
        self._sign_in_done = done
        if not handler.isListening():
            self._end_sign_in("The sign-in port is in use. Close any other sign-in and try again.")
            return
        flow.authorizeWithBrowser.connect(
            lambda url, active=flow: self._queue_authorization(active, url))
        flow.granted.connect(lambda active=flow: self._granted(active))
        flow.requestFailed.connect(
            lambda *_, active=flow: self._oauth_failed(active))
        self._auth_timer_flow = flow
        self._auth_timer.start(300_000)
        flow.grant()

    def _queue_authorization(self, flow, url):
        if self._oauth is not flow or self._browser_flow is flow:
            return
        self._browser_flow = flow
        url = QUrl(url)
        query = QUrlQuery(url)
        query.addQueryItem("audience", self._config.origin)
        query.addQueryItem("prompt", "login")
        if self._config.connection:
            query.addQueryItem("connection", self._config.connection)
        url.setQuery(query)
        QTimer.singleShot(0, lambda: self._open_authorization(flow, url))

    def _open_authorization(self, flow, url):
        if self._oauth is not flow:
            return
        if not _launch_system_browser(url) and self._oauth is flow:
            self._end_sign_in("The system browser could not be opened.")

    def _granted(self, flow):
        if self._oauth is not flow:
            return
        expiry = flow.expirationAt()
        if not flow.token() or not expiry.isValid():
            self._end_sign_in("Sign-in returned no usable session.")
            return
        remaining = QDateTime.currentDateTimeUtc().msecsTo(expiry)
        if remaining <= 0:
            self._end_sign_in("Sign-in expired.")
            return
        self._token = flow.token()
        self._expiry.start(min(remaining, 3_600_000))
        self._end_sign_in(None)

    def _oauth_failed(self, flow):
        if self._oauth is flow:
            self._end_sign_in("Sign-in could not be verified.")

    def _sign_in_timeout(self):
        flow = self._auth_timer_flow
        if flow is not None and self._oauth is flow:
            self._end_sign_in("Sign-in timed out.")

    def _end_sign_in(self, error, *, notify=True):
        done, self._sign_in_done = self._sign_in_done, None
        flow, self._oauth = self._oauth, None
        self._browser_flow = None
        self._auth_timer_flow = None
        self._auth_timer.stop()
        if flow is not None:
            if self._callback is not None:
                self._callback.close()
            self._callback = None
            flow.deleteLater()
        if error:
            # During sign-in the OAuth exchange is the only network request.
            for reply in self._network.findChildren(QNetworkReply):
                if reply.isRunning():
                    reply.abort()
        if done is not None and notify:
            done(error)

    def _api_request(self, path, accept):
        if not self._token or not path.startswith("/v1/"):
            raise RuntimeError("Collaboration requires an active sign-in and API route.")
        url = QUrl(self._config.origin + path, QUrl.ParsingMode.StrictMode)
        request = QNetworkRequest(url)
        request.setRawHeader(b"Authorization", b"Bearer " + self._token.encode("ascii"))
        request.setRawHeader(b"Accept", accept)
        request.setAttribute(QNetworkRequest.Attribute.CookieLoadControlAttribute,
                             QNetworkRequest.LoadControl.Manual)
        request.setAttribute(QNetworkRequest.Attribute.CookieSaveControlAttribute,
                             QNetworkRequest.LoadControl.Manual)
        return request

    def request(self, method, path, done, *, body=None, staged=None, group=None,
                request_limit=65_536, response_limit=65_536):
        if (type(request_limit) is not int or not 1 <= request_limit <= _LIVE_REQUEST_LIMIT
                or type(response_limit) is not int
                or not 1 <= response_limit <= _LIVE_RESPONSE_LIMIT):
            raise ValueError("collaboration request limits are invalid")
        request = self._api_request(path, b"application/json")
        file = None
        if staged is not None:
            file = QFile(os.fspath(staged.path))
            if not file.open(QIODevice.OpenModeFlag.ReadOnly) or file.size() != staged.byte_length:
                file.close()
                done(Response(0, {"error": "staged_file_unavailable"}))
                return
            request.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader,
                              "application/octet-stream")
            request.setHeader(QNetworkRequest.KnownHeaders.ContentLengthHeader, staged.byte_length)
            request.setRawHeader(b"X-Content-SHA256", staged.sha256.encode("ascii"))
            request.setAttribute(QNetworkRequest.Attribute.DoNotBufferUploadDataAttribute, True)
            reply = self._network.put(request, file)
        elif method == "GET":
            reply = self._network.get(request)
        else:
            payload = (b"" if body is None else
                       json.dumps(body, ensure_ascii=False, separators=(",", ":"),
                                  allow_nan=False).encode("utf-8"))
            if len(payload) > request_limit:
                done(Response(0, {"error": "request_too_large"}))
                return
            request.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader, "application/json")
            reply = self._network.sendCustomRequest(request, method.encode("ascii"), payload)

        deadline = QTimer(reply, singleShot=True)
        reply.setReadBufferSize(response_limit + 1)
        self._replies[reply] = (file, group)
        data = bytearray()

        def read():
            remaining = response_limit + 1 - len(data)
            if remaining > 0:
                data.extend(bytes(reply.read(remaining)))
            if len(data) > response_limit and reply.isRunning():
                reply.abort()

        def finished():
            if reply not in self._replies:
                return
            self._replies.pop(reply)
            deadline.stop()
            read()
            if file is not None:
                file.close()
            status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute) or 0
            # A read or TLS failure after response headers can leave a partial body.
            if status < 400 and reply.error() != QNetworkReply.NetworkError.NoError:
                status = 0
            reply.deleteLater()
            try:
                result = json.loads(data) if data else {}
                if not isinstance(result, dict) or len(data) > response_limit:
                    raise ValueError("Invalid API response")
            except (ValueError, UnicodeError, RecursionError):
                done(Response(0, {"error": "invalid_response"}))
            else:
                done(Response(status, result))

        reply.readyRead.connect(read)
        reply.finished.connect(finished)
        deadline.timeout.connect(reply.abort)
        deadline.start(45_000)

    def download_revision(self, path, manifest, done, *, group):
        request = self._api_request(path, b"application/octet-stream")
        request.setRawHeader(b"Accept-Encoding", b"identity")
        request.setAttribute(QNetworkRequest.Attribute.CacheLoadControlAttribute,
                             QNetworkRequest.CacheLoadControl.AlwaysNetwork)
        request.setAttribute(QNetworkRequest.Attribute.CacheSaveControlAttribute, False)
        sink = DownloadSink(manifest)
        try:
            reply = self._network.get(request)
        except BaseException:
            sink.close()
            raise
        self._replies[reply] = (sink, group)
        reply.setReadBufferSize(131_072)
        deadline = QTimer(reply, singleShot=True)
        error = ""

        def status():
            return reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute) or 0

        def header(name):
            return bytes(reply.rawHeader(name)).lower()

        def read():
            nonlocal error
            if error or status() != 200:
                return
            cache_directives = {part.strip() for part in header("Cache-Control").split(b",")}
            if (header("Content-Length") != str(manifest.byte_length).encode("ascii")
                    or bytes(reply.rawHeader("X-Content-SHA256")) != manifest.sha256.encode("ascii")
                    or header("Content-Type") != b"application/octet-stream"
                    or header("Content-Encoding") not in (b"", b"identity")
                    or b"no-store" not in cache_directives):
                error = "The revision response did not match its transfer metadata."
            else:
                try:
                    while reply.bytesAvailable():
                        chunk = bytes(reply.read(min(65_536, sink.remaining + 1)))
                        if not chunk:
                            break
                        sink.write(chunk)
                except (OSError, ValueError) as exc:
                    error = str(exc)
            if error and reply.isRunning():
                reply.abort()

        def finished():
            if self._replies.pop(reply, None) is None:
                return
            deadline.stop()
            verified = None
            try:
                read()
                code = status()
                if error:
                    message = error
                elif code in (401, 403, 404):
                    message = "This revision is no longer available to this account."
                elif code != 200 or reply.error() != QNetworkReply.NetworkError.NoError:
                    message = "The revision transfer did not complete."
                else:
                    verified = sink.finish()
                    message = ""
            except (OSError, ValueError) as exc:
                code, message = 0, str(exc)
            finally:
                sink.close()
                reply.deleteLater()
            done(verified, message, code)

        reply.readyRead.connect(read)
        reply.finished.connect(finished)
        deadline.timeout.connect(reply.abort)
        deadline.start(45_000)

    @staticmethod
    def _live_path(project, document):
        from .collaboration_protocol import is_id

        if not is_id(project) or not is_id(document):
            raise ValueError("live collaboration requires canonical project and document IDs")
        return f"/v1/projects/{project}/documents/{document}/live"

    def open_live_document(self, project, document, epoch, done, *, group=None):
        epoch = _room_epoch(epoch)
        if epoch is None:
            raise ValueError("live collaboration requires a valid checkpoint epoch")
        body = {"wire": "monolith.live.open", "version": 1, "epoch": epoch}
        self.request(
            "POST", self._live_path(project, document) + "/open", done,
            body=body, group=group, request_limit=_LIVE_REQUEST_LIMIT,
            response_limit=_LIVE_RESPONSE_LIMIT)

    def fetch_live_operations(self, project, document, epoch, after, done, *, group=None):
        epoch = _room_epoch(epoch)
        after = _server_sequence(after)
        if epoch is None or after is None:
            raise ValueError("live catch-up requires a valid epoch and sequence")
        path = (self._live_path(project, document) + "/operations?epoch="
                + epoch["checkpoint_id"] + "&after=" + str(after))
        self.request("GET", path, done, group=group,
                     response_limit=_LIVE_RESPONSE_LIMIT)

    def commit_live_operations(self, project, document, batch, done, *, group=None):
        if (not isinstance(batch, dict) or batch.get("wire") != "monolith.live.batch"
                or batch.get("version") != 1):
            raise ValueError("invalid live operation batch")
        self.request("POST", self._live_path(project, document) + "/operations", done,
                     body=batch, group=group, request_limit=_LIVE_REQUEST_LIMIT,
                     response_limit=_LIVE_RESPONSE_LIMIT)

    def mutate_live_lease(self, project, document, action, body, done, *, group=None):
        if action not in ("request", "renew", "release", "cancel"):
            raise ValueError("invalid live lease action")
        if not isinstance(body, dict):
            raise ValueError("invalid live lease body")
        suffix = "/leases" if action == "request" else "/leases/" + action
        self.request(
            "POST", self._live_path(project, document) + suffix, done,
            body=body, group=group, request_limit=_LIVE_REQUEST_LIMIT,
            response_limit=_LIVE_RESPONSE_LIMIT)

    def open_room(self, project):
        if self._socket is not None or not self._token:
            raise RuntimeError("A room requires an active sign-in and no existing socket.")
        url = QUrl(self._config.origin + f"/v1/projects/{project}/room")
        url.setScheme("wss")
        request = QNetworkRequest(url)
        request.setRawHeader(b"Authorization", b"Bearer " + self._token.encode("ascii"))
        self._room_generation += 1
        generation = self._room_generation
        socket = self._socket = QWebSocket(parent=self)
        socket.setMaxAllowedIncomingFrameSize(_ROOM_MESSAGE_LIMIT)
        socket.setMaxAllowedIncomingMessageSize(_ROOM_MESSAGE_LIMIT)
        deadline = QTimer(socket, singleShot=True)

        def active():
            return (self._socket is socket
                    and self._room_generation == generation)

        def lost(code=0):
            if not active():
                return
            self.close_room()
            self.room_closed.emit(code)

        def connected():
            if not active():
                return
            deadline.stop()
            self.room_protocol = socket.subprotocol()
            self.room_live = self.room_protocol == _ROOM_PROTOCOL_V2
            self.room_timeline = self.room_protocol in (
                _ROOM_PROTOCOL_V2, _ROOM_PROTOCOL_V1)
            self.room_opened.emit()

        def text_received(text):
            if not active():
                return
            if self.room_protocol == _ROOM_PROTOCOL_V1 and text == "refresh":
                self.room_refresh.emit()
            elif self.room_protocol == _ROOM_PROTOCOL_V2 and self._room_v2_message(text):
                return
            else:
                lost(1008)

        socket.connected.connect(connected)
        socket.disconnected.connect(lambda: lost(int(socket.closeCode().value)))
        socket.errorOccurred.connect(lambda *_: lost())
        socket.sslErrors.connect(lambda *_: lost(1008))
        socket.textMessageReceived.connect(text_received)
        socket.binaryMessageReceived.connect(lambda *_: lost(1008))
        deadline.timeout.connect(lost)
        deadline.start(15_000)
        options = QWebSocketHandshakeOptions()
        options.setSubprotocols([_ROOM_PROTOCOL_V2, _ROOM_PROTOCOL_V1])
        socket.open(request, options)

    def _room_v2_message(self, text):
        """Validate and emit one bounded room-v2 advisory message."""
        if not isinstance(text, str) or len(text.encode("utf-8")) > _ROOM_MESSAGE_LIMIT:
            return False
        try:
            message = json.loads(text)
        except (ValueError, UnicodeError, RecursionError):
            return False
        if not isinstance(message, dict) or message.get("version") != 2:
            return False
        kind = message.get("type")
        if kind == "room.refresh" and set(message) == {"type", "version"}:
            self.room_refresh.emit()
            return True
        if kind == "room.pong" and set(message) == {"type", "version"}:
            self.room_pong.emit()
            return True
        if kind in ("live.refresh", "live.reset") and set(message) == {
                "type", "version", "document_id", "epoch", "head_server_seq"}:
            from .collaboration_protocol import is_id
            document = message.get("document_id")
            epoch = _room_epoch(message.get("epoch"))
            sequence = _server_sequence(message.get("head_server_seq"))
            if not is_id(document) or epoch is None or sequence is None:
                return False
            signal = self.live_reset if kind == "live.reset" else self.live_refresh
            signal.emit(document, epoch, sequence)
            return True
        if (kind == "live.lease" and set(message) == {"type", "version", "lease"}
                and isinstance(message.get("lease"), dict)):
            self.live_lease.emit(message["lease"])
            return True
        return False

    def ping_room(self):
        """Ask a v2 room socket for an application-level liveness reply."""
        socket = self._socket
        if socket is None or not self.room_live:
            return False
        socket.sendTextMessage("ping")
        return True

    def close_room(self):
        # Invalidate every closure from the current attempt before aborting
        # the socket; Qt may deliver its queued signals after ``abort``.
        self._room_generation += 1
        socket, self._socket = self._socket, None
        self.room_timeline = False
        self.room_live = False
        self.room_protocol = ""
        if socket is not None:
            socket.abort()
            socket.deleteLater()

    def stop(self):
        self.close_room()
        self._expiry.stop()
        self._token = ""
        self.cancel()
        self._end_sign_in("Sign-in cancelled.", notify=False)
        self._network.clearAccessCache()

    def cancel(self, group=None):
        for reply, (file, owner) in list(self._replies.items()):
            if group is not None and owner is not group:
                continue
            self._replies.pop(reply)
            reply.abort()
            if file is not None:
                file.close()
            reply.deleteLater()

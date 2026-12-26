"""Standard-library HTTP adapter for the research desk."""

import errno
import hmac
import json
import os
import re
import socket
import stat
from contextlib import ExitStack
from fcntl import LOCK_EX, LOCK_NB, flock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from math import ceil
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs, unquote, urlsplit

from .desk import Desk, Refusal, missing
from .jobs import encode, owner_id
from .options import catalog
from .report import HTML_POLICY
from .request import RodError, decode_json

_REQUEST_LIMIT = 1024 * 1024
_PUBLIC_RESPONSE_LIMIT = 32 * 1024 * 1024
_RESPONSE_TOO_LARGE = b'{"error":"Response exceeds the desk size limit."}'
_PUBLIC_REQUESTS_PER_MINUTE = 180
_PUBLIC_IDENTITIES_PER_MINUTE = 10_000
_ID = re.compile(r"[a-f0-9]{32}\Z")
_DATA_POLICY = (
    "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
# The checkbox UI: same-origin module scripts and styles only, no inline code.
UI_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
_BROWSER_HEADERS = (
    ("Referrer-Policy", "no-referrer"),
    ("X-Frame-Options", "DENY"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
)
_PUBLIC_HEADERS = (
    ("Strict-Transport-Security", "max-age=31536000"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=()"),
)
_ASSET_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
}
_ASSET = re.compile(r"/static/([a-z][a-z0-9-]*\.(?:css|mjs))\Z")


class _IdentityRateLimit:
    """Process-local, fixed minute windows for authenticated API requests."""

    def __init__(self):
        self._lock = Lock()
        self._window = None
        self._counts = {}

    def retry_after(self, owner):
        """Record an admitted request, or return seconds until the next window."""
        with self._lock:
            now = monotonic()
            window = int(now // 60)
            if window != self._window:
                self._window = window
                self._counts.clear()
            count = self._counts.get(owner, 0)
            if count >= _PUBLIC_REQUESTS_PER_MINUTE or (
                count == 0 and len(self._counts) >= _PUBLIC_IDENTITIES_PER_MINUTE
            ):
                return ceil((window + 1) * 60 - now)
            self._counts[owner] = count + 1
            return None


def ui_asset(path):
    """Return the packaged file name and type for a UI path, or None."""
    if path == "/":
        name = "index.html"
    elif match := _ASSET.fullmatch(path):
        name = match.group(1)
    else:
        return None
    resource = files(__package__).joinpath("static", name)
    if not resource.is_file():
        return None
    return resource, _ASSET_TYPES[name[name.rindex(".") :]]


class ResponseTooLarge(Exception):
    pass


def _check_json_strings(value, remaining):
    # JSONEncoder yields a whole quoted string at once. Check its minimum
    # encoded length before asking the encoder to allocate that chunk.
    if isinstance(value, str):
        minimum = len(value) + 2
        if minimum > remaining:
            raise ResponseTooLarge
        # Non-BMP characters can each produce two six-byte escape sequences.
        if 12 * len(value) + 2 <= remaining:
            return remaining - minimum
        remaining -= 2
        for start in range(0, len(value), 8192):
            remaining -= len(json.dumps(value[start : start + 8192])) - 2
            if remaining < 0:
                raise ResponseTooLarge
    elif isinstance(value, dict):
        for key, item in value.items():
            remaining = _check_json_strings(key, remaining)
            remaining = _check_json_strings(item, remaining)
    elif isinstance(value, (tuple, list)):
        for item in value:
            remaining = _check_json_strings(item, remaining)
    return remaining


def _bounded_body(value, is_json, limit):
    if is_json:
        _check_json_strings(value, limit)
        chunks = json.JSONEncoder(
            allow_nan=False, sort_keys=True, separators=(",", ":")
        ).iterencode(value)
    else:
        chunks = (value,)
    body = bytearray()
    for chunk in chunks:
        if len(chunk) > limit - len(body):
            raise ResponseTooLarge
        for start in range(0, len(chunk), 8192):
            part = chunk[start : start + 8192].encode("utf-8")
            if len(part) > limit - len(body):
                raise ResponseTooLarge
            body.extend(part)
    return body


class DeskHandler(BaseHTTPRequestHandler):
    server_version = "ResearchDesk"
    sys_version = ""

    def log_message(self, *_args):
        pass

    def send_error(self, code, *_args):
        self._reply(code, {"error": "Invalid HTTP request."})

    def _reply(self, status, value, *, content_type="application/json", headers=()):
        is_json = content_type == "application/json"
        try:
            if self.server.rate_limit is not None:
                body = _bounded_body(value, is_json, _PUBLIC_RESPONSE_LIMIT)
            else:
                body = (encode(value) if is_json else value).encode("utf-8")
        except ResponseTooLarge:
            self._send(413, _RESPONSE_TOO_LARGE, "application/json", _DATA_POLICY, ())
            return
        except ValueError:
            return
        policy = HTML_POLICY
        if self.server.rate_limit is not None and content_type != _ASSET_TYPES[".html"]:
            policy = _DATA_POLICY
        self._send(status, body, content_type, policy, headers)

    def _send(self, status, body, content_type, policy, headers):
        public = self.server.rate_limit is not None
        if public and len(body) > _PUBLIC_RESPONSE_LIMIT:
            status, body = 413, _RESPONSE_TOO_LARGE
            content_type, policy, headers = "application/json", _DATA_POLICY, ()
        try:
            self.close_connection = True
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", policy)
            if public or policy == UI_POLICY:
                for name, value in _BROWSER_HEADERS:
                    self.send_header(name, value)
            if public:
                for name, value in _PUBLIC_HEADERS:
                    self.send_header(name, value)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (OSError, ValueError):
            pass

    def _asset(self, asset):
        resource, content_type = asset
        self._send(200, resource.read_bytes(), content_type, UI_POLICY, ())

    def _header(self, name):
        values = self.headers.get_all(name, failobj=[])
        if len(values) > 1:
            raise Refusal(400, "Duplicate HTTP header.")
        return values[0] if values else None

    def _identity(self):
        config = self.server.config
        if config.auth_mode == "single-user":
            return "single-user"
        if config.auth_mode == "proxy-header+secret":
            value = self._header(config.secret_header) or ""
            # BaseHTTPRequestHandler decodes header bytes as Latin-1.
            try:
                supplied = value.encode("latin-1").decode("utf-8").encode("utf-8")
            except UnicodeError:
                supplied = b""
            if not hmac.compare_digest(config.secret, supplied) or not supplied:
                raise Refusal(401, "Proxy authentication required.")
        try:
            value = self._header(config.identity_header) or ""
            identity = value.encode("latin-1").decode("utf-8")
        except UnicodeError:
            identity = ""
        if not 0 < len(identity) <= 512 or any(
            not char.isprintable() or char.isspace() for char in identity
        ):
            raise Refusal(401, "Proxy identity required.")
        return identity

    def _body(self, fetch_site):
        length = self._header("Content-Length") or ""
        if self._header("Transfer-Encoding") is not None or not re.fullmatch(
            r"[0-9]{1,10}", length
        ):
            raise Refusal(400, "A JSON request body is required.")
        size = int(length)
        if not 0 < size <= _REQUEST_LIMIT:
            raise Refusal(413, "Invalid JSON body size.")
        data = self.rfile.read(size)
        if len(data) != size:
            raise Refusal(400, "Incomplete JSON request body.")
        origin = self._header("Origin")
        if fetch_site == "cross-site" or (
            origin not in self.server.config.origins
            if origin is not None
            else fetch_site != "same-origin"
        ):
            raise Refusal(403, "A trusted origin is required.")
        content_type = self._header("Content-Type") or ""
        if content_type.split(";", 1)[0].strip().lower() != "application/json":
            raise Refusal(415, "Use application/json.")
        try:
            body = decode_json(data)
        except (ValueError, RecursionError, OSError):
            body = None
        if not isinstance(body, dict):
            raise Refusal(400, "Provide a JSON object.")
        return body

    def _handle(self):
        try:
            if self.server.address_family == socket.AF_INET:
                host = self._header("Host")
                if host is None or host.lower() not in self.server.allowed_hosts:
                    raise Refusal(403, "A trusted Host is required.")
            route = urlsplit(self.path)
            if route.scheme or route.netloc:
                raise missing()
            if self.command == "GET" and route.path == "/healthz":
                self._reply(200, {"ok": True})
                return
            # The page shell and its code hold no data, so they load before
            # sign-in and show the desk's own refusal from /v1/catalog.
            if self.command == "GET" and (asset := ui_asset(route.path)):
                self._asset(asset)
                return
            identity = self._identity()
            owner = owner_id(identity)
            limiter = self.server.rate_limit
            if limiter is not None and (delay := limiter.retry_after(owner)):
                self._reply(
                    429,
                    {"error": "Desk request rate limit exceeded."},
                    headers=(("Retry-After", str(delay)),),
                )
                return
            user = self.server.desk.authenticate(identity)
            fetch_site = self._header("Sec-Fetch-Site")
            body = (
                self._body(fetch_site)
                if self.command in {"POST", "PATCH", "DELETE"}
                else None
            )
            self._route(route, owner, fetch_site, body, user)
        except Refusal as exc:
            self._reply(exc.status, {"error": str(exc)})
        except RodError as exc:
            self._reply(400, {"error": str(exc)})
        except (KeyError, TypeError, UnicodeError, ValueError):
            self._reply(400, {"error": "Invalid request."})
        except Exception:
            self._reply(500, {"error": "Desk operation failed."})

    def _route(self, route, owner, fetch_site, body, user):
        desk = self.server.desk
        method = self.command
        path = route.path
        if path.startswith("/v1/admin/"):
            resource, _, target = path.removeprefix("/v1/admin/").partition("/")
            login = unquote(target, errors="strict") if target else None
            return self._reply(*desk.administer(user, method, resource, login, body))
        viewer = user is not None and user.role == "viewer"
        viewer_cancel = (
            viewer and method == "POST" and re.fullmatch(r"/v1/runs/[^/]+/cancel", path)
        )
        if (
            viewer
            and not viewer_cancel
            and (
                method != "GET"
                or not (
                    path == "/v1/catalog"
                    or path == "/v1/runs"
                    or path.startswith("/v1/runs/")
                )
            )
        ):
            raise Refusal(403, "This route requires a researcher or admin.")
        if (
            method == "POST"
            and user is not None
            and path in {"/v1/topics", "/v1/plans"}
        ):
            if desk.enroll(user).role == "viewer":
                raise Refusal(403, "This route requires a researcher or admin.")
        if method == "GET":
            if path == "/v1/catalog":
                result = catalog(desk.deployment)
                if user is not None:
                    result["user"] = desk.admin.user_status(user)
                return self._reply(200, result)
            if path == "/v1/runs":
                query = parse_qs(route.query, keep_blank_values=True)
                limit = _page_number(query, "limit", 100, 100)
                before = _page_number(query, "before", 2**63 - 1, 2**63 - 1)
                runs, cursor = desk.runs(
                    None if viewer else owner, fetch_site, limit=limit, before=before
                )
                result = {"runs": runs}
                if cursor is not None:
                    result["next_cursor"] = str(cursor)
                return self._reply(200, result)
        elif method == "POST":
            if path == "/v1/options/evaluate":
                return self._reply(200, desk.evaluate(owner, body, user=user))
            if path == "/v1/topics":
                return self._reply(202, desk.create_topic(owner, body))
            if path == "/v1/keys/check":
                if body.get("provider") in desk.deployment.disabled_providers:
                    raise Refusal(403, "The provider is disabled for this deployment.")
                return self._reply(200, desk.check_key(body, transport=desk.transport))
            if path == "/v1/plans":
                return self._reply(201, desk.make_plan(owner, body))
            if path == "/v1/runs":
                return self._reply(202, desk.launch(owner, body))
            if path == "/v1/runs/recover":
                return self._reply(200, desk.recover_launch(owner, body))
        parts = path.split("/")
        if (
            len(parts) not in (4, 5)
            or parts[:2] != ["", "v1"]
            or not _ID.fullmatch(parts[3])
        ):
            raise missing()
        _, _, resource, identifier, *suffix = parts
        action = suffix[0] if suffix else None
        if resource == "topics":
            if (method, action) == ("GET", None):
                return self._reply(200, desk.topic(owner, identifier, fetch_site))
            if (method, action) == ("POST", "questions"):
                return self._reply(200, desk.freeze_topic(owner, identifier, body))
        if resource == "runs":
            if (method, action) == ("GET", None):
                return self._reply(
                    200, desk.run(owner, identifier, fetch_site, shared_only=viewer)
                )
            if (method, action) == ("POST", "cancel"):
                record = desk.cancel(owner, identifier)
                return self._reply(
                    200, {"state": record["state"]} if viewer else record
                )
            if (method, action) == ("POST", "resume"):
                return self._reply(202, desk.resume(owner, identifier, body))
            if (method, action) == ("PATCH", "sharing"):
                return self._reply(200, desk.share(owner, identifier, body))
            if (method, action) == ("POST", "discard"):
                return self._reply(200, desk.discard(owner, identifier))
            if (method, action) == ("GET", "evidence"):
                return self._reply(
                    200,
                    desk.evidence(owner, identifier, fetch_site, shared_only=viewer),
                )
            if (method, action) == ("GET", "report"):
                format_ = parse_qs(route.query, keep_blank_values=True).get(
                    "format", ["md"]
                )
                if len(format_) != 1 or format_[0] not in {
                    "md",
                    "html",
                    "json",
                    "bundle",
                }:
                    raise Refusal(400, "Choose md, html, json or bundle.")
                bundle = desk.report(owner, identifier, fetch_site, shared_only=viewer)
                kind = format_[0]
                content_type = {
                    "md": "text/markdown; charset=utf-8",
                    "html": "text/html; charset=utf-8",
                }.get(kind, "application/json")
                return self._reply(
                    200,
                    bundle if kind == "bundle" else bundle[kind],
                    content_type=content_type,
                )
        raise missing()

    do_GET = _handle
    do_POST = _handle
    do_PATCH = _handle
    do_DELETE = _handle


class _Server(ThreadingHTTPServer):
    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(15)
        return connection, address

    # HTTP handlers must finish before the shared SQLite connection is closed.
    daemon_threads = False

    def handle_error(self, _request, _address):
        pass


class _UnixServer(_Server):
    address_family = socket.AF_UNIX

    def server_bind(self):
        self.socket.bind(self.server_address)
        self.server_name = "research-desk"
        self.server_port = 0


def _unix_listener(stack, path):
    parent = path.parent.resolve()
    # macOS and Linux may alias their system temp directory. Bind and verify
    # against the resolved parent so the final socket name has one owner.
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = parent.stat()
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise RodError(
            "The desk socket requires a desk-owned directory with mode 0700."
        )
    path = parent / path.name
    fd = os.open(
        parent / f".{path.name}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
    )
    stack.callback(os.close, fd)
    flock(fd, LOCK_EX | LOCK_NB)
    if os.path.lexists(path):
        info = path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
            raise RodError("The configured socket path is occupied.")
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(1)
            try:
                probe.connect(str(path))
            except OSError as exc:
                if exc.errno != errno.ECONNREFUSED:
                    raise
            else:
                raise RodError("The configured socket is already listening.")
        path.unlink()
    server = _UnixServer(str(path), DeskHandler, bind_and_activate=False)
    stack.callback(server.server_close)
    # Startup is single-threaded. Apply the restriction to the bind itself.
    mask = os.umask(0o177)
    try:
        server.server_bind()
    finally:
        os.umask(mask)
    stack.callback(path.unlink, missing_ok=True)
    info = path.lstat()
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise RodError("Could not establish a private desk socket.")
    server.server_activate()
    return server


def _page_number(query, field, default, maximum):
    if field not in query:
        return default
    values = query[field]
    if len(values) == 1 and re.fullmatch(r"[0-9]{1,19}", values[0]):
        value = int(values[0])
        if 1 <= value <= maximum:
            return value
    raise Refusal(400, f"Invalid run listing {field}.")


def listener(config, stack):
    if config.socket is not None:
        try:
            server = _unix_listener(stack, config.socket)
        except OSError:
            raise RodError(
                "Could not open the configured private desk socket."
            ) from None
    else:
        server = stack.enter_context(_Server(("127.0.0.1", config.port), DeskHandler))
        host, port = server.server_address
        server.allowed_hosts = {
            urlsplit(origin).netloc.lower() for origin in config.origins
        }
        server.allowed_hosts.add(f"{host}:{port}")
        if port == 80:
            server.allowed_hosts.add(host)
    server.config = config
    server.rate_limit = (
        _IdentityRateLimit() if config.deployment.profile == "public" else None
    )
    return server


def serve(config):
    with ExitStack() as stack:
        server = listener(config, stack)
        desk = Desk(config)
        try:
            server.desk = desk
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
            desk.close()

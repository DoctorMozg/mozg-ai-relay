"""The local web UI: a 127.0.0.1 HTTP server that relays the user's view and actions to relayd."""

from __future__ import annotations

import hmac
import http.server
import json
import logging
import os
import secrets
import threading
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Protocol
from urllib.parse import parse_qs, urlsplit

from mz_relay.client import peer_cards
from mz_relay.errors import DaemonUnavailable, RelayError
from mz_relay.extensions import PROJECT_EXTENSIONS
from mz_relay.human_decisions import OPERATOR_ACTIONS
from mz_relay.ids import new_id
from mz_relay.managed.archive_data import ARCHIVE_LIMIT
from mz_relay.managed.usage_view import USAGE_PAGE_LIMIT
from mz_relay.protocol import MAX_LINE_BYTES
from mz_relay.roster import MANAGED_PREFIX, NAME_RE

log = logging.getLogger(__name__)

MAX_BODY_BYTES = 65_536
# Base64 plus room for the JSON envelope and operation ID.
RESTORE_BODY_BYTES = 4 * ((ARCHIVE_LIMIT + 2) // 3) + 1024
# Allow expanded team definitions and leave room for the relay envelope and encoded credential.
_MANAGED_BODY_BUDGETS = {"restore": RESTORE_BODY_BYTES, "team_save": MAX_LINE_BYTES - 32 * 1024}
MANAGED_PATH = "/api/managed"
USAGE_PATH = "/api/usage"
WORK_PATH = "/api/work"
DASHBOARD_PATH = "/api/dashboard"
AGENTS_PATH = "/api/agents"
MANAGED_ACTIONS = frozenset(
    {
        "create",
        "team_save",
        "start",
        "pool_configure",
        "pool_list",
        "pool_scale",
        "pool_status",
        "restart",
        "stop",
        "save",
        "export",
        "download",
        "restore",
        "notes_add",
        "notes_add_links",
        "notes_list",
        "notes_delete",
        "profiles",
        "repositories",
        "schedule_create",
        "schedule_pause",
        "schedule_resume",
        "schedule_runs",
        "schedule_retry",
        *OPERATOR_ACTIONS,
    }
)
# A comment line this often keeps proxies and the browser from dropping an idle stream.
KEEPALIVE_S = 15
STATE_LOG_LIMIT = 100
STATE_READ_ATTEMPTS = 3
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
}
ERROR_STATUS = {
    "bad_token": HTTPStatus.FORBIDDEN,
    "conflict": HTTPStatus.CONFLICT,
    "managed_config_invalid": HTTPStatus.FORBIDDEN,
    "managed_setup_required": HTTPStatus.NOT_FOUND,
    "not_found": HTTPStatus.NOT_FOUND,
    "not_held": HTTPStatus.CONFLICT,
    "not_allowed": HTTPStatus.FORBIDDEN,
    "state_unstable": HTTPStatus.SERVICE_UNAVAILABLE,
    "archive_outcome_unknown": HTTPStatus.GATEWAY_TIMEOUT,
    "restore_outcome_unknown": HTTPStatus.GATEWAY_TIMEOUT,
}


class RelayCalls(Protocol):
    def call(
        self, op: str, args: Mapping[str, object], *, timeout_s: float | None = None
    ) -> dict[str, object]: ...
    def close(self) -> None: ...


@dataclass(frozen=True)
class UiConfig:
    """What the server needs: relayd connections, the session token and the static files."""

    connect: Callable[[], RelayCalls]
    token: str
    static: Traversable
    managed: Callable[[str, Mapping[str, object]], dict[str, object]] | None = None
    operator_proof: Callable[[], str] | None = None

    def __post_init__(self) -> None:
        if len(self.token) < 32:
            raise ValueError("token must be at least 32 characters")


def new_token() -> str:
    return secrets.token_urlsafe(32)


def bundled_static() -> Traversable:
    return resources.files("mz_relay") / "ui"


class _Refused(Exception):
    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class UiServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, cfg: UiConfig, port: int = 0) -> None:
        if not 0 <= port <= 65535:
            raise ValueError(f"port must be in 0..65535, got {port}")
        self.cfg = cfg
        self.stopping = threading.Event()
        super().__init__(("127.0.0.1", port), _Handler)
        bound = self.server_address[1]
        # Anything else in Host is a DNS-rebinding page or a misdirected request.
        self.allowed_hosts = frozenset({f"127.0.0.1:{bound}", f"localhost:{bound}"})
        # Cookies ignore the port, so the name carries it; another local server gets no match.
        self.cookie = f"mzr_ui_{bound}"

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def shutdown(self) -> None:
        self.stopping.set()
        super().shutdown()


class _Handler(http.server.BaseHTTPRequestHandler):
    server: UiServer
    server_version = "mz-relay-ui"
    sys_version = ""

    def log_message(self, format: str, *args: object) -> None:
        # Keep query parameters out of diagnostics.
        log.debug("%s %s", self.command, urlsplit(self.path).path)

    def do_GET(self) -> None:
        self._serve(self._get)

    def do_POST(self) -> None:
        self._serve(self._post)

    def _serve(self, route: Callable[[str, dict[str, list[str]]], None]) -> None:
        target = urlsplit(self.path)
        try:
            self._check_host()
            keep_blank = target.path in {MANAGED_PATH, WORK_PATH, USAGE_PATH, DASHBOARD_PATH}
            route(target.path, parse_qs(target.query, keep_blank_values=keep_blank))
        except _Refused as exc:
            log.info("refused %s %s: %s", self.command, target.path, exc.message)
            self._json(exc.status, {"error": {"code": "refused", "message": exc.message}})
        except DaemonUnavailable as exc:
            self._json(HTTPStatus.SERVICE_UNAVAILABLE, _error_body(exc))
        except RelayError as exc:
            self._json(ERROR_STATUS.get(exc.code, HTTPStatus.BAD_REQUEST), _error_body(exc))
        except (BrokenPipeError, ConnectionResetError):
            log.debug("browser left during %s %s", self.command, target.path)

    def _check_host(self) -> None:
        if self.headers.get("Host") not in self.server.allowed_hosts:
            raise _Refused(HTTPStatus.FORBIDDEN, "unexpected Host header")

    def _signed_in(self) -> bool:
        raw = self.headers.get("Cookie")
        if not raw:
            return False
        try:
            jar = SimpleCookie(raw)
        except CookieError:
            return False
        morsel = jar.get(self.server.cookie)
        return morsel is not None and hmac.compare_digest(
            morsel.value.encode(), self.server.cfg.token.encode()
        )

    def _get(self, path: str, query: dict[str, list[str]]) -> None:
        if path == "/":
            if self.headers.get("Sec-Fetch-Dest") not in {None, "document"} or (
                self.headers.get("Sec-Fetch-Mode") not in {None, "navigate"}
            ):
                raise _Refused(HTTPStatus.FORBIDDEN, "open the UI as a page")
            self._static("index.html", start_session=not self._signed_in())
            return
        if not self._signed_in():
            raise _Refused(HTTPStatus.UNAUTHORIZED, "not signed in")
        if path.startswith("/static/"):
            self._static(path.removeprefix("/static/"))
        elif path == "/api/state":
            self._json(HTTPStatus.OK, self._state())
        elif path == DASHBOARD_PATH:
            if query.keys() - {"project", "hours"} or any(
                len(values) != 1 or not values[0] for values in query.values()
            ):
                raise _Refused(HTTPStatus.BAD_REQUEST, "invalid dashboard query")
            hours = _one(query, "hours") or "168"
            if hours not in {"24", "168", "720"}:
                raise _Refused(HTTPStatus.BAD_REQUEST, "invalid dashboard range")
            args: dict[str, object] = {"hours": int(hours)}
            if project := _one(query, "project"):
                args["project"] = project
            self._json(HTTPStatus.OK, self._operator_relay("dashboard_stats", args))
        elif path == USAGE_PATH:
            names = query.get("worker_id", [])
            invalid = any(not NAME_RE.fullmatch(name) for name in names)
            if query.keys() - {"worker_id"} or len(names) > 4 * USAGE_PAGE_LIMIT or invalid:
                raise _Refused(HTTPStatus.BAD_REQUEST, "invalid telemetry worker IDs")
            self._json(HTTPStatus.OK, {"usage": self._agent_usage(list(dict.fromkeys(names)))})
        elif path == "/api/log":
            args = {"limit": _limit(_one(query, "limit"))}
            context = _one(query, "context")
            if context:
                args["context_id"] = context
            self._json(HTTPStatus.OK, self._operator_relay("log", args))
        elif path == "/api/message":
            source, msg_id = _one(query, "source"), _one(query, "id")
            result = self._operator_relay("message", {"source": source, "id": msg_id})
            self._json(HTTPStatus.OK, result)
        elif path == "/api/events":
            self._events()
        elif path == WORK_PATH:
            if query.keys() - {"after"} or ("after" in query and len(query["after"]) != 1):
                raise _Refused(HTTPStatus.BAD_REQUEST, "invalid work report query")
            after = _one(query, "after")
            if after == "":
                raise _Refused(HTTPStatus.BAD_REQUEST, "empty work report cursor")
            result = self._operator_relay("work_list", {"after": after} if after else {})
            self._json(HTTPStatus.OK, result)
        elif path == MANAGED_PATH:
            self._managed_get(query)
        elif path == AGENTS_PATH:
            self._agents_get(query)
        else:
            raise _Refused(HTTPStatus.NOT_FOUND, f"no route {path}")

    def _post(self, path: str, query: dict[str, list[str]]) -> None:
        if not self._signed_in():
            raise _Refused(HTTPStatus.UNAUTHORIZED, "not signed in")
        host = self.headers.get("Host")
        # Browsers send Origin on every cross-site POST; a page elsewhere cannot fake ours.
        if self.headers.get("Origin") != f"http://{host}":
            raise _Refused(HTTPStatus.FORBIDDEN, "missing or foreign Origin")
        if path.startswith(f"{MANAGED_PATH}/"):
            action = path.removeprefix(f"{MANAGED_PATH}/")
            if action not in MANAGED_ACTIONS:
                raise _Refused(HTTPStatus.NOT_FOUND, "unknown managed UI action")
            budget = _MANAGED_BODY_BUDGETS.get(action, MAX_BODY_BYTES)
            self._managed(action, self._read_json(budget))
            return
        body = self._read_json()
        if path == "/api/send":
            args = {
                "id": new_id(),
                "to": body.get("to"),
                "kind": body.get("kind", "request"),
                "body": body.get("body"),
            }
            if body.get("in_reply_to"):
                args["in_reply_to"] = body["in_reply_to"]
            self._json(HTTPStatus.OK, self._operator_relay("send_as_user", args))
        elif path == "/api/decide":
            args = {k: body[k] for k in ("source", "id", "decision", "reason") if k in body}
            if args.get("decision") == "approve":
                result = self._operator_relay("decide", args)
            else:
                result = self._relay("decide", args)
            log.info("user decided %s on %s from the UI", args.get("decision"), args.get("id"))
            self._json(HTTPStatus.OK, result)
        elif path == "/api/inbox":
            self._json(HTTPStatus.OK, self._relay("user_inbox", {}))
        elif path == "/api/ack":
            self._json(HTTPStatus.OK, self._relay("user_ack", {"id": body.get("id")}))
        elif path == f"{AGENTS_PATH}/permissions":
            self._managed("agent_permissions", body)
        elif path.startswith("/api/ext/") and path.count("/") == 4:
            _, _, _, ext, action = path.split("/")
            args = {"ext": ext, "action": action, "args": body}
            relay = self._operator_relay if ext in PROJECT_EXTENSIONS else self._relay
            self._json(HTTPStatus.OK, relay("ext_human", args))
        else:
            raise _Refused(HTTPStatus.NOT_FOUND, f"no route {path}")

    def _agents_get(self, query: dict[str, list[str]]) -> None:
        ids = query.get("id", [])
        if query.keys() - {"id"} or (
            "id" in query and (len(ids) != 1 or not NAME_RE.fullmatch(ids[0]))
        ):
            raise _Refused(HTTPStatus.BAD_REQUEST, "invalid agent query")
        if ids:
            self._json(HTTPStatus.OK, self._operator_relay("agents", {"id": ids[0]}))
            return
        agents: list[object] = []
        after = ""
        with closing(self.server.cfg.connect()) as relay:
            while True:
                page = relay.call("agents", self._operator_args({"after": after} if after else {}))
                batch = page.get("agents")
                cursor = page.get("next_cursor")
                if not isinstance(batch, list) or (
                    cursor is not None and (not isinstance(cursor, str) or cursor <= after)
                ):
                    raise RelayError("invalid_request", "malformed agent directory page")
                agents.extend(batch)
                if cursor is None:
                    break
                after = cursor
        self._json(HTTPStatus.OK, {"agents": agents})

    def _managed_get(self, query: dict[str, list[str]]) -> None:
        if query.keys() - {"project", "limit", "after", "definitions"} or any(
            len(values) != 1 or not values[0] for values in query.values()
        ):
            raise _Refused(HTTPStatus.BAD_REQUEST, "invalid managed UI query")
        args: dict[str, object] = {name: values[0] for name, values in query.items()}
        if "definitions" in args:
            if "project" not in args or args["definitions"] != "1":
                raise _Refused(HTTPStatus.BAD_REQUEST, "invalid managed definition query")
            args["definitions"] = True
        if "limit" in query:
            args["limit"] = _limit(query["limit"][0])
        self._managed("status" if "project" in args else "list", args)

    def _managed(self, action: str, args: Mapping[str, object]) -> None:
        call = self.server.cfg.managed
        if call is None:
            raise RelayError("managed_setup_required", "managed mode requires local setup")
        if "operator_credential" in args:
            raise _Refused(HTTPStatus.BAD_REQUEST, "invalid managed UI arguments")
        self._json(HTTPStatus.OK, call(action, args))

    def _read_json(self, budget: int = MAX_BODY_BYTES) -> dict[str, object]:
        if self.headers.get_content_type() != "application/json":
            raise _Refused(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "body must be application/json")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise _Refused(HTTPStatus.BAD_REQUEST, "bad Content-Length") from exc
        if not 0 <= length <= budget:
            raise _Refused(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"body over {budget} bytes")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise _Refused(HTTPStatus.BAD_REQUEST, "incomplete JSON body")
        try:
            body = json.loads(raw or b"{}")
        except (ValueError, RecursionError) as exc:
            raise _Refused(HTTPStatus.BAD_REQUEST, "body is not JSON") from exc
        if not isinstance(body, dict):
            raise _Refused(HTTPStatus.BAD_REQUEST, "body must be a JSON object")
        return body

    def _relay(self, op: str, args: Mapping[str, object]) -> dict[str, object]:
        with closing(self.server.cfg.connect()) as relay:
            return relay.call(op, args)

    def _operator_relay(self, op: str, args: Mapping[str, object]) -> dict[str, object]:
        """Offer local proof when available so relayd can authorize restricted routes."""
        return self._relay(op, self._operator_args(args))

    def _operator_args(self, args: Mapping[str, object]) -> Mapping[str, object]:
        read_proof = self.server.cfg.operator_proof
        if read_proof is not None:
            try:
                proof = read_proof()
            except RelayError as exc:
                # Ordinary routes need no proof. The daemon rejects restricted routes itself.
                log.debug("UI operator capability unavailable: %s", exc.code)
            else:
                args = {**args, "operator_credential": proof}
        return args

    def _state(self) -> dict[str, object]:
        log_args = self._operator_args({"limit": STATE_LOG_LIMIT})
        with closing(self.server.cfg.connect()) as relay:
            # Message transitions and presence events commit with the rows they describe.
            # Retry a mixed read without holding the Store lock during roster lookups.
            for _ in range(STATE_READ_ATTEMPTS):
                cursor = relay.call("watch", {})
                head = cursor["last_seq"]
                state = {
                    "status": relay.call("status", {}),
                    "peers": {"agents": peer_cards(relay.call)},
                    "held": relay.call("held", {}),
                    "log": relay.call("log", log_args),
                    "head": head,
                    "stream_id": cursor.get("stream_id"),
                }
                if head == relay.call("watch", {})["last_seq"]:
                    return state
        raise RelayError("state_unstable", "relay state changed during each snapshot read")

    def _agent_usage(self, names: list[str]) -> dict[str, object]:
        usage: dict[str, object] = {}
        managed = [name for name in names if name.startswith(MANAGED_PREFIX)]
        static = [name for name in names if not name.startswith(MANAGED_PREFIX)]
        for scope, call, action, field in (
            (managed, self.server.cfg.managed, "usage", "worker_ids"),
            (static, self._relay, "static_usage", "agent_ids"),
        ):
            if call is None:
                continue
            for offset in range(0, len(scope), USAGE_PAGE_LIMIT):
                batch = scope[offset : offset + USAGE_PAGE_LIMIT]
                try:
                    page = call(action, {field: batch}).get("usage")
                except RelayError as exc:
                    log.debug("signed-in agent telemetry unavailable: %s", exc.code)
                    continue
                if isinstance(page, dict):
                    usage.update({name: page[name] for name in batch if name in page})
        return usage

    def _events(self) -> None:
        last = self.headers.get("Last-Event-ID")
        since = int(last) if last and last.isdigit() else None
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self._security_headers()
        self.end_headers()
        try:
            self._stream(since)
        except RelayError as exc:
            if self.server.stopping.is_set():
                return
            # The headers are out, so the failure goes down the stream and the browser retries.
            log.warning("event stream ended: %s", exc.code)
            self._event("relay-error", _error_body(exc), since or 0)

    def _stream(self, since: int | None) -> None:
        # One relayd connection per stream: watch blocks it while nothing happens.
        with closing(self.server.cfg.connect()) as relay:
            cursor = relay.call("watch", {})
            head = int(str(cursor["last_seq"]))
            stream_id = cursor.get("stream_id")
            initial = (
                relay.call("watch", {"since": since, "timeout_s": 0})
                if since is not None and since <= head
                else None
            )
            if since is None:
                since = head
            reset_pending = since > head
            if initial is not None and initial.get("gap") is True:
                head = int(str(initial["head"]))
                reset_pending = True
            # Only now is relayd known to answer; the page shows "live" on this event.
            self._event(
                "hello",
                {
                    "last_seq": since,
                    "head": head,
                    "stream_id": stream_id,
                    "reset_pending": reset_pending,
                },
                since,
            )
            if reset_pending:
                since = head
                initial = None
                self._event("reset", {"last_seq": since, "stream_id": stream_id}, since)
            while not self.server.stopping.is_set():
                page = (
                    initial
                    if initial is not None
                    else relay.call(
                        "watch",
                        {"since": since, "timeout_s": KEEPALIVE_S},
                        timeout_s=KEEPALIVE_S + 5,
                    )
                )
                initial = None
                if page.get("gap"):
                    since = int(str(page["head"]))
                    self._event("reset", {"last_seq": since, "stream_id": stream_id}, since)
                    continue
                events = page.get("events")
                if not isinstance(events, list) or not events:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                for event in events:
                    since = int(event["seq"])
                    self._event(str(event["kind"]), event, since)

    def _event(self, name: str, data: Mapping[str, object], seq: int) -> None:
        frame = f"id: {seq}\nevent: {name}\ndata: {json.dumps(data)}\n\n"
        self.wfile.write(frame.encode())
        self.wfile.flush()

    def _static(self, name: str, *, start_session: bool = False) -> None:
        # Only plain names in the bundled folder; no slashes, so no path can climb out of it.
        suffix = name[name.rfind(".") :] if "." in name else ""
        if "/" in name or name.startswith(".") or suffix not in CONTENT_TYPES:
            raise _Refused(HTTPStatus.NOT_FOUND, f"no static file {name}")
        item = self.server.cfg.static / name
        if not item.is_file():
            raise _Refused(HTTPStatus.NOT_FOUND, f"no static file {name}")
        self._send(
            HTTPStatus.OK, item.read_bytes(), CONTENT_TYPES[suffix], start_session=start_session
        )

    def _json(self, status: HTTPStatus, payload: Mapping[str, object]) -> None:
        self._send(status, json.dumps(payload).encode(), "application/json")

    def _send(
        self, status: HTTPStatus, body: bytes, content_type: str, *, start_session: bool = False
    ) -> None:
        self.send_response(status)
        if start_session:
            self.send_header(
                "Set-Cookie",
                f"{self.server.cookie}={self.server.cfg.token}; HttpOnly; SameSite=Strict; Path=/",
            )
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _security_headers(self) -> None:
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)


def _one(query: Mapping[str, list[str]], name: str) -> str | None:
    values = query.get(name)
    return values[0] if values else None


def _limit(raw: str | None) -> int:
    if raw is None:
        return STATE_LOG_LIMIT
    try:
        if raw.isdecimal():
            return int(raw)
    except ValueError:
        raise _Refused(HTTPStatus.BAD_REQUEST, "limit is too large") from None
    raise _Refused(HTTPStatus.BAD_REQUEST, "limit must be a whole number")


def _error_body(exc: RelayError) -> dict[str, object]:
    return {"error": {"code": exc.code, "message": exc.message}}


def write_launch_page(directory: Path, url: str) -> Path:
    """Write the local browser launch page."""
    page = directory / f"ui-{os.getpid()}.html"
    html = f'<!doctype html><meta charset=utf-8><meta http-equiv="refresh" content="0;url={url}">'
    fd = os.open(page, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(html)
    return page

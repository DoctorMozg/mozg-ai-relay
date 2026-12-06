"""relayd: the broker process serving the wire protocol, delivery workers and the sweep thread."""

from __future__ import annotations

import contextlib
import fcntl
import itertools
import logging
import math
import os
import signal
import socket
import socketserver
import sqlite3
import stat
import struct
import sys
import threading
import tomllib
import webbrowser
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from pathlib import Path
from types import FrameType

from mz_relay import __version__
from mz_relay.adapters import AdapterContext, build_adapters
from mz_relay.client import RelayClient
from mz_relay.clock import Clock, SystemClock, iso_utc
from mz_relay.delivery import DeliveryEngine, EngineDeps, HarnessAdapter
from mz_relay.envelope import Envelope, Kind, Status
from mz_relay.errors import (
    AuthError,
    DaemonUnavailable,
    PathError,
    ProtocolError,
    RelayError,
    RosterError,
    StoreError,
)
from mz_relay.ext.board_observation import PLANNER_WAKE_PREFIX
from mz_relay.ext.board_watchers import WAKE_PREFIX as WATCHER_WAKE_PREFIX
from mz_relay.extensions import EVENT_WAIT_S, Extensions, open_extensions
from mz_relay.managed.compose import KeeperFactory, ManagedDeps, ManagedRuntime
from mz_relay.managed.config import (
    _MAX_CONFIG,
    ManagedConfigError,
    _read_private,
    load_managed_config,
)
from mz_relay.managed.keeper_client import KeeperClient
from mz_relay.message_wake import (
    BoardWakeCursor,
    BoardWakePage,
    MessageWake,
    WakeLauncher,
    launch_static,
)
from mz_relay.paths import Paths
from mz_relay.presence import MAX_PROOF, _credential
from mz_relay.protocol import LineReader, Response, decode_request, encode
from mz_relay.roster import BOARD_SIGNAL_SOURCE, AgentSpec, Harness, PlannerScope, RosterCache
from mz_relay.service import ConnState, RelayService, ServiceDeps
from mz_relay.static_usage import static_usage_card
from mz_relay.store import REQUEST_ESCALATION_S, DuplicateMessage, Store
from mz_relay.ui_server import UiConfig, UiServer, bundled_static, new_token, write_launch_page

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_CONFIG = 2
DEFAULT_IDLE_EXIT_S = 600.0
DASHBOARD_SAMPLE_S = 60.0
SOCKET_MODE = 0o600
LOCK_MODE = 0o600
POLL_S = 0.1
MIN_WAIT_S = 0.05
MAX_WAIT_S = 1.0
# Bounded so a stuck `wait` op or adapter call cannot keep a stopping daemon alive.
DRAIN_S = 2.0
JOIN_S = 5.0
# Archive mutations can run several Git commands with individual 20-second budgets.
ARCHIVE_RESPONSE_TIMEOUT_S = 120.0
_PEERCRED = struct.Struct("iII")
LOG_FORMAT = "%(asctime)s relayd[%(process)d] %(levelname)s %(name)s: %(message)s"


def worker_timeout(next_wakeup: float | None, now: float) -> float:
    """Seconds a delivery worker waits: the gap to its next due row, clamped to 50 ms..1 s."""
    if not math.isfinite(now):
        raise ValueError(f"now must be a finite number, got {now!r}")
    if next_wakeup is None:
        return MAX_WAIT_S
    return min(MAX_WAIT_S, max(MIN_WAIT_S, next_wakeup - now))


@dataclass(frozen=True)
class DaemonConfig:
    paths: Paths
    clock: Clock
    idle_exit_s: float = DEFAULT_IDLE_EXIT_S
    sweep_s: float = 5.0
    version: str = __version__
    keeper_factory: KeeperFactory = KeeperClient
    ui_port: int | None = None
    wake_launcher: WakeLauncher | None = None

    def __post_init__(self) -> None:
        if not self.idle_exit_s > 0:
            raise ValueError(f"idle_exit_s must be positive, got {self.idle_exit_s}")
        if not self.sweep_s > 0:
            raise ValueError(f"sweep_s must be positive, got {self.sweep_s}")
        if self.ui_port is not None and not 0 <= self.ui_port <= 65535:
            raise ValueError("UI port must be in 0..65535")


class _Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    # Connection threads are woken and drained by RelayDaemon, with a bound, not joined here.
    block_on_close = False

    def __init__(self, cfg: DaemonConfig, on_connection: Callable[[socket.socket], None]) -> None:
        self._socket_path = cfg.paths.socket
        self.on_connection = on_connection
        super().__init__(str(self._socket_path), _Handler)

    def server_bind(self) -> None:
        super().server_bind()
        try:
            os.chmod(self._socket_path, SOCKET_MODE)
        except OSError:
            self._socket_path.unlink(missing_ok=True)
            raise

    def handle_error(self, request: object, client_address: object) -> None:
        log.exception("connection handler failed")


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = self.server
        if not isinstance(server, _Server) or not isinstance(self.request, socket.socket):
            raise TypeError("relayd handler runs only under its own Unix stream server")
        server.on_connection(self.request)


class RelayDaemon:
    """One relayd: holds relayd.lock, serves relayd.sock and runs the background threads."""

    def __init__(self, cfg: DaemonConfig, adapters: Mapping[Harness, HarnessAdapter]) -> None:
        if not isinstance(cfg, DaemonConfig):
            raise ValueError(f"cfg must be a DaemonConfig, got {type(cfg).__name__}")
        for harness in adapters:
            if not isinstance(harness, Harness):
                raise ValueError(f"adapter keys must be Harness values, got {harness!r}")
        self._cfg = cfg
        self._paths = cfg.paths
        self._clock = cfg.clock
        self._adapters = dict(adapters)
        self._board_signal_worker = ""
        self._board_signal_cursors: dict[str, BoardWakeCursor] = {}
        self._stop = threading.Event()
        self._signalled: int | None = None
        self._changed = threading.Condition()
        self._conn_ids = itertools.count(1)
        self._conn_lock = threading.Lock()
        self._open: set[socket.socket] = set()
        self._idle_since = cfg.clock.now()
        self._drained = threading.Condition(self._conn_lock)
        self.worker_passes: dict[Harness, int] = dict.fromkeys(self._adapters, 0)

    def serve_forever(self) -> int:
        """Serve until stopped. Duplicate headless startup also returns success."""
        try:
            self._paths.ensure_dirs()
        except PathError as exc:
            log.error("relayd cannot start: %s", exc.message)
            return EXIT_CONFIG
        lock_fd = os.open(self._paths.lock, os.O_RDWR | os.O_CREAT, LOCK_MODE)
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log.info("another relayd holds %s; exiting", self._paths.lock)
                return self._existing_daemon_result()
            return self._serve_locked()
        finally:
            # Closing the descriptor releases the flock, after the socket is gone.
            os.close(lock_fd)

    def request_stop(self) -> None:
        self._stop.set()
        self._notify()

    def _existing_daemon_result(self) -> int:
        if self._cfg.ui_port is None:
            return EXIT_OK
        log.error(
            "a relay daemon is already running; run 'mz-relay stop' before 'mz-relay daemon --ui'"
        )
        return EXIT_CONFIG

    def _serve_locked(self) -> int:
        try:
            if not self._socket_path_free():
                return self._existing_daemon_result()
            roster = RosterCache(self._paths.roster, self._paths.pw_home)
            store = Store(self._paths.db)
        except (PathError, RosterError, StoreError) as exc:
            log.error("relayd cannot start: %s", exc.message)
            return EXIT_CONFIG
        try:
            extensions = open_extensions(roster.current().extensions, self._paths.state_dir)
        except (OSError, RelayError, RuntimeError, sqlite3.Error) as exc:
            store.close()
            log.error("relayd cannot start its extensions: %s", exc)
            return EXIT_CONFIG
        try:
            return self._run(roster, store, extensions)
        finally:
            extensions.close()
            store.close()

    def _socket_path_free(self) -> bool:
        """True when the path is free or a dead socket; False when a relayd answers there."""
        path = self._paths.socket
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return True
        if not stat.S_ISSOCK(info.st_mode):
            raise PathError(f"{path} exists and is not a socket; move it away and start again")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.connect(str(path))
        except ConnectionRefusedError:
            log.info("removing stale socket %s", path)
            path.unlink(missing_ok=True)
            return True
        except OSError as exc:
            raise PathError(f"cannot probe socket {path}: {exc.strerror or exc}") from exc
        finally:
            probe.close()
        log.warning("a relayd without %s already serves %s; exiting", self._paths.lock, path)
        return False

    def _run(self, roster: RosterCache, store: Store, extensions: Extensions) -> int:
        try:
            self._managed = ManagedRuntime.open(
                ManagedDeps(
                    self._paths, store, roster, extensions, self._clock, self._cfg.keeper_factory
                )
            )
        except (RelayError, OSError, sqlite3.Error) as exc:
            log.error("relayd cannot configure managed mode: %s", exc)
            return EXIT_CONFIG
        if self._managed is not None:
            self._adapters = self._managed.adapters(self._adapters)
            self.worker_passes = dict.fromkeys(self._adapters, 0)
        self._service = RelayService(
            ServiceDeps(
                store=store,
                roster=roster,
                clock=self._clock,
                adapters=self._adapters,
                paths=self._paths,
                changed=self._changed,
                version=self._cfg.version,
                extensions=extensions,
                managed=None if self._managed is None else self._managed.identity,
                managed_control=None if self._managed is None else self._managed.control,
                runtime=self._managed,
            )
        )
        self._store, self._extensions = store, extensions
        self._wake_roster = roster
        launch = self._cfg.wake_launcher or partial(launch_static, self._paths)
        board_work = self._board_wake_page if "board" in extensions.names() else None
        self._message_wake = MessageWake(
            self._paths,
            store.wakes,
            self._clock,
            launch,
            board_work=board_work,
            board_admission=self._board_wake_admission,
            project_lock=self._service.project_lock,
        )
        self._engine = DeliveryEngine(
            EngineDeps(
                store=store,
                roster=self._service.effective_roster,
                adapters=self._adapters,
                clock=self._clock,
                board_signal_admission=self._service.board_signal_admission,
            )
        )
        store.mark_all_offline(self._clock.now())
        self._message_wake.recover()
        requeued = self._engine.recover()
        if requeued:
            log.info("requeued %d messages a previous relayd left in delivery", requeued)
        return self._serve_listeners()

    def _serve_listeners(self) -> int:
        # Handlers go in before the socket exists: a client may connect and send SIGTERM at once.
        with self._signals_stop(), contextlib.ExitStack() as cleanup:
            ui, page = None, None
            port = self._cfg.ui_port
            if port is not None:
                config = relay_ui_config(self._paths, self._connect_ui)
                try:
                    ui = cleanup.enter_context(UiServer(config, port))
                except OSError as exc:
                    log.error("cannot listen on 127.0.0.1:%d: %s", port, exc.strerror or exc)
                    return EXIT_CONFIG
                try:
                    page = write_launch_page(self._paths.runtime_dir, ui.url())
                except OSError as exc:
                    log.error("cannot create the UI sign-in page: %s", exc.strerror or exc)
                    return EXIT_CONFIG
                cleanup.callback(page.unlink, missing_ok=True)
            server = _Server(self._cfg, self._serve_connection)
            threads = self._background_threads(server)
            ui_thread = None
            if ui is not None:
                ui_thread = threading.Thread(
                    target=ui.serve_forever, kwargs={"poll_interval": POLL_S}, name="relayd-ui"
                )
                threads.append(ui_thread)
            started = []
            try:
                for thread in threads:
                    thread.start()
                    started.append(thread)
                log.info("relayd pid %d serving %s", os.getpid(), self._paths.socket)
                if ui is not None and page is not None:
                    log.info("UI listening on 127.0.0.1:%d; sign-in page %s", ui.port, page)
                    threading.Thread(
                        target=_open_ui_page, args=(page,), name="relayd-ui-browser", daemon=True
                    ).start()
                self._wait_for_stop()
            finally:
                try:
                    if ui is not None and ui_thread in started:
                        ui.shutdown()
                finally:
                    self._shut_down(server, started)
        return EXIT_OK

    def _connect_ui(self) -> RelayClient:
        client = RelayClient(self._paths.socket)
        client.connect(client="cli")
        return client

    def _background_threads(self, server: _Server) -> list[threading.Thread]:
        accept = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": POLL_S}, name="relayd-accept"
        )
        workers = [
            threading.Thread(target=self._work, args=(harness,), name=f"relayd-worker-{harness}")
            for harness in self._adapters
        ]
        sweep = threading.Thread(target=self._sweep, name="relayd-sweep")
        dashboard = threading.Thread(target=self._sample_dashboard, name="relayd-dashboard")
        wake = threading.Thread(target=self._wake_messages, name="relayd-message-wake")
        pumps = []
        if self._extensions.names():
            pumps.append(threading.Thread(target=self._pump, name="relayd-extensions"))
        if self._managed is not None:
            pumps.append(threading.Thread(target=self._reconcile, name="relayd-managed"))
        return [accept, *workers, sweep, dashboard, wake, *pumps]

    @contextlib.contextmanager
    def _signals_stop(self) -> Iterator[None]:
        # Python only installs handlers from the main thread; in-process tests use request_stop.
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        previous = {
            sig: signal.signal(sig, self._on_signal) for sig in (signal.SIGTERM, signal.SIGINT)
        }
        try:
            yield
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)

    def _on_signal(self, signum: int, frame: FrameType | None) -> None:
        # A handler that took a lock could deadlock the main thread, so it only records.
        self._signalled = signum

    def _wait_for_stop(self) -> None:
        while not self._stop.wait(POLL_S):
            if self._signalled is not None:
                log.info("stopping on signal %s", signal.Signals(self._signalled).name)
                return
            if self._service.stop_requested.is_set():
                log.info("stopping on the shutdown op")
                return
            idle_for = self._idle_for()
            if idle_for >= self._cfg.idle_exit_s:
                log.info("no connections for %.0f s; exiting", idle_for)
                return
        log.info("stop requested")

    def _idle_for(self) -> float:
        with self._conn_lock:
            if self._open:
                return 0.0
            now = self._clock.now()
            idle_for = now - self._idle_since
        if idle_for >= self._cfg.idle_exit_s:
            try:
                # Give the sweep time to queue the escalation and wake delivery workers
                # even when the last client disconnected long before the reminder was due.
                reminder_window = REQUEST_ESCALATION_S + 2 * self._cfg.sweep_s
                if self._store.has_active_request_for_reminders(now - reminder_window):
                    return 0.0
                if self._managed is not None and self._managed.schedules.has_background_work():
                    return 0.0
            except (RelayError, sqlite3.OperationalError):
                log.warning("could not check background work before idle shutdown", exc_info=True)
                return 0.0
        return idle_for

    def _shut_down(self, server: _Server, threads: list[threading.Thread]) -> None:
        self._stop.set()
        # Parked `wait` ops see this and return before the drain ends and the store closes.
        self._service.stop_requested.set()
        self._notify()
        if threads:
            server.shutdown()
        server.server_close()
        self._paths.socket.unlink(missing_ok=True)
        with self._conn_lock:
            # SHUT_RD ends each reader's recv while a reply already being written still goes out.
            for sock in self._open:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RD)
            if not self._drained.wait_for(lambda: not self._open, DRAIN_S):
                log.warning("%d connections still open after %.0f s", len(self._open), DRAIN_S)
        for thread in threads:
            thread.join(JOIN_S)
            if thread.is_alive():
                log.warning("%s did not stop within %.0f s", thread.name, JOIN_S)
        log.info("relayd pid %d stopped", os.getpid())

    def _serve_connection(self, sock: socket.socket) -> None:
        uid = _peer_uid(sock)
        if uid != os.getuid():
            log.warning("refused a connection from uid %d", uid)
            return
        conn = ConnState(conn_id=next(self._conn_ids), peer_uid=uid)
        with self._conn_lock:
            self._open.add(sock)
        try:
            self._converse(conn, sock)
        finally:
            self._service.connection_closed(conn)
            with self._conn_lock:
                self._open.discard(sock)
                if not self._open:
                    self._idle_since = self._clock.now()
                    self._drained.notify_all()

    def _converse(self, conn: ConnState, sock: socket.socket) -> None:
        reader = LineReader(sock)
        try:
            while True:
                try:
                    line = reader.next_line()
                except ProtocolError as exc:
                    log.warning("connection %d: %s; closing", conn.conn_id, exc.message)
                    sock.sendall(encode(Response(rid=None, ok=False, error=exc.to_wire())))
                    return
                if line is None:
                    return
                sock.sendall(encode(self._respond(conn, line)))
        except OSError as exc:
            log.info("connection %d ended: %s", conn.conn_id, exc)

    def _respond(self, conn: ConnState, line: bytes) -> Response:
        try:
            req = decode_request(line)
        except ProtocolError as exc:
            return Response(rid=None, ok=False, error=exc.to_wire())
        try:
            result = self._service.dispatch(conn, req)
        except RelayError as exc:
            return Response(rid=req.rid, ok=False, error=exc.to_wire())
        except Exception as exc:
            log.exception("op %s on connection %d raised", req.op, conn.conn_id)
            message = f"{req.op} failed with {type(exc).__name__}; see {self._paths.log}"
            return Response(rid=req.rid, ok=False, error={"code": "internal", "message": message})
        return Response(rid=req.rid, ok=True, result=result)

    def _work(self, harness: Harness) -> None:
        while not self._stop.is_set():
            try:
                self._engine.run_once(harness)
            except Exception:
                log.exception("delivery pass for %s failed", harness)
            self.worker_passes[harness] += 1
            # Computing the wait under the condition means a notify after it is never lost.
            with self._changed:
                if self._stop.is_set():
                    return
                self._changed.wait(self._worker_wait(harness))

    def _worker_wait(self, harness: Harness) -> float:
        try:
            next_wakeup = self._engine.next_wakeup(harness)
        except Exception:
            log.exception("next wakeup for %s failed", harness)
            return MAX_WAIT_S
        return worker_timeout(next_wakeup, self._clock.now())

    def _sweep(self) -> None:
        while not self._stop.wait(self._cfg.sweep_s):
            try:
                with self._service.project_lock():
                    swept = self._engine.sweep()
            except Exception:
                log.exception("sweep failed")
                continue
            if swept:
                self._notify()

    def _sample_dashboard(self) -> None:
        while not self._stop.is_set():
            try:
                with self._service.project_lock():
                    roster = self._service.effective_roster()
                    now = self._clock.now()
                    self._store.maintain_dashboard(
                        now, agents=roster.agents.keys(), attempts=roster.attempts
                    )
                    if self._managed is not None:
                        self._managed.records.prune_usage_history(now)
                for name in self._store.online_names():
                    if self._stop.is_set():
                        break
                    if (agent := roster.agents.get(name)) is not None:
                        static_usage_card(agent, self._store, now=now)
            except (OSError, RelayError, sqlite3.Error):
                log.exception("dashboard history collection failed")
            self._stop.wait(DASHBOARD_SAMPLE_S)

    def _pump(self) -> None:
        """Hands committed events to the extensions, after the write that made them."""
        while not self._stop.is_set():
            generation = self._store.generation()
            try:
                with self._service.project_lock():
                    handed = self._extensions.pump(self._store, self._clock.now())
            except Exception:
                log.exception("extension event pass failed")
                handed = 0
            if not handed:
                self._store.wait_commit(generation, EVENT_WAIT_S)

    def _reconcile(self) -> None:
        runtime = self._managed
        assert runtime is not None
        while not self._stop.is_set():
            try:
                runtime.reconcile(self._service)
            except Exception:
                log.exception("managed reconciliation pass failed")
            self._stop.wait(POLL_S)

    @contextlib.contextmanager
    def _board_wake_admission(self, worker: AgentSpec, operation_id: str) -> Iterator[bool]:
        with self._service.project_lock(), self._store.registration_lock:
            scope = (
                self._planner_wake_scope(worker)
                if operation_id.startswith(PLANNER_WAKE_PREFIX)
                else None
            )
            with self._extensions.board_wake_admission(
                worker,
                operation_id,
                planner=scope,
                permits_handoff=self._service.permits_handoff,
                static_agents=self._wake_roster.current().agents,
            ) as eligible:
                yield (
                    eligible
                    and self._wake_roster.current().agents.get(worker.name) == worker
                    and (scope is None or self._planner_wake_scope(worker) == scope)
                )

    def _board_wake_page(self, worker: AgentSpec, after: BoardWakeCursor | None) -> BoardWakePage:
        return self._extensions.board_wake_page(
            worker,
            after,
            planner=self._planner_wake_scope(worker),
            permits_handoff=self._service.permits_handoff,
            static_agents=self._wake_roster.current().agents,
        )

    def _planner_wake_scope(self, worker: AgentSpec) -> PlannerScope | None:
        roster = self._wake_roster.current()
        scope = roster.planner
        if (
            scope is None
            or scope.principal != worker.name
            or roster.agents.get(worker.name) != worker
        ):
            return None
        try:
            config = load_managed_config(self._paths)
        except ManagedConfigError:
            return None
        return scope if config is not None and config.has_named_capability(worker.name) else None

    def _reconcile_board_signals(self) -> None:
        if "board" not in self._extensions.names():
            return
        roster = self._service.effective_roster()
        online = self._store.online_names(roster.attempts)
        candidates = {
            name
            for name in online | self._managed_inbox_wake_targets()
            if (spec := roster.agents.get(name)) is not None and spec.harness in self._adapters
        }
        if not candidates:
            return
        name = min(candidates, key=lambda worker: (worker <= self._board_signal_worker, worker))
        self._board_signal_worker = name
        worker = self._wake_roster.current().agents.get(name, roster.agents[name])
        page = self._board_wake_page(worker, self._board_signal_cursors.get(name))
        if page.after is None:
            self._board_signal_cursors.pop(name, None)
        else:
            self._board_signal_cursors[name] = page.after
        for operation in page.operations:
            now = self._clock.now()
            if not self._store.board_signal_capacity(name, now):
                return
            msg_id = sha256(f"{name}:{operation}".encode()).hexdigest()
            if self._store.get(BOARD_SIGNAL_SOURCE, msg_id) is not None:
                continue
            envelope = Envelope(
                msg_id,
                BOARD_SIGNAL_SOURCE,
                name,
                Kind.INFORM,
                msg_id,
                None,
                0,
                iso_utc(now),
                roster.policy.default_ttl_s,
                worker.label,
                False,
                operation,
            )
            admission = (
                self._service.watcher_signal_admission(envelope, queue=True)
                if operation.startswith(WATCHER_WAKE_PREFIX)
                else self._service.board_signal_admission(envelope)
            )
            with admission as allowed:
                if not allowed:
                    continue
                try:
                    self._store.insert_message(envelope, Status.QUEUED, now, next_attempt_at=now)
                except DuplicateMessage:
                    continue
            self._notify()

    def _managed_inbox_wake_targets(self) -> frozenset[str]:
        if self._managed is None:
            return frozenset()
        try:
            config = load_managed_config(self._paths)
        except ManagedConfigError:
            return frozenset()
        if config is None or not config.operator_configured:
            return frozenset()
        return config.inbox_wake_workers

    def _wake_messages(self) -> None:
        while not self._stop.is_set() and not self._service.stop_requested.is_set():
            generation = self._store.generation()
            try:
                self._reconcile_board_signals()
                self._message_wake.run_once(
                    self._wake_roster.current(),
                    lambda: self._stop.is_set() or self._service.stop_requested.is_set(),
                )
            except Exception:
                log.exception("message wake reconciliation failed")
            self._store.wait_commit(generation, 0.5)

    def _notify(self) -> None:
        with self._changed:
            self._changed.notify_all()


def _peer_uid(sock: socket.socket) -> int:
    _pid, uid, _gid = _PEERCRED.unpack(
        sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEERCRED.size)
    )
    return int(uid)


def relay_ui_config(paths: Paths, connect: Callable[[], RelayClient]) -> UiConfig:
    """Use the same server-side operator capability for either UI launcher."""
    return UiConfig(
        connect,
        new_token(),
        bundled_static(),
        managed=partial(_managed_ui, paths, connect),
        operator_proof=partial(read_operator_proof, paths),
    )


def _managed_ui(
    paths: Paths, connect: Callable[[], RelayClient], action: str, args: Mapping[str, object]
) -> dict[str, object]:
    proof = read_operator_proof(paths)
    request = {"action": action, "args": dict(args), "operator_credential": proof}
    with contextlib.closing(connect()) as client:
        if action not in {"save", "export", "restore"}:
            return client.call("managed_human", request)
        try:
            return client.call("managed_human", request, timeout_s=ARCHIVE_RESPONSE_TIMEOUT_S)
        except DaemonUnavailable:
            # The relay may finish a mutation after its caller loses the reply.
            log.warning("response lost during archive action %s; outcome is unknown", action)
            if action == "restore":
                raise RelayError(
                    "restore_outcome_unknown",
                    "Restore may still finish. Retry with the same archive and operation ID.",
                ) from None
            raise RelayError(
                "archive_outcome_unknown",
                "Archive may still finish. Retry with the same project and operation ID.",
            ) from None


def read_operator_proof(paths: Paths) -> str:
    """Read the configured operator capability from its private local file."""
    config = _read_private(paths.config_dir / "managed.toml", "managed.toml", _MAX_CONFIG)
    if config is None:
        raise RelayError("managed_setup_required", "managed.toml is required for managed mode")
    try:
        name: object = tomllib.loads(config.decode("utf-8")).get("operator_capability")
    except (ValueError, RecursionError):
        raise AuthError("managed operator configuration is invalid") from None
    if (
        not isinstance(name, str)
        or Path(name).name != name
        or name in {"", ".", "..", "managed.toml"}
        or "\0" in name
    ):
        raise AuthError("managed operator capability required")
    raw = _read_private(paths.config_dir / name, "managed operator capability", MAX_PROOF)
    if raw is None:
        raise AuthError("managed operator capability required")
    try:
        return _credential(raw.decode("utf-8").removesuffix("\n"))
    except UnicodeError:
        raise AuthError("invalid managed operator capability") from None


def _open_ui_page(page: Path) -> None:
    try:
        if webbrowser.open(page.as_uri()):
            return
    except webbrowser.Error:
        log.debug("browser launcher reported an error")
    log.warning("could not open the browser; open the local sign-in page at %s", page)


def run_daemon(
    paths: Paths, idle_exit_s: float = DEFAULT_IDLE_EXIT_S, *, ui_port: int | None = None
) -> int:
    """Runs relayd in this process with the harness adapters, logging to stderr."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, stream=sys.stderr)
    clock = SystemClock()
    ctx = AdapterContext(paths=paths, clock=clock, pw_home=paths.pw_home, base_env=dict(os.environ))
    cfg = DaemonConfig(paths=paths, clock=clock, idle_exit_s=idle_exit_s, ui_port=ui_port)
    return RelayDaemon(cfg, build_adapters(ctx)).serve_forever()

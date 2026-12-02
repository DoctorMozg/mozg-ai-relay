"""Managed OpenCode V2 wire tests, with a separate fake lease process."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from mz_relay.identity import ManagedIdentity
from mz_relay.managed.config import HarnessProfile, ProfileScope, load_managed_config
from mz_relay.managed.contracts import AttemptRef, SkillMode
from mz_relay.managed.driver import (
    DeliveryAcceptance,
    DeliveryRequest,
    DriverEvent,
    LaunchRequest,
    NativeSession,
    ProbeRequest,
)
from mz_relay.managed.opencode_driver import OpenCodeDriver
from mz_relay.managed.resources import ResolvedGuide, ResolvedResources, ResolvedSkill
from mz_relay.managed.workspace import PreparedWorkspace
from mz_relay.paths import Paths, user_home
from mz_relay.presence import MANAGED_AUTH_FILE, ORCHESTRATOR_AUTH_FILE
from mz_relay.roster import Harness, Label, ToolMode
from relay_rig import ServiceRig
from test_managed_identity import PROOF, add_worker
from test_managed_identity import launch as register_attempt
from test_managed_identity import managed_rig as managed_rig
from test_managed_mcp import auth_file, service_wire

FAKE = r"""
import base64
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

if sys.argv[1:] == ["--version"]:
    print("opencode " + os.environ.get("FAKE_OC_VERSION", "v2.4.2"))
    raise SystemExit

assert sys.argv[1:] == ["serve", "--stdio", "--hostname", "127.0.0.1", "--port", "0"]
assert "MZ_RELAY_MANAGED_AUTH_FILE" not in os.environ
assert "MZ_RELAY_ORCHESTRATOR_AUTH_FILE" not in os.environ
assert "OPENCODE_SIMULATE" not in os.environ
assert os.environ["FAKE_ACCOUNT_KEY"] == "only-selected-account"
config = json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])
Path("config-received").write_text(json.dumps(config))
password = os.environ["OPENCODE_PASSWORD"]
authorization = "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()
session = {}
messages = []
connected = False
first_catalog = True

class Handler(BaseHTTPRequestHandler):
    def handle_request(self):
        global connected, session, first_catalog
        assert self.headers["Authorization"] == authorization
        url = urlsplit(self.path)
        path = url.path
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length)) if length else {}
        with Path("wire").open("a") as log:
            log.write(json.dumps([self.command, path, body]) + "\n")
        code = 200
        data = None
        if path == "/api/session" and self.command == "POST":
            session = {**body, "id": "ses_worker"}
            data = session
        elif path == "/api/session/ses_worker":
            data = session
        elif path == "/api/mcp":
            connected = True
            data = [] if first_catalog else [
                {"name": "mz_relay", "status": {"status": "connected"}}
            ]
            first_catalog = False
        elif path.endswith("/disconnect"):
            connected = False
        elif path.endswith("/connect"):
            connected = True
        elif path == "/api/skill":
            data = [{"id": p.parent.name, "path": str(p)} for root in config["skills"]
                    for p in Path(root).glob("*/SKILL.md")]
        elif path.endswith("/wait"):
            if Path("slow-response").exists():
                self.send_response(200)
                self.end_headers()
                try:
                    for _ in range(40):
                        self.wfile.write(b" ")
                        self.wfile.flush()
                        time.sleep(0.04)
                except OSError:
                    return
                return
            time.sleep(0.15)
        elif path.endswith("/message"):
            data = list(reversed(messages))
        elif path.endswith("/prompt"):
            assert isinstance(body["text"], str) and "parts" not in body
            code = {"invalid": 400, "ambiguous": 503}.get(body["text"], 200)
            data = {"id": body["id"], "sessionID": "ses_worker", "type": "user"}
            reject_once = Path("reject-initial")
            if reject_once.exists() and body["text"] == reject_once.read_text():
                reject_once.unlink()
                code = 400
            if body["text"] == "wrong session":
                data["sessionID"] = "ses_wrong"
            if "mz_relay_peers" in body["text"]:
                assert connected
                status = "error" if Path("fail-probe").exists() else "completed"
                messages.append({"id": "response-" + body["id"], "type": "assistant", "content": [
                    {"type": "tool", "name": "mz_relay_peers", "state": {
                        "status": status, "input": {"key": "discard-me"}, "content": ["discard-me"]
                    }},
                    {"type": "tool", "name": "FAKE-PROVIDER-TOKEN", "state": {"status": "error"}},
                ]})
        else:
            code = 404
        self.send_response(204 if code == 200 and data is None else code)
        self.end_headers()
        if data is not None:
            self.wfile.write(json.dumps({"data": data}).encode())

    do_GET = do_POST = handle_request

with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
    print(json.dumps({"url": "http://127.0.0.1:" + str(server.server_port)}), flush=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    sys.stdin.read()
"""


@pytest.fixture
def launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LaunchRequest:
    executable = tmp_path / "opencode"
    executable.write_text(f"#!{sys.executable}\n{FAKE}")
    executable.chmod(0o700)
    monkeypatch.setenv("FAKE_ACCOUNT_KEY", "only-selected-account")
    monkeypatch.setenv(ORCHESTRATOR_AUTH_FILE, "/operator/auth")
    monkeypatch.setenv("OPENCODE_SIMULATE", "1")
    config_root = tmp_path / "isolated-relay"
    monkeypatch.setenv("MZ_RELAY_HOME", str(config_root))
    return LaunchRequest(
        attempt=AttemptRef.fresh("mzr-opencode"),
        profile=HarnessProfile(
            "fixture",
            Harness.OPENCODE,
            executable,
            "env",
            "openrouter/vendor/model#fast",
            Label.LOCAL,
            frozenset({"FAKE_ACCOUNT_KEY", "FAKE_OC_VERSION"}),
            ToolMode.READ_ONLY,
            ProfileScope.READ_ONLY,
        ),
        workspace=PreparedWorkspace(tmp_path, tmp_path / ".git", "a" * 40, None),
        resources=ResolvedResources(
            guides=(ResolvedGuide("guide", tmp_path / "guide", "Only the scoped guide."),),
            skills=(
                ResolvedSkill(
                    "scope", tmp_path / "source-skill", "# Scoped skill", SkillMode.PRELOAD, True
                ),
            ),
        ),
        auth_file=tmp_path / "attempt.auth",
    )


@pytest.fixture
def native(launch: LaunchRequest) -> Iterator[tuple[OpenCodeDriver, NativeSession]]:
    driver = OpenCodeDriver()
    session = driver.start(launch)
    try:
        yield driver, session
    finally:
        driver.stop(session)


def wire(launch: LaunchRequest) -> list[list[object]]:
    path = launch.workspace.path / "wire"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_v2_scope_and_delivery(
    launch: LaunchRequest, native: tuple[OpenCodeDriver, NativeSession]
) -> None:
    driver, session = native
    config = json.loads((launch.workspace.path / "config-received").read_text())
    mcp = config["mcp"]["servers"]["mz_relay"]
    assert mcp["protocol"] == "legacy"  # The stdio MCP dialect is independent of the V2 API.
    assert mcp["command"][-3:] == ["mcp", "--harness", "opencode"]
    assert mcp["cwd"] == str(launch.workspace.path)
    assert mcp["environment"][MANAGED_AUTH_FILE] == str(launch.auth_file)
    assert mcp["environment"]["MZ_RELAY_HOME"] == str(launch.workspace.path / "isolated-relay")
    assert ORCHESTRATOR_AUTH_FILE not in mcp["environment"]
    create = next(
        body for method, path, body in wire(launch) if (method, path) == ("POST", "/api/session")
    )
    assert isinstance(create, dict)
    assert create["model"] == {"providerID": "openrouter", "id": "vendor/model", "variant": "fast"}
    assert create["location"] == {"directory": str(launch.workspace.path)}
    assert {"action": "*", "resource": "*", "effect": "deny"} in create["permissions"]
    assert (Path(config["skills"][0]) / "scope" / "SKILL.md").read_text() == "# Scoped skill"
    assert Path(config["instructions"][0]).read_text() == "Only the scoped guide."
    assert driver.attach(session)
    assert not driver.attach(NativeSession("ses_other", session.pid))
    request = DeliveryRequest(session, "boss", launch.attempt.attempt_id, "peer message")
    assert driver.deliver(request) is DeliveryAcceptance.ACCEPTED
    assert driver.deliver(replace(request, body="invalid")) is DeliveryAcceptance.REJECTED
    for body in ("ambiguous", "wrong session"):
        assert driver.deliver(replace(request, body=body)) is DeliveryAcceptance.UNKNOWN
    posted = [body for _, path, body in wire(launch) if str(path).endswith("/prompt")]
    assert posted
    for call_body in posted:
        assert isinstance(call_body, dict)
        assert call_body.get("skills") == [{"id": "scope"}]
    assert all("ack" not in str(path) for _, path, _ in wire(launch))


@pytest.mark.parametrize("initial", ["", "Summarize this fixture."])
def test_empty_start_and_refresh_use_same_session(launch: LaunchRequest, initial: str) -> None:
    driver = OpenCodeDriver()
    session = driver.start(replace(launch, initial_prompt=initial))
    try:
        check_start_and_refresh(launch, driver, session, initial)
    finally:
        driver.stop(session)


def check_start_and_refresh(
    launch: LaunchRequest, driver: OpenCodeDriver, session: NativeSession, initial: str
) -> None:
    assert driver.probe(ProbeRequest(session, time.monotonic() + 4, False))
    assert driver.probe(ProbeRequest(session, time.monotonic() + 4, True))
    calls = wire(launch)
    prompts = [body for _, path, body in calls if path == "/api/session/ses_worker/prompt"]
    assert len(prompts) == 2 + bool(initial)
    assert all(isinstance(body, dict) for body in prompts)
    if initial:
        assert any(
            isinstance(body, dict)
            and body["text"] == initial
            and body.get("skills") == [{"id": "scope"}]
            for body in prompts
        )
    boot = prompts[0]
    assert isinstance(boot, dict)
    assert boot["skills"] == [{"id": "scope"}]
    assert calls.count(["POST", "/api/experimental/mcp/mz_relay/disconnect", {}]) == 1
    assert calls.count(["POST", "/api/experimental/mcp/mz_relay/connect", {}]) == 1
    assert DriverEvent("tool.completed", "mz_relay_peers") in driver.inspect(session).events
    assert "FAKE-PROVIDER-TOKEN" not in repr(driver.inspect(session))
    (launch.workspace.path / "fail-probe").touch()
    assert not driver.probe(ProbeRequest(session, time.monotonic() + 4, True))


def test_probe_deadline_and_concurrent_delivery(
    launch: LaunchRequest, native: tuple[OpenCodeDriver, NativeSession]
) -> None:
    driver, session = native
    with pytest.raises(TimeoutError):
        driver.probe(ProbeRequest(session, time.monotonic() - 1, False))
    with pytest.raises(TimeoutError):
        driver.probe(ProbeRequest(session, time.monotonic() + 0.04, False))
    previous_waits = sum(str(path).endswith("/wait") for _, path, _ in wire(launch))
    result: list[bool] = []
    thread = threading.Thread(
        target=lambda: result.append(
            driver.probe(ProbeRequest(session, time.monotonic() + 4, True))
        )
    )
    thread.start()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        waits = sum(str(path).endswith("/wait") for _, path, _ in wire(launch))
        if waits > previous_waits:
            break
        time.sleep(0.005)
    try:
        assert driver.attach(session)
        message = DeliveryRequest(session, "boss", launch.attempt.attempt_id, "concurrent")
        assert driver.deliver(message) is DeliveryAcceptance.REJECTED
    finally:
        thread.join(timeout=5)
    assert result == [True]


def test_probe_bounds_time_even_if_response_stays_active(
    launch: LaunchRequest, native: tuple[OpenCodeDriver, NativeSession]
) -> None:
    driver, session = native
    (launch.workspace.path / "slow-response").touch()
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        driver.probe(ProbeRequest(session, started + 0.2, False))
    assert time.monotonic() - started < 0.9


def test_explicit_initial_rejection_does_not_discard_prompt(launch: LaunchRequest) -> None:
    prompt = "Summarize the workspace."
    (launch.workspace.path / "reject-initial").write_text(prompt)
    driver = OpenCodeDriver()
    session = driver.start(replace(launch, initial_prompt=prompt))
    try:
        assert not driver.probe(ProbeRequest(session, time.monotonic() + 4, False))
        assert driver.probe(ProbeRequest(session, time.monotonic() + 4, True))
        submitted = [
            body.get("text")
            for _, path, body in wire(launch)
            if str(path).endswith("/prompt") and isinstance(body, dict)
        ]
        assert submitted.count(prompt) == 2
    finally:
        driver.stop(session)


def test_v1_and_implicit_model_are_rejected(
    launch: LaunchRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = OpenCodeDriver()
    with pytest.raises(ValueError, match="environment"):
        driver.validate(replace(launch.profile, account="named-oauth"))
    with pytest.raises(ValueError, match="provider/model"):
        driver.validate(replace(launch.profile, model="implicit"))
    monkeypatch.setenv("FAKE_OC_VERSION", "v1.19.5")
    with pytest.raises(ValueError, match=r"2\.4\.2"):
        driver.validate(launch.profile)


@pytest.mark.live_opencode
def test_live_managed_opencode_exact_profile(
    managed_rig: tuple[ServiceRig, ManagedIdentity], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opt in with MZ_U11_PROFILE, MZ_U11_ACCOUNT and MZ_U11_MODEL from managed.toml."""
    profile_id, account, model = (
        os.environ.get(name) for name in ("MZ_U11_PROFILE", "MZ_U11_ACCOUNT", "MZ_U11_MODEL")
    )
    if not profile_id or not account or not model:
        pytest.skip("set MZ_U11_PROFILE, MZ_U11_ACCOUNT and MZ_U11_MODEL to authorize live use")
    config = load_managed_config(Paths.from_env(os.environ, uid=os.getuid(), pw_home=user_home()))
    assert config is not None, "missing managed profile configuration"
    assert profile_id in config.profiles, "unknown approved profile"
    profile = config.profiles[profile_id]
    assert (account, model) == (profile.account, profile.model), "approved profile facts changed"
    assert account == "env", "the live probe requires the scoped environment profile"
    assert any(profile.executable.is_relative_to(root) for root in config.executable_roots), (
        "profile executable is outside trusted roots"
    )
    rig, identity = managed_rig
    monkeypatch.setenv("MZ_RELAY_HOME", str(rig.home))
    worker = add_worker(identity, "opencode-probe")
    attempt = register_attempt(identity, worker, rig.home)
    proof = auth_file(rig.home / "worker.auth", worker, attempt.attempt_id, PROOF)
    request = LaunchRequest(
        attempt,
        profile,
        PreparedWorkspace(rig.home, rig.home / ".git", "a" * 40, None),
        ResolvedResources(
            skills=(
                ResolvedSkill(
                    "probe",
                    rig.home / "fixture.md",
                    "---\nname: probe\ndescription: Scoped probe skill\n---\n"
                    "For the probe, call the requested peers tool and finish.\n",
                    SkillMode.PRELOAD,
                    True,
                ),
            ),
        ),
        auth_file=proof,
        probe_timeout_s=90,
    )
    driver = OpenCodeDriver()
    with service_wire(rig):
        session = driver.start(request)
        try:
            assert driver.attach(session)
            for refresh in (False, True):
                assert driver.probe(ProbeRequest(session, time.monotonic() + 90, refresh))
                assert worker in rig.store.ready_names({worker: attempt.attempt_id})
            assert DriverEvent("tool.completed", "mz_relay_peers") in driver.inspect(session).events
            print(
                f"OpenCode profile={profile_id} account={account} model={model} "
                f"session={session.reference}"
            )
        finally:
            driver.stop(session)

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, nullcontext
import io
import json
import os
import subprocess
import threading
import time
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from proofmesh import host_drain, host_upgrade, server
from proofmesh.db import ProofMeshDB
from proofmesh.host_drain import HostDrain, UpgradeControl
from proofmesh.host_upgrade import Deployment, control
from proofmesh.server import ProofMeshHTTPServer
from proofmesh.service import ProofMeshService
from proofmesh.verifier import Verifier
from proofmesh.verifier_pool import RemoteVerifier
from proofmesh.worker import VerifierWorker
from test_mcp_and_merger import http, rpc
from test_v03_planner_and_flex import call, success
from test_v20a_multi_planner_dispatch import roster, task


pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux Host deployment")


def wait_until_drained(command):
    # The HTTP client can receive the response before the handler releases its request slot.
    deadline = time.monotonic() + 2
    while not (state := command("status"))["ready"]:
        assert time.monotonic() < deadline, state
        time.sleep(0.01)


@contextmanager
def operating_host(service, socket_path, tokens=None):
    with ProofMeshHTTPServer(("127.0.0.1", 0), service, tokens=tokens) as server:
        server.upgrade_control = UpgradeControl(server, socket_path)
        serving = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        serving.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            serving.join()


@pytest.mark.parametrize("remote", [False, True])
def test_upgrade_drains_accepted_submission(tmp_path, monkeypatch, remote):
    keys, tokens = roster(owner="planner", peer="prover", verifier="verifier")
    entered, release = threading.Event(), threading.Event()
    with closing(ProofMeshDB(tmp_path / "board.db")) as db:
        verifier = RemoteVerifier(db, "mock", l1_timeout=5) if remote else Verifier("mock")
        service = ProofMeshService(db, verifier)
        original = verifier.verify

        def delayed(*args, **kwargs):
            entered.set()
            assert release.wait(4)
            return original(*args, **kwargs)

        with operating_host(service, tmp_path / "control", tokens) as base, ExitStack() as workers:
            if remote:
                worker = VerifierWorker(base, token=keys["verifier"], worker_id="v", backend="mock", poll_wait=.1)
                worker._heartbeat()
                workers.enter_context(worker)
            try:
                success(base, keys["owner"], "create_task", **task("toy"))
                claim = success(base, keys["peer"], "claim_node", node_id="toyRoot", agent_id="peer",
                                model_id="gpt-5.4")
                monkeypatch.setattr(verifier, "verify", delayed)
                args = dict(node_id="toyRoot", agent_id="peer", proof_body="by trivial",
                            lease_epoch=claim["lease_epoch"], submission_id="once")
                with ThreadPoolExecutor(1) as clients, control(tmp_path / "control") as command:
                    result = clients.submit(success, base, keys["peer"], "submit_proof", **args)
                    assert entered.wait(2)
                    assert command("drain")["business"] == 1
                    with pytest.raises(HTTPError) as rejected:
                        success(base, keys["peer"], "submit_proof", **args)
                    assert rejected.value.code == 503 and rejected.value.headers["Retry-After"]
                    peer = keys["peer"]
                    status, body = http(base, "/mcp", rpc("initialize"), token=peer)
                    assert status == 200 and "protocolVersion" in json.loads(body)["result"]
                    initialized = rpc("notifications/initialized", id=None)
                    assert http(base, "/mcp", initialized, token=peer) == (202, b"")
                    success(base, peer, "renew_lease", node_id="toyRoot", agent_id="peer")
                    for packet in (rpc("notifications/initialized"), rpc("notifications/other", id=None)):
                        with pytest.raises(HTTPError) as blocked:
                            http(base, "/mcp", packet, token=peer)
                        assert blocked.value.code == 503
                    release.set()
                    assert result.result(timeout=5)["ok"]
                    wait_until_drained(command)
                    with pytest.raises(HTTPError) as sealed:
                        http(base, "/api/health", token=keys["peer"])
                    assert sealed.value.code == 503
                # Disconnect simulates a cancelled deployment.
                with control(tmp_path / "control") as command:
                    assert command("status")["phase"] == "serving"
                assert success(base, keys["peer"], "submit_proof", **args)["ok"]
                with db.transaction(write=False) as conn:
                    assert conn.execute("SELECT count(*) FROM submission_receipts").fetchone()[0] == 1
            finally:
                release.set()


def test_idle_worker_poll_does_not_delay_cutover(tmp_path):
    with closing(ProofMeshDB(tmp_path / "board.db")) as db:
        svc = ProofMeshService(db, RemoteVerifier(db, "mock"))
        with operating_host(svc, tmp_path / "control") as base:
            with ThreadPoolExecutor(1) as clients, control(tmp_path / "control") as command:
                waiting = clients.submit(http, base, "/api/verifiers/jobs/claim",
                                         dict(worker_id="idle", backend="mock", wait_seconds=30))
                for _ in range(100):
                    with db.transaction(write=False) as conn:
                        if conn.execute("SELECT 1 FROM verifier_workers").fetchone():
                            break
                    time.sleep(.01)
                else:
                    pytest.fail("long poll did not register")
                assert command("drain")["phase"] == "sealed"
                assert waiting.result(timeout=1)[0] == 200
                wait_until_drained(command)


def test_certificate_delivery_finishes_before_seal(tmp_path):
    from test_verifier_admission import _json, _policy, _register

    policy = tmp_path / "policy.json"
    _policy(policy)
    keys, tokens = roster(exporter="draft_verifier")
    with closing(ProofMeshDB(tmp_path / "state.db")) as db:
        pool = RemoteVerifier(db, "lean", admission_policy=policy)
        service = ProofMeshService(db, pool)
        service.create_task(**task("toy"))
        source = "-- test fixture"
        with db.transaction() as conn:
            conn.execute("UPDATE tasks SET merged_source=? WHERE task_id='toy'", (source,))
            pool.certificates.schedule(conn, "toy", 0, source)
        with operating_host(service, tmp_path / "control", tokens) as base:
            token = keys["exporter"]
            session = _register(base, token, "advance", tier="advanced")
            grant = dict(session=session, worker_id="advance")
            path = "/api/verifiers/certificates/"
            job = _json(base, path + "claim", token, grant)["job"]
            lease = dict(grant, merge_version=job["merge_version"], lease_epoch=job["lease_epoch"])
            with control(tmp_path / "control") as command:
                assert command("drain")["phase"] == "draining"
                assert _json(base, path + "claim", token, grant) == {"job": None}
                with pytest.raises(HTTPError) as denied:
                    _json(base, path + "claim", token, dict(grant, session="unknown"))
                assert denied.value.code in (400, 403)
                assert _json(base, path + "toy/heartbeat", token, lease)["ok"]
                assert _json(base, path + "toy/complete", token, dict(lease, error="fixture"))["ok"]
                wait_until_drained(command)


def test_final_handoff_finishes_before_stop(tmp_path, monkeypatch):
    from test_exploration import orders, setup_task

    keys, tokens = roster(lead="planner", admin="admin", alice="prover")
    entered, release = threading.Event(), threading.Event()
    drain = HostDrain()
    monkeypatch.setattr(server, "HostDrain", lambda: drain)
    with closing(ProofMeshDB(tmp_path / "state.db")) as db:
        service = ProofMeshService(db, Verifier("mock"))
        setup_task(service)
        wid, = orders(service, ["report results"])
        publish = service.publish_exploration

        def delayed(**args):
            entered.set()
            assert release.wait(5)
            return publish(**args)

        with operating_host(service, tmp_path / "control", tokens) as base, control(tmp_path / "control") as command:
            lease = success(base, keys["alice"], "claim_exploration", work_id=wid, agent_id="alice", model_id="gpt-5.4")
            delegated = lease["delegation_token"]
            success(base, keys["admin"], "update_task_policy", task_id="toy", exploration_enabled=False)
            args = dict(work_id=wid, agent_id="alice", epoch=lease["epoch"], content="next step", category="handoff")
            assert drain.enter() and drain.start_business()  # Earlier work keeps the drain open.
            assert command("drain")["phase"] == "draining"
            for extra in ({"category": "observation"}, {"target_work": wid}, {"obstacle": "open question"}):
                with pytest.raises(HTTPError) as blocked:
                    call(base, delegated, "publish_exploration", **{**args, **extra})
                assert blocked.value.code == 503
            invalid = call(base, delegated, "publish_exploration", **{**args, "epoch": args["epoch"] + 1})
            assert invalid["error"]["code"] == -32003
            monkeypatch.setattr(service, "publish_exploration", delayed)
            with ThreadPoolExecutor(1) as clients:
                result = clients.submit(success, base, delegated, "publish_exploration", **args)
                try:
                    assert entered.wait(2)
                    drain.leave(True)
                    state = command("status")
                    assert state["requests"] >= 1 and not state["ready"]
                finally:
                    release.set()
                event_id = result.result(timeout=5)["event_id"]
            wait_until_drained(command)
            assert command("commit-stop")["phase"] == "stopping"
            with db.transaction(write=False) as conn:
                event = conn.execute("SELECT kind, content FROM exploration_events WHERE event_id=?", (event_id,)).fetchone()
                assert tuple(event) == ("handoff", "next step")


def test_stdio_preserves_upgrade_retry_hint(tmp_path):
    keys, tokens = roster(peer="prover")
    with closing(ProofMeshDB(tmp_path / "board.db")) as db:
        service = ProofMeshService(db, Verifier("mock"))
        with operating_host(service, tmp_path / "control", tokens) as base, control(tmp_path / "control") as command:
            assert command("drain")["ready"]
            messages = [rpc("ping", id=7), rpc("notifications/initialized", id=None), rpc("ping", id=8)]
            process = subprocess.run([sys.executable, "-m", "proofmesh.mcp_stdio", "--url", base + "/mcp"],
                                     env={**os.environ, "PROOFMESH_TOKEN": keys["peer"]}, text=True,
                                     input="".join(json.dumps(msg) + "\n" for msg in messages),
                                     capture_output=True, check=True, timeout=10)
            replies = [json.loads(line) for line in process.stdout.splitlines()]
            assert [reply["id"] for reply in replies] == [7, 8]
            for reply in replies:
                assert reply["error"] == dict(code=-32011, message="Host upgrade in progress",
                                              data={"http_status": 503, "retry_after_seconds": 2})


def test_stdio_upgrade_refusal_preserves_last_submit_call(tmp_path):
    keys, tokens = roster(owner="planner", peer="prover")
    with closing(ProofMeshDB(tmp_path / "board.db")) as db:
        service = ProofMeshService(db, Verifier("mock"))
        socket_path = tmp_path / "control"
        with operating_host(service, socket_path, tokens) as base:
            success(base, keys["owner"], "create_task", **task("toy"))
            claim = success(base, keys["peer"], "claim_node", node_id="toyRoot", agent_id="peer", model_id="gpt-5.4")
            arguments = dict(node_id="toyRoot", agent_id="peer", proof_body="by trivial",
                             lease_epoch=claim["lease_epoch"], submission_id="retry-once")
            submit = dict(name="submit_proof", arguments=arguments)
            with subprocess.Popen([sys.executable, "-m", "proofmesh.mcp_stdio", "--url", base + "/mcp", "--max-calls", "1"],
                                  env={**os.environ, "PROOFMESH_TOKEN": keys["peer"]},
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proxy:
                with control(socket_path) as command:
                    assert command("drain")["ready"]
                    for msg in (rpc("tools/call", submit, id=1), rpc("ping", id=9)):
                        proxy.stdin.write(json.dumps(msg) + "\n")
                    proxy.stdin.flush()
                    for expected_id in (1, 9):
                        refused = json.loads(proxy.stdout.readline())
                        assert refused["id"] == expected_id and refused["error"]["code"] == -32011
                    with db.transaction(write=False) as conn:
                        assert conn.execute("SELECT count(*) FROM submission_receipts").fetchone()[0] == 0
                with control(socket_path) as command:
                    assert command("status")["phase"] == "serving"
                # The retry is the final submission (still allowed at the cap); a following
                # work-starting call is the one that reports the exhausted local budget.
                requests = [rpc("tools/call", submit, id=2),
                            rpc("tools/call", {"name": "verify_draft",
                                               "arguments": {"node_id": "toyRoot", "agent_id": "peer"}}, id=3)]
                output, _ = proxy.communicate("".join(json.dumps(req) + "\n" for req in requests), timeout=5)
                retried, capped = map(json.loads, output.splitlines())
                assert "result" in retried and not retried["result"]["isError"], retried
                assert capped["error"]["code"] == -32010
                assert proxy.returncode == 0
            with db.transaction(write=False) as conn:
                assert conn.execute("SELECT count(*) FROM submission_receipts").fetchone()[0] == 1


def test_committed_stop_survives_control_disconnect(tmp_path):
    with closing(ProofMeshDB(tmp_path / "board.db")) as db:
        service = ProofMeshService(db, Verifier("mock"))
        with operating_host(service, tmp_path / "control") as base:
            with control(tmp_path / "control") as command:
                assert command("drain")["ready"]
                assert command("commit-stop")["phase"] == "stopping"
            with control(tmp_path / "control") as observer:
                assert observer("status")["phase"] == "stopping"
                with pytest.raises(HTTPError) as denied:
                    http(base, "/api/tasks", task("late"))
                assert denied.value.code == 503
            assert not service.list_tasks()


@pytest.fixture
def interrupted_upgrade(tmp_path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    old.mkdir()
    new.mkdir()
    (tmp_path / "current").symlink_to(new)
    args = SimpleNamespace(root=tmp_path, port=None, unit=None, socket=None, user=None, health_timeout=0)
    deploy = Deployment(args)
    systemd = dict(user=True, uid=os.geteuid(), unit="custom.service", socket=str(tmp_path / "sock"), port=9123)
    record = dict(old=str(old), new=str(new), mode="local", previous="1.0.0", target="2.0.0",
                  systemd=systemd, activation_requested=False)
    deploy.write_journal(record)
    return deploy, record


@pytest.mark.parametrize("option,value", [("unit", "wrong.service"), ("port", 1234), ("user", False),
                                          ("socket", "/tmp/wrong"), ("current", "unknown"), ("legacy", None)])
def test_recovery_rejects_conflicts_before_systemctl(interrupted_upgrade, monkeypatch, option, value):
    deploy, record = interrupted_upgrade
    if option == "current":
        deploy.current.unlink()
        deploy.current.symlink_to(deploy.root / value)
    elif option == "legacy":
        del record["systemd"]
        deploy.write_journal(record)
    else:
        setattr(deploy.args, option, value)
    monkeypatch.setattr(deploy, "systemctl", lambda *args: pytest.fail(f"unexpected systemctl {args}"))
    with pytest.raises(ValueError):
        deploy.recover()
    assert deploy.journal.exists()


@pytest.mark.parametrize("candidate_port,candidate_mode,bad_health", [
    (9123, "local", []),
    (9123, "local", {"ok": "false", "version": "2.0.0", "verifier_mode": "local"}),
    (9123, "remote", {"ok": True, "version": "2.0.0", "verifier_mode": "remote"}),
    (9124, "local", {"ok": True, "version": "2.0.0", "verifier_mode": "local"}),
])
def test_recovery_rolls_back_unready_candidate(
        interrupted_upgrade, monkeypatch, candidate_port, candidate_mode, bad_health):
    deploy, record = interrupted_upgrade
    phases = {"old": "starting", "new": "starting"}

    def command(name):
        release = deploy.current.resolve()
        if name == "activate":
            assert release.name == "old"
            phases["old"] = "serving"
        port = candidate_port if release.name == "new" else 9123
        return dict(phase=phases[release.name], pid=42, venv=str(release), port=port, journal=str(deploy.journal),
                    version=record["target" if release.name == "new" else "previous"],
                    mode=candidate_mode if release.name == "new" else "local")

    def manager(*args):
        assert deploy.args.unit == "custom.service" and deploy.args.user is True
        return "42" if args == ("show", "--property=MainPID", "--value") else ""

    def endpoint(request, **kwargs):
        assert request.full_url == "http://127.0.0.1:9123/api/health"
        assert request.get_header("Authorization") == "Bearer test-only-health-token"
        assert candidate_port == 9123 or deploy.current.resolve().name == "old"
        health = bad_health if deploy.current.resolve().name == "new" else dict(
            ok=True, version=record["previous"], verifier_mode="local")
        return io.BytesIO(json.dumps(health).encode())

    monkeypatch.setenv("PROOFMESH_UPGRADE_TOKEN", "test-only-health-token")
    monkeypatch.setattr(deploy, "systemctl", manager)
    monkeypatch.setattr(host_upgrade, "control", lambda path: nullcontext(command))
    monkeypatch.setattr(host_upgrade, "build_opener", lambda *args: SimpleNamespace(open=endpoint))
    deploy.recover()
    assert phases == {"old": "serving", "new": "starting"}
    assert str(deploy.current.resolve()) == record["old"] and not deploy.journal.exists()


def test_control_rejects_incomplete_status(tmp_path, monkeypatch):
    with closing(ProofMeshDB(tmp_path / "db")) as db:
        svc = ProofMeshService(db, Verifier("mock"))
        with operating_host(svc, tmp_path / "control"):
            monkeypatch.setattr(HostDrain, "status", lambda self, server: {"phase": "starting"})
            with control(tmp_path / "control") as command, pytest.raises(ValueError, match="control response"):
                command("status")


def test_recovery_keeps_candidate_with_unknown_activation(interrupted_upgrade, monkeypatch):
    deploy, record = interrupted_upgrade
    record["activation_requested"] = True
    deploy.write_journal(record)
    calls = []

    def malformed_control(path):
        raise ValueError("invalid Host control response")

    monkeypatch.setattr(host_upgrade, "control", malformed_control)
    monkeypatch.setattr(deploy, "systemctl", lambda *args: calls.append(args))
    with pytest.raises(RuntimeError, match="activation uncertain"):
        deploy.recover()
    assert ("stop",) not in calls
    assert str(deploy.current.resolve()) == record["new"] and deploy.journal.exists()


@pytest.mark.parametrize("changes,can_restore", [
    ({}, True),
    ({"ActiveState": "inactive", "SubState": "dead", "ControlGroup": "/host.service", "TasksCurrent": "0"}, True),
    ({"ActiveState": "activating", "SubState": "auto-restart"}, False),
    ({"MainPID": "42"}, False),
    ({"ControlPID": "42"}, False),
    ({"Job": "123"}, False),
    ({"ControlGroup": "/host.service", "TasksCurrent": "2"}, False),
    ({"ControlGroup": "/host.service"}, False),
    ({"Job": None}, False),
    ({"LoadState": "not-found"}, False),
])
def test_recover_approved_candidate_after_start_failure(interrupted_upgrade, monkeypatch, changes, can_restore):
    deploy, record = interrupted_upgrade
    record.update(activation_requested=True, approved_release="new")
    deploy.write_journal(record)
    properties = dict(LoadState="loaded", ActiveState="failed", SubState="failed", MainPID="0", ControlPID="0",
                      Job="", ControlGroup="", TasksCurrent="[not set]")
    properties.update(changes)
    actions = []

    def systemctl(action, *args):
        assert deploy.args.unit == record["systemd"]["unit"] and deploy.args.user
        if action == "show":
            return "\n".join(f"{k}={v}" for k, v in properties.items() if v is not None)
        if action == "list-units":
            return ""
        selected = deploy.current.resolve().name
        actions.append((action, selected))
        if action == "start" and selected == "new":
            raise subprocess.CalledProcessError(1, "systemctl start")

    def ready(version, mode, *, record, side):
        assert (version, mode, side) == (record["previous"], record["mode"], "old")
        actions.append(("ready", side))

    monkeypatch.setattr(deploy, "systemctl", systemctl)
    monkeypatch.setattr(deploy, "ready", ready)
    if can_restore:
        deploy.recover()
        expected = [("start", "new")]
        if properties["ActiveState"] == "failed":
            expected.append(("reset-failed", "old"))
        assert actions == expected + [("start", "old"), ("ready", "old")]
        assert str(deploy.current.resolve()) == record["old"] and not deploy.journal.exists()
    else:
        with pytest.raises(RuntimeError, match="activation uncertain"):
            deploy.recover()
        assert actions == [("start", "new")]
        assert str(deploy.current.resolve()) == record["new"] and deploy.journal.exists()


@pytest.mark.parametrize("old_selected", [False, True], ids=["automatic-rollback", "recover-old"])
@pytest.mark.parametrize("state,loaded", [("failed", True), ("inactive", True), ("inactive", False)])
def test_start_limit_before_candidate_approval(interrupted_upgrade, monkeypatch, old_selected, state, loaded):
    deploy, record = interrupted_upgrade
    if old_selected:
        host_upgrade.select_release(deploy.root, record["old"])
    else:
        deploy.bind_target(record["systemd"])
    limited = loaded
    actions = []

    def systemctl(action, *args):
        nonlocal limited
        if action == "show":
            substate = "dead" if state == "inactive" else "failed"
            return (f"LoadState=loaded\nActiveState={state}\nSubState={substate}\n"
                    "Job=\nMainPID=0\nControlPID=0\nControlGroup=")
        if action == "list-units":
            return "custom.service loaded inactive dead" if loaded else ""
        actions.append(action)
        if action == "reset-failed":
            assert loaded
            limited = False
        if action == "start":
            assert deploy.current.resolve() == Path(record["old"]) and not limited

    def ready(version, mode, *, record, side):
        assert (version, mode, side) == (record["previous"], record["mode"], "old")
        actions.append("ready")

    monkeypatch.setattr(deploy, "systemctl", systemctl)
    monkeypatch.setattr(deploy, "ready", ready)
    if old_selected:
        deploy.recover()
    else:
        deploy.restore(record)
    expected = [] if old_selected else ["stop"]
    if loaded:
        expected.append("reset-failed")
    assert actions == expected + ["start", "ready"]
    assert not deploy.journal.exists()


@pytest.mark.parametrize("side", ["old", "new"])
def test_restart_after_activation_admits_business(interrupted_upgrade, monkeypatch, side):
    deploy, record = interrupted_upgrade
    version = record["target" if side == "new" else "previous"]
    monkeypatch.setattr(host_drain, "__version__", version)
    monkeypatch.setattr(sys, "prefix", record[side])
    port = record["systemd"]["port"]

    def command(name):
        if name == "activate":
            assert host_drain.startup_phase(deploy.journal, port, "local") == "serving"
            return {"phase": "serving"}
        return {"phase": "starting"}

    monkeypatch.setattr(host_upgrade, "control", lambda path: nullcontext(command))
    monkeypatch.setattr(deploy, "check", lambda *args: None)
    assert host_drain.startup_phase(deploy.journal, port, "local") == "starting"
    deploy.ready(version, "local", record=record, side=side)
    assert host_drain.startup_phase(deploy.journal, port, "local") == "serving"
    assert host_drain.startup_phase(deploy.journal, port, "remote") == "starting"
    monkeypatch.setattr(sys, "prefix", record["old" if side == "new" else "new"])
    assert host_drain.startup_phase(deploy.journal, port, "local") == "starting"


@pytest.mark.parametrize("activation_requested", [False, True])
def test_restore_rejects_another_pid_before_stop(interrupted_upgrade, monkeypatch, activation_requested):
    deploy, record = interrupted_upgrade
    record["activation_requested"] = activation_requested
    deploy.bind_target(record["systemd"])
    state = dict(phase="starting", version=record["target"], mode="local", pid=111, port=deploy.args.port + 1,
                 journal=str(deploy.journal), venv=record["new"])
    monkeypatch.setattr(host_upgrade, "control", lambda path: nullcontext(lambda name: state))

    def manager(*args):
        assert args == ("show", "--property=MainPID", "--value")
        return "222"

    monkeypatch.setattr(deploy, "systemctl", manager)
    with pytest.raises(ValueError, match="does not belong"):
        deploy.restore(record)
    assert str(deploy.current.resolve()) == record["new"] and deploy.journal.exists()


@pytest.mark.parametrize("persistent", [True, False])
def test_activation_requires_successful_journal_write(interrupted_upgrade, monkeypatch, persistent):
    deploy, record = interrupted_upgrade
    deploy.args.health_timeout = 0 if persistent else 3
    original = deploy.write_journal
    writes = []
    activations = []

    def write(value):
        assert not record["activation_requested"]
        writes.append(True)
        if persistent or len(writes) == 1:
            raise OSError("injected write error")
        original(value)

    def command(name):
        if name == "activate":
            assert json.loads(deploy.journal.read_text())["approved_release"] == "new"
            activations.append(name)
            return {"phase": "serving"}
        return {"phase": "starting"}

    monkeypatch.setattr(deploy, "write_journal", write)
    monkeypatch.setattr(host_upgrade, "control", lambda path: nullcontext(command))
    monkeypatch.setattr(deploy, "check", lambda *args: None)
    if persistent:
        with pytest.raises(host_upgrade.ApprovalPersistenceError):
            deploy.ready(record["target"], "local", record=record, side="new")
        assert not activations and not record["activation_requested"]
        assert not json.loads(deploy.journal.read_text())["activation_requested"]
    else:
        deploy.ready(record["target"], "local", record=record, side="new")
        assert len(writes) == 2 and activations == ["activate"]


def test_restarted_host_serves_mcp_before_journal_cleanup(interrupted_upgrade, monkeypatch):
    deploy, record = interrupted_upgrade
    control_path = deploy.root / "control"
    deploy.current.unlink()
    deploy.current.symlink_to(sys.prefix)
    record.update(new=str(deploy.current.resolve()), target=host_drain.__version__)
    record["systemd"]["socket"] = str(control_path)
    deploy.write_journal(record)
    serve_forever = ProofMeshHTTPServer.serve_forever

    def exercise(host):
        thread = threading.Thread(target=serve_forever, args=(host, 0.01))
        thread.start()
        try:
            if deploy.args.port is None:
                assert host.drain.phase == "starting"
                record["systemd"]["port"] = host.server_port
                deploy.bind_target(record["systemd"])
                deploy.ready(record["target"], "local", record=record, side="new")
            else:
                base = f"http://127.0.0.1:{host.server_port}"
                result = success(base, None, "create_task", **task("restart"))
                assert result["task_id"] == "restart"
        finally:
            host.shutdown()
            thread.join()

    monkeypatch.setattr(deploy, "systemctl", lambda *args: str(os.getpid()))
    monkeypatch.setattr(ProofMeshHTTPServer, "serve_forever", exercise)
    args = ["--no-auto-discover", "--verifier-backend", "mock", "--db", str(deploy.root / "state.db"),
            "--upgrade-socket", str(control_path), "--upgrade-journal", str(deploy.journal)]
    server.main([*args, "--port", "0"])
    assert deploy.journal.exists()
    server.main([*args, "--port", str(deploy.args.port)])


@pytest.mark.parametrize("install_ok", [True, False])
def test_prepare_under_private_umask(tmp_path, monkeypatch, install_ok):
    deploy = Deployment(SimpleNamespace(root=tmp_path, source=None))
    # Exercise the real venv layout without fetching packages.
    monkeypatch.setattr(host_upgrade.venv.EnvBuilder, "_setup_pip", lambda self, context: None)

    def install(version, *, source, python_executable):
        release = Path(python_executable).parents[1]
        package = next(release.glob("lib/python*/site-packages")) / "fixture.py"
        package.write_text("# installed test module\n")
        for path in (release.parent, release, release / "bin", release / "lib", package.parent.parent, package.parent):
            assert path.stat().st_mode & 0o777 == 0o755
        for path in (release / "pyvenv.cfg", package):
            assert path.stat().st_mode & 0o777 == 0o644
        if not install_ok:
            raise OSError("test installation failed")
        for name in ("proofmesh-server", "proofmesh-host-upgrade"):
            (release / "bin" / name).symlink_to("/bin/true")
        return {"ok": True}

    monkeypatch.setattr(host_upgrade, "perform_upgrade", install)
    original = os.umask(0o077)
    try:
        if install_ok:
            deploy.prepare("2.0.0")
        else:
            with pytest.raises(OSError, match="test installation failed"):
                deploy.prepare("2.0.0")
    finally:
        after = os.umask(original)
    assert after == 0o077


@pytest.mark.parametrize("broken_entry", ["missing", "unsupported-recover"])
def test_switch_requires_working_recovery_entry_before_drain(tmp_path, monkeypatch, broken_entry):
    args = SimpleNamespace(root=tmp_path, port=None, unit=None, socket=None, user=None, source=None)
    deploy = Deployment(args)
    old = tmp_path / "old"
    old.mkdir()
    deploy.current.symlink_to(old)
    (tmp_path / "compatible-releases").write_text("1.0.0 2.0.0")
    commands = []

    def command(name):
        commands.append(name)
        assert name == "status"
        return dict(version="1.0.0", mode="local")

    def install(version, *, source, python_executable):
        bin_dir = Path(python_executable).parent
        bin_dir.mkdir()
        (bin_dir / "proofmesh-server").symlink_to(sys.executable)
        if broken_entry == "unsupported-recover":
            # A runnable entry that accepts --help but rejects --recover.
            (bin_dir / "proofmesh-host-upgrade").symlink_to(sys.executable)
        return {"ok": True}

    monkeypatch.setattr(host_upgrade, "control", lambda path: nullcontext(command))
    monkeypatch.setattr(deploy, "check", lambda *args: None)
    monkeypatch.setattr(host_upgrade.venv.EnvBuilder, "create", lambda self, path: None)
    monkeypatch.setattr(host_upgrade, "perform_upgrade", install)
    expected = FileNotFoundError if broken_entry == "missing" else subprocess.CalledProcessError
    with pytest.raises(expected):
        deploy.switch("2.0.0")
    assert commands == ["status"] and deploy.current.resolve() == old and not deploy.journal.exists()

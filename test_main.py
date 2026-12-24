"""Tests for the cli-runner service. Uses stub CLI scripts so no real CLI or
auth is needed."""

import asyncio
import os
import stat
import sys
import textwrap
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent))

import main  # noqa: E402


@pytest.fixture(autouse=True)
def _allow_testclient_address(monkeypatch):
    # TestClient reports the client host as "testclient", which is not an IP;
    # tests that exercise the allowlist set their own value.
    monkeypatch.setenv("CLI_ALLOWED_IPS", "*")
    monkeypatch.delenv("CLI_AGENT_TOOLS", raising=False)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    # A stub binary that ignores its args and prints a known JSON array
    stub = tmp_path / "stub-cmd"
    stub.write_text(textwrap.dedent("""\
        #!/usr/bin/env bash
        echo '[{"ok":true}]'
    """))
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

    fake_home = tmp_path / "fake-user-home"
    fake_home.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("CLI_TOKEN", "secret")
    monkeypatch.setenv("CMD_BIN", str(stub))
    monkeypatch.setenv("AGY_BIN", str(stub))
    monkeypatch.setenv("CLI_WORKSPACE_DIR", str(tmp_path / "ws"))

    for mod in ("main",):
        sys.modules.pop(mod, None)
    sys.path.insert(0, str(Path(__file__).parent))
    import main  # noqa: E402
    return TestClient(main.app)


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["auth_configured"] is True
    assert body["in_flight"] == 0
    assert body["waiting"] == 0
    assert body["max_concurrency"] >= 1
    assert "active_jobs" in body
    assert "queued_jobs" in body


def test_ready_requires_matching_shared_token(client):
    response = client.get("/ready", headers={"X-CLI-Token": "secret"})

    assert response.status_code == 200
    body = response.json()
    assert body["ready"] is True
    assert body["auth_configured"] is True


def test_ready_rejects_missing_or_wrong_shared_token(client):
    assert client.get("/ready").status_code == 401
    assert client.get("/ready", headers={"X-CLI-Token": "wrong"}).status_code == 401


def test_ready_reports_unconfigured_runner(monkeypatch, client):
    # The fixture reloads the application module so environment overrides do
    # not leak between clients; patch the module actually backing this app.
    monkeypatch.setattr(sys.modules["main"], "CLI_TOKEN", "")

    response = client.get("/ready", headers={"X-CLI-Token": "secret"})

    assert response.status_code == 503
    assert response.json()["detail"] == "Service has no CLI_TOKEN configured."


def test_run_returns_cli_stdout(client):
    r = client.post(
        "/run",
        headers={"X-CLI-Token": "secret"},
        json={"provider": "cmdcode", "prompt": "analyze"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["response"] == '[{"ok":true}]'
    assert body["error"] is None


def test_missing_token_rejected(client):
    r = client.post("/run", json={"provider": "cmdcode", "prompt": "x"})
    assert r.status_code == 401


def test_bad_token_rejected(client):
    r = client.post(
        "/run",
        headers={"X-CLI-Token": "wrong"},
        json={"provider": "cmdcode", "prompt": "x"},
    )
    assert r.status_code == 401


def test_unknown_provider_rejected(client):
    r = client.post(
        "/run",
        headers={"X-CLI-Token": "secret"},
        json={"provider": "gpt5", "prompt": "x"},
    )
    assert r.status_code == 400


def test_default_concurrency_is_raised_from_the_old_serialised_default(client):
    body = client.get("/health").json()
    assert body["max_concurrency"] >= 3


def test_argv_never_includes_continuation_flag():
    sys.modules.pop("main", None)
    import main
    for kind in ("cmd", "agy"):
        argv = main._build_argv(kind, "some prompt", model=None, effort=None)
        assert "-c" not in argv
        assert "--continue" not in argv


def test_effort_flag_added_when_requested():
    sys.modules.pop("main", None)
    import main
    for kind in ("cmd", "agy"):
        argv = main._build_argv(kind, "prompt", model=None, effort="low")
        assert "--effort" in argv
        assert argv[argv.index("--effort") + 1] == "low"


def test_effort_not_added_by_default():
    sys.modules.pop("main", None)
    import main
    for kind in ("cmd", "agy"):
        argv = main._build_argv(kind, "prompt", model=None, effort=None)
        assert "--effort" not in argv


def test_agent_tools_are_not_auto_approved_by_default():
    sys.modules.pop("main", None)
    import main
    cmd_argv = main._build_argv("cmd", "prompt", model=None, effort=None)
    agy_argv = main._build_argv("agy", "prompt", model=None, effort=None)
    assert "--yolo" not in cmd_argv
    assert "--dangerously-skip-permissions" not in agy_argv
    # Plan mode makes headless agy reach for a denied command tool and return
    # no answer (or stall until --print-timeout); it must never be passed.
    assert "--mode" not in agy_argv
    assert "--sandbox" in agy_argv
    assert "--disable-slash-commands" in agy_argv
    # Denied tools end the turn with no answer, so the model is told it has none.
    prompt_arg = agy_argv[agy_argv.index("--prompt") + 1]
    assert prompt_arg.startswith(main._AGY_NO_TOOLS_PREAMBLE)
    assert prompt_arg.endswith("\n\nprompt")


def test_agent_tools_auto_approval_is_explicit_opt_in(monkeypatch):
    monkeypatch.setenv("CLI_AGENT_TOOLS", "1")
    sys.modules.pop("main", None)
    import main
    assert "--yolo" in main._build_argv("cmd", "prompt", model=None, effort=None)
    agy_argv = main._build_argv("agy", "prompt", model=None, effort=None)
    assert "--dangerously-skip-permissions" in agy_argv
    assert "--mode" not in agy_argv
    assert agy_argv[agy_argv.index("--prompt") + 1] == "prompt"


@pytest.mark.parametrize("host", ["127.0.0.1", "172.17.0.2", "172.18.5.9", "10.1.2.3", "192.168.1.20", "::1"])
def test_default_allowlist_accepts_loopback_and_private_clients(monkeypatch, host):
    monkeypatch.setenv("CLI_ALLOWED_IPS", "")
    sys.modules.pop("main", None)
    import main
    main._check_ip_allowed(host)


@pytest.mark.parametrize("host", ["8.8.8.8", "80.225.219.202", "100.64.1.1", "testclient", None])
def test_default_allowlist_rejects_public_and_unknown_clients(monkeypatch, host):
    monkeypatch.setenv("CLI_ALLOWED_IPS", "")
    sys.modules.pop("main", None)
    import main
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        main._check_ip_allowed(host)
    assert exc.value.status_code == 403


def test_invalid_effort_rejected(client):
    r = client.post(
        "/run",
        headers={"X-CLI-Token": "secret"},
        json={"provider": "cmdcode", "prompt": "x", "effort": "turbo"},
    )
    assert r.status_code == 400


def test_concurrent_runs_use_isolated_workspace_dirs(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    stub = tmp_path / "stub-pwd"
    stub.write_text(textwrap.dedent("""\
        #!/usr/bin/env bash
        pwd
    """))
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

    fake_home = tmp_path / "fake-home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("CLI_TOKEN", "secret")
    monkeypatch.setenv("CMD_BIN", str(stub))
    monkeypatch.setenv("CLI_WORKSPACE_DIR", str(workspace))
    sys.modules.pop("main", None)
    import main
    c = TestClient(main.app)

    dirs = set()
    for _ in range(2):
        r = c.post("/run", headers={"X-CLI-Token": "secret"},
                   json={"provider": "cmdcode", "prompt": "x"})
        assert r.json()["ok"] is True
        dirs.add(r.json()["response"])

    assert len(dirs) == 2
    for d in dirs:
        assert str(workspace) in d
    assert list(workspace.iterdir()) == []


def _write_stub(path, body):
    path.write_text("#!/usr/bin/env bash\n" + textwrap.dedent(body))
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


def _runner_with_leftover(tmp_path, monkeypatch, after):
    """A CLI that starts a helper process (like Command Code's update check) and
    then runs `after`. Returns the reloaded module and the helper's pid file."""
    pid_file = tmp_path / "helper.pid"
    stub = _write_stub(tmp_path / "stub-helper", f"""\
        sleep 12 >/dev/null 2>&1 &
        echo $! > "{pid_file}"
        {after}
    """)
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLI_TOKEN", "secret")
    monkeypatch.setenv("CMD_BIN", stub)
    monkeypatch.setenv("CLI_WORKSPACE_DIR", str(tmp_path / "ws"))
    sys.modules.pop("main", None)
    import main
    return main, pid_file


def _helper_is_gone(pid_file):
    pid = int(pid_file.read_text())
    for _ in range(40):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    os.kill(pid, 9)  # do not leave it behind when the test fails
    return False


@pytest.mark.parametrize("after,timeout,ok,error", [
    ("sleep 12", 1, False, "CLI timed out after 1s"),
    ("echo done", 30, True, None),
])
def test_run_leaves_no_helper_process_behind(tmp_path, monkeypatch, after, timeout, ok, error):
    # 2026-12-24: 12 "npm view command-code" helpers kept the server's CPU busy for
    # days, because a timeout stopped only the CLI itself.
    main, pid_file = _runner_with_leftover(tmp_path, monkeypatch, after)
    started = time.monotonic()
    body = TestClient(main.app).post(
        "/run", headers={"X-CLI-Token": "secret"},
        json={"provider": "cmdcode", "prompt": "x", "timeout": timeout}).json()
    assert (body["ok"], body["error"]) == (ok, error)
    assert time.monotonic() - started < 8  # answers at the limit, not when the helper ends
    assert _helper_is_gone(pid_file)


def test_cancelled_job_leaves_no_helper_process_behind(tmp_path, monkeypatch):
    main, pid_file = _runner_with_leftover(tmp_path, monkeypatch, "sleep 12")
    headers = {"X-CLI-Token": "secret"}
    with TestClient(main.app) as c:
        job_id = c.post("/jobs", headers=headers, json={"provider": "cmdcode", "prompt": "x"}).json()["job_id"]
        for _ in range(100):
            if pid_file.exists() and pid_file.read_text().strip():
                break
            time.sleep(0.05)
        c.delete(f"/jobs/{job_id}", headers=headers)
        assert _helper_is_gone(pid_file)


def test_oversized_stream_leaves_no_helper_process_behind(tmp_path, monkeypatch):
    main, pid_file = _runner_with_leftover(tmp_path, monkeypatch, "echo too-long; sleep 12")
    monkeypatch.setattr(main, "MAX_OUTPUT_CHARS", 3)
    started = time.monotonic()
    r = TestClient(main.app).post("/run/stream", headers={"X-CLI-Token": "secret"},
                                  json={"provider": "cmdcode", "prompt": "x"})
    assert "[TRUNCATED]" in r.text
    assert time.monotonic() - started < 8
    assert _helper_is_gone(pid_file)


@pytest.mark.parametrize("set_by_owner,expected", [(None, "1"), ("", "")])
def test_command_code_update_check_is_off_unless_the_owner_sets_it(tmp_path, monkeypatch, set_by_owner, expected):
    # Its update check runs npm, which got stuck and took the prompt with it.
    monkeypatch.setenv("COMMANDCODE_SKIP_UPDATES", set_by_owner or "")
    if set_by_owner is None:
        monkeypatch.delenv("COMMANDCODE_SKIP_UPDATES")
    main, _ = _runner_with_leftover(tmp_path, monkeypatch, 'echo "skip=$COMMANDCODE_SKIP_UPDATES"')
    body = TestClient(main.app).post("/run", headers={"X-CLI-Token": "secret"},
                                     json={"provider": "cmdcode", "prompt": "x", "timeout": 30}).json()
    assert body["response"] == f"skip={expected}"


def test_isolated_home_directory_for_cmd(tmp_path, monkeypatch):
    fake_user_home = tmp_path / "user-home"
    fake_cmd_dir = fake_user_home / ".commandcode"
    fake_cmd_dir.mkdir(parents=True)
    (fake_cmd_dir / "auth.json").write_text('{"token": "test-token"}')
    (fake_cmd_dir / "config.json").write_text('{"config": "test-config"}')

    monkeypatch.setenv("HOME", str(fake_user_home))

    stub = tmp_path / "stub-env"
    stub.write_text(textwrap.dedent("""\
        #!/usr/bin/env bash
        echo "$HOME"
    """))
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

    monkeypatch.setenv("CLI_TOKEN", "secret")
    monkeypatch.setenv("CMD_BIN", str(stub))
    workspace = tmp_path / "ws"
    monkeypatch.setenv("CLI_WORKSPACE_DIR", str(workspace))

    sys.modules.pop("main", None)
    import main
    monkeypatch.setattr(main.shutil, "rmtree", lambda *a, **k: None)
    c = TestClient(main.app)

    r = c.post("/run", headers={"X-CLI-Token": "secret"},
               json={"provider": "cmdcode", "prompt": "x"})
    assert r.json()["ok"] is True
    run_home = r.json()["response"].strip()

    assert run_home != str(fake_user_home)
    assert run_home.endswith("/home")

    isolated_cmd_dir = Path(run_home) / ".commandcode"
    assert (isolated_cmd_dir / "auth.json").read_text() == '{"token": "test-token"}'
    assert (isolated_cmd_dir / "config.json").read_text() == '{"config": "test-config"}'


def test_windows_shim_resolution_plain_argv(monkeypatch):
    monkeypatch.setattr(main, "IS_WINDOWS", False)
    argv = ["cmd", "-p", "analyze", "--yolo"]
    assert main._platform_windows_resolve(argv) == argv


def test_windows_shim_resolution_batch_file():
    assert main._platform_windows_resolve(["cmd.cmd", "-p", "hello"]) == [
        "cmd.exe", "/c", "cmd.cmd", "-p", "hello"]


def test_windows_shim_resolution_full_path_batch():
    assert main._platform_windows_resolve([r"C:\\Users\\x\\AppData\\Roaming\\npm\\cmd.cmd",
                                           "--prompt", "hi"]) == [
        "cmd.exe", "/c", r"C:\\Users\\x\\AppData\\Roaming\\npm\\cmd.cmd",
        "--prompt", "hi"]


def test_windows_shim_resolution_does_not_touch_exe_files(monkeypatch):
    monkeypatch.setattr(main.shutil, "which", lambda n: r"C:\\tools\\agy.exe")
    argv = ["agy", "--prompt", "hi"]
    assert main._platform_windows_resolve(argv) == argv


def test_health_reports_platform(monkeypatch):
    sys.modules.pop("main", None)
    import main
    monkeypatch.setenv("CLI_TOKEN", "secret")
    c = TestClient(main.app)
    assert c.get("/health").json()["platform"] in ("linux", "darwin", "windows")


def test_metrics_endpoint(client):
    # Execute a run to generate metrics
    client.post(
        "/run",
        headers={"X-CLI-Token": "secret"},
        json={"provider": "cmdcode", "prompt": "test metrics"},
    )
    r = client.get("/metrics")
    assert r.status_code == 200
    assert "cli_runner_requests_total" in r.text
    assert "cli_runner_active_processes" in r.text
    assert "cli_runner_duration_seconds" in r.text


def test_agent_router_endpoint(client):
    # Test high speed route -> low effort
    r = client.post(
        "/route",
        headers={"X-CLI-Token": "secret"},
        json={"task": "quick_fix", "requirements": {"speed": "high"}},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["effort"] == "low"
    assert data["provider"] in ("cmd", "agy")

    # Test high reasoning route -> high effort
    r2 = client.post(
        "/route",
        headers={"X-CLI-Token": "secret"},
        json={"task": "refactor_architecture", "requirements": {"reasoning": "high"}},
    )
    assert r2.status_code == 200
    data2 = r2.json()
    assert data2["effort"] == "high"


def test_run_with_auto_provider(client):
    r = client.post(
        "/run",
        headers={"X-CLI-Token": "secret"},
        json={"provider": "auto", "task": "quick_fix", "prompt": "format this"},
    )
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_streaming_endpoint(client):
    r = client.post(
        "/run/stream",
        headers={"X-CLI-Token": "secret"},
        json={"provider": "cmdcode", "prompt": "stream test"},
    )
    assert r.status_code == 200
    assert "text/event-stream" in r.headers.get("content-type", "")
    content = r.text
    assert "event: queued" in content
    assert "event: start" in content
    assert "event: chunk" in content
    assert "event: done" in content


def test_job_queue_lifecycle(client):
    # Submit job
    r = client.post(
        "/jobs",
        headers={"X-CLI-Token": "secret"},
        json={"provider": "cmdcode", "prompt": "job test"},
    )
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    assert r.json()["status"] == "queued"

    # Get job status
    r_get = client.get(f"/jobs/{job_id}", headers={"X-CLI-Token": "secret"})
    assert r_get.status_code == 200
    assert r_get.json()["id"] == job_id

    # List jobs
    r_list = client.get("/jobs", headers={"X-CLI-Token": "secret"})
    assert r_list.status_code == 200
    assert len(r_list.json()["jobs"]) >= 1

    # Cancel job
    r_cancel = client.delete(f"/jobs/{job_id}", headers={"X-CLI-Token": "secret"})
    assert r_cancel.status_code == 200
    assert r_cancel.json()["status"] == "cancelled"


def test_ip_allowlist_restriction(tmp_path, monkeypatch):
    monkeypatch.setenv("CLI_TOKEN", "secret")
    monkeypatch.setenv("CLI_ALLOWED_IPS", "192.168.1.100")
    sys.modules.pop("main", None)
    import main
    c = TestClient(main.app)

    r = c.post(
        "/run",
        headers={"X-CLI-Token": "secret"},
        json={"provider": "cmdcode", "prompt": "blocked"},
    )
    assert r.status_code == 403


def test_async_job_worker_execution(tmp_path, monkeypatch):
    stub = tmp_path / "stub-worker"
    stub.write_text(textwrap.dedent("""\
        #!/usr/bin/env bash
        echo '{"worker_done": true}'
    """))
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

    fake_home = tmp_path / "fake-home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("CLI_TOKEN", "secret")
    monkeypatch.setenv("CMD_BIN", str(stub))
    monkeypatch.setenv("CLI_WORKSPACE_DIR", str(tmp_path / "ws"))
    sys.modules.pop("main", None)
    import main

    with TestClient(main.app) as c:
        r = c.post(
            "/jobs",
            headers={"X-CLI-Token": "secret"},
            json={"provider": "cmdcode", "prompt": "worker execute"},
        )
        assert r.status_code == 202
        job_id = r.json()["job_id"]

        for _ in range(50):
            time.sleep(0.05)
            job = c.get(f"/jobs/{job_id}", headers={"X-CLI-Token": "secret"}).json()
            if job["status"] in ("completed", "failed"):
                break

        assert job["status"] == "completed"
        assert "worker_done" in job["response"]


def test_job_not_found(client):
    r = client.get("/jobs/job-nonexistent", headers={"X-CLI-Token": "secret"})
    assert r.status_code == 404
    r_del = client.delete("/jobs/job-nonexistent", headers={"X-CLI-Token": "secret"})
    assert r_del.status_code == 404


def test_route_unauthorized(client):
    r = client.post("/route", json={"task": "refactor"})
    assert r.status_code == 401


def test_stream_unauthorized(client):
    r = client.post("/run/stream", json={"provider": "cmdcode", "prompt": "test"})
    assert r.status_code == 401


def test_bearer_token_accepted(client):
    r = client.get("/ready", headers={"Authorization": "Bearer secret"})
    assert r.status_code == 200
    assert client.get("/ready", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/ready", headers={"Authorization": "Basic secret"}).status_code == 401


def test_agy_no_output_notice_is_a_failure(tmp_path, monkeypatch):
    stub = tmp_path / "stub-agy"
    stub.write_text(textwrap.dedent("""\
        #!/usr/bin/env bash
        echo 'jetski: no output produced — a tool required the "command" permission that headless mode cannot prompt for, so it was auto-denied.'
    """))
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("CLI_TOKEN", "secret")
    monkeypatch.setenv("AGY_BIN", str(stub))
    monkeypatch.setenv("CLI_WORKSPACE_DIR", str(tmp_path / "ws"))
    sys.modules.pop("main", None)
    import main
    r = TestClient(main.app).post(
        "/run", headers={"X-CLI-Token": "secret"}, json={"provider": "agy", "prompt": "x"})
    body = r.json()
    assert body["ok"] is False
    assert "no output produced" in body["error"]


def test_parse_model_list_agy_and_cmd_formats():
    agy = "Fetching available models...\ngemini-3.8-flash-high\tGemini 3.8 Flash (High)\nclaude-sonnet-4-6\tClaude Sonnet 4.6\n"
    assert main._parse_model_list(agy) == ["gemini-3.8-flash-high", "claude-sonnet-4-6"]
    cmd = ("Available models  \u00b7  95 models\n\nOpen Source\n\n"
           "deepseek/deepseek-v4-pro               hybrid reasoning\n"
           "deepseek/deepseek-v4-flash             fast (default)\n")
    assert main._parse_model_list(cmd) == ["deepseek/deepseek-v4-pro", "deepseek/deepseek-v4-flash"]


def _models_client(tmp_path, monkeypatch, script):
    stub = tmp_path / "stub-models"
    stub.write_text("#!/usr/bin/env bash\n" + script)
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("CLI_TOKEN", "secret")
    monkeypatch.setenv("AGY_BIN", str(stub))
    monkeypatch.setenv("CMD_BIN", str(stub))
    sys.modules.pop("main", None)
    import main
    return main, TestClient(main.app)


def test_models_endpoint_lists_cli_models_with_bearer(tmp_path, monkeypatch):
    calls = tmp_path / "calls"
    main_mod, c = _models_client(tmp_path, monkeypatch, textwrap.dedent(f"""\
        echo "$@" >> {calls}
        if [ "$1" = models ]; then printf 'gemini-3.8-flash-medium\\tGemini\\n'; exit 0; fi
        if [ "$1" = --list-models ]; then echo 'deepseek/deepseek-v4-flash   fast'; exit 0; fi
        exit 2
    """))
    hdr = {"Authorization": "Bearer secret"}
    r = c.get("/models", params={"provider": "agy"}, headers=hdr)
    assert r.status_code == 200
    assert r.json() == {"provider": "agy", "models": ["gemini-3.8-flash-medium"]}
    r = c.get("/models", params={"provider": "cmdcode"}, headers=hdr)
    assert r.json()["models"] == ["deepseek/deepseek-v4-flash"]
    # Cached: a second agy call does not shell out again.
    c.get("/models", params={"provider": "agy"}, headers=hdr)
    assert calls.read_text().splitlines() == ["models", "--list-models"]


def test_models_endpoint_requires_token_and_concrete_provider(tmp_path, monkeypatch):
    _, c = _models_client(tmp_path, monkeypatch, "exit 0\n")
    assert c.get("/models", params={"provider": "agy"}).status_code == 401
    hdr = {"X-CLI-Token": "secret"}
    assert c.get("/models", params={"provider": "auto"}, headers=hdr).status_code == 400
    assert c.get("/models", params={"provider": "nope"}, headers=hdr).status_code == 400


def test_models_endpoint_failed_cli_returns_empty_list(tmp_path, monkeypatch):
    _, c = _models_client(tmp_path, monkeypatch,
                          "echo 'Error: Authentication failed. Please run \"cmd login\" first.'; exit 3\n")
    r = c.get("/models", params={"provider": "cmdcode"}, headers={"X-CLI-Token": "secret"})
    assert r.status_code == 200
    assert r.json()["models"] == []

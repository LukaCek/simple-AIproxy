"""Setup wizard is an admin-only generator, never a Docker execution endpoint."""
import sqlite3

import pytest
import yaml
from fastapi.testclient import TestClient

from compute_setup import validate_setup, compose_text, env_text

VALID = {"name": "pi-worker", "proxy_url": "https://proxy.example.com",
         "memory_gb": 4, "disk_gb": 8, "cpus": 2, "threads": 2}


def test_generated_compose_is_valid_and_has_no_inline_secret():
    config = validate_setup(VALID)
    compose = compose_text(config)
    data = yaml.safe_load(compose)
    service = data["services"]["compute-worker"]
    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert service["mem_limit"] == "4g"
    assert service["memswap_limit"] == "4g"
    assert service["oom_score_adj"] == 500
    assert service["environment"]["WORKER_NAME"] == "pi-worker"
    assert service["environment"]["WORKER_INSTALLATION_MODE"] == "managed_linux"
    assert "PRIVATE_TOKEN" not in compose
    assert "WORKER_ENROLLMENT_TOKEN" in compose
    assert "WORKER_ENROLLMENT_TOKEN=PRIVATE_TOKEN" in env_text(config, "PRIVATE_TOKEN" * 4)


@pytest.mark.parametrize("invalid", [
    {"name": "bad\nname"},
    {"name": "bad: name"},
    {"proxy_url": "http://example.com"},
    {"proxy_url": "https://user:secret@example.com"},
    {"proxy_url": "https://example.com/foo"},
    {"proxy_url": "https://$HOST.example.com"},
    {"proxy_url": "https://example.com/\n"},
    {"memory_gb": 0}, {"disk_gb": -2},
    {"cpus": True}, {"cpus": float("nan")}, {"threads": 100},
])
def test_rejects_unsafe_or_impossible_setup(invalid):
    with pytest.raises(ValueError):
        validate_setup({**VALID, **invalid})


def test_setup_endpoint_issues_no_store_short_lived_enrollment(tmp_path, monkeypatch):
    import main_impl as core
    import compute_plane
    compute_plane.install(core.app)
    monkeypatch.setattr(core, "DB_PATH", tmp_path / "wizard.db")
    monkeypatch.setattr(core, "ADMIN_USERNAME", "admin")
    monkeypatch.setattr(core, "ADMIN_PASSWORD", "admin")
    core.init_database()
    with TestClient(core.app) as client:
        path = "/admin/api/compute/setup"
        assert client.post(path, json=VALID).status_code == 401
        assert client.post(path, json=VALID, auth=("admin", "admin")).status_code == 403
        response = client.post(path, json=VALID, auth=("admin", "admin"),
                      headers={"X-SimpleAI-Admin-Action": "1"})
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        data = response.json()
        assert "WORKER_ENROLLMENT_TOKEN=" in data["env"]
        assert "WORKER_ENROLLMENT_TOKEN=" not in data["compose"]
        assert data["expires_at"] > 0
        assert "standalone_compose" not in data
        headers = {"X-SimpleAI-Admin-Action": "1"}
        auth = ("admin", "admin")
        assert client.post(path, json={**VALID, "installation": "compose", "profile": "auto_max"},
                           auth=auth, headers=headers).status_code == 400
        assert client.post(path, json={**VALID, "installation": "other"},
                           auth=auth, headers=headers).status_code == 400
        generated = client.post(path, json={**VALID, "installation": "compose"},
                                auth=auth, headers=headers)
        assert generated.status_code == 200, generated.text
        assert generated.headers["cache-control"] == "no-store"
        nas = generated.json()
        worker = yaml.safe_load(nas["standalone_compose"])["services"]["compute-worker"]
        assert worker["environment"]["WORKER_ENROLLMENT_TOKEN"] == nas["install_code"]
        assert nas["install_code"] not in nas["compose"]
        assert worker["environment"]["SIMPLEAI_PROXY_URL"] == VALID["proxy_url"]
        assert client.post("/compute/enroll", json={"token": nas["install_code"], "name": VALID["name"]}).status_code == 200
        assert client.post("/compute/enroll", json={"token": nas["install_code"], "name": VALID["name"]}).status_code == 401
        assert client.get("/admin/compute-setup", auth=("admin", "admin")).status_code == 200


def test_standalone_compose_contains_validated_limits_and_single_use_secret():
    token = "PRIVATE_TOKEN" * 4
    settings = validate_setup(VALID)
    standalone = compose_text(settings, enrollment_token=token)
    service = yaml.safe_load(standalone)["services"]["compute-worker"]
    assert service["environment"]["SIMPLEAI_PROXY_URL"] == VALID["proxy_url"]
    assert service["environment"]["WORKER_ENROLLMENT_TOKEN"] == token
    assert service["environment"]["WORKER_INSTALLATION_MODE"] == "compose"
    assert service["environment"]["WORKER_THREADS"] == "2"
    assert service["environment"]["WORKER_DISK_LIMIT_GB"] == "8"
    assert service["mem_limit"] == service["memswap_limit"] == "4g"
    assert service["cpus"] == 2.0
    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert service["volumes"] == ["worker-data:/data", "worker-models:/models"]
    assert "docker.sock" not in standalone
    assert "${" not in standalone
    assert token not in compose_text(settings)
    with pytest.raises(ValueError):
        compose_text(settings, enrollment_token="invalid")
    with pytest.raises(ValueError):
        compose_text({**settings, "profile": "auto_max"}, enrollment_token=token)


def test_wizard_has_dedicated_compose_mode_and_secret_handling():
    from pathlib import Path
    wizard = (Path(__file__).resolve().parents[1] / "templates" / "compute_setup.html").read_text()
    assert '<option value="compose">' in wizard
    assert '$("profile").value = "manual";' in wizard
    assert 'installation: method' in wizard
    assert 'data.standalone_compose' in wizard
    assert 'navigator.clipboard.writeText(files.standalone)' in wizard
    assert '$("standalone-compose").textContent = "";' in wizard
    assert 'Automatic host updates and the TUI launcher are not installed' in wizard


def test_auto_profiles_require_host_measurements_and_keep_docker_unprivileged():
    for mode in ("auto_shared", "auto_max"):
        settings = validate_setup({**VALID, "profile": mode})
        compose = compose_text(settings)
        data = yaml.safe_load(compose)
        worker = data["services"]["compute-worker"]
        assert "WORKER_MEMORY_LIMIT" in worker["mem_limit"]
        assert "WORKER_CPU_LIMIT" in worker["cpus"]
        assert worker["cap_drop"] == ["ALL"]
        assert worker["read_only"] is True
        assert "/var/run/docker.sock" not in compose
    with pytest.raises(ValueError):
        validate_setup({**VALID, "profile": "remote_exec"})


def test_home_test_compose_is_isolated_and_uses_existing_public_ca():
    settings = validate_setup({**VALID, "name": "oblak-vps-1"})
    settings["local_test"] = True
    data = yaml.safe_load(compose_text(settings))
    node = data["services"]["compute-worker"]
    assert node["image"] == "simpleai-home-test/worker:local"
    assert node["mem_limit"] == "4g"
    assert "worker-data:/data" in node["volumes"]
    assert "worker-models:/models" in node["volumes"]
    assert "staging-ca:/staging-ca:ro" in node["volumes"]
    assert data["volumes"]["staging-ca"]["external"] is True
    assert data["volumes"]["staging-ca"]["name"] == "simpleai-home-test_staging-ca"
    assert data["networks"]["default"]["name"] == "simpleai-home-test_default"
    assert "docker.sock" not in compose_text(settings)


def test_installer_is_public_but_bootstrap_requires_unused_matching_token(tmp_path, monkeypatch):
    import main_impl as core
    import compute_plane
    compute_plane.install(core.app)
    monkeypatch.setattr(core, "DB_PATH", tmp_path / "installer.db")
    monkeypatch.setattr(core, "ADMIN_USERNAME", "admin")
    monkeypatch.setattr(core, "ADMIN_PASSWORD", "admin")
    monkeypatch.setenv("AIPROXY_COMPUTE_HOME_TEST", "1")
    core.init_database()
    with TestClient(core.app) as client:
        public = client.get("/compute/install.sh")
        assert public.status_code == 200
        assert "SimpleAI Compute Worker" in public.text
        assert "no-store" in public.headers["cache-control"]
        updater = client.get("/compute/auto-update.sh")
        assert updater.status_code == 200
        assert "# SimpleAI Managed Worker Updater v1" in updater.text
        assert updater.headers["cache-control"] == "no-store"
        bootstrap = client.get("/compute/updater-bootstrap.sh")
        assert bootstrap.status_code == 200
        assert "# SimpleAI stable updater bootstrap v1" in bootstrap.text
        assert bootstrap.headers["cache-control"] == "no-store"
        uninstaller = client.get("/compute/uninstall.sh")
        assert uninstaller.status_code == 200
        assert "# SimpleAI managed worker uninstall v1" in uninstaller.text

        assert client.post("/compute/bootstrap", json={"token": "not-valid"}).status_code == 401
        request = {**VALID, "name": "oblak-vps-1"}
        generated = client.post("/admin/api/compute/setup", json=request,
                                auth=("admin", "admin"),
                                headers={"X-SimpleAI-Admin-Action": "1"})
        assert generated.status_code == 200, generated.text
        definition = generated.json()
        code = definition["install_code"]
        assert len(code) > 32
        response = client.post("/compute/bootstrap", json={"token": code})
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        payload = response.json()
        assert payload["name"] == "oblak-vps-1"
        assert payload["profile"] == "manual"
        assert payload["local_test"] is True
        assert "simpleai-home-test/worker:local" in payload["compose"]
        assert "WORKER_ENROLLMENT_TOKEN=" + code in payload["env"]
        assert code not in payload["compose"]
        enrolled = client.post("/compute/enroll", json={
            "token": code, "name": "oblak-vps-1"
        })
        assert enrolled.status_code == 200
        assert client.post("/compute/enroll", json={"token": code}).status_code == 401
        assert client.post("/compute/bootstrap", json={"token": code}).status_code == 401
        assert client.post("/compute/bootstrap", json={"token": "a" * 44}).status_code == 401


def test_install_script_supports_single_copy_paste_and_legacy_hidden_prompt():
    from pathlib import Path
    script = (Path(__file__).resolve().parents[1] / "worker" / "install.sh").read_text()
    assert "[[ $# -eq 1 || $# -eq 2 ]]" in script
    assert 'ENROLLMENT_CODE="$2"' in script
    assert "read -r -s" in script
    assert "</dev/tty" in script
    assert "docker compose" in script
    assert 'docker.sock:/var/run/docker.sock' not in script
    assert 'docker.sock:/run/docker.sock' not in script
    assert "/compute/bootstrap" in script
    assert "WORKER_ENROLLMENT_TOKEN=" in script
    assert 'info "$ENROLLMENT_CODE"' not in script


def test_wizard_defaults_auto_max_and_hides_manual_fields():
    from pathlib import Path
    wizard = (Path(__file__).resolve().parents[1] /
              "templates" / "compute_setup.html").read_text()
    assert '<option value="auto_max" selected>' in wizard
    assert '<div id="manual-fields" style="display:none">' in wizard
    assert '"manual-fields").style.display = manual ? "contents" : "none"' in wizard
    assert '$(id).disabled = !manual;' in wizard
    assert '$(id).required = manual;' in wizard
    assert 'quote(sourceOrigin) + " " + quote(data.install_code)' in wizard
    assert 'id="copy-code"' not in wizard


def test_local_worker_ca_setup_passed_as_one_command_argument():
    settings = validate_setup({**VALID, "name": "oblak-vps-1"})
    settings["local_test"] = True
    worker = yaml.safe_load(compose_text(settings))["services"]["compute-worker"]
    assert worker["entrypoint"] == ["/bin/sh", "-ec"]
    assert isinstance(worker["command"], list)
    assert len(worker["command"]) == 1
    assert "cat /etc/ssl/certs/ca-certificates.crt" in worker["command"][0]
    assert "exec python agent.py" in worker["command"][0]


def test_auto_memory_budget_uses_total_ram_not_one_time_free_ram():
    """Exercise the actual installer Python calculator, not a copied formula."""
    import ast
    import math
    from pathlib import Path

    script = (Path(__file__).resolve().parents[1] / "worker" / "install.sh").read_text()
    marker = 'INSTALL_DIR="$(python3 - "$TEMP_DIR/bootstrap.json" "$PROXY_ORIGIN" <<\'PY\'\n'
    embedded = script.split(marker, 1)[1].split("\nPY\n", 1)[0]
    tree = ast.parse(embedded)
    calculator = next(node for node in ast.walk(tree)
                      if isinstance(node, ast.FunctionDef) and node.name == "auto_ram_gib")
    gib = 1024 ** 3
    scope = {"math": math, "gib": gib}
    exec(compile(ast.fix_missing_locations(
        ast.Module(body=[calculator], type_ignores=[])), "<auto-installer>", "exec"), scope)
    calculate = scope["auto_ram_gib"]

    # Same 23 GiB machine: active miner (low MemAvailable) cannot
    # freeze the permanent worker Docker limit to 7.25 GiB.
    assert calculate(23 * gib, False) == 19.5
    assert calculate(23 * gib, True) == 12.5
    assert calculate(4 * gib, False) == 2.0
    assert calculate(2 * gib, False) < 2  # small hosts fail safely

    # The runtime guard remains: no unlimited Docker memory and no
    # inference when current host/cgroup memory is insufficient.
    assert "available - " not in embedded
    assert "available = read_mem('MemAvailable')" in embedded
    assert "WORKER_MEMORY_LIMIT={memory_gb}g" in embedded
    assert "if memory_gb < 2:" in embedded


def test_wizard_explains_physical_host_ram_budget_and_heavy_loads():
    from pathlib import Path
    wizard = (Path(__file__).resolve().parents[1] /
              "templates" / "compute_setup.html").read_text()
    assert "85% of total physical RAM" in wizard
    assert "Running other memory-heavy services" in wizard
    assert "Auto Shared" in wizard


def test_one_word_tui_shortcut_works_from_any_directory(tmp_path, monkeypatch):
    """Check generated launcher using a stub Docker command, not host Docker."""
    import os
    import subprocess
    from pathlib import Path

    script = (Path(__file__).resolve().parents[1] / "worker" / "install.sh").read_text()
    launcher = script.split("cat > \"$tmp\" <<'SIMPLEAI_TUI_LAUNCHER'\n", 1)[1].split(
        "\nSIMPLEAI_TUI_LAUNCHER\n", 1)[0]
    assert "WORKER_ENROLLMENT_TOKEN" not in launcher
    assert "node_secret" not in launcher

    home = tmp_path / "home"
    worker_root = home / ".local/share/simpleai-compute"
    worker_root.mkdir(parents=True)
    first = worker_root / "first-node"
    first.mkdir()
    (first / "docker-compose.yml").write_text("services:\n  compute-worker: {}\n")
    launcher_file = tmp_path / "simpleai-tui"
    launcher_file.write_text(launcher)
    launcher_file.chmod(0o700)

    mock_dir = tmp_path / "mock-bin"
    mock_dir.mkdir()
    mock_docker = mock_dir / "docker"
    mock_docker.write_text(
        "#!/bin/sh\nprintf '%s\\n' \"$PWD\" \"$*\" > \"$SIMPLEAI_TUI_TEST_LOG\"\n"
    )
    mock_docker.chmod(0o700)
    log = tmp_path / "docker.log"
    env = {**os.environ, "HOME": str(home),
           "PATH": str(mock_dir) + os.pathsep + os.environ.get("PATH", ""),
           "SIMPLEAI_TUI_TEST_LOG": str(log)}
    assert subprocess.run(["bash", "-n", str(launcher_file)], check=False).returncode == 0

    # One installed worker: no name or cd needed.
    single = subprocess.run([str(launcher_file), "--once"], cwd=tmp_path,
                            env=env, capture_output=True, text=True)
    assert single.returncode == 0, single.stderr
    assert log.read_text().splitlines() == [
        str(first), "compose exec -T compute-worker python tui.py --once"
    ]

    # Multiple installed workers: require the explicit name, never guess.
    second = worker_root / "second-node"
    second.mkdir()
    (second / "docker-compose.yml").write_text("services:\n  compute-worker: {}\n")
    ambiguous = subprocess.run([str(launcher_file), "--once"], cwd=tmp_path,
                               env=env, capture_output=True, text=True)
    assert ambiguous.returncode == 2
    assert "simpleai-tui first-node" in ambiguous.stderr
    assert "simpleai-tui second-node" in ambiguous.stderr

    specific = subprocess.run([str(launcher_file), "second-node", "--once"],
                              cwd=tmp_path, env=env, capture_output=True, text=True)
    assert specific.returncode == 0, specific.stderr
    assert log.read_text().splitlines()[0] == str(second)

    path_traversal = subprocess.run([str(launcher_file), "../other", "--once"],
                                    cwd=tmp_path, env=env, capture_output=True, text=True)
    assert path_traversal.returncode != 0
    assert "Invalid worker name" in path_traversal.stderr


def test_installer_auto_opens_live_tui_and_installs_private_shortcut():
    from pathlib import Path

    script = (Path(__file__).resolve().parents[1] / "worker" / "install.sh").read_text()
    assert 'local launcher="$bin_dir/simpleai-tui"' in script
    assert 'chmod 700 "$tmp"' in script
    assert 'mv -f -- "$tmp" "$launcher"' in script
    assert '"$HOME/.local/bin/simpleai-tui" "$(basename "$INSTALL_DIR")" </dev/tty >/dev/tty 2>&1' in script
    assert 'docker compose exec compute-worker python tui.py' in script
    assert 'docker compose exec -T compute-worker python tui.py --once' in script


def test_host_auto_updater_stays_outside_worker_and_is_syntax_valid(tmp_path):
    import subprocess
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    script = repo / "worker" / "auto-update.sh"
    result = subprocess.run(["bash", "-n", str(script)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    content = script.read_text()
    installer = (repo / "worker" / "install.sh").read_text()
    assert "flock -n 9" in content
    assert "docker pull --quiet" in content
    assert 'docker image tag "$old" "$image"' in content
    assert "wait_connected" in content
    assert "worker_idle" in content
    assert "Persistent=true" in content
    assert "systemctl --user enable --now" in content
    assert "sudo loginctl enable-linger" in content
    assert 'docker.sock:/var/run/docker.sock' not in installer
    assert 'docker.sock:/run/docker.sock' not in installer
    assert "/var/run/docker.sock" not in compose_text(validate_setup(VALID))
    assert 'bash "$TEMP_DIR/auto-update.sh" --install "$(basename "$INSTALL_DIR")" "$PROXY_ORIGIN" </dev/null' in installer

    # The updater cannot auto-pull arbitrary images or modify an unrelated
    # Compose project; docker compose config is validated.
    assert 'actual=="ghcr.io/lukacek/simple-aiproxy-worker:latest"' in content


def test_auto_updater_rejects_invalid_worker_name_without_docker(tmp_path):
    import subprocess
    from pathlib import Path

    script = (Path(__file__).resolve().parents[1] /
              "worker" / "auto-update.sh")
    for name in ("../other", "bad/name", "bad name", "-force"):
        output = subprocess.run(["bash", str(script), "--check", name],
                                capture_output=True, text=True)
        assert output.returncode != 0
        assert "valid worker name" in output.stderr


def test_host_updater_only_recreates_worker_for_new_image_when_idle(tmp_path):
    """Stub Docker API to exercise no-op, busy and upgrade paths safely."""
    import json
    import os
    import subprocess
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "worker" / "auto-update.sh"
    root = tmp_path / "home" / ".local/share/simpleai-compute" / "compute-1"
    root.mkdir(parents=True)
    (root / "docker-compose.yml").write_text(
        "services:\n  compute-worker:\n    image: ghcr.io/lukacek/simple-aiproxy-worker:latest\n")
    mock_bin = tmp_path / "bin"
    mock_bin.mkdir()
    docker = mock_bin / "docker"
    docker.write_text(r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
with open(os.environ["MOCK_DOCKER_LOG"], "a") as f:
    f.write(" ".join(a) + "\n")
if a[:2] == ["compose", "config"]:
    print(json.dumps({"services": {"compute-worker": {
        "image": "ghcr.io/lukacek/simple-aiproxy-worker:latest"}}}))
elif a[:3] == ["compose", "ps", "-q"] or a[:4] == ["compose", "ps", "-a", "-q"]:
    if os.environ.get("MOCK_MISSING") != "1":
        print("container-1")
elif a[:2] == ["inspect", "--format"]:
    print(("exited" if os.environ.get("MOCK_STOPPED") == "1" else "running") if "State.Status" in a[2] else "sha256:old")
elif a[:3] == ["volume", "inspect", "--format"]:
    if os.environ.get("MOCK_VOLUME_MISSING") == "1":
        sys.exit(1)
    print("simpleai-node-compute-1/" + a[-1].split("_", 1)[1])
elif a[:3] == ["compose", "exec", "-T"]:
    if os.environ.get("MOCK_BUSY") == "1":
        sys.exit(1)
    cmd = " ".join(a)
    if "/compute/update-drain" in cmd:
        if os.environ.get("MOCK_DRAIN_DENIED") == "1":
            sys.exit(1)
        print("released" if a[-1] == "release" else "drained")
    elif 'print(node)' in cmd:
        print("a" * 32)
    elif 'print(mid)' in cmd and os.environ.get("MOCK_PROBE_RESULT"):
        print("qwen35-0.8b-q4")
    elif 'print(result["status"])' in cmd:
        print(os.environ.get("MOCK_PROBE_RESULT", "inconclusive"))
    # Only reject the newly updated container's connectivity check.
    if os.environ.get("MOCK_REJECT") == "1" and "assert s.get(\"connected\")" in " ".join(a):
        text = open(os.environ["MOCK_DOCKER_LOG"]).read()
        if "image tag sha256:old ghcr.io/lukacek/simple-aiproxy-worker:latest" not in text:
            sys.exit(1)
elif a[:3] == ["image", "inspect", "--format"]:
    print("sha256:" + os.environ.get("MOCK_RELEASE", "old"))
''')
    docker.chmod(0o700)

    log = tmp_path / "mock-docker.log"
    env = {**os.environ, "HOME": str(tmp_path / "home"),
           "PATH": str(mock_bin) + os.pathsep + os.environ.get("PATH", ""),
           "MOCK_DOCKER_LOG": str(log)}
    def run(**kwargs):
        log.write_text("")
        return subprocess.run(["bash", str(script), "--check", "compute-1"],
                              env={**env, **kwargs}, capture_output=True,
                              text=True, timeout=20)

    current = run(MOCK_RELEASE="old")
    assert current.returncode == 0, current.stderr
    assert "Already current" in current.stdout
    assert "compose up " not in log.read_text()

    stopped = run(MOCK_RELEASE="old", MOCK_STOPPED="1")
    assert stopped.returncode == 0, stopped.stderr
    assert "Recovered stopped or missing worker" in stopped.stdout
    assert "compose up -d --no-build --no-deps --pull never" in log.read_text()
    assert "--force-recreate" not in log.read_text()

    missing = run(MOCK_RELEASE="old", MOCK_MISSING="1")
    assert missing.returncode == 0, missing.stderr
    assert "Recovered stopped or missing worker" in missing.stdout

    lost = run(MOCK_RELEASE="old", MOCK_MISSING="1", MOCK_VOLUME_MISSING="1")
    assert lost.returncode != 0
    assert "Missing owned worker volume" in lost.stderr
    assert "compose up " not in log.read_text()

    busy = run(MOCK_RELEASE="new", MOCK_BUSY="1")
    assert busy.returncode == 0, busy.stderr
    assert "defer update" in busy.stdout
    assert "pull --quiet" not in log.read_text()

    denied = run(MOCK_RELEASE="new", MOCK_DRAIN_DENIED="1")
    assert denied.returncode == 0, denied.stderr
    assert "Proxy drain unavailable" in denied.stdout
    assert "compose up " not in log.read_text()

    upgraded = run(MOCK_RELEASE="new")
    assert upgraded.returncode == 0, upgraded.stderr
    assert "Updated successfully" in upgraded.stdout
    assert "compose up -d --no-build --no-deps --force-recreate" in log.read_text()
    assert not (root / ".update-rejected-image").exists()
    status = json.loads((root / ".host-updater-status.json").read_text())
    assert status["last_result"] == "updated_unverified"

    verified = run(MOCK_RELEASE="new", MOCK_PROBE_RESULT="passed")
    assert verified.returncode == 0, verified.stderr
    assert "inference self-test verified" in verified.stdout

    regression = run(MOCK_RELEASE="new", MOCK_PROBE_RESULT="failed")
    assert regression.returncode == 0, regression.stderr
    assert "Rollback successful" in regression.stdout
    status = json.loads((root / ".host-updater-status.json").read_text())
    assert status["last_error"] == "inference_check_failed"
    (root / ".update-rejected-image").unlink()

    # A failed image triggers rollback; the exact failed image ID is blocked
    # until a different upstream release arrives.
    sleeper = mock_bin / "sleep"
    sleeper.write_text("#!/bin/sh\nexit 0\n")
    sleeper.chmod(0o700)
    failed = run(MOCK_RELEASE="new", MOCK_REJECT="1")
    assert failed.returncode == 0, failed.stderr
    assert "Rollback successful" in failed.stdout
    assert (root / ".update-rejected-image").read_text().strip() == "sha256:new"
    assert "image tag sha256:old ghcr.io/lukacek/simple-aiproxy-worker:latest" in log.read_text()
    blocked = run(MOCK_RELEASE="new")
    assert blocked.returncode == 0, blocked.stderr
    assert "Previously failed image" in blocked.stdout
    assert "compose up " not in log.read_text()


def test_auto_updater_install_enables_persistent_user_timer_without_real_docker(tmp_path):
    """One-time adoption works for existing identity/model volumes."""
    import os
    import subprocess
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "worker" / "auto-update.sh"
    home = tmp_path / "home"
    root = home / ".local/share/simpleai-compute/demo"
    root.mkdir(parents=True)
    (root / "docker-compose.yml").write_text(
        "services:\n  compute-worker:\n    image: ghcr.io/lukacek/simple-aiproxy-worker:latest\n")
    (root / ".env").write_text("SIMPLEAI_PROXY_URL=https://proxy.example.com\n")
    (root / "models.marker").write_text("KEEP MODEL STATE")
    commands = tmp_path / "bin"
    commands.mkdir()
    actions = tmp_path / "actions.log"

    docker = commands / "docker"
    docker.write_text(r'''#!/usr/bin/env python3
import json, os, sys
a=sys.argv[1:]
if a[:2]==["compose","config"]:
    print(json.dumps({"services":{"compute-worker":{"image":
      "ghcr.io/lukacek/simple-aiproxy-worker:latest"}}}))
sys.exit(0)
''')
    docker.chmod(0o700)

    curl = commands / "curl"
    curl.write_text(r'''#!/usr/bin/env python3
import os, shutil, sys
args=sys.argv[1:]
source = os.environ["MOCK_UPDATE_SOURCE"]
if any(x.endswith("/compute/updater-bootstrap.sh") for x in args):
    source = os.path.join(os.path.dirname(source), "updater-bootstrap.sh")
elif any(x.endswith("/compute/updater-launcher.sh") for x in args):
    source = os.path.join(os.path.dirname(source), "updater-launcher.sh")
elif any(x.endswith("/compute/uninstall.sh") for x in args):
    source = os.path.join(os.path.dirname(source), "uninstall.sh")
shutil.copyfile(source, args[args.index("-o")+1])
''')
    curl.chmod(0o700)

    systemctl = commands / "systemctl"
    systemctl.write_text(r'''#!/usr/bin/env python3
import os, sys
with open(os.environ["MOCK_ACTIONS"], "a") as f:
    f.write("systemctl " + " ".join(sys.argv[1:]) + "\n")
''')
    systemctl.chmod(0o700)

    probe = commands / "systemd-run"
    probe.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$MOCK_ACTIONS\"\nexit \"$PROBE_RESULT\"\n")
    probe.chmod(0o700)
    loginctl = commands / "loginctl"
    loginctl.write_text("#!/bin/sh\nprintf 'yes\\n'\n")
    loginctl.chmod(0o700)

    sudo = commands / "sudo"
    sudo.write_text("#!/bin/sh\nexit 19\n")
    sudo.chmod(0o700)

    env = {**os.environ,
           "HOME": str(home),
           "PATH": str(commands) + os.pathsep + os.environ.get("PATH", ""),
           "PROBE_RESULT": "0",
           "MOCK_UPDATE_SOURCE": str(script),
           "MOCK_ACTIONS": str(actions)}
    completed = subprocess.run(
        ["bash", str(script), "--install", "demo", "https://proxy.example.com"],
        env=env, capture_output=True, text=True, timeout=25)
    assert completed.returncode == 0, completed.stderr
    assert "--probe demo" in actions.read_text()
    failed = subprocess.run(
        ["bash", str(script), "--install", "demo", "https://proxy.example.com"],
        env={**env, "PROBE_RESULT":"1"}, capture_output=True, text=True, timeout=25)
    assert failed.returncode != 0
    assert "Background Docker check failed" in failed.stderr
    assert "Automatic updates enabled" not in failed.stdout
    assert "Automatic updates enabled" in completed.stdout
    assert (root / "models.marker").read_text() == "KEEP MODEL STATE"
    copied = root / "auto-update.sh"
    assert copied.read_bytes() == script.read_bytes()
    assert copied.stat().st_mode & 0o777 == 0o700
    units = home / ".config/systemd/user"
    service = (units / "simpleai-compute-update@.service").read_text()
    timer = (units / "simpleai-compute-update@.timer").read_text()
    assert "ExecStart=%h/.local/share/simpleai-compute/%i/updater-launcher.sh" in service
    assert "Persistent=true" in timer
    assert "OnCalendar=" in timer
    assert "enable --now simpleai-compute-update@demo.timer" in actions.read_text()
    listener = (units / "simpleai-compute-listener@.service").read_text()
    assert "ExecStart=%h/.local/share/simpleai-compute/%i/updater-launcher.sh --listen %i" in listener
    assert (root / ".updater-origin").read_text().strip() == "https://proxy.example.com"
    assert (root / "updater-bootstrap.sh").is_file()
    assert (root / "updater-launcher.sh").is_file()
    assert (home / ".local/bin/simpleai-uninstall").is_file()
    assert "Restart=always" in listener
    assert "enable --now simpleai-compute-listener@demo.service" in actions.read_text()
    assert "restart simpleai-compute-listener@demo.service" in actions.read_text()
    assert "OnCalendar=*-*-* 03,09,15,21:00:00" in timer


def test_installer_bootstraps_docker_without_breaking_existing_working_docker(tmp_path):
    """Execute real installer host preflight with a mocked working Docker CLI."""
    import os
    import subprocess
    from pathlib import Path

    original = (Path(__file__).resolve().parents[1] / "worker" / "install.sh").read_text()
    assert "SimpleAI Compute Worker — isolated Linux installation" in original
    prefix = original.split('info "SimpleAI Compute Worker — isolated Linux installation"', 1)[0]
    script = tmp_path / "preflight.sh"
    script.write_text(prefix + '\nprintf "BOOTSTRAP_PASSED\\n"\n')
    mock = tmp_path / "bin"
    mock.mkdir()
    log = tmp_path / "root-changes.log"
    docker = mock / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        "case \"$1 $2\" in\n"
        "  'compose version'|'info ' ) exit 0 ;;\n"
        "  * ) exit 99 ;;\n"
        "esac\n"
    )
    docker.chmod(0o755)
    for tool in ("sudo", "systemctl", "pacman", "apt-get", "dnf", "usermod", "sg"):
        stub = mock / tool
        stub.write_text("#!/bin/sh\nprintf '%s\\n' '" + tool +
                        "' >> \"$SIMPLEAI_TEST_CHANGES\"\nexit 99\n")
        stub.chmod(0o755)
    env = {**os.environ, "HOME": str(tmp_path),
           "PATH": str(mock) + os.pathsep + os.environ.get("PATH", ""),
           "SIMPLEAI_TEST_CHANGES": str(log)}
    finished = subprocess.run(["bash", str(script), "https://proxy.example.com"],
                              env=env, capture_output=True, text=True, timeout=15)
    assert finished.returncode == 0, finished.stderr
    assert "BOOTSTRAP_PASSED" in finished.stdout
    assert not log.exists(), "Existing working Docker must never trigger sudo/pacman/systemctl"


def test_installer_host_bootstrap_has_explicit_security_boundaries():
    """Check fail-closed defaults for privileged operations and distro support."""
    from pathlib import Path
    installer = (Path(__file__).resolve().parents[1] / "worker" / "install.sh").read_text()

    assert 'install_host_packages\nstart_host_docker\nensure_docker_user_access' in installer
    assert installer.index("install_host_packages\nstart_host_docker") < installer.index(
        "ENROLLMENT_CODE=\"$2\""), "Never claim a short-lived code before host prerequisites"
    assert "pacman -S --needed --noconfirm" in installer
    assert "No -Sy: never risk a partial upgrade" in installer
    assert "apt-get update" in installer and "apt-get install -y" in installer
    assert "dnf install -y" in installer
    assert "systemctl enable --now docker.service" in installer
    assert "root-equivalent privileges" in installer
    assert "Type YES" in installer
    assert "usermod -aG docker" in installer
    assert 'exec sg docker -c ' in installer
    assert 'exec sudo -H -u "$(id -un)" -g docker --' in installer
    assert 'env SIMPLEAI_DOCKER_GROUP_REENTRY=1' in installer
    assert 'systemctl is-active --quiet docker.service' in installer
    assert 'SIMPLEAI_DOCKER_GROUP_REENTRY' in installer
    assert "sudo -v </dev/tty" in installer
    assert "DOCKER_HOST is set" in installer
    assert "$base.sha256" in installer
    assert '[[ "$expected" =~ ^[a-fA-F0-9]{64}$ && "$expected" == "$actual" ]]' in installer
    assert 'Docker daemon is unavailable. Start Docker or configure access' not in installer


def test_installer_bootstraps_fresh_arch_packages_then_starts_daemon(tmp_path):
    """Run the real preflight against a fake fresh Arch host without root."""
    import os
    import subprocess
    from pathlib import Path

    original = (Path(__file__).resolve().parents[1] / "worker" / "install.sh").read_text()
    prefix = original.split('info "SimpleAI Compute Worker — isolated Linux installation"', 1)[0]
    prefix = prefix.replace(". /etc/os-release", '. "$SIMPLEAI_TEST_OS_RELEASE"')
    root_function_start = prefix.index("as_root() {")
    root_function_end = prefix.index("\n}\n\ninstall_host_packages()", root_function_start)
    # Only the test stubs the root authorization. The real installer retains
    # the mandatory interactive sudo confirmation.
    prefix = (prefix[:root_function_start] + 'as_root() { "$@"; }' +
              prefix[root_function_end + 2:])
    script = tmp_path / "preflight.sh"
    script.write_text(prefix + '\nprintf "BOOTSTRAP_PASSED\\n"\n')

    os_release = tmp_path / "os-release"
    os_release.write_text("ID=arch\nID_LIKE=arch\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Keep the runner's real Docker CLI out of PATH: emulate a fresh host.
    import shutil
    for command in ("uname", "curl", "python3", "cp", "chmod", "touch"):
        target = shutil.which(command)
        assert target
        (bin_dir / command).symlink_to(target)
    docker_template = tmp_path / "docker-template"
    docker_template.write_text(
        "#!/bin/sh\n"
        "if [ \"$1 $2\" = 'compose version' ]; then exit 0; fi\n"
        "if [ \"$1\" = info ]; then test -f \"$SIMPLEAI_TEST_READY\"; exit; fi\n"
        "exit 93\n"
    )
    pacman = bin_dir / "pacman"
    pacman.write_text(
        "#!/bin/sh\n"
        "printf 'pacman %s\\n' \"$*\" >> \"$SIMPLEAI_TEST_EVENTS\"\n"
        "cp \"$SIMPLEAI_TEST_DOCKER_TEMPLATE\" \"$SIMPLEAI_TEST_BIN/docker\"\n"
        "chmod 755 \"$SIMPLEAI_TEST_BIN/docker\"\n"
    )
    systemctl = bin_dir / "systemctl"
    systemctl.write_text(
        "#!/bin/sh\n"
        "printf 'systemctl %s\\n' \"$*\" >> \"$SIMPLEAI_TEST_EVENTS\"\n"
        "if [ \"$1\" = is-active ]; then exit 1; fi\n"
        "touch \"$SIMPLEAI_TEST_READY\"\n"
    )
    for path in (pacman, systemctl):
        path.chmod(0o755)

    ready = tmp_path / "docker.started"
    events = tmp_path / "events.log"
    env = {**os.environ, "HOME": str(tmp_path),
           "PATH": str(bin_dir),
           "SIMPLEAI_TEST_OS_RELEASE": str(os_release),
           "SIMPLEAI_TEST_BIN": str(bin_dir),
           "SIMPLEAI_TEST_READY": str(ready),
           "SIMPLEAI_TEST_DOCKER_TEMPLATE": str(docker_template),
           "SIMPLEAI_TEST_EVENTS": str(events)}
    result = subprocess.run(["/bin/bash", str(script), "https://proxy.example.com"],
                            env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert "BOOTSTRAP_PASSED" in result.stdout
    assert events.read_text().splitlines() == [
        "pacman -S --needed --noconfirm python docker docker-compose",
        "systemctl is-active --quiet docker.service",
        "systemctl enable --now docker.service",
    ]



def test_installer_falls_back_to_sudo_docker_group_without_sg(tmp_path):
    """Regression: fresh Omarchy can have Docker but no sg binary.

    Execute the installer group-reentry function with all privileged commands
    stubbed; the test must never alter the runner's actual groups.
    """
    import os
    import shutil
    import subprocess
    from pathlib import Path

    script = (Path(__file__).resolve().parents[1] / "worker" / "install.sh").read_text()
    function = "ensure_docker_user_access() {" + script.split(
        "ensure_docker_user_access() {", 1)[1].split(
        "\n}\n\ninstall_host_packages", 1)[0] + "\n}\n"

    consent = (
        '  [[ -r /dev/tty && -w /dev/tty ]] ||\n'
        '    fail "Explicit consent is required to grant the Docker group. Use an interactive terminal."\n'
        "  local answer=''\n"
        '  IFS= read -r -p "Allow this Linux user passwordless Docker access? Type YES: " answer </dev/tty ||\n'
        '    fail "Could not read Docker access decision."'
    )
    assert consent in function
    function = function.replace(consent, "  local answer=YES")
    assert "sudo -v </dev/tty" in function
    function = function.replace("sudo -v </dev/tty", "sudo -v </dev/null")

    stubs = tmp_path / "bin"
    stubs.mkdir()
    for cmd in ("tr", "grep"):
        target = shutil.which(cmd)
        assert target
        (stubs / cmd).symlink_to(target)
    (stubs / "docker").write_text("#!/bin/sh\nexit 1\n")
    (stubs / "stat").write_text("#!/bin/sh\nprintf 'docker\\n'\n")
    (stubs / "id").write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = -un ]; then printf 'vid\\n'; "
        "else printf 'users\\n'; fi\n"
    )
    (stubs / "usermod").write_text(
        "#!/bin/sh\n"
        "printf 'USERMOD %s\\n' \"$*\" >> \"$EVENTS\"\n"
    )
    (stubs / "sudo").write_text(
        "#!/bin/sh\n"
        "printf 'SUDO %s\\n' \"$*\" >> \"$EVENTS\"\n"
    )
    for path in stubs.iterdir():
        if not path.is_symlink():
            path.chmod(0o755)

    runner = tmp_path / "test.sh"
    runner.write_text(
        "#!/usr/bin/env bash\n"
        "set -Eeuo pipefail\n"
        'fail() { printf "%s\\n" "$*" >&2; exit 9; }\n'
        'info() { :; }\n'
        'as_root() { "$@"; }\n'
        'PROXY_ORIGIN="https://proxy.example.com"\n'
        + function
        + 'ensure_docker_user_access "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"\n'
    )
    result = subprocess.run(
        ["/bin/bash", str(runner)],
        env={**os.environ, "PATH": str(stubs), "EVENTS": str(tmp_path / "events")},
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    events = (tmp_path / "events").read_text().splitlines()
    assert events[0] == "USERMOD -aG docker vid"
    assert "SUDO -v" in events
    assert any(line.startswith("SUDO -H -u vid -g docker -- env "
                               "SIMPLEAI_DOCKER_GROUP_REENTRY=1 ")
               for line in events), events
    assert all("sg " not in line for line in events)


def test_installer_does_not_restart_running_docker_for_socket_denial(tmp_path):
    """A working root daemon with denied user access must not be restarted."""
    import os
    import subprocess
    from pathlib import Path

    script = (Path(__file__).resolve().parents[1] / "worker" / "install.sh").read_text()
    fn = "start_host_docker() {" + script.split(
        "start_host_docker() {", 1)[1].split("\n}\n\nensure_docker_user_access", 1)[0] + "\n}\n"
    mock = tmp_path / "bin"
    mock.mkdir()
    (mock / "docker").write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = info ]; then\n"
        "  if [ \"$RUNNING_AS_SUDO\" = yes ]; then exit 0; fi\n"
        "  exit 1\n"
        "fi\n"
    )
    (mock / "systemctl").write_text(
        "#!/bin/sh\n"
        "printf 'systemctl %s\\n' \"$*\" >> \"$EVENTS\"\n"
        "if [ \"$1\" = is-active ]; then exit 0; fi\n"
        "exit 8\n"
    )
    (mock / "sudo").write_text(
        "#!/bin/sh\n"
        "printf 'sudo %s\\n' \"$*\" >> \"$EVENTS\"\n"
        "RUNNING_AS_SUDO=yes \"$@\"\n"
    )
    for p in mock.iterdir():
        p.chmod(0o755)
    harness = tmp_path / "script.sh"
    harness.write_text(
        "#!/usr/bin/env bash\nset -Eeuo pipefail\n"
        'fail() { echo "$*" >&2; exit 9; }\n'
        'info() { :; }\n'
        'as_root() { echo "UNEXPECTED ROOT" >&2; exit 9; }\n'
        + fn + "start_host_docker\n"
    )
    result = subprocess.run(
        ["/bin/bash", str(harness)],
        env={**os.environ, "PATH": str(mock), "EVENTS": str(tmp_path / "events"),
             "RUNNING_AS_SUDO": "no"},
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "events").read_text().splitlines() == [
        "systemctl is-active --quiet docker.service",
        "sudo docker info",
    ]


def test_proxy_host_listener_invokes_safe_updater_for_sha_notice(tmp_path):
    """Host listener bridges worker signal to the existing GHCR-only updater."""
    import os
    import subprocess
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "worker" / "auto-update.sh"
    home = tmp_path / "home"
    node = home / ".local/share/simpleai-compute/demo"
    node.mkdir(parents=True)
    (node / "docker-compose.yml").write_text(
        "services:\n  compute-worker:\n    image: ghcr.io/lukacek/simple-aiproxy-worker:latest\n")
    helpers = tmp_path / "bin"
    helpers.mkdir()
    actions = tmp_path / "actions.log"
    changed = tmp_path / "updated"
    acknowledged = tmp_path / "acknowledged"
    # Prior state may be malformed; host reporting must recover atomically.
    (node / ".host-updater-status.json").write_text(
        '{"last_result":[],"last_error":{},"last_check_at":"corrupt"}')

    docker = helpers / "docker"
    docker.write_text(r'''#!/usr/bin/env python3
import json, os, pathlib, sys
a = sys.argv[1:]
log = pathlib.Path(os.environ["MOCK_ACTIONS"])
with log.open("a") as f:
    f.write(" ".join(a).replace("\n", " ") + "\n")
if a[:2] == ["compose", "config"]:
    print(json.dumps({"services": {"compute-worker": {
        "image": "ghcr.io/lukacek/simple-aiproxy-worker:latest"}}}))
elif a[:3] == ["compose", "ps", "-q"] or a[:4] == ["compose", "ps", "-a", "-q"]:
    print("demo-container")
elif a[:2] == ["inspect", "--format"]:
    print("running" if "State.Status" in a[2] else "sha256:old")
elif a[:3] == ["image", "inspect", "--format"]:
    print("sha256:new")
elif a[:3] == ["compose", "exec", "-T"]:
    cmd = " ".join(a)
    if "/compute/update-drain" in cmd:
        print("released" if a[-1] == "release" else "drained")
    elif 'print(node)' in cmd:
        print("a" * 32)
    elif "p.is_file()" in cmd:
        print("b" * 40)
    elif 'os.getenv("WORKER_BUILD_REVISION"' in cmd:
        print("b" * 40 if pathlib.Path(os.environ["MOCK_UPDATED"]).exists() else "a" * 40)
    elif "p.unlink()" in cmd:
        pathlib.Path(os.environ["MOCK_ACK"]).write_text("ACK")
elif a[:2] == ["compose", "up"]:
    pathlib.Path(os.environ["MOCK_UPDATED"]).write_text("1")
''')
    docker.chmod(0o700)
    sleeper = helpers / "sleep"
    # Prove the still-running listener no longer owns the update lock.
    sleeper.write_text("#!/bin/sh\nflock -n \"$HOME/.local/share/simpleai-compute/demo/.update.lock\" true || exit 91\nexit 17\n")
    sleeper.chmod(0o700)
    env = {**os.environ, "HOME": str(home),
           "PATH": str(helpers) + os.pathsep + os.environ.get("PATH", ""),
           "MOCK_ACTIONS": str(actions), "MOCK_UPDATED": str(changed),
           "MOCK_ACK": str(acknowledged)}
    completed = subprocess.run(["bash", str(script), "--listen", "demo"],
                               env=env, capture_output=True, text=True, timeout=12)
    # The fake 'sleep' stops the otherwise persistent systemd listener.
    assert completed.returncode == 17, completed.stderr
    assert "Host listener started" in completed.stdout
    assert changed.exists() and acknowledged.read_text() == "ACK"
    log = actions.read_text()
    assert "pull --quiet ghcr.io/lukacek/simple-aiproxy-worker:latest" in log
    assert "compose up -d --no-build --no-deps --force-recreate --pull never compute-worker" in log
    import json
    report = json.loads((node / ".host-updater-status.json").read_text())
    assert report["last_result"] == "updated_unverified"
    assert report["last_source"] == "proxy"
    assert report["last_success_at"] > 0
    assert report["last_check_at"] > 0
    assert report["last_error"] == "inference_unverified"
    assert (node / ".host-updater-status.json").stat().st_mode & 0o777 == 0o600


def test_cpu_worker_image_does_not_download_unused_llama_web_ui():
    from pathlib import Path
    dockerfile = (Path(__file__).resolve().parents[1] /
                  "worker" / "Dockerfile").read_text(encoding="utf-8")
    assert "-DLLAMA_BUILD_UI=OFF" in dockerfile
    assert "-DLLAMA_USE_PREBUILT_UI=OFF" in dockerfile
    assert "cmake --build build --target llama-server" in dockerfile



def test_setup_runtime_residency_limit_is_opt_in_and_bounded():
    assert validate_setup(VALID)["max_loaded_models"]=="auto"
    for value in ("auto","1","2","3","4",2):
        settings=validate_setup({**VALID,"max_loaded_models":value})
        service=yaml.safe_load(compose_text(settings))["services"]["compute-worker"]
        assert service["environment"]["WORKER_MAX_LOADED_MODELS"]==str(value)
        assert service["environment"].get("WORKER_MAX_LOADED_MODELS_PINNED") == (
            "true" if str(value) == "1" else None
        )
        assert service["mem_limit"]=="4g"
    for value in (True,0,5,"9","unbounded",[],{}):
        with pytest.raises(ValueError):
            validate_setup({**VALID,"max_loaded_models":value})


def test_concurrency_needs_no_worker_configuration():
    for setting in (1,2,"auto","4"):
        env=yaml.safe_load(compose_text(validate_setup({**VALID,"max_concurrent_inference":setting})))["services"]["compute-worker"]["environment"]
        assert "WORKER_MAX_CONCURRENT_INFERENCE" not in env
    for setting in (True,0,"5",[]):
        with pytest.raises(ValueError):
            validate_setup({**VALID,"max_concurrent_inference":setting})


def test_installer_retry_lookup_is_local_and_bound_to_origin(tmp_path):
    import hashlib
    import os
    import subprocess
    import sys
    from pathlib import Path
    script = (Path(__file__).resolve().parents[1] / "worker" / "install.sh").read_text()
    marker = 'INSTALL_DIR="$(python3 - "$ENROLLMENT_CODE" "$PROXY_ORIGIN" <<\'PY\'\n'
    embedded = script.split(marker, 1)[1].split("\nPY\n", 1)[0]
    target = tmp_path / ".local/share/simpleai-compute/test-worker"
    target.mkdir(parents=True)
    token = "A" * 43
    origin = "https://proxy.example.com"
    (target / ".setup-token.sha256").write_text(
        hashlib.sha256((token + "\0" + origin).encode()).hexdigest())
    (target / ".env").write_text("SIMPLEAI_PROXY_URL=https://worker-gateway.example.com\n")
    (target / "docker-compose.yml").write_text("services:\n  compute-worker: {}\n")
    def lookup(code, url):
        return subprocess.check_output([sys.executable, "-c", embedded, code, url],
                                       env={**os.environ, "HOME": str(tmp_path)}, text=True).strip()
    assert lookup(token, origin) == str(target)
    assert lookup("B" * 43, origin) == ""
    assert lookup(token, "https://different.example.com") == ""
    (target / "docker-compose.yml").unlink()
    assert lookup(token, origin) == ""


def test_installer_does_not_force_recreate_on_enrollment_or_retry():
    from pathlib import Path
    script = (Path(__file__).resolve().parents[1] / "worker" / "install.sh").read_text()
    assert "docker compose start compute-worker" in script
    assert "--force-recreate" not in script
    assert "os.rename(temporary, target)" in script


def test_image_healthcheck_reports_fresh_local_snapshot_only(tmp_path):
    from worker.healthcheck import healthy
    from compute_worker_snapshot import STATUS_FILE, write_snapshot
    assert not healthy(tmp_path, now=1000)
    write_snapshot(tmp_path / STATUS_FILE, {"schema": 1, "updated_at": 950, "connected": False})
    assert healthy(tmp_path, now=1000)
    assert not healthy(tmp_path, now=1100)
    assert not healthy(tmp_path, now=900)
    write_snapshot(tmp_path / STATUS_FILE, {"schema": 1, "updated_at": True})
    assert not healthy(tmp_path, now=1000)


def test_piped_installer_docker_cannot_consume_remaining_shell_code(tmp_path):
    import os
    import subprocess
    from pathlib import Path
    script = (Path(__file__).resolve().parents[1] / "worker/install.sh").read_text()
    # Execute the actual installer Docker wrapper in a streamed Bash script.
    wrapper = script.split("docker() {", 1)[1].split("}", 1)[0]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_text("#!/bin/sh\ncat > \"$CAPTURE\"\n")
    fake.chmod(0o700)
    captured = tmp_path / "stdin"
    env = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
           "CAPTURE": str(captured)}
    result = subprocess.run(["bash"], input="docker() {" + wrapper + "}\n"
                            "docker compose exec -T compute-worker test -s /data/identity.json\n"
                            "printf 'INSTALL_CONTINUED\\n'\n",
                            env=env, text=True, capture_output=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert "INSTALL_CONTINUED" in result.stdout
    assert captured.read_text() == ""

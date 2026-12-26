"""Isolated host-updater tests: temporary homes, fake HTTPS, no real Docker."""
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
BOOT = ROOT / "worker/updater-bootstrap.sh"
ORIGIN = "https://proxy.example.test"


def fake_core(version, *, probe=0, listener=0):
    return f"""#!/usr/bin/env bash
# SimpleAI Managed Worker Updater v1
# SimpleAI updater release: {version}
case "$1" in
  --self-check) echo {version} ;;
  --probe) exit {probe} ;;
  --check) echo image-check-{version} ;;
  --listen) exit {listener} ;;
  *) exit 2 ;;
esac
"""


@pytest.fixture
def local(tmp_path):
    home = tmp_path / "home"
    directory = home / ".local/share/simpleai-compute/demo"
    directory.mkdir(parents=True)
    (directory / ".env").write_text(f"SIMPLEAI_PROXY_URL={ORIGIN}\n")
    (directory / ".updater-origin").write_text(ORIGIN + "\n")
    (directory / "auto-update.sh").write_text(fake_core(3))
    (directory / "models.marker").write_text("unchanged")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    source = tmp_path / "remote.sh"
    curl = bin_dir / "curl"
    curl.write_text("""#!/usr/bin/env python3
import os, shutil, sys
args = sys.argv[1:]
assert "-L" not in args and "-fsSL" not in args
assert args[0] == "-q"
paths = {"https://proxy.example.test/compute/auto-update.sh": "MOCK_REMOTE",
         "https://proxy.example.test/compute/updater-bootstrap.sh": "MOCK_BOOTSTRAP",
         "https://proxy.example.test/compute/uninstall.sh": "MOCK_UNINSTALL"}
key=next(k for url,k in paths.items() if url in args)
shutil.copyfile(os.environ[key], args[args.index("-o") + 1])
""")
    curl.chmod(0o700)
    env = {**os.environ, "HOME": str(home), "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
           "MOCK_REMOTE": str(source)}
    return directory, source, env


def run(local, mode="--refresh", *extra):
    directory, _, env = local
    (directory / ".updater-last-refresh").unlink(missing_ok=True)
    return subprocess.run(["bash", str(BOOT), mode, "demo", *extra], env=env,
                          capture_output=True, text=True, timeout=15)


def test_self_update_and_future_release(local):
    directory, source, _ = local
    source.write_text(fake_core(4))
    result = run(local, "--check")
    assert result.returncode == 0, result.stderr
    assert "waiting for listener" in result.stdout
    assert "image-check-4" not in result.stdout
    assert (directory / ".updater-previous.sh").read_text() == fake_core(3)
    assert (directory / "auto-update.sh").read_text() == fake_core(4)
    assert (directory / "models.marker").read_text() == "unchanged"
    assert (directory / ".updater-self-status").read_text().strip() == "installed"
    assert (directory / ".updater-pending").exists()
    source.write_text(fake_core(5))
    assert run(local).returncode == 0
    assert (directory / "auto-update.sh").read_text() == fake_core(4)
    assert run(local, "--confirm", "3").returncode != 0
    assert (directory / ".updater-pending").exists()
    assert run(local, "--confirm", "4").returncode == 0
    source.write_text(fake_core(4))
    checked = run(local, "--check")
    assert "image-check-4" in checked.stdout
    source.write_text(fake_core(5))
    assert run(local).returncode == 0
    assert (directory / "auto-update.sh").read_text() == fake_core(5)


def test_bad_script_probe_or_downgrade_keeps_working_core(local):
    directory, source, _ = local
    for candidate in (fake_core(4) + "\nif ; then", fake_core(4, probe=1),
                      fake_core(2), fake_core(3) + "\n# same release"):
        source.write_text(candidate)
        assert run(local).returncode == 0
        assert (directory / "auto-update.sh").read_text() == fake_core(3)
        assert not (directory / ".updater-pending").exists()


def test_listener_early_failure_rolls_back_exact_candidate(local):
    directory, source, _ = local
    source.write_text(fake_core(4, listener=9))
    result = run(local, "--listen")
    assert result.returncode == 0, result.stderr
    assert "restored last updater" in result.stdout
    assert (directory / "auto-update.sh").read_text() == fake_core(3)
    assert (directory / ".updater-rejected-digest").read_text().strip() == hashlib.sha256(source.read_bytes()).hexdigest()
    assert run(local).returncode == 0
    assert (directory / "auto-update.sh").read_text() == fake_core(3)


def test_busy_update_lock_defers_refresh(local):
    import fcntl
    directory, source, _ = local
    source.write_text(fake_core(4))
    with (directory / ".update.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert run(local).returncode == 0
        assert (directory / "auto-update.sh").read_text() == fake_core(3)
    assert run(local).returncode == 0
    assert (directory / "auto-update.sh").read_text() == fake_core(4)


def test_origin_mismatch_is_rejected_before_fetch(local):
    directory, source, _ = local
    source.write_text(fake_core(4))
    (directory / ".env").write_text("SIMPLEAI_PROXY_URL=https://other.example.test\n")
    assert run(local).returncode != 0
    assert (directory / "auto-update.sh").read_text() == fake_core(3)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs and flock")
def test_legacy_recovery_stops_only_verified_idle_process(local, tmp_path):
    # Some Linux sandboxes omit this procfs feature even for our own tasks.
    # This test needs it to observe the child, just as recovery does.
    pid = os.getpid()
    try:
        Path(f"/proc/{pid}/task/{pid}/children").read_text()
    except FileNotFoundError:
        pytest.skip("procfs per-task children files are unavailable")
    directory, _, env = local
    source = (ROOT / "worker/enable-auto-updates.sh").read_text()
    recovery = source.split('python3 - "$1" "$2" <<\'PY\'\n', 1)[1].split("\nPY\n}", 1)[0]
    core = directory / "auto-update.sh"
    core.write_text("""#!/usr/bin/env bash
# SimpleAI Managed Worker Updater v1
exec 9>"$(dirname "$0")/.update.lock"
flock -n 9 || exit 1
while :; do sleep 20; done
""")
    child = subprocess.Popen(["bash", str(core), "--listen", "demo"], env=env, start_new_session=True)
    try:
        # Wait until the old process has really entered its sleep after locking.
        fdinfo = Path(f"/proc/{child.pid}/fdinfo/9")
        children_path = Path(f"/proc/{child.pid}/task/{child.pid}/children")
        for _ in range(100):
            try:
                ids = children_path.read_text().split()
                if len(ids) == 1 and "FLOCK" in fdinfo.read_text():
                    cmd = Path(f"/proc/{ids[0]}/cmdline").read_bytes()
                    if b"sleep\x0020\x00" in cmd:
                        break
            except OSError:
                pass
            time.sleep(.02)
        else:
            pytest.fail("Legacy listener failed to enter idle")
        systemctl = Path(env["PATH"].split(os.pathsep)[0]) / "systemctl"
        systemctl.write_text("""#!/usr/bin/env python3
import os, signal, sys
pid = int(os.environ["FAKE_MAINPID"])
if sys.argv[2] == "show":
    print(pid)
elif sys.argv[2] == "stop":
    os.killpg(pid, signal.SIGTERM)
    try:
        os.killpg(pid, signal.SIGCONT)
    except ProcessLookupError:
        pass
else:
    sys.exit(9)
""")
        systemctl.chmod(0o700)
        env = {**env, "FAKE_MAINPID": str(child.pid)}
        def recover(state):
            (directory / ".host-updater-status.json").write_text(json.dumps({
                "last_result": state, "reported_at": int(time.time())}))
            return subprocess.run([sys.executable, "-c", recovery, str(directory), "demo"],
                                  env=env, capture_output=True, text=True, timeout=10)
        blocked = recover("checking")
        assert blocked.returncode == 2, blocked.stderr
        assert child.poll() is None
        recovered = recover("updated")
        assert recovered.returncode == 10, recovered.stderr
        child.wait(timeout=3)
        assert (directory / ".update.lock").exists()
        assert (directory / "models.marker").read_text() == "unchanged"
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=3)


def test_interrupted_pending_write_does_not_block_recovery(local):
    directory, source, _ = local
    (directory / ".updater-pending").write_text("f"*64)
    source.write_text(fake_core(4))
    assert run(local).returncode == 0
    assert (directory / "auto-update.sh").read_text() == fake_core(4)


def test_bootstrap_release_rollback_via_stable_launcher(local, tmp_path):
    directory, source, env = local
    boot = directory / "updater-bootstrap.sh"
    boot.write_bytes(BOOT.read_bytes())
    original = boot.read_bytes()
    remote = tmp_path / "bootstrap-new.sh"
    remote.write_text("""#!/usr/bin/env bash
# SimpleAI stable updater bootstrap v1
# SimpleAI bootstrap release: 2
if [[ "$1" == "--self-check" ]]; then echo 2; exit 0; fi
exit 9
""")
    source.write_text(fake_core(3))
    env = {**env, "MOCK_BOOTSTRAP": str(remote), "SIMPLEAI_BOOTSTRAP_SUPERVISED": "1"}
    staged = run((directory, source, env))
    assert staged.returncode == 0, staged.stderr
    assert boot.read_bytes() == remote.read_bytes()
    assert (directory / ".bootstrap-pending").exists()
    launcher = ROOT / "worker/updater-launcher.sh"
    restored = subprocess.run(["bash", str(launcher), "--listen", "demo"], env=env,
                              capture_output=True, text=True, timeout=15)
    assert restored.returncode == 0, restored.stderr
    assert "restored last working bootstrap" in restored.stdout
    assert boot.read_bytes() == original
    assert not (directory / ".bootstrap-pending").exists()
    assert (directory / ".bootstrap-rejected-digest").read_text().strip() == hashlib.sha256(remote.read_bytes()).hexdigest()


def test_uninstall_helper_updates_without_executing_it(local, tmp_path):
    directory, source, env = local
    boot = directory / "updater-bootstrap.sh"
    boot.write_bytes(BOOT.read_bytes())
    remote = tmp_path / "bootstrap-same.sh"
    remote.write_bytes(BOOT.read_bytes())
    target = Path(env["HOME"]) / ".local/bin/simpleai-uninstall"
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/bash\n# SimpleAI managed worker uninstall v1\n# SimpleAI uninstaller release: 1\nexit 1\n")
    next_helper = tmp_path / "uninstaller-new.sh"
    next_helper.write_text(target.read_text().replace("release: 1","release: 2"))
    source.write_text(fake_core(3))
    env={**env, "MOCK_BOOTSTRAP":str(remote), "MOCK_UNINSTALL":str(next_helper), "SIMPLEAI_BOOTSTRAP_SUPERVISED":"1"}
    result=run((directory,source,env))
    assert result.returncode == 0, result.stderr
    assert target.read_bytes() == next_helper.read_bytes()
    assert (directory/"models.marker").read_text()=="unchanged"

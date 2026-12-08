import json
import os
import signal
import socket
import threading
import time

import pytest

from sentinel import cli


def write_cfg(tmp_path, checks, **top):
    import yaml

    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump({"checks": checks, "status_port": None, **top}))
    return p


def open_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen()
    return s, s.getsockname()[1]


def test_once_healthy_and_unhealthy(tmp_path, capsys):
    lst, port = open_port()
    try:
        p = write_cfg(tmp_path, [{"id": "tcp1", "type": "tcp", "host": "127.0.0.1", "port": port}])
        assert cli.main(["run", str(p), "--once"]) == 0
        assert "tcp1" in capsys.readouterr().out
        assert json.loads((tmp_path / "sentinel-state.json").read_text())["checks"]["tcp1"]["status"] == "ok"
    finally:
        lst.close()
    p = write_cfg(
        tmp_path, [{"id": "cmd", "type": "command", "command": ["false"], "thresholds": {"failing_after": 1}}]
    )
    assert cli.main(["run", str(p), "--once"]) == 1
    assert "failing" in capsys.readouterr().out


def test_dry_run_writes_nothing(tmp_path, capsys):
    p = write_cfg(tmp_path, [{"id": "cmd", "type": "command", "command": ["false"], "restart": {"command": ["true"]}}])
    assert cli.main(["run", str(p), "--once", "--dry-run"]) == 1
    assert not (tmp_path / "sentinel-state.json").exists()
    assert "dry-run" in capsys.readouterr().err


def test_status_from_state_file(tmp_path, capsys):
    p = write_cfg(tmp_path, [{"id": "cmd", "type": "command", "command": ["true"]}])
    assert cli.main(["status", str(p)]) == 1
    assert "no state yet" in capsys.readouterr().err
    cli.main(["run", str(p), "--once"])
    capsys.readouterr()
    assert cli.main(["status", str(p), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["checks"]["cmd"]["status"] == "ok"
    p2 = write_cfg(tmp_path, [{"id": "cmd", "type": "command", "command": ["true"]}], state_file=None)
    assert cli.main(["status", str(p2)]) == 1


def test_errors_exit_2(tmp_path, capsys):
    p = tmp_path / "bad.yaml"
    p.write_text("checks: []\n")
    assert cli.main(["run", str(p)]) == 2
    assert "no checks" in capsys.readouterr().err
    assert cli.main(["run", str(tmp_path / "missing.yaml")]) == 2
    p = write_cfg(
        tmp_path, [{"id": "a", "type": "tcp", "host": "h", "port": 1}], state_file=str(tmp_path / "nodir" / "s.json")
    )
    assert cli.main(["run", str(p), "--once"]) == 2
    assert "does not exist" in capsys.readouterr().err
    p = write_cfg(
        tmp_path,
        [{"id": "a", "type": "tcp", "host": "h", "port": 1}],
        notifiers=[{"type": "telegram", "token_env": "NOPE_T", "chat_env": "NOPE_C"}],
    )
    assert cli.main(["run", str(p), "--once"]) == 2
    assert "NOPE_T" in capsys.readouterr().err


def test_run_loop_with_status_server_and_url(tmp_path, capsys):
    lst, port = open_port()
    srv, sport = open_port()
    srv.close()
    p = write_cfg(
        tmp_path, [{"id": "t", "type": "tcp", "host": "127.0.0.1", "port": port, "interval": 1}], status_port=sport
    )
    stop = threading.Event()
    args = cli.argparse.Namespace(config=str(p), dry_run=False, once=False)
    out = {}
    th = threading.Thread(target=lambda: out.setdefault("rc", cli.cmd_run(args, stop)))
    th.start()
    try:
        for _ in range(200):  # wait until the status server listens
            try:
                socket.create_connection(("127.0.0.1", sport), timeout=1).close()
                break
            except OSError:
                time.sleep(0.05)
        rc = cli.main(["status", "--url", f"http://127.0.0.1:{sport}/status"])
        assert rc == 0 and "t " in capsys.readouterr().out
    finally:
        stop.set()
        th.join(5)
        lst.close()
    assert out["rc"] == 0 and (tmp_path / "sentinel-state.json").exists()


@pytest.mark.skipif(not hasattr(signal, "SIGTERM"), reason="posix only")
def test_sigterm_is_a_clean_stop(tmp_path):
    p = write_cfg(tmp_path, [{"id": "c", "type": "command", "command": ["true"], "interval": 1}])
    args = cli.argparse.Namespace(config=str(p), dry_run=False, once=False)
    threading.Timer(0.3, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
    old = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
    try:
        assert cli.cmd_run(args) == 0
    finally:
        signal.signal(signal.SIGTERM, old[0])
        signal.signal(signal.SIGINT, old[1])
    assert json.loads((tmp_path / "sentinel-state.json").read_text())["checks"]["c"]["status"] == "ok"


def test_example_config_parses():
    from pathlib import Path

    from sentinel import load_config

    cfg = load_config(Path(__file__).parent.parent / "examples" / "sentinel.yaml")
    assert [c.id for c in cfg.checks] == ["api", "db", "worker", "export", "disk"]
    assert cfg.checks[4].params["command"][:2] == ("sh", "-c")

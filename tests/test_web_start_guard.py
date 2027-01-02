"""대시보드(pim_web_viewer)가 예약된 보드에 시험을 겹쳐 시작하지 않는지 본다.

래퍼(scripts/with_pim_board.sh)는 진짜를 쓰고, 예약 도구와 pim_check.py 는 가짜로 바꾼다.
REPO_DIR 을 임시 폴더로 돌리므로 진짜 pim_check.py 는 어떤 경우에도 실행되지 않는다.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

import pim_web_viewer as v
import run_control

ROOT = Path(__file__).resolve().parents[1]
BOARD = "192.168.214.4"
OTHER = "203.0.113.9"

# `board with <id> ... -- 명령` 만 흉내 낸다. 거절 출력은 진짜 도구의 것과 같다.
FAKE_CONTROL = """#!/usr/bin/env bash
printf '%s\\n' "$@" > "$FAKE_DIR/control-args"
if [[ -r "$FAKE_DIR/refuse" ]]; then cat "$FAKE_DIR/refuse" >&2; exit 4; fi
[[ -r "$FAKE_DIR/hang" ]] && exec sleep 30
while [[ "$1" != "--" ]]; do shift; done
shift
"$@"
"""
FAKE_RUN = """import json, os, sys
with open(os.path.join(os.environ["FAKE_DIR"], "runs"), "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "board": os.environ.get("PIM_BOARD_ID"),
                        "password": os.environ.get("PIM_PASSWORD")}) + "\\n")
"""
BUSY = json.dumps({"error": {"code": "BOARD_BUSY", "reason": "exclusive_holder", "conflicting_board": {
    "board_id": "pim", "holder_id": "hld-1", "mode": "exclusive", "purpose": "연휴 연속 녹화",
    "granted_until": "2027-01-03T05:24:44.749Z"}}}, ensure_ascii=False)
# 지금은 비어 있지만 요청한 12시간 안에 다른 예약이 시작될 때의 출력이다.
RESERVED = json.dumps({"error": {"code": "BOARD_RESERVED", "reason": "shortening_not_accepted", "conflicting_board": {
    "board_id": "pim", "reservation_id": "rsv-1", "mode": "exclusive", "purpose": "야간 회귀",
    "from": "2027-01-03T12:00:00.000Z", "to": "2027-01-03T21:30:00.000Z"}}}, ensure_ascii=False)


@pytest.fixture
def dash(tmp_path, monkeypatch):
    """가짜 도구를 물린 대시보드. 실행된 시험의 기록을 읽는 함수를 돌려준다."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pim_check.py").write_text(FAKE_RUN, encoding="utf-8")
    control = tmp_path / "jhw-control"
    control.write_text(FAKE_CONTROL, encoding="utf-8")
    control.chmod(0o755)
    (tmp_path / "control.env").write_text("", encoding="utf-8")
    for key in ("PIM_BOARD_LOCK_HELD", "PIM_BOARD_LOCK_OWNER_PID", "PIM_BOARD_LOCK_SESSION",
                "PIM_BOARD_LOCK_BOARD_ID", "PIM_BOARD_SESSION", "PIM_BOARD_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FAKE_DIR", str(tmp_path))
    monkeypatch.setenv("JHW_CONTROL_BIN", str(control))
    monkeypatch.setenv("JHW_CONTROL_ENV", str(tmp_path / "control.env"))
    monkeypatch.setenv("TZ", "Asia/Seoul")
    time.tzset()
    monkeypatch.setattr(v, "REPO_DIR", str(repo))
    monkeypatch.setattr(v, "_producer_events_dir", lambda: str(tmp_path / "events"))
    monkeypatch.setattr(v, "_list_plans", lambda: ["smoke", "smoke_safe", "long_watch"])
    monkeypatch.setattr(v, "build_state", lambda _path: {"exists": False})

    def runs(expected: int) -> list[dict]:
        path = tmp_path / "runs"
        deadline = time.monotonic() + (5 if expected else 0.5)
        while time.monotonic() < deadline:
            if path.exists() and len(path.read_text().splitlines()) > max(expected - 1, 0):
                break
            time.sleep(0.02)
        return [json.loads(ln) for ln in path.read_text().splitlines()] if path.exists() else []

    yield tmp_path, runs
    monkeypatch.undo()
    time.tzset()


@pytest.fixture(params=[signal.SIG_DFL, signal.SIG_IGN], ids=["sigchld-default", "sigchld-ignored"])
def sigchld(request):
    """실제 서버는 SIGCHLD 를 무시한다 — 그때는 자식의 종료 코드를 알 수 없다."""
    old = signal.signal(signal.SIGCHLD, request.param)
    yield
    signal.signal(signal.SIGCHLD, old)


def _start(host=BOARD, plan="smoke"):
    return v.start_run({"plan": plan, "host": host, "user": "root", "password": "sekret"})


@pytest.mark.parametrize("plan", ["smoke", "smoke_safe"])
def test_board_run_starts_only_through_the_reservation(dash, sigchld, plan):
    tmp, runs = dash
    code, body = _start(plan=plan)
    assert code == 200, body
    args = (tmp / "control-args").read_text().splitlines()
    assert args[:3] == ["board", "with", "pim"]
    assert args[args.index("--mode") + 1] == "exclusive"
    assert args[args.index("--purpose") + 1] == f"dashboard: {plan}"
    assert "sekret" not in "\n".join(args)
    (run,) = runs(1)
    assert run["argv"][:4] == ["--plan", plan, "--host", BOARD]
    assert run["password"] == "sekret" and run["board"] == "pim"
    assert run_control.read_control(str(tmp / "events"))["pid"] == body["pid"]


@pytest.mark.parametrize("plan, length, long_lease", [("smoke", "12h", None), ("long_watch", "13h", "true")])
def test_only_long_watch_takes_a_long_reservation(dash, sigchld, plan, length, long_lease):
    tmp, runs = dash
    code, body = _start(plan=plan)
    assert code == 200, body
    args = (tmp / "control-args").read_text().splitlines()
    assert args[args.index("--for") + 1] == length
    assert (args[args.index("--long-lease") + 1] if "--long-lease" in args else None) == long_lease
    assert runs(1)[0]["argv"][:4] == ["--plan", plan, "--host", BOARD]


def test_long_watch_reservation_is_longer_than_the_run():
    """긴 예약은 만료 31분 전에 시험을 끝낸다. 12시간으로 잡으면 마지막 몇 분이 예약 밖에서 돈다."""
    watch = yaml.safe_load((ROOT / "profiles/plans/long_watch.yaml").read_text(encoding="utf-8"))
    longest = watch["case_overrides"]["monitor"]["duration_sec"]
    # 감시가 끝난 뒤 접속 복귀를 기다리는 10분과 다시 읽는 2분까지 들어가야 한다
    assert v.RESERVE_LONG["long_watch"] == "13h" and longest + 12 * 60 < 13 * 3600 - 31 * 60


@pytest.mark.parametrize("output, shown", [
    (BUSY, "연휴 연속 녹화 (01-03 14:24까지)"),
    (RESERVED, "야간 회귀 (01-03 21:00부터 01-04 06:30까지)"),
], ids=["held", "reserved-window"])
def test_reserved_board_is_refused_with_who_and_until(dash, sigchld, output, shown):
    tmp, runs = dash
    (tmp / "refuse").write_text(output + "\n", encoding="utf-8")
    code, body = _start()
    assert code == 409 and not body["ok"]
    assert body["error"] == f"보드가 예약돼 있어 시작하지 않았습니다 — {shown}"
    assert runs(0) == []
    assert run_control.read_control(str(tmp / "events")) is None


@pytest.mark.parametrize("output", ['{"error":{"code":"INVALID_CONFIG"}}', "node: not found", ""])
def test_start_is_refused_when_the_reservation_tool_fails(dash, sigchld, output):
    tmp, runs = dash
    (tmp / "refuse").write_text(output, encoding="utf-8")
    code, body = _start()
    assert code == 409 and "예약하지 못해" in body["error"]
    assert (output or "출력 없음") in body["error"]
    assert runs(0) == []


def test_start_is_refused_when_the_reservation_tool_is_missing(dash, monkeypatch):
    tmp, runs = dash
    monkeypatch.setenv("JHW_CONTROL_BIN", str(tmp / "none"))
    code, body = _start()
    assert code == 409 and "jhw-control is not executable" in body["error"]
    assert runs(0) == []


def test_start_is_refused_when_the_reservation_tool_hangs(dash, monkeypatch):
    tmp, runs = dash
    (tmp / "hang").touch()
    monkeypatch.setattr(v, "RESERVE_TIMEOUT", 0.5)
    killed = []
    real = v._signal_pid
    monkeypatch.setattr(v, "_signal_pid", lambda pid, sig: (killed.append(sig), real(pid, sig)))
    code, body = _start()
    assert code == 409 and "응답이 없어" in body["error"]
    assert killed == [signal.SIGKILL] and runs(0) == []


def test_refusal_from_an_earlier_start_is_not_read_again(dash):
    tmp, runs = dash
    (tmp / "refuse").write_text(BUSY + "\n", encoding="utf-8")
    assert _start()[0] == 409
    (tmp / "refuse").unlink()
    assert _start()[0] == 200 and len(runs(1)) == 1
    run_control.clear_control(str(tmp / "events"))
    (tmp / "refuse").write_text(BUSY + "\n", encoding="utf-8")
    assert _start()[0] == 409, "앞선 시작 표시를 이번 것으로 읽었다"


@pytest.mark.parametrize("host", ["192.168.214.004", "192.168.54788", "3232290308", "0xC0A8D604"])
def test_other_spellings_of_the_board_address_are_reserved_too(dash, host):
    tmp, runs = dash
    (tmp / "refuse").write_text(BUSY + "\n", encoding="utf-8")
    assert _start(host)[0] == 409
    assert runs(0) == []


@pytest.mark.parametrize("host", [OTHER, "192.168.214.6", "board-a"])
def test_other_hosts_start_without_a_reservation(dash, host):
    tmp, runs = dash
    (tmp / "refuse").write_text(BUSY + "\n", encoding="utf-8")
    assert _start(host)[0] == 200
    (run,) = runs(1)
    assert run["argv"][3] == host and run["board"] is None
    assert not (tmp / "control-args").exists()


def test_multi_target_starts_nothing_when_the_board_is_reserved(dash):
    tmp, runs = dash
    (tmp / "refuse").write_text(BUSY + "\n", encoding="utf-8")
    targets = [{"host": h, "user": "root", "password": "p"} for h in (OTHER, BOARD)]
    code, body = v.start_run({"plan": "smoke", "targets": targets})
    assert code == 409 and "연휴 연속 녹화" in body["error"]
    assert runs(0) == []
    (tmp / "refuse").unlink()
    code, body = v.start_run({"plan": "smoke", "targets": targets})
    assert code == 200, body
    assert {r["argv"][3]: r["board"] for r in runs(2)} == {OTHER: None, BOARD: "pim"}


@pytest.fixture
def restoring():
    """SIGTERM 을 받고도 3초 넘게 복원하는 런."""
    proc = subprocess.Popen(
        [sys.executable, "-c", "import os, signal, time\nsignal.signal(signal.SIGTERM, lambda *_: os.write(1, b'term\\n'))\n"
         "print('ready', flush=True)\nfor _ in range(300): time.sleep(0.1)"],
        stdout=subprocess.PIPE, text=True, start_new_session=True)
    assert proc.stdout.readline() == "ready\n"
    yield proc
    proc.kill()
    proc.wait()


@pytest.mark.parametrize("host", [BOARD, OTHER])
@pytest.mark.parametrize("multi", [False, True], ids=["single", "multi"])
def test_stop_lets_the_run_restore_the_board(dash, monkeypatch, restoring, host, multi):
    """복원이 오래 걸려도 런을 죽이지 않는다. 예약하지 않고 시작한 런도 같다."""
    def spawn(events_dir, *_a):
        os.makedirs(events_dir, exist_ok=True)
        return restoring.pid

    monkeypatch.setattr(v, "_spawn_one_target", spawn)
    target = {"host": host, "user": "root", "password": "p"}
    assert v.start_run({"plan": "smoke", **({"targets": [target]} if multi else target)})[0] == 200
    code, body = v.stop_run({"host": host} if multi else None)
    assert code == 200 and body["stopped"] and body["pid"] == restoring.pid
    assert restoring.stdout.readline() == "term\n"
    time.sleep(0.2)
    assert restoring.poll() is None
    again = v.start_run({"plan": "smoke", **({"targets": [target]} if multi else target)})[0]
    assert again == 409  # 복원 중에는 새로 시작하지 않는다


@pytest.mark.parametrize("host", [BOARD, OTHER])
@pytest.mark.parametrize("failure, status", [(v.ReservationRefused("예약 거절"), 409), (OSError("디스크 부족"), 500)],
                         ids=["refused", "oserror"])
def test_failed_multi_start_lets_the_first_run_restore_the_board(
        dash, monkeypatch, restoring, host, failure, status):
    """뒤 대상이 시작하지 못해 앞 대상을 끝낼 때도 죽이지 않고, 중지 중임을 알린다."""
    def spawn(events_dir, clean, _until_pass):
        if clean["host"] != host:
            raise failure
        os.makedirs(events_dir, exist_ok=True)
        return restoring.pid

    monkeypatch.setattr(v, "_spawn_one_target", spawn)
    targets = [{"host": h, "user": "root", "password": "p"} for h in (host, "203.0.113.10")]
    code, body = v.start_run({"plan": "smoke", "targets": targets})
    assert code == status and str(failure) in body["error"]
    assert restoring.stdout.readline() == "term\n"
    time.sleep(0.2)
    assert restoring.poll() is None
    assert f"{host} 시험은 중지하는 중" in body["error"]
    assert v.stop_run({"host": host})[1]["stopped"]  # 복원 중인 런은 화면에 남아 있다


def test_control_status_tells_the_page_what_to_ask(dash):
    s = v.control_status()
    assert s["read_only_plans"] == ["smoke_4ch_gate", "smoke_safe"]
    assert s["reserved_hosts"] == [BOARD]


def test_second_sigterm_does_not_cut_the_teardown():
    """예약 도구는 받은 SIGTERM 을 자식에게도 전달해, 그룹에 보내면 자식이 두 번 받는다."""
    code = (
        "import sys, time; sys.path.insert(0, sys.argv[1]); import pim_check\n"
        "pim_check._install_graceful_exit_handlers()\n"
        "try:\n    print('running', flush=True); time.sleep(30)\n"
        "finally:\n    print('teardown', flush=True); time.sleep(0.5); print('restored', flush=True)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", code, str(ROOT)], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True)
    assert proc.stdout.readline() == "running\n"
    os.kill(proc.pid, signal.SIGTERM)
    assert proc.stdout.readline() == "teardown\n"
    os.kill(proc.pid, signal.SIGTERM)
    assert proc.communicate(timeout=10)[0] == "restored\n"
    assert proc.returncode != 0

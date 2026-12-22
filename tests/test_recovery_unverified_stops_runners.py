"""복구를 확인하지 못한 보드에서 연속 실행기가 다음 시험을 시작하지 않는지 확인한다.

연속 실행 스크립트는 실제 파일을 복사해 bash 로 돌린다. 보드 점유 래퍼와 python3 만
가짜로 바꾸고, 가짜 python3 는 받은 plan 이름을 적은 뒤 정해진 종료 코드로 끝난다.
"""
from __future__ import annotations

import os
import runpy
import shutil
import subprocess
import time
from pathlib import Path

import pytest
import yaml

import history
import pim_check

ROOT = Path(__file__).resolve().parents[1]
UNVERIFIED = pim_check.EXIT_RECOVERY_UNVERIFIED

CHAIN = "auto_chain.sh"
TIMED = ["auto_overnight.sh", "auto_weekend.sh"]
PLANS = {
    CHAIN: ["smoke", "comprehensive", "release_next", "nightly"],
    "auto_overnight.sh": ["nightly", "channel_verify", "comprehensive", "release_next"],
    "auto_weekend.sh": ["nightly", "channel_verify", "comprehensive", "release_next"],
}
# 남은 시간이 1800초보다 적으면 smoke 반복에 들어가지 않는다.
NO_SMOKE_LOOP = 1000
SMOKE_LOOP = 7200


# ── runner_loop.py ────────────────────────────────────────────────

class _SecondRound(BaseException):
    """멈추지 않는 실행기를 시험에서 끊기 위한 예외. `except Exception` 에 잡히지 않는다."""


def _run_loop(monkeypatch, codes, *, dashboard=None):
    """runner_loop.py 를 실제 시작점으로 실행하고 (실행한 케이스, 종료 코드)를 돌려준다."""
    ran = []

    def run_case(case, *args, **kwargs):
        ran.append(case)
        return codes[case]

    def next_round(_seconds):
        raise _SecondRound

    monkeypatch.setattr(pim_check, "run_case", run_case)
    monkeypatch.setattr(pim_check, "list_cases", lambda **kwargs: list(codes))
    monkeypatch.setattr(history, "save_dashboard", dashboard or (lambda *args: None))
    monkeypatch.setattr(time, "sleep", next_round)
    for name in ("RUN_CASE", "RUN_TAG", "RUN_INTERVAL"):
        monkeypatch.delenv(name, raising=False)
    try:
        runpy.run_path(str(ROOT / "runner_loop.py"), run_name="__main__")
    except SystemExit as exc:
        return ran, exc.code
    except _SecondRound:
        return ran, "next round"
    return ran, None


def test_runner_loop_stops_at_the_case_with_unverified_recovery(monkeypatch, capsys):
    ran, code = _run_loop(monkeypatch, {"first": 0, "broken": UNVERIFIED, "later": 0})

    assert ran == ["first", "broken"]
    assert code == UNVERIFIED
    out = capsys.readouterr().out
    assert "STOP" in out and "broken" in out
    assert "Next run in" not in out


def test_runner_loop_stops_even_if_the_dashboard_cannot_be_saved(monkeypatch):
    def broken(*args):
        raise OSError("disk full")

    ran, code = _run_loop(monkeypatch, {"broken": UNVERIFIED, "later": 0}, dashboard=broken)

    assert ran == ["broken"]
    assert code == UNVERIFIED


def test_runner_loop_keeps_going_after_an_ordinary_failure(monkeypatch):
    ran, code = _run_loop(monkeypatch, {"first": 1, "second": 0})

    assert ran == ["first", "second"]
    assert code == "next round"


def test_container_does_not_restart_the_stopped_runner():
    """다시 켜지면 복구를 확인하지 못한 보드에서 첫 케이스부터 또 실행한다."""
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]

    assert services["runner"]["entrypoint"] == ["python", "runner_loop.py"]
    assert services["runner"]["restart"] == "no"
    assert services["dashboard"]["restart"] == "unless-stopped"


# ── scripts/auto_*.sh ─────────────────────────────────────────────

def _executable(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def _automation(tmp_path: Path, script_name: str, codes: list[int], *,
                remaining: int = NO_SMOKE_LOOP):
    """스크립트를 실행하고 (종료 코드, 실행한 plan 목록, 로그, 완료 표시 내용)을 돌려준다."""
    checkout = tmp_path / "checkout"
    scripts = checkout / "scripts"
    scripts.mkdir(parents=True)
    script = scripts / script_name
    shutil.copy2(ROOT / "scripts" / script_name, script)
    # 완료 표시는 /tmp 의 고정 경로에 쓴다. 이 PC 의 실제 파일을 건드리지 않게 옮긴다.
    text = script.read_text(encoding="utf-8")
    assert "/tmp/pim-check-" in text
    script.write_text(text.replace("/tmp/pim-check-", f"{tmp_path}/pim-check-"), encoding="utf-8")
    _executable(scripts / "with_pim_board.sh", "#!/bin/sh\nexit 0\n")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    calls = tmp_path / "plans.log"
    # 목록이 끝난 뒤에는 0 을 돌려준다. 멈추지 않는 스크립트는 10번째에서 끊는다.
    _executable(fake_bin / "python3", (
        "#!/bin/bash\n"
        f"CODES=({' '.join(map(str, codes))})\n"
        f'N=$(wc -l < "{calls}" 2>/dev/null || echo 0)\n'
        f'echo "$3" >> "{calls}"\n'
        "[ \"$N\" -lt 10 ] || kill -KILL \"$PPID\"\n"
        "exit \"${CODES[$N]:-0}\"\n"))
    _executable(fake_bin / "pgrep", "#!/bin/sh\nexit 1\n")

    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}", "TZ": "Asia/Seoul",
           "PIM_AUTOMATION_TARGET_END": str(int(time.time()) + remaining)}
    result = subprocess.run(["bash", str(script)], cwd=checkout, env=env,
                            capture_output=True, text=True, check=False, timeout=30)
    flags = list(tmp_path.glob("pim-check-*-done.flag"))
    assert len(flags) <= 1
    return (result.returncode, calls.read_text(encoding="utf-8").split(),
            result.stdout, flags[0].read_text(encoding="utf-8") if flags else "")


@pytest.mark.parametrize("script_name", [CHAIN, *TIMED])
@pytest.mark.parametrize("code", [
    pytest.param(UNVERIFIED, id="recovery-unverified"),
    # 중단된 plan 은 복원에 실패해도 4 를 돌려주지 못한다. 복구를 확인했다는 근거가 없다.
    pytest.param(130, id="interrupted"),
    pytest.param(137, id="killed"),
])
def test_chain_does_not_start_the_next_plan(tmp_path, script_name, code):
    returncode, plans, log, flag = _automation(tmp_path, script_name, [0, code])

    assert plans == PLANS[script_name][:2]
    assert returncode == code
    assert "STOP" in log and f"[{plans[1]}]" in log
    assert "complete ===" not in log and "auto_weekend complete" not in log
    assert flag.startswith("STOPPED") and plans[1] in flag and f"exit={code}" in flag


@pytest.mark.parametrize("script_name", TIMED)
@pytest.mark.parametrize("code", [UNVERIFIED, 130])
def test_smoke_repeats_stop_too(tmp_path, script_name, code):
    returncode, plans, log, flag = _automation(
        tmp_path, script_name, [0, 0, 0, 0, 0, code], remaining=SMOKE_LOOP)

    assert plans == [*PLANS[script_name], "smoke", "smoke"]
    assert returncode == code
    assert "STOP" in log
    assert flag.startswith("STOPPED")


@pytest.mark.parametrize("script_name", [CHAIN, *TIMED])
def test_chain_still_continues_after_an_ordinary_result(tmp_path, script_name):
    """FAIL(1), WARN(2), 실행 전 거부(3)는 지금처럼 다음 plan 으로 넘어간다."""
    returncode, plans, log, flag = _automation(tmp_path, script_name, [1, 2, 3, 0])

    assert plans == PLANS[script_name]
    assert returncode == 0
    assert "STOP:" not in log
    assert flag.startswith("DONE")

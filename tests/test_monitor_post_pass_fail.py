"""
tests/test_monitor_post_pass_fail.py — full monitor 의 post-pass 실패 보존 (#170).

full monitor(`monitor_until_pass=False`)는 첫 전-체크 통과 뒤의 이탈(drift)을 잡으려고
창 끝까지 관측한다. 그런데 merge 는 체크별 **가장 늦은** 실패만 남기고, verify retry 는
실패 reason 에 안정화 지표(FAIL:NO_BR 등)가 하나라도 있으면 monitor 결과 전체를 단일
retry snapshot 으로 바꾼다. 그래서 통과 뒤의 실제 실패가 나중의 일시 실패에 덮이고 retry
통과로 사라질 수 있었다.

규칙: 첫 전-체크 통과 snapshot **이후**에 나온 비-안정화 실패는 merge 와 retry 를 지나
남는다(custom_commands 는 항목 단위로 분류). 통과 전(부팅·안정화 구간)의 실패와 어디서든
안정화 지표로 분류되는 실패는 지금처럼 retry 로 회복된다. until_pass 경로는 바뀌지 않는다.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from checks.custom import CustomCommandCheck
from checks.process import ProcessCheck
from engine import Engine
from tests.proc_sample import gst_sample
from verify_retry import run_verify_with_retry


def _custom(ch0: str = "OK", ch1: str = "OK") -> dict:
    """custom_commands 결과 — 항목 출력으로 실제 validate 를 거쳐 reason 을 만든다."""
    data = {"skipped": False, "results": [
        {"name": "ch0 BITRATE", "command": "true", "output": ch0, "expected": "OK",
         "expected_min": None, "on_fail": "ch0 bitrate out of range"},
        {"name": "ch1 BITRATE", "command": "true", "output": ch1, "expected": "OK",
         "expected_min": None, "on_fail": "ch1 bitrate out of range"},
    ]}
    passed, reason = CustomCommandCheck().validate(data, {})
    return {"name": "custom_commands", "passed": passed, "reason": reason, "data": data}


def _thermal(temp: int | None = None) -> dict:
    if temp is None:
        return {"name": "thermal", "passed": True, "reason": "OK", "data": {}}
    return {"name": "thermal", "passed": False,
            "reason": f"Temperature {temp} > max 85", "data": {}}


def _snap(ch0: str = "OK", ch1: str = "OK", temp: int | None = None) -> list:
    return [_thermal(temp), _custom(ch0, ch1)]


def _process(cpu: str | None = "0.3", gst: str | None = gst_sample(10)) -> dict:
    """process 결과 — BG_Check 의 ps 출력과 gstApp 표본으로 실제 collect·validate 를 거친다."""
    config = {"processes": {"required": ["gstApp", "BG_Check_for_pim"]}}
    ssh = MagicMock()
    ssh.run.side_effect = lambda cmd: (
        ("101" if "gstApp" in cmd else "102") if cmd.startswith("pgrep")
        else gst if "/proc/101/stat" in cmd else cpu)
    data = ProcessCheck().collect(ssh, config)
    passed, reason = ProcessCheck().validate(data, config)
    return {"name": "process", "passed": passed, "reason": reason, "data": data}


def _run(monitor_snaps: list, retry_snaps: list, *, until_pass: bool = False):
    ssh = MagicMock()
    ssh.check_connectivity.return_value = True
    duration = len(monitor_snaps)  # interval 1 → samples_total == 관측 snapshot 수
    profile = {"monitor": {"duration_sec": duration, "interval_sec": 1}, "checks": {}}
    engine = Engine(ssh, profile)
    engine.run_snapshot = MagicMock(side_effect=list(monitor_snaps) + list(retry_snaps))
    with patch("engine.time.sleep"), patch("verify_retry.time.sleep"), \
            patch("verify_retry.MAX_ATTEMPTS", 3):
        results, _collected, _total = run_verify_with_retry(
            engine, ssh, duration, until_pass=until_pass)
    return results, engine.run_snapshot.call_count


def _failed(results: list) -> dict:
    return {r["name"]: r for r in results if not r["passed"]}


# ── 통과 뒤 비-안정화 실패는 retry 통과로 지워지지 않는다 ───────────────

def test_post_pass_hard_item_survives_later_transient_and_passing_retry():
    """통과 → ch0 실제 이탈 → (나중) ch1 일시 NO_BR → retry 통과여도 case 는 fail."""
    results, _calls = _run(
        [_snap(), _snap(ch0="FAIL:148kbps"), _snap(ch1="FAIL:NO_BR")],
        [_snap(), _snap()],
    )
    failed = _failed(results)
    assert set(failed) == {"custom_commands"}
    reason = failed["custom_commands"]["reason"]
    # 이탈 항목을 이름으로 밝히고, 첫 통과 뒤 관측임을 말한다.
    assert "ch0 BITRATE" in reason and "FAIL:148kbps" in reason
    assert "after first all-pass" in reason
    # 안정화 지표 항목(ch1 NO_BR)은 고정 대상이 아니다.
    assert "ch1 BITRATE" not in reason
    assert failed["custom_commands"]["post_pass_fail"] == [
        "ch0 BITRATE: ch0 bitrate out of range (got: FAIL:148kbps)"]


def test_post_pass_hard_and_transient_items_in_same_sample():
    """한 snapshot 에 실제 이탈(ch0)과 일시 NO_BR(ch1)이 함께 → 항목 단위로 ch0 만 고정."""
    results, _calls = _run(
        [_snap(), _snap(ch0="FAIL:148kbps", ch1="FAIL:NO_BR")],
        [_snap(), _snap()],
    )
    failed = _failed(results)
    assert set(failed) == {"custom_commands"}
    reason = failed["custom_commands"]["reason"]
    assert "ch0 BITRATE" in reason and "ch1 BITRATE" not in reason


def test_post_pass_hard_failure_of_other_check_survives_retry():
    """다른 체크(thermal)의 통과 뒤 실패도 custom 의 일시 NO_BR 이 부른 retry 로 사라지지 않는다."""
    results, _calls = _run(
        [_snap(), _snap(temp=90), _snap(ch1="FAIL:NO_BR")],
        [_snap(), _snap()],
    )
    failed = _failed(results)
    assert set(failed) == {"thermal"}
    assert "Temperature 90 > max 85" in failed["thermal"]["reason"]
    assert "after first all-pass" in failed["thermal"]["reason"]


def test_post_pass_command_failure_item_is_not_pinned():
    """통과 뒤 명령 실패(got: None)는 카메라 이탈이 아니라 접속·명령 문제 — 고정하지 않는다."""
    results, _calls = _run(
        [_snap(), _snap(ch0=None, ch1="FAIL:NO_BR")],
        [_snap(), _snap()],
    )
    assert _failed(results) == {}
    assert not any("post_pass_fail" in r for r in results)


def test_post_pass_ssh_error_is_not_pinned():
    """통과 뒤 SSH_ERROR(일시 접속 끊김)도 이탈로 고정하지 않는다 — retry 판단에 맡긴다."""
    ssh_err = {"name": "thermal", "passed": False, "reason": "SSH_ERROR: timed out", "data": {}}
    results, _calls = _run(
        [_snap(), [ssh_err, _custom(ch1="FAIL:NO_BR")]],
        [_snap(), _snap()],
    )
    assert _failed(results) == {}
    assert not any("post_pass_fail" in r for r in results)


# ── 이번 부팅의 완성 파일이 아직 없음(FAIL:NO_FILE)은 '준비 중' ─────────────

def test_no_file_reason_is_stabilization():
    """재부팅 감지가 빨라져 첫 수집이 첫 세그먼트 완성 전에 오면 multi 항목이 NO_FILE 을 낸다."""
    from verify_retry import is_stabilization_reason
    reason = ("ch0 BITRATE (~1024kbps ±20%, file-delta 5s): ch0 실측 bitrate 범위(819~1228kbps) "
              "벗어남 (got: FAIL:NO_FILE)")
    assert is_stabilization_reason(reason)
    # 세션 앵커 부재(#175)는 설정 문제라 여전히 실제 실패다.
    assert not is_stabilization_reason("ch0 srt 0건: x (got: FAIL:NO_SESSION_ANCHOR)")


def test_until_pass_waits_through_no_file_instead_of_stable_fail_exit():
    """NO_FILE 이 3회 이어져도 stable-fail 조기 종료하지 않고 파일이 생겨 통과할 때까지 기다린다."""
    results, calls = _run(
        [_snap(ch0="FAIL:NO_FILE")] * 3 + [_snap()],
        [_snap()],
        until_pass=True,
    )
    assert _failed(results) == {}
    assert calls == 4


# ── CPU 를 읽지 못한 것은 이탈이 아니라 '아직 재지 못함' (#208) ─────────────

@pytest.mark.parametrize("raw", [None, ""])
def test_post_pass_unreadable_cpu_recovers_by_retry(raw):
    """통과 뒤 표본 하나에서 CPU 를 못 읽어도(명령 실패·pid 소멸) retry 에서 읽히면 통과한다."""
    results, calls = _run([[_process()], [_process(raw)], [_process()]], [[_process()]])
    assert _failed(results) == {}
    assert calls == 4  # monitor 3 + retry 1


def test_unreadable_cpu_that_persists_stays_failed():
    """retry 를 다 써도 못 읽으면 실패로 남는다."""
    results, calls = _run([[_process("")]], [[_process("")], [_process("")]])
    assert "BG_Check_for_pim CPU unavailable" in _failed(results)["process"]["reason"]
    assert calls == 3  # monitor 1 + retry 2


def test_post_pass_cpu_over_limit_is_still_pinned():
    """실제로 잰 상한 초과는 이탈이라 다른 항목의 retry 로 지워지지 않는다."""
    results, _calls = _run(
        [[_process(), _custom()], [_process("9.0"), _custom(ch1="FAIL:NO_BR")]],
        [[_process(), _custom()]],
    )
    assert "CPU 9.0% > max 3.0%" in _failed(results)["process"]["reason"]


@pytest.mark.parametrize("monitor_ok_first", [True, False])
@pytest.mark.parametrize("cpu,gst,violation,unread", [
    ("9.0", None, "BG_Check_for_pim CPU 9.0% > max 3.0%", "gstApp"),
    (None, gst_sample(250), "gstApp CPU 250.0% out of range", "BG_Check_for_pim"),
])
def test_measured_violation_is_not_erased_by_unreadable_cpu(
        cpu, gst, violation, unread, monitor_ok_first):
    """한 프로세스를 못 읽어도, 같은 표본에서 실제로 잰 위반은 retry 통과로 지워지지 않는다."""
    bad = _process(cpu, gst)
    before = [[_process()]] if monitor_ok_first else []
    results, _calls = _run(before + [[bad]], [[_process()], [_process()]])
    failed = _failed(results)["process"]
    assert violation in failed["reason"]
    assert unread in failed["data"]["cpu_errors"]  # 못 읽은 사실은 결과 데이터에 남는다


def test_violation_before_first_pass_is_not_erased_by_later_unreadable_cpu():
    """앞 표본에서 잰 위반을 뒤 표본의 못 읽음이 덮지 않는다 — 덮으면 retry 통과로 사라진다."""
    results, calls = _run([[_process("9.0")], [_process("")]], [[_process()], [_process()]])
    assert "CPU 9.0% > max 3.0%" in _failed(results)["process"]["reason"]
    assert calls == 2  # retry 없음


@pytest.mark.parametrize("other", [
    lambda bad: _thermal(90 if bad else None),
    lambda bad: _custom(ch0="FAIL:148kbps" if bad else "OK"),
], ids=["thermal", "custom_commands"])
def test_violation_of_other_check_is_not_erased_by_unreadable_cpu(other):
    """CPU 를 못 읽었다는 이유로 다른 점검의 실제 실패까지 retry 하지 않는다."""
    results, calls = _run([[_process(""), other(True)]], [[_process(), other(False)]] * 2)
    assert set(_failed(results)) == {"process", other(True)["name"]}
    assert calls == 1


def test_unreadable_cpu_with_unfinished_file_still_recovers():
    """함께 난 실패도 준비 중 신호(NO_FILE 등)뿐이면 지금처럼 retry 로 회복된다."""
    results, _calls = _run(
        [[_process(""), _custom(ch0="FAIL:NO_FILE")]], [[_process(), _custom()]])
    assert _failed(results) == {}


# ── 기존 동작 보존 ─────────────────────────────────────────────────

def test_pre_pass_failure_then_pass_still_passes():
    """첫 통과 전(부팅 구간)의 실패는 고정하지 않는다 — 지금처럼 retry 로 회복."""
    results, _calls = _run(
        [_snap(ch0="FAIL:148kbps", ch1="FAIL:NO_BR"), _snap(), _snap()],
        [_snap()],
    )
    assert _failed(results) == {}
    assert not any("post_pass_fail" in r for r in results)


@pytest.mark.parametrize("transient", ["FAIL:NO_BR", "NEED_2_FINALIZES"])
def test_post_pass_stabilization_only_failure_recovers(transient):
    """통과 뒤라도 안정화 지표만 있는 실패(세그먼트 경계 NO_BR 등)는 retry 로 회복."""
    results, calls = _run([_snap(), _snap(ch1=transient), _snap()], [_snap()])
    assert _failed(results) == {}
    assert calls == 4  # monitor 3 + retry 1


def test_until_pass_unchanged_returns_first_all_pass_snapshot():
    """until_pass 는 첫 전-체크 통과 snapshot 에서 끝나므로 '통과 뒤' 관측이 없다."""
    results, calls = _run(
        [_snap(ch0="FAIL:148kbps", ch1="FAIL:NO_BR"), _snap(), _snap(ch0="FAIL:148kbps")],
        [],
        until_pass=True,
    )
    assert calls == 2
    assert _failed(results) == {}
    assert not any("post_pass_fail" in r for r in results)


def test_merge_without_any_all_pass_snapshot_keeps_latest_failure():
    """전-체크 통과 snapshot 이 없으면 merge 는 지금처럼 체크별 가장 늦은 실패를 남긴다."""
    engine = Engine(MagicMock(), {"monitor": {"duration_sec": 0, "interval_sec": 1}})
    merged = engine.merge_snapshots([_snap(ch0="FAIL:148kbps"), _snap(ch1="FAIL:NO_BR")])
    custom = next(r for r in merged if r["name"] == "custom_commands")
    assert custom["passed"] is False
    assert "ch1 BITRATE" in custom["reason"] and "ch0 BITRATE" not in custom["reason"]
    assert "post_pass_fail" not in custom

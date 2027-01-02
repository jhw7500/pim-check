"""Final campaign restoration is part of the Plan verdict and live result.

The real Plan loop and SetupManager teardown run against mocked board I/O.
A post-restore reboot error must survive gate evaluation, reports and JSONL
replay without rewriting already completed case results.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import xml.etree.ElementTree as ET
from unittest.mock import MagicMock

import pytest
import yaml

import engine as engine_mod
import pim_check
import plan as plan_mod
import run_stream
import setup as setup_mod
from setup import EDGECONF_PATH, ORD_VCM_PATH, SetupManager
from viewer_state import ViewerState


BASELINE = "eyJzdGF0ZSI6ImJhc2VsaW5lIn0="


@pytest.fixture
def campaign(tmp_path):
    profiles = tmp_path / "profiles"
    cases = profiles / "cases"
    cases.mkdir(parents=True)
    (profiles / "base.yaml").write_text(yaml.safe_dump({
        "target": {"host": "board.invalid"},
        "monitor": {"duration_sec": 0},
    }))
    (cases / "configured.yaml").write_text(yaml.safe_dump({
        "name": "configured",
        "setup": {"edgeconf_changes": {".VHL_CAM.fps": 30},
                  "reboot_after": True},
    }))
    (cases / "readonly.yaml").write_text("name: readonly\n")
    plan = plan_mod.Plan(
        name="restore-contract", description="restore-contract", version=1,
        cases={"regression": ["configured", "readonly"]},
        execution={**plan_mod.DEFAULT_EXECUTION, "case_retry": 0},
        gate={**plan_mod.DEFAULT_GATE, "threshold_pass_rate": 0.0},
        reports=[
            {"format": "json", "path": "result.json"},
            {"format": "junit", "path": "result.xml"},
        ],
    )
    plan_dir = profiles / "plans"
    plan_dir.mkdir()
    (plan_dir / "smoke.yaml").write_text(yaml.safe_dump({
        name: getattr(plan, name)
        for name in ("name", "description", "version", "cases", "execution", "gate", "reports")
    }))
    sessions = []
    reset_calls = []
    failures = {"stage": "reset", "engine": None, "during_reset": lambda: None}

    def ssh_factory(*args):
        ssh = MagicMock()
        ssh.check_connectivity.return_value = True
        ssh.run.side_effect = lambda command, **kwargs: (
            BASELINE if command.startswith("base64 ") else "OK")
        sessions.append(ssh)
        return ssh

    def setup_factory(ssh):
        mgr = SetupManager(ssh)

        def setup(cfg, **kwargs):
            if failures["stage"] == "uncertain":
                mgr._recovery_outcome_uncertain = True
                raise RuntimeError("camera13 result cannot be verified")
            mgr._config_snapshots[EDGECONF_PATH] = BASELINE
            mgr._changed_conf_paths.add(EDGECONF_PATH)
            return True

        def reset(*args, **kwargs):
            failures["during_reset"]()
            reset_calls.append((args, kwargs))
            if failures["stage"] == "reset":
                raise TimeoutError("restore reboot did not return")
            return "reboot"

        mgr.run_setup = setup
        # Keep real run_teardown and snapshot adoption; only physical writes and
        # reset/readiness are replaced at the board boundary.
        mgr.restore_from_snapshot = lambda path: True
        mgr.reset_and_wait = reset
        if failures["stage"] == "adopt":
            def fail_adopt(snapshots):
                raise RuntimeError("cannot adopt campaign baseline")
            mgr.adopt_snapshots = fail_adopt
        return mgr

    def engine_factory(*args):
        engine = MagicMock()
        if failures["engine"] is not None:
            engine.run_snapshot.side_effect = failures["engine"]
        else:
            engine.run_snapshot.return_value = [{
                "name": "probe", "passed": True, "reason": "OK",
                "data": {}, "duration_ms": 1,
            }]
        return engine

    def execute(**kwargs):
        return plan_mod.execute_plan(
            plan, str(profiles), ssh_factory=ssh_factory,
            setup_factory=setup_factory, engine_factory=engine_factory, **kwargs)

    return {
        "plan": plan, "profiles": profiles, "execute": execute,
        "sessions": sessions, "reset_calls": reset_calls, "failures": failures,
        "ssh_factory": ssh_factory, "setup_factory": setup_factory,
        "engine_factory": engine_factory,
    }


@pytest.fixture
def stop_handlers():
    """pim_check 가 거는 진짜 중지 처리기. 시험이 끝나면 원래 처리기로 되돌린다."""
    old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    pim_check._install_graceful_exit_handlers()
    yield lambda *names: [os.kill(os.getpid(), getattr(signal, n)) for n in names]
    for sig, handler in old.items():
        signal.signal(sig, handler)


def _interrupted(campaign):
    """중지 신호로 끝났는지. 그대로 올리면 pytest 전체가 멈춘다."""
    try:
        campaign["execute"]()
    except KeyboardInterrupt:
        return True
    return False


@pytest.mark.parametrize("sent", [("SIGTERM",), ("SIGINT",), ("SIGINT", "SIGTERM"), ("SIGINT", "SIGINT")],
                         ids="+".join)
@pytest.mark.parametrize("stopped_in", ["restore", "case"])
def test_stop_signal_does_not_cut_the_final_restore(campaign, stop_handlers, sent, stopped_in):
    """원본 설정은 이 프로세스의 메모리에만 있다 — 복원이 끊기면 바뀐 보드가 남는다."""
    campaign["failures"]["stage"] = None
    campaign["failures"]["during_reset"] = lambda: stop_handlers(*sent)
    before = [signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)]
    if stopped_in == "case":
        campaign["failures"]["engine"] = lambda *a, **k: stop_handlers("SIGTERM")
    assert _interrupted(campaign) is (stopped_in == "case")
    assert len(campaign["reset_calls"]) == 1, "복원 재부팅이 끝나지 않았다"
    assert [signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)] == before


def test_final_restore_survives_a_closed_output(campaign, stop_handlers, monkeypatch):
    """`| tee` 로 보던 사람이 Ctrl+C 를 누르면 tee 가 먼저 죽어 안내 문구를 쓸 수 없다."""
    def closed(*_a):
        raise BrokenPipeError

    campaign["failures"]["stage"] = None
    campaign["failures"]["during_reset"] = lambda: stop_handlers("SIGINT")
    monkeypatch.setattr(plan_mod.os, "write", closed)
    assert not _interrupted(campaign)
    assert len(campaign["reset_calls"]) == 1


@pytest.mark.parametrize("stage", ["adopt", "reset"])
def test_final_restore_failure_overrides_a_permissive_gate(campaign, stage):
    campaign["failures"]["stage"] = stage
    executions = campaign["execute"]()

    assert [(e.case_name, e.passed) for e in executions[:2]] == [
        ("configured", True), ("readonly", True)]
    assert plan_mod.evaluate_gate(campaign["plan"], executions).verdict == "FAIL"
    cleanup = executions[-1]
    assert cleanup.section == "cleanup"
    assert not cleanup.passed
    assert cleanup.error.startswith("FAULT_RECOVERY_UNVERIFIED")
    assert campaign["sessions"][-1].close.called


def test_successful_restore_does_not_add_a_failure_result(campaign):
    campaign["failures"]["stage"] = None
    executions = campaign["execute"]()

    assert len(executions) == 2
    assert all(e.passed for e in executions)
    assert plan_mod.evaluate_gate(campaign["plan"], executions).verdict == "PASS"
    assert len(campaign["reset_calls"]) == 1


def test_collection_error_and_restore_error_are_both_retained(campaign):
    campaign["failures"]["engine"] = RuntimeError("collection failed")
    executions = campaign["execute"]()

    assert all("RUN_EXCEPTION" in e.error for e in executions[:2])
    assert "restore reboot did not return" in executions[-1].error
    assert executions[-1].section == "cleanup"
    assert plan_mod.evaluate_gate(campaign["plan"], executions).verdict == "FAIL"


def test_keyboard_interrupt_is_not_replaced_by_cleanup_failure(campaign, capsys):
    campaign["failures"]["engine"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        campaign["execute"]()

    assert "FAULT_RECOVERY_UNVERIFIED" in capsys.readouterr().out
    assert campaign["sessions"][-1].close.called


def test_restore_failure_is_visible_in_json_and_junit(campaign, tmp_path):
    executions = campaign["execute"]()
    gate = plan_mod.evaluate_gate(campaign["plan"], executions)
    plan_mod.render_reports(campaign["plan"], executions, gate,
                            host="board.invalid", base_path=str(tmp_path))

    report = json.loads((tmp_path / "result.json").read_text())
    assert report["gate"]["verdict"] == "FAIL"
    assert report["executions"][-1]["section"] == "cleanup"
    assert report["executions"][-1]["error"].startswith("FAULT_RECOVERY_UNVERIFIED")
    suite = ET.parse(tmp_path / "result.xml").getroot()
    assert suite.attrib["failures"] == "1"
    assert "restore reboot did not return" in suite.findall("testcase")[-1].find("failure").attrib["message"]


def test_failed_progress_sink_cannot_hide_the_cleanup_result(campaign):
    def broken_progress(*args):
        raise OSError("event disk full")

    executions = campaign["execute"](progress=broken_progress)
    assert plan_mod.evaluate_gate(campaign["plan"], executions).verdict == "FAIL"
    assert executions[-1].section == "cleanup"


def _cli(campaign, tmp_path, monkeypatch, *, render=lambda *args, **kwargs: []):
    """Run the real plan CLI against the mocked board and return its exit code."""
    monkeypatch.setattr(run_stream, "default_events_dir", lambda: str(tmp_path / "events"))
    monkeypatch.setattr(pim_check, "PROFILES_DIR", str(campaign["profiles"]))
    monkeypatch.setattr(plan_mod, "render_reports", render)
    monkeypatch.setattr(pim_check, "SshClient", campaign["ssh_factory"])
    monkeypatch.setattr(setup_mod, "SetupManager", campaign["setup_factory"])
    monkeypatch.setattr(engine_mod, "Engine", campaign["engine_factory"])
    return pim_check._run_plan(argparse.Namespace(
        plan="smoke", host="board.invalid", user=None, password=None,
        duration=None, quiet=True, until_pass=False))


def _broken_report(*args, **kwargs):
    raise OSError("disk full")


@pytest.mark.parametrize("stage", ["adopt", "reset", "uncertain"])
def test_cli_exit_separates_unverified_recovery_from_an_ordinary_fail(
        campaign, tmp_path, monkeypatch, stage):
    campaign["failures"]["stage"] = stage

    assert _cli(campaign, tmp_path, monkeypatch) == pim_check.EXIT_RECOVERY_UNVERIFIED


def test_cli_exit_stays_1_when_only_the_checks_failed(campaign, tmp_path, monkeypatch):
    campaign["failures"].update(stage=None, engine=RuntimeError("collection failed"))
    plan_file = campaign["profiles"] / "plans" / "smoke.yaml"
    data = yaml.safe_load(plan_file.read_text())
    data["gate"]["threshold_pass_rate"] = 1.0
    plan_file.write_text(yaml.safe_dump(data))

    assert _cli(campaign, tmp_path, monkeypatch) == 1


def test_cli_exit_stays_0_when_recovery_was_verified(campaign, tmp_path, monkeypatch):
    campaign["failures"]["stage"] = None

    assert _cli(campaign, tmp_path, monkeypatch) == 0


def test_report_error_does_not_hide_unverified_recovery(campaign, tmp_path, monkeypatch, capsys):
    assert _cli(campaign, tmp_path, monkeypatch,
                render=_broken_report) == pim_check.EXIT_RECOVERY_UNVERIFIED
    assert "disk full" in capsys.readouterr().out


def test_report_error_is_still_raised_after_verified_recovery(campaign, tmp_path, monkeypatch):
    campaign["failures"]["stage"] = None

    with pytest.raises(OSError, match="disk full"):
        _cli(campaign, tmp_path, monkeypatch, render=_broken_report)


def _break_next_profile_while_running(campaign):
    """The first case passes, but the next case's profile is unreadable when its turn comes."""
    make_engine = campaign["engine_factory"]

    def engine_factory(*args):
        (campaign["profiles"] / "cases" / "readonly.yaml").write_text("name: [unclosed\n")
        return make_engine(*args)

    campaign["engine_factory"] = engine_factory


@pytest.mark.parametrize("stage", ["adopt", "reset"])
def test_cli_exit_reports_unverified_recovery_when_the_plan_crashes(
        campaign, tmp_path, monkeypatch, capsys, stage):
    campaign["failures"]["stage"] = stage
    _break_next_profile_while_running(campaign)

    assert _cli(campaign, tmp_path, monkeypatch) == pim_check.EXIT_RECOVERY_UNVERIFIED
    captured = capsys.readouterr()
    assert "FAULT_RECOVERY_UNVERIFIED: campaign restore" in captured.out
    assert "ParserError" in captured.err
    assert campaign["sessions"][-1].close.called


def test_plan_crash_is_still_raised_after_verified_recovery(campaign, tmp_path, monkeypatch):
    campaign["failures"]["stage"] = None
    _break_next_profile_while_running(campaign)

    with pytest.raises(yaml.YAMLError):
        _cli(campaign, tmp_path, monkeypatch)
    assert len(campaign["reset_calls"]) == 1


def test_cli_exit_and_replayed_viewer_include_final_restore_failure(campaign, tmp_path, monkeypatch):
    events = tmp_path / "events"

    assert _cli(campaign, tmp_path, monkeypatch) == pim_check.EXIT_RECOVERY_UNVERIFIED
    lines = (events / "current.jsonl").read_text().splitlines()
    records = [json.loads(line) for line in lines]
    ends = [record for record in records if record["event_type"] == "case_end"]
    assert [record["result"] for record in ends] == ["pass", "pass", "fail"]
    assert records[-1]["event_type"] == "run_end"
    assert records[-1]["fail_count"] == 1
    state = ViewerState.from_lines(lines)
    assert state.progress == (3, 3)
    assert state.pass_count == 2 and state.fail_count == 1
    assert state.case_status["configured"] == "pass"
    assert state.case_status["readonly"] == "pass"
    assert state.case_status["campaign_restore"] == "fail"


@pytest.mark.parametrize("include_start", [False, True])
def test_viewer_accounts_for_cleanup_that_was_not_a_requested_case(include_start):
    records = [
        {"event_type": "run_start", "cases": ["probe", "skipped"], "total_cases": 2},
        {"event_type": "case_end", "case_name": "probe", "result": "fail",
         "completed_cases": 1, "pass_count": 0, "fail_count": 1},
    ]
    if include_start:
        records.append({"event_type": "case_start", "case_name": "campaign_restore"})
    records.append({
        "event_type": "case_end", "case_name": "campaign_restore", "result": "fail",
        "completed_cases": 2, "pass_count": 0, "fail_count": 2,
        "reason": "FAULT_RECOVERY_UNVERIFIED: restore",
    })
    state = ViewerState.from_lines(json.dumps(record) for record in records)

    assert state.progress == (2, 3)
    assert state.case_status["skipped"] == "pending"
    assert state.case_status["campaign_restore"] == "fail"


def test_unknown_camera_recovery_overrides_a_permissive_gate(campaign):
    campaign["failures"]["stage"] = "uncertain"
    executions = campaign["execute"]()

    assert [e.case_name for e in executions] == ["configured"]
    assert not executions[0].passed
    assert "camera13 result cannot be verified" in executions[0].error
    assert plan_mod.evaluate_gate(campaign["plan"], executions).verdict == "FAIL"
    assert campaign["reset_calls"] == []


def _run_on_fake_board(tmp_path, *, ord_differs, fault):
    """Run a config-changing case, then optionally a fault case, on fake files.

    run_setup, run_teardown and the plan loop are real. Only the file access of
    SetupManager is replaced, so the final file contents show what was restored.
    ORD/VCM has no board backup unless a case wrote it.
    """
    original = {EDGECONF_PATH: BASELINE, ORD_VCM_PATH: BASELINE}
    board = dict(original)
    resets = []
    (tmp_path / "cases").mkdir()
    (tmp_path / "base.yaml").write_text(
        "target:\n  host: board.invalid\nmonitor:\n  duration_sec: 0\n")
    (tmp_path / "cases" / "configured.yaml").write_text(yaml.safe_dump({
        "name": "configured",
        "setup": {"edgeconf_changes": {".a": 1}, "ord_vcm_changes": {".b": 1},
                  "reboot_after": True},
    }))
    (tmp_path / "cases" / "fault.yaml").write_text(yaml.safe_dump({
        "name": "fault",
        "setup": {"inject_command": "inject", "single_injection": True},
        "teardown": {"recovery_command": "recover",
                     "recovery_verify_command": "check"},
    }))
    sent = []

    def ssh_factory(*args):
        ssh = MagicMock()
        ssh.check_connectivity.return_value = True

        def run(command, **kwargs):
            sent.append(command)
            path = EDGECONF_PATH if EDGECONF_PATH in command else ORD_VCM_PATH
            if command.startswith("base64 "):       # read-back after the restore reboot
                return board[path]
            if command.startswith("jq -c "):        # read-back after the setup reboot
                matches = board[path] == "case" or (path == ORD_VCM_PATH and not ord_differs)
                return '["1"]' if matches else '["null"]'
            return {"check": "FAIL"}.get(command, "")

        ssh.run.side_effect = run
        return ssh

    def setup_factory(ssh):
        mgr = SetupManager(ssh)
        mgr._local0_log = MagicMock()
        mgr.check_current = lambda changes, path=EDGECONF_PATH: (
            path == ORD_VCM_PATH and not ord_differs)
        mgr.backup = lambda path=EDGECONF_PATH: True

        def snapshot(path):
            mgr._config_snapshots[path] = board[path]
            return True

        def restore_snapshot(path):
            if path not in mgr._config_snapshots:
                return False
            board[path] = mgr._config_snapshots[path]
            return True

        mgr.snapshot_config = snapshot
        mgr.restore_from_snapshot = restore_snapshot
        mgr.apply_changes = lambda changes, path=EDGECONF_PATH: board.update({path: "case"})
        mgr.reset_and_wait = lambda *args, **kwargs: resets.append(dict(board))
        return mgr

    def engine_factory(ssh, profile):
        engine = MagicMock()
        engine.run_snapshot.return_value = [{
            "name": "probe", "passed": True, "reason": "OK",
            "data": {}, "duration_ms": 1,
        }]
        if fault == "interrupt" and profile["name"] == "fault":
            engine.run_snapshot.side_effect = KeyboardInterrupt
        return engine

    plan = plan_mod.Plan(
        name="restore", description="restore", version=1,
        cases={"regression": ["configured"] + (["fault"] if fault else [])},
        execution={**plan_mod.DEFAULT_EXECUTION, "case_retry": 0,
                   "wait_between_cases": 0},
        gate={**plan_mod.DEFAULT_GATE, "threshold_pass_rate": 0.0}, reports=[],
    )
    executions = None
    try:
        executions = plan_mod.execute_plan(
            plan, str(tmp_path), ssh_factory=ssh_factory,
            setup_factory=setup_factory, engine_factory=engine_factory)
    except KeyboardInterrupt:
        assert fault == "interrupt"
    return {"plan": plan, "executions": executions, "board": board,
            "original": original, "resets": resets, "sent": sent}


@pytest.mark.parametrize("fault", ["postcondition", "interrupt"])
def test_failed_fault_cleanup_still_restores_every_changed_file(tmp_path, fault):
    run = _run_on_fake_board(tmp_path, ord_differs=True, fault=fault)

    assert run["resets"][0] == {EDGECONF_PATH: "case", ORD_VCM_PATH: "case"}
    assert run["board"] == run["original"]
    assert run["resets"][1:] == [run["original"]], "restored files need one reboot"
    # A cleanup that already failed is reported, not submitted a second time.
    assert run["sent"].count("recover") == 1
    if fault == "postcondition":
        assert [e.case_name for e in run["executions"]] == ["configured", "fault"]
        assert run["executions"][-1].error.startswith("FAULT_RECOVERY_UNVERIFIED")
        assert plan_mod.evaluate_gate(run["plan"], run["executions"]).verdict == "FAIL"


def test_unchanged_file_without_backup_does_not_block_campaign_restore(tmp_path):
    run = _run_on_fake_board(tmp_path, ord_differs=False, fault=None)

    assert run["board"] == run["original"]
    assert run["resets"][1:] == [run["original"]]
    assert [(e.case_name, e.passed) for e in run["executions"]] == [("configured", True)]

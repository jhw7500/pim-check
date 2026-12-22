"""설정이 재부팅 뒤에도 남아 있는지 확인하지 못하면 통과시키지 않는다 (pim-check#208).

보드의 `config_guard.sh`는 부팅할 때 설정 파일이 깨져 있으면 `.bak`으로 되돌린다. 그러면
케이스 설정이 사라진 보드를 검사하거나, 복원한 원본이 케이스 설정으로 바뀐 채 끝난다.
여기서는 설정 파일을 임시 폴더에 두고 SetupManager가 보내는 셸 명령을 실제로 실행한다.
체크는 항상 통과하는 가짜라서, 실패 판정은 설정 확인에서만 나온다.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from unittest.mock import MagicMock

import pytest
import yaml

import plan as plan_mod
from setup import BACKUP_DIR, EDGECONF_PATH, ORD_VCM_PATH, SetupManager

pytestmark = pytest.mark.skipif(
    not (shutil.which("jq") and shutil.which("bash")), reason="local jq/bash unavailable")

ORIGINAL = {
    EDGECONF_PATH: {"VHL_CAM": {"fps": 15, "bps": [8192, 4096]}, "NETWORK": {"name": "original"}},
    ORD_VCM_PATH: {"ORD": {"port_num": 10000}, "VCM": {}},
}
CHANGES = {
    EDGECONF_PATH: ("edgeconf_changes", {".VHL_CAM.fps": 30, ".VHL_CAM.bps": [4096, 4096]}),
    ORD_VCM_PATH: ("ord_vcm_changes", {".ORD.port_num": 10007}),
}
BOTH = [EDGECONF_PATH, ORD_VCM_PATH]


class Board:
    """설정 파일 두 개와 `.bak`만 있는 보드. lose_at 번째 재부팅에서 path가 `.bak`으로 돌아간다.

    reformats이면 보드의 `init.py power_on`처럼 부팅할 때 값은 그대로 두고 서식만 다시 쓴다.
    """

    def __init__(self, root, *, lose_at=0, path=EDGECONF_PATH, backup_fails=False, reformats=False):
        self.root = root
        self.reformats = reformats
        self.lose_at, self.path, self.backup_fails = lose_at, path, backup_fails
        self.resets = 0
        self.unreadable = False
        self.file(BACKUP_DIR).mkdir(parents=True)
        for conf_path, document in ORIGINAL.items():
            self.file(conf_path).write_text(json.dumps(document, indent=3))
        self.original = self.contents()

    def file(self, board_path):
        return self.root / board_path.lstrip("/")

    def contents(self):
        return {path: self.file(path).read_bytes() for path in BOTH}

    def ssh(self):
        ssh = MagicMock()
        ssh.check_connectivity.return_value = True
        ssh.run.side_effect = self.run
        return ssh

    def run(self, command, **_kwargs):
        if command.startswith("logger ") or (self.unreadable and self.resets):
            return None
        if self.backup_fails and command.startswith("mkdir -p"):
            return None
        local = command.replace("/root/", f"{self.root}/root/").replace("/tmp/_conf", f"{self.root}/_conf")
        done = subprocess.run(["bash", "-c", local], capture_output=True, text=True, timeout=20)
        return done.stdout.strip() if done.returncode == 0 else None

    def reset(self, *_args, **_kwargs):
        self.resets += 1
        for path in BOTH:
            backup = self.file(f"{BACKUP_DIR}/{path.rsplit('/', 1)[1]}.bak")
            if self.resets == self.lose_at and path == self.path:
                shutil.copy(backup, self.file(path))
            shutil.copy(self.file(path), backup)
            if self.reformats:
                self.file(path).write_text(json.dumps(json.loads(self.file(path).read_text()), indent=3) + "\n")

    def manager(self, ssh=None):
        mgr = SetupManager(ssh or self.ssh())
        mgr.reset_and_wait = self.reset
        return mgr


def _setup(*paths, **extra):
    return {**{key: values for key, values in (CHANGES[path] for path in paths)},
            "reboot_after": True, **extra}


def _run_plan(tmp_path, board, *, case_retry=0):
    profiles = tmp_path / "profiles"
    (profiles / "cases").mkdir(parents=True)
    (profiles / "base.yaml").write_text(yaml.safe_dump(
        {"target": {"host": "board.invalid"}, "monitor": {"duration_sec": 0}}))
    (profiles / "cases" / "configured.yaml").write_text(yaml.safe_dump(
        {"name": "configured", "setup": _setup(*BOTH)}))
    checked = []

    def engine_factory(_ssh, _profile):
        engine = MagicMock()

        def snapshot():
            checked.append(board.contents())
            return [{"name": "probe", "passed": True, "reason": "OK", "data": {}, "duration_ms": 1}]

        engine.run_snapshot.side_effect = snapshot
        return engine

    plan = plan_mod.Plan(
        name="persistence", description="", version=1, cases={"regression": ["configured"]},
        execution={**plan_mod.DEFAULT_EXECUTION, "case_retry": case_retry,
                   "retry_wait_sec": 0, "wait_between_cases": 0},
        gate=dict(plan_mod.DEFAULT_GATE), reports=[])
    executions = plan_mod.execute_plan(
        plan, str(profiles), ssh_factory=lambda *_args: board.ssh(),
        setup_factory=board.manager, engine_factory=engine_factory)
    return executions, plan_mod.evaluate_gate(plan, executions).verdict, checked


def test_settings_that_survive_every_reboot_pass(tmp_path):
    board = Board(tmp_path)
    executions, verdict, checked = _run_plan(tmp_path, board)

    assert [(e.case_name, e.passed, e.error) for e in executions] == [("configured", True, None)]
    assert verdict == "PASS"
    edge = json.loads(checked[0][EDGECONF_PATH])
    assert (edge["VHL_CAM"]["fps"], edge["VHL_CAM"]["bps"]) == (30, [4096, 4096])
    assert json.loads(checked[0][ORD_VCM_PATH])["ORD"]["port_num"] == 10007
    assert board.contents() == board.original
    assert board.resets == 2


def test_board_that_only_reformats_the_files_at_boot_passes(tmp_path):
    board = Board(tmp_path, reformats=True)
    executions, verdict, _checked = _run_plan(tmp_path, board)

    assert [(e.case_name, e.passed, e.error) for e in executions] == [("configured", True, None)]
    assert verdict == "PASS"
    assert board.contents() != board.original, "the board must have rewritten the bytes"
    assert {path: json.loads(raw) for path, raw in board.contents().items()} == ORIGINAL


def test_backup_failure_fails_the_case_without_changing_the_board(tmp_path):
    board = Board(tmp_path, backup_fails=True)
    executions, verdict, checked = _run_plan(tmp_path, board)

    assert executions[0].passed is False
    assert "edgeconf backup failed" in executions[0].error
    assert verdict == "FAIL"
    assert checked == [], "checks must not run on the previous settings"
    assert board.contents() == board.original


@pytest.mark.parametrize("path,key", [(EDGECONF_PATH, ".VHL_CAM.bps"),
                                      (ORD_VCM_PATH, ".ORD.port_num")])
def test_settings_lost_while_rebooting_fail_the_case(tmp_path, path, key):
    board = Board(tmp_path, lose_at=1, path=path)
    executions, verdict, checked = _run_plan(tmp_path, board)

    assert executions[0].passed is False
    assert path in executions[0].error and key in executions[0].error
    assert verdict == "FAIL"
    assert checked == []
    assert board.contents() == board.original, "the other file is still restored"


def test_a_retry_applies_the_lost_settings_again(tmp_path):
    board = Board(tmp_path, lose_at=1)
    executions, _verdict, checked = _run_plan(tmp_path, board, case_retry=1)

    assert [(e.passed, e.retries_used) for e in executions] == [(True, 1)]
    assert [json.loads(seen[EDGECONF_PATH])["VHL_CAM"]["fps"] for seen in checked] == [30]
    assert board.contents() == board.original


@pytest.mark.parametrize("path", BOTH)
def test_original_lost_after_the_final_restore_is_reported(tmp_path, path):
    board = Board(tmp_path, lose_at=2, path=path)
    executions, verdict, _checked = _run_plan(tmp_path, board)

    assert executions[0].passed is True
    cleanup = executions[-1]
    assert (cleanup.section, cleanup.passed) == ("cleanup", False)
    assert cleanup.error.startswith("FAULT_RECOVERY_UNVERIFIED") and path in cleanup.error
    assert verdict == "FAIL"


@pytest.mark.parametrize("reset_mode", ["reboot", "camera_hard"])
def test_settings_that_cannot_be_read_after_the_reset_fail_setup(tmp_path, reset_mode):
    board = Board(tmp_path)
    board.unreadable = True
    with pytest.raises(RuntimeError, match="read-back unavailable"):
        board.manager().run_setup(_setup(EDGECONF_PATH, reset_mode=reset_mode))


@pytest.mark.parametrize("reset_mode", ["reboot", "camera_hard"])
def test_original_that_cannot_be_read_after_the_restore_fails_teardown(tmp_path, reset_mode):
    board = Board(tmp_path)
    mgr = board.manager()
    assert mgr.run_setup(_setup(EDGECONF_PATH)) is True
    mgr.reset_and_wait = lambda *_args, **_kwargs: setattr(board, "unreadable", True)
    with pytest.raises(RuntimeError, match="restore verify FAILED"):
        mgr.run_teardown(_setup(EDGECONF_PATH, reset_mode=reset_mode))


def test_restore_from_the_board_backup_is_checked_after_the_reboot_too(tmp_path):
    """호스트 원본이 없어 `.bak`으로 복원했어도, 재부팅 뒤 그 내용이 남아 있는지 본다."""
    board = Board(tmp_path)
    mgr = board.manager()
    mgr.snapshot_config = lambda _path: False
    assert mgr.run_setup(_setup(EDGECONF_PATH)) is True
    mgr.reset_and_wait = lambda *_args, **_kwargs: board.file(EDGECONF_PATH).write_text("{}")
    with pytest.raises(RuntimeError, match="restore verify FAILED"):
        mgr.run_teardown(_setup(EDGECONF_PATH))


def test_lost_original_does_not_hide_a_failed_fault_recovery(tmp_path):
    board = Board(tmp_path, lose_at=2)
    mgr = board.manager()
    assert mgr.run_setup(_setup(EDGECONF_PATH)) is True
    with pytest.raises(RuntimeError) as caught:
        mgr.run_teardown(_setup(EDGECONF_PATH), {
            "recovery_command": "true", "recovery_verify_command": "echo NO"})
    assert "fault recovery postcondition failed" in str(caught.value)
    assert "restore verify FAILED" in str(caught.value)

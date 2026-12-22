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
from setup import BACKUP_DIR, EDGECONF_PATH, ORD_VCM_PATH, SETUP_SSH_RETRIES, SetupManager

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
SNAPSHOT_ATTEMPTS = 1 + SETUP_SSH_RETRIES


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch):
    monkeypatch.setattr("setup.SETUP_SSH_RETRY_WAIT", 0)


class Board:
    """설정 파일 두 개와 `.bak`만 있는 보드. lose_at 번째 재부팅에서 path가 `.bak`으로 돌아간다.

    reformats이면 보드의 `init.py power_on`처럼 부팅할 때 값은 그대로 두고 서식만 다시 쓴다.
    unsaved는 path의 원본을 호스트에 저장하려는 읽기 중 실패할 순번(0부터)이다.
    unconfirmed는 설정을 쓴 직후의 확인을 한 번 놓칠 파일이고, no_boot는 새 부팅을 확인하지 못할 횟수다.
    """

    def __init__(self, root, *, lose_at=0, path=EDGECONF_PATH, backup_fails=False, reformats=False,
                 unsaved=(), unconfirmed=None, no_boot=0):
        self.root = root
        self.unsaved, self.saves, self.saving = unsaved, 0, False
        self.reformats = reformats
        self.lose_at, self.path, self.backup_fails = lose_at, path, backup_fails
        self.resets = 0
        self.restored = []
        self.resets_when_checked = []
        self.unconfirmed, self.no_boot = unconfirmed, no_boot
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
        if "base64 -d" in command:
            self.restored += [path for path in BOTH if path in command]
        if self.unconfirmed and "tojson" in command and self.unconfirmed in command:
            self.unconfirmed = None
            return None
        if self.saving:
            self.saves += 1
            if self.saves - 1 in self.unsaved:
                return ""
        local = command.replace("/root/", f"{self.root}/root/").replace("/tmp/_conf", f"{self.root}/_conf")
        done = subprocess.run(["bash", "-c", local], capture_output=True, text=True, timeout=20)
        return done.stdout.strip() if done.returncode == 0 else None

    def reset(self, *_args, **_kwargs):
        if self.no_boot:
            self.no_boot -= 1
            raise TimeoutError("no new boot")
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
        save = mgr.snapshot_config

        def snapshot_config(path):
            self.saving = path == self.path
            try:
                return save(path)
            finally:
                self.saving = False

        mgr.snapshot_config = snapshot_config
        return mgr


def _setup(*paths, **extra):
    return {**{key: values for key, values in (CHANGES[path] for path in paths)},
            "reboot_after": True, **extra}


def _run_plan(tmp_path, board, *, case_retry=0, cases=("configured",)):
    profiles = tmp_path / "profiles"
    (profiles / "cases").mkdir(parents=True)
    (profiles / "base.yaml").write_text(yaml.safe_dump(
        {"target": {"host": "board.invalid"}, "monitor": {"duration_sec": 0}}))
    (profiles / "cases" / "configured.yaml").write_text(yaml.safe_dump(
        {"name": "configured", "setup": _setup(*BOTH)}))
    for name in ("edge_only", "edge_same"):
        (profiles / "cases" / f"{name}.yaml").write_text(yaml.safe_dump(
            {"name": name, "setup": {"edgeconf_changes": {".VHL_CAM.fps": 20}, "reboot_after": True}}))
    checked = []

    def engine_factory(_ssh, _profile):
        engine = MagicMock()

        def snapshot():
            checked.append(board.contents())
            board.resets_when_checked.append(board.resets)
            return [{"name": "probe", "passed": True, "reason": "OK", "data": {}, "duration_ms": 1}]

        engine.run_snapshot.side_effect = snapshot
        return engine

    plan = plan_mod.Plan(
        name="persistence", description="", version=1, cases={"regression": list(cases)},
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


@pytest.mark.parametrize("case_name,path", [
    ("edge_only", EDGECONF_PATH), ("configured", EDGECONF_PATH), ("configured", ORD_VCM_PATH)])
def test_original_that_cannot_be_saved_fails_the_case_without_changing_the_board(
        tmp_path, case_name, path):
    board = Board(tmp_path, path=path, unsaved=range(SNAPSHOT_ATTEMPTS))
    executions, verdict, checked = _run_plan(tmp_path, board, cases=[case_name])

    assert [(e.case_name, e.passed) for e in executions] == [(case_name, False)]
    assert f"snapshot failed [{path}]" in executions[0].error
    assert verdict == "FAIL"
    assert board.saves == SNAPSHOT_ATTEMPTS
    assert (checked, board.resets) == ([], 0)
    assert board.contents() == board.original


@pytest.mark.parametrize("path", BOTH)
def test_original_saved_on_a_later_attempt_is_restored(tmp_path, path):
    board = Board(tmp_path, path=path, unsaved=range(SNAPSHOT_ATTEMPTS - 1))
    executions, verdict, checked = _run_plan(tmp_path, board)

    assert [(e.case_name, e.passed, e.error) for e in executions] == [("configured", True, None)]
    assert (verdict, len(checked)) == ("PASS", 1)
    assert board.contents() == board.original


@pytest.mark.parametrize("path", BOTH)
def test_a_file_that_already_matches_is_not_saved(tmp_path, path):
    """바꾸지 않을 파일은 되돌릴 일이 없으므로, 저장할 수 없어도 케이스를 막지 않는다."""
    board = Board(tmp_path, path=path, unsaved=range(SNAPSHOT_ATTEMPTS))
    board.manager().apply_changes(CHANGES[path][1], path)
    board.original = board.contents()
    executions, verdict, checked = _run_plan(tmp_path, board)

    assert [(e.case_name, e.passed, e.error) for e in executions] == [("configured", True, None)]
    assert (verdict, len(checked), board.saves) == ("PASS", 1, 0)
    assert board.contents() == board.original


@pytest.mark.parametrize("first_failure,passed", [(0, [False, True]), (1, [True, False])])
def test_a_case_whose_original_was_not_saved_does_not_move_the_restore_point(
        tmp_path, first_failure, passed):
    """어느 케이스에서 저장에 실패해도, 끝에는 plan 시작 전 설정으로 돌아간다."""
    board = Board(tmp_path, unsaved=range(first_failure, first_failure + SNAPSHOT_ATTEMPTS))
    executions, verdict, checked = _run_plan(tmp_path, board, cases=["configured", "edge_only"])

    assert [(e.case_name, e.passed) for e in executions] == list(zip(["configured", "edge_only"], passed))
    assert (verdict, len(checked)) == ("FAIL", 1)
    assert board.contents() == board.original


def _interrupt(*_args, **_kwargs):
    raise KeyboardInterrupt


def test_interrupt_while_saving_the_originals_leaves_the_board_alone(tmp_path, monkeypatch):
    board = Board(tmp_path, path=ORD_VCM_PATH, unsaved=[0])
    monkeypatch.setattr("setup.time.sleep", _interrupt)
    with pytest.raises(KeyboardInterrupt):
        _run_plan(tmp_path, board)

    assert (board.resets, board.restored) == (0, [])
    assert board.contents() == board.original


def test_interrupt_while_collecting_the_originals_still_restores(tmp_path, monkeypatch):
    board, collect, calls = Board(tmp_path), SetupManager.changed_snapshots, []

    def changed_snapshots(mgr):
        calls.append(mgr)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return collect(mgr)

    monkeypatch.setattr(SetupManager, "changed_snapshots", changed_snapshots)
    with pytest.raises(KeyboardInterrupt):
        _run_plan(tmp_path, board)

    assert board.resets == 2
    assert board.contents() == board.original


def test_interrupt_after_one_write_restores_only_that_file(tmp_path, monkeypatch):
    board = Board(tmp_path)
    monkeypatch.setattr(SetupManager, "_verify_changes", _interrupt)
    with pytest.raises(KeyboardInterrupt):
        _run_plan(tmp_path, board)

    assert (board.resets, board.restored) == (1, [EDGECONF_PATH])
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


@pytest.mark.parametrize("fault", [
    {"unconfirmed": EDGECONF_PATH}, {"unconfirmed": ORD_VCM_PATH}, {"no_boot": 1}])
def test_a_retry_resets_the_board_even_if_the_files_already_match(tmp_path, fault):
    """파일에는 케이스 설정이 있어도 재부팅 전이면, 보드는 아직 이전 설정으로 동작한다."""
    board = Board(tmp_path, **fault)
    executions, _verdict, _checked = _run_plan(tmp_path, board, case_retry=1)

    assert [(e.passed, e.retries_used) for e in executions] == [(True, 1)]
    assert board.resets_when_checked == [1]
    assert board.contents() == board.original


@pytest.mark.parametrize("path", BOTH)
def test_an_unconfirmed_write_is_applied_by_the_next_setup(tmp_path, path):
    board = Board(tmp_path, unconfirmed=path)
    mgr = board.manager()
    with pytest.raises(RuntimeError):
        mgr.run_setup(_setup(path))
    assert board.resets == 0

    assert mgr.run_setup(_setup(path)) is True
    assert board.resets == 1


def test_the_next_case_resets_the_board_if_the_previous_one_could_not(tmp_path):
    board = Board(tmp_path, unconfirmed=EDGECONF_PATH)
    executions, _verdict, _checked = _run_plan(tmp_path, board, cases=["edge_only", "edge_same"])

    assert [(e.case_name, e.passed) for e in executions] == [("edge_only", False), ("edge_same", True)]
    assert board.resets_when_checked == [1]


def test_a_case_that_already_matches_after_a_reset_is_not_reset_again(tmp_path):
    board = Board(tmp_path)
    executions, _verdict, _checked = _run_plan(tmp_path, board, cases=["edge_only", "edge_same"])

    assert [e.passed for e in executions] == [True, True]
    assert board.resets_when_checked == [1, 1]


def test_an_unapplied_ord_vcm_file_needs_a_full_reboot(tmp_path):
    """camera_hard는 ord_vcm을 다시 읽지 않으므로, 이번에 쓰지 않았어도 알려야 한다."""
    board = Board(tmp_path)
    mgr = board.manager()
    mgr._written_since_reset.add(ORD_VCM_PATH)
    mgr.reset_and_wait = MagicMock()
    mgr.run_setup(_setup(EDGECONF_PATH, reset_mode="camera_hard"))

    assert mgr.reset_and_wait.call_args.kwargs["ord_changed"] is True
    assert mgr._written_since_reset == set()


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
    assert mgr.run_setup(_setup(EDGECONF_PATH)) is True
    mgr._config_snapshots.clear()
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

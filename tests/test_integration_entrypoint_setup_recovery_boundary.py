"""CLI·병렬 실행의 setup 예외도 변경 시도 경계와 복구 미확인을 유지한다.

외부 보드 조작은 금지한다. run_setup/run_teardown만 실제 SetupManager 코드로
실행하고 SSH, 복원 대상, 재부팅은 mock으로 대체한다.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from setup import EDGECONF_PATH, ORD_VCM_PATH, SetupManager


def _ssh():
    ssh = MagicMock()
    ssh.check_connectivity.return_value = True
    ssh.preflight_check.return_value = []
    return ssh


def _run(entrypoint, profile, ssh, manager):
    with patch(f"{entrypoint}.load_profile", return_value=profile), \
         patch(f"{entrypoint}.SshClient", return_value=ssh), \
         patch(f"{entrypoint}.SetupManager", return_value=manager):
        if entrypoint == "pim_check":
            import pim_check
            outcome = pim_check.run_case("case", "mock-board", "root", "root", 0, quiet=True)
        else:
            from parallel import run_on_target
            outcome = run_on_target("mock-board", "root", "root", "case", 0)
    return outcome


@pytest.mark.parametrize("entrypoint", ["pim_check", "parallel"])
def test_already_matching_hard_reset_rejection_does_not_recover(entrypoint):
    ssh = _ssh()
    mgr = SetupManager(ssh)
    mgr.check_current = MagicMock(return_value=True)
    mgr._local0_log = MagicMock()
    mgr.run_teardown = MagicMock(wraps=mgr.run_teardown)
    mgr.reset_and_wait = MagicMock()
    profile = {"target": {}, "monitor": {"duration_sec": 0}, "checks": {},
               "setup": {"edgeconf_changes": {".VHL_CAM.fps": 30},
                         "reset_mode": "camera_hard",
                         "require_hard_reset": True, "reboot_after": True},
               "teardown": {"recovery_command": "recover"}}
    result = _run(entrypoint, profile, ssh, mgr)
    if entrypoint == "pim_check":
        assert result == 1
    else:
        assert result["status"] == "SETUP_FAILED"
    mgr.run_teardown.assert_not_called()
    mgr.reset_and_wait.assert_not_called()
    ssh.run.assert_not_called()


@pytest.mark.parametrize("entrypoint", ["pim_check", "parallel"])
def test_unsaved_original_fails_the_run_without_changing_the_board(entrypoint):
    ssh = _ssh()
    mgr = SetupManager(ssh)
    mgr._local0_log = MagicMock()
    mgr.check_current = MagicMock(return_value=False)
    mgr.snapshot_config = MagicMock(return_value=False)
    mgr.backup = MagicMock(return_value=True)
    mgr.apply_changes = MagicMock()
    mgr.run_teardown = MagicMock()
    mgr.reset_and_wait = MagicMock()
    setup = {"edgeconf_changes": {".VHL_CAM.fps": 30}, "reboot_after": True}
    profile = {"target": {}, "monitor": {"duration_sec": 0}, "checks": {}, "setup": setup}
    with patch("setup.time.sleep"):
        result = _run(entrypoint, profile, ssh, mgr)
    if entrypoint == "pim_check":
        assert result == 1
    else:
        assert result["status"] == "SETUP_FAILED"
    for action in (mgr.backup, mgr.apply_changes, mgr.reset_and_wait, mgr.run_teardown):
        action.assert_not_called()


@pytest.mark.parametrize("entrypoint", ["pim_check", "parallel"])
def test_partial_config_application_recovers_without_recovery_command(entrypoint):
    ssh = _ssh()
    mgr = SetupManager(ssh)
    mgr._local0_log = MagicMock()
    mgr.check_current = MagicMock(return_value=False)
    mgr._snapshot_or_fail = MagicMock()
    mgr.backup = MagicMock(return_value=True)
    mgr.apply_changes = MagicMock(side_effect=RuntimeError("config may be partial"))
    mgr._restore_conf = MagicMock()
    mgr._verify_restored = MagicMock()
    mgr.reset_and_wait = MagicMock()
    mgr.run_teardown = MagicMock(wraps=mgr.run_teardown)
    setup = {"edgeconf_changes": {".VHL_CAM.fps": 30}, "reboot_after": True}
    profile = {"target": {}, "monitor": {"duration_sec": 0}, "checks": {}, "setup": setup}
    result = _run(entrypoint, profile, ssh, mgr)
    if entrypoint == "pim_check":
        assert result == 1
    else:
        assert result["status"] == "SETUP_FAILED"
    mgr.run_teardown.assert_called_once_with(setup, {})
    mgr._restore_conf.assert_called_once_with(EDGECONF_PATH)
    mgr.reset_and_wait.assert_called_once()


@pytest.mark.parametrize("entrypoint", ["pim_check", "parallel"])
def test_uncertain_camera_result_never_requests_competing_cleanup(entrypoint):
    ssh = _ssh()
    mgr = SetupManager(ssh)
    mgr._recovery_outcome_uncertain = True
    mgr.run_setup = MagicMock(side_effect=RuntimeError("camera recovery result unknown"))
    mgr.run_teardown = MagicMock(wraps=mgr.run_teardown)
    profile = {"target": {}, "monitor": {"duration_sec": 0}, "checks": {},
               "setup": {"inject_command": "inject"},
               "teardown": {"recovery_command": "recover"}}
    result = _run(entrypoint, profile, ssh, mgr)
    if entrypoint == "pim_check":
        assert result == 4
    else:
        assert result["status"] == "ERROR"
        assert result["recovery_unverified"] is True
        assert "FAULT_RECOVERY_UNVERIFIED" in result["error"]
    mgr.run_teardown.assert_not_called()
    ssh.run.assert_not_called()


@pytest.mark.parametrize("entrypoint", ["pim_check", "parallel"])
def test_ord_backup_failure_after_edgeconf_change_is_restored_and_reported(entrypoint):
    """edgeconf 를 바꾼 뒤 멈추면 '변경 없음'이 아니라 실패이고, 복원까지 간다."""
    ssh = _ssh()
    mgr = SetupManager(ssh)
    mgr._local0_log = MagicMock()
    mgr.check_current = MagicMock(return_value=False)
    mgr._snapshot_or_fail = MagicMock()
    mgr.backup = MagicMock(side_effect=lambda path: path == EDGECONF_PATH)
    mgr.apply_changes = MagicMock()
    mgr._restore_conf = MagicMock()
    mgr._verify_restored = MagicMock()
    mgr.reset_and_wait = MagicMock()
    setup = {"edgeconf_changes": {".VHL_CAM.fps": 30},
             "ord_vcm_changes": {".ORD.port_num": 10007}, "reboot_after": True}
    profile = {"target": {}, "monitor": {"duration_sec": 0}, "checks": {}, "setup": setup}
    result = _run(entrypoint, profile, ssh, mgr)
    if entrypoint == "pim_check":
        assert result == 1
    else:
        assert result["status"] == "SETUP_FAILED"
    assert [call.args[1] for call in mgr.apply_changes.call_args_list] == [EDGECONF_PATH]
    assert EDGECONF_PATH in [call.args[0] for call in mgr._restore_conf.call_args_list]


def test_ord_backup_failure_before_any_change_fails_without_needing_recovery():
    """'변경 없음'(False)이면 이전 설정으로 검사가 이어진다 — 실패여야 하고, 복원할 것은 없다 (#208)."""
    mgr = SetupManager(_ssh())
    mgr._local0_log = MagicMock()
    mgr.check_current = MagicMock(return_value=False)
    mgr._snapshot_or_fail = MagicMock()
    mgr.backup = MagicMock(return_value=False)
    mgr.apply_changes = MagicMock()
    with pytest.raises(RuntimeError, match="ord_vcm backup failed"):
        mgr.run_setup({"ord_vcm_changes": {".ORD.port_num": 10007}})
    assert mgr._setup_mutation_attempted is False
    assert ORD_VCM_PATH == mgr.backup.call_args.args[0]
    mgr.apply_changes.assert_not_called()

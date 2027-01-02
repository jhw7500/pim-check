"""
tests/test_checks_max9296_abi.py - Max9296AbiCheck 단위 테스트

fixture 는 2026-08-21 보드(192.168.214.4, 드라이버 2.5) 실측 출력을 사용한다.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock

from checks.max9296_abi import INSTALLED_BUILD_COMMAND, Max9296AbiCheck, _parse_prepare_line

# 보드 실측: idle 상태 prepare 상태라인.
PREPARE_IDLE = (
    "state=IDLE generation=0 epoch=2 mode=none table=none width=0 height=0 "
    "fps=0 code=0x0 enable=0 errno=0 worker_errno=0 lease=0 match=0"
)

# 보드 실측 health_raw 를 구조 보존 축약한 fixture (adapter 1 → ch2/ch3).
HEALTH_OK = json.dumps({
    "schema": 1,
    "adapter": 1,
    "sequence": 1,
    "observed_monotonic_ms": 6025286,
    "busy": False,
    "mode": "dual-wide",
    "streaming": False,
    "deserializer": {"status": "OK", "errno": 0, "device_id": 150,
                     "link_a_up": True, "link_b_up": True},
    "channels": [
        {"channel": 2, "enabled": True, "phy": "B",
         "link": {"status": "OK", "up": True},
         "serializer": {"status": "OK", "errno": 0, "device_id": 145}},
        {"channel": 3, "enabled": True, "phy": "A",
         "link": {"status": "OK", "up": True},
         "serializer": {"status": "OK", "errno": 0, "device_id": 145}},
    ],
})

MODINFO_25 = "version:        2.5"

INSTALLED = ("pim-mp=1.0.0.20\n"
             "max9296=3FF0C784501950EB98B4452\n"
             "imx8_isi_ext=292F8FB2E488D34CFD05092")

CONFIG = {
    "max9296_abi": {
        "expected_version": "2.5",
        "adapters": [1, 2],
        "i2c_addr": "0048",
    }
}


def _ssh_ok():
    ssh = MagicMock()

    def side_effect(cmd):
        if cmd.startswith("modinfo"):
            return MODINFO_25
        if cmd == INSTALLED_BUILD_COMMAND:
            return INSTALLED
        if cmd.endswith("/prepare 2>/dev/null"):
            return PREPARE_IDLE
        if cmd.endswith("/health_raw 2>/dev/null"):
            return HEALTH_OK
        return None

    ssh.run.side_effect = side_effect
    return ssh


class TestParsePrepareLine(unittest.TestCase):
    def test_parses_board_idle_line(self):
        fields = _parse_prepare_line(PREPARE_IDLE)
        self.assertEqual(fields["state"], "IDLE")
        self.assertEqual(fields["errno"], "0")
        self.assertEqual(fields["worker_errno"], "0")
        self.assertEqual(fields["lease"], "0")


class TestMax9296AbiCollect(unittest.TestCase):
    def test_collect_reads_version_and_both_adapters(self):
        check = Max9296AbiCheck()
        data = check.collect(_ssh_ok(), CONFIG)
        self.assertEqual(data["version_raw"], MODINFO_25)
        self.assertEqual(data["installed_raw"], INSTALLED)
        self.assertEqual(set(data["nodes"].keys()), {"1", "2"})
        self.assertEqual(data["nodes"]["1"]["prepare"], PREPARE_IDLE)

    def test_collect_skips_without_expected_version(self):
        check = Max9296AbiCheck()
        ssh = MagicMock()
        data = check.collect(ssh, {"max9296_abi": {"expected_version": None}})
        self.assertTrue(data["skipped"])
        ssh.run.assert_not_called()


class TestMax9296AbiValidate(unittest.TestCase):
    def setUp(self):
        self.check = Max9296AbiCheck()

    def _data(self, **over):
        data = {
            "version_raw": MODINFO_25,
            "nodes": {
                "1": {"prepare": PREPARE_IDLE, "health_raw": HEALTH_OK},
                "2": {"prepare": PREPARE_IDLE, "health_raw": HEALTH_OK},
            },
        }
        data.update(over)
        return data

    def test_pass_on_board_fixture(self):
        passed, reason = self.check.validate(self._data(), CONFIG)
        self.assertTrue(passed, reason)

    def test_pass_reason_names_the_installed_build(self):
        data = self._data(installed_raw=INSTALLED)
        self.assertEqual(
            self.check.validate(data, CONFIG),
            (True, "OK (pim-mp 1.0.0.20, max9296 srcversion 3FF0C784501950EB98B4452, "
                   "imx8_isi_ext srcversion 292F8FB2E488D34CFD05092)"))

    def test_unreadable_installed_build_does_not_change_the_verdict(self):
        unknown = ("OK (pim-mp unknown, max9296 srcversion unknown, "
                   "imx8_isi_ext srcversion unknown)")
        for raw in (None, "", "pim-mp=\nmax9296=\nimx8_isi_ext="):
            with self.subTest(raw=raw):
                self.assertEqual(
                    self.check.validate(self._data(installed_raw=raw), CONFIG), (True, unknown))

    def test_installed_build_does_not_hide_a_failure(self):
        data = self._data(installed_raw=INSTALLED, version_raw="version:        2.4")
        self.assertEqual(self.check.validate(data, CONFIG),
                         (False, "driver version '2.4' (expected '2.5')"))

    def test_skipped_passes(self):
        passed, reason = self.check.validate({"skipped": True}, CONFIG)
        self.assertTrue(passed)
        self.assertIn("Skipped", reason)

    def test_fail_on_version_mismatch(self):
        data = self._data(version_raw="version:        2.4")
        passed, reason = self.check.validate(data, CONFIG)
        self.assertFalse(passed)
        self.assertIn("2.4", reason)
        self.assertIn("2.5", reason)

    def test_fail_on_module_missing(self):
        data = self._data(version_raw=None)
        passed, reason = self.check.validate(data, CONFIG)
        self.assertFalse(passed)
        self.assertIn("modinfo", reason)

    def test_fail_on_prepare_node_missing(self):
        data = self._data()
        data["nodes"]["2"]["prepare"] = None
        passed, reason = self.check.validate(data, CONFIG)
        self.assertFalse(passed)
        self.assertIn("adapter 2", reason)
        self.assertIn("prepare node missing", reason)

    def test_fail_on_worker_errno(self):
        # STREAMON 거부의 durable 진단 — worker_errno 가 음수로 남는다.
        bad = PREPARE_IDLE.replace("worker_errno=0", "worker_errno=-5")
        data = self._data()
        data["nodes"]["1"]["prepare"] = bad
        passed, reason = self.check.validate(data, CONFIG)
        self.assertFalse(passed)
        self.assertIn("worker_errno=-5", reason)

    def test_fail_on_prepare_state_failed(self):
        bad = PREPARE_IDLE.replace("state=IDLE", "state=FAILED")
        data = self._data()
        data["nodes"]["1"]["prepare"] = bad
        passed, reason = self.check.validate(data, CONFIG)
        self.assertFalse(passed)
        self.assertIn("state=FAILED", reason)

    def test_fail_on_enabled_channel_link_down(self):
        health = json.loads(HEALTH_OK)
        health["channels"][0]["link"] = {"status": "FAIL", "up": False}
        data = self._data()
        data["nodes"]["1"]["health_raw"] = json.dumps(health)
        passed, reason = self.check.validate(data, CONFIG)
        self.assertFalse(passed)
        self.assertIn("ch2 link", reason)

    def test_disabled_channel_link_ignored(self):
        health = json.loads(HEALTH_OK)
        health["channels"][0]["enabled"] = False
        health["channels"][0]["link"] = {"status": "FAIL", "up": False}
        data = self._data()
        data["nodes"]["1"]["health_raw"] = json.dumps(health)
        passed, reason = self.check.validate(data, CONFIG)
        self.assertTrue(passed, reason)

    def test_fail_on_health_raw_not_json(self):
        data = self._data()
        data["nodes"]["1"]["health_raw"] = "not json"
        passed, reason = self.check.validate(data, CONFIG)
        self.assertFalse(passed)
        self.assertIn("not valid JSON", reason)

    # --- 리뷰 반영 회귀 테스트 (경계 조건에서 예외 유출/오판 금지) ---

    def test_health_raw_json_array_is_fail_not_raise(self):
        """top-level 이 dict 가 아니면 AttributeError 대신 FAIL."""
        data = self._data()
        data["nodes"]["1"]["health_raw"] = "[1, 2]"
        passed, reason = self.check.validate(data, CONFIG)
        self.assertFalse(passed)
        self.assertIn("not a JSON object", reason)

    def test_channels_not_list_is_fail_not_raise(self):
        health = json.loads(HEALTH_OK)
        health["channels"] = {"oops": 1}
        data = self._data()
        data["nodes"]["1"]["health_raw"] = json.dumps(health)
        passed, reason = self.check.validate(data, CONFIG)
        self.assertFalse(passed)
        self.assertIn("channels missing or not a list", reason)

    def test_errno_hex_zero_passes(self):
        """커널이 표기를 0x0 로 바꿔도 정수 0 이면 통과 (int(x, 0) 비교)."""
        line = PREPARE_IDLE.replace("errno=0 worker_errno=0",
                                    "errno=0x0 worker_errno=0x0")
        data = self._data()
        data["nodes"]["1"]["prepare"] = line
        passed, reason = self.check.validate(data, CONFIG)
        self.assertTrue(passed, reason)

    def test_errno_unparsable_is_fail(self):
        line = PREPARE_IDLE.replace("errno=0 ", "errno=zz ")
        data = self._data()
        data["nodes"]["1"]["prepare"] = line
        passed, reason = self.check.validate(data, CONFIG)
        self.assertFalse(passed)
        self.assertIn("unparsable", reason)

    def test_multiline_prepare_uses_first_line_only(self):
        """단일 라인 ABI — 뒷줄이 앞줄 값을 조용히 덮는 병합 금지."""
        data = self._data()
        data["nodes"]["1"]["prepare"] = PREPARE_IDLE + "\nworker_errno=-5"
        passed, reason = self.check.validate(data, CONFIG)
        self.assertTrue(passed, reason)

    def test_scalar_adapters_config_is_tolerated(self):
        check = Max9296AbiCheck()
        cfg = {"max9296_abi": {"expected_version": "2.5", "adapters": 1}}
        data = check.collect(_ssh_ok(), cfg)
        self.assertEqual(set(data["nodes"].keys()), {"1"})

    def test_malformed_channel_entry_is_fail(self):
        """비객체/enabled 비불리언 채널 레코드는 disabled 취급이 아니라 FAIL."""
        health = json.loads(HEALTH_OK)
        health["channels"][0] = "garbage"
        health["channels"][1]["enabled"] = "yes"  # 비불리언
        data = self._data()
        data["nodes"]["1"]["health_raw"] = json.dumps(health)
        passed, reason = self.check.validate(data, CONFIG)
        self.assertFalse(passed)
        self.assertIn("2 malformed channel entries", reason)

    def test_zero_enabled_channels_skip_deserializer_assert(self):
        """전채널 off(0ch 구성)에서는 deserializer 상태를 단언하지 않는다."""
        health = json.loads(HEALTH_OK)
        for ch in health["channels"]:
            ch["enabled"] = False
        health["deserializer"] = {"status": "FAIL", "errno": -6}
        data = self._data()
        data["nodes"]["1"]["health_raw"] = json.dumps(health)
        data["nodes"]["2"]["health_raw"] = json.dumps(health)
        passed, reason = self.check.validate(data, CONFIG)
        self.assertTrue(passed, reason)


class TestInstalledBuildCommand(unittest.TestCase):
    """보드 셸 명령을 가짜 dpkg-query 와 /sys/module 로 실제로 돌린다."""

    def _run(self, *, package, modules):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            (root / "bin").mkdir()
            tool = root / "bin" / "dpkg-query"
            tool.write_text("#!/bin/sh\n" + (f"printf '%s' '{package}'\n" if package
                                             else "echo 'no packages found' >&2; exit 1\n"))
            tool.chmod(0o755)
            for name, srcversion in modules.items():
                (root / "module" / name).mkdir(parents=True)
                (root / "module" / name / "srcversion").write_text(srcversion + "\n")
            return subprocess.run(
                ["sh", "-c", INSTALLED_BUILD_COMMAND.replace("/sys/module", str(root / "module"))],
                env={"PATH": f"{root / 'bin'}:{os.environ['PATH']}"},
                capture_output=True, text=True, timeout=10)

    def test_reads_package_and_loaded_modules(self):
        r = self._run(package="1.0.0.20", modules={
            "max9296": "3FF0C784501950EB98B4452", "imx8_isi_ext": "292F8FB2E488D34CFD05092"})
        self.assertEqual((r.returncode, r.stdout.strip()), (0, INSTALLED))

    def test_exits_zero_and_keeps_lines_when_nothing_is_installed(self):
        # exit != 0 이면 ssh.run 이 None 을 돌려줘 읽은 값까지 사라진다
        r = self._run(package=None, modules={})
        self.assertEqual((r.returncode, r.stdout), (0, "pim-mp=\nmax9296=\nimx8_isi_ext=\n"))


if __name__ == "__main__":
    unittest.main()

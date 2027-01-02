"""
tests/test_checks_process.py - ProcessCheck 단위 테스트
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock

from checks.process import ProcessCheck, find_process
from tests.proc_sample import gst_sample, stat_line


class TestProcessCheckCollect(unittest.TestCase):
    def setUp(self):
        self.check = ProcessCheck()
        self.config = {
            "processes": {
                "required": ["gstApp", "BG_Check_for_pim", "chk_cam_operate"],
                "optional": ["ord", "vcm"],
            },
            "cpu": {
                "bg_check_max_pct": 3.0,
                "gst_range": [0, 100],
            },
        }

    def test_collect_all_running(self):
        """모든 프로세스가 실행 중일 때 running 목록과 CPU 수집 확인"""
        ssh = MagicMock()
        # pgrep은 항상 pid 반환
        ssh.run.side_effect = lambda cmd: "12345" if cmd.startswith("pgrep") else "5.0"

        data = self.check.collect(ssh, self.config)

        all_procs = (
            self.config["processes"]["required"]
            + self.config["processes"]["optional"]
        )
        self.assertEqual(sorted(data["running"]), sorted(all_procs))
        self.assertEqual(data["missing"], [])
        self.assertEqual(len(data["cpu"]), len(all_procs))
        for proc in all_procs:
            self.assertIn(proc, data["cpu"])

    def test_collect_missing_process(self):
        """gstApp에 대해 pgrep이 None 반환 시 missing 목록에 포함 확인"""
        ssh = MagicMock()

        def side_effect(cmd):
            if "pgrep" in cmd and "gstApp" in cmd:
                return None
            if cmd.startswith("pgrep"):
                return "12345"
            # ps 명령 (CPU)
            return "2.5"

        ssh.run.side_effect = side_effect

        data = self.check.collect(ssh, self.config)

        self.assertIn("gstApp", data["missing"])
        self.assertNotIn("gstApp", data["running"])
        self.assertNotIn("gstApp", data["cpu"])

    def test_collect_empty_pgrep_output_is_missing(self):
        """pgrep 이 빈 문자열("")을 반환해도 (None 아님) missing 으로 처리,
        IndexError 없음 — 리부트 직후 프로세스 미기동 윈도우 회귀 방지."""
        ssh = MagicMock()
        ssh.run.return_value = ""   # 매치 없음: exit!=0 + 빈 stdout

        data = self.check.collect(ssh, self.config)

        all_procs = (
            self.config["processes"]["required"]
            + self.config["processes"]["optional"]
        )
        self.assertEqual(sorted(data["missing"]), sorted(all_procs))
        self.assertEqual(data["running"], [])
        self.assertEqual(data["cpu"], {})

    def test_collect_pgrep_x_empty_falls_back_to_pgrep_f(self):
        """pgrep -x 가 "" 면 pgrep -f 폴백을 시도하고, 거기서 pid 가 나오면 running."""
        ssh = MagicMock()

        def side_effect(cmd):
            if cmd.startswith("pgrep -x"):
                return ""          # -x 매치 실패
            if cmd.startswith("pgrep -f"):
                return "4321"      # -f 폴백 성공
            return "3.0"           # ps cpu

        ssh.run.side_effect = side_effect
        data = self.check.collect(ssh, self.config)
        all_procs = (
            self.config["processes"]["required"]
            + self.config["processes"]["optional"]
        )
        self.assertEqual(sorted(data["running"]), sorted(all_procs))
        self.assertEqual(data["missing"], [])


class _LocalShell:
    """ssh.run 과 같은 규약: 종료 코드가 0 이 아니면 None."""

    def run(self, command):
        out = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=10)
        return out.stdout if out.returncode == 0 else None


class TestFindProcess(unittest.TestCase):
    """실제 프로세스를 띄워 명령줄 검색이 그 프로그램만 찾는지 본다. NAME 은 comm 한도 15자를 넘긴다.

    같은 서버에서 이 시험이 동시에 돌아도 서로의 프로세스를 보지 않게 이름에 pid 를 넣는다."""

    NAME = f"qaProbe_for_pim_{os.getpid()}"
    SHORT = f"qaProbe{os.getpid()}"

    def _found(self, argv, name=NAME):
        proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            return [int(p) for p in find_process(_LocalShell(), name)] == [proc.pid]
        finally:
            proc.kill()
            proc.wait()

    def test_only_the_program_itself_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = pathlib.Path(tmp, f"{self.NAME}.sh")
            script.write_text("#!/bin/bash\nkill -STOP $$\n")
            script.chmod(0o755)
            log = pathlib.Path(tmp, f"{self.NAME}.log")
            log.touch()
            for argv, expected in (
                ([str(script), "12"], True),                       # 제품이 감시 스크립트를 띄우는 형태
                (["/bin/bash", str(script)], True),
                (["/bin/bash", "-x", "-u", str(script)], True),
                (["bash", "-c", f"{self.NAME} () {{ :; }}; kill -STOP $$"], False),
                (["tail", "-f", str(log)], False),
                (["tail", "-f", "/dev/null", str(script)], False),
                (["bash", "-c", f"kill -STOP $$; : {self.NAME}"], False),
            ):
                with self.subTest(argv=argv):
                    self.assertEqual(self._found(argv), expected)

    def test_short_name_is_found_by_its_process_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            program = pathlib.Path(tmp, self.SHORT)
            program.symlink_to("/usr/bin/tail")
            self.assertTrue(self._found([str(program), "-f", "/dev/null"], self.SHORT))
            self.assertFalse(self._found(["tail", "-f", "/dev/null", str(program)], self.SHORT))


class TestProcessCheckValidate(unittest.TestCase):
    def setUp(self):
        self.check = ProcessCheck()
        self.config = {
            "processes": {
                "required": ["gstApp", "BG_Check_for_pim", "chk_cam_operate"],
                "optional": ["ord", "vcm"],
            },
            "cpu": {
                "bg_check_max_pct": 3.0,
                "gst_range": [0, 100],
            },
        }

    def _make_data(self, missing=None, cpu=None):
        all_procs = (
            self.config["processes"]["required"]
            + self.config["processes"]["optional"]
        )
        missing = missing or []
        running = [p for p in all_procs if p not in missing]
        default_cpu = {p: 1.0 for p in running}
        if cpu:
            default_cpu.update(cpu)
        return {
            "running": running,
            "missing": missing,
            "cpu": default_cpu,
        }

    def test_validate_all_present_passes(self):
        """모든 필수 프로세스 존재 + CPU 범위 내 → PASS"""
        data = self._make_data(cpu={"BG_Check_for_pim": 1.0, "gstApp": 50.0})
        passed, reason = self.check.validate(data, self.config)
        self.assertTrue(passed)
        self.assertEqual(reason, "OK")

    def test_validate_missing_required_fails(self):
        """gstApp이 missing → FAIL"""
        data = self._make_data(missing=["gstApp"])
        passed, reason = self.check.validate(data, self.config)
        self.assertFalse(passed)
        self.assertIn("gstApp", reason)

    def test_validate_bg_check_cpu_too_high_fails(self):
        """BG_Check_for_pim CPU 5.0 > 3.0 → FAIL"""
        data = self._make_data(cpu={"BG_Check_for_pim": 5.0, "gstApp": 50.0})
        passed, reason = self.check.validate(data, self.config)
        self.assertFalse(passed)
        self.assertIn("BG_Check_for_pim", reason)

    def test_validate_gst_cpu_out_of_range_fails(self):
        """gstApp CPU 150.0 > 100 → FAIL"""
        # gst_range [0, 100] 기준으로 150은 범위 초과
        config = dict(self.config)
        config["cpu"] = {"bg_check_max_pct": 3.0, "gst_range": [10, 95]}
        data = self._make_data(cpu={"BG_Check_for_pim": 1.0, "gstApp": 150.0})
        passed, reason = self.check.validate(data, config)
        self.assertFalse(passed)
        self.assertIn("gstApp", reason)


class TestProcessCheckCpuUnreadable(unittest.TestCase):
    """CPU 를 읽지 못한 것과 실제 0% 를 구분한다 (#208)."""

    def setUp(self):
        self.check = ProcessCheck()
        # base.yaml 기본 범위 — 하한이 0 이라 0.0 으로 바꾸면 통과해 버린다
        self.config = {
            "processes": {"required": ["gstApp", "BG_Check_for_pim"], "optional": ["ord"]},
            "cpu": {"bg_check_max_pct": 3.0, "gst_range": [0, 400]},
        }

    def _judge(self, **ps_output):
        """프로세스별 ps 출력을 정해 collect → validate 결과를 돌려준다."""
        pids = {"gstApp": "101", "BG_Check_for_pim": "102", "ord": "103"}
        outputs = {"BG_Check_for_pim": "0.3", "ord": "0.1", **ps_output}

        def run(cmd):
            for proc, pid in pids.items():
                if cmd == f"pgrep -x {proc}":
                    return pid
                if proc != "gstApp" and cmd.startswith(f"ps -p {pid} "):
                    return outputs[proc]
            assert "/proc/101/stat" in cmd, cmd
            return gst_sample(10)

        ssh = MagicMock()
        ssh.run.side_effect = run
        data = self.check.collect(ssh, self.config)
        return data, self.check.validate(data, self.config)

    def test_unreadable_cpu_fails_and_names_the_process(self):
        for raw in (None, "", "N/A", "nan", "inf", "-3"):
            with self.subTest(raw=raw):
                data, (passed, reason) = self._judge(BG_Check_for_pim=raw)
                self.assertIsNone(data["cpu"]["BG_Check_for_pim"])
                self.assertFalse(passed)
                self.assertIn("BG_Check_for_pim CPU unavailable", reason)
                self.assertIn(repr(raw), reason)

    def test_real_zero_and_normal_values_still_pass(self):
        for raw in ("0.0", "2.5", " 1.0\n"):
            with self.subTest(raw=raw):
                data, verdict = self._judge(BG_Check_for_pim=raw)
                self.assertEqual(data["cpu"]["BG_Check_for_pim"], float(raw))
                self.assertEqual(verdict, (True, "OK"))

    def test_unreadable_cpu_of_unjudged_process_is_ignored(self):
        """ord 의 CPU 는 판정에 쓰지 않으므로 읽지 못해도 결과를 바꾸지 않는다."""
        data, verdict = self._judge(ord=None)
        self.assertIsNone(data["cpu"]["ord"])
        self.assertEqual(verdict, (True, "OK"))


class TestGstAppIntervalCpu(unittest.TestCase):
    """gstApp CPU 는 수명 평균(ps)이 아니라 점검 시점의 1초 구간으로 잰다 (#208)."""

    def _judge(self, sample, gst_range=(0, 400)):
        config = {"processes": {"required": ["gstApp"]}, "cpu": {"gst_range": list(gst_range)}}
        ssh = MagicMock()
        ssh.run.side_effect = lambda cmd: "101" if cmd.startswith("pgrep") else sample
        data = ProcessCheck().collect(ssh, config)
        self.assertEqual(ssh.run.call_count, 2)  # pgrep 1 + 표본 1: 대기는 보드에서 한다
        return data["cpu"]["gstApp"], ProcessCheck().validate(data, config)

    def test_percent_is_ticks_over_the_measured_window(self):
        """sleep 이 늦게 깨어나도 실제 경과 시간으로 나눈다. 여러 코어를 쓰면 100을 넘는다."""
        for pct, window in ((20, 1.0), (20, 1.5), (250, 1.0), (0, 1.0)):
            with self.subTest(pct=pct, window=window):
                self.assertEqual(self._judge(gst_sample(pct, window)), (pct, (True, "OK")))

    def test_idle_gstapp_fails_the_lower_bound(self):
        """켜져 있지만 일하지 않는 gstApp — 수명 평균이면 한동안 하한을 넘는다."""
        cpu, (passed, reason) = self._judge(gst_sample(0), gst_range=(5, 340))
        self.assertEqual(cpu, 0.0)
        self.assertFalse(passed)
        self.assertIn("gstApp CPU 0.0% out of range [5, 340]", reason)

    def test_process_name_with_spaces_and_parentheses(self):
        sample = "\n".join(["1.00 1", stat_line(10, comm="a) S (b"), "2.00 2", stat_line(40, comm="a) S (b")])
        self.assertEqual(self._judge(sample), (30.0, (True, "OK")))

    def test_broken_sample_is_unavailable_with_a_reason(self):
        up0, st0, up1, st1 = gst_sample(20).splitlines()
        cases = {
            "command failed": (None, "0 of 4 lines"),
            "exited before the second read": ([up0, st0, up1], "3 of 4 lines"),
            "zombie": ([up0, st0, up1, stat_line(1000, state="Z")], "exited"),
            "pid reused": ([up0, st0, up1, stat_line(1020, start=900)], "restarted"),
            "sleep did not run": ([up0, st0, "100.01 390.00", st1], "0.01s"),
            "truncated stat": ([up0, st0, up1, "101 (gstApp) S 1 2"], "unreadable"),
            "not a number": ([up0, st0, "up 1", st1], "unreadable"),
        }
        for name, (lines, expected) in cases.items():
            with self.subTest(name):
                cpu, (passed, reason) = self._judge(None if lines is None else "\n".join(lines))
                self.assertIsNone(cpu)
                self.assertFalse(passed)
                self.assertIn("gstApp CPU unavailable", reason)
                self.assertIn(expected, reason)

    def test_command_measures_a_real_process(self):
        """명령을 실제 셸에서 돌린다: 바쁜 프로세스는 값이 나오고, 도중에 끝나면 측정 실패다."""
        def judge(script):
            proc = subprocess.Popen(["sh", "-c", script])

            def run(cmd):
                if cmd.startswith("pgrep"):
                    return str(proc.pid)
                done = subprocess.run(cmd, shell=True, capture_output=True, text=True)
                proc.poll()
                return done.stdout.strip() if done.returncode == 0 else None

            config = {"processes": {"required": ["gstApp"]}, "cpu": {"gst_range": [0, 400]}}
            try:
                data = ProcessCheck().collect(MagicMock(run=run), config)
            finally:
                proc.kill()
                proc.wait()
            return data["cpu"]["gstApp"], ProcessCheck().validate(data, config)

        busy, verdict = judge("while :; do :; done")
        self.assertGreater(busy, 0)
        self.assertEqual(verdict, (True, "OK"))
        gone, (passed, reason) = judge("exec sleep 0.3")
        self.assertIsNone(gone)
        self.assertFalse(passed)
        self.assertIn("gstApp CPU unavailable", reason)


if __name__ == "__main__":
    unittest.main()

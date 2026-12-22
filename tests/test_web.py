"""web.py API 테스트"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from unittest.mock import MagicMock, patch
from io import BytesIO

from web import (DashboardHandler, _build_case_detail_html, _build_dashboard_html,
                 _list_cases)


class TestBuildDashboardHtml(unittest.TestCase):
    def test_renders_html(self):
        html = _build_dashboard_html()
        self.assertIn("<!DOCTYPE html>", html)
        self.assertIn("pim-check Dashboard", html)

    def test_contains_stats(self):
        html = _build_dashboard_html()
        self.assertIn("Total Runs", html)
        self.assertIn("Pass Rate", html)

    def test_contains_controls(self):
        html = _build_dashboard_html()
        self.assertIn("Run Now", html)
        self.assertIn("Auto Single", html)
        self.assertIn("Auto Rotate", html)
        self.assertIn("runTag", html)


class TestListCases(unittest.TestCase):
    def test_returns_list(self):
        cases = _list_cases()
        self.assertIsInstance(cases, list)
        self.assertTrue(len(cases) > 0)

    def test_includes_generated(self):
        cases = _list_cases(include_generated=True)
        gen = [c for c in cases if c.startswith("gen_")]
        self.assertTrue(len(gen) > 0)


class TestDashboardHandlerAPI(unittest.TestCase):
    """DashboardHandler의 API 엔드포인트를 직접 테스트."""

    def _make_request(self, path: str) -> tuple:
        """핸들러에 GET 요청을 보내고 (status_code, body) 를 반환."""
        handler = MagicMock(spec=DashboardHandler)
        handler.path = path
        handler.headers = {}
        wfile = BytesIO()
        handler.wfile = wfile

        # _respond를 실제 동작하도록 연결
        def fake_respond(code, body, content_type):
            handler._status_code = code
            wfile.write(body.encode("utf-8"))

        handler._respond = fake_respond

        DashboardHandler._route_request(handler)

        body = wfile.getvalue().decode("utf-8")
        return (getattr(handler, "_status_code", 0), body)

    def test_root_returns_html(self):
        code, body = self._make_request("/")
        self.assertEqual(code, 200)
        self.assertIn("pim-check", body)

    def test_api_status(self):
        code, body = self._make_request("/api/status")
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertIn("auto", data)
        self.assertIn("active", data)

    def test_api_history(self):
        code, body = self._make_request("/api/history")
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertIsInstance(data, list)

    def test_api_cases(self):
        code, body = self._make_request("/api/cases")
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertIsInstance(data, list)
        self.assertTrue(len(data) > 0)

    def test_404(self):
        code, body = self._make_request("/nonexistent")
        self.assertEqual(code, 404)


class TestRunSelectedAPI(unittest.TestCase):
    def _make_request(self, path):
        handler = MagicMock(spec=DashboardHandler)
        handler.path = path
        handler.headers = {}
        handler.AUTH = None
        wfile = BytesIO()
        handler.wfile = wfile

        def fake_respond(code, body, content_type):
            handler._status_code = code
            wfile.write(body.encode("utf-8"))

        handler._respond = fake_respond
        DashboardHandler._route_request(handler)
        body = wfile.getvalue().decode("utf-8")
        return (getattr(handler, "_status_code", 0), body)

    def test_run_selected_empty(self):
        code, body = self._make_request("/api/run-selected?host=192.168.0.5&cases=")
        self.assertEqual(code, 400)

    def test_run_selected_returns_count(self):
        # Route serialization is local-only; never probe a real SSH endpoint.
        with patch("web._run_test", return_value={
                "status": "ERROR", "message": "test target offline"}):
            code, body = self._make_request("/api/run-selected?host=192.168.99.99&cases=720p_2ch")
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertEqual(data["count"], 1)
        self.assertIn("results", data)


class TestCaseDetailHtml(unittest.TestCase):
    def test_renders_with_no_history(self):
        from web import _build_case_detail_html
        html = _build_case_detail_html("nonexistent_case")
        self.assertIn("nonexistent_case", html)
        self.assertIn("<!DOCTYPE html>", html)
        self.assertIn("0", html)  # 0 runs

    def test_renders_with_history(self):
        from web import _build_case_detail_html
        # 기존 히스토리가 있는 케이스로 테스트
        html = _build_case_detail_html("gen_ord_disk_on_srt_off")
        self.assertIn("gen_ord_disk_on_srt_off", html)


class TestBasicAuth(unittest.TestCase):
    def test_no_auth_configured(self):
        from web import DashboardHandler
        handler = MagicMock(spec=DashboardHandler)
        handler.AUTH = None
        result = DashboardHandler._check_auth(handler)
        self.assertTrue(result)

    def test_auth_missing_header(self):
        from web import DashboardHandler
        handler = MagicMock(spec=DashboardHandler)
        handler.AUTH = "admin:secret"
        handler.headers = {}
        result = DashboardHandler._check_auth(handler)
        self.assertFalse(result)

    def test_auth_correct(self):
        import base64
        from web import DashboardHandler
        handler = MagicMock(spec=DashboardHandler)
        handler.AUTH = "admin:secret"
        encoded = base64.b64encode(b"admin:secret").decode()
        handler.headers = {"Authorization": f"Basic {encoded}"}
        result = DashboardHandler._check_auth(handler)
        self.assertTrue(result)

    def test_auth_wrong_password(self):
        import base64
        from web import DashboardHandler
        handler = MagicMock(spec=DashboardHandler)
        handler.AUTH = "admin:secret"
        encoded = base64.b64encode(b"admin:wrong").decode()
        handler.headers = {"Authorization": f"Basic {encoded}"}
        result = DashboardHandler._check_auth(handler)
        self.assertFalse(result)


PAGE_DRIVER = r"""
const opened = [];
class EventSource {
  constructor(url) { this.listeners = {}; this.closed = false; opened.push({ url, es: this }); }
  addEventListener(type, handler) { (this.listeners[type] ||= []).push(handler); }
  close() { this.closed = true; }
  fire(type, data) {
    if (this.closed) return;
    const event = data === undefined ? { type } : { type, data: JSON.stringify(data) };
    for (const handler of this.listeners[type] || []) {
      try { handler(event); } catch (error) { if (data !== undefined) throw error; }
    }
    if (type === 'error' && this.onerror) this.onerror(event);
  }
}
const elements = {};
const element = id => (elements[id] ||= {
  id, value: 'board.invalid', innerHTML: '', style: {},
  parentNode: { appendChild() {} }, addEventListener() {},
});
const document = {
  getElementById: element,
  createElement: () => element('created'),
  querySelectorAll: selector => selector === '.case-cb:checked'
    ? [{ value: 'first' }, { value: 'second' }] : [],
  addEventListener() {},
};
const window = { addEventListener() {} };
const location = { reload() {} };
const localStorage = { getItem: () => null, setItem() {} };
const fetch = () => new Promise(() => {});
const setTimeout = () => 0;
const setInterval = () => 0;
"""


@unittest.skipUnless(shutil.which("node"), "node is required to run the page script")
class TestLiveQueueStops(unittest.TestCase):
    """페이지의 실시간 실행 스크립트를 그대로 돌려 다음 케이스 시작 여부를 본다."""

    ERROR = ["error", {"message": "Setup failed"}]
    UNVERIFIED = ["done", {"status": "ERROR", "recovery_unverified": True}]
    FAILED = ["done", {"status": "ERROR"}]
    PASSED = ["done", {"status": "PASS", "passed": 1, "total": 1}]
    LOST = ["error"]

    def _play(self, html, call, events):
        script = "\n".join(re.findall(r"<script>(.*?)</script>", html, re.S))
        self.assertIn("EventSource", script)
        steps = "".join(
            f"opened[0].es.fire(...{json.dumps(event)}); seen.push(opened.length);\n"
            for event in events)
        done = subprocess.run(
            ["node", "-e", f"{PAGE_DRIVER}\n{script}\n{call};\nconst seen = [];\n{steps}"
             "console.log(JSON.stringify({seen, closed: opened[0].es.closed,"
             " log: element('livelog').innerHTML}));"],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.splitlines()[-1])

    def _queue(self, *events):
        return self._play(_build_dashboard_html(), "runLiveSelected()", events)

    def test_next_case_starts_after_a_finished_case(self):
        self.assertEqual(self._queue(self.PASSED)["seen"], [2])

    def test_error_event_waits_for_the_terminal_done(self):
        self.assertEqual(self._queue(self.ERROR, self.FAILED)["seen"], [1, 2])

    def test_unverified_recovery_stops_the_queue(self):
        page = self._queue(self.ERROR, self.UNVERIFIED)
        self.assertEqual(page["seen"], [1, 1])
        self.assertTrue(page["closed"])
        self.assertIn("board recovery unverified. 1 cases not started", page["log"])

    def test_lost_connection_stops_the_queue(self):
        page = self._queue(self.LOST)
        self.assertEqual(page["seen"], [1])
        self.assertTrue(page["closed"])
        self.assertIn("board state unknown", page["log"])

    def test_single_live_run_keeps_listening_after_an_error_event(self):
        pages = {
            "runLive()": _build_dashboard_html(),
            "runLive('first')": _build_case_detail_html("first"),
        }
        for call, html in pages.items():
            with self.subTest(call=call):
                page = self._play(html, call, [self.ERROR])
                self.assertFalse(page["closed"])
                self.assertNotIn("Connection lost", page["log"])
                self.assertIn("Connection lost", self._play(html, call, [self.LOST])["log"])



if __name__ == "__main__":
    unittest.main()

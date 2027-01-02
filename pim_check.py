#!/usr/bin/env python3
from __future__ import annotations

import argparse
import glob
import json
import os
import signal
import sys
import traceback


def _install_graceful_exit_handlers() -> None:
    """SIGTERM/SIGINT 수신 시 KeyboardInterrupt로 변환하여 finally 블록의
    teardown이 동작하도록 한다. 강제 종료 시 보드 conf 잔재로 인한 reboot
    loop 방지 목적 (보드 fw chk_cam_operate.sh가 final_dir stall 감지 시
    reboot escalation 트리거).

    SIGKILL은 OS 레벨이라 handler로 잡을 수 없음 — 사용자는 `kill -TERM`
    또는 Ctrl+C 사용 권장.

    두 번째 SIGTERM 은 무시한다 — 보드 예약(`board with`) 아래에서 프로세스 그룹에 보내면
    직접 온 것과 예약 도구가 전달한 것, 두 번을 받아 teardown 이 끊긴다.
    """
    terminating = False

    def _handler(signum, _frame):
        nonlocal terminating
        if signum == signal.SIGTERM:
            if terminating:
                return
            terminating = True
        sig_name = "SIGINT" if signum == signal.SIGINT else "SIGTERM"
        raise KeyboardInterrupt(f"{sig_name} received — running teardown")

    signal.signal(signal.SIGTERM, _handler)
    # SIGINT는 Python 기본 KeyboardInterrupt지만 명시 등록으로 일관성 유지
    signal.signal(signal.SIGINT, _handler)

from checks.custom import item_results as _custom_item_results
from config import load_profile
from engine import Engine
from reporter import Reporter
from setup import SetupManager, hold_stop_signals, readiness_kwargs
from ssh import SshClient
from verify_retry import run_verify_with_retry

PROFILES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "profiles")

# Unknown recovery is terminal for same-target batches and repeated runs.
EXIT_RECOVERY_UNVERIFIED = 4


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="pim-check — iMX8MP 타겟 QA 자동화 툴"
    )
    parser.add_argument("--version", action="version", version="pim-check 2.0.0")
    parser.add_argument("--quiet", action="store_true", help="출력 최소화 (exit code만)")
    parser.add_argument("--case", type=str, default=None, help="실행할 테스트 케이스 이름")
    parser.add_argument("--all", action="store_true", help="모든 케이스 실행")
    parser.add_argument("--host", type=str, default=None, help="타겟 IP 주소")
    parser.add_argument("--user", type=str, default=None, help="SSH 유저")
    parser.add_argument("--password", type=str, default=None, help="SSH 비밀번호")
    parser.add_argument("--duration", type=int, default=None, help="모니터 duration 오버라이드 (초)")
    parser.add_argument("--until-pass", action="store_true",
                        help="plan.execution.monitor_until_pass 를 일회성으로 켜 조기종료 "
                             "(지속검증 gate plan 을 빠르게 검증; plan YAML 불변)")
    parser.add_argument(
        "--reset-mode",
        choices=("reboot", "camera_hard"),
        default=None,
        help="plan reset mode 일회성 오버라이드 (reboot | camera_hard)",
    )
    parser.add_argument("--list", action="store_true", help="사용 가능한 케이스 목록 출력")
    parser.add_argument("--learn", action="store_true", help="베이스라인 학습 모드")
    parser.add_argument("--json", action="store_true", help="결과를 JSON 파일로 저장")
    parser.add_argument("--junit", action="store_true", help="JUnit XML 리포트 저장 (CI용)")
    parser.add_argument("--html", action="store_true", help="결과를 HTML 파일로 저장")
    parser.add_argument("--history", action="store_true", help="결과를 히스토리에 추가")
    parser.add_argument("--dry-run", action="store_true", help="재부팅 없이 설정 차이만 확인")
    parser.add_argument("--watch", type=int, default=None, metavar="INTERVAL",
                        help="연속 모니터링 모드 (초 단위 간격, 예: --watch 300)")
    parser.add_argument("--tag", type=str, default=None, help="태그 필터 (예: --tag smoke)")
    parser.add_argument("--webhook", type=str, default=None, help="FAIL 시 알림 URL")
    parser.add_argument("--export-csv", action="store_true", help="히스토리를 CSV로 내보내기")
    parser.add_argument("--diff-targets", type=str, default=None,
                        help="두 타겟의 edgeconf 비교 (예: --diff-targets 192.168.0.5,192.168.0.6)")
    parser.add_argument("--log", action="store_true", help="실행 로그를 파일에 저장")
    parser.add_argument("--init-config", action="store_true", help="~/.pim-check.yaml 기본 설정 생성")
    parser.add_argument("--compare", action="store_true", help="최근 두 실행 결과 비교")
    parser.add_argument("--parallel", action="store_true", help="다수 타겟 병렬 실행")
    parser.add_argument("--targets", type=str, default=None, help="병렬 타겟 목록 (쉼표 구분: 192.168.0.5,192.168.0.6)")
    parser.add_argument("--history-report", action="store_true", help="히스토리 대시보드 HTML 생성")
    parser.add_argument("--validate-schema", action="store_true", help="schema.yaml 유효성 검증")
    parser.add_argument("--generate", action="store_true", help="스키마 기반 테스트 케이스 자동 생성")
    parser.add_argument("--include-generated", action="store_true", help="자동 생성된 케이스도 실행에 포함")
    parser.add_argument("--plan", type=str, default=None,
                        help="실행할 plan 이름 (profiles/plans/{name}.yaml)")
    parser.add_argument("--list-plans", action="store_true",
                        help="사용 가능한 plan 목록 출력")
    parser.add_argument("--promote-baseline", type=str, default=None, metavar="PLAN",
                        help="plan 결과를 baseline으로 promote (예: --promote-baseline comprehensive)")
    parser.add_argument("--baseline-source", type=str, default=None, metavar="PATH",
                        help="promote 대상 결과 JSON 경로 (생략 시 가장 최근)")
    parser.add_argument("--baseline-label", type=str, default=None, metavar="LABEL",
                        help="baseline 파일 라벨 (예: v1_2). 생략 시 source 파일명 그대로")
    args = parser.parse_args(argv)
    # --password 미지정 시 PIM_PASSWORD 환경변수로 대체 — 비밀번호를 argv(ps/proc 노출)
    # 대신 env 로 전달하기 위함(웹 제어판 spawn 경로에서 사용). 모든 다운스트림
    # args.password 사용처가 자동으로 env 값을 받는다.
    if args.password is None:
        env_pw = os.environ.get("PIM_PASSWORD")
        if env_pw:
            args.password = env_pw
    return args


def list_cases(include_generated: bool = False, tag: str | None = None) -> list[str]:
    """profiles/cases/*.yaml 글로브로 케이스 목록을 반환한다.

    depends_on이 정의된 케이스는 의존 대상 뒤에 정렬된다.
    """
    import yaml as _yaml
    pattern = os.path.join(PROFILES_DIR, "cases", "*.yaml")
    paths = glob.glob(pattern)
    if include_generated:
        gen_pattern = os.path.join(PROFILES_DIR, "generated", "*.yaml")
        paths.extend(glob.glob(gen_pattern))

    # 케이스 이름 → 경로 매핑
    name_path = {}
    for p in paths:
        name = os.path.splitext(os.path.basename(p))[0]
        name_path[name] = p

    names = sorted(name_path.keys())

    # 태그 필터
    if tag:
        filtered = []
        for name in names:
            with open(name_path[name]) as f:
                data = _yaml.safe_load(f) or {}
            if tag in data.get("tags", []):
                filtered.append(name)
        names = filtered

    # 의존성 정렬 (토폴로지 정렬)
    deps = {}
    for name in names:
        with open(name_path[name]) as f:
            data = _yaml.safe_load(f) or {}
        deps[name] = data.get("depends_on", [])

    sorted_names = []
    visited = set()

    def _visit(n):
        if n in visited:
            return
        visited.add(n)
        for dep in deps.get(n, []):
            if dep in deps:
                _visit(dep)
        sorted_names.append(n)

    for n in names:
        _visit(n)

    return sorted_names


def _promote_baseline(args) -> int:
    """plan 결과 JSON을 baseline으로 promote.

    Source 결정: --baseline-source 명시 또는 reports/{plan}/*.json 중 가장 최근.
    Target: reports/{plan}/baselines/{label}.json (label은 --baseline-label 또는 source 파일명).
    """
    from plan import find_latest_report, promote_baseline as _promote
    plan_name = args.promote_baseline
    project_root = os.path.dirname(os.path.abspath(__file__))

    if args.baseline_source:
        source = args.baseline_source
        if not os.path.isabs(source):
            source = os.path.join(project_root, source)
    else:
        source = find_latest_report(plan_name, project_root)
        if source is None:
            print(f"ERROR: reports/{plan_name}/ 에 결과 JSON이 없습니다.")
            print(f"  먼저 'python3 pim_check.py --plan {plan_name}'을 실행하세요.")
            return 3

    try:
        target = _promote(source, plan_name, project_root,
                          label=args.baseline_label)
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}")
        return 3

    rel_target = os.path.relpath(target, project_root)
    print(f"Promoted: {os.path.relpath(source, project_root)}")
    print(f"      → {rel_target}")
    print()
    print("plan의 gate.baseline_ref.file을 다음 경로로 갱신하세요:")
    print(f"  {rel_target}")
    return 0


def _run_plan(args) -> int:
    """--plan {name} 실행 — plan-driven case 순차 실행 + gate 평가 + reports 출력.

    Phase 3 통합: load_plan → execute_plan → load_baseline → evaluate_gate → render_reports.
    Exit code: 0=PASS, 1=FAIL, 2=WARN, 3=plan lint/실행 에러, 4=recovery unverified.
    """
    from plan import (
        MixedTargetError, RecoveryUnverifiedError, load_plan, execute_plan,
        load_baseline, evaluate_gate, render_reports, plan_runtime_profile,
        has_unverified_recovery, earlier_failure_lines, board_down_line,
    )
    from setup import SetupManager
    from engine import Engine

    project_root = os.path.dirname(os.path.abspath(__file__))
    plan_path = os.path.join(PROFILES_DIR, "plans", f"{args.plan}.yaml")
    if not os.path.exists(plan_path):
        print(f"ERROR: Plan not found: {plan_path}")
        return 3

    try:
        plan = load_plan(plan_path)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 3

    # CLI --until-pass: plan.execution 의 monitor_until_pass 를 일회성으로 켠다.
    # comprehensive 처럼 지속검증 gate(첫 통과 후 drift 관측)인 plan 을 빠르게 검증할 때
    # 사용 — plan YAML 은 불변(gate 의미 보존), 이번 실행에만 조기종료 적용.
    if args.until_pass:
        plan.execution["monitor_until_pass"] = True
    if getattr(args, "reset_mode", None) is not None:
        plan.execution["reset_mode"] = args.reset_mode

    # CLI 오버라이드 dict 구성
    cli_args: dict = {}
    if args.host or args.user or args.password:
        cli_args["target"] = {}
        if args.host:
            cli_args["target"]["host"] = args.host
        if args.user:
            cli_args["target"]["user"] = args.user
        if args.password:
            cli_args["target"]["password"] = args.password
    if args.duration is not None:
        cli_args["monitor"] = {"duration_sec": args.duration}

    host_for_meta = (args.host
                     or plan.gate.get("baseline_ref", {}).get("host", "")
                     or "192.168.0.5")

    # baseline 로드 (있으면)
    baseline = None
    baseline_warning = None
    baseline_ref = plan.gate.get("baseline_ref")
    if baseline_ref:
        baseline, baseline_warning = load_baseline(baseline_ref, project_root)
        if baseline_warning and not args.quiet:
            print(f"WARNING: baseline — {baseline_warning}")

    if not args.quiet:
        print(f"Plan: {plan.name}")
        print(f"  description: {plan.description}")
        print(f"  execution: stop_on_fail={plan.execution['stop_on_fail']}, "
              f"case_retry={plan.execution['case_retry']}, "
              f"monitor_until_pass={plan.execution.get('monitor_until_pass', False)}, "
              f"reset_mode={plan.execution.get('reset_mode', 'reboot')}"
              f"{' (CLI override)' if args.until_pass or getattr(args, 'reset_mode', None) is not None else ''}")
        if baseline:
            print(f"  baseline: {baseline_ref.get('file')} "
                  f"({len(baseline.get('executions', []))} prior cases)")
        print()

    # --- 실시간 JSONL 이벤트 스트림 (best-effort; 실패해도 plan 실행 불변) ---
    # 기존 *_results.json 출력/CLI 동작은 그대로 두고, 관측 레이어만 덧붙인다.
    from event_session import EventSession
    from plan import plan_runs as _plan_runs
    import datetime as _dt

    run_id = _dt.datetime.now().strftime("%Y%m%dT%H%M%S")
    board = host_for_meta

    def _safe(fn, *a, **k):
        try:
            return fn(*a, **k)
        except Exception:
            return None

    try:
        _profile_names = {name: case for _sec, case, name in _plan_runs(plan, PROFILES_DIR)}
    except Exception:
        _profile_names = {}
    _all_cases = list(_profile_names)

    _stats = {"completed": 0, "pass": 0, "fail": 0, "dur": 0.0}
    _cur = {"case": None}  # 현재 실행 중 case — 실시간 fail 이벤트 컨텍스트용.

    def _first_fail_reason(results):
        for r in results or []:
            if not r.get("passed") and "known_issue" not in r:
                return r.get("reason")
        return None

    sess = None
    try:
        # multi-target 라우팅은 사용자가 명시한 --host 가 있을 때만 활성화한다.
        # args.host=None 이면 EventSession(host=None) 으로 legacy 경로 유지
        # (events/<file>.jsonl + events/current.jsonl, by-target/active.json 없음).
        # host_for_meta 의 fallback "192.168.0.5" 가 라우팅을 잘못 트리거해서
        # legacy 단일-타겟 실행이 by-target/192-168-0-5/ 로 흘러가는 회귀를 방지.
        sess = EventSession(run_id, args.plan, board, host=args.host)
        sess.__enter__()
    except Exception as _e:
        # 이벤트 스트림은 best-effort 라 plan 실행을 막진 않지만, 실패가 silent 하면
        # user 가 viewer/HTML 결과 누락을 늦게 깨닫는다. 한 줄 경고로 표면화한다.
        sess = None
        if not args.quiet:
            print(
                f"WARNING: 이벤트 스트림 초기화 실패 — viewer/실시간 진행 표시 비활성: {_e}",
                file=sys.stderr,
            )

    def _plan_summary(case_name):
        """케이스 설명 + 검증 항목(custom_commands) 추출 (best-effort)."""
        try:
            # 실행과 같은 plan 규칙(skip_finalize_checks 등)으로 체크리스트를 만든다.
            prof = plan_runtime_profile(plan, load_profile(
                PROFILES_DIR, case=_profile_names.get(case_name, case_name)))
        except Exception:
            return None, None
        desc = prof.get("description") or prof.get("name")
        items = []
        for c in ((prof.get("checks") or {}).get("custom_commands") or []):
            exp = c.get("expected")
            if exp is None and c.get("expected_min") is not None:
                exp = f">= {c.get('expected_min')}"
            items.append({
                "name": c.get("name", "unnamed"),
                "command": c.get("command", ""),
                "expected": exp,
            })
        return desc, (items or None)

    def on_case_start(idx, total, case_name, section):
        _cur["case"] = case_name
        if sess is None:
            return
        desc, checklist = _plan_summary(case_name)
        _safe(sess.emit_case_start, case_name, "collect", desc, checklist)

    def _engine_factory(ssh, profile):
        eng = Engine(ssh, profile)
        # 실시간 체크 단위 fail 이벤트: validate Fail 순간 즉시 JSONL flush.
        if sess is not None:
            eng.emitter = lambda line: _safe(sess.emit, line)
            eng.emit_context = {
                "run_id": run_id, "plan": args.plan, "board": board,
                "case_name": _cur["case"],
            }
        return eng

    def on_progress(idx, total, case_name, execution):
        # 이벤트 emit 은 quiet 와 무관하게 항상 (관측 레이어).
        if sess is not None:
            _stats["completed"] = idx
            if execution.passed:
                _stats["pass"] += 1
            else:
                _stats["fail"] += 1
            _stats["dur"] += (execution.duration_sec or 0.0)
            avg = _stats["dur"] / max(_stats["completed"], 1)
            reason = None
            if not execution.passed:
                reason = execution.error or _first_fail_reason(execution.results) or "FAIL"
            # 항목별 실측값 추출(custom_commands) — 뷰어 '측정 vs 기대' 표시용.
            checklist_results = None
            for _r in execution.results or []:
                if isinstance(_r, dict) and _r.get("name") == "custom_commands":
                    try:
                        _items = _custom_item_results(_r.get("data") or {})
                    except Exception:
                        _items = []
                    checklist_results = [
                        {"name": _it["name"], "actual": _it["actual"],
                         "passed": _it["passed"]} for _it in _items
                    ] or None
                    break
            _safe(sess.emit_case_end, case_name, "validate",
                  "pass" if execution.passed else "fail",
                  completed_cases=_stats["completed"], pass_count=_stats["pass"],
                  fail_count=_stats["fail"], avg_case_duration_s=round(avg, 2),
                  reason=reason, checklist_results=checklist_results)
        # 콘솔 진행 출력은 quiet 가 아닐 때만.
        if args.quiet:
            return
        mark = "[+]" if execution.passed else "[X]"
        retry_str = f" (retries={execution.retries_used})" if execution.retries_used > 0 else ""
        err_str = f" — {execution.error}" if execution.error else ""
        print(f"  [{idx}/{total}] {mark} [{execution.section}] {case_name} "
              f"({execution.duration_sec}s){retry_str}{err_str}")
        for line in earlier_failure_lines(execution):
            print(f"      {line}")

    try:
        if sess is not None:
            # 모든 케이스의 설명+체크리스트를 run_start 에 미리 실어, 아직 시작 안 한
            # 대기 케이스도 뷰어에서 검증 항목을 볼 수 있게 한다.
            case_plans = {}
            for _cn in _all_cases:
                _d, _cl = _plan_summary(_cn)
                if _d is not None or _cl is not None:
                    case_plans[_cn] = {"desc": _d, "checklist": _cl}
            _safe(sess.emit_run_start, cases=_all_cases, case_plans=(case_plans or None))
            _safe(sess.start_heartbeat)
        executions = execute_plan(
            plan, PROFILES_DIR,
            ssh_factory=lambda h, u, p: SshClient(h, u, p),
            setup_factory=lambda ssh: SetupManager(ssh),
            engine_factory=_engine_factory,
            cli_args=cli_args or None,
            progress=on_progress,
            on_case_start=on_case_start,
        )
    except MixedTargetError as exc:
        # plan 수준 거부(#96) — 케이스 시작 전이라 보드는 건드리지 않았다.
        # load_plan lint 실패와 같은 채널(ERROR + exit 3)로 표면화한다. 이 타입만
        # 잡는다 — 하위(Engine 등)의 무관한 ValueError 를 설정 오류로 오보하지 않게.
        # 뷰어에도 남긴다 — 이 경로도 finally 의 run_end 로 닫히므로 fail 이벤트가
        # 없으면 대시보드에 "완료 0/N" 정상 완주처럼 보인다(#101 Codex P2).
        if sess is not None:
            _safe(sess.emit_fail, "plan", f"plan rejected: {exc}")
        print(f"ERROR: {exc}")
        return 3
    except RecoveryUnverifiedError as exc:
        # 1로 끝나면 연속 실행 스크립트가 다음 plan 을 시작한다(#211).
        traceback.print_exc()
        print(f"ERROR: {exc}; recovery unverified")
        return EXIT_RECOVERY_UNVERIFIED
    finally:
        if sess is not None:
            _safe(sess.emit_run_end, completed_cases=_stats["completed"],
                  pass_count=_stats["pass"], fail_count=_stats["fail"])
            _safe(sess.__exit__, None, None, None)

    recovery_unverified = has_unverified_recovery(executions)
    try:
        # Gate 평가
        gate_result = evaluate_gate(plan, executions, baseline=baseline)

        # Reports 출력
        written = render_reports(plan, executions, gate_result,
                                 host=host_for_meta, base_path=project_root)
    except Exception as exc:
        if not recovery_unverified:
            raise
        print(f"ERROR: reporting failed after unverified recovery: {exc}")
        return EXIT_RECOVERY_UNVERIFIED

    # 종합 출력
    if not args.quiet:
        print()
        print(f"=== Plan {plan.name} {gate_result.verdict}: pass_rate={gate_result.pass_rate} ===")
        if gate_result.board_down:
            print(board_down_line(gate_result))
        if gate_result.regressions:
            print(f"Regressions ({len(gate_result.regressions)}): {', '.join(gate_result.regressions)}")
        if gate_result.fixed:
            print(f"Fixed ({len(gate_result.fixed)}): {', '.join(gate_result.fixed)}")
        if gate_result.new_cases:
            print(f"New cases ({len(gate_result.new_cases)}): {', '.join(gate_result.new_cases)}")
        if gate_result.known_warns:
            print(f"Known warnings: {len(gate_result.known_warns)}")
        if written:
            print(f"Reports: {len(written)}")
            for p in written:
                print(f"  {p}")
        failed_cases = [e for e in executions if not e.passed]
        if failed_cases:
            print(f"Failed cases ({len(failed_cases)}):")
            for e in failed_cases:
                err = f" ({e.error})" if e.error else ""
                print(f"  [{e.section}] {e.case_name}{err}")

    # Exit code 매핑 — 복구 미확인은 일반 FAIL 과 구분한다. 연속 실행 스크립트가 이 코드로 멈춘다.
    if recovery_unverified:
        print("STOP: recovery unverified; check the board before running anything else on it.")
        return EXIT_RECOVERY_UNVERIFIED
    verdict_to_exit = {"PASS": 0, "FAIL": 1, "WARN": 2}
    return verdict_to_exit.get(gate_result.verdict, 1)


def _restore_board(setup_mgr, setup_config: dict, teardown_config: dict) -> None:
    """바꾼 설정과 주입한 장애를 되돌린다. 그동안 온 중지 신호는 되돌린 뒤에 따른다."""
    release_stop_signals = hold_stop_signals()
    try:
        setup_mgr.run_teardown(setup_config, teardown_config)
    finally:
        stopped = release_stop_signals()
    if stopped:  # --all, --watch 가 다음 실행을 시작하지 않게 한다
        raise KeyboardInterrupt("stopped after the board settings were restored")


def run_case(case_name, host, user, password, duration, save_json=False,
             save_html=False, save_history=False, webhook_url=None,
             quiet=False, save_junit=False) -> int:
    """단일 케이스를 실행하고 종료 코드를 반환한다 (0=PASS, 1=FAIL, 4=recovery unverified)."""
    profile = load_profile(PROFILES_DIR, case=case_name)

    # CLI 오버라이드 (지정된 값만 덮어씀)
    if host is not None:
        profile["target"]["host"] = host
    if user is not None:
        profile["target"]["user"] = user
    if password is not None:
        profile["target"]["password"] = password
    if duration is not None:
        profile["monitor"]["duration_sec"] = duration

    host = profile["target"].get("host", "192.168.0.5")
    user = profile["target"].get("user", "root")
    password = profile["target"].get("password", "root")
    effective_duration = profile["monitor"].get("duration_sec", 0)

    ssh = SshClient(host, user, password)

    if not quiet:
        print(f"Connecting to {host}...")

    if not ssh.check_connectivity():
        if not quiet:
            print(f"ERROR: Cannot connect to {host}")
        return 1

    # Amendment 3: Preflight check
    missing = ssh.preflight_check()
    if missing:
        print(f"WARNING: Missing tools on target: {', '.join(missing)}")
        print("Some checks may produce incomplete results.")

    # Setup (Phase 4): apply edgeconf changes if defined
    setup_config = profile.get("setup")
    setup_mgr = SetupManager(ssh)
    setup_changed = False
    if setup_config:
        # 리부트 후 안정화 readiness 주입 (plan 경로와 동일, setup.readiness_kwargs 단일 출처):
        # processes / recording / camera_init(fsync, 카메라 케이스만).
        try:
            setup_changed = setup_mgr.run_setup(
                setup_config, **readiness_kwargs(profile))
        except (Exception, KeyboardInterrupt) as e:
            # 준비 중에 중지해도 이미 바꾼 설정은 되돌린 뒤 중지한다.
            stopped = isinstance(e, KeyboardInterrupt)
            print(f"{'Setup stopped' if stopped else 'ERROR: Setup failed'} - {e}")
            # Never compete with a camera13 request whose result is unknown.
            if getattr(setup_mgr, "_recovery_outcome_uncertain", False) is True:
                print(f"ERROR: FAULT_RECOVERY_UNVERIFIED after setup: {e}")
                return EXIT_RECOVERY_UNVERIFIED
            # A refusal before any mutation must not restore an old backup.
            if getattr(setup_mgr, "_setup_mutation_attempted", None) is not False:
                # Either config application or fault injection may have started.
                # A missing recovery_command does not mean no config needs restore.
                try:
                    _restore_board(setup_mgr, setup_config, profile.get("teardown") or {})
                except Exception as recovery_exc:
                    print(f"ERROR: FAULT_RECOVERY_UNVERIFIED after setup: {recovery_exc}")
                    return EXIT_RECOVERY_UNVERIFIED
            if stopped:
                raise
            return 1

    cleanup_failure = None
    execution_failure = None
    results = []
    collected = total = 0
    try:
        engine = Engine(ssh, profile)

        results, collected, total = run_verify_with_retry(
            engine, ssh, effective_duration,
            log=(None if quiet else print),
        )
    except Exception as exc:
        execution_failure = exc
        results.append({"name": "execution", "passed": False,
                        "reason": f"Execution failed: {exc}",
                        "data": {}, "duration_ms": 0})
    finally:
        # Teardown is part of the test verdict, not an afterthought. All
        # reporters and notifications below use the post-teardown result.
        teardown_config = profile.get("teardown") or {}
        if (setup_config and setup_changed) or teardown_config.get("recovery_command"):
            try:
                _restore_board(
                    setup_mgr, setup_config if setup_changed else {}, teardown_config)
            except Exception as exc:
                cleanup_failure = exc
                print(f"ERROR: FAULT_RECOVERY_UNVERIFIED: {exc}")

    if execution_failure is not None and cleanup_failure is None:
        raise execution_failure

    if cleanup_failure is not None:
        results.append({
            "name": "teardown_recovery", "passed": False,
            "reason": f"FAULT_RECOVERY_UNVERIFIED: {cleanup_failure}",
            "data": {}, "duration_ms": 0,
        })

    try:
        reporter = Reporter()
        known_issues = profile.get("known_issues")
        if not quiet:
            print(reporter.format(results, case_name, collected, total, known_issues=known_issues))

        report_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reports")

        if save_json:
            filepath = reporter.save_json(results, case_name, host, collected, total, report_dir)
            if not quiet:
                print(f"JSON report saved: {filepath}")

        if save_html:
            from html_reporter import save_html as _save_html
            filepath = _save_html(results, case_name, host, collected, total, report_dir)
            if not quiet:
                print(f"HTML report saved: {filepath}")

        if save_junit:
            from junit_reporter import save_junit_xml
            filepath = save_junit_xml(results, case_name, host, collected, total, report_dir)
            if not quiet:
                print(f"JUnit XML saved: {filepath}")

        if save_history:
            from history import append_result
            append_result(results, case_name, host, collected, total, report_dir)

        # known_issue가 붙은 FAIL은 실패로 치지 않음
        real_fails = [r for r in results if not r["passed"] and "known_issue" not in r]
        exit_code = (EXIT_RECOVERY_UNVERIFIED if cleanup_failure is not None
                     else 0 if not real_fails else 1)

        if webhook_url and exit_code != 0:
            from notifier import send_webhook
            send_webhook(webhook_url, results, case_name, host, "FAIL")

        # 이메일 알림 (user_config에 email 설정이 있을 때)
        if exit_code != 0:
            from user_config import load_user_config
            cfg = load_user_config()
            email_cfg = cfg.get("email")
            if email_cfg and email_cfg.get("sender"):
                from notifier_email import send_fail_email
                send_fail_email(email_cfg, results, case_name, host)

        return exit_code
    except Exception as exc:
        if cleanup_failure is None:
            raise
        print(f"ERROR: reporting failed after unverified recovery: {exc}")
        return EXIT_RECOVERY_UNVERIFIED


def _edgeconf_value_matches(current: str | None, target) -> bool:
    """jq 출력(JSON 텍스트)이 목표값과 같은지 JSON 기준으로 비교한다 (bool 과 숫자를 구분)."""
    if current is None:
        return False
    try:
        actual = json.loads(current)
    except ValueError:
        return False
    return json.dumps(actual, sort_keys=True) == json.dumps(target, sort_keys=True)


def main(argv=None) -> int:
    # 파일로 리디렉션해도 진행 출력이 즉시 보이게 한다 (기본은 블록 버퍼링이라 종료 시 일괄 기록).
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(line_buffering=True)
    _install_graceful_exit_handlers()
    args = parse_args(argv)

    # 사용자 설정 파일 로드 + CLI 기본값 적용
    from user_config import load_user_config, apply_defaults, init_user_config
    user_cfg = load_user_config()
    apply_defaults(args, user_cfg)

    if args.init_config:
        path = init_user_config()
        print(f"Config created: {path}")
        return 0

    if args.compare:
        from compare import compare_runs, format_comparison
        report_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reports")
        result = compare_runs(report_dir, case_filter=args.case)
        print(format_comparison(result))
        return 0

    # 로그 파일 출력
    _logger = None
    if args.log or user_cfg.get("log_enabled"):
        from logger import FileLogger
        log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reports", "logs")
        _logger = FileLogger(log_dir)
        _logger.__enter__()

    try:
        return _main_run(args)
    finally:
        if _logger:
            print(f"\nLog saved: {_logger.filepath}")
            _logger.__exit__(None, None, None)


def _main_run(args) -> int:
    if getattr(args, "reset_mode", None) and not args.plan:
        print("WARNING: --reset-mode 는 --plan 실행에만 적용됩니다 (무시됨).")

    if args.list:
        cases = list_cases(include_generated=args.include_generated, tag=args.tag)
        if cases:
            print("Available cases:")
            for c in cases:
                print(f"  {c}")
        else:
            print("No cases found in profiles/cases/")
        return 0

    if args.list_plans:
        from plan import list_plans
        plans = list_plans(PROFILES_DIR)
        if plans:
            print("Available plans:")
            for p in plans:
                print(f"  {p}")
        else:
            print("No plans found in profiles/plans/")
        return 0

    if args.until_pass and not args.plan:
        print("WARNING: --until-pass 는 --plan 실행에만 적용됩니다 (무시됨).")

    if args.plan:
        return _run_plan(args)

    if args.promote_baseline:
        return _promote_baseline(args)

    if args.export_csv:
        from history import export_csv
        report_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reports")
        filepath = export_csv(report_dir)
        print(f"CSV exported: {filepath}")
        return 0

    if args.diff_targets:
        parts = [h.strip() for h in args.diff_targets.split(",")]
        if len(parts) != 2:
            print("ERROR: --diff-targets requires exactly 2 hosts (comma-separated)")
            return 1
        host_a, host_b = parts
        user = args.user or "root"
        password = args.password or "root"
        ssh_a = SshClient(host_a, user, password)
        ssh_b = SshClient(host_b, user, password)
        if not ssh_a.check_connectivity():
            print(f"ERROR: Cannot connect to {host_a}")
            return 1
        if not ssh_b.check_connectivity():
            print(f"ERROR: Cannot connect to {host_b}")
            return 1
        conf_a = ssh_a.run("cat /root/shared_v/edgeconf_pim.json")
        conf_b = ssh_b.run("cat /root/shared_v/edgeconf_pim.json")
        if conf_a is None or conf_b is None:
            print("ERROR: Failed to read edgeconf from one or both targets")
            return 1
        dict_a = json.loads(conf_a)
        dict_b = json.loads(conf_b)

        def _flat(d, prefix=""):
            items = {}
            for k, v in d.items():
                key = f"{prefix}.{k}" if prefix else k
                if isinstance(v, dict):
                    items.update(_flat(v, key))
                else:
                    items[key] = v
            return items

        flat_a = _flat(dict_a)
        flat_b = _flat(dict_b)
        all_keys = sorted(set(flat_a.keys()) | set(flat_b.keys()))
        diffs = []
        for k in all_keys:
            va = flat_a.get(k, "<missing>")
            vb = flat_b.get(k, "<missing>")
            if va != vb:
                diffs.append((k, va, vb))
        if diffs:
            print(f"edgeconf diff: {host_a} vs {host_b} ({len(diffs)} differences)")
            for k, va, vb in diffs:
                print(f"  {k}: {va} | {vb}")
        else:
            print(f"edgeconf identical: {host_a} vs {host_b}")
        return 0

    if args.history_report:
        from history import save_dashboard
        report_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reports")
        filepath = save_dashboard(report_dir)
        print(f"Dashboard saved: {filepath}")
        return 0

    if args.validate_schema:
        from generator import load_schema
        schema_path = os.path.join(PROFILES_DIR, "schema.yaml")
        if not os.path.exists(schema_path):
            print(f"ERROR: {schema_path} not found")
            return 1
        schema = load_schema(schema_path)
        errors = []
        # 필수 키 검사
        if "sources" not in schema:
            errors.append("missing 'sources' section")
        if "generation" not in schema:
            errors.append("missing 'generation' section")
        # sources 검사
        for src_name, src in schema.get("sources", {}).items():
            if "axes" not in src:
                errors.append(f"source '{src_name}': missing 'axes'")
            for axis_name, axis in src.get("axes", {}).items():
                if "combinations" not in axis:
                    errors.append(f"source '{src_name}' axis '{axis_name}': missing 'combinations'")
                for i, combo in enumerate(axis.get("combinations", [])):
                    if "name" not in combo:
                        errors.append(f"source '{src_name}' axis '{axis_name}' combo[{i}]: missing 'name'")
                    if "values" not in combo:
                        errors.append(f"source '{src_name}' axis '{axis_name}' combo[{i}]: missing 'values'")
        # generation groups 검사
        gen = schema.get("generation", {})
        groups = gen.get("groups", [{"source": "edgeconf", "cross": gen.get("cross", []),
                                      "output_dir": gen.get("output_dir", ""),
                                      "filename_pattern": gen.get("filename_pattern", "")}])
        for g in groups:
            src = g.get("source", "")
            if src and src not in schema.get("sources", {}):
                errors.append(f"group '{g.get('name', '?')}': source '{src}' not defined in sources")
            for axis in g.get("cross", []):
                if src in schema.get("sources", {}) and axis not in schema["sources"][src].get("axes", {}):
                    errors.append(f"group '{g.get('name', '?')}': axis '{axis}' not defined in source '{src}'")

        if errors:
            print(f"Schema validation FAILED ({len(errors)} errors):")
            for e in errors:
                print(f"  - {e}")
            return 1
        print(f"Schema validation OK — {len(schema.get('sources', {}))} sources, {sum(len(s.get('axes', {})) for s in schema.get('sources', {}).values())} axes")
        return 0

    if args.generate:
        from generator import generate_cases
        print("Generating test cases from schema...")
        generated = generate_cases(PROFILES_DIR)
        print(f"\n{len(generated)} case(s) generated.")
        return 0

    if args.learn:
        from learner import learn_baseline
        host = args.host or "192.168.0.5"
        ssh = SshClient(host, args.user or "root", args.password or "root")
        print(f"Learning baseline from {host}...")
        if not ssh.check_connectivity():
            print(f"ERROR: Cannot reach {host}")
            return 1
        yaml_output = learn_baseline(ssh, name=args.case)
        print(yaml_output)
        return 0

    if args.parallel:
        from parallel import run_parallel, format_parallel_results, load_targets
        if args.targets:
            hosts = [h.strip() for h in args.targets.split(",")]
        else:
            targets_path = os.path.join(PROFILES_DIR, "targets.yaml")
            target_entries = load_targets(targets_path)
            if not target_entries:
                print("No targets defined. Use --targets or profiles/targets.yaml")
                return 1
            hosts = [t["host"] for t in target_entries]
        # 타겟별 overrides 수집
        target_overrides = {}
        if not args.targets:
            for t in target_entries:
                if "overrides" in t:
                    target_overrides[t["host"]] = t["overrides"]
        results = run_parallel(
            hosts, args.case,
            user=args.user or "root",
            password=args.password or "root",
            duration=args.duration,
            target_overrides=target_overrides or None,
        )
        print(format_parallel_results(results))

        if args.history:
            from history import append_result
            report_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reports")
            for r in results:
                if r["results"]:
                    append_result(r["results"], r["case"], r["host"], r["collected"], r["total"], report_dir)

        if any(r.get("recovery_unverified") for r in results):
            return EXIT_RECOVERY_UNVERIFIED
        all_ok = all(r["status"] in ("PASS", "WARN") for r in results)
        return 0 if all_ok else 1

    if args.dry_run:
        from setup import EDGECONF_PATH, ORD_VCM_PATH, SetupManager
        cases = [args.case] if args.case else list_cases(include_generated=args.include_generated)
        if not cases:
            print("No cases to check.")
            return 0
        host = args.host or "192.168.0.5"
        ssh = SshClient(host, args.user or "root", args.password or "root")
        if not ssh.check_connectivity():
            print(f"ERROR: Cannot connect to {host}")
            return 1
        setup_mgr = SetupManager(ssh)
        for case_name in cases:
            profile = load_profile(PROFILES_DIR, case=case_name)
            setup_config = profile.get("setup") or {}
            # 실제 실행(run_setup)처럼 두 설정 파일을 모두 본다
            targets = [(path, setup_config[key]) for path, key in (
                (EDGECONF_PATH, "edgeconf_changes"), (ORD_VCM_PATH, "ord_vcm_changes"))
                if setup_config.get(key)]
            if not targets:
                print(f"  {case_name}: " + ("no config change, but reboots"
                                            if setup_config.get("reboot_command")
                                            else "no config change, but injects a fault"
                                            if setup_config.get("inject_command")
                                            else "no setup (snapshot only)"))
                continue
            if all(setup_mgr.check_current(changes, path) for path, changes in targets):
                print(f"  {case_name}: config matches (no reboot needed)")
            else:
                print(f"  {case_name}: config DIFFERS — would change:")
                for path, changes in targets:
                    for k, v in changes.items():
                        current = ssh.run(f"jq '{k}' {path}")
                        if _edgeconf_value_matches(current, v):
                            continue
                        print(f"    {k}: {current} → {json.dumps(v, ensure_ascii=False)}")
        return 0

    if args.all:
        cases = list_cases(include_generated=args.include_generated, tag=args.tag)
        if not cases:
            print("No cases found.")
            return 1
        from color import green, red, bold, dim
        case_results = {}
        worst = 0
        for i, case_name in enumerate(cases, 1):
            print(dim(f"\n[{i}/{len(cases)}] {case_name}"))
            ret = run_case(case_name, args.host, args.user, args.password,
                           args.duration, args.json, args.html, args.history,
                           args.webhook, args.quiet, args.junit)
            case_results[case_name] = "PASS" if ret == 0 else "FAIL"
            if ret != 0:
                worst = ret
            if ret == EXIT_RECOVERY_UNVERIFIED:
                print("STOP: recovery unverified; remaining cases were not started.")
                break

        # 요약 테이블
        print(bold("\n=== Summary ==="))
        ok = sum(1 for v in case_results.values() if v == "PASS")
        total = len(case_results)
        for name, status in case_results.items():
            if status == "PASS":
                print(f"  {green('[+]')} {name}: {green('PASS')}")
            else:
                print(f"  {red('[X]')} {name}: {red('FAIL')}")
        color_fn = green if ok == total else red
        print(f"\n{bold('Total:')} {color_fn(f'{ok}/{total}')} cases passed")
        return worst

    # --watch: 연속 모니터링
    if args.watch:
        import time as _time
        interval = args.watch
        case = args.case
        print(f"Watch mode: running every {interval}s (Ctrl+C to stop)")
        try:
            while True:
                ret = run_case(case, args.host, args.user, args.password,
                               args.duration, args.json, args.html, True, args.webhook,
                               args.quiet, args.junit)
                if ret == EXIT_RECOVERY_UNVERIFIED:
                    print("STOP: recovery unverified; watch mode stopped.")
                    return ret
                # 매 실행 후 대시보드 자동 갱신
                from history import save_dashboard
                report_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reports")
                save_dashboard(report_dir)
                print(f"\n--- Next run in {interval}s (dashboard updated) ---\n")
                _time.sleep(interval)
        except KeyboardInterrupt:
            print("\nWatch mode stopped.")
            return 0

    return run_case(args.case, args.host, args.user, args.password,
                    args.duration, args.json, args.html, args.history,
                    args.webhook, args.quiet, args.junit)


if __name__ == "__main__":
    sys.exit(main())

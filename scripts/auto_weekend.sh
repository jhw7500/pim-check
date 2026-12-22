#!/bin/bash
# auto_weekend.sh — 지금~월요일 09:00 KST plan chain (auto_overnight 패턴)
#
# 순서 (~63h):
#   1. nightly         ~8h   전수 회귀
#   2. channel_verify  ~4h   단일 토글 detail (vflip/hflip/ae/awb)
#   3. comprehensive   ~1.5h release candidate (multi 16건)
#   4. release_next    ~35m  release gate
#   5. smoke loop      남는 시간 반복 (~50h, 60+회 예상)
#
# 월요일 09:00 KST에 자동 종료

set -u
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
PROJECT=$(cd -- "$SCRIPT_DIR/.." && pwd)
SCRIPT_PATH="$SCRIPT_DIR/$(basename -- "${BASH_SOURCE[0]}")"
BOARD_WRAPPER="$SCRIPT_DIR/with_pim_board.sh"
TARGET_END=${PIM_AUTOMATION_TARGET_END:-$(date -d 'next monday 09:00' +%s 2>/dev/null || date -d 'monday 09:00' +%s)}
TARGET_UNTIL=$(date -d "@$TARGET_END" -Iseconds)
LEASE_PURPOSE="pim-check auto_weekend"

if ! "$BOARD_WRAPPER" \
    --check-held \
    --until "$TARGET_UNTIL" \
    --purpose "$LEASE_PURPOSE" \
    --long-lease true; then
    export PIM_AUTOMATION_TARGET_END="$TARGET_END"
    exec "$BOARD_WRAPPER" \
        --until "$TARGET_UNTIL" \
        --purpose "$LEASE_PURPOSE" \
        --long-lease true \
        -- "$SCRIPT_PATH" "$@"
fi

cd "$PROJECT" || exit 1

SESSION_TS=$(date +%Y%m%d_%H%M%S)
SESSION_DIR=$PROJECT/reports/auto-weekend/$SESSION_TS
mkdir -p "$SESSION_DIR"
MAIN_LOG=$SESSION_DIR/main.log

log() { echo "[$(date -Iseconds)] $*" | tee -a "$MAIN_LOG"; }

# 0=PASS 1=FAIL 2=WARN 3=실행 전 거부만 다음으로 넘어간다. 4 는 보드 복구 미확인이고,
# 그 밖의 코드는 plan 이 중단돼 복구를 확인했다는 근거가 없다.
stop_unless_finished() {
    case "$2" in 0|1|2|3) return 0 ;; esac
    log "STOP: [$1] exit=$2 — board recovery not confirmed; no further plan was started. Check the board first."
    echo "STOPPED plan=$1 exit=$2" > /tmp/pim-check-weekend-done.flag
    exit "$2"
}

log "=== auto_weekend session start ==="
log "session_dir: $SESSION_DIR"
log "target end:  $(date -d "@$TARGET_END" -Iseconds)"
log "remaining:   $(( (TARGET_END - $(date +%s)) / 3600 ))h"

# 1단계: 순차 plan 실행 (각 plan 종료까지 wait)
PLANS=(nightly channel_verify comprehensive release_next)
for plan in "${PLANS[@]}"; do
    if [ "$(date +%s)" -ge "$TARGET_END" ]; then
        log "TARGET reached before $plan — skip"
        break
    fi
    log "[$plan] START"
    START=$(date +%s)
    python3 pim_check.py --plan "$plan" --log > "$SESSION_DIR/${plan}.log" 2>&1
    EXIT=$?
    DUR=$(( $(date +%s) - START ))
    log "[$plan] DONE exit=$EXIT dur=${DUR}s"
    stop_unless_finished "$plan" "$EXIT"
done

# 2단계: 남는 시간 smoke loop until 월요일 09:00
log "Entering smoke loop (until Monday 09:00)"
N=1
while [ "$(date +%s)" -lt "$TARGET_END" ]; do
    REMAIN=$(( TARGET_END - $(date +%s) ))
    if [ $REMAIN -lt 1800 ]; then
        log "Remaining ${REMAIN}s < 30min. Stop loop."
        break
    fi
    log "[smoke #$N] START remain=${REMAIN}s"
    START=$(date +%s)
    python3 pim_check.py --plan smoke --log > "$SESSION_DIR/smoke-$(printf %03d $N).log" 2>&1
    EXIT=$?
    DUR=$(( $(date +%s) - START ))
    log "[smoke #$N] DONE exit=$EXIT dur=${DUR}s"
    stop_unless_finished smoke "$EXIT"
    N=$((N+1))
done

log "=== auto_weekend complete at $(date -Iseconds) ==="
log "plans=${PLANS[*]} smoke_rounds=$((N-1))"
echo "DONE plans=${PLANS[*]} smoke=$((N-1))" > /tmp/pim-check-weekend-done.flag
log "Final flag: /tmp/pim-check-weekend-done.flag"

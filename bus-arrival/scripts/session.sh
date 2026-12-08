#!/usr/bin/env bash
# 퇴근 시간대 장기 수집 세션 (bus_arrival.yml 에서 실행).
#
# 코드는 main 브랜치에, 수집 결과는 data 브랜치(BUS_DATA_REPO)에만 커밋한다.
# GitHub Pages 를 data 브랜치에서 내면 zzskm.github.io/feeds/bus-arrival/... 로 배포된다.
#
# 환경변수
#   BUS_DATA_REPO        data 브랜치가 체크아웃된 경로 (기본: .)
#   BUS_DATA_REL         BUS_DATA_REPO 안의 데이터 폴더 경로 (기본: bus-arrival)
#   BUS_SESSION_MINUTES  세션 최대 길이(분, 기본 330 · 잡 타임아웃 안쪽으로 제한)
#   BUS_PUBLISH_SECONDS  커밋 주기(초, 기본 300)
#   BUS_WINDOW           수집 시간대 (scrape.py 가 읽음, 기본 16:00-22:00)
#   BUS_MAX_CONNECT_TIMEOUTS  연속 연결 시간 초과 후 runner 교체 (기본 8회)
set -uo pipefail

CODE_BASE=bus-arrival
DATA_REPO=${BUS_DATA_REPO:-.}
DATA_REL=${BUS_DATA_REL:-bus-arrival}
DATA_BASE="$DATA_REPO/$DATA_REL"

publish() {
  python "$CODE_BASE/scripts/build_summary.py" \
    --predict "$DATA_BASE/predict_log.csv" \
    --arrival "$DATA_BASE/arrival_log.csv" \
    --output "$DATA_BASE/summary.json" \
    --pass-log "$DATA_BASE/route_pass_log.csv" || return 1
  python "$CODE_BASE/scripts/analyze_related_routes.py" \
    --signals "$DATA_BASE/route_signal_log.csv" \
    --arrival "$DATA_BASE/arrival_log.csv" \
    --output "$DATA_BASE/reports/related-routes.json" || return 1
  python "$CODE_BASE/scripts/analyze_route_signals_v2.py" \
    --signals "$DATA_BASE/route_signal_log.csv" \
    --predictions "$DATA_BASE/predict_log.csv" \
    --arrivals "$DATA_BASE/arrival_log.csv" \
    --output "$DATA_BASE/reports/route-study-v2.json" || return 1
  python "$CODE_BASE/scripts/prepare_publish.py" "$DATA_BASE/status.json" || return 1
  # 2: 게시 전 검사 실패 — status 가 잘못 기록된 경우라 같은 파일로 재시도해도 소용없다 (main 이 다시 조회한다)
  python "$CODE_BASE/scripts/verify_runtime.py" --base "$DATA_BASE" || return 2
  # 오래된 체크아웃이 최신 로그를 덮어쓴 경우(행 수 감소)에는 커밋하지 않고 세션을 실패시킨다
  if ! python "$CODE_BASE/scripts/guard_rows.py" --repo "$DATA_REPO" "$DATA_REL"; then
    exit 1
  fi
  git -C "$DATA_REPO" add "$DATA_REL/" || return 1
  if ! git -C "$DATA_REPO" diff --cached --quiet; then
    git -C "$DATA_REPO" commit -q -m "bus: $(date -u +%Y-%m-%dT%H:%M)Z" || return 1
  fi
  local attempt ahead
  for attempt in 1 2 3; do
    ahead=$(git -C "$DATA_REPO" rev-list --count '@{u}..HEAD') || return 1
    [[ $ahead -eq 0 ]] && return 0
    if git -C "$DATA_REPO" -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=30 pull -q --rebase \
      && git -C "$DATA_REPO" -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=30 push -q; then
      return 0
    fi
    git -C "$DATA_REPO" rebase --abort 2>/dev/null || true
    sleep $(( attempt * 3 ))
  done
  echo "::warning::push 실패 — 다음 주기에 다시 시도합니다"
  return 1
}

main() {
  local session_minutes=${BUS_SESSION_MINUTES:-330}
  local publish_seconds=${BUS_PUBLISH_SECONDS:-300}
  (( session_minutes > 340 )) && session_minutes=340
  local deadline=$(( $(date +%s) + session_minutes * 60 ))
  local collected=0

  # 대기열에서 오래 기다린 run 은 오래된 커밋을 체크아웃했을 수 있으므로 시작 시 data 브랜치를 최신으로 맞춘다
  if ! git -C "$DATA_REPO" -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=30 pull -q --rebase --autostash; then
    echo "::error::최신 data 브랜치 동기화 실패 — 오래된 상태로 수집하지 않습니다"
    return 1
  fi
  # Keep the streak across scraper processes, but never inherit another runner's streak.
  BUS_SESSION_ID=$(python -c 'import uuid; print(uuid.uuid4().hex)') || return 1
  export BUS_SESSION_ID

  while :; do
    local remaining gate reason wait_s
    remaining=$(( deadline - $(date +%s) ))
    (( remaining > 0 )) || break

    if ! gate=$(python "$CODE_BASE/scripts/scrape.py" \
      --output-csv "$DATA_BASE/arrival_log.csv" \
      --status-json "$DATA_BASE/status.json" \
      --gate-only); then
      echo "::error::게이트 판정 실패"
      break
    fi
    reason=$(sed -n 's/^reason=//p' <<<"$gate")
    wait_s=$(sed -n 's/^wait_seconds=//p' <<<"$gate")
    echo "gate: reason=$reason wait_seconds=$wait_s remaining=${remaining}s"

    if [[ $reason == before_window ]]; then
      (( wait_s + 1 < remaining )) || break
      sleep $(( wait_s + 1 ))
      continue
    fi
    [[ $reason == ok ]] || break

    # Build calibration before the first poll.
    python "$CODE_BASE/scripts/build_summary.py" \
      --predict "$DATA_BASE/predict_log.csv" \
      --arrival "$DATA_BASE/arrival_log.csv" \
      --output "$DATA_BASE/summary.json" \
      --pass-log "$DATA_BASE/route_pass_log.csv" || return 1
    local scrape_result=0
    python "$CODE_BASE/scripts/scrape.py" \
      --output-csv "$DATA_BASE/arrival_log.csv" \
      --status-json "$DATA_BASE/status.json" \
      --exit-on-change \
      --run-seconds $(( remaining < publish_seconds ? remaining : publish_seconds )) \
      || scrape_result=$?
    if (( scrape_result != 0 && scrape_result != 75 )); then
      echo "::warning::scraper 비정상 종료 (exit $scrape_result)"
    fi
    collected=1
    local failures=0 publish_code
    until publish; do
      publish_code=$?
      failures=$(( failures + 1 ))
      if (( failures >= 3 )); then
        echo "::error::게시 반복 실패 — 보존용 artifact 확인 필요"
        return 1
      fi
      if (( publish_code == 2 )); then
        echo "::warning::게시 전 검사 실패 — 다시 조회한 뒤 재시도합니다 ($failures/3)"
        python "$CODE_BASE/scripts/scrape.py" \
          --output-csv "$DATA_BASE/arrival_log.csv" \
          --status-json "$DATA_BASE/status.json" \
          --max-polls 1 || true
      else
        sleep 15
      fi
    done
    if (( scrape_result == 75 )); then
      echo "::error::연속 API 연결 시간 초과 — 기록 게시 완료, 다음 실행에 수집을 넘깁니다"
      return 75
    fi
  done

  if (( collected == 0 )); then
    echo "수집 없음 (reason=${reason:-none})"
  fi
}

main "$@"

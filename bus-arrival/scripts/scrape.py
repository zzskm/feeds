#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GBIS 버스 도착 로그 수집기 — 유라코퍼레이션.SK케미칼(07511) × 3100번

공공데이터포털 '경기도_버스도착정보 조회' (getBusArrivalItemv2 / getBusArrivalListv2)
- BUS_PRIMARY_MODE=station-list 선택 시 07511 전체 노선 1회 조회, 3100번만 기존 추적에 반영
- 나머지 노선은 route_signal_log.csv 로 관측. 3100번 알림 보정에는 아직 사용하지 않음
- 유라코퍼레이션 + 성남시청전면 동시 조회
- --gbis-web (BUS_GBIS_WEB=1): GBIS 웹 노선 화면의 3100 전 차량 위치를 route_position_log.csv 에,
  07511/06004 도달 구간을 route_pass_log.csv 에 기록 (관측 전용, 인증키·호출 한도 미사용)
- --sources (BUS_SOURCES): 도착 정보 출처 교대 조회. official(공식 API)·gbis_web·kakao·naver 를 섞은 순서로
  매 조회 하나씩 쓰고, 실패하면 같은 조회 안에서 나머지로 넘어간다 (source_rotation.py, reports/SOURCES.md).
  predict_log.csv 의 source 열에 출처를 남기며, 안전 모델 보정은 official 행만 쓴다.
- 평일 퇴근 시간대(기본 KST 16:00~23:00)에만 수집
- 차량 ID 매칭으로 도착 판정 (다른 차량으로 교체 / 후속 차량 없이 사라짐 모두 감지)
- 실행 간 상태 저장 (tracker_state.json) — 짧은 수집 구간을 이어 붙여도 추적이 끊기지 않음
- 일일 호출 상한 관리

이탈 사유 (arrival_log.csv):
  observed_arrival  — stateCd=1 또는 마지막 예측 60초 이하 (실제 도착 확인)
  estimated_arrival — 마지막 예측 90초 이하, 또는 1정거장 전에서 사라지거나 교체됨 (도착 추정)
  vehicle_changed   — 다른 차량으로 교체 (마지막 예측이 멀었음)
  vanished          — 후속 차량 없이 사라짐 (마지막 예측이 멀었음)
  data_gap          — API 연속 2회 이상 실패 후 차량 변경
  service_end       — flag=STOP 확인
  stale             — 수집 공백(20분 초과)으로 추적 중단
est_arrival_ts 는 min(처음 안 보인 시각, 마지막 관측 시각 + 마지막 예측초) 로 추정한다.
  (3100번은 1정거장 전에서 예측초가 150~200초에 멈춘 채 통과해 사라지는 경우가 많다)
"""

import argparse
import csv
import datetime as dt
import json
import logging
import os
import time
import sys
import uuid
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from safety_model import safety_prediction, timestamp, model_for_day, publication_decision
from station_signals import fetch_station_list, signal_rows
from gbis_web import fetch_route_positions, position_rows, detect_passes, fetch_station_info
import kakao_stop
import naver_stop
import source_rotation
import random
import xml.etree.ElementTree as ET

import httpx


KST = dt.timezone(dt.timedelta(hours=9))

# 유라코퍼레이션.SK케미칼 (정류소번호 7511)
STATION_ID = 206000565
# 성남시청전면 (ARS/모바일 정류소번호 06004)
SECONDARY_MOBILE_NO = "06004"

TARGET_ROUTE_ID = 204000170
STA_ORDER = 6
STA_ORDER_SECONDARY = 12

# 수집 시간대 (KST, 평일). 퇴근 시간대 기준. 22~23시는 21:40 이후 첫 운행을 보려고 2026-12-09에 넣었다.
COLLECT_WINDOW = "16:00-23:00"

ARRIVAL_BASE = "https://apis.data.go.kr/6410000/busarrivalservice/v2"
USER_AGENT = "Mozilla/5.0 (compatible; bus-arrival-log/1.0)"
STATE_MAX_AGE_SECONDS = 20 * 60
# 추적 중이던 차량이 사라졌을 때: 마지막 예측이 이 이하면 즉시 도착으로 확정,
# 아니면 일시적 누락일 수 있으므로 연속 VANISH_CONFIRM_POLLS 회 안 보이면 확정한다.
NEAR_ARRIVAL_SEC = 180
VANISH_CONFIRM_POLLS = 2
# GBIS resultCode 4: 결과 없음 (운행 차량 없음)
RESULT_NO_DATA = "4"
# 버스가 없을 때의 조회 간격(초). GBIS 는 약 2분마다 갱신되므로 정보 손실이 거의 없다.
IDLE_INTERVAL_SEC = 120
# The session publishes saved observations before releasing this runner.
ROTATE_RUNNER_EXIT_CODE = 75
# GBIS 웹이 연속으로 실패하면 잠시 쉰다 (조회 지연과 상대 서버 부담을 줄인다)
GBIS_WEB_BACKOFF_FAILS = 3
GBIS_WEB_BACKOFF_SEC = 600
# 교대 조회 출처 선택용 난수 (테스트에서 고정값으로 바꾼다)
RNG = random.Random()
# 도착 처리한 차량을 대체 출처가 이 시간 안에 다시 보여주면 같은 운행으로 보고 건너뛴다
RECENT_CLOSED_SEC = 600

HOLIDAYS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "holidays.json")


def load_holidays(path: str = HOLIDAYS_PATH) -> tuple[set[str], set[int]]:
    """수집하지 않는 휴일 목록(holidays.json)과 그 목록이 다루는 연도를 읽는다."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return set(data.get("dates", {})), {int(y) for y in data.get("years", [])}
    except (OSError, ValueError) as e:
        logging.warning("holidays.json 을 읽지 못했습니다: %s", type(e).__name__)
        return set(), set()


HOLIDAYS, HOLIDAY_YEARS = load_holidays()

TRACK_DEFAULTS = {
    "cur_vid": None,
    "cur_plate": "",
    "first_seen": None,
    "last_seen": None,
    "min_predict": 99999,
    "max_predict": -1,
    "samples": 0,
    "last_predict": None,
    "last_state_cd": None,
    "miss_count": 0,
    "last_location": None,
    "first_miss_ts": None,
    "near_stall_since": None,
    "near_stall_predict": None,
}


def kst_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).astimezone(KST).replace(microsecond=0)


def kst_iso() -> str:
    return kst_now().isoformat()


def get_service_key() -> str:
    key = os.getenv("BUS_SERVICE_KEY") or os.getenv("SERVICE_KEY")
    if not key:
        raise RuntimeError("BUS_SERVICE_KEY 환경변수가 없습니다.")
    return key


def xml_text(node, tag: str, default: str = "") -> str:
    el = node.find(tag)
    if el is None:
        return default
    txt = el.text.strip() if el.text else ""
    return txt if txt else default


def no_bus_info(flag: str = "") -> dict:
    return {
        "veh_id": None, "plate_no": "", "predict_min": None, "predict_sec": None,
        "location_no": None, "remain_seat": None, "state_cd": None, "flag": flag,
        "station_nm": "", "next_veh_id": None, "next_plate_no": "",
        "next_predict_min": None, "next_predict_sec": None, "next_remain_seat": None,
    }


def fetch_arrival(service_key: str, station_id: int, route_id: int, sta_order: int,
                  *, diagnostics: dict | None = None) -> dict | None:
    # Public status contains only controlled error types/codes, never URLs,
    # exception messages or response bodies (which can include serviceKey).
    detail = diagnostics if diagnostics is not None else {}
    detail.clear()

    def failed(kind, **codes):
        detail.update(kind=kind, **codes)
        logging.warning("API 실패 station=%d detail=%s", station_id, json.dumps(detail))
        return None

    params = {
        "serviceKey": service_key,
        "stationId": str(station_id),
        "routeId": str(route_id),
        "staOrder": str(sta_order),
        "format": "xml",
    }
    try:
        r = httpx.get(f"{ARRIVAL_BASE}/getBusArrivalItemv2",
                      params=params, headers={"User-Agent": USER_AGENT}, timeout=15)
        try:
            root = ET.fromstring(r.text)
        except ET.ParseError:
            r.raise_for_status()
            return failed("invalid_response")
        # Gateway errors often use HTTP 403. Preserve their numeric reason.
        codes = {}
        for field, tag in (("result_code", "resultCode"), ("gateway_code", "returnReasonCode")):
            value = xml_text(root, ".//" + tag)
            if value.isascii() and value.isdigit() and len(value) <= 3:
                codes[field] = value
        if not r.is_success:
            return failed("http_error", http_status=r.status_code, **codes)
        if "gateway_code" in codes:
            return failed("gateway_error", **codes)
        code = xml_text(root, ".//resultCode")
        if code == RESULT_NO_DATA:
            return no_bus_info()
        if code != "0":
            return failed("api_response_error", **codes)
        n = root.find(".//busArrivalItem")
        if n is None:
            return no_bus_info()

        def ti(tag: str):
            v = xml_text(n, tag)
            return int(v) if v.lstrip("-").isdigit() else None

        return {
            "veh_id": ti("vehId1"),
            "plate_no": xml_text(n, "plateNo1"),
            "predict_min": ti("predictTime1"),
            "predict_sec": ti("predictTimeSec1"),
            "location_no": ti("locationNo1"),
            "remain_seat": ti("remainSeatCnt1"),
            "state_cd": ti("stateCd1"),
            "flag": xml_text(n, "flag"),
            "station_nm": xml_text(n, "stationNm1"),
            "next_veh_id": ti("vehId2"),
            "next_plate_no": xml_text(n, "plateNo2"),
            "next_predict_min": ti("predictTime2"),
            "next_predict_sec": ti("predictTimeSec2"),
            "next_remain_seat": ti("remainSeatCnt2"),
        }
    except httpx.TimeoutException as e:
        phase = "connect" if isinstance(e, httpx.ConnectTimeout) else "read" if isinstance(e, httpx.ReadTimeout) else "other"
        return failed("timeout", phase=phase)
    except httpx.HTTPStatusError as e:
        return failed("http_error", http_status=e.response.status_code)
    except httpx.RequestError:
        return failed("connection_error")
    except Exception:
        return failed("unexpected_error")


def resolve_station_id(service_key: str, route_id: int, mobile_no: str, station_seq: int) -> int | None:
    """노선 경유정류장 목록에서 ARS 번호를 공식 stationId로 변환한다."""
    params = {"serviceKey": service_key, "routeId": str(route_id), "format": "xml"}
    try:
        r = httpx.get(
            "https://apis.data.go.kr/6410000/busrouteservice/v2/getBusRouteStationListv2",
            params=params, headers={"User-Agent": USER_AGENT}, timeout=15,
        )
        r.raise_for_status()
        root = ET.fromstring(r.text)
        target = mobile_no.lstrip("0") or "0"
        for node in root.findall(".//busRouteStationList"):
            mobile = xml_text(node, "mobileNo").lstrip("0") or "0"
            seq = xml_text(node, "stationSeq")
            if mobile == target and seq == str(station_seq):
                station_id = xml_text(node, "stationId")
                if station_id.isdigit():
                    return int(station_id)
    except Exception as e:
        logging.warning("2차 정류장 stationId 해석 실패: %s", type(e).__name__)
    return None


def append_csv(path: str, row: dict):
    """행을 추가한다. 기존 헤더에 없는 컬럼이 생기면 파일 헤더를 확장해 다시 쓴다."""
    fields = list(row.keys())
    header = []
    if os.path.exists(path) and os.path.getsize(path) > 0:
        with open(path, newline="", encoding="utf-8") as f:
            header = next(csv.reader(f), [])
    if header:
        missing = [k for k in fields if k not in header]
        if missing:
            with open(path, newline="", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            header = header + missing
            tmp = path + ".tmp"
            with open(tmp, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=header, restval="")
                w.writeheader()
                w.writerows(rows)
            os.replace(tmp, path)
        fields = header
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, restval="")
        if not header:
            w.writeheader()
        w.writerow(row)


def save_state(path: str, state: dict):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, default=str)
    os.replace(tmp, path)


def load_state(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def parse_ts(value) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def parse_window(window: str) -> tuple[int, int]:
    """'16:00-22:00' → (시작 초, 종료 초). 종료는 24:00까지 허용."""
    def seconds(part: str) -> int:
        h, m = part.strip().split(":")
        return int(h) * 3600 + int(m) * 60
    start, end = window.split("-")
    return seconds(start), seconds(end)


def in_window(now: dt.datetime, window: str) -> bool:
    start, end = parse_window(window)
    sec = now.hour * 3600 + now.minute * 60 + now.second
    return start <= sec < end


def gate_decision(now: dt.datetime, window: str = COLLECT_WINDOW,
                  daily_calls: int = 0, max_daily_calls: int = 900) -> dict:
    """수집 여부 판정. before_window 이면 wait_seconds 뒤 시작할 수 있다."""
    if now.isoweekday() > 5:
        return {"skip": True, "reason": "weekend", "wait_seconds": 0}
    if HOLIDAY_YEARS and now.year not in HOLIDAY_YEARS:
        logging.warning("holidays.json 에 %d 년 휴일이 없습니다. 휴일에도 수집합니다.", now.year)
    if now.strftime("%Y-%m-%d") in HOLIDAYS:
        return {"skip": True, "reason": "holiday", "wait_seconds": 0}
    start, end = parse_window(window)
    sec = now.hour * 3600 + now.minute * 60 + now.second
    if sec < start:
        return {"skip": True, "reason": "before_window", "wait_seconds": start - sec}
    if sec >= end:
        return {"skip": True, "reason": "after_window", "wait_seconds": 0}
    if daily_calls >= max_daily_calls:
        return {"skip": True, "reason": "quota", "wait_seconds": 0}
    return {"skip": False, "reason": "ok", "wait_seconds": 0}


def gate_check(args: argparse.Namespace) -> bool:
    """True면 수집을 건너뜀 (주말/공휴일/시간대 밖/호출 상한)."""
    now = kst_now()
    state = load_state(os.path.join(os.path.dirname(args.output_csv), "tracker_state.json"))
    daily_calls = state.get("daily_calls", 0) if state.get("date") == now.strftime("%Y-%m-%d") else 0
    decision = gate_decision(now, args.window, daily_calls, args.max_daily_calls)
    print(f"skip={str(decision['skip']).lower()}")
    print(f"reason={decision['reason']}")
    print(f"wait_seconds={decision['wait_seconds']}")
    return decision["skip"]


def _classify_departure(consec_fail: int, last_flag: str,
                        last_predict: int | None, last_state_cd: int | None,
                        vanished: bool = False, last_location: int | None = None) -> str:
    if consec_fail >= 2:
        return "data_gap"
    if last_state_cd == 1 or (last_predict is not None and last_predict <= 60):
        return "observed_arrival"
    if last_predict is not None and last_predict <= 90:
        return "estimated_arrival"
    # 1정거장 전에서 사라지거나 다른 차량으로 바뀜 = 정류장 통과
    # (마지막 구간 예측초는 갱신이 늦어 신뢰하지 않는다)
    if last_location is not None and last_location <= 1:
        return "estimated_arrival"
    if last_flag == "STOP":
        return "service_end"
    return "vanished" if vanished else "vehicle_changed"


def arrival_confidence(info: dict, predict: int | None) -> str:
    if info.get("state_cd") == 1:
        return "high"
    if predict is not None and predict <= 60:
        return "medium"
    if predict is not None:
        return "low"
    return "unknown"


def estimate_arrival(state: dict, ts: dt.datetime) -> str:
    last_seen = parse_ts(state.get("last_seen"))
    if last_seen is None or state.get("last_predict") is None:
        return ""
    est = last_seen + dt.timedelta(seconds=state["last_predict"])
    # 버스는 마지막 관측과 처음 안 보인 시각 사이에 지나갔다
    gone = parse_ts(state.get("first_miss_ts")) or ts
    return min(est, gone).isoformat()


def close_track(state: dict, arrival_path: str, ts: dt.datetime, reason: str):
    """추적 중인 차량을 arrival_log 에 기록하고 추적 상태를 비운다."""
    if state.get("cur_vid") is not None and state.get("samples", 0) > 0:
        min_predict = state.get("min_predict", 99999)
        max_predict = state.get("max_predict", -1)
        append_csv(arrival_path, {
            "ts_kst": ts.isoformat(),
            "vehId": state["cur_vid"],
            "plateNo": state.get("cur_plate", ""),
            "first_seen_ts": state.get("first_seen") or "",
            "last_seen_ts": state.get("last_seen") or "",
            "min_predict_sec": min_predict if min_predict < 99999 else "",
            "max_predict_sec": max_predict if max_predict >= 0 else "",
            "samples": state["samples"],
            "departure_reason": reason,
            "last_predict_sec": state.get("last_predict") if state.get("last_predict") is not None else "",
            "est_arrival_ts": estimate_arrival(state, ts),
            # Additive fields: the legacy observed_arrival name is not measured ground truth.
            "arrival_evidence": "api_state_signal" if state.get("last_state_cd") == 1 else "prediction_and_disappearance",
            "arrival_lower_ts": ((parse_ts(state.get("last_seen")) - dt.timedelta(seconds=60)).isoformat()
                                 if state.get("last_state_cd") == 1 and parse_ts(state.get("last_seen"))
                                 else state.get("last_seen") or ""),
            "arrival_upper_ts": (state.get("last_seen") if state.get("last_state_cd") == 1
                                 else state.get("first_miss_ts") or ts.isoformat()),
            "first_missing_ts": state.get("first_miss_ts") or ts.isoformat(),
            "last_state_cd": state.get("last_state_cd"),
            "last_location_no": state.get("last_location"),
        })
        logging.info("이탈: vehId=%s plate=%s reason=%s last_predict=%ss",
                     state["cur_vid"], state.get("cur_plate", ""), reason,
                     state.get("last_predict") if state.get("last_predict") is not None else "?")
    state.update(TRACK_DEFAULTS)


def observe(state: dict, info: dict, ts: dt.datetime, arrival_path: str, stall_signal: bool = True):
    """정상 응답 1건을 추적 상태에 반영한다. (실패 응답은 호출 측에서 처리)

    stall_signal=False(공식 API 외 출처)면 1정거장 전 예측 멈춤 감지를 바꾸지 않는다. 멈춤은 공식 예측초가
    150~200초에 머무는 현상이라, 분 단위(GBIS 웹)나 따로 계산한 값(네이버)이 끼면 감지가 매번 초기화된다.
    """
    previous_failures = state.get("consec_fail", 0)
    state["consec_fail"] = 0
    state["last_success"] = ts.isoformat()
    vid = info["veh_id"] or None
    predict = info["predict_sec"]
    flag = info["flag"]

    if vid is None:
        # 추적하던 버스가 후속 차량 없이 사라짐: 가까웠으면(예측 임박 또는 1정거장 전) 즉시,
        # 멀었으면 일시적 누락일 수 있어 연속 누락 시 확정한다
        if state.get("cur_vid") is not None:
            state["miss_count"] = state.get("miss_count", 0) + 1
            state["first_miss_ts"] = state.get("first_miss_ts") or ts.isoformat()
            last_predict = state.get("last_predict")
            last_location = state.get("last_location")
            near = ((last_predict is not None and last_predict <= NEAR_ARRIVAL_SEC)
                    or (last_location is not None and last_location <= 1))
            if near or state["miss_count"] >= VANISH_CONFIRM_POLLS or flag == "STOP":
                close_track(state, arrival_path, ts, _classify_departure(
                    previous_failures, flag, last_predict, state.get("last_state_cd"),
                    vanished=True, last_location=last_location))
        state["last_flag"] = flag
        return

    if vid != state.get("cur_vid"):
        if state.get("cur_vid") is not None:
            close_track(state, arrival_path, ts, _classify_departure(
                previous_failures, flag, state.get("last_predict"), state.get("last_state_cd"),
                last_location=state.get("last_location")))
        state.update({
            "cur_vid": vid,
            "cur_plate": info["plate_no"],
            "first_seen": ts.isoformat(),
            "min_predict": predict if predict is not None else 99999,
            "max_predict": predict if predict is not None else -1,
            "samples": 0,
        })
    elif predict is not None:
        state["min_predict"] = min(state.get("min_predict", 99999), predict)
        state["max_predict"] = max(state.get("max_predict", -1), predict)

    near = info.get("location_no") is not None and info["location_no"] <= 1 and predict is not None and 150 <= predict <= 200
    anchor = state.get("near_stall_predict")
    if not stall_signal:
        pass
    elif near:
        if state.get("near_stall_since") is None or anchor is None or abs(predict - anchor) > 15:
            state["near_stall_since"] = ts.isoformat()
            state["near_stall_predict"] = predict
    else:
        state["near_stall_since"] = None
        state["near_stall_predict"] = None
    state["last_seen"] = ts.isoformat()
    state["samples"] = state.get("samples", 0) + 1
    state["last_predict"] = predict
    state["last_state_cd"] = info["state_cd"]
    state["last_location"] = info["location_no"]
    state["miss_count"] = 0
    state["first_miss_ts"] = None
    state["last_flag"] = flag


def poll_gbis_web(state: dict, ts: dt.datetime, route_id: int, target_ids: list,
                  position_path: str, pass_path: str, min_gap_sec: int = 0) -> dict:
    """GBIS 웹 노선 위치 1회 수집. 결과는 status 용 요약이며 기본 추적·호출 한도와 무관하다."""
    web = state.setdefault("gbis_web", {})
    if web.get("date") != ts.strftime("%Y-%m-%d"):
        web.update(date=ts.strftime("%Y-%m-%d"), calls=0)
    skip_until = parse_ts(web.get("skip_until"))
    if skip_until and ts < skip_until:
        return {"ok": False, "skipped": "backoff", "retry_after": web["skip_until"],
                "consec_fail": web.get("consec_fail", 0), "calls": web["calls"],
                "last_success": web.get("last_success")}
    last_call = parse_ts(web.get("last_call"))
    if min_gap_sec and last_call and 0 <= (ts - last_call).total_seconds() < min_gap_sec:
        # 조회 간격이 짧아도 노선 위치는 min_gap_sec 마다 한 번만 읽는다 (상대 서버 부담)
        return {"ok": web.get("consec_fail", 0) == 0, "skipped": "min_gap", "calls": web["calls"],
                "consec_fail": web.get("consec_fail", 0), "last_success": web.get("last_success")}
    web["last_call"] = ts.isoformat()
    detail = {}
    started = time.monotonic()
    result = fetch_route_positions(route_id, diagnostics=detail)
    latency = round(time.monotonic() - started, 3)
    # 도달 구간의 끝은 data.go.kr 조회 시각이 아니라 GBIS 응답을 받은 시각이어야 한다
    observed = kst_now()
    web["calls"] = web.get("calls", 0) + 1
    if result is None:
        web["consec_fail"] = web.get("consec_fail", 0) + 1
        if web["consec_fail"] >= GBIS_WEB_BACKOFF_FAILS:
            web["skip_until"] = (ts + dt.timedelta(seconds=GBIS_WEB_BACKOFF_SEC)).isoformat()
        return {"ok": False, "error_detail": detail, "consec_fail": web["consec_fail"],
                "calls": web["calls"], "request_duration_sec": latency,
                "last_success": web.get("last_success")}
    ts_iso = observed.isoformat()
    web.update(consec_fail=0, skip_until=None, last_success=ts_iso)
    # 노선 전 차량의 차량번호 → vehId: 카카오·네이버(차량번호만 줌) 응답을 GBIS 차량으로 잇는 데 쓴다
    plates = state.setdefault("plate_vid", {})
    for vehicle in result["vehicles"]:
        if vehicle.get("plate_no") and vehicle.get("veh_id"):
            plates[vehicle["plate_no"]] = vehicle["veh_id"]
    for row in position_rows(ts_iso, route_id, result["vehicles"]):
        append_csv(position_path, row)
    targets = {sid: result["orders"].get(sid) for sid in target_ids if sid is not None}
    events, web["positions"] = detect_passes(web.get("positions") or {}, result["vehicles"], observed, targets,
                                             route_id=route_id, max_gap_sec=STATE_MAX_AGE_SECONDS)
    for event in events:
        append_csv(pass_path, event)
        logging.info("GBIS 웹 도달: vehId=%s station=%s (%s ~ %s)", event["veh_id"], event["station_id"],
                     event["lower_ts"], event["upper_ts"])
    summary = {"ok": True, "vehicles": len(result["vehicles"]), "waiting_vehicles": result["waiting_count"],
               "passes": len(events), "calls": web["calls"], "request_duration_sec": latency,
               "last_success": ts_iso}
    missing = [sid for sid, order in targets.items() if order is None]
    if missing:
        summary["targets_not_on_route"] = missing
    return summary


def poll_official(service_key: str, state: dict, route_id: int, sta_order: int,
                  args: argparse.Namespace) -> dict:
    """공식 API(data.go.kr) 1차 정류장 조회. 목록 → (차량 소실 재확인 | 오류 시 항목 폴백) 규칙을 따른다."""
    api_error_detail, station_list_error = {}, {}
    route_rows = None
    calls = 1
    mode = "item"
    if args.primary_mode == "station-list":
        batch = fetch_station_list(service_key, STATION_ID, route_id, sta_order,
                                   diagnostics=station_list_error)
        if batch is not None:
            info = batch["info"]
            route_rows = batch["routes"]
            mode = "station_list"
            # 목록 API가 대상 차량을 갑자기 빠뜨려도 도착 확정하지 않는다.
            # 기존 추적 차량 소실 직전에만 항목조회로 재확인한다.
            if (info["veh_id"] is None and state.get("cur_vid") is not None
                    and state["daily_calls"] + 1 < args.max_daily_calls):
                calls += 1
                mode = "station_list_confirmed"
                info = fetch_arrival(service_key, STATION_ID, route_id, sta_order,
                                     diagnostics=api_error_detail)
        elif state["daily_calls"] + 1 < args.max_daily_calls:
            # 목록이 정상이라면 추가 호출은 없다. 오류 때만 기존 노선 API로 폴백한다.
            calls += 1
            mode = "item_fallback"
            info = fetch_arrival(service_key, STATION_ID, route_id, sta_order,
                                 diagnostics=api_error_detail)
        else:
            mode = "station_list_error"
            api_error_detail = station_list_error
            info = None
    else:
        info = fetch_arrival(service_key, STATION_ID, route_id, sta_order,
                             diagnostics=api_error_detail)
    return {"info": info, "route_rows": route_rows, "calls": calls, "mode": mode,
            "api_error_detail": api_error_detail, "station_list_error": station_list_error}


def plate_map(state: dict, predict_path: str) -> dict:
    """차량번호 → GBIS vehId (tracker_state 에 보관). 지난 기록은 run_loop 시작 때 seed_plates 로 합친다."""
    plates = state.get("plate_vid")
    if not isinstance(plates, dict):
        plates = state["plate_vid"] = {}
    return plates


def seed_plates(state: dict, predict_path: str):
    """predict_log 의 공식·GBIS 웹 관측을 차량번호 표 밑에 깐다 (이번 세션에서 배운 값이 우선)."""
    learned = state.get("plate_vid") if isinstance(state.get("plate_vid"), dict) else {}
    state["plate_vid"] = {**kakao_stop.load_plate_map(predict_path), **learned}


def without_recent(info: dict, recent: dict, ts: dt.datetime) -> dict:
    """대체 출처가 방금 도착 처리한 차량을 아직 보여주면 그 차량을 건너뛴다 (출처마다 갱신이 늦다).

    다음 차량이 있으면 첫 차량으로 올리고, 없으면 버스 없음으로 본다. 공식 API 응답에는 쓰지 않는다
    (공식의 짧은 재등장은 기존처럼 추적을 다시 열고 모델이 quick_reappearance 로 걸러낸다).
    """
    def fresh(vid):
        closed = parse_ts(recent.get(str(vid))) if vid else None
        return closed is None or not 0 <= (ts - closed).total_seconds() <= RECENT_CLOSED_SEC
    if info["veh_id"] is None or fresh(info["veh_id"]):
        return info
    shifted = no_bus_info(info.get("flag", ""))
    if info.get("next_veh_id") and fresh(info["next_veh_id"]):
        shifted.update(veh_id=info["next_veh_id"], plate_no=info.get("next_plate_no", ""),
                       predict_min=info.get("next_predict_min"), predict_sec=info.get("next_predict_sec"),
                       remain_seat=info.get("next_remain_seat"))
    return shifted


def poll_alternate(name: str, state: dict, route_id: int, sta_order: int, predict_path: str,
                   detail: dict) -> dict | None:
    """공식 API 외 출처 1회 조회. 공식 항목 조회와 같은 info dict, 실패면 None."""
    if name == "gbis_web":
        return fetch_station_info(STATION_ID, route_id, sta_order, diagnostics=detail)
    if name == "kakao":
        result = kakao_stop.fetch_info(plate_map(state, predict_path), diagnostics=detail)
    elif name == "naver":
        result = naver_stop.fetch_info(plate_map(state, predict_path), diagnostics=detail)
    else:
        raise ValueError(name)
    return result["info"] if result is not None else None


def run_loop(args: argparse.Namespace):
    service_key = get_service_key()
    route_id = args.route_id or TARGET_ROUTE_ID
    sta_order = args.sta_order
    secondary_station_id = args.secondary_station_id
    sta_order_secondary = args.sta_order_secondary
    if secondary_station_id is None:
        secondary_station_id = resolve_station_id(
            service_key, route_id, args.secondary_mobile_no, sta_order_secondary
        )
    if secondary_station_id is None:
        logging.warning("성남시청전면(%s) stationId를 찾지 못해 2차 조회를 건너뜁니다.",
                        args.secondary_mobile_no)

    base_dir = os.path.dirname(args.output_csv)
    state_path = os.path.join(base_dir, "tracker_state.json")
    predict_path = os.path.join(base_dir, "predict_log.csv")
    arrival_path = args.output_csv
    segment_path = os.path.join(base_dir, "segment_log.csv")
    signal_path = os.path.join(base_dir, "route_signal_log.csv")
    position_path = os.path.join(base_dir, "route_position_log.csv")
    pass_path = os.path.join(base_dir, "route_pass_log.csv")
    status_path = args.status_json

    state = load_state(state_path)
    summary = load_state(os.path.join(base_dir, "summary.json"))
    model = model_for_day(summary.get("safety_model"), kst_now().date().isoformat())
    for key, value in TRACK_DEFAULTS.items():
        state.setdefault(key, value)

    now = kst_now()
    today_str = now.strftime("%Y-%m-%d")
    if state.get("date") != today_str:
        state["daily_calls"] = 0
    state["date"] = today_str
    state.setdefault("daily_calls", 0)

    # 수집 공백 뒤: 추적 중이던 차량은 버리지 않고 stale 로 기록한다
    state_reset = False
    last_activity = parse_ts(state.get("last_poll")) or parse_ts(state.get("last_seen"))
    if last_activity and (now - last_activity).total_seconds() > STATE_MAX_AGE_SECONDS:
        close_track(state, arrival_path, now, "stale")
        state["consec_fail"] = 0
        state_reset = True
    state.setdefault("consec_fail", 0)
    connection_health = state.get("connection_health", {})
    if connection_health.get("session_id") != args.session_id or state_reset:
        connection_health = {"session_id": args.session_id, "consecutive_timeouts": 0}
    state["connection_health"] = connection_health

    logging.info("시작: routeId=%d staOrder=%d (성남시청전면 %s/%d) cur_vid=%s 호출=%d/%d 시간대=%s",
                 route_id, sta_order, secondary_station_id, sta_order_secondary,
                 state["cur_vid"], state["daily_calls"], args.max_daily_calls, args.window)

    # 수집 구간을 이어 붙여 실행해도 다음 조회 시각(next_poll_ts)을 지킨다.
    # 기록이 없으면 마지막 조회 + interval 로 본다.
    last_poll = parse_ts(state.get("last_poll"))
    next_poll = parse_ts(state.get("next_poll_ts"))
    if next_poll is None and last_poll:
        next_poll = last_poll + dt.timedelta(seconds=args.interval)

    sources = list(args.sources)
    if (route_id, sta_order) != (TARGET_ROUTE_ID, STA_ORDER):
        # 카카오·네이버·GBIS 웹 정류장 조회는 07511 × 3100번(staOrder 6) 기준으로 고정돼 있다
        dropped = [name for name in sources if name != source_rotation.OFFICIAL]
        if dropped:
            logging.warning("대상 노선/순번이 기본값이 아니어서 대체 출처를 끕니다: %s", ",".join(dropped))
        sources = [source_rotation.OFFICIAL]
    if len(sources) > 1:
        logging.info("교대 조회 출처: %s", ",".join(sources))
    if {"kakao", "naver"} & set(sources):
        seed_plates(state, predict_path)

    segment_started = time.monotonic()
    deadline = time.monotonic() + args.run_seconds if args.run_seconds else None
    polls = 0
    while True:
        if next_poll is not None:
            wait = max(0.0, (next_poll - kst_now()).total_seconds())
            if deadline is not None and time.monotonic() + wait >= deadline:
                # 이번 구간에 조회가 없다. 게시 주기를 지키려고 deadline 까지 기다린 뒤 끝낸다.
                time.sleep(max(0.0, deadline - time.monotonic()))
                break
            if wait > 0:
                time.sleep(wait)

        ts = kst_now()
        ts_iso = ts.isoformat()

        if not in_window(ts, args.window):
            logging.info("수집 시간대(%s) 밖. 중지.", args.window)
            break
        if state["daily_calls"] >= args.max_daily_calls:
            logging.warning("일일 호출 상한 도달 (%d/%d). 중지.", state["daily_calls"], args.max_daily_calls)
            break

        request_started = time.monotonic()
        # 공식 API 결과 (시도하지 않은 조회에서는 비어 있다)
        api_error_detail = {}
        station_list_error = {}
        route_rows = None
        primary_calls = 0
        primary_source = None
        official_attempted = False
        info = None
        data_source = None
        vanish_candidate = None
        attempts = []
        alternate_errors = {}
        observed_at = ts
        for name in source_rotation.plan(state, sources, ts, RNG):
            attempt_started = kst_now()
            if name == source_rotation.OFFICIAL:
                official_attempted = True
                official = poll_official(service_key, state, route_id, sta_order, args)
                primary_calls += official["calls"]
                primary_source = official["mode"]
                route_rows = official["route_rows"]
                api_error_detail = official["api_error_detail"]
                station_list_error = official["station_list_error"]
                result, detail = official["info"], api_error_detail
            else:
                detail = {}
                try:
                    result = poll_alternate(name, state, route_id, sta_order, predict_path, detail)
                except Exception:  # 대체 출처의 예상 밖 오류가 수집 전체를 멈추게 하지 않는다
                    detail.clear()
                    detail["kind"] = "unexpected_error"
                    result = None
                if result is None:
                    alternate_errors[name] = dict(detail)
            source_rotation.record(state, name, ts, result is not None, detail)
            attempts.append({"source": name, "ok": result is not None,
                             **({} if result is not None else {"error": dict(detail)})})
            if result is None:
                continue
            if name in ("official", "gbis_web"):
                kakao_stop.learn_plates(plate_map(state, predict_path), result)
            if name != source_rotation.OFFICIAL:
                result = without_recent(result, state.get("recent_closed") or {}, ts)
            # 추적 중인 차량이 사라졌거나 다른 차량으로 바뀌었다는 대체 출처 응답은 다음 출처로 한 번 더
            # 확인한다 (공식 목록 API의 항목 재확인과 같은 이유: 출처 하나의 누락·지연으로 도착을 확정하지 않는다)
            if (vanish_candidate is None and name != source_rotation.OFFICIAL
                    and state.get("cur_vid") is not None and result["veh_id"] != state.get("cur_vid")):
                vanish_candidate = (name, result, attempt_started)
                continue
            info, data_source, observed_at = result, name, attempt_started
            break
        if info is None and vanish_candidate is not None:
            data_source, info, observed_at = vanish_candidate
        if data_source is not None and data_source != source_rotation.OFFICIAL:
            primary_source = data_source
        api_latency_sec = round(time.monotonic() - request_started, 3)
        api_received_ts = kst_iso()
        # 기록 시각은 자료를 받은 출처의 요청 시작 시각이다. 앞 출처가 시간 초과로 30초 넘게 걸려도
        # 늦게 받은 값을 조회 시작 시각으로 당겨 찍지 않는다. 다음 조회 예약은 조회 시작 기준이다.
        poll_started = ts
        ts = observed_at
        ts_iso = ts.isoformat()
        # 2차 정류장은 1차에 버스가 있을 때만, 1차와 같은 출처로 조회한다 (버스가 없으면 기록할 것이 없다).
        # 카카오·네이버는 2차 정류장 대상이 아니다 (성남시청전면 경로는 GBIS 웹 노선 위치가 기록한다).
        info_secondary = None
        secondary_called = False
        if info is not None and info["veh_id"] and secondary_station_id is not None:
            if (data_source == source_rotation.OFFICIAL
                    and state["daily_calls"] + primary_calls < args.max_daily_calls):
                info_secondary = fetch_arrival(service_key, secondary_station_id, route_id, sta_order_secondary)
                secondary_called = True
            elif data_source == "gbis_web":
                info_secondary = fetch_station_info(secondary_station_id, route_id, sta_order_secondary)
        state["daily_calls"] += primary_calls + (1 if secondary_called else 0)
        state["last_poll"] = ts_iso
        previous_vid = state.get("cur_vid")
        gbis_web_status = None
        if args.gbis_web:
            try:
                gbis_web_status = poll_gbis_web(state, ts, route_id, [STATION_ID, secondary_station_id],
                                                position_path, pass_path, args.gbis_web_min_gap)
            except Exception as e:  # 관측 전용 수집이 기본 수집을 멈추게 하지 않는다
                logging.warning("GBIS 웹 수집 중 오류: %s", type(e).__name__)
                gbis_web_status = {"ok": False, "error_detail": {"kind": "unexpected_error"}}

        if info is None:
            state["consec_fail"] = state.get("consec_fail", 0) + 1
            status = {
                "error": "api_error",
                "api_error_detail": api_error_detail,
                "consec_fail": state["consec_fail"],
                "last_success": state.get("last_success"),
                "state_reset": state_reset,
                "daily_calls": state["daily_calls"],
            }
            if alternate_errors:
                status["source_errors"] = alternate_errors
        else:
            vid = info["veh_id"] or None
            predict = info["predict_sec"]
            if route_rows is not None:
                for signal in signal_rows(ts_iso, STATION_ID, route_rows):
                    append_csv(signal_path, signal)

            # 예측 로깅 (유라코 기준)
            append_csv(predict_path, {
                "ts_kst": ts_iso,
                "vehId": vid,
                "plateNo": info["plate_no"],
                "predict_sec": predict,
                "remain_seat": info["remain_seat"],
                "state_cd": info["state_cd"],
                "flag": info["flag"],
                "location_no": info["location_no"],
                "source": data_source,
            })

            # 2차 정류장 보정: 같은 차량이 두 정류장 응답에 나타나는지 기록
            if info_secondary and vid and vid == info_secondary["veh_id"]:
                if info_secondary["state_cd"] == 1 or (info_secondary.get("location_no") or 0) >= 1:
                    append_csv(segment_path, {
                        "ts_kst": ts_iso,
                        "vehId": vid,
                        "from_station": STATION_ID,
                        "to_station": secondary_station_id,
                        "note": "same_veh_at_both",
                    })

            observe(state, info, ts, arrival_path, stall_signal=data_source == source_rotation.OFFICIAL)
            if previous_vid is not None and state.get("cur_vid") != previous_vid:
                recent = {}
                # closed_vid: 위의 vid(이번 응답 차량)를 덮어쓰면 버스 없음이 '차량 있음·예측 없음'으로 게시된다
                for closed_vid, when in (state.get("recent_closed") or {}).items():
                    closed = parse_ts(when)
                    if closed and 0 <= (ts - closed).total_seconds() <= RECENT_CLOSED_SEC:
                        recent[closed_vid] = when
                recent[str(previous_vid)] = ts_iso
                state["recent_closed"] = recent

            if vid is None:
                status = {
                    "error": "no_bus",
                    "secondary_station_id": secondary_station_id,
                    "secondary_mobile_no": args.secondary_mobile_no,
                    "daily_calls": state["daily_calls"],
                    "last_success": ts_iso,
                }
            else:
                status = {
                    "route_id": route_id,
                    "secondary_station_id": secondary_station_id,
                    "secondary_mobile_no": args.secondary_mobile_no,
                    "current_veh_id": vid,
                    "current_plate": info["plate_no"],
                    "first_seen_ts": state.get("first_seen"),
                    "safety": safety_prediction(model, {"ts_kst": ts_iso, "predict_sec": predict,
                                                       "location_no": info["location_no"]},
                                                 timestamp(state.get("near_stall_since"))),
                    "predict_sec": predict,
                    "location_no": info["location_no"],
                    "next_veh_id": info["next_veh_id"],
                    "next_plate_no": info["next_plate_no"],
                    "next_predict_sec": info["next_predict_sec"],
                    "remain_seat": info["remain_seat"],
                    "flag": info["flag"],
                    "tracking_samples": state["samples"],
                    "min_predict_in_track": state["min_predict"],
                    "daily_calls": state["daily_calls"],
                    "confidence": arrival_confidence(info, predict),
                    "last_success": ts_iso,
                    "state_reset": state_reset,
                }

        status["primary_source"] = primary_source
        status["data_source"] = data_source
        if len(sources) > 1:
            status["source_attempts"] = attempts
            status["sources"] = source_rotation.summary(state, sources, ts)
            if info is not None and official_attempted and api_error_detail:
                # 대체 출처로 이어 받았지만 공식 API 오류는 따로 남긴다
                status["official_error_detail"] = api_error_detail
        if gbis_web_status is not None:
            status["gbis_web"] = gbis_web_status
        if station_list_error:
            status["station_list_error_detail"] = station_list_error
        if route_rows is not None:
            status["station_route_count"] = len(route_rows)

        # Count failed polls, not HTTP attempts. Any successful primary endpoint,
        # authentication/quota error, or response timeout breaks this streak.
        connect_timeout = {"kind": "timeout", "phase": "connect"}
        connection_failed = (
            info is None and api_error_detail == connect_timeout
            and primary_source != "station_list_confirmed"
            and (not station_list_error or station_list_error == connect_timeout)
        )
        connection_health["consecutive_timeouts"] = (
            connection_health["consecutive_timeouts"] + 1 if connection_failed else 0
        )
        status["consecutive_connect_timeouts"] = connection_health["consecutive_timeouts"]
        rotate_runner = (args.max_connect_timeouts > 0
                         and connection_health["consecutive_timeouts"] >= args.max_connect_timeouts)
        if rotate_runner:
            status["recovery_action"] = "rotate_runner"

        # 추적 중(차량 있음, 소실 확인 대기, API 실패 직후)이면 촘촘히, 버스가 없으면 성기게 조회한다
        tracking = info is None or state.get("cur_vid") is not None
        interval = args.interval if tracking else args.idle_interval
        next_poll = poll_started + dt.timedelta(seconds=interval)
        state["next_poll_ts"] = next_poll.isoformat()

        publication = publication_decision(state.get("last_predict"), state.get("last_location"),
                                           status.get("safety"), ts_iso, args.urgent_predict_sec)
        urgent = state.get("cur_vid") is not None and publication['urgent_publication']
        save_state(state_path, state)
        if status_path:
            _write_status(status_path, ts_iso, {**status, "collect_window": args.window,
                                                "poll_interval_sec": interval,
                                                "api_request_started_at": poll_started.isoformat(),
                                                "api_response_received_at": api_received_ts,
                                                "api_request_duration_sec": api_latency_sec,
                                                "publish_interval_sec": (args.urgent_publish_seconds if urgent
                                                                         else args.publish_seconds),
                                                "urgent_publication": urgent,
                                                "publication_reason": publication['publication_reason'],
                                                "runtime_schema_version": 2,
                                                "model_status": model['model_status'],
                                                "model_trained_through": model.get('trained_through')})
        state_reset = False

        if rotate_runner:
            logging.error("연결 시간 초과 %d회 연속 — 상태 저장 후 다른 runner에 수집을 넘깁니다.",
                          connection_health["consecutive_timeouts"])
            return ROTATE_RUNNER_EXIT_CODE

        polls += 1
        if args.max_polls is not None and polls >= args.max_polls:
            break
        # 버스가 처음 발견되거나 추적이 끝난 순간에는 바로 게시할 수 있도록 구간을 끝낸다.
        # 임박 게시는 urgent_publish_seconds 마다: 다음 조회가 그 시각을 넘기면 이번 조회 직후 게시한다
        # (조회 간격 60초면 매 조회, 30초면 두 번에 한 번 — Pages 배포 횟수를 늘리지 않는다).
        urgent_due = urgent and (time.monotonic() - segment_started) + interval >= args.urgent_publish_seconds
        if args.exit_on_change and (state.get("cur_vid") != previous_vid or urgent_due):
            break


def _write_status(path: str, ts_iso: str, extra: dict):
    data = {"last_poll": ts_iso, "last_poll_local": str(kst_now()), **extra}
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.warning("status 기록 실패: %s", e)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument("--gate-only", action="store_true",
                   help="수집 여부만 판정하고 종료 (평일/공휴일/시간대/호출 상한)")
    p.add_argument("--route-id", type=int, default=None)
    p.add_argument("--primary-mode", choices=("item", "station-list"),
                   default=os.getenv("BUS_PRIMARY_MODE", "item"))
    p.add_argument("--sta-order", type=int, default=STA_ORDER)
    p.add_argument("--secondary-station-id", type=int,
                   default=int(os.getenv("BUS_SECONDARY_STATION_ID", "0")) or None)
    p.add_argument("--secondary-mobile-no", default=SECONDARY_MOBILE_NO)
    p.add_argument("--sta-order-secondary", type=int, default=STA_ORDER_SECONDARY)
    p.add_argument("--window", default=os.getenv("BUS_WINDOW") or COLLECT_WINDOW,
                   help="수집 시간대 (KST, HH:MM-HH:MM)")
    p.add_argument("--interval", type=int, default=int(os.getenv("BUS_INTERVAL") or 60),
                   help="추적 중(버스가 있을 때) 조회 간격(초)")
    p.add_argument("--idle-interval", type=int,
                   default=int(os.getenv("BUS_IDLE_INTERVAL") or IDLE_INTERVAL_SEC),
                   help="버스가 없을 때 조회 간격(초)")
    p.add_argument("--urgent-predict-sec", type=int, default=int(os.getenv("BUS_URGENT_PREDICT_SEC", "900")))
    p.add_argument("--gbis-web", action=argparse.BooleanOptionalAction,
                   default=os.getenv("BUS_GBIS_WEB") == "1",
                   help="GBIS 웹 노선 위치를 함께 수집 (관측 전용, 인증키·일일 호출 한도 미사용)")
    p.add_argument("--gbis-web-min-gap", type=int, default=int(os.getenv("BUS_GBIS_WEB_MIN_GAP") or 0),
                   help="GBIS 웹 노선 위치 최소 조회 간격(초, 0이면 매 조회)")
    p.add_argument("--sources", type=source_rotation.parse_sources,
                   default=source_rotation.parse_sources(os.getenv("BUS_SOURCES") or "official"),
                   help="도착 정보 출처 (쉼표 구분, 교대 조회): official,gbis_web,kakao,naver")
    p.add_argument("--publish-seconds", type=int, default=int(os.getenv("BUS_PUBLISH_SECONDS") or 300),
                   help="평상시 게시 주기(초, session.sh 와 같은 값) — status.json 표시용")
    p.add_argument("--urgent-publish-seconds", type=int,
                   default=int(os.getenv("BUS_URGENT_PUBLISH_SECONDS") or 60),
                   help="버스 임박 시 게시 주기(초)")
    p.add_argument("--exit-on-change", action="store_true",
                   help="추적 차량이 바뀌면(첫 발견/도착/교체) 구간을 끝내 즉시 게시할 수 있게 한다")
    p.add_argument("--output-csv", default=os.getenv("BUS_OUTPUT_CSV", "bus-arrival/arrival_log.csv"))
    p.add_argument("--status-json", default=os.getenv("BUS_STATUS_JSON", "bus-arrival/status.json"))
    p.add_argument("--max-polls", type=int, default=None)
    p.add_argument("--run-seconds", type=int, default=None,
                   help="이 시간(초)이 지나면 다음 조회 전에 종료")
    p.add_argument("--max-daily-calls", type=int, default=900)
    p.add_argument("--session-id", default=os.getenv("BUS_SESSION_ID") or uuid.uuid4().hex,
                   help="같은 runner의 수집 구간 사이에 연결 실패 횟수를 이어갈 세션 ID")
    p.add_argument("--max-connect-timeouts", type=int,
                   default=os.getenv("BUS_MAX_CONNECT_TIMEOUTS", "8"),
                   help="연속 연결 시간 초과 시 runner 교체 요청 (기본 8회, 0이면 비활성)")
    p.add_argument("--log-level", default=os.getenv("LOG_LEVEL", "INFO"))
    args = p.parse_args(argv)
    if args.max_connect_timeouts < 0:
        p.error("--max-connect-timeouts must be non-negative")
    return args


def main():
    args = parse_args()
    logging.basicConfig(
        level=args.log_level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    # httpx 는 INFO 로 요청 URL 전체를 남긴다. data.go.kr URL 의 serviceKey 가 URL 인코딩된 형태로
    # 공개 Actions 로그에 찍히면 secret 가림 처리를 비켜 갈 수 있으므로 경고 이상만 남긴다.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    os.makedirs(os.path.dirname(args.output_csv) or ".", exist_ok=True)

    if args.gate_only:
        gate_check(args)
        return

    try:
        return run_loop(args)
    except KeyboardInterrupt:
        logging.info("사용자 중지")


if __name__ == "__main__":
    raise SystemExit(main())


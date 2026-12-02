"""
한국 공휴일 기반 연휴 구간 계산.

공공데이터포털 API는 서비스키 발급이 필요해, 우선 정적 공휴일 목록으로 시작.
주의: get_holiday_windows()가 기본 550일(약 18개월) 앞까지 내다보므로, '다음 해' 목록은
연말이 아니라 늦어도 전전년도 6월(= 연말 - lookahead_days)까지 채워져 있어야 한다.
음력 기반 공휴일(설날/부처님오신날/추석)과 대체공휴일도 반드시 포함할 것.
"""
import sys
from datetime import date, timedelta

# {연도: {"YYYY-MM-DD": 이름}}. dict 를 순회하면 날짜 문자열(key)이 나오므로
# 기존의 "for d in days" 소비자(빌드 스크립트 등)와 호환된다.
KOREAN_HOLIDAYS = {
    2026: {
        "2026-01-01": "신정",
        "2026-02-16": "설날", "2026-02-17": "설날", "2026-02-18": "설날",  # 설날 연휴
        "2026-03-01": "삼일절",  # 일요일
        "2026-03-02": "삼일절",  # 대체공휴일 (월)
        "2026-05-05": "어린이날",
        "2026-05-24": "부처님오신날",  # 일요일
        "2026-05-25": "부처님오신날",  # 대체공휴일 (월)
        "2026-06-03": "지방선거",  # 전국동시지방선거 (한국천문연구원 월력요항, 12/2 대조 추가)
        "2026-06-06": "현충일",  # 토요일이지만 대체공휴일 미적용 대상
        "2026-08-15": "광복절",  # 토요일
        "2026-08-17": "광복절",  # 대체공휴일 (월)
        "2026-09-24": "추석", "2026-09-25": "추석", "2026-09-26": "추석",  # 목~토 (토 겹침 대체 미적용)
        "2026-10-03": "개천절",  # 토요일
        "2026-10-05": "개천절",  # 대체공휴일 (월)
        "2026-10-09": "한글날",
        "2026-12-25": "성탄절",
    },
    2027: {
        "2027-01-01": "신정",
        "2027-02-06": "설날", "2027-02-07": "설날", "2027-02-08": "설날",  # 토~월
        "2027-02-09": "설날",  # 대체공휴일 (설날 당일이 일요일)
        "2027-03-01": "삼일절",
        "2027-05-01": "노동절",  # 토요일 (2027년부터 공휴일 — 한국천문연구원 월력요항, 12/2 대조 추가)
        "2027-05-03": "노동절",  # 대체공휴일 (월)
        "2027-05-05": "어린이날",
        "2027-05-13": "부처님오신날",
        "2027-06-06": "현충일",  # 일요일이지만 대체공휴일 미적용 대상
        "2027-07-17": "제헌절",  # 토요일 (2027년부터 공휴일 — 월력요항, 12/2 대조 추가)
        "2027-07-19": "제헌절",  # 대체공휴일 (월)
        "2027-08-15": "광복절",
        "2027-08-16": "광복절",  # 대체공휴일 (일요일)
        "2027-09-14": "추석", "2027-09-15": "추석", "2027-09-16": "추석",  # 화~목
        "2027-10-03": "개천절",
        "2027-10-04": "개천절",  # 대체공휴일 (일요일)
        "2027-10-09": "한글날",
        "2027-10-11": "한글날",  # 대체공휴일 (토요일)
        "2027-12-25": "성탄절",
        "2027-12-27": "성탄절",  # 대체공휴일 (토요일)
    },
    # 2028: 한국천문연구원 '2028년 월력요항' 기준 (2026-12-02 확인).
    2028: {
        "2028-01-01": "신정",  # 토요일
        "2028-01-26": "설날", "2028-01-27": "설날", "2028-01-28": "설날",  # 수~금
        "2028-03-01": "삼일절",
        "2028-04-12": "국회의원선거",
        "2028-05-01": "노동절",
        "2028-05-02": "부처님오신날",
        "2028-05-05": "어린이날",
        "2028-06-06": "현충일",
        "2028-07-17": "제헌절",
        "2028-08-15": "광복절",
        "2028-10-02": "추석", "2028-10-03": "추석", "2028-10-04": "추석",  # 월~수 (10/3 개천절과 겹침)
        "2028-10-05": "추석",  # 대체공휴일 (개천절·추석 겹침)
        "2028-10-09": "한글날",
        "2028-12-25": "성탄절",
    },
}

_warned_horizon_years = set()  # get_holiday_windows() 연도별 경고 1회 제한용


def _all_holidays():
    dates = set()
    for year, days in KOREAN_HOLIDAYS.items():
        for d in days:
            dates.add(date.fromisoformat(d))
    return dates


_HOLIDAY_SET = None  # is_day_off 용 캐시 (날짜쌍마다 set 재생성 방지)


def is_day_off(d: date) -> bool:
    """주말 또는 공휴일 (= 연차 없이 쉬는 날)."""
    global _HOLIDAY_SET
    if _HOLIDAY_SET is None:
        _HOLIDAY_SET = _all_holidays()
    return d.weekday() >= 5 or d in _HOLIDAY_SET


def _count_weekday_leave(depart: date, return_: date) -> int:
    n = 0
    d = depart
    while d <= return_:
        if not is_day_off(d):
            n += 1
        d += timedelta(days=1)
    return n


# 귀국 비행기가 한국에 이 시각보다 늦게 떨어지면 그다음 날도 연차로 친다.
# 사용자 지정 (2026-09-17): 푸꾸옥 12/28 18:05 출발 → 12/29(화) 01:20 도착인데
# 12/24~12/28 평일만 세서 "연차 2일"이 나왔다. 새벽에 도착해 출근하라는 계산이다.
LATE_RETURN_MINUTES = 22 * 60


def _hhmm(s):
    """'01:20' / '07:05+1' -> (분, +일수). 못 읽으면 None."""
    import re
    m = re.match(r"\s*(\d{1,2}):(\d{2})\s*(?:\+(\d))?", str(s or ""))
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2)), int(m.group(3) or 0)


def late_return_leave_day(return_: date, ret_dep_time="", ret_arr_time=""):
    """귀국 다음 날을 연차로 쳐야 하면 그 날짜, 아니면 None.

    return_ 는 **현지 출발일**이다 (수집 데이터의 return_date). 한국 도착 시각이
    그날 22:00 를 넘으면(다음 날 새벽 도착 포함) 다음 날도 쉬어야 한다고 본다.
    도착 날짜는 `+1` 표기가 있으면 그걸 따르고, 없으면 도착 시각이 출발 시각보다
    이르면 자정을 넘긴 것으로 본다 (단거리 노선이라 24시간 넘는 비행은 없다).
    다음 날이 주말·공휴일이면 연차가 들지 않으므로 None.
    """
    arr = _hhmm(ret_arr_time)
    if arr is None:
        return None
    arr_min, plus = arr
    dep = _hhmm(ret_dep_time)
    if not plus and dep is not None and arr_min < dep[0]:
        plus = 1
    if not plus and arr_min <= LATE_RETURN_MINUTES:
        return None
    nxt = return_ + timedelta(days=1)
    return None if is_day_off(nxt) else nxt


def count_leave_days(depart: date, return_: date,
                     ret_dep_time="", ret_arr_time="") -> int:
    """연차를 써야 하는 날 수.

    여행 기간 중 평일이면서 공휴일이 아닌 날 + 귀국 도착이 밤 10시를 넘으면 그다음
    평일 하루 (late_return_leave_day). 오는 편 시각을 모르면 앞의 것만 센다.
    """
    n = _count_weekday_leave(depart, return_)
    if late_return_leave_day(return_, ret_dep_time, ret_arr_time):
        n += 1
    return n


def count_free_days(depart: date, return_: date) -> int:
    """여행 기간 [depart, return_] '안'에서 연차 없이 얻는 날 수 (주말·공휴일).

    반드시 실제 여행 기간 안에서만 센다. 출발 전/귀국 후에 인접한 주말은 여행지에
    있는 날이 아니라 그냥 집에서 보내는 날이라 '덤'이 아니다 — 몇 박 며칠짜리
    여행이든 그 기간 밖의 휴무는 이 여행과 무관하게 원래 쉬는 날이다.
    같은 연차 소모로 이 값이 클수록(=여행일 중 연차 아닌 날이 많을수록) 경제적인
    일정이다 (대시보드 비용-편익 계산의 편익 축).
    """
    return (return_ - depart).days + 1 - _count_weekday_leave(depart, return_)


def holiday_name(d: date) -> str:
    """해당 날짜 공휴일의 이름 (대체공휴일은 원 공휴일 이름). 미등록이면 '공휴일'."""
    return KOREAN_HOLIDAYS.get(d.year, {}).get(d.isoformat(), "공휴일")


def get_holiday_windows(bridge_days=1, lookahead_days=550):
    """
    각 공휴일이 포함된 '연휴 구간'을 계산.
    주말과 이어지는 공휴일은 자동으로 묶고, 앞뒤로 bridge_days 만큼 여행일을 더 붙여준다.
    반환: [{"id": str, "label": str, "start": date, "end": date,
            "holiday_dates": [date, ...]}, ...]
    - id: 구간의 첫 공휴일 날짜(ISO). 조회 시점이 달라져도 같은 연휴면 같은 id.
    - label: 구간에 포함된 공휴일 이름들 (예: "추석", "개천절").
    """
    holidays = sorted(_all_holidays())
    today = date.today()
    horizon = today + timedelta(days=lookahead_days)
    last_year = max(KOREAN_HOLIDAYS)
    # collect.py는 노선마다 이 함수를 호출하므로, 프로세스당 연도별로 한 번만 경고한다
    # (매 노선마다 같은 경고가 반복 출력되는 로그 스팸 방지).
    if horizon.year > last_year and horizon.year not in _warned_horizon_years:
        _warned_horizon_years.add(horizon.year)
        print(
            f"[holidays] 경고: 조회 구간이 {horizon}까지인데 KOREAN_HOLIDAYS는 "
            f"{last_year}년까지만 있습니다. {horizon.year}년 공휴일을 추가하세요.",
            file=sys.stderr,
        )

    # 블록(연휴 구간)은 '전체' 공휴일 목록으로 먼저 만들고 마지막에 기간으로 거른다.
    # today/horizon 으로 먼저 거르면 연휴 진행 중이거나 호라이즌 경계에 걸린 블록의
    # 구성(첫 공휴일)이 조회 시점마다 바뀌어 id 가 흔들리고, prices.csv 에
    # window_id 로 태깅해 둔 행이 matrix 집계에서 고아가 된다.
    off_days = set(holidays)

    def is_off(d):
        return d in off_days or d.weekday() >= 5  # 5=토, 6=일

    windows = []
    visited = set()
    for h in holidays:
        if h in visited:
            continue
        start = h
        while is_off(start - timedelta(days=1)):
            start -= timedelta(days=1)
        end = h
        while is_off(end + timedelta(days=1)):
            end += timedelta(days=1)

        cur = start
        block_holidays = []
        while cur <= end:
            visited.add(cur)
            if cur in off_days and cur.weekday() < 5:
                block_holidays.append(cur)
            cur += timedelta(days=1)

        block = block_holidays or [h]
        names = []
        for hd in block:
            n = holiday_name(hd)
            if n not in names:
                names.append(n)

        travel_start = start - timedelta(days=bridge_days)
        travel_end = end + timedelta(days=bridge_days)
        windows.append({
            "id": block[0].isoformat(),
            "label": "·".join(names),
            "start": travel_start,
            "end": travel_end,
            "holiday_dates": block,
        })

    # 진행 중인 연휴(end 가 아직 안 지남)도 포함해 조회 기간으로 필터.
    # 과거 출발일 후보는 소비자(collect/build)가 각자 걸러낸다.
    return [w for w in windows if w["end"] >= today and w["start"] <= horizon]


WEEKEND_WEEKS = 8  # '주말만' 옵션이 보는 기간 (12/2 12주 → 12/3 구글 차단 완화 위해 8주로 축소, 사용자 확정)


def get_weekend_windows(weeks=WEEKEND_WEEKS, today=None):
    """공휴일이 끼지 않은 평범한 주말 구간 ('주말만' 옵션, 2026-12-02 사용자 요청).

    - 구간은 금~월 (앞뒤 하루를 연차로 늘릴 여지), holiday_dates 는 그 주말 토·일.
    - 금·토·일·월 중 공휴일이 하루라도 있으면 연휴 윈도우가 이미 다루므로 뺀다.
    - id 는 'wk-<토요일 ISO>', kind 는 'weekend' (연휴 윈도우는 kind 없음 = 'holiday').
    """
    today = today or date.today()
    off = set(_all_holidays())
    sat = today + timedelta(days=(5 - today.weekday()) % 7)
    limit = today + timedelta(weeks=weeks)
    out = []
    while sat <= limit:
        sun = sat + timedelta(days=1)
        fri, mon = sat - timedelta(days=1), sun + timedelta(days=1)
        if not any(d in off for d in (fri, sat, sun, mon)):
            out.append({
                "id": f"wk-{sat.isoformat()}",
                "label": "주말",
                "kind": "weekend",
                "start": fri,
                "end": mon,
                "holiday_dates": [sat, sun],
            })
        sat += timedelta(days=7)
    return out


def date_range_candidates(window, trip_length_days=3):
    """연휴 구간 안에서 가능한 (출발일, 귀국일) 조합 생성."""
    candidates = []
    cur = window["start"]
    while cur + timedelta(days=trip_length_days) <= window["end"]:
        candidates.append((cur, cur + timedelta(days=trip_length_days)))
        cur += timedelta(days=1)
    return candidates


if __name__ == "__main__":
    for w in get_holiday_windows():
        print(w["id"], w["label"], "|", w["start"], "~", w["end"], "| holidays:", w["holiday_dates"])

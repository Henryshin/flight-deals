"""
GitHub Actions에서 실행: 등록된 노선 x (연휴 날짜 후보 + 평시 기준가 후보)를 크롤링해
data/prices.csv에 append. 로컬 SQLite 대신 git에 커밋되는 CSV가 곧 가격 이력 DB 역할을 함.

운영 원칙:
- stale-first: 한 번도 수집 안 된 노선부터, 그 다음 가장 오래된 노선 순으로 돈다.
- 시간 예산(TIME_BUDGET_MIN)을 넘기면 새 쿼리를 시작하지 않는다. 잘린 노선은
  다음 런에서 stale-first 순서에 의해 자동으로 앞에 온다.
- 노선(o,d) 그룹 하나가 끝날 때마다 CSV에 바로 append -> 중간에 죽어도 부분 보존.
- 노선별 수집 상태/실패 사유를 data/collect_status.json 에 기록해 대시보드가
  '빈 칸'의 이유(차단/결과 없음/파싱 실패/대기)를 보여줄 수 있게 한다.
"""
import csv
import json
import os
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from collector.google_flights_crawler import (
    CrawlerSessionError, PriceCrawlerSession, STATUS_PRICE_IMPLAUSIBLE, price_floor, route_medians,
)
from holidays import (
    count_free_days, count_leave_days, date_range_candidates, get_holiday_windows,
    get_weekend_windows,
)

ROOT = Path(__file__).parent.parent
ROUTES_FILE = ROOT / "data" / "routes.json"
PRICES_FILE = ROOT / "data" / "prices.csv"
STATUS_FILE = ROOT / "data" / "collect_status.json"
# 관리자가 "더 자주/다양하게 수집했으면 하는" 노선을 직접 골라두는 파일.
# ["ICN-KHH", "ICN-HAN"] 처럼 origin-destination 문자열 배열. 없거나 비어 있으면
# 기존과 동일하게(가중치 없이) 동작 — 실사용 인기도를 서버에서 집계하는 대신,
# 크롤 예산 자체를 늘리지 않고 "어디에 더 쓸지"만 조정하는 저비용 대안.
PRIORITY_FILE = ROOT / "data" / "priority_routes.json"
DEFAULT_TRIP_LENGTH_DAYS = 3

# 노선당 연휴 날짜쌍 후보 상한. 윈도우 간 라운드로빈으로 뽑으므로 상한에 걸려도
# 모든 연휴가 최소 몇 개씩은 커버된다. 18 = 연휴 6개에 ~3쌍씩 -> 통상 시세(중앙값)를
# 잡을 표본이 하루 만에 tier B, 이튿날 tier A 로 차오른다. (45 모니터 x ~18 = 런당 ~810 로드)
MAX_PAIRS_PER_ROUTE = int(os.environ.get("MAX_PAIRS_PER_ROUTE", "18"))
# PRIORITY_FILE에 있는 노선은 후보 상한을 이 배수만큼 늘려서, 같은 총 예산 안에서도
# 그 노선에 더 다양한(특히 덤휴일이 큰 앵커) 후보가 배정되게 한다.
PRIORITY_BOOST = float(os.environ.get("PRIORITY_BOOST", "2"))
# 이 시간(분)을 넘기면 새 쿼리를 시작하지 않음. 4시간 크론에 맞춘 기본값.
TIME_BUDGET_MIN = float(os.environ.get("TIME_BUDGET_MIN", "170"))
# 직항 클래스를 'Nonstop' 검색에서 받는다 (1=켬). 필터 없는 검색의 "직항"은 가는 편 기준이라
# 오는 편 경유 조합이 직항 최저가로 잡혔다 (2026-09-22 세부). 경유 허용 노선은 연휴 일정마다
# 쿼리가 하나 늘어난다 — 수집량이 부족하면 0 으로 끌 수 있다.
NONSTOP_QUERY = os.environ.get("NONSTOP_QUERY", "1") == "1"
# 연휴 일정의 직항 최저가 행에 오는 편(시각·공항·다구간 여부)을 붙인다 (1=켬). 평시 기준가는 안 붙인다.
RETURN_SCAN = os.environ.get("RETURN_SCAN", "1") == "1"
# 평시(비연휴) 기준가 후보는 하루 1회만 수집 (연휴 가성비 지표의 분모).
BASELINE_REFRESH_HOURS = 20
# '주말만' 옵션용 평범한 주말 일정 (12/3 사용자 확정: 8주, 하루 1~2번 갱신).
# 노선마다 WEEKEND_REFRESH_HOURS 에 한 번만 주말 후보를 붙여 4시간 주기 연휴 수집을 덜 잡아먹게 한다.
WEEKEND_REFRESH_HOURS = float(os.environ.get("WEEKEND_REFRESH_HOURS", "12"))
WEEKEND_PAIRS_PER_WINDOW = int(os.environ.get("WEEKEND_PAIRS_PER_WINDOW", "2"))
WEEKEND_SHORT_MAX_NIGHTS = 3  # min_nights 가 이 이하인 가까운 노선은 토~일·금~일·토~월·금~월
# 연속 이 횟수만큼 차단/동의 페이지가 나오면 런을 조기 중단 (예산 낭비 방지).
BLOCKED_ABORT_STREAK = 5
# 구글 일시 오류(google_error)가 이만큼 연속이면 브라우저를 새로 띄운다 (쿠키 초기화).
# 2026-12-01 실측: 한 브라우저로 4시간 조회한 런은 성공률 7%, 새 브라우저 단일 노선 런은 78%.
GOOGLE_ERROR_RESTART_STREAK = 3
# 병렬 수집 (2026-12-01): 노선을 SHARD_COUNT 묶음으로 나눠 러너 여러 대가 동시에 수집한다.
# 노선당 ~5분 x 71개 = ~6.5시간이라 러너 한 대의 예산(~4시간)으로는 다 못 돌고, 한 러너가
# 오래 조회하면 구글이 '비정상적인 트래픽'으로 막는다. SHARD_OUT_DIR 를 주면 이번 런의
# 새 행(rows.csv)과 노선 상태(status.json)를 그 폴더에도 써서, 워크플로의 merge 잡이
# 모든 묶음을 한 번에 합쳐 커밋한다 (scripts/merge_shards.py).
SHARD_INDEX = int(os.environ.get("SHARD_INDEX", "0"))
SHARD_COUNT = max(1, int(os.environ.get("SHARD_COUNT", "1")))
SHARD_OUT_DIR = os.environ.get("SHARD_OUT_DIR", "")
# 주말 경계 앵커 후보: 연휴 구간 밖으로 이만큼(일)까지 출발/귀국을 밀어, 인접 주말이
# 여행 기간 '안'에 들어오는 일정을 탐색한다 (6일 = 어느 요일이든 직전/직후 주말에 닿는 거리).
EDGE_EXTEND_DAYS = 6
# 윈도우당 앵커 후보 상한 (기본 후보와 교대로 끼워 넣으므로 크게 잡을 필요 없음)
EDGE_PAIRS_PER_WINDOW = 4

NEW_HEADER = [
    "origin", "destination", "depart_date", "return_date", "price",
    "is_holiday_window", "collected_at", "dep_time", "arr_time", "stops",
    "window_id", "airline",
    # 오는 편. 구글 항공권 첫 화면에는 가는 편만 나와서 화면을 한 번 더 넘겨 받는다
    # (collector/google_flights_crawler.py 의 _scan_return). 못 받으면 빈 값.
    "ret_dep_time", "ret_arr_time", "ret_airline",
    # 가는 편과 오는 편 항공사가 다른 조합권('다구간 항공권')이면 1.
    "multi_carrier",
    # 같은 일정 직항 비교 (할인율 정의, 사용자 확정 2026-09-13). 직항 행에만 채운다.
    # nonstop_n = 그 검색 화면의 직항 항공권 수, nonstop_others_median = 최저가를 뺀 나머지 직항 중앙값.
    "nonstop_n", "nonstop_others_median",
    # 2위 = 최저가와 다른 항공사 중 가장 싼 직항. 할인율의 기준 (사용자 정의 2026-09-14).
    "runnerup_price", "runnerup_airline",
    # 구간별 실제 공항 ("GMP-KHH"). "서울" 검색이라 김포가 섞인다 — 허용하되 글에 밝힌다.
    "airports", "ret_airports",
    # 오는 편 경유수 (빈 값 = 확인 안 함). 1 이상이면 '직항 왕복'이 아니다.
    "ret_stops",
    # 1 = 'Nonstop' 검색에서 받은 행 = 가는 편·오는 편 모두 직항이 보장된다 (2026-09-22).
    #     0 인 옛 직항 행은 오는 편이 경유일 수 있다 (세부 440,000원 사례).
    "nonstop_query",
]
# 과거 스키마들: 7열(초기) -> 10열(dep/arr/stops) -> 11열(window_id) -> 12열(airline)
#              -> 16열(오는 편 3열 + multi_carrier) -> 18열(같은 일정 직항 통계)
#              -> 20열(2위 가격·항공사) -> 24열(공항·오는 편 경유수·Nonstop 검색 여부)
LEGACY_HEADERS = [NEW_HEADER[:7], NEW_HEADER[:10], NEW_HEADER[:11],
                  NEW_HEADER[:12], NEW_HEADER[:16], NEW_HEADER[:18], NEW_HEADER[:20]]


def _base_window_pairs(window, min_nights, today):
    """연휴 구간 '안'의 기본 후보 (최저가 탐색 축).

    - 연휴 구간이 min_nights 이상이면: 구간 안에서 min_nights..구간길이 박수 전부.
    - 연휴 구간이 min_nights 보다 짧으면(장거리 노선 등): 연휴 전체를 '포함'하는
      min_nights..min_nights+2 박 일정을 생성. (기존엔 '구간 안에 들어가는' 일정만
      만들어 min_nights=6 노선은 후보 0개 -> 영영 수집되지 않는 버그가 있었다.
      연차를 붙여 연휴를 늘려 쓰는 실제 사용 패턴과도 이 쪽이 맞다.)
    """
    window_len = (window["end"] - window["start"]).days
    pairs = []
    if window_len >= min_nights:
        for length in range(min_nights, window_len + 1):
            for depart, return_ in date_range_candidates(window, length):
                if depart > today:
                    pairs.append((depart, return_))
    else:
        for length in range(min_nights, min_nights + 3):
            cur = window["end"] - timedelta(days=length)  # 귀국일이 구간 끝 이후가 되도록
            while cur <= window["start"]:                 # 출발일이 구간 시작 이전이 되도록
                if cur > today:
                    pairs.append((cur, cur + timedelta(days=length)))
                cur += timedelta(days=1)
    return pairs


def _edge_anchored_pairs(window, min_nights, today, base_pairs):
    """주말 경계 앵커 후보 (여행 기간 안 비연차 날 늘리기 탐색 축, 비용-편익 계산의 재료).

    출발/귀국을 연휴 구간 밖 EDGE_EXTEND_DAYS 일까지 밀어, 여행 기간 '안'에 인접 주말이
    더 들어오는 일정을 찾는다. 여행 기간 밖에 붙는 주말(출발 전/귀국 후 집에서 보내는
    날)은 세지 않는다 — 실제로 그 날 여행지에 있어야 '덤'이다. 가격은 크롤링해 봐야
    알 수 있으므로, 여기서는 날짜 구조만으로 판단 가능한 조건으로 거른다:
    - 연차 소모는 기본 후보 최대치 +3 이하. (여유분 +3 은 '목금토일 연휴에 월~일로 잡아
      앞주말을 여행 기간 안으로 끌어오기'(+1), '성탄절~신정처럼 이웃한 연휴를 연차로
      잇는 브릿지'(+2), '주말을 두 번 걸치는 10박 안팎의 긴 일정'(+3) 같은 실제 패턴이
      기본 후보보다 연차를 더 쓰기 때문. 상한이 없으면 긴 일정일수록 주말이 더 껴서
      덤 휴일이 무한정 늘어난다.)
    - 덤 휴일(여행 기간 안의 비연차 날 수)이 기본 후보의 최대치보다 커야 함 (구조적
      이득이 없으면 크롤 예산 낭비)
    - 실제 공휴일을 하루 이상 포함 (연휴 낀 일정이라는 사이트 전제 유지)
    """
    stats = [(count_leave_days(d, r), count_free_days(d, r)) for d, r in base_pairs]
    if not stats:
        return []
    leave_cap = max(lv for lv, _ in stats) + 3
    base_best_bonus = max(fd for _, fd in stats)
    holiday_dates = window.get("holiday_dates") or []
    span_end = window["end"] + timedelta(days=EDGE_EXTEND_DAYS)
    base_set = set(base_pairs)
    cands = []
    d = window["start"] - timedelta(days=EDGE_EXTEND_DAYS)
    while d <= window["end"]:
        if d > today:
            for nights in range(min_nights, (span_end - d).days + 1):
                r = d + timedelta(days=nights)
                if (d, r) in base_set:
                    continue
                if holiday_dates:
                    if not any(d <= h <= r for h in holiday_dates):
                        continue
                elif not (d <= window["end"] and r >= window["start"]):
                    continue  # holiday_dates 없는 비정상 윈도우면 구간 겹침으로 폴백
                lv = count_leave_days(d, r)
                if lv > leave_cap:
                    continue
                bonus = count_free_days(d, r)
                if bonus <= base_best_bonus:
                    continue
                cands.append((bonus, lv, nights, d, r))
        d += timedelta(days=1)
    # 덤 휴일 큰 순 -> 연차 적게 쓰는 순 -> 짧은 일정 순으로 골라 상위 몇 개만 채택.
    cands.sort(key=lambda c: (-c[0], c[1], c[2]))
    top = cands[:EDGE_PAIRS_PER_WINDOW]
    # 채택한 후보는 긴 일정(며칠 더 늘려 잡는 브릿지)이 먼저 오도록 다시 정렬한다.
    # build_date_candidates 의 날짜 회전은 이 리스트의 앞쪽일수록 자주(며칠 안에)
    # 크롤 순번이 돌아오므로, 순서를 안 바꾸면(짧은 일정 우선) 가장 긴 일정은 한
    # 주기(최대 EDGE_PAIRS_PER_WINDOW+기본후보 수 일) 끝에나 크롤돼 체감 대기가 길다.
    top.sort(key=lambda c: -c[2])
    return [(d, r) for _, _, _, d, r in top]


def build_date_candidates(min_nights=DEFAULT_TRIP_LENGTH_DAYS, max_pairs=None, today=None):
    """해당 노선의 (출발, 귀국, 연휴여부, 연휴id) 후보 생성.

    - 윈도우마다 기본 후보(구간 안, 최저가 탐색)와 앵커 후보(인접 주말을 여행 기간
      안으로 끌어와 비연차 날을 늘리는 탐색)를 교대로 끼워 넣는다.
    - 윈도우 간 라운드로빈으로 max_pairs 개까지만 (가까운 연휴 우선).
    - 후보 총수가 상한을 넘으므로, 날짜 기반 회전으로 매일 시작점을 돌려 뒷순위
      후보도 며칠에 걸쳐 전부 순환 수집되게 한다 (안 그러면 상한 밖 후보는 영영
      크롤되지 않는다; 하루 안의 여러 런은 같은 후보를 다시 긁어 가격을 갱신).
    """
    if max_pairs is None:
        max_pairs = MAX_PAIRS_PER_ROUTE
    today = today or date.today()
    per_window = []
    for w in sorted(get_holiday_windows(), key=lambda w: w["start"]):
        base = _base_window_pairs(w, min_nights, today)
        anchored = _edge_anchored_pairs(w, min_nights, today, base)
        pairs = []
        for i in range(max(len(base), len(anchored))):
            if i < len(base):
                pairs.append(base[i])
            if i < len(anchored):
                pairs.append(anchored[i])
        if pairs:
            rot = today.toordinal() % len(pairs)
            per_window.append((w["id"], pairs[rot:] + pairs[:rot]))

    candidates, seen = [], set()
    idx = 0
    while len(candidates) < max_pairs:
        progressed = False
        for window_id, pairs in per_window:
            if idx >= len(pairs):
                continue
            progressed = True
            depart, return_ = pairs[idx]
            if (depart, return_) in seen:
                continue
            seen.add((depart, return_))
            candidates.append((depart, return_, True, window_id))
            if len(candidates) >= max_pairs:
                break
        if not progressed:
            break
        idx += 1
    return candidates


def weekend_window_pairs(window, min_nights, today):
    """평범한 주말 윈도우 하나의 날짜쌍 후보 (연차 적은 순).

    - 가까운 노선(min_nights <= 3): 토~일(연차0) · 금~일 · 토~월(연차1) · 금~월(연차2).
    - 먼 노선: 그 주말 토·일을 포함하는 min_nights..min_nights+2 박 일정 중 연차 적은 순.
    """
    sat, sun = window["holiday_dates"][0], window["holiday_dates"][-1]
    fri, mon = window["start"], window["end"]
    if min_nights <= WEEKEND_SHORT_MAX_NIGHTS:
        pairs = [(sat, sun), (fri, sun), (sat, mon), (fri, mon)]
    else:
        pairs = []
        for n in range(min_nights, min_nights + 3):
            d = sun - timedelta(days=n)
            while d <= sat:
                pairs.append((d, d + timedelta(days=n)))
                d += timedelta(days=1)
        pairs.sort(key=lambda p: (count_leave_days(*p), (p[1] - p[0]).days, p[0]))
        pairs = pairs[:6]
    return [p for p in pairs if p[0] > today]


def build_weekend_candidates(min_nights=DEFAULT_TRIP_LENGTH_DAYS, today=None, slot=None):
    """주말 윈도우마다 WEEKEND_PAIRS_PER_WINDOW 개씩 (출발, 귀국, True, 'wk-...') 후보.

    slot(12시간 단위 회전값)으로 시작점을 돌려, 런마다 다른 날짜쌍이 돌아가며 수집되게 한다.
    """
    today = today or date.today()
    if slot is None:
        slot = int(time.time() // (12 * 3600))
    out = []
    for w in get_weekend_windows(today=today):
        pairs = weekend_window_pairs(w, min_nights, today)
        if not pairs:
            continue
        rot = slot % len(pairs)
        pairs = pairs[rot:] + pairs[:rot]
        for d, r in pairs[:WEEKEND_PAIRS_PER_WINDOW]:
            out.append((d, r, True, w["id"]))
    return out


def build_baseline_candidates(min_nights=DEFAULT_TRIP_LENGTH_DAYS, today=None):
    """평시(비연휴) 기준가용 날짜쌍 2개: 약 4주/9주 뒤 화요일 출발, min_nights 박.

    연휴 가성비(할증률) 지표의 분모가 되는 '평범한 주' 가격. 연휴 윈도우와
    ±3일 이내로 겹치면 한 주씩 뒤로 민다.
    """
    today = today or date.today()
    windows = get_holiday_windows()

    def near_holiday(d1, d2):
        for w in windows:
            if d1 <= w["end"] + timedelta(days=3) and d2 >= w["start"] - timedelta(days=3):
                return True
        return False

    out = []
    for weeks in (4, 9):
        base = today + timedelta(weeks=weeks)
        depart = base + timedelta(days=(1 - base.weekday()) % 7)  # 다음 화요일
        for _ in range(8):  # 최대 8주 밀며 연휴 회피
            return_ = depart + timedelta(days=min_nights)
            if not near_holiday(depart, return_):
                if (depart, return_) not in out:
                    out.append((depart, return_))
                break
            depart += timedelta(days=7)
    return out


def migrate_prices_file():
    """구(7열/10열) prices.csv를 신(11열) 헤더로 1회 재작성하고 기존 행을 빈 열로 패딩.

    이미 신 헤더면 아무 것도 하지 않음. 파일이 없으면 아무 것도 하지 않음.
    """
    if not PRICES_FILE.exists() or PRICES_FILE.stat().st_size == 0:
        return
    with open(PRICES_FILE, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    if not rows:
        return
    header = rows[0]
    if header == NEW_HEADER:
        return
    if header not in LEGACY_HEADERS:
        return  # 알 수 없는 헤더는 건드리지 않음
    pad = len(NEW_HEADER) - len(header)
    with open(PRICES_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(NEW_HEADER)
        for row in rows[1:]:
            writer.writerow(row + [""] * pad)


def take_shard(specs, index, count):
    """정렬된 노선 목록을 번갈아 나눠 index 번째 묶음만 돌려준다 (순수 함수).

    stale-first 정렬 뒤에 번갈아 나누므로 묶음마다 '오래된 노선'이 고르게 섞인다.
    """
    if count <= 1:
        return list(specs)
    return [s for i, s in enumerate(specs) if i % count == index]


def append_rows(rows):
    """노선 그룹 하나 분량을 즉시 CSV에 append (중간 크래시에도 부분 보존)."""
    if not rows:
        return
    if SHARD_OUT_DIR:
        out = Path(SHARD_OUT_DIR)
        out.mkdir(parents=True, exist_ok=True)
        with open(out / "rows.csv", "a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(rows)
    write_header = not PRICES_FILE.exists() or PRICES_FILE.stat().st_size == 0
    with open(PRICES_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(NEW_HEADER)
        writer.writerows(rows)


def load_collection_meta():
    """prices.csv 1회 스캔: (o,d)별 마지막 수집시각 / 마지막 평시(baseline) 수집시각 /
    마지막 주말(wk-) 수집시각 / 가격 중앙값.

    stale-first 정렬과 '평시 기준가는 하루 1회만' 게이트, 그리고 가격 단위 검사의 노선 하한
    (price_floor) 에 쓴다.
    """
    last_any, last_baseline, last_weekend, medians = {}, {}, {}, {}
    if not PRICES_FILE.exists():
        return last_any, last_baseline, last_weekend, medians
    with open(PRICES_FILE, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    for row in rows:
        key = (row.get("origin"), row.get("destination"))
        ts = row.get("collected_at") or ""
        if ts > last_any.get(key, ""):
            last_any[key] = ts
        if row.get("is_holiday_window") == "0" and ts > last_baseline.get(key, ""):
            last_baseline[key] = ts
        if (row.get("window_id") or "").startswith("wk-") and ts > last_weekend.get(key, ""):
            last_weekend[key] = ts
    medians = route_medians(rows)
    return last_any, last_baseline, last_weekend, medians


def load_status_attempts():
    """collect_status.json 에서 (o,d)별 마지막 '시도' 시각.

    prices.csv 는 성공한 수집만 기록하므로, 계속 실패하는 노선(결과 없음/차단 등)이
    stale-first 정렬에서 매 런 최우선 순위를 영구 점유하지 않도록 시도 시각도 반영한다.
    """
    if not STATUS_FILE.exists():
        return {}
    try:
        data = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    routes = data.get("routes")
    if not isinstance(routes, dict):
        return {}
    out = {}
    for group_key, entry in routes.items():
        if not isinstance(entry, dict) or not entry.get("last_attempt_at"):
            continue
        # 차단·시간 예산으로 '건너뛴' 노선은 실제 시도가 아니다. 이걸 시도로 치면
        # 건너뛴 노선이 다음 런에서 맨 뒤로 밀려 계속 빠진다 (12/2 도쿄 주말 누락).
        if str(entry.get("status", "")).startswith("skipped_"):
            continue
        out[group_key] = entry["last_attempt_at"]
    return out


def load_priority_routes():
    """PRIORITY_FILE(관리자 지정 우선순위 노선 목록) 로드.

    파일이 없거나 형식이 안 맞으면 빈 집합 -> 부스트 없이 기존과 동일하게 동작
    (안전한 기본값이라 이 파일을 아직 안 만든 배포에서도 그냥 무시된다).
    """
    if not PRIORITY_FILE.exists():
        return set()
    try:
        data = json.loads(PRIORITY_FILE.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return set()
    if not isinstance(data, list):
        return set()
    return {str(x).strip().upper() for x in data if str(x).strip()}


def hours_since(ts):
    """ISO 시각 문자열(날짜만도 허용) 이후 경과 시간. 파싱 불가면 None."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() / 3600


def fetch_result_with_retry(session, *args, **kwargs):
    """typed 수집 결과를 반환. 세션이 죽으면 한 번 재시작해 재시도하고,
    그래도 죽으면 error 결과 반환."""
    try:
        return session.fetch_result(*args, **kwargs)
    except CrawlerSessionError as e:
        print(f"  브라우저 세션 오류({e}) -> 세션 재시작 후 재시도")
        session.restart()
        try:
            return session.fetch_result(*args, **kwargs)
        except CrawlerSessionError as e2:
            print(f"  세션 재시작 후에도 실패({e2}) -> 이번 쿼리 건너뜀")
            return {"status": "error", "by_stops": {}, "detail": f"세션 재시작 실패: {e2}"}


def group_routes(routes):
    """route 엔트리들을 (origin,destination)별로 묶어 크롤 스펙을 만든다.

    같은 (o,d)는 여러 모니터(stops 정책/박수)로 등록될 수 있으나 crawl은 한 번만 한다.
    - nights_variants: 그룹 내 '고유' min_nights 오름차순 목록. 최소값 하나만 쓰면
      연휴보다 긴 박수(예: 7박) 모니터의 후보가 아예 생성되지 않아 그 모니터가
      영구 미수집되므로, 값별로 후보를 만들어 합친다.
    - max_stops : 그룹 내 가장 넓은 정책. 하나라도 None이면 None(=전체),
                  아니면 int들의 최대값.
    반환: [(origin, destination, origin_city, dest_city, nights_variants, max_stops), ...]
    """
    groups = {}
    order = []
    for route in routes:
        key = (route["origin"], route["destination"])
        if key not in groups:
            groups[key] = {
                "origin": route["origin"],
                "destination": route["destination"],
                "origin_city": route.get("origin_city"),
                "dest_city": route.get("destination_city"),
                "nights_variants": {route.get("min_nights", DEFAULT_TRIP_LENGTH_DAYS)},
                "max_stops": route.get("max_stops"),
                "max_stops_any_none": route.get("max_stops") is None,
            }
            order.append(key)
        else:
            g = groups[key]
            g["nights_variants"].add(route.get("min_nights", DEFAULT_TRIP_LENGTH_DAYS))
            ms = route.get("max_stops")
            if ms is None:
                g["max_stops_any_none"] = True
            elif not g["max_stops_any_none"]:
                g["max_stops"] = ms if g["max_stops"] is None else max(g["max_stops"], ms)

    specs = []
    for key in order:
        g = groups[key]
        max_stops = None if g["max_stops_any_none"] else g["max_stops"]
        specs.append((
            g["origin"], g["destination"], g["origin_city"], g["dest_city"],
            sorted(g["nights_variants"]), max_stops,
        ))
    return specs


def filter_routes_only(routes, only):
    """COLLECT_ONLY="ICN-DPS" 처럼 특정 노선(origin-destination)만 남긴다.

    신규 노선 등록 시 그 노선만 즉시 1회 수집하기 위한 경로. 빈 값이면 전체.
    형식이 맞지 않거나 매칭이 없으면 전체를 그대로 반환(안전).
    """
    only = (only or "").strip()
    if not only:
        return routes
    parts = only.split("-")
    if len(parts) != 2:
        print(f"COLLECT_ONLY 형식 오류('{only}') -> 전체 수집")
        return routes
    o, d = parts[0].strip().upper(), parts[1].strip().upper()
    subset = [r for r in routes if r["origin"] == o and r["destination"] == d]
    if not subset:
        print(f"COLLECT_ONLY={only} 매칭 노선 없음 -> 전체 수집")
        return routes
    print(f"COLLECT_ONLY={only} -> {len(subset)}개 모니터만 수집")
    return subset


def write_collect_status(updates):
    """노선별 수집 상태를 data/collect_status.json 에 병합 기록.

    파일 전체를 다시 쓰되 이번 런에서 다루지 않은 노선의 기존 상태는 유지한다
    (COLLECT_ONLY 타겟 런이 다른 노선 상태를 지우지 않도록).
    """
    data = {}
    if STATUS_FILE.exists():
        try:
            data = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            data = {}
    routes_map = data.get("routes") if isinstance(data.get("routes"), dict) else {}
    routes_map.update(updates)
    out = {
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "routes": routes_map,
    }
    STATUS_FILE.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def summarize_group(statuses: Counter, n_rows: int, last_detail: str, now_iso: str,
                    n_implausible: int = 0):
    """노선 그룹 하나의 쿼리 결과들을 상태 엔트리 하나로 요약.

    n_implausible = 가격 단위 의심으로 버린 페이지 수. 다른 쿼리가 성공해 행이 저장됐어도
    detail 에 남겨 collect_status.json / 스텝 요약에서 보이게 한다 (2026-10-16 USD 혼입 사고).
    """
    attempts = sum(statuses.values())
    if n_rows > 0:
        status, detail = "ok", ""
        if n_implausible:
            detail = f"가격 단위 의심으로 버린 페이지 {n_implausible}건 (저장분은 정상)"
    elif attempts == 0:
        status, detail = "error", "시도된 쿼리 없음"
    elif statuses.get("ok"):
        # 쿼리는 성공했지만 저장할 행이 없음 (조건 내 항공편 없음)
        status, detail = "no_flights", last_detail or "조건에 맞는 왕복 결과 없음"
    else:
        failures = Counter({k: v for k, v in statuses.items() if k != "ok"})
        status = failures.most_common(1)[0][0]
        detail = last_detail
    return {
        "status": status,
        "detail": (detail or "")[:300],
        "attempts": attempts,
        "ok": statuses.get("ok", 0),
        "rows": n_rows,
        "implausible": n_implausible,
        "last_attempt_at": now_iso,
    }


def write_step_summary(status_updates, skipped):
    """GitHub Actions 실행 요약(GITHUB_STEP_SUMMARY)에 노선별 결과 표를 남긴다."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = ["## 수집 결과", "", "| 노선 | 상태 | 성공/시도 | 저장 행 | 단위 의심 폐기 |", "|---|---|---|---|---|"]
    for key, s in sorted(status_updates.items()):
        lines.append(f"| {key} | {s['status']} | {s.get('ok', 0)}/{s.get('attempts', 0)} "
                     f"| {s.get('rows', 0)} | {s.get('implausible', 0)} |")
    n_imp = sum(s.get("implausible", 0) for s in status_updates.values())
    if n_imp:
        lines += ["", f"가격 단위 의심({STATUS_PRICE_IMPLAUSIBLE})으로 폐기한 페이지: {n_imp}건 "
                      "(구글이 curr=KRW 를 무시하고 USD 금액을 보낸 것으로 추정, 2026-10-16 분석)"]
    if skipped:
        lines += ["", f"예산/차단으로 건너뜀: {', '.join(sorted(skipped))}"]
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError:
        pass


def main():
    routes = json.loads(ROUTES_FILE.read_text(encoding="utf-8"))
    routes = filter_routes_only(routes, os.environ.get("COLLECT_ONLY"))

    # 같은 (origin,destination)를 여러 모니터가 공유하므로 crawl은 (o,d)당 한 번만.
    specs = group_routes(routes)

    # stale-first: 한 번도 시도 안 된 노선 먼저, 그 다음 오래된 순.
    # (예산에 잘린 노선이 다음 런에서 자동으로 앞에 오는 로테이션 효과.
    #  '시도' 시각도 반영해 계속 실패하는 노선이 앞자리를 영구 점유하지 않게 한다.)
    last_any, last_baseline, last_weekend, route_median = load_collection_meta()
    attempts = load_status_attempts()
    # 주말 가격이 오래됐거나 아직 없는 노선도 앞으로 오도록 '마지막 수집'은
    # 전체·주말 중 더 오래된 쪽을 쓴다. 계속 실패하는 노선은 시도 시각이 막아 준다.
    specs.sort(key=lambda s: max(
        min(last_any.get((s[0], s[1]), ""), last_weekend.get((s[0], s[1]), "")),
        attempts.get(f"{s[0]}-{s[1]}", ""),
    ))
    if SHARD_COUNT > 1:
        specs = take_shard(specs, SHARD_INDEX, SHARD_COUNT)
        print(f"병렬 수집 묶음 {SHARD_INDEX + 1}/{SHARD_COUNT}: 노선 {len(specs)}개 "
              f"({', '.join(f'{s[0]}-{s[1]}' for s in specs)})")

    priority_routes = load_priority_routes()
    if priority_routes:
        print(f"우선순위 노선({len(priority_routes)}개): 후보 상한 x{PRIORITY_BOOST}")

    # 구 헤더 파일이면 먼저 신 헤더로 마이그레이션해 csv.DictReader 일관성 유지.
    migrate_prices_file()

    deadline = time.monotonic() + TIME_BUDGET_MIN * 60
    status_updates = {}
    skipped = set()
    total_rows = 0
    blocked_streak = 0
    gerr_streak = 0
    n_restarts = 0
    aborted_blocked = False

    # 실행 전체가 브라우저 하나를 재사용 (쿼리마다 크로미움 기동 비용을 내지 않음).
    with PriceCrawlerSession() as session:
        for origin, destination, origin_city, dest_city, nights_variants, max_stops in specs:
            group_key = f"{origin}-{destination}"
            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if aborted_blocked:
                skipped.add(group_key)
                status_updates[group_key] = {
                    "status": "skipped_blocked", "detail": "연속 차단 감지로 런 조기 중단",
                    "attempts": 0, "ok": 0, "rows": 0, "last_attempt_at": now_iso,
                }
                continue
            if time.monotonic() > deadline:
                skipped.add(group_key)
                status_updates[group_key] = {
                    "status": "skipped_budget", "detail": "시간 예산 초과로 이번 런에서 건너뜀",
                    "attempts": 0, "ok": 0, "rows": 0, "last_attempt_at": now_iso,
                }
                continue

            # 그룹 내 '고유 min_nights'별 후보의 합집합 (같은 날짜쌍은 한 번만).
            # 우선순위 노선은 상한을 부스트해 같은 예산 안에서도 더 다양한(특히
            # 덤휴일 큰 앵커) 후보까지 배정되게 한다.
            max_pairs = (
                int(MAX_PAIRS_PER_ROUTE * PRIORITY_BOOST)
                if group_key in priority_routes else MAX_PAIRS_PER_ROUTE
            )
            candidates = []
            seen_pairs = set()
            for mn in nights_variants:
                for cand in build_date_candidates(mn, max_pairs=max_pairs):
                    pair = (cand[0], cand[1])
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        candidates.append(cand)
            # 평범한 주말 일정은 WEEKEND_REFRESH_HOURS 에 한 번 ('주말만' 옵션).
            hw = hours_since(last_weekend.get((origin, destination), ""))
            if hw is None or hw >= WEEKEND_REFRESH_HOURS:
                for mn in nights_variants:
                    for cand in build_weekend_candidates(mn):
                        pair = (cand[0], cand[1])
                        if pair not in seen_pairs:
                            seen_pairs.add(pair)
                            candidates.append(cand)
            # 평시 기준가는 하루 1회만 (연휴 가성비 지표의 분모). 박수 변형별로 수집해
            # 각 모니터가 자기 박수(±1)의 기준가를 갖게 한다.
            h = hours_since(last_baseline.get((origin, destination), ""))
            if h is None or h >= BASELINE_REFRESH_HOURS:
                for mn in nights_variants:
                    for d, r in build_baseline_candidates(mn):
                        if (d, r) not in seen_pairs:
                            seen_pairs.add((d, r))
                            candidates.append((d, r, False, ""))

            rows = []
            statuses = Counter()
            last_detail = ""
            n_implausible = 0
            # 이 노선의 가격 하한: 과거 중앙값의 10% 와 절대 하한 중 높은 쪽 (crawler 주석 참고).
            min_plausible = price_floor(route_median.get((origin, destination)))
            try:
                for depart, return_, is_holiday, window_id in candidates:
                    if time.monotonic() > deadline:
                        last_detail = "시간 예산 초과로 노선 일부만 수집"
                        break
                    result = fetch_result_with_retry(
                        session,
                        origin, destination, depart, return_,
                        origin_city=origin_city, dest_city=dest_city,
                        max_stops=max_stops,
                        # 오는 편은 연휴 일정의 직항 행에만 붙인다 (평시 기준가는 가격만 필요).
                        # 2026-09-14 에는 클릭이 가로채여 0건이라 꺼 두었고, 2026-09-18 클릭을
                        # 고친 뒤에도 켜지 않아 오는 편 경유·다구간이 걸러지지 않았다 (9/22).
                        with_return=RETURN_SCAN and bool(is_holiday),
                        nonstop_query=NONSTOP_QUERY,
                        min_plausible_price=min_plausible,
                    )
                    st = result["status"]
                    statuses[st] += 1
                    n_implausible += len(result.get("rejected") or [])
                    if st in ("blocked", "consent"):
                        blocked_streak += 1
                        if blocked_streak >= BLOCKED_ABORT_STREAK:
                            aborted_blocked = True
                            last_detail = result.get("detail") or "연속 차단 감지"
                            print(f"연속 {BLOCKED_ABORT_STREAK}회 차단 감지 -> 런 조기 중단")
                            break
                    else:
                        blocked_streak = 0
                    gerr_streak = gerr_streak + 1 if st == "google_error" else 0
                    if gerr_streak >= GOOGLE_ERROR_RESTART_STREAK:
                        n_restarts += 1
                        print(f"  구글 오류 {gerr_streak}회 연속 -> 브라우저 새로 시작 (누적 {n_restarts}회)")
                        session.restart()
                        gerr_streak = 0
                    if st != "ok":
                        last_detail = result.get("detail") or st
                        print(f"  {origin}->{destination} {depart}~{return_}: {st} ({last_detail})")

                    by_stops = result["by_stops"]
                    if not by_stops:
                        continue
                    collected_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    prices_txt = ", ".join(f"{s}경유 {it['price']}원" for s, it in sorted(by_stops.items()))
                    print(f"  {origin}->{destination} {depart}~{return_}: {prices_txt}")
                    # 경유수 클래스별 최저가를 각각 한 행씩 저장 (직항/경유 모니터가 각자 필터).
                    for _stops, it in sorted(by_stops.items()):
                        rows.append([
                            origin, destination,
                            depart.isoformat(), return_.isoformat(),
                            it["price"], int(is_holiday), collected_at,
                            it.get("dep_time", ""), it.get("arr_time", ""),
                            it.get("stops", ""),
                            window_id, it.get("airline", ""),
                            it.get("ret_dep_time", ""), it.get("ret_arr_time", ""),
                            it.get("ret_airline", ""),
                            int(bool(it.get("multi_carrier"))),
                            it.get("nonstop_n", ""),
                            it.get("nonstop_others_median") or "",
                            it.get("runnerup_price") or "",
                            it.get("runnerup_airline", ""),
                            it.get("airports", ""), it.get("ret_airports", ""),
                            "" if it.get("ret_stops") is None else it["ret_stops"],
                            int(it.get("query") == "nonstop"),
                        ])
            except Exception as e:  # noqa: BLE001 - 한 노선의 예기치 못한 크래시(세션 재기동
                # 실패 등)가 남은 노선 수집과 상태 기록 전체를 유실시키지 않도록 격리.
                statuses["error"] += 1
                last_detail = f"{type(e).__name__}: {e}"
                print(f"  {group_key}: 예기치 못한 오류로 노선 건너뜀 ({last_detail})")

            # 노선 그룹 단위로 즉시 저장 -> 런이 중간에 죽어도 여기까지는 보존.
            append_rows(rows)
            total_rows += len(rows)
            status_updates[group_key] = summarize_group(
                statuses, len(rows), last_detail,
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                n_implausible=n_implausible,
            )

    write_collect_status(status_updates)
    write_step_summary(status_updates, skipped)
    if SHARD_OUT_DIR:
        out = Path(SHARD_OUT_DIR)
        out.mkdir(parents=True, exist_ok=True)
        (out / "status.json").write_text(
            json.dumps(status_updates, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if skipped:
        print(f"예산/차단으로 건너뜀: {', '.join(sorted(skipped))}")
    print(f"{total_rows}건 저장 완료 (구글 오류로 브라우저 재시작 {n_restarts}회)")


if __name__ == "__main__":
    main()

"""
브라우저 없이 도는 스모크 테스트 (의존성 없음).

실행: python tests/test_smoke.py
- 크롤러의 순수 함수(파싱/실패 분류)
- 연휴 날짜 후보 생성 (min_nights > 연휴 길이 케이스 포함)
- 평시 기준가 후보의 연휴 회피
- 빌드 스크립트의 dedup / 할증률 계산
"""
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from collector.google_flights_crawler import (
    STATUS_BLOCKED, STATUS_CONSENT, STATUS_NO_FLIGHTS, STATUS_PARSE_ZERO, STATUS_TIMEOUT,
    classify_no_results, parse_itinerary, STATUS_GOOGLE_ERROR,
)
from holidays import get_holiday_windows
from scripts.collect import build_baseline_candidates, build_date_candidates, group_routes


def test_parse_itinerary():
    li = "오전 9:05 – 오후 1:30+1 대한항공 직항 총 ₩487,681 왕복"
    p = parse_itinerary(li)
    assert p is not None
    assert p["price"] == 487681
    assert p["stops"] == 0
    assert p["dep_time"] == "09:05"
    assert p["arr_time"] == "13:30+1"

    assert parse_itinerary("₩300,000 편도 특가") is None  # 왕복 아님
    assert parse_itinerary("왕복 일정 안내") is None  # 가격 없음
    assert p["airline"] == "대한항공"
    via = parse_itinerary("오전 7:00 – 오후 11:20 경유 1회 총 ₩610,000 왕복")
    assert via["stops"] == 1
    unknown = parse_itinerary("총 ₩999,999 왕복")
    assert unknown["stops"] is None  # 직항/경유 문구 없으면 미상


def test_parse_itinerary_multi_carrier():
    """최저가가 '다구간 항공권'(가는편/오는편 항공사 다름)인 경우가 흔하다.

    2026-09-08 실측: 하노이·나트랑 최저가가 둘 다 다구간이었다. 가는 편 항공사만
    보고 "OO항공 직항 왕복"이라고 쓰면 사실과 달라져서 플래그로 남긴다.
    """
    solo = parse_itinerary("오전 9:05 – 오후 1:30 대한항공 직항 총 ₩487,681 왕복")
    assert solo["multi_carrier"] is False

    mixed = parse_itinerary(
        "오후 11:30 – 오전 6:45+1 다구간 항공권 티웨이항공 직항 ₩360,093 왕복")
    assert mixed["multi_carrier"] is True
    assert mixed["airline"] == "티웨이항공"
    assert mixed["dep_time"] == "23:30"
    assert mixed["arr_time"] == "06:45+1"


def test_prices_header_has_return_columns():
    """오는 편 열이 스키마에 있고, 직전 12열 헤더가 마이그레이션 대상에 남아 있어야
    기존 CSV 가 조용히 '알 수 없는 헤더'로 방치되지 않는다."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("collect_mod", "scripts/collect.py")
    C = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(C)
    for col in ("ret_dep_time", "ret_arr_time", "ret_airline", "multi_carrier"):
        assert col in C.NEW_HEADER
    assert C.NEW_HEADER[:12] in C.LEGACY_HEADERS


def test_leave_score_and_pick_pair():
    """연차 부담이 점수에 반영되고, itinerary 로 일정을 고를 수 있어야 한다.

    2026-09-08: 연차를 안 보던 때는 상위 후보가 죄다 연차 4~8일짜리였다.
    '연차를 아껴 쓰고 싶은 직장인' 블로그라 그건 정반대 결과다.
    """
    from blog import brief as B
    from datetime import date
    assert B._leave_score(0) == 1.0
    assert B._leave_score(1) == 1.0
    assert B._leave_score(6) == 0.0
    assert B._leave_score(3) > B._leave_score(5)   # 적을수록 높다
    assert B._leave_score(None) == 0.5             # 모르면 중립

    today = date(2026, 9, 8)
    cell = {"typical": 500000, "deal_pct": 40}
    cheap_long = {"price": 300000, "leave_days": 5, "nights": 7, "stops": "0",
                  "depart_date": "2026-10-01", "return_date": "2026-10-08"}
    dear_short = {"price": 330000, "leave_days": 1, "nights": 3, "stops": "0",
                  "depart_date": "2026-10-02", "return_date": "2026-10-05"}
    pairs = [cheap_long, dear_short]

    assert B.pick_pair(pairs, cell, today, None, "cheapest") is cheap_long
    assert B.pick_pair(pairs, cell, today, None, "min_leave") is dear_short
    # 3만원 차이면 연차 4일을 아끼는 쪽이 이겨야 한다
    assert B.pick_pair(pairs, cell, today, None, "auto") is dear_short
    assert B.pick_pair(pairs, cell, today, None,
                       "2026-10-01:2026-10-08") is cheap_long
    try:
        B.pick_pair(pairs, cell, today, None, "2020-01-01:2020-01-02")
    except ValueError:
        pass
    else:
        raise AssertionError("자료에 없는 일정은 거부해야 한다")


def test_airline_dict_covers_google_spellings():
    """구글이 쓰는 철자를 그대로 사전에 넣어야 한다.

    '스쿠트'만 있고 '스쿳항공'이 없어서 타이페이 관측의 51%가 '미상'으로 빠졌다
    (2026-09-09 실측: 최근 2주 전체의 15%, 롬복은 100%).
    """
    from collector.google_flights_crawler import extract_airline
    assert extract_airline("오후 11:00 스쿳항공 직항 ₩224,801 왕복") == "스쿠트항공"
    assert extract_airline("스쿠트 직항 ₩224,801 왕복") == "스쿠트항공"    # 별칭 통합
    assert extract_airline(
        "오전 12:50 다구간 항공권 홍콩 익스프레스항공 직항 ₩276,002 왕복"
    ) == "홍콩 익스프레스항공"
    assert extract_airline("심천항공 ₩300,000 왕복") == "심천항공"


def test_extract_airline():
    from collector.google_flights_crawler import extract_airline
    assert extract_airline("오전 8:00 대한항공 직항 ₩487,681 왕복") == "대한항공"
    assert extract_airline("... 티웨이 ... 왕복") == "티웨이항공"   # 별칭 -> 정식명
    assert extract_airline("... ANA ... 왕복") == "전일본공수"
    assert extract_airline("항공사 정보 없음") == ""
    # 가는편(먼저 등장) 항공사를 택함
    assert extract_airline("진에어 ... 제주항공 ...") == "진에어"


def test_classify_no_results():
    s, _ = classify_no_results("https://consent.google.com/x", "", 0, False)
    assert s == STATUS_CONSENT
    s, _ = classify_no_results("https://google.com/travel", "비정상적인 트래픽이 감지되었습니다", 3, False)
    assert s == STATUS_BLOCKED
    s, _ = classify_no_results("https://google.com/travel", "일치하는 항공편이 없습니다", 5, False)
    assert s == STATUS_NO_FLIGHTS
    s, d = classify_no_results("https://google.com/travel", "그냥 이상한 페이지", 40, False)
    assert s == STATUS_PARSE_ZERO and "₩" in d  # 통화 힌트
    s, _ = classify_no_results("https://google.com/travel", "가격은 있는데 왕복 파싱 실패 ₩", 40, True)
    assert s == STATUS_PARSE_ZERO
    # 리스트 자체가 안 렌더된 페이지(li 0개)는 '구조 변경'이 아니라 로드 실패로 분류
    s, _ = classify_no_results("https://google.com/travel", "빈 페이지", 0, False)
    assert s == STATUS_TIMEOUT
    # 구글 일시 오류 화면(2026-12-01 실측)은 '구조 변경'이 아니라 google_error.
    # 화면에 '반환된 결과가 없습니다'도 같이 떠서 no_flights 보다 먼저 판정해야 한다.
    body = "검색 결과 | 반환된 결과가 없습니다. | 죄송합니다. 오류가 발생했습니다. | 새로고침"
    s, _ = classify_no_results("https://google.com/travel", body, 13, False)
    assert s == STATUS_GOOGLE_ERROR


def test_take_shard_splits_evenly_without_overlap():
    from scripts.collect import take_shard
    specs = list(range(71))
    parts = [take_shard(specs, i, 3) for i in range(3)]
    assert sorted(sum(parts, [])) == specs          # 빠짐·중복 없음
    assert [len(p) for p in parts] == [24, 24, 23]
    assert parts[0][:3] == [0, 3, 6]                # 오래된 순서가 묶음마다 고르게
    assert take_shard(specs, 0, 1) == specs


def test_merge_shards():
    import json as _j, tempfile
    from scripts import merge_shards as M
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        prices = d / "prices.csv"; prices.write_bytes(b"h1,h2\r\nold,1\r\n")
        status = d / "status.json"
        status.write_text(_j.dumps({"routes": {"ICN-A": {"status": "ok"}, "ICN-B": {"status": "ok"}}}),
                          encoding="utf-8")
        for i, (row, st) in enumerate([("a,1", {"ICN-A": {"status": "parse_zero"}}),
                                       ("b,2", {"ICN-C": {"status": "ok"}})]):
            sd = d / f"shard-{i}"; sd.mkdir()
            (sd / "rows.csv").write_bytes(row.encode() + b"\r\n")
            (sd / "status.json").write_text(_j.dumps(st), encoding="utf-8")
        (d / "shard-2").mkdir()                    # 결과 없는 묶음도 견딘다
        n_rows, n_routes = M.merge([d / "shard-0", d / "shard-1", d / "shard-2"], prices, status)
        assert (n_rows, n_routes) == (2, 2)
        assert prices.read_bytes() == b"h1,h2\r\nold,1\r\na,1\r\nb,2\r\n"
        r = _j.loads(status.read_text(encoding="utf-8"))["routes"]
        assert r["ICN-A"]["status"] == "parse_zero" and r["ICN-B"]["status"] == "ok" and "ICN-C" in r


def test_date_candidates_short_window_unlocked():
    """min_nights 가 연휴 길이보다 커도(장거리 노선) 후보가 생성되어야 한다."""
    today = date(2026, 7, 23)
    for mn in (3, 5, 6, 7):
        cands = build_date_candidates(mn, today=today)
        assert cands, f"min_nights={mn}: 후보 0개"
        for depart, return_, is_holiday, window_id in cands:
            assert depart > today
            assert (return_ - depart).days >= mn
            assert is_holiday and window_id
    # 캡 준수
    assert len(build_date_candidates(3, max_pairs=5, today=today)) == 5


def test_priority_routes_boost_candidates():
    """PRIORITY_FILE 에 있는 노선은 후보 상한이 부스트되고, 파일이 없으면 빈 집합(무동작)이어야 한다."""
    import json
    import tempfile
    from scripts import collect

    tmp = Path(tempfile.mktemp(suffix=".json"))
    orig = collect.PRIORITY_FILE
    try:
        collect.PRIORITY_FILE = tmp
        assert collect.load_priority_routes() == set()  # 파일 없음 -> 무동작

        tmp.write_text(json.dumps(["icn-khh", " icn-han ", ""]), encoding="utf-8")
        assert collect.load_priority_routes() == {"ICN-KHH", "ICN-HAN"}
    finally:
        collect.PRIORITY_FILE = orig
        tmp.unlink(missing_ok=True)

    today = date(2026, 7, 23)
    base = build_date_candidates(3, max_pairs=collect.MAX_PAIRS_PER_ROUTE, today=today)
    boosted = build_date_candidates(
        3, max_pairs=int(collect.MAX_PAIRS_PER_ROUTE * collect.PRIORITY_BOOST), today=today
    )
    assert len(boosted) > len(base), "부스트된 상한이 더 많은 후보를 내야 한다"


def test_candidates_overlap_their_window():
    """후보 일정은 반드시 자기 연휴 윈도우와 겹쳐야 한다."""
    today = date(2026, 7, 23)
    windows = {w["id"]: w for w in get_holiday_windows()}
    for depart, return_, _hol, wid in build_date_candidates(6, today=today):
        w = windows[wid]
        assert depart <= w["end"] and return_ >= w["start"], (depart, return_, wid)


def test_baseline_avoids_holidays():
    today = date(2026, 7, 23)
    windows = get_holiday_windows()
    for depart, return_ in build_baseline_candidates(3, today=today):
        for w in windows:
            near = depart <= w["end"] + timedelta(days=3) and return_ >= w["start"] - timedelta(days=3)
            assert not near, f"평시 후보 {depart}~{return_} 가 연휴 {w['id']} 와 근접"


def test_build_matrix_deal():
    """특가율 = 그 연휴 통상 시세(중앙값) 대비 현재 최저가가 얼마나 싼지."""
    from scripts.build_dashboard_data import build_matrix_cell

    w = {"id": "2026-09-24", "start": date(2026, 9, 23), "end": date(2026, 9, 28)}
    today = date(2026, 7, 23)
    route = {"origin": "ICN", "destination": "NRT"}
    D1, D2 = "2026-07-21T01:00:00+00:00", "2026-07-22T01:00:00+00:00"
    mk = lambda dd, rd, price, hol, ts, stops="0": {
        "origin": "ICN", "destination": "NRT", "depart_date": dd, "return_date": rd,
        "price": price, "is_holiday_window": hol, "collected_at": ts,
        "dep_time": "", "arr_time": "", "stops": stops, "window_id": "2026-09-24" if hol else "",
    }
    # 3개 날짜쌍 x 2일 관측 = 6건. 각 쌍의 최신(D2) 최저가 = 500/460/510k, 최저 460k.
    holiday_rows = [
        mk("2026-09-23", "2026-09-26", 550000, True, D1),
        mk("2026-09-23", "2026-09-26", 500000, True, D2),
        mk("2026-09-24", "2026-09-27", 480000, True, D1),
        mk("2026-09-24", "2026-09-27", 460000, True, D2),
        mk("2026-09-25", "2026-09-28", 520000, True, D1),
        mk("2026-09-25", "2026-09-28", 510000, True, D2),
    ]
    offpeak = [
        mk("2026-08-25", "2026-08-28", 400000, False, D2),
        mk("2026-10-20", "2026-10-23", 380000, False, D2),
        mk("2026-11-03", "2026-11-06", 420000, False, D2),
    ]
    cell = build_matrix_cell(
        holiday_rows, offpeak, 1, w, route, today,
        today - timedelta(days=30), today - timedelta(days=60),
    )
    assert cell is not None
    assert cell["min_price"] == 460000
    assert cell["typical"] == 505000        # median([460,480,500,510,520,550]k)
    assert abs(cell["deal_pct"] - 8.9) < 0.1  # (505-460)/505
    assert cell["tier"] == "A"               # 관측 6건, 날짜쌍 3개
    assert cell["offpeak_baseline"] == 400000  # 참고용 평시 중앙값
    assert abs(cell["offpeak_ratio"] - 1.15) < 0.001

    # 관측이 적으면(1건) tier C — 통상 시세 신뢰 불가
    cell_c = build_matrix_cell(
        [mk("2026-09-23", "2026-09-26", 500000, True, D2)], [], 1, w, route, today,
        today - timedelta(days=30), today - timedelta(days=60),
    )
    assert cell_c["tier"] == "C" and cell_c["min_price"] == 500000


def test_matrix_pairs_keep_all_candidates_with_prev_price():
    """셀은 후보를 미리 추리지 않고 전부 싣고, 날짜쌍별 직전 관측가를 함께 준다.

    거르는 일은 프론트(연차 상한/직항·경유)가 사용자 선택을 받은 뒤에 하므로,
    빌드 단계에서 줄이면 필터가 찾을 대상 자체가 사라진다. 예전 (가격, 덤휴일)
    파레토 프런티어는 '가장 싼 일정이 덤 휴일도 최대'인 칸에서 나머지를 전부
    버려, 연차를 적게 쓰는 짧은 일정이 필터에 걸리지 않는 회귀가 있었다.
    """
    from scripts.build_dashboard_data import build_matrix_cell

    w = {"id": "2026-10-05", "start": date(2026, 10, 3), "end": date(2026, 10, 12)}
    today = date(2026, 8, 5)
    route = {"origin": "ICN", "destination": "KHH"}
    D1, D2 = "2026-08-03T01:00:00+00:00", "2026-08-04T01:00:00+00:00"
    mk = lambda dd, rd, price, ts: {
        "origin": "ICN", "destination": "KHH", "depart_date": dd, "return_date": rd,
        "price": price, "is_holiday_window": True, "collected_at": ts,
        "dep_time": "", "arr_time": "", "stops": "0", "window_id": "2026-10-05",
    }
    rows = [
        # 최저가이면서 덤 휴일도 최대인 일정 — 옛 로직에선 이 하나만 남았다
        mk("2026-10-03", "2026-10-12", 380000, D1),
        mk("2026-10-03", "2026-10-12", 370830, D2),
        # 더 비싸고 덤 휴일도 적지만, 연차를 1개만 쓰는 일정
        mk("2026-10-03", "2026-10-06", 398730, D2),
        # 관측이 한 번뿐인 일정 -> prev_price 는 None
        mk("2026-10-04", "2026-10-08", 413011, D2),
    ]
    cell = build_matrix_cell(
        rows, [], 1, w, route, today,
        today - timedelta(days=30), today - timedelta(days=60),
    )
    pairs = {(p["depart_date"], p["return_date"]): p for p in cell["pairs"]}
    assert len(pairs) == 3, f"후보 3개가 다 남아야 하는데 {len(pairs)}개"

    # 연차 1개짜리 일정이 살아남아야 프론트의 연차 상한 필터가 찾을 수 있다
    short = pairs[("2026-10-03", "2026-10-06")]
    assert short["leave_days"] == 1

    # pairs[0] 은 여전히 최저가 (min_price/best/특가율 기준이 흔들리면 안 됨)
    assert cell["pairs"][0]["price"] == cell["min_price"] == 370830
    assert cell["best"]["return_date"] == "2026-10-12"

    # 직전 관측가: 두 번 관측된 일정만 값이 있고, 한 번뿐이면 None
    assert pairs[("2026-10-03", "2026-10-12")]["prev_price"] == 380000
    assert pairs[("2026-10-04", "2026-10-08")]["prev_price"] is None


def test_group_routes_nights_variants():
    """같은 (o,d)에 박수가 다른 모니터가 있으면 값별 후보가 모두 크롤되어야 한다."""
    routes = [
        {"origin": "ICN", "destination": "NRT", "min_nights": 3, "max_stops": 1},
        {"origin": "ICN", "destination": "NRT", "min_nights": 7, "max_stops": 0, "id": "ICN-NRT-d"},
    ]
    specs = group_routes(routes)
    assert len(specs) == 1
    assert specs[0][4] == [3, 7]  # nights_variants
    assert specs[0][5] == 1       # max_stops 는 가장 넓은 정책


def test_latest_min_same_timestamp_cluster():
    """같은 시각에 저장된 클래스별(직항/경유) 행 중 최저가를 '현재값'으로 골라야 한다."""
    from scripts.build_dashboard_data import _latest_min
    rows = [
        {"collected_at": "2026-07-23T01:00:00+00:00", "price": 500000},
        {"collected_at": "2026-07-23T01:00:00+00:00", "price": 460000},
        {"collected_at": "2026-07-22T01:00:00+00:00", "price": 300000},
    ]
    picked = _latest_min(rows)
    assert picked["price"] == 460000  # 과거의 30만원도, 같은 시각의 50만원도 아님


def test_window_id_stable_during_window():
    """연휴가 진행 중이어도(첫 공휴일이 지나도) 윈도우 id 가 유지되어야 한다.

    today 필터를 블록 구성 '전'에 적용하던 버그: 2026-09-25 시점에 추석 id 가
    2026-09-24 -> 2026-09-25 로 밀리며 window_id 태깅 행이 matrix 에서 고아가 됐다.
    """
    import holidays as hol

    class FakeDate(date):
        @classmethod
        def today(cls):
            return date(2026, 9, 25)

    orig = hol.date
    hol.date = FakeDate
    try:
        ids = {w["id"]: w for w in hol.get_holiday_windows()}
    finally:
        hol.date = orig
    assert "2026-09-24" in ids, f"추석 id 가 유지되어야 함: {sorted(ids)}"
    w = ids["2026-09-24"]
    assert w["label"] == "추석"


def test_prune_prices_removes_only_old_rows():
    """가지치기: PRUNE_RETENTION_DAYS보다 오래된 관측치만 지우고, 최근 행은 그대로 둔다."""
    import csv
    import tempfile

    from scripts import prune_prices

    today = date(2026, 7, 27)
    old_day = (today - timedelta(days=prune_prices.PRUNE_RETENTION_DAYS + 5)).isoformat()
    recent_day = (today - timedelta(days=5)).isoformat()
    fieldnames = [
        "origin", "destination", "depart_date", "return_date", "price",
        "is_holiday_window", "collected_at", "dep_time", "arr_time", "stops",
        "window_id", "airline",
    ]
    mk = lambda day, price: {
        "origin": "ICN", "destination": "NRT", "depart_date": "2026-09-23", "return_date": "2026-09-26",
        "price": price, "is_holiday_window": "1", "collected_at": f"{day}T01:00:00+00:00",
        "dep_time": "", "arr_time": "", "stops": "0", "window_id": "2026-09-24", "airline": "",
    }
    rows = [mk(old_day, "500000"), mk(recent_day, "480000")]

    with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False, newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
        tmp_path = Path(f.name)

    orig_file = prune_prices.PRICES_FILE
    prune_prices.PRICES_FILE = tmp_path
    try:
        # dry-run은 오래된 행이 있어도 파일을 바꾸지 않아야 한다
        prune_prices.prune(dry_run=True, today=today)
        with open(tmp_path, encoding="utf-8", newline="") as f:
            assert len(list(csv.DictReader(f))) == 2, "dry-run인데 파일이 바뀜"

        prune_prices.prune(today=today)
        with open(tmp_path, encoding="utf-8", newline="") as f:
            kept = list(csv.DictReader(f))
        assert len(kept) == 1, f"오래된 행만 제거되고 1행 남아야 하는데 {len(kept)}행: {kept}"
        assert kept[0]["price"] == "480000"
    finally:
        prune_prices.PRICES_FILE = orig_file
        tmp_path.unlink(missing_ok=True)


def test_destmeta_covers_all_destinations():
    """routes.json 의 모든 목적지가 destmeta.js 에 등록되어 있어야 한다 (컨셉 필터/기후 배지)."""
    import json
    import re

    root = Path(__file__).parent.parent
    routes = json.loads((root / "data" / "routes.json").read_text(encoding="utf-8"))
    dests = {r["destination"] for r in routes}
    js = (root / "docs" / "destmeta.js").read_text(encoding="utf-8")
    entries = dict(re.findall(r"d\('([A-Z]{3})',\s*'([^']+)'", js))
    missing = dests - set(entries)
    assert not missing, f"destmeta.js 에 없는 목적지: {sorted(missing)}"
    allowed = {"휴양", "도시", "대자연"}
    for iata, concepts in entries.items():
        tags = set(concepts.split("+"))
        assert tags and tags <= allowed, f"{iata}: 잘못된 컨셉 태그 {tags - allowed}"
    # 강수 시즌 문자열은 반드시 12자(1~12월)
    for m in re.finditer(r"d\('([A-Z]{3})'[^)]*'([dmw]+)'\)", js):
        assert len(m.group(2)) == 12, f"{m.group(1)}: r 문자열이 {len(m.group(2))}자 (12자여야 함)"


# =============================================================================
# 블로그 파이프라인 (blog/, scripts/blog_*.py)
# =============================================================================

def _cell(min_price=277300, typical=585400, n_obs=41, n_pairs=5, deal=52.6,
          depart="2026-11-01", ret="2026-11-05", price=None, **extra):
    """손으로 만든 matrix 셀. build_matrix_cell 의 출력 모양을 흉내낸다."""
    pair = {
        "price": price if price is not None else min_price,
        "prev_price": min_price, "depart_date": depart, "return_date": ret,
        "depart_weekday": "토", "return_weekday": "수", "nights": 4, "days": 5,
        "leave_days": 2, "bonus_days": 1, "stops": "0", "airline": "에어서울",
        "dep_time": "08:45", "arr_time": "10:30", "booking_url": "https://x/",
    }
    cell = {
        "min_price": min_price, "typical": typical, "deal_pct": deal,
        "tier": "A", "n_obs": n_obs, "n_pairs": n_pairs,
        "offpeak_baseline": 509250, "offpeak_ratio": 0.54,
        "pairs": [pair], "best": pair,
    }
    cell.update(extra)
    return cell


def test_blog_rejects_implausible_prices():
    """실제 버그의 회귀 테스트.

    data/prices.csv 에 ₩333 같은 통화/렌더 아티팩트가 15행 들어와 있어서
    matrix.json 에 '밀라노 왕복 755원 (tier A, 할증률 99.9%)' 셀이 만들어져 있다.
    저장소 상류에는 하한선 검사가 없으므로 블로그 쪽에서 반드시 걸러야 한다.
    """
    from blog import data as D

    assert D.is_plausible_price(291300, typical=615582)   # 실제 추석 특가
    assert D.is_plausible_price(277300, typical=585400)
    assert not D.is_plausible_price(755, typical=1293800)  # 밀라노 아티팩트
    assert not D.is_plausible_price(1161, typical=598600)  # 울란바토르 아티팩트
    assert not D.is_plausible_price(337)
    assert not D.is_plausible_price(0)
    assert not D.is_plausible_price(None)
    # 하한선 자체
    assert not D.is_plausible_price(D.PRICE_FLOOR_KRW - 1)
    assert D.is_plausible_price(D.PRICE_FLOOR_KRW + 1)

    today = date(2026, 10, 1)
    assert D.is_usable_cell(_cell(), today=today)
    assert not D.is_usable_cell(_cell(min_price=755, typical=1293800, price=755),
                                today=today)


def test_blog_thin_data_guardrail():
    """관측이 얇거나 출발이 코앞이면 글감으로 쓰지 않는다."""
    from blog import data as D

    today = date(2026, 10, 1)
    assert not D.is_usable_cell(_cell(n_obs=2), today=today)
    assert not D.is_usable_cell(_cell(n_pairs=1), today=today)
    assert not D.is_usable_cell(_cell(deal=99.9), today=today)   # 말이 안 되는 할증률
    # 출발이 리드타임 안쪽이면 그 일정은 빠지고, 남는 게 없으면 셀도 못 쓴다
    soon = _cell(depart="2026-10-03", ret="2026-10-07")
    assert D.usable_pairs(soon, today=today) == []
    assert not D.is_usable_cell(soon, today=today)


def test_blog_stale_data_guardrail():
    from datetime import datetime, timezone
    from blog import data as D

    now = datetime(2026, 9, 7, 12, 0, tzinfo=timezone.utc)
    fresh = {"generated_at": "2026-09-07T06:00:00+00:00"}
    stale = {"generated_at": "2026-09-05T06:00:00+00:00"}
    assert D.assert_fresh(fresh, now) < D.MAX_DATA_AGE_HOURS
    try:
        D.assert_fresh(stale, now)
        raise AssertionError("오래된 데이터인데 통과했다")
    except D.StaleDataError:
        pass


def test_blog_wow_needs_enough_points():
    """주간 비교는 양쪽에 관측이 충분할 때만. 아니면 '내렸다'를 쓸 근거가 없다."""
    from blog import data as D

    today = date(2026, 9, 14)

    def series(days_prices):
        return [{"t": (today - timedelta(days=d)).isoformat(), "min": p}
                for d, p in days_prices]

    assert D.wow_change(series([(0, 300000), (1, 310000)]), today) is None
    full = series([(0, 300000), (2, 305000), (4, 310000),
                   (7, 400000), (9, 410000), (11, 420000)])
    w = D.wow_change(full, today)
    assert w["now"] == 300000 and w["prev"] == 400000
    assert w["pct"] == -25.0
    # 아티팩트 포인트는 계산에서 빠진다
    dirty = full + [{"t": today.isoformat(), "min": 755}]
    assert D.wow_change(dirty, today)["now"] == 300000


def test_blog_climate_matches_destmeta():
    """감성 문장도 destmeta 값을 벗어나면 안 되므로, 파서가 정확해야 한다."""
    from blog import data as D

    dm = D.parse_destmeta()
    # KMI: 'ddmmwwwwmmdd' -> 1월 건기, 7월 우기, 12월 건기
    assert D.climate_for("KMI", 1, dm)["rain"] == "건기"
    assert D.climate_for("KMI", 7, dm)["rain"] == "우기"
    assert D.climate_for("KMI", 12, dm)["rain"] == "건기"
    assert D.climate_for("KMI", 12, dm)["temp"] == 14
    assert D.climate_for("없는공항", 5, dm) is None


def test_blog_destmeta_parser_matches_smoke_regex():
    """blog/data.py 의 파서와 이 파일의 기존 정규식이 같은 목적지를 봐야 한다."""
    import re
    from blog import data as D

    root = Path(__file__).parent.parent
    js = (root / "docs" / "destmeta.js").read_text(encoding="utf-8")
    legacy = set(re.findall(r"d\('([A-Z]{3})',\s*'[^']+'", js))
    assert set(D.parse_destmeta()) == legacy


def test_blog_slug_is_filesystem_safe():
    import re as _re
    from blog import store as S

    assert S.slugify("인천→도쿄 🇯🇵", "route") == "route"   # 한글은 ASCII 로 못 옮긴다
    assert S.slugify("ICN-KMI") == "icn-kmi"
    assert S.slugify("2026-09-24") == "2026-09-24"
    assert S.slugify("con") == "post"                       # Windows 예약 장치명
    assert S.slugify("  ") == "post"
    slug = S.post_slug(date(2026, 9, 7), "ICN-KMI", "2026-09-24")
    assert slug == "2026-09-07-icn-kmi-2026-09-24"
    assert _re.match(r"^[a-z0-9][a-z0-9-]{0,80}$", slug)
    assert not set(slug) & set('<>:"/\\|?*')


def test_blog_ledger_roundtrip():
    import json
    import tempfile
    from blog import store as S

    tmp = Path(tempfile.mktemp(suffix=".json"))
    orig = S.LEDGER_FILE
    try:
        S.LEDGER_FILE = tmp
        assert S.load_ledger() == {"version": 1, "posts": []}   # 파일 없음
        led = S.load_ledger()
        for i in range(S.LEDGER_KEEP + 5):
            S.append_entry(led, {"slug": f"s{i}", "date": "2026-09-07", "dest": "KMI"})
        S.save_ledger(led)
        again = S.load_ledger()
        assert len(again["posts"]) == S.LEDGER_KEEP     # 오래된 것부터 잘린다
        assert again["posts"][-1]["slug"] == f"s{S.LEDGER_KEEP + 4}"
        assert "updated_at" in again

        today = date(2026, 9, 7)
        recent = {"posts": [
            {"date": "2026-09-05", "dest": "KMI"},
            {"date": "2026-08-01", "dest": "NRT"},
        ]}
        assert S.recent_dests(recent, today, 21) == {"KMI"}
    finally:
        S.LEDGER_FILE = orig
        tmp.unlink(missing_ok=True)


def test_blog_render_parses_draft():
    from blog import render as R

    draft = (
        "---\n"
        "title: 추석 다카마쓰 항공권\n"
        "tags: [다카마쓰항공권, 다카마쓰여행]\n"
        "monitor_id: ICN-TAK\n"
        "window_id: 2026-09-24\n"
        "---\n\n"
        "첫 줄이에요.\n둘째 줄이에요.\n\n"
        "## 소제목\n\n"
        "**볼드**와 [링크](https://example.com/a) 예요.\n\n"
        "> 가는 편: 08:45\n> 오는 편: 12:30\n\n"
        "- 하나\n- 둘\n\n"
        "| 항공사 | 가격 |\n|---|---|\n| **에어서울** | 277,300원 |\n\n"
        "---\n\n"
        "[[CARD:price]]\n\n"
        "===\n\n"
        "[[PHOTO: 리츠린 공원]]\n"
    )
    meta, body = R.parse_front_matter(draft)
    assert meta["title"] == "추석 다카마쓰 항공권"
    assert meta["tags"] == ["다카마쓰항공권", "다카마쓰여행"]
    assert meta["monitor_id"] == "ICN-TAK"

    blocks = R.parse_body(body)
    kinds = [b["type"] for b in blocks]
    # 표는 이미지 카드, '---' 는 구분선 (2026-09-14: 붙여넣기로는 표가 평문이 된다)
    assert kinds == ["html", "card", "divider", "card", "divider", "photo"], kinds
    assert blocks[2]["style"] == "default" and blocks[4]["style"] == "line1"
    h = blocks[0]["content"]
    assert "<p>첫 줄이에요.<br>둘째 줄이에요.</p>" in h
    assert "<h3>소제목</h3>" in h
    assert "<strong>볼드</strong>" in h
    assert '<a href="https://example.com/a">링크</a>' in h
    assert "<blockquote>가는 편: 08:45<br>오는 편: 12:30</blockquote>" in h
    assert "<ul><li>하나</li><li>둘</li></ul>" in h
    assert "<table" not in h
    assert blocks[1]["card"] == "table1"
    assert blocks[1]["rows"] == [["항공사", "가격"], ["에어서울", "277,300원"]]   # 구분행·볼드 제거
    assert "277,300원" in R.blocks_to_text(blocks)   # 금액 검증에 표 숫자가 들어간다
    assert blocks[3]["card"] == "price"
    assert blocks[5]["hint"] == "리츠린 공원"


def test_blog_render_uses_allowed_tags_only():
    """SmartEditor 가 지우는 태그·속성이 본문에 들어가면 안 된다."""
    from blog import render as R

    body = ("<script>alert(1)</script> 와 <b onclick='x'>주입</b> 시도\n\n"
            "## 제목 & 기호\n\n[[PHOTO: x]]\n")
    blocks = R.parse_body(body)
    assert R.used_tags(blocks) <= R.ALLOWED_TAGS, R.used_tags(blocks)
    joined = "".join(b.get("content", "") for b in blocks)
    # 태그로 살아남은 게 없어야 한다. "onclick" 이라는 글자 자체는 이스케이프된
    # 본문 텍스트로 남는 게 정상이므로, 여는 꺾쇠가 붙은 형태만 본다.
    assert "<script" not in joined
    assert "<b " not in joined and "<b>" not in joined
    assert "&lt;script&gt;" in joined              # 이스케이프되어 텍스트로 남는다
    assert "&amp;" in joined


def test_blog_front_matter_requires_delimiters():
    from blog import render as R

    for bad in ("제목만 있는 글", "---\ntitle: x\n본문"):
        try:
            R.parse_front_matter(bad)
            raise AssertionError(f"머리말이 잘못됐는데 통과했다: {bad!r}")
        except R.DraftError:
            pass


def test_blog_validate_rejects_unbacked_price():
    """본문 금액은 자료에 있는 값(또는 값들의 차이)이어야 한다."""
    import importlib
    from blog import render as R

    bs = importlib.import_module("scripts.blog_save")
    best = dict(_cell()["best"])
    # 왕복 항공사는 둘 다 채워져야 저장된다 (2026-09-09 규칙). 없으면 validate 가
    # 금액과 무관한 오류를 하나 더 얹어서 이 테스트의 == [] 가 깨진다.
    best.update(airline="대한항공", ret_airline="대한항공")
    mat = {
        "cell": _cell(), "best": best, "alternatives": [],
        "airlines": [{"price": 529500, "airline": "ANA", "stops": "1",
                      "dep_time": "19:55", "arr_time": "21:25"}],
        "history": {"min_30d": 262300, "avg_30d": None, "wow": {"now": 1, "prev": 2}},
        "climate": {"rain": "우기", "temp": 28, "humidity": 73, "concepts": ["도시"]},
    }
    ok = bs.known_prices(mat)
    assert 277300 in ok and 585400 in ok and 529500 in ok
    assert (585400 - 277300) in ok            # 차이도 글에 자주 쓴다
    assert 999999 not in ok

    meta = {"title": "제목", "monitor_id": "ICN-TAK", "window_id": "2026-09-24",
            "tags": ["a", "b", "c"]}
    blocks = R.parse_body("본문 277,300원 이에요.\n\n[[PHOTO: x]]\n")
    assert bs.validate(meta, blocks, "본문 277,300원 이에요.", mat) == []

    errs = bs.validate(meta, blocks, "본문 999,999원 이에요.", mat)
    assert any("자료에 없는 금액" in e for e in errs), errs


def test_blog_validate_rejects_hype_and_missing_photo():
    import importlib
    from blog import render as R

    bs = importlib.import_module("scripts.blog_save")
    mat = {
        "cell": _cell(), "best": _cell()["best"], "alternatives": [], "airlines": [],
        "history": {"min_30d": None, "avg_30d": None, "wow": None},
        "climate": None,
    }
    meta = {"title": "제목", "monitor_id": "ICN-TAK", "window_id": "2026-09-24",
            "tags": ["a", "b", "c"]}

    errs = bs.validate(meta, R.parse_body("역대급 특가예요\n\n[[PHOTO: x]]\n"),
                       "역대급 특가예요", mat)
    assert any("과장 표현" in e for e in errs), errs

    errs = bs.validate(meta, R.parse_body("담백한 글이에요\n"), "담백한 글이에요", mat)
    assert any("PHOTO" in e for e in errs), errs

    # 주간 관측이 없는데 '내렸다'를 쓰면 막는다
    errs = bs.validate(meta, R.parse_body("가격이 내렸어요\n\n[[PHOTO: x]]\n"),
                       "가격이 내렸어요", mat)
    assert any("내렸다" in e for e in errs), errs

    # 기후 자료가 없는데 날씨를 쓰면 막는다
    errs = bs.validate(meta, R.parse_body("건기라 좋아요\n\n[[PHOTO: x]]\n"),
                       "건기라 좋아요", mat)
    assert any("기후" in e for e in errs), errs

    # 태그 개수/형식
    bad = dict(meta, tags=["a b", "#c"])
    errs = bs.validate(bad, R.parse_body("글\n\n[[PHOTO: x]]\n"), "글", mat)
    assert any("태그" in e for e in errs), errs


def test_blog_airline_compare_uses_one_snapshot():
    """여러 날의 최저가를 섞으면 표가 본문 최저가보다 싸져서 독자가 혼란스럽다."""
    import tempfile
    from blog import brief as B

    root = Path(tempfile.mkdtemp())
    (root / "data").mkdir()
    (root / "data" / "prices.csv").write_text(
        "origin,destination,depart_date,return_date,price,is_holiday_window,"
        "collected_at,dep_time,arr_time,stops,window_id,airline\r\n"
        # 지난주(더 쌌던) 수집 — 표에 들어오면 안 된다
        "ICN,TAK,2026-11-01,2026-11-05,262300,1,2026-09-01T00:00:00+00:00,"
        "08:45,10:30,0,2026-11-01,에어서울\r\n"
        # 최신 수집
        "ICN,TAK,2026-11-01,2026-11-05,277300,1,2026-09-06T00:00:00+00:00,"
        "08:45,10:30,0,2026-11-01,에어서울\r\n"
        "ICN,TAK,2026-11-01,2026-11-05,529500,1,2026-09-06T00:00:00+00:00,"
        "19:55,21:25,1,2026-11-01,전일본공수\r\n"
        # 아티팩트는 아예 안 보인다
        "ICN,TAK,2026-11-01,2026-11-05,333,1,2026-09-06T00:00:00+00:00,"
        "08:45,10:30,0,2026-11-01,진에어\r\n"
        # 다른 일정은 비교 대상이 아니다
        "ICN,TAK,2026-11-02,2026-11-06,199000,1,2026-09-06T00:00:00+00:00,"
        "08:45,10:30,0,2026-11-01,진에어\r\n",
        encoding="utf-8",
    )
    rows = B.airline_compare(root, "ICN", "TAK", "2026-11-01", "2026-11-05",
                             today=date(2026, 9, 7))
    assert [r["airline"] for r in rows] == ["에어서울", "전일본공수"]
    assert rows[0]["price"] == 277300          # 지난주의 262,300 이 아니다
    assert all(r["collected_at"] == "2026-09-06T00:00:00+00:00" for r in rows)


def test_blog_posts_match_ledger():
    """result/ 의 글과 원장이 어긋나지 않아야 한다 (실제 파일 정합성)."""
    import json
    from blog import store as S

    if not S.POSTS_DIR.exists():
        return
    # result/ 에는 글 말고도 조사 문서·이미지 폴더가 같이 있다 — post.json 있는 폴더만 글이다
    dirs = {d.name for d in S.POSTS_DIR.iterdir() if S.is_post_dir(d)}
    led = {p["slug"] for p in S.load_ledger().get("posts", [])}
    assert dirs <= led, f"원장에 없는 글: {sorted(dirs - led)}"
    for d in dirs:
        post = json.loads((S.POSTS_DIR / d / "post.json").read_text(encoding="utf-8"))
        assert post["slug"] == d
        assert post["title"] and post["blocks"]
        for b in post["blocks"]:
            if b["type"] == "card":
                assert (S.POSTS_DIR / d / b["file"]).exists(), f"{d}: {b['file']} 없음"


def test_same_itinerary_stats_nonstop_only_excludes_cheapest():
    """할인율 = 같은 일정 2위(다른 항공사 최저 직항) 대비 (사용자 정의 2026-09-14). 경유편은 빠진다."""
    from collector.google_flights_crawler import same_itinerary_stats
    its = [
        {"price": 474200, "stops": 0, "airline": "에어서울", "dep_time": "20:55", "arr_time": "23:40"},
        {"price": 474200, "stops": 0, "airline": "에어서울", "dep_time": "20:55", "arr_time": "20:55"},  # 안쪽 li 중복(도착시각 오독)
        {"price": 557600, "stops": 0, "airline": "진에어", "dep_time": "20:30", "arr_time": "23:15"},
        {"price": 577200, "stops": 0, "airline": "티웨이항공", "dep_time": "21:35", "arr_time": "00:25+1"},
        {"price": 672100, "stops": 0, "airline": "제주항공", "dep_time": "09:10", "arr_time": "12:10"},
        {"price": 551400, "stops": 1, "airline": "필리핀항공", "dep_time": "20:30", "arr_time": "13:10+1"},
    ]
    assert same_itinerary_stats(its) == {"nonstop_n": 4, "nonstop_others_median": 577200,
                                         "runnerup_price": 557600, "runnerup_airline": "진에어"}
    assert same_itinerary_stats([its[0]]) == {"nonstop_n": 1, "nonstop_others_median": None,
                                              "runnerup_price": None, "runnerup_airline": ""}


def test_runnerup_skips_same_airline_and_keeps_unknown():
    """2위는 최저가와 **다른 항공사** 중 최저. 같은 항공사 다른 시간대(동일 운임)는 건너뛴다.

    2026-09-14 호치민 실측: 비엣젯 10:50·21:15 둘 다 350,257원 → 그대로 2위로 치면 0%.
    이름을 못 읽은 항공사는 다른 항공사로 친다(빼면 2위가 비싸져 할인율이 부풀려진다).
    """
    from collector.google_flights_crawler import same_itinerary_stats
    its = [
        {"price": 350257, "stops": 0, "airline": "비엣젯", "dep_time": "10:50"},
        {"price": 350257, "stops": 0, "airline": "비엣젯", "dep_time": "21:15"},
        {"price": 447200, "stops": 0, "airline": "에어프레미아", "dep_time": "19:20"},
        {"price": 583800, "stops": 0, "airline": "베트남항공", "dep_time": "10:35"},
    ]
    st = same_itinerary_stats(its)
    assert (st["runnerup_price"], st["runnerup_airline"]) == (447200, "에어프레미아")
    unknown = its[:2] + [{"price": 400000, "stops": 0, "airline": "", "dep_time": "00:10"}] + its[2:]
    assert same_itinerary_stats(unknown)["runnerup_price"] == 400000
    # 최저가 항공사를 모르면 2위를 정할 수 없다
    anon = [{"price": 300000, "stops": 0, "airline": "", "dep_time": "01:00"}] + its
    assert same_itinerary_stats(anon)["runnerup_price"] is None


def test_same_itin_fields_uses_runnerup_and_nonstop():
    from scripts.build_dashboard_data import same_itin_fields
    ok = same_itin_fields({"price": "350257", "stops": "0", "nonstop_n": "11",
                           "runnerup_price": "447200", "runnerup_airline": "에어프레미아"})
    assert ok["same_itin_deal_pct"] == 21.7 and ok["runnerup_airline"] == "에어프레미아"
    old = same_itin_fields({"price": "474200", "stops": "0", "nonstop_n": "4", "nonstop_others_median": "577200"})
    assert old["same_itin_deal_pct"] is None           # 9/14 이전 수집분: 중앙값으로 대신 채우지 않는다
    none = same_itin_fields({"price": "474200", "stops": "0"})
    assert none["same_itin_deal_pct"] is None
    via = same_itin_fields({"price": "551400", "stops": "1", "runnerup_price": "577200"})
    assert via["same_itin_deal_pct"] is None           # 경유 행은 대상 아님


def test_migrate_12col_prices_to_new_header():
    """옛 12열 prices.csv 를 20열 헤더로 옮길 때 기존 행이 빈 칸으로 채워져야 한다."""
    import csv, tempfile
    import scripts.collect as C
    old_header = C.NEW_HEADER[:12]
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "prices.csv"
        with open(f, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh); w.writerow(old_header)
            w.writerow(["ICN", "DAD", "2026-10-03", "2026-10-11", "474200", "1",
                        "2026-09-13T00:00:00+00:00", "20:55", "23:40", "0", "2026-10-05", "에어서울"])
        saved = C.PRICES_FILE
        C.PRICES_FILE = f
        try:
            C.migrate_prices_file()
        finally:
            C.PRICES_FILE = saved
        rows = list(csv.reader(open(f, encoding="utf-8")))
    assert rows[0] == C.NEW_HEADER and len(rows[0]) == 24
    assert len(rows[1]) == 24 and rows[1][11] == "에어서울" and rows[1][16:] == [""] * 8


def test_migrate_18col_prices_to_runnerup_header():
    """9/14 운영 prices.csv 는 18열이다. 2위 2열이 붙어도 기존 통계 값은 그대로여야 한다."""
    import csv, tempfile
    import scripts.collect as C
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "prices.csv"
        with open(f, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh); w.writerow(C.NEW_HEADER[:18])
            w.writerow(["ICN", "DAD", "2026-10-03", "2026-10-11", "474200", "1",
                        "2026-09-13T00:00:00+00:00", "20:55", "23:40", "0", "2026-10-05", "에어서울",
                        "", "", "", "0", "11", "781010"])
        saved = C.PRICES_FILE
        C.PRICES_FILE = f
        try:
            C.migrate_prices_file()
        finally:
            C.PRICES_FILE = saved
        rows = list(csv.reader(open(f, encoding="utf-8")))
    assert rows[0] == C.NEW_HEADER
    assert rows[1][16:] == ["11", "781010"] + [""] * 6


def test_parse_itinerary_reads_airports():
    """구간 공항을 읽어야 김포 출발편을 가려 적을 수 있다 (2026-09-22 가오슝)."""
    from collector.google_flights_crawler import parse_itinerary
    t = ("오전 9:45 – 오후 12:00 제주항공 3시간 15분 GMP–KHH 직항 ₩390,006 왕복")
    assert parse_itinerary(t)["airports"] == "GMP-KHH"
    t2 = ("오후 4:00 – 오후 7:45 다구간 항공권 타이거항공 타이완 2시간 45분 KHH–GMP 직항 ₩390,006 왕복")
    p2 = parse_itinerary(t2)
    assert p2["airports"] == "KHH-GMP" and p2["multi_carrier"] and p2["airline"] == "타이거항공 타이완"


def test_booking_url_nonstop_prefix():
    """'Nonstop' 검색어가 양방향 직항 필터로 읽힌다 (2026-09-22 세부 실측)."""
    from collector.google_flights_crawler import build_booking_url
    u = build_booking_url("ICN", "CEB", date(2026, 10, 5), date(2026, 10, 12), dest_city="Cebu", nonstop=True)
    assert "q=Nonstop%20flights%20from%20Seoul%20to%20Cebu" in u and u.endswith("&hl=ko&curr=KRW")
    assert "q=Flights%20from" in build_booking_url("ICN", "CEB", date(2026, 10, 5), date(2026, 10, 12))


def test_fetch_result_takes_nonstop_class_from_nonstop_query():
    """경유 허용 노선은 경유 클래스를 필터 없는 검색에서, 직항 클래스를 Nonstop 검색에서 받는다."""
    from collector.google_flights_crawler import PriceCrawlerSession, STATUS_OK

    class Page:
        def close(self): pass

    class Ctx:
        def new_page(self): return Page()

    s = PriceCrawlerSession.__new__(PriceCrawlerSession)
    s._browser_context = Ctx()
    seen = []

    def fake_scan(page, url, timeout_ms):
        nonstop = "Nonstop" in url
        seen.append(nonstop)
        if nonstop:   # 양방향 직항만 — 제주항공 677,700
            return STATUS_OK, [{"price": 677700, "stops": 0, "airline": "제주항공", "dep_time": "20:55"},
                               {"price": 1001800, "stops": 0, "airline": "대한항공", "dep_time": "20:05"}], ""
        # 필터 없는 검색: 세부퍼시픽 '직항' 440,000 은 오는 편이 경유라 버려야 한다
        return STATUS_OK, [{"price": 440000, "stops": 0, "airline": "세부퍼시픽", "dep_time": "21:35"},
                           {"price": 473100, "stops": 1, "airline": "세부퍼시픽", "dep_time": "06:35"}], ""
    s._scan_page = fake_scan
    r = s.fetch_result("ICN", "CEB", date(2026, 10, 5), date(2026, 10, 12),
                       max_stops=1, with_return=False, nonstop_query=True)
    assert seen == [False, True]
    assert r["by_stops"][0]["price"] == 677700 and r["by_stops"][0]["query"] == "nonstop"
    assert r["by_stops"][0]["runnerup_price"] == 1001800
    assert r["by_stops"][1]["price"] == 473100
    seen.clear()
    r0 = s.fetch_result("ICN", "CEB", date(2026, 10, 5), date(2026, 10, 12),
                        max_stops=0, with_return=False, nonstop_query=True)
    assert seen == [True] and set(r0["by_stops"]) == {0}


def test_nonstop_check_labels():
    from blog import data as D
    assert D.nonstop_check({"stops": "1"}) == "경유"
    assert D.nonstop_check({"stops": "0"}) == "오는 편 미확인"
    assert D.nonstop_check({"stops": "0", "nonstop_query": True}) == "양방향 직항"
    assert D.nonstop_check({"stops": "0", "ret_stops": 1}) == "오는 편 경유"
    assert D.nonstop_check({"stops": "0", "nonstop_query": True, "multi_carrier": True,
                            "airports": "GMP-KHH"}) == "편도 2장 · 김포"


# =============================================================================
# 가격 단위 혼입 (2026-10-16): USD 금액이 ₩ 기호에 실려 507원 류가 54행 저장된 사고
# =============================================================================

# 2026-10-07T19:01:27Z 에 저장된 ICN-ULN 2027-02-05~09 직항 507원. 같은 쿼리의 정상 행은
# 677,700원 (비율 1,336.7 = USD/KRW). 아래 li 텍스트는 2026-10-16 실측 화면 구조에 금액만 바꾼 것.
_ULN_LI_USD = "오후 11:55\n – \n오전 2:40+1\nMIAT 몽골항공\n3시간 45분\nICN–UBN\n직항\nCO2e 213kg\n+20% 배출\n₩507\n왕복"
_ULN_LI_KRW = "오후 11:55\n – \n오전 2:40+1\nMIAT 몽골항공\n3시간 45분\nICN–UBN\n직항\nCO2e 213kg\n+20% 배출\n₩677,600\n왕복"


def test_price_floor_and_page_check():
    from collector.google_flights_crawler import (
        PRICE_ABS_FLOOR_KRW, check_page_prices, is_price_implausible, price_floor,
    )
    assert price_floor(None) == PRICE_ABS_FLOOR_KRW == 30_000
    assert price_floor(677700) == 67770            # 중앙값의 10% 가 절대 하한보다 높으면 그쪽
    assert price_floor(200_000) == PRICE_ABS_FLOOR_KRW  # 10% 가 절대 하한 아래면 절대 하한

    floor = price_floor(677700)
    assert is_price_implausible(507, floor)
    assert is_price_implausible(1678, floor)       # ORD 2026-10-09 노이즈 (최대값)
    assert not is_price_implausible(159200, floor) # 관측된 정상 최저가 (ICN-FUK)
    assert not is_price_implausible(677700, floor)
    assert is_price_implausible(None, floor) and is_price_implausible("", floor)

    # 파서는 ₩507 을 그대로 507 로 읽는다 — 거부는 페이지 검사 몫이다
    usd = parse_itinerary(_ULN_LI_USD)
    krw = parse_itinerary(_ULN_LI_KRW)
    assert usd["price"] == 507 and krw["price"] == 677600
    kept, detail = check_page_prices([usd, {"price": 712900, "stops": 0}], floor)
    assert kept == [] and "507" in detail            # 한 건이라도 하한 아래면 페이지 전체 폐기
    kept, detail = check_page_prices([krw, {"price": 712900, "stops": 0}], floor)
    assert len(kept) == 2 and detail == ""


def test_fetch_result_discards_implausible_page():
    """Nonstop 검색 페이지만 USD 로 왔을 때(2026-10-07 ULN 실제 패턴): 그 클래스는 버리고
    필터 없는 검색의 경유 클래스만 남긴다. 둘 다 USD 면 status=price_implausible."""
    from collector.google_flights_crawler import (
        PriceCrawlerSession, STATUS_OK, STATUS_PRICE_IMPLAUSIBLE, price_floor,
    )

    class Page:
        def close(self): pass

    class Ctx:
        def new_page(self): return Page()

    s = PriceCrawlerSession.__new__(PriceCrawlerSession)
    s._browser_context = Ctx()
    usd_page = [parse_itinerary(_ULN_LI_USD), {"price": 533, "stops": 0, "airline": "대한항공", "dep_time": "07:45"}]
    krw_page = [{"price": 1397200, "stops": 1, "airline": "대한항공", "dep_time": "07:55"},
                {"price": 677700, "stops": 0, "airline": "몽골항공", "dep_time": "23:55"}]

    def scan_mixed(page, url, timeout_ms):
        return STATUS_OK, (usd_page if "Nonstop" in url else krw_page), ""
    s._scan_page = scan_mixed
    r = s.fetch_result("ICN", "ULN", date(2027, 2, 5), date(2027, 2, 9), max_stops=1,
                       with_return=False, nonstop_query=True, min_plausible_price=price_floor(677700))
    assert set(r["by_stops"]) == {1} and r["by_stops"][1]["price"] == 1397200
    assert r["status"] == STATUS_OK            # 살아남은 클래스는 기록한다
    assert len(r["rejected"]) == 1 and r["rejected"][0].startswith("[nonstop]")

    s._scan_page = lambda page, url, timeout_ms: (STATUS_OK, list(usd_page), "")
    r2 = s.fetch_result("ICN", "ULN", date(2027, 2, 5), date(2027, 2, 9), max_stops=1,
                        with_return=False, nonstop_query=True, min_plausible_price=price_floor(677700))
    assert r2["by_stops"] == {} and r2["status"] == STATUS_PRICE_IMPLAUSIBLE
    assert len(r2["rejected"]) == 2

    # 노선 이력이 없어도(하한 미지정) 절대 하한 30,000원이 USD 금액을 걸러야 한다
    r3 = s.fetch_result("ICN", "ULN", date(2027, 2, 5), date(2027, 2, 9), max_stops=0,
                        with_return=False, nonstop_query=True)
    assert r3["status"] == STATUS_PRICE_IMPLAUSIBLE and r3["by_stops"] == {}

    # 정상 페이지는 그대로 통과
    s._scan_page = lambda page, url, timeout_ms: (STATUS_OK, list(krw_page), "")
    r4 = s.fetch_result("ICN", "ULN", date(2027, 2, 5), date(2027, 2, 9), max_stops=1,
                        with_return=False, nonstop_query=True, min_plausible_price=price_floor(677700))
    assert r4["status"] == STATUS_OK and r4["rejected"] == []
    assert r4["by_stops"][0]["price"] == 677700 and r4["by_stops"][1]["price"] == 1397200


def test_summarize_group_surfaces_implausible_pages():
    from collections import Counter
    from scripts.collect import summarize_group
    # 행이 저장됐어도 폐기 페이지 수가 detail 과 implausible 에 남아야 한다
    e = summarize_group(Counter({"ok": 3}), 4, "", "2026-10-16T00:00:00+00:00", n_implausible=1)
    assert e["status"] == "ok" and e["implausible"] == 1 and "1건" in e["detail"]
    # 전부 폐기되면 상태 자체가 price_implausible
    e2 = summarize_group(Counter({"price_implausible": 2}), 0, "[nonstop] 가격 단위 의심",
                         "2026-10-16T00:00:00+00:00", n_implausible=2)
    assert e2["status"] == "price_implausible" and e2["rows"] == 0


def _price_row(price, collected_at, stops="0", dest="ULN", depart="2027-02-05", ret="2027-02-09"):
    return {
        "origin": "ICN", "destination": dest, "depart_date": depart, "return_date": ret,
        "price": str(price), "is_holiday_window": "1", "collected_at": collected_at,
        "dep_time": "", "arr_time": "", "stops": stops, "window_id": "2027-02-05", "airline": "몽골항공",
    }


def test_split_implausible_rows():
    from collector.google_flights_crawler import split_implausible_rows
    rows = [
        _price_row(677700, "2026-10-07T08:58:00+00:00"),
        _price_row(507, "2026-10-07T19:01:27+00:00"),            # 사용자가 지적한 행
        _price_row(1397200, "2026-10-07T19:01:27+00:00", stops="1"),
        _price_row(159200, "2026-10-07T01:00:00+00:00", dest="FUK"),  # 이력 없는 노선의 정상 최저가
        _price_row(182, "2026-10-07T02:00:00+00:00", dest="FUK"),     # 2026-08-25 FUK 노이즈
    ]
    kept, dropped = split_implausible_rows(rows)
    assert [r["price"] for r in dropped] == ["507", "182"]
    assert len(kept) == 3
    # 노이즈가 중앙값을 끌어내려 정상 행을 같이 지우는 일이 없어야 한다 (노이즈만 있는 노선)
    kept2, dropped2 = split_implausible_rows([_price_row(507, "x"), _price_row(533, "y")])
    assert kept2 == [] and len(dropped2) == 2


def test_prune_prices_removes_implausible_rows():
    import csv
    import tempfile

    from scripts import prune_prices

    today = date(2026, 10, 16)
    fieldnames = list(_price_row(1, "").keys())
    rows = [
        _price_row(677700, "2026-10-07T08:58:00+00:00"),
        _price_row(507, "2026-10-07T19:01:27+00:00"),
        _price_row(1397200, "2026-10-07T19:01:27+00:00", stops="1"),
    ]
    with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False, newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows)
        tmp_path = Path(f.name)
    orig = prune_prices.PRICES_FILE
    prune_prices.PRICES_FILE = tmp_path
    try:
        prune_prices.prune(dry_run=True, today=today)
        with open(tmp_path, encoding="utf-8", newline="") as f:
            assert len(list(csv.DictReader(f))) == 3, "dry-run인데 파일이 바뀜"
        prune_prices.prune(today=today)
        with open(tmp_path, encoding="utf-8", newline="") as f:
            kept = list(csv.DictReader(f))
        assert sorted(r["price"] for r in kept) == ["1397200", "677700"], kept
    finally:
        prune_prices.PRICES_FILE = orig
        tmp_path.unlink(missing_ok=True)


def test_weekend_windows_skip_holiday_weekends():
    """평범한 주말만: 금~월 중 공휴일이 끼면 빼고(연휴 윈도우 몫), WEEKEND_WEEKS 범위."""
    from datetime import date, timedelta
    import holidays as hol
    today = date(2026, 12, 2)
    ws = hol.get_weekend_windows(today=today)
    ids = [w["id"] for w in ws]
    assert "wk-2026-12-05" in ids
    assert "wk-2026-12-26" not in ids  # 12/25(금) 성탄절
    assert "wk-2027-01-02" not in ids  # 1/1(금) 신정
    off = set(hol._all_holidays())
    for w in ws:
        sat, sun = w["holiday_dates"]
        assert w["kind"] == "weekend" and sat.weekday() == 5 and sun.weekday() == 6
        assert w["start"] == sat - timedelta(days=1) and w["end"] == sun + timedelta(days=1)
        assert not any(d in off for d in (w["start"], sat, sun, w["end"]))
        assert sat <= today + timedelta(weeks=hol.WEEKEND_WEEKS)


def test_weekend_candidates_short_and_long_haul():
    from datetime import date
    import scripts.collect as collect
    import holidays as hol
    today = date(2026, 12, 2)
    w = hol.get_weekend_windows(today=today)[0]
    sat, sun = w["holiday_dates"]
    short = collect.weekend_window_pairs(w, 3, today)
    assert short == [(sat, sun), (w["start"], sun), (sat, w["end"]), (w["start"], w["end"])]
    long_ = collect.weekend_window_pairs(w, 6, today)
    assert long_ and all(d <= sat and r >= sun and (r - d).days >= 6 for d, r in long_)
    cands = collect.build_weekend_candidates(3, today=today, slot=0)
    n_win = len(hol.get_weekend_windows(today=today))
    assert len(cands) == n_win * collect.WEEKEND_PAIRS_PER_WINDOW
    assert all(c[2] is True and c[3].startswith("wk-") for c in cands)
    # slot 이 바뀌면 다른 날짜쌍이 돌아온다 (4개를 2개씩 번갈아)
    other = collect.build_weekend_candidates(3, today=today, slot=2)
    assert {c[:2] for c in cands} != {c[:2] for c in other}


def test_blog_windows_exclude_weekends():
    from datetime import date
    from blog import data as D
    matrix = {"windows": [
        {"id": "2027-01-01", "start": "2026-12-31", "end": "2027-01-04", "label": "신정"},
        {"id": "wk-2027-01-09", "start": "2027-01-08", "end": "2027-01-11", "label": "주말", "kind": "weekend"},
    ]}
    ids = [w["id"] for w in D.upcoming_windows(matrix, date(2026, 12, 2))]
    assert ids == ["2027-01-01"]


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {t.__name__}: {e}")
    if failed:
        sys.exit(1)
    print(f"{len(tests)}개 테스트 통과")


if __name__ == "__main__":
    main()


def test_status_attempts_ignore_skipped_routes(tmp_path, monkeypatch):
    """차단·예산으로 건너뛴 노선은 '시도'로 치지 않아 다음 런에서 뒤로 밀리지 않는다."""
    import json as _json
    import scripts.collect as C
    f = tmp_path / "collect_status.json"
    f.write_text(_json.dumps({"routes": {
        "ICN-NRT": {"status": "skipped_blocked", "last_attempt_at": "2026-12-02T15:00:00+00:00"},
        "ICN-LOP": {"status": "no_results", "last_attempt_at": "2026-12-02T15:00:00+00:00"},
    }}), encoding="utf-8")
    monkeypatch.setattr(C, "STATUS_FILE", f)
    got = C.load_status_attempts()
    assert "ICN-NRT" not in got
    assert got["ICN-LOP"] == "2026-12-02T15:00:00+00:00"

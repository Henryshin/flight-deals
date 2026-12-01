"""
병렬 수집 묶음(shard)들의 결과를 data/ 에 합친다 (collect.yml 의 merge 잡).

각 묶음 폴더에는 collect.py 가 SHARD_OUT_DIR 로 남긴 두 파일이 있다.
  rows.csv    : 이번 런에 새로 모은 가격 행 (헤더 없음)
  status.json : 이번 런에 다룬 노선들의 상태 {"ICN-XXX": {...}, ...}

묶음 러너들이 각자 data/ 를 커밋하면 collect_status.json 이 서로 덮어써지므로
(merge=ours), 커밋은 이 스크립트를 돌린 merge 잡에서 한 번만 한다.
묶음이 실패해 폴더가 비었거나 파일이 없어도 나머지는 합친다.

실행: python scripts/merge_shards.py shards/shard-0 shards/shard-1 ...
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).parent.parent
PRICES_FILE = ROOT / "data" / "prices.csv"
STATUS_FILE = ROOT / "data" / "collect_status.json"


def merge(shard_dirs, prices_file=PRICES_FILE, status_file=STATUS_FILE):
    """묶음 결과를 합친다. (추가한 행 수, 상태를 갱신한 노선 수) 반환."""
    # 행은 csv.writer 가 쓴 바이트 그대로(CRLF) 붙인다 — prices.csv 와 줄바꿈을 맞추기 위해.
    new_lines, updates = [], {}
    for d in map(Path, shard_dirs):
        rows = d / "rows.csv"
        if rows.exists():
            new_lines += [ln for ln in rows.read_bytes().splitlines(keepends=True) if ln.strip()]
        st = d / "status.json"
        if st.exists():
            try:
                updates.update(json.loads(st.read_text(encoding="utf-8")))
            except ValueError:
                print(f"{st}: JSON 손상 -> 이 묶음의 상태는 건너뜀")

    if new_lines:
        prefix = b""
        if prices_file.exists() and prices_file.stat().st_size:
            with open(prices_file, "rb") as f:
                f.seek(-1, 2)
                if f.read(1) != b"\n":
                    prefix = b"\r\n"
        with open(prices_file, "ab") as f:
            f.write(prefix + b"".join(ln if ln.endswith(b"\n") else ln + b"\r\n"
                                      for ln in new_lines))

    if updates:
        data = {}
        if status_file.exists():
            try:
                data = json.loads(status_file.read_text(encoding="utf-8"))
            except ValueError:
                data = {}
        routes = data.get("routes") if isinstance(data.get("routes"), dict) else {}
        routes.update(updates)
        out = {"updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "routes": routes}
        status_file.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n",
                               encoding="utf-8")
    return len(new_lines), len(updates)


if __name__ == "__main__":
    n_rows, n_routes = merge(sys.argv[1:])
    print(f"묶음 {len(sys.argv) - 1}개 병합: 가격 {n_rows}행 추가, 노선 상태 {n_routes}개 갱신")

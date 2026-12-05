"""
출시 예정 '온라인 협동' Steam 게임 목록을 모아 docs/games.json 으로 저장하는 스크립트

- 외부 라이브러리 없이 파이썬 기본 기능만 사용 (pip 설치 불필요)
- 1) Steam 검색(위시리스트 인기순 + 온라인 협동)에서 게임 ID 수집
- 2) 게임별 상세 정보(appdetails) 조회 → 출시일·장르·한국어 지원·인원 정리
- 3) 이전 결과(docs/games.json)를 캐시로 재사용해 Steam 호출 횟수 절약

실행 예:
    python scripts/fetch_coop_games.py                 # 기본값
    python scripts/fetch_coop_games.py --max-search 30 --max-details 30   # 빠른 테스트
"""

import argparse
import html
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ───────────────────────── 기본 설정 ─────────────────────────
ROOT = Path(__file__).resolve().parent.parent          # 저장소 최상위 폴더
OUTPUT_PATH = ROOT / "docs" / "games.json"             # GitHub Pages 로 공개될 파일
MANUAL_PATH = ROOT / "data" / "manual_players.json"    # 직접 입력한 플레이 인원

SEARCH_URL = "https://store.steampowered.com/search/results/"
DETAILS_URL = "https://store.steampowered.com/api/appdetails"

ONLINE_COOP_CATEGORY = 38      # Steam 카테고리 ID: 온라인 협동(Online Co-op)
DETAIL_DELAY_SEC = 1.6         # appdetails 호출 간격 (약 5분 200회 제한 대응)
CACHE_DAYS = 3                 # 상세 정보를 다시 받기 전까지 재사용하는 기간
USER_AGENT = "CoopRadarBot/1.0 (+https://github.com/)"  # 봇 식별용

# Steam 장르 ID → 한국어 이름 (앱에서 바로 보여주기 위함)
GENRE_KO = {
    "1": "액션", "2": "전략", "3": "RPG", "4": "캐주얼", "9": "레이싱",
    "18": "스포츠", "23": "인디", "25": "어드벤처", "28": "시뮬레이션",
    "29": "대규모 멀티플레이어", "37": "무료", "70": "앞서 해보기",
}

# Steam 태그 ID → 한국어 이름. Steam 장르에 없는 분류(공포 등)를 태그 검색으로 보충
# ID 확인: store.steampowered.com/tagdata/populartags/english (2026-12-05 검색 결과로 검증)
TAG_KO = {
    1667: "공포", 1662: "생존", 1664: "퍼즐", 1774: "슈팅", 1695: "오픈월드",
    7108: "파티", 7178: "파티",   # Party + Party Game 둘 다 '파티'
}

HANGUL = re.compile(r"[가-힣]")

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}

NUM_WORDS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
             "seven": 7, "eight": 8, "ten": 10, "twelve": 12, "sixteen": 16}


# ───────────────────────── 네트워크 ─────────────────────────
def http_get_json(url, params, retries=4):
    """GET 요청 후 JSON 반환. 429(호출 과다)·일시 오류는 기다렸다 재시도"""
    full_url = f"{url}?{urllib.parse.urlencode(params)}"
    wait = 10
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(full_url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=30) as res:
                body = res.read().decode("utf-8")
                data = json.loads(body) if body.strip() else None
                if data is None:  # Steam 이 호출 과다일 때 빈 응답(null)을 주기도 함
                    raise ValueError("빈 응답")
                return data
        except (urllib.error.URLError, ValueError, TimeoutError) as e:
            print(f"  ! 요청 실패({attempt}/{retries}): {e} → {wait}초 후 재시도")
            time.sleep(wait)
            wait *= 2
    return None


# ───────────────────────── 1) 게임 ID 수집 ─────────────────────────
def fetch_upcoming_coop_ids(max_count, tag=None):
    """Steam 검색 결과에서 '출시 예정 + 온라인 협동' 게임 ID 목록을 인기순으로 가져옴 (tag: 태그 ID로 좁히기)"""
    ids, start, page_size = [], 0, 100
    while len(ids) < max_count:
        params = {
            "query": "",
            "start": start,
            "count": page_size,
            "filter": "popularwishlist",         # 위시리스트 인기순(출시 예정 위주) — 출시 여부는 appdetails coming_soon 으로 재검사
            "category3": ONLINE_COOP_CATEGORY,   # 온라인 협동
            "infinite": 1,                       # JSON 형태로 응답 받기
            "ignore_preferences": 1,
            "ndl": 1,
            "cc": "KR",
            "l": "english",
        }
        if tag:
            params["tags"] = tag
        data = http_get_json(SEARCH_URL, params)
        if not data or not data.get("results_html"):
            break
        # 검색 결과 HTML 안의 data-ds-appid="12345" 부분만 뽑음 (번들 등 쉼표 포함 값은 제외)
        found = re.findall(r'data-ds-appid="(\d+)"', data["results_html"])
        if not found:
            break
        for appid in found:
            if appid not in ids:
                ids.append(appid)
        total = int(data.get("total_count") or 0)
        start += page_size
        print(f"- 검색 {start}/{total} → 누적 {len(ids)}개")
        if start >= total:
            break
        time.sleep(1.0)
    return ids[:max_count]


# ───────────────────────── 2) 상세 정보 정리 ─────────────────────────
def parse_release(raw):
    """Steam 출시일 문자열을 정렬용 날짜·정밀도·한국어 표기로 변환
    예) 'Mar 15, 2027' / '15 Mar, 2027' / 'March 2027' / 'Q3 2027' / '2027' / 'To be announced'
    """
    text = (raw or "").strip()
    low = text.lower().replace(",", " ")
    low = re.sub(r"\s+", " ", low)
    unknown = {"date": None, "precision": "unknown", "label_ko": "출시일 미정"}
    if not low:
        return unknown

    # 일 단위: 'mar 15 2027' 또는 '15 mar 2027'
    m = re.search(r"([a-z]{3})[a-z]* (\d{1,2}) (\d{4})", low) or \
        re.search(r"(\d{1,2}) ([a-z]{3})[a-z]* (\d{4})", low)
    if m:
        a, b, y = m.groups()
        mon, day = (a, b) if a.isalpha() else (b, a)
        if mon in MONTHS:
            mo, d, y = MONTHS[mon], int(day), int(y)
            return {"date": f"{y:04d}-{mo:02d}-{d:02d}", "precision": "day",
                    "label_ko": f"{y}년 {mo}월 {d}일"}

    # 분기: 'q3 2027'
    m = re.search(r"q([1-4]) (\d{4})", low)
    if m:
        q, y = int(m.group(1)), int(m.group(2))
        return {"date": f"{y:04d}-{(q - 1) * 3 + 1:02d}-01", "precision": "quarter",
                "label_ko": f"{y}년 {q}분기"}

    # 월 단위: 'march 2027'
    m = re.search(r"([a-z]{3})[a-z]* (\d{4})", low)
    if m and m.group(1) in MONTHS:
        mo, y = MONTHS[m.group(1)], int(m.group(2))
        return {"date": f"{y:04d}-{mo:02d}-01", "precision": "month",
                "label_ko": f"{y}년 {mo}월"}

    # 계절: 'spring 2027' 등
    seasons = {"spring": (3, "봄"), "summer": (6, "여름"), "fall": (9, "가을"),
               "autumn": (9, "가을"), "winter": (12, "겨울")}
    m = re.search(r"(spring|summer|fall|autumn|winter) (\d{4})", low)
    if m:
        mo, ko = seasons[m.group(1)]
        y = int(m.group(2))
        return {"date": f"{y:04d}-{mo:02d}-01", "precision": "season",
                "label_ko": f"{y}년 {ko}"}

    # 연도만: '2027'
    m = re.search(r"\b(20\d{2})\b", low)
    if m:
        y = int(m.group(1))
        return {"date": f"{y:04d}-01-01", "precision": "year", "label_ko": f"{y}년"}

    return unknown


def strip_html(text):
    """HTML 태그 제거 후 일반 텍스트로"""
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def parse_players(text):
    """설명 글에서 플레이 인원 추출 (예: '4-Player Online Co-Op', '2-4 players', 'up to 6 players')
    못 찾으면 None. 자동 추출이라 틀릴 수 있음 → 인기 게임은 manual_players.json 으로 덮어쓰기
    """
    t = (text or "").lower()
    for w, n in NUM_WORDS.items():                      # 'four-player' → '4-player'
        t = re.sub(rf"\b{w}\b", str(n), t)

    def ok(n):
        return 1 <= n <= 64

    # '2-4 players', '2 to 4 players', '1~4 players'
    m = re.search(r"\b(\d{1,2})\s*(?:-|–|to|~)\s*(\d{1,2})\s*(?:-\s*)?(?:players?|people)\b", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        if ok(a) and ok(b) and a < b:
            return {"min": a, "max": b}

    # 'up to 4 players' / 'up to 3 friends'(본인 포함 +1)
    m = re.search(r"up to (\d{1,2}) (players?|friends?)", t)
    if m:
        n = int(m.group(1)) + (1 if m.group(2).startswith("friend") else 0)
        if ok(n) and n >= 2:
            return {"min": 1 if "solo" in t else 2, "max": n}

    # '4-player co-op', '4 player online'
    m = re.search(r"\b(\d{1,2})\s*-?\s*players?\b", t)
    if m:
        n = int(m.group(1))
        if ok(n) and n >= 2:
            return {"min": 1 if "solo" in t else 2, "max": n}

    return None


def parse_korean(supported_languages):
    """지원 언어 문자열에서 한국어 지원 여부 판단
    예) 'English<strong>*</strong>, Korean<strong>*</strong><br>...' → 별표(*)는 음성 지원
    """
    s = supported_languages or ""
    if "Korean" not in s:
        return {"supported": False, "full_audio": False}
    full_audio = bool(re.search(r"Korean\s*<strong>\*</strong>", s))
    return {"supported": True, "full_audio": full_audio}


def parse_price(data):
    """가격 문자열 (한국 스토어 기준). 무료 → '무료', 아직 없음 → None"""
    if data.get("is_free"):
        return "무료"
    po = data.get("price_overview") or {}
    return po.get("final_formatted") or None


def build_game(appid, data, manual):
    """appdetails 응답을 앱에서 쓰기 좋은 형태로 정리"""
    release = data.get("release_date") or {}
    rel = parse_release(release.get("date", ""))
    genres = data.get("genres") or []
    desc_text = strip_html(data.get("short_description", "")) + " " + \
        strip_html(data.get("about_the_game", ""))

    # 플레이 인원: 직접 입력값 > 자동 추출 > 없음
    if appid in manual:
        players = {**manual[appid], "source": "manual"}
    else:
        auto = parse_players(desc_text)
        players = {**auto, "source": "auto"} if auto else {"min": None, "max": None, "source": None}

    return {
        "appid": int(appid),
        "name": data.get("name", ""),
        "release_raw": release.get("date", ""),
        "release_date": rel["date"],             # 정렬용 (YYYY-MM-DD, 미정이면 null)
        "release_precision": rel["precision"],   # day / month / quarter / season / year / unknown
        "release_label_ko": rel["label_ko"],     # 화면 표시용
        "genres_ko": [GENRE_KO.get(str(g.get("id")), g.get("description", "")) for g in genres],
        "price": parse_price(data),              # 예: '₩ 22,000', 없으면 null
        "korean": parse_korean(data.get("supported_languages", "")),
        "players": players,
        "short_description": strip_html(data.get("short_description", "")),
        "short_description_ko": data.get("_short_ko"),   # 한국어 설명 (없으면 null → 앱에서 번역)
        "header_image": data.get("header_image", ""),   # Steam 이미지 링크(직접 저장 안 함)
        "developers": data.get("developers") or [],
        "steam_url": f"https://store.steampowered.com/app/{appid}/",
    }


def fetch_details(appid):
    """게임 1개의 상세 정보 조회. 조건에 안 맞으면 None"""
    res = http_get_json(DETAILS_URL, {"appids": appid, "l": "english", "cc": "KR"})
    entry = (res or {}).get(str(appid)) or {}
    if not entry.get("success"):
        return None
    data = entry.get("data") or {}
    # 정식 게임 + 출시 예정 + 온라인 협동 카테고리인 것만 통과
    if data.get("type") != "game":
        return None
    if not (data.get("release_date") or {}).get("coming_soon"):
        return None
    cat_ids = {c.get("id") for c in data.get("categories") or []}
    if ONLINE_COOP_CATEGORY not in cat_ids:
        return None
    # 조건 통과한 게임만 한국어 설명을 한 번 더 요청 (번역 없으면 Steam 이 영어를 줌 → 한글 있을 때만 저장)
    time.sleep(DETAIL_DELAY_SEC)
    ko = http_get_json(DETAILS_URL, {"appids": appid, "l": "koreana", "cc": "KR"})
    ko_desc = strip_html((((ko or {}).get(str(appid)) or {}).get("data") or {}).get("short_description", ""))
    data["_short_ko"] = ko_desc if HANGUL.search(ko_desc) else None
    return data


# ───────────────────────── 3) 캐시·저장 ─────────────────────────
def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def sort_key(g):
    """출시일 빠른 순, 미정은 맨 뒤. 같은 날짜면 정밀한 날짜(일 단위)가 앞"""
    order = {"day": 0, "month": 1, "season": 2, "quarter": 3, "year": 4, "unknown": 5}
    return (g["release_date"] or "9999-12-31", order.get(g["release_precision"], 9), g["name"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-search", type=int, default=400, help="검색에서 가져올 최대 게임 수(인기순)")
    parser.add_argument("--max-details", type=int, default=150, help="한 번 실행 시 새로 조회할 상세 정보 최대 수")
    args = parser.parse_args()

    now = datetime.now(timezone.utc)
    manual = {str(k): v for k, v in load_json(MANUAL_PATH, {}).items() if not str(k).startswith("_")}

    # 이전 결과를 캐시로 사용 (appid → {game, fetched_at})
    prev = load_json(OUTPUT_PATH, {})
    cache = {str(g["appid"]): g for g in prev.get("games", [])}
    fetched_at = prev.get("fetched_at", {})   # appid → 마지막 조회 시각

    print("1) 출시 예정 온라인 협동 게임 검색")
    ids = fetch_upcoming_coop_ids(args.max_search)
    if not ids:
        print("검색 결과 없음 → 기존 파일 유지하고 종료")
        sys.exit(1)

    print(f"2) 상세 정보 조회 (새로 조회 최대 {args.max_details}개)")
    games, new_fetched, calls = [], {}, 0
    for i, appid in enumerate(ids, start=1):
        last = fetched_at.get(appid)
        fresh = last and now - datetime.fromisoformat(last) < timedelta(days=CACHE_DAYS)
        # 새 필드(short_description_ko) 추가 전 캐시는 한도와 상관없이 한 번 다시 조회
        # shortcut: 1회성 전체 재조회(약 20분), 옛 캐시가 사라지면 이 줄 삭제 가능
        outdated = appid in cache and "short_description_ko" not in cache[appid]

        # 최근에 받은 정보가 있거나 호출 한도를 넘었으면 캐시 사용
        if appid in cache and not outdated and (fresh or calls >= args.max_details):
            game = cache[appid]
            if appid in manual:  # 직접 입력 인원은 항상 최신 값 반영
                game["players"] = {**manual[appid], "source": "manual"}
            games.append(game)
            new_fetched[appid] = last
            continue
        if calls >= args.max_details and not outdated:
            continue  # 한도 초과 + 캐시 없음 → 다음 실행 때 조회

        calls += 1
        data = fetch_details(appid)
        time.sleep(DETAIL_DELAY_SEC)
        if data:
            games.append(build_game(appid, data, manual))
            new_fetched[appid] = now.isoformat()
            print(f"  [{i}/{len(ids)}] O {data.get('name')}")
        else:
            print(f"  [{i}/{len(ids)}] - {appid} 제외(조건 불일치/조회 실패)")

    print("3) 태그별 검색 → tags_ko")
    tags_by_id = {}
    for tag_id, ko in TAG_KO.items():
        for appid in fetch_upcoming_coop_ids(2000, tag=tag_id):
            tags_by_id.setdefault(appid, set()).add(ko)
        time.sleep(1.0)
    for g in games:
        g["tags_ko"] = sorted(tags_by_id.get(str(g["appid"]), set()))

    # 인기 순위: 검색(위시리스트 인기순) 결과 순서대로 1위부터. 조건에 안 맞아 빠진 게임은 건너뛰고 번호를 이어 붙임
    order = {appid: i for i, appid in enumerate(ids)}
    for rank, g in enumerate(sorted(games, key=lambda g: order[str(g["appid"])]), start=1):
        g["popularity_rank"] = rank

    # 이미 출시돼 사라진 게임은 자동으로 빠짐 (검색 결과에 없으므로)
    games.sort(key=sort_key)
    result = {
        "updated_at": now.isoformat(),
        "source": "Steam Store (Valve와 무관한 비공식 앱)",
        "count": len(games),
        "games": games,
        "fetched_at": new_fetched,
    }

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"4) 저장 완료: {OUTPUT_PATH} ({len(games)}개, 이번 상세 조회 {calls}회)")


if __name__ == "__main__":
    main()

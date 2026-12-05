"""
출시 예정 협동(온라인·로컬) Steam 게임 목록을 모아 docs/games.json 으로 저장하는 스크립트

- 외부 라이브러리 없이 파이썬 기본 기능만 사용 (pip 설치 불필요)
- 1) Steam 검색(위시리스트 인기순)을 온라인 협동(38)·로컬 협동(39)으로 각각 해서 인기순으로 합침
     + data/manual_include.json 에 넣은 appid 는 순위와 상관없이 포함
- 2) 게임별 상세 정보(appdetails) 조회 → 출시일·장르·한국어 지원·인원·협동 방식 정리
- 3) 출시된 게임은 출시일부터 30일 동안 released: true 로 남기고, 지나면 삭제
- 4) 이전 결과(docs/games.json)를 캐시로 재사용해 Steam 호출 횟수 절약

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
INCLUDE_PATH = ROOT / "data" / "manual_include.json"   # 순위와 상관없이 꼭 넣을 appid

SEARCH_URL = "https://store.steampowered.com/search/results/"
DETAILS_URL = "https://store.steampowered.com/api/appdetails"

# Steam 카테고리 ID (It Takes Two appdetails 로 확인, 2026-12-05)
# 24(Shared/Split Screen)는 경쟁(PvP) 화면 분할도 포함돼서 쓰지 않음
ONLINE_COOP_CATEGORY = 38      # Online Co-op
LOCAL_COOP_CATEGORY = 39       # Shared/Split Screen Co-op (한 화면·화면 분할 협동)
COOP_MODES = {ONLINE_COOP_CATEGORY: "online", LOCAL_COOP_CATEGORY: "local"}
RELEASED_KEEP_DAYS = 30        # 출시 후 '최근 출시'로 남겨두는 기간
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
def fetch_upcoming_coop_ids(max_count, category=ONLINE_COOP_CATEGORY, tag=None):
    """Steam 검색 결과에서 '출시 예정 + 협동(category)' 게임 ID 목록을 인기순으로 가져옴 (tag: 태그 ID로 좁히기)"""
    ids, start, page_size = [], 0, 100
    while len(ids) < max_count:
        params = {
            "query": "",
            "start": start,
            "count": page_size,
            "filter": "popularwishlist",         # 위시리스트 인기순(출시 예정 위주) — 출시 여부는 appdetails coming_soon 으로 재검사
            "category3": category,               # 38 온라인 협동 / 39 로컬 협동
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


def merge_popularity(a, b):
    """인기순 목록 두 개(온라인·로컬)를 하나의 인기순으로 합침
    두 검색은 같은 전체 인기순에서 걸러낸 것이라, 양쪽에 다 있는 게임을 기준점으로 삼아
    한쪽에만 있는 게임을 다음 기준점 바로 앞에 끼워 넣음
    shortcut: 기준점 사이 순서는 추정, Steam 이 인기 점수를 주면 그걸로 정렬
    """
    in_a, pos_b = set(a), {x: i for i, x in enumerate(b)}
    out, seen, j = [], set(), 0

    def add(x):
        if x not in seen:
            seen.add(x)
            out.append(x)

    for x in a:
        if x in pos_b and pos_b[x] >= j:   # 기준점: b 에서 그 앞에 있는 b 전용 게임부터 넣기
            while j < pos_b[x]:
                if b[j] not in in_a:
                    add(b[j])
                j += 1
            j += 1
        add(x)
    for x in b[j:]:
        if x not in in_a:
            add(x)
    return out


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
        # 협동 방식: online(온라인 협동) / local(한 화면·화면 분할)
        "coop_modes": coop_modes_of(data),
        "released": False,
    }


def coop_modes_of(data):
    cat_ids = {c.get("id") for c in data.get("categories") or []}
    return [mode for cat, mode in COOP_MODES.items() if cat in cat_ids]


def released_date_of(data, today):
    """출시된 게임의 출시일 (일 단위 날짜가 없으면 오늘을 출시일로 봄)"""
    rel = parse_release((data.get("release_date") or {}).get("date", ""))
    if rel["precision"] == "day" and rel["date"] <= today:
        return rel["date"]
    return today


def mark_released(game, released_date):
    game["released"] = True
    game["released_date"] = released_date
    game["popularity_rank"] = None   # 인기 순위·TOP 10 은 출시 예정 게임만
    return game


def fetch_details(appid, require_coop=True):
    """게임 1개의 상세 정보 조회. 정식 게임이 아니거나 협동 카테고리가 없으면 None
    출시된 게임도 돌려줌 (coming_soon=False) → 호출한 쪽에서 30일 유지 여부 판단
    require_coop=False: manual_include 게임 (출시 예정 조건만 검사)
    """
    res = http_get_json(DETAILS_URL, {"appids": appid, "l": "english", "cc": "KR"})
    entry = (res or {}).get(str(appid)) or {}
    if not entry.get("success"):
        return None
    data = entry.get("data") or {}
    if data.get("type") != "game":
        return None
    if require_coop and not coop_modes_of(data):
        return None
    if not (data.get("release_date") or {}).get("coming_soon"):
        return data   # 출시됨: 한국어 설명은 이전 캐시 것을 그대로 씀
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
    parser.add_argument("--max-search", type=int, default=600, help="검색에서 가져올 최대 게임 수(인기순, 온라인·로컬 합친 뒤)")
    parser.add_argument("--max-details", type=int, default=250, help="한 번 실행 시 새로 조회할 상세 정보 최대 수")
    args = parser.parse_args()

    now = datetime.now(timezone.utc)
    today = now.date().isoformat()
    manual = {str(k): v for k, v in load_json(MANUAL_PATH, {}).items() if not str(k).startswith("_")}
    includes = [str(x) for x in load_json(INCLUDE_PATH, {}).get("appids", [])]

    # 이전 결과를 캐시로 사용 (appid → {game, fetched_at})
    prev = load_json(OUTPUT_PATH, {})
    cache = {str(g["appid"]): g for g in prev.get("games", [])}
    fetched_at = prev.get("fetched_at", {})   # appid → 마지막 조회 시각

    print("1) 출시 예정 협동 게임 검색 (온라인 38 / 로컬 39)")
    online_ids = fetch_upcoming_coop_ids(args.max_search, ONLINE_COOP_CATEGORY)
    local_ids = fetch_upcoming_coop_ids(args.max_search, LOCAL_COOP_CATEGORY)
    if not online_ids:
        print("검색 결과 없음 → 기존 파일 유지하고 종료")
        sys.exit(1)
    ids = merge_popularity(online_ids, local_ids)[:args.max_search]
    ranked = set(ids)
    search_modes = {}   # 검색 결과로 알 수 있는 협동 방식 (옛 캐시에 coop_modes 가 없을 때 사용)
    for appid in online_ids:
        search_modes.setdefault(appid, set()).add("online")
    for appid in local_ids:
        search_modes.setdefault(appid, set()).add("local")
    # 직접 넣은 게임 + 이전에 있던 게임(출시 여부 확인용)도 같이 처리
    candidates = ids + [x for x in includes if x not in ranked]
    candidates += [x for x in cache if x not in set(candidates)]

    print(f"2) 상세 정보 조회 (새로 조회 최대 {args.max_details}개)")
    games, new_fetched, calls = [], {}, 0
    for i, appid in enumerate(candidates, start=1):
        old = cache.get(appid)
        last = fetched_at.get(appid)
        fresh = last and now - datetime.fromisoformat(last) < timedelta(days=CACHE_DAYS)
        listed = appid in ranked or appid in includes

        # 이미 출시 처리된 게임: 다시 조회하지 않고 30일 지나면 삭제
        if old and old.get("released"):
            if date_diff_days(today, old["released_date"]) <= RELEASED_KEEP_DAYS:
                games.append(old)
                new_fetched[appid] = last
            continue

        # 최근에 받은 정보가 있거나 호출 한도를 넘었으면 캐시 사용 (목록에 있는 게임만)
        if old and listed and (fresh or calls >= args.max_details):
            if appid in manual:  # 직접 입력 인원은 항상 최신 값 반영
                old["players"] = {**manual[appid], "source": "manual"}
            games.append(old)
            new_fetched[appid] = last
            continue
        # 목록 밖으로 빠진 옛 게임은 한도와 상관없이 확인 (출시됐으면 남기고 아니면 삭제). 새 게임은 한도 안에서만
        if calls >= args.max_details and not old:
            continue

        calls += 1
        data = fetch_details(appid, require_coop=appid not in includes)
        time.sleep(DETAIL_DELAY_SEC)
        if not data:
            print(f"  [{i}/{len(candidates)}] - {appid} 제외(조건 불일치/조회 실패)")
            continue
        if (data.get("release_date") or {}).get("coming_soon"):
            if not listed:
                continue   # 아직 출시 전인데 인기 목록에서 빠짐 → 삭제
            games.append(build_game(appid, data, manual))
            new_fetched[appid] = now.isoformat()
            print(f"  [{i}/{len(candidates)}] O {data.get('name')}")
            continue
        # 출시됨: 출시일부터 30일 안이면 '최근 출시'로 남김 (예전 정보·한국어 설명 유지)
        released_date = released_date_of(data, today)
        if date_diff_days(today, released_date) > RELEASED_KEEP_DAYS:
            continue
        game = build_game(appid, data, manual)
        if old:
            game["short_description_ko"] = old.get("short_description_ko")
            game["tags_ko"] = old.get("tags_ko", [])
        games.append(mark_released(game, released_date))
        new_fetched[appid] = now.isoformat()
        print(f"  [{i}/{len(candidates)}] ★ 출시됨 {data.get('name')} ({released_date})")

    # 옛 캐시(coop_modes 없음)는 검색 결과로 협동 방식 채우기. 예전엔 온라인 협동만 모았으므로 기본 online
    for g in games:
        modes = set(g["coop_modes"] if "coop_modes" in g else ["online"]) | search_modes.get(str(g["appid"]), set())
        g["coop_modes"] = [m for m in ("online", "local") if m in modes]
        g.setdefault("released", False)

    print("3) 태그별 검색 → tags_ko (출시된 게임은 기존 태그 유지)")
    tags_by_id = {}
    for tag_id, ko in TAG_KO.items():
        for category in COOP_MODES:
            for appid in fetch_upcoming_coop_ids(2000, category, tag=tag_id):
                tags_by_id.setdefault(appid, set()).add(ko)
            time.sleep(1.0)
    for g in games:
        if not g["released"]:
            g["tags_ko"] = sorted(tags_by_id.get(str(g["appid"]), set()))

    # 인기 순위: 출시 예정 게임만, 합친 인기순 그대로 1위부터 (직접 넣은 순위 밖 게임은 맨 뒤)
    order = {appid: i for i, appid in enumerate(candidates)}
    upcoming = [g for g in games if not g["released"]]
    for g in games:
        if g["released"]:
            g["popularity_rank"] = None
    for rank, g in enumerate(sorted(upcoming, key=lambda g: order[str(g["appid"])]), start=1):
        g["popularity_rank"] = rank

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
    local = sum("local" in g["coop_modes"] for g in games)
    released = sum(g["released"] for g in games)
    print(f"4) 저장 완료: {OUTPUT_PATH} ({len(games)}개 = 출시 예정 {len(upcoming)} + 최근 출시 {released}, "
          f"로컬 협동 {local}, 이번 상세 조회 {calls}회)")


def date_diff_days(a, b):
    """a - b 일수 (YYYY-MM-DD)"""
    return (datetime.fromisoformat(a) - datetime.fromisoformat(b)).days


if __name__ == "__main__":
    main()

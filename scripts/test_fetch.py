"""fetch_coop_games 의 합치기·출시일 계산 검사. 실행: python scripts/test_fetch.py"""
from fetch_coop_games import merge_popularity, released_date_of, coop_modes_of

# 온라인 a, 로컬 b: 공통 게임(2, 4)을 기준점으로 로컬 전용(x, y)은 다음 기준점 앞, 남은 건 뒤
assert merge_popularity(["1", "2", "3", "4"], ["x", "2", "y", "4", "z"]) == ["1", "x", "2", "3", "y", "4", "z"]
# 순서가 어긋난 기준점(Steam 순위가 그새 바뀐 경우)도 빠짐·중복 없이
m = merge_popularity(["1", "2", "3"], ["3", "q", "1"])
assert sorted(m) == ["1", "2", "3", "q"] and len(m) == 4, m

# 출시일: 일 단위 지난 날짜는 그대로, 그 외(월 단위·미래)는 오늘
assert released_date_of({"release_date": {"date": "Dec 3, 2026"}}, "2026-12-06") == "2026-12-03"
assert released_date_of({"release_date": {"date": "Dec 2026"}}, "2026-12-06") == "2026-12-06"
assert released_date_of({"release_date": {"date": "Dec 9, 2026"}}, "2026-12-06") == "2026-12-06"

assert coop_modes_of({"categories": [{"id": 39}, {"id": 38}]}) == ["online", "local"]
assert coop_modes_of({"categories": [{"id": 24}]}) == []
print("OK")

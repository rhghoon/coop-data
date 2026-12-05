"""notify.find_events 검사. 실행: python scripts/test_notify.py"""
from notify import find_events


def g(appid, date, precision, label="라벨"):
    return {"appid": appid, "name": f"게임{appid}", "release_date": date,
            "release_precision": precision, "release_label_ko": label}


TODAY = "2026-12-05"
old = {
    "1": g(1, "2026-01-01", "year"),                 # → day 로 확정
    "2": g(2, "2026-12-20", "day", "12월 20일"),      # → 날짜 변경
    "3": g(3, TODAY, "day"),                          # 오늘 출시, 새 목록에선 빠짐
    "4": g(4, "2026-12-30", "day"),                   # 변화 없음
    "5": g(5, "2027-01-01", "year"),                  # year → quarter: 알림 없음
}
new = {
    "1": g(1, "2026-12-24", "day"),
    "2": g(2, "2027-01-10", "day", "1월 10일"),
    "4": g(4, "2026-12-30", "day"),
    "5": g(5, "2027-01-01", "quarter"),
    "6": g(6, TODAY, "day"),                          # 새로 생겼는데 오늘 출시
}

events = find_events(old, new, TODAY, already_ran_today=False)
kinds = {appid: title.split(":")[0] for appid, title, _ in events}
assert kinds == {"1": "📅 출시일 확정", "2": "🔄 출시일 변경", "3": "🎉 오늘 출시", "6": "🎉 오늘 출시"}, kinds
assert "12월 20일 → 1월 10일" in dict((a, b) for a, _, b in events)["2"]

# 오늘 이미 실행했으면 '오늘 출시' 는 다시 안 보냄 (확정·변경은 비교 결과가 없으니 자연히 안 나감)
again = find_events(old, new, TODAY, already_ran_today=True)
assert {a for a, _, _ in again} == {"1", "2"}, again

# 출시되며 날짜가 정해진 게임(released)은 '출시일 확정' 알림 안 보냄
rel_new = {"7": {**g(7, "2026-12-03", "day"), "released": True}}
assert find_events({"7": g(7, "2026-12-01", "month")}, rel_new, TODAY, False) == []

print("OK")

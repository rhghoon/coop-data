"""
찜한 게임 푸시 알림 (Firebase Cloud Messaging HTTP v1)

이전 games.json 과 새 games.json 을 비교해서 아래 경우에만 토픽 game_<appid> 로 알림 전송
  1) 오늘 출시 (한국시간 기준)
  2) 출시일 확정 (정밀도가 day 로 바뀜)
  3) 출시일 변경 (일 단위로 정해져 있던 날짜가 바뀜)
한 게임에는 위 순서로 가장 먼저 해당하는 알림 1개만 보냄.

사용법
  자동(워크플로):  python scripts/notify.py --old 이전.json --new docs/games.json
  시험 알림:       python scripts/notify.py --test <appid>
  미리보기(전송 X): --dry-run 추가

서비스 계정 키(JSON 내용 전체)는 환경변수 FIREBASE_SERVICE_ACCOUNT 에서 읽음 (GitHub Secrets).
"""

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))


def load_games(path):
    """games.json → (appid 문자열 → 게임, updated_at). 파일 없으면 빈 값"""
    p = Path(path)
    if not p.exists():
        return {}, None
    data = json.loads(p.read_text(encoding="utf-8-sig"))  # -sig: 윈도우에서 저장한 BOM 붙은 파일도 읽기
    return {str(g["appid"]): g for g in data.get("games", [])}, data.get("updated_at")


def kst_date(iso):
    """ISO 시각 문자열 → 한국 날짜 'YYYY-MM-DD'"""
    return datetime.fromisoformat(iso).astimezone(KST).date().isoformat() if iso else None


def find_events(old, new, today, already_ran_today):
    """보낼 알림 목록 [(appid, 제목, 내용)]. old/new 는 appid → 게임"""
    events = []
    for appid in set(old) | set(new):
        o, n = old.get(appid), new.get(appid)
        g = n or o
        name = g["name"]

        # 1) 오늘 출시: 출시 당일 Steam 목록에서 빠질 수 있어서 이전 데이터도 확인
        #    오늘 이미 실행했으면(수동 재실행 등) 중복 전송 방지
        is_today = any(x and x.get("release_precision") == "day" and x.get("release_date") == today for x in (o, n))
        if is_today:
            if not already_ran_today:
                events.append((appid, f"🎉 오늘 출시: {name}", "찜한 게임이 오늘 출시돼요! 친구랑 같이 해보세요."))
            continue

        if not (o and n):
            continue  # 새로 생긴 게임 / 사라진 게임은 비교 불가
        if n.get("released"):
            continue  # 이미 출시된 게임은 출시일 확정·변경 알림 안 보냄 (출시되며 날짜가 정해지는 경우)

        # 2) 출시일 확정
        if o.get("release_precision") != "day" and n.get("release_precision") == "day":
            events.append((appid, f"📅 출시일 확정: {name}", f"{n['release_label_ko']} 출시 예정이에요."))
        # 3) 출시일 변경
        elif o.get("release_precision") == "day" and o.get("release_date") != n.get("release_date"):
            events.append((appid, f"🔄 출시일 변경: {name}", f"{o['release_label_ko']} → {n['release_label_ko']}"))
    return sorted(events)


def make_sender():
    """서비스 계정으로 FCM 전송 함수 생성. 키 없으면 None"""
    raw = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
    if not raw:
        return None
    # 워크플로에서만 설치하는 라이브러리라 여기서 import
    from google.oauth2 import service_account
    from google.auth.transport.requests import AuthorizedSession

    info = json.loads(raw)
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/firebase.messaging"]
    )
    session = AuthorizedSession(creds)  # 액세스 토큰 발급·갱신 자동
    url = f"https://fcm.googleapis.com/v1/projects/{info['project_id']}/messages:send"

    def send(appid, title, body):
        message = {
            "topic": f"game_{appid}",
            "notification": {"title": title, "body": body},
            "data": {"appid": str(appid)},  # 앱이 알림 누르면 이 게임 상세 화면 열기
            "android": {"priority": "high"},
        }
        res = session.post(url, json={"message": message}, timeout=30)
        if res.status_code != 200:
            raise RuntimeError(f"FCM 전송 실패 {res.status_code}: {res.text}")

    return send


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--old", help="이전 games.json")
    parser.add_argument("--new", help="새 games.json")
    parser.add_argument("--test", help="이 appid 토픽(game_<appid>)으로 시험 알림 1개 전송")
    parser.add_argument("--dry-run", action="store_true", help="보낼 알림만 출력하고 전송 안 함")
    args = parser.parse_args()

    if args.test:
        if not args.test.isdigit():
            parser.error("--test 에는 숫자 appid 만 넣어주세요")
        events = [(args.test, "🔔 시험 알림", "게임어때 테스트예요. 누르면 게임 화면이 열려요.")]
    else:
        if not (args.old and args.new):
            parser.error("--old 와 --new 를 함께 주거나 --test 를 주세요")
        old, old_updated = load_games(args.old)
        new, _ = load_games(args.new)
        today = datetime.now(KST).date().isoformat()
        events = find_events(old, new, today, already_ran_today=kst_date(old_updated) == today)

    print(f"보낼 알림 {len(events)}개")
    for e in events:
        print("  ", *e)
    if not events or args.dry_run:
        return

    send = make_sender()
    if send is None:
        # 키가 없어도 데이터 갱신은 계속되도록 실패로 처리하지 않음
        print("FIREBASE_SERVICE_ACCOUNT 없음 → 전송 건너뜀")
        return

    failed = 0
    for appid, title, body in events:
        try:
            send(appid, title, body)
            print(f"  전송 완료 game_{appid}")
        except Exception as e:  # 하나 실패해도 나머지는 계속 전송
            failed += 1
            print(f"  {e}")
    if failed:
        sys.exit(1)  # 워크플로를 빨간 X 로 표시 → 데이터 커밋 안 함 → 다음 실행 때 재시도


if __name__ == "__main__":
    main()

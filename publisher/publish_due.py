# -*- coding: utf-8 -*-
"""GitHub Actions 에서 실행: 승인되어 저장소에 올라온 게시물 중 발행일이 된 것을 게시.

저장소 구조: queue/<client>/<YYYY-MM-DD>/{01.jpg..., caption.txt, meta.json, [reel.mp4, reel_cover.jpg]}
게시 후 published.json 을 남기고 jpg 는 지운다 (커밋은 워크플로 다음 단계에서).
reel.mp4 가 있으면 카드 다음에 릴스로 게시하고 reel_published.json 을 남긴 뒤 영상을 지운다.
계정 정보: 환경변수 IG_ACCOUNTS = {"<client>": {"token": "...", "user_id": "..."}}
"""
import datetime, json, os, pathlib, subprocess, sys, time, urllib.error, urllib.parse, urllib.request

KST = datetime.timezone(datetime.timedelta(hours=9))
GRAPH = "https://graph.instagram.com"
ROOT = pathlib.Path(__file__).resolve().parent.parent
REPO = os.environ["GITHUB_REPOSITORY"]
RAW = f"https://raw.githubusercontent.com/{REPO}/main"


def call(method, path, token, params=None):
    params = dict(params or {}, access_token=token)
    url = f"{GRAPH}/{path}"
    data = None
    if method == "GET":
        url += "?" + urllib.parse.urlencode(params)
    else:
        data = urllib.parse.urlencode(params).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, method=method), timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        if e.code in (403, 429) and ("request limit" in body or '"code":4' in body or "2207051" in body):
            raise RateLimited(f"HTTP {e.code}: {body}") from None
        raise RuntimeError(f"HTTP {e.code}: {body}") from None


class RateLimited(RuntimeError):
    """인스타 요청 제한·동작 차단 (2026-10-24: 게시는 됐는데 403 → 기록 못 남겨 카드 4번 중복). 이 실행에서는 더 요청하지 않는다."""


def find_existing(user, token, caption, media_types, hours=36):
    """최근 게시물 중 캡션이 같은 것이 있으면 (media_id, permalink, timestamp) — 기록 파일이 없어도 중복 게시를 막는다."""
    head = caption.strip()[:80]
    data = call("GET", f"{user}/media", token, {"fields": "id,caption,media_type,permalink,timestamp", "limit": "12"}).get("data", [])
    now = datetime.datetime.now(datetime.timezone.utc)
    for m in data:
        ts = datetime.datetime.strptime(m["timestamp"], "%Y-%m-%dT%H:%M:%S%z")
        if m.get("media_type") in media_types and (m.get("caption") or "").strip()[:80] == head and now - ts < datetime.timedelta(hours=hours):
            return {"media_id": m["id"], "permalink": m.get("permalink"), "timestamp": m["timestamp"]}
    return None


def record(path, media_id, token, extra=None):
    """게시 직후 바로 기록부터 남기고, 주소 조회는 실패해도 넘어간다."""
    info = {"media_id": media_id, **(extra or {})}
    path.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    if "permalink" not in info:
        try:
            info.update(call("GET", media_id, token, {"fields": "permalink,timestamp"}))
            path.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            print(f"[warn] 주소 조회 실패(게시는 됨, 기록 남김): {e}")
    return info.get("permalink") or media_id


def publish_checked(user, token, creation_id, caption, media_types, out_path):
    """media_publish 가 오류를 돌려줘도 실제로 올라갔으면 기록하고 성공으로 본다."""
    try:
        media_id = call("POST", f"{user}/media_publish", token, {"creation_id": creation_id})["id"]
    except Exception as e:
        time.sleep(15)
        found = find_existing(user, token, caption, media_types, hours=1)
        if not found:
            raise
        print(f"[warn] 게시 요청은 오류였지만 실제로 올라감 → 기록: {e}")
        return record(out_path, found["media_id"], token, found)
    return record(out_path, media_id, token)


def wait_public(url, tries=40):
    for _ in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=20) as r:
                if r.status == 200:
                    return
        except urllib.error.HTTPError:
            pass
        time.sleep(3)
    raise RuntimeError(f"공개 URL 접근 실패: {url}")


def wait_finished(cid, token, tries=40, error_grace=0):
    """error_grace: ERROR를 받아도 이 횟수(5초 간격)까지는 더 물어본다.
    2026-12-02 릴스가 07:2x에 ERROR였다가 나중에 FINISHED로 바뀜(인스타 쪽 일시 오류) → 바로 포기하지 않는다."""
    time.sleep(5)   # 바로 묻지 않고 조금 기다렸다가 (요청 수 줄이기)
    errors = 0
    for _ in range(tries):
        code = call("GET", cid, token, {"fields": "status_code"}).get("status_code")
        if code == "FINISHED":
            return
        if code == "EXPIRED" or (code == "ERROR" and errors >= error_grace):
            raise RuntimeError(f"container {cid} status={code}")
        if code == "ERROR":
            errors += 1
        time.sleep(5)
    raise RuntimeError(f"container {cid} 처리 시간 초과")


def publish(post_dir, acct):
    token, user = acct["token"], acct["user_id"]
    rel = post_dir.relative_to(ROOT).as_posix()
    # 릴스 커버(reel_cover.jpg)는 카드가 아니다 — 2026-12-02 발견: 10/22부터 카드 마지막 장에 커버가 붙어 올라가고
    # 카드 게시 뒤 지워져 릴스는 커버 없이 올라감
    images = sorted(p for p in post_dir.glob("*.jpg") if p.name != "reel_cover.jpg")
    caption = (post_dir / "caption.txt").read_text(encoding="utf-8").strip()
    found = find_existing(user, token, caption, ("CAROUSEL_ALBUM",))
    if found:   # 이미 올라가 있음(기록만 빠짐) → 다시 올리지 않는다
        print(f"[skip] 같은 캡션 카드가 이미 있음 → 기록만: {found['permalink']}")
        return record(post_dir / "published.json", found["media_id"], token, found)
    children = []
    for img in images:
        url = f"{RAW}/{rel}/{img.name}"
        wait_public(url)
        children.append(call("POST", f"{user}/media", token, {"image_url": url, "is_carousel_item": "true"})["id"])
    for cid in children:
        wait_finished(cid, token)
    carousel = call("POST", f"{user}/media", token,
                    {"media_type": "CAROUSEL", "children": ",".join(children), "caption": caption})["id"]
    wait_finished(carousel, token)
    link = publish_checked(user, token, carousel, caption, ("CAROUSEL_ALBUM",), post_dir / "published.json")
    for img in images:
        img.unlink()
    return link


def publish_reel(post_dir, acct):
    """카드 다음에 같은 날 영상을 릴스로 (2026-10-22 연결). reel.mp4 + reel_cover.jpg, 캡션은 카드와 같음."""
    token, user = acct["token"], acct["user_id"]
    rel = post_dir.relative_to(ROOT).as_posix()
    video, cover = post_dir / "reel.mp4", post_dir / "reel_cover.jpg"
    caption = (post_dir / "caption.txt").read_text(encoding="utf-8").strip()
    found = find_existing(user, token, caption, ("VIDEO", "REELS"))
    if found:
        print(f"[skip] 같은 캡션 릴스가 이미 있음 → 기록만: {found['permalink']}")
        return record(post_dir / "reel_published.json", found["media_id"], token, found)
    params = {"media_type": "REELS", "video_url": f"{RAW}/{rel}/reel.mp4", "caption": caption, "share_to_feed": "true"}
    wait_public(params["video_url"])
    if cover.exists():
        params["cover_url"] = f"{RAW}/{rel}/reel_cover.jpg"
        wait_public(params["cover_url"])
    cid = call("POST", f"{user}/media", token, params)["id"]
    try:   # 영상 처리는 1분 안팎, 최대 10분 대기. ERROR가 와도 3분은 더 물어봄(12/2)
        wait_finished(cid, token, tries=120, error_grace=36)
    except RuntimeError as e:   # 그래도 안 되면 영상을 한 번 다시 맡긴다
        print(f"[warn] 릴스 처리 실패 → 한 번 다시 맡김: {e}", flush=True)
        cid = call("POST", f"{user}/media", token, params)["id"]
        wait_finished(cid, token, tries=120, error_grace=36)
    link = publish_checked(user, token, cid, caption, ("VIDEO", "REELS"), post_dir / "reel_published.json")
    video.unlink()   # 저장소가 커지지 않게 영상은 지운다
    cover.unlink(missing_ok=True)
    return link


PUBLISH_AT = datetime.time(7, 30)   # 50·60대 활동 시간. 이 시각 전에는 절대 게시하지 않는다


def wait_until_publish_time():
    """07:30 전에 시작된 실행은 07:30까지 기다린다. 07:30 이후 시작이면 바로 게시."""
    now = datetime.datetime.now(KST)
    target = datetime.datetime.combine(now.date(), PUBLISH_AT, KST)
    if now < target:
        wait = (target - now).total_seconds()
        print(f"[wait] {target:%H:%M} 게시 시각까지 {wait / 60:.0f}분 대기", flush=True)
        time.sleep(wait)
        # 기다리는 동안 승인된 게시물이 있을 수 있으니 최신 상태로 갱신
        subprocess.run(["git", "pull", "--rebase", "--quiet"], cwd=ROOT, check=False)


def main():
    accounts = json.loads(os.environ["IG_ACCOUNTS"])
    # 예약 실행이든 PC의 07:25 즉시 실행 요청(dispatch)이든 07:30 전이면 기다린다
    wait_until_publish_time()
    today = datetime.datetime.now(KST).date().isoformat()
    failed = False
    for meta_file in sorted(ROOT.glob("queue/*/*/meta.json")):
        post_dir = meta_file.parent
        client, date = post_dir.parent.name, post_dir.name
        card_due = not (post_dir / "published.json").exists()
        reel_due = (post_dir / "reel.mp4").exists() and not (post_dir / "reel_published.json").exists()
        if not card_due and not reel_due:
            continue
        if date > today:
            print(f"[wait] {client}/{date} 발행일 전")
            continue
        if client not in accounts:
            print(f"[skip] {client}: IG_ACCOUNTS 에 계정 정보 없음")
            continue
        if card_due:
            try:
                link = publish(post_dir, accounts[client])
                print(f"[published] {client}/{date} → {link}")
            except RateLimited as e:
                print(f"[ERROR] {client}/{date}: 요청 제한 — 이 실행은 여기서 멈춤: {e}")
                sys.exit(1)
            except Exception as e:  # 한 건이 실패해도 나머지는 진행
                failed = True
                print(f"[ERROR] {client}/{date}: {e}")
                continue   # 카드가 실패하면 릴스도 다음 실행에서 카드와 함께
        if reel_due:
            try:
                link = publish_reel(post_dir, accounts[client])
                print(f"[reel] {client}/{date} → {link}")
            except RateLimited as e:
                print(f"[ERROR] {client}/{date} 릴스: 요청 제한 — 이 실행은 여기서 멈춤: {e}")
                sys.exit(1)
            except Exception as e:  # 릴스가 실패해도 카드 게시는 그대로
                failed = True
                print(f"[ERROR] {client}/{date} 릴스: {e}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()

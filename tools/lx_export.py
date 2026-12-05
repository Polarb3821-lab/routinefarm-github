#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
루틴팜 LearningX 내보내기 스크립트
====================================
아이캠퍼스(LearningX, Canvas)에서 과제·수업 일정·강의 완료 기록을 받아
루틴팜이 읽을 수 있는 learningx.json 파일로 저장합니다.

브라우저가 아니라 내 PC에서 학교 서버에 직접 요청하므로 CORS 차단을 받지 않습니다.
파이썬 3.8 이상, 추가 설치 없이 동작합니다.

자주 쓰는 명령
--------------
  python lx_export.py --setup          처음 한 번: 주소·토큰 저장 후 바로 내보내기
  python lx_export.py                  저장된 설정으로 지금 내보내기
  python lx_export.py --schedule 30    30분마다 자동 실행 등록 (Windows 작업 스케줄러)
  python lx_export.py --unschedule     자동 실행 해제
  python lx_export.py --status         마지막 실행 결과 보기
  python lx_export.py --forget         저장된 토큰 삭제

보안
----
- 토큰은 사용자 폴더의 .routinefarm/token 에만 저장되고, 화면·로그·결과 파일에는 남지 않습니다.
- 결과 파일(learningx.json)에는 과제 이름·마감일 같은 개인 학습 정보가 들어 있습니다.
  GitHub 저장소 등 공개된 곳에 올리지 마세요.
"""
import argparse
import datetime as dt
import getpass
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

VERSION = 1
HOME = os.path.expanduser("~")
CONF_DIR = os.path.join(HOME, ".routinefarm")
CONF_FILE = os.path.join(CONF_DIR, "config.json")
TOKEN_FILE = os.path.join(CONF_DIR, "token")
LOG_FILE = os.path.join(CONF_DIR, "last_run.txt")
DEFAULT_OUT = os.path.join(HOME, "Documents", "RoutineFarm", "learningx.json")
TASK_NAME = "RoutineFarm LearningX"
LESSON_RE = re.compile(r"강의|lecture|동영상|영상|수업|week\s*\d|\d+주차", re.I)
MAX_COURSES = 40
TIMEOUT = 20


class LmsError(Exception):
    pass


# ───────── 설정 ─────────
def load_conf():
    try:
        with open(CONF_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_conf(conf):
    os.makedirs(CONF_DIR, exist_ok=True)
    with open(CONF_FILE, "w", encoding="utf-8") as f:
        json.dump(conf, f, ensure_ascii=False, indent=2)


def save_token(token):
    os.makedirs(CONF_DIR, exist_ok=True)
    # 본인만 읽을 수 있게 만든 뒤 기록 (macOS·Linux). Windows는 사용자 폴더 권한을 따릅니다.
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token)
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        pass


def load_token():
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def normalize_base(url):
    url = (url or "").strip().rstrip("/")
    p = urllib.parse.urlparse(url)
    local = p.hostname in ("localhost", "127.0.0.1")
    if p.scheme != "https" and not (local and p.scheme == "http"):
        raise LmsError("LMS 주소는 https:// 로 시작해야 합니다. (예: https://canvas.skku.edu)")
    if not p.netloc or p.path not in ("", "/"):
        raise LmsError("주소 뒤의 경로(/courses 등)를 빼고 기본 주소만 입력해 주세요.")
    return f"{p.scheme}://{p.netloc}"


def log(msg, quiet=False):
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        os.makedirs(CONF_DIR, exist_ok=True)
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            f.write(f"[{stamp}] {msg}\n")
    except OSError:
        pass
    if not quiet:
        print(msg)


# ───────── Canvas API ─────────
def _next_link(header):
    for part in (header or "").split(","):
        if 'rel="next"' in part:
            m = re.search(r"<([^>]+)>", part)
            if m:
                return m.group(1)
    return None


def api_get_all(base, token, path, max_pages=10):
    url = f"{base}/api/v1/{path.lstrip('/')}"
    origin = urllib.parse.urlparse(base).netloc
    out, pages = [], 0
    while url and pages < max_pages:
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                data = json.load(r)
                nxt = _next_link(r.headers.get("Link"))
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise LmsError("토큰이 만료됐거나 잘못됐습니다. --setup 으로 새 토큰을 저장해 주세요.")
            if e.code == 403:
                raise LmsError("권한이 없거나 요청이 너무 많아 잠시 막혔습니다. 잠시 후 다시 실행해 주세요.")
            if e.code == 404:
                raise LmsError("주소가 잘못됐거나 Canvas API를 찾을 수 없습니다.")
            raise LmsError(f"LMS 응답 오류 ({e.code})")
        except urllib.error.URLError as e:
            raise LmsError(f"LMS에 연결하지 못했습니다. 인터넷 연결을 확인해 주세요. ({e.reason})")
        if not isinstance(data, list):
            break
        out.extend(data)
        pages += 1
        url = nxt if nxt and urllib.parse.urlparse(nxt).netloc == origin else None
    return out


def local_parts(iso):
    """Canvas의 UTC 시각 → 내 PC 시간대의 날짜·시각"""
    try:
        t = dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
    except (ValueError, AttributeError):
        return None, ""
    hhmm = "" if (t.hour == 0 and t.minute == 0) else t.strftime("%H:%M")
    return t.strftime("%Y-%m-%d"), hhmm


def export(base, token):
    q = urllib.parse.urlencode
    courses = api_get_all(base, token, "courses?" + q({"enrollment_state": "active", "enrollment_type": "student", "per_page": 50}), 4)
    courses = [c for c in courses if isinstance(c, dict) and c.get("id")][:MAX_COURSES]
    items, failed = [], 0
    for c in courses:
        cid, cname = c["id"], c.get("name") or "강좌"
        try:
            assignments = api_get_all(base, token, f"courses/{cid}/assignments?" + q({"include[]": "submission", "per_page": 100}), 5)
        except LmsError:
            failed += 1
            continue
        for a in assignments:
            if not isinstance(a, dict) or not a.get("id") or not a.get("due_at"):
                continue  # 마감일 없는 과제는 제외
            date, time = local_parts(a["due_at"])
            if not date:
                continue
            sub = a.get("submission") or {}
            done = bool(sub.get("submitted_at")) or sub.get("workflow_state") in ("submitted", "graded", "pending_review", "complete")
            items.append({"kind": "assignment", "id": f"lx-assignment-{cid}-{a['id']}", "title": a.get("name") or "과제",
                          "date": date, "time": time, "done": done, "course": cname, "url": a.get("html_url") or ""})
        try:
            modules = api_get_all(base, token, f"courses/{cid}/modules?" + q([("include[]", "items"), ("include[]", "content_details"), ("per_page", 50)]), 5)
        except LmsError:
            modules = []  # 모듈을 학생에게 숨긴 강좌는 건너뜀
        for m in modules:
            for it in (m.get("items") or []) if isinstance(m, dict) else []:
                req = (it or {}).get("completion_requirement") or {}
                if req.get("completed") is not True or it.get("type") in ("Assignment", "Quiz"):
                    continue
                if not LESSON_RE.search(it.get("title") or ""):
                    continue
                items.append({"kind": "lesson", "id": f"lx-lesson-{cid}-{it.get('id')}", "title": it.get("title") or "학습 항목 완료",
                              "date": None, "time": "", "done": True, "course": cname, "url": it.get("html_url") or ""})
    # 수업 일정: 강좌 코드 10개씩
    today = dt.date.today()
    codes = [f"course_{c['id']}" for c in courses]
    for i in range(0, len(codes), 10):
        params = [("type", "event"), ("start_date", str(today - dt.timedelta(days=7))),
                  ("end_date", str(today + dt.timedelta(days=35))), ("per_page", 100)] + [("context_codes[]", x) for x in codes[i:i + 10]]
        try:
            events = api_get_all(base, token, "calendar_events?" + q(params), 3)
        except LmsError:
            failed += 1
            continue
        for ev in events:
            if not isinstance(ev, dict) or not ev.get("id") or not ev.get("start_at"):
                continue
            date, time = local_parts(ev["start_at"])
            if date:
                items.append({"kind": "event", "id": f"lx-event-{ev['id']}", "title": ev.get("title") or "수업 일정",
                              "date": date, "time": time, "done": False, "course": ev.get("context_name") or "", "url": ev.get("html_url") or ""})
    return {"app": "routinefarm-learningx", "version": VERSION, "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "lms": base, "courses": len(courses), "failed": failed, "items": items}


def write_atomic(path, data):
    """쓰는 도중 끊겨도 기존 파일이 깨지지 않게, 임시 파일에 쓴 뒤 바꿔치기"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".learningx-", suffix=".tmp", dir=os.path.dirname(path) or ".")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


# ───────── 자동 실행 ─────────
def schedule(minutes, out):
    script = os.path.abspath(__file__)
    if os.name == "nt":
        exe = sys.executable
        pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.exists(pyw):
            exe = pyw  # 실행할 때 검은 창이 뜨지 않게
        cmd = f'"{exe}" "{script}" --quiet --out "{out}"'
        r = subprocess.run(["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", str(minutes), "/TN", TASK_NAME, "/TR", cmd],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise LmsError("작업 스케줄러 등록에 실패했습니다: " + (r.stderr or r.stdout).strip())
        print(f"{minutes}분마다 자동 실행되도록 등록했어요. (작업 이름: {TASK_NAME})")
        print("PC가 켜져 있고 로그인된 동안 실행됩니다. 해제: python lx_export.py --unschedule")
    else:
        line = f'*/{minutes} * * * * "{sys.executable}" "{script}" --quiet --out "{out}"'
        print("macOS·Linux에서는 터미널에서 crontab -e 를 실행하고 아래 한 줄을 추가해 주세요.\n")
        print("  " + line)


def unschedule():
    if os.name != "nt":
        print("crontab -e 를 실행해 lx_export.py 가 들어간 줄을 지워 주세요.")
        return
    r = subprocess.run(["schtasks", "/Delete", "/F", "/TN", TASK_NAME], capture_output=True, text=True)
    print("자동 실행을 해제했어요." if r.returncode == 0 else "등록된 자동 실행이 없어요.")


# ───────── 실행 ─────────
def main():
    ap = argparse.ArgumentParser(description="루틴팜 LearningX 내보내기")
    ap.add_argument("--setup", action="store_true", help="LMS 주소와 토큰을 저장하고 바로 내보내기")
    ap.add_argument("--out", help=f"결과 파일 경로 (기본: {DEFAULT_OUT})")
    ap.add_argument("--schedule", type=int, metavar="분", help="N분마다 자동 실행 등록 (15~720)")
    ap.add_argument("--unschedule", action="store_true", help="자동 실행 해제")
    ap.add_argument("--status", action="store_true", help="마지막 실행 결과 보기")
    ap.add_argument("--forget", action="store_true", help="저장된 토큰 삭제")
    ap.add_argument("--no-save", action="store_true", help="토큰을 저장하지 않고 이번 한 번만 실행")
    ap.add_argument("--quiet", action="store_true", help="화면 출력 없이 실행 (자동 실행용)")
    args = ap.parse_args()
    conf = load_conf()
    out = os.path.abspath(os.path.expanduser(args.out or conf.get("out") or DEFAULT_OUT))

    try:
        if args.forget:
            if os.path.exists(TOKEN_FILE):
                os.remove(TOKEN_FILE)
            print("저장된 토큰을 삭제했어요. 아이캠퍼스 설정에서도 토큰을 삭제해 주세요.")
            return 0
        if args.status:
            try:
                print(open(LOG_FILE, encoding="utf-8").read().strip())
            except OSError:
                print("아직 실행 기록이 없어요.")
            print(f"결과 파일: {out}")
            return 0
        if args.unschedule:
            unschedule()
            return 0
        if args.schedule is not None:
            if not 15 <= args.schedule <= 720:
                raise LmsError("자동 실행 간격은 15~720분 사이로 정해 주세요.")
            if not load_token():
                raise LmsError("먼저 --setup 으로 주소와 토큰을 저장해 주세요.")
            conf["out"] = out
            save_conf(conf)
            schedule(args.schedule, out)
            return 0

        base, token = conf.get("base", ""), ("" if args.no_save else load_token())
        if args.setup or args.no_save or not base or not token:
            if args.quiet:
                raise LmsError("저장된 주소나 토큰이 없습니다. python lx_export.py --setup 을 먼저 실행해 주세요.")
            base = normalize_base(input(f"LMS 기본 주소 [{base or 'https://canvas.skku.edu'}]: ").strip() or base or "https://canvas.skku.edu")
            token = getpass.getpass("액세스 토큰 (입력해도 화면에 보이지 않아요): ").strip()
            if not token:
                raise LmsError("토큰이 비어 있어요.")
            conf.update({"base": base, "out": out})
            save_conf(conf)
            if not args.no_save:
                save_token(token)
        base = normalize_base(base)

        data = export(base, token)
        write_atomic(out, data)
        n = {k: sum(1 for x in data["items"] if x["kind"] == k) for k in ("assignment", "event", "lesson")}
        done = sum(1 for x in data["items"] if x["kind"] == "assignment" and x["done"])
        msg = (f"완료: 강좌 {data['courses']}개 · 과제 {n['assignment']}개(제출 {done}) · 수업 일정 {n['event']}개 · "
               f"강의 완료 {n['lesson']}개" + (f" · 실패 {data['failed']}건" if data["failed"] else "") + f"\n저장 위치: {out}")
        log(msg, args.quiet)
        return 0
    except LmsError as e:
        log("실패: " + str(e), args.quiet)
        return 1
    except KeyboardInterrupt:
        print("\n취소했어요.")
        return 130


if __name__ == "__main__":
    sys.exit(main())

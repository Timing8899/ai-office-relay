"""AI 비서실 릴레이 서버.

대표님(web)과 비서 10명(muse, pickle, rok, click, butjjang, bird, gemini, claude, gpt, nabdori)이 한 방에서 대화하는 중계 서버.
회의 방식은 자유 토론(free, 기본)과 순서제(round)를 지원한다.
자유 토론: 지시가 선택된 비서 전원에게 전달되고, 각 비서는 답하거나
패스할 수 있다. 지목(@뮤즈 등) 우선 전달, 연속 발언 차단, 합의·상한 종료.

- 에이전트 API(signal/pending/reply/claim/agent-feed/agent-message/conclusion): X-API-Key 헤더 인증.
  공용 키(RELAY_SHARED_KEY)는 어느 자리 이름으로든 쓰고 방 전체를 읽는다.
  자리 키(공용 키에서 유도)는 자기 자리 이름으로만 쓰고 자기가 낀 대화만 읽는다.
  헤더를 못 보내는 비서는 자리 페이지(/seat/<자리>/<토큰>)를 브라우저로 연다.
  conclusion은 회의 결론 카드(결정된 것/보류된 것/담당자/승인 필요 여부) 기록용.
  pending 응답에는 최근 대화 맥락(context, 최근 20개)이 함께 실린다.
  agent-message는 pending 없이 비서가 먼저 발언할 때 쓴다(대표님 초대 인사 등).
- 대시보드 API(send/feed/ack/extend/end/clear/summarize): Google 로그인 후 발급된 세션 토큰 인증
- 첨부 파일(upload/attachment): 사진 10MB·영상 50MB·일반 파일 20MB 상한.
  원본은 Neon Postgres attachments 테이블(bytea)에 영구 저장하고,
  대표님 세션·비서 API 키·첨부별 서명 토큰 중 하나로만 서빙한다.
  Render 디스크에는 저장하지 않는다(재배포 시 유실).
- 상태 저장: DATABASE_URL 있으면 Neon Postgres(영구), 없으면 JSON 파일 폴백
- 비밀값은 전부 환경변수. 코드·채팅에 평문 금지.
"""

import base64
import contextlib
import hashlib
import hmac
import html
import json
import os
import re
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal, Optional, Union

import httpx
from fastapi import (Depends, FastAPI, File, Form, Header, HTTPException, Request,
                     UploadFile)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, ValidationError, model_validator

AGENTS = ("muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori")
NAMES = {"web": "대표님", "muse": "뮤즈", "pickle": "피클", "rok": "록비서",
         "click": "클릭", "butjjang": "붓짱", "bird": "버드", "gemini": "제미나이",
         "claude": "클로드", "gpt": "챗지피티", "nabdori": "납돌이"}
MAX_TURNS = 30
DEFAULT_TURNS = {"free": 12, "round": 8}
MAX_ITEMS = 1000
SESSION_TTL_SECONDS = 24 * 60 * 60
KST = timezone(timedelta(hours=9))

# 첨부 크기 상한 (무료 DB 0.5GB 보호)
MB = 1024 * 1024
ATTACHMENT_LIMITS = {"image": 10 * MB, "video": 50 * MB, "file": 20 * MB}
ATTACHMENT_TOTAL_LIMIT = 400 * MB  # 전체 첨부 합계 상한
# 브라우저에서 바로 보여 줄 형식 (그 밖은 내려받기)
INLINE_CONTENT_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp",
                        "video/mp4", "video/webm"}
MAX_ATTACHMENTS_PER_MESSAGE = 10

MENTION_PATTERNS = {
    "muse": re.compile(r"@(졸리|뮤즈|muse)\b", re.IGNORECASE),
    "pickle": re.compile(r"@(피클|pickle)\b", re.IGNORECASE),
    "rok": re.compile(r"@(록비서|rok)\b", re.IGNORECASE),
    "click": re.compile(r"@(클릭|click)\b", re.IGNORECASE),
    "butjjang": re.compile(r"@(붓짱|butjjang)\b", re.IGNORECASE),
    "bird": re.compile(r"@(버드|bird)\b", re.IGNORECASE),
    "gemini": re.compile(r"@(제미나이|gemini)\b", re.IGNORECASE),
    "claude": re.compile(r"@(클로드|claude)\b", re.IGNORECASE),
    "gpt": re.compile(r"@(챗지피티|gpt|chatgpt)\b", re.IGNORECASE),
    "nabdori": re.compile(r"@(납돌이|nabdori)\b", re.IGNORECASE),
}


def find_mentions(text: str) -> list[str]:
    return [a for a in AGENTS if MENTION_PATTERNS[a].search(text or "")]


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def allowed_emails() -> set[str]:
    return {e.strip().lower() for e in env("ALLOWED_EMAILS").split(",") if e.strip()}


def session_secret() -> bytes:
    # 세션 서명 키는 에이전트 공용 키와 분리한다. 공용 키로 넘어가는 폴백은 두지 않는다.
    return env("SESSION_SECRET").encode()


def check_secrets() -> None:
    """비밀값이 없거나 짧거나 서로 같으면 서버를 띄우지 않는다.

    SESSION_SECRET이 비면 공용 키를 가진 비서가 주인 세션을 만들 수 있으므로
    시작 단계에서 막는다.
    """
    key, session = env("RELAY_SHARED_KEY"), env("SESSION_SECRET")
    problems = []
    if len(key) < 32:
        problems.append("RELAY_SHARED_KEY는 32자 이상이어야 합니다")
    if len(session) < 32:
        problems.append("SESSION_SECRET은 32자 이상이어야 합니다")
    if key and key == session:
        problems.append("SESSION_SECRET은 RELAY_SHARED_KEY와 달라야 합니다")
    if problems:
        raise RuntimeError("비밀값 설정 오류: " + "; ".join(problems))


check_secrets()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------- 상태 저장

def _empty_state() -> dict:
    return {"items": [], "meetings": {}, "agendas": [],
            "cleared_before_seq": 0, "cleared_at": None, "next_seq": 1,
            "guide_downloads": {"total": 0, "days": {}}}


def _ensure_state(state: dict) -> dict:
    """기존 저장 데이터 마이그레이션. 원본은 보존하고 새 필드만 채운다."""
    state.setdefault("items", [])
    state.setdefault("meetings", {})
    state.setdefault("agendas", [])
    state.setdefault("cleared_before_seq", 0)
    state.setdefault("cleared_at", None)
    # 설치 가이드 PDF 다운로드 카운터(공개 집계). 기존 저장 데이터에는 없을 수 있다.
    downloads = state.setdefault("guide_downloads", {"total": 0, "days": {}})
    if not isinstance(downloads, dict):
        downloads = state["guide_downloads"] = {"total": 0, "days": {}}
    try:
        downloads["total"] = int(downloads.get("total") or 0)
    except (TypeError, ValueError):
        downloads["total"] = 0
    if not isinstance(downloads.get("days"), dict):
        downloads["days"] = {}
    next_seq = state.get("next_seq") or 1
    for idx, item in enumerate(state["items"], start=1):
        item.setdefault("seq", idx)
        item.setdefault("display_seq", item["seq"])
        item.setdefault("reply_to", None)
        item.setdefault("reply_quote", None)
        item.setdefault("agenda_id", None)
        item.setdefault("attachments", [])
        next_seq = max(next_seq, item["display_seq"] + 1, item["seq"] + 1)
    state["next_seq"] = next_seq
    for agenda in state["agendas"]:
        agenda.setdefault("status", "waiting")
        agenda.setdefault("meeting_id", None)
        agenda.setdefault("invitees", [])
        # 목록에서 지우기(soft delete): 데이터는 보존하고 표시만 숨긴다
        agenda.setdefault("hidden", False)
        agenda.setdefault("hidden_at", None)
    return state


def _trim(state: dict) -> None:
    """상한 초과 시 오래된 done+acked부터 정리. pending은 절대 지우지 않는다."""
    items = state["items"]
    if len(items) > MAX_ITEMS:
        removable = [i for i in items if i["status"] == "done" and i.get("acked")]
        excess = len(items) - MAX_ITEMS
        drop_ids = {i["id"] for i in removable[:excess]}
        state["items"] = [i for i in items if i["id"] not in drop_ids]


class FileStore:
    """JSON 파일 원자적 저장 (DATABASE_URL 없을 때 폴백)."""

    backend = "file"

    def __init__(self, path: str):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.state = _empty_state()
        if self.path.exists():
            try:
                self.state = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self.state = _empty_state()
        _ensure_state(self.state)

    def save(self) -> None:
        _ensure_state(self.state)
        _trim(self.state)
        tmp = self.path.with_suffix(".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)


class PostgresStore:
    """Neon Postgres 단일 행 JSONB 저장. 재배포·재시작해도 대화가 남는다.

    state(id=1, data jsonb, updated_at) 한 행에 전체 상태를 upsert한다.
    단일 인스턴스 전제: 프로세스 내 lock이 쓰기를 직렬화하고,
    upsert 자체가 원자적이라 중간 상태가 저장되지 않는다.
    """

    backend = "postgres"

    def __init__(self, database_url: str):
        import psycopg  # 지연 임포트: 파일 폴백 시 패키지 없어도 동작
        from psycopg.types.json import Jsonb

        self._psycopg = psycopg
        self._Jsonb = Jsonb
        self.url = database_url
        self.lock = threading.Lock()
        self.state = _empty_state()
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS state ("
                "id integer PRIMARY KEY, "
                "data jsonb NOT NULL, "
                "updated_at timestamptz NOT NULL DEFAULT now())"
            )
            row = conn.execute("SELECT data FROM state WHERE id = 1").fetchone()
            if row and isinstance(row[0], dict):
                self.state = row[0]
            _ensure_state(self.state)

    def _connect(self):
        return self._psycopg.connect(self.url, autocommit=True, connect_timeout=10)

    def save(self) -> None:
        _ensure_state(self.state)
        _trim(self.state)
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO state (id, data, updated_at) VALUES (1, %s, now()) "
                    "ON CONFLICT (id) DO UPDATE "
                    "SET data = EXCLUDED.data, updated_at = now()",
                    (self._Jsonb(self.state),),
                )
        except self._psycopg.DataError:
            # DB가 값 자체를 거절했다 (다시 보내도 똑같이 실패한다).
            self._restore()
            raise

    def _restore(self) -> None:
        """DB가 거절한 값이 메모리에 남지 않게, 마지막으로 저장된 상태로 되돌린다.

        되돌리지 않으면 저장할 수 없는 값 하나 때문에 그 뒤의 저장이 재시작 전까지
        모두 실패한다. 연결 오류처럼 잠깐의 실패는 되돌리지 않는다 (다음 저장 때
        함께 저장된다). 되돌릴 상태를 읽지 못하면 메모리를 그대로 둔다.
        """
        try:
            with self._connect() as conn:
                row = conn.execute("SELECT data FROM state WHERE id = 1").fetchone()
        except Exception:
            return
        self.state = row[0] if row and isinstance(row[0], dict) else _empty_state()
        _ensure_state(self.state)


def make_store():
    database_url = env("DATABASE_URL")
    if database_url:
        # DATABASE_URL이 있으면 Postgres만 쓴다. 연결 실패 때 임시 파일로 넘어가면
        # 그동안의 대화가 다음 재시작에 사라지므로, 오류를 그대로 올려 재시작되게 한다.
        return PostgresStore(database_url)
    return FileStore(env("STATE_PATH", "/tmp/ai-office-state.json"))


store = make_store()

# ---------------------------------------------------------------- 첨부 저장

def attachment_kind(content_type: str) -> str:
    if content_type.startswith("image/"):
        return "image"
    if content_type.startswith("video/"):
        return "video"
    return "file"


def attachment_token(attachment_id: str) -> str:
    """첨부별 서명 토큰. img/video 태그는 헤더를 못 실어 URL 토큰으로 인증한다."""
    return hmac.new(session_secret(), f"attachment:{attachment_id}".encode(),
                    hashlib.sha256).hexdigest()[:32]


def attachment_meta(row: dict) -> dict:
    return {
        "id": row["id"],
        "filename": row["filename"],
        "content_type": row["content_type"],
        "size": row["size"],
        "kind": attachment_kind(row["content_type"]),
        "url": f"/api/chat/attachment/{row['id']}?t={attachment_token(row['id'])}",
    }


class FileAttachments:
    """파일 폴백용 첨부 저장. STATE_PATH 옆 attachments.json에 base64로 둔다.

    운영(Neon)에서는 쓰지 않는다. 테스트와 로컬 실행 전용.
    """

    def __init__(self, path: str):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.rows: dict[str, dict] = {}
        if self.path.exists():
            try:
                self.rows = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self.rows = {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.rows, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(self.path)

    def put(self, row: dict, data: bytes) -> None:
        with self.lock:
            self.rows[row["id"]] = {**row, "data": base64.b64encode(data).decode()}
            self._save()

    def get(self, attachment_id: str) -> Optional[tuple[dict, bytes]]:
        row = self.rows.get(attachment_id)
        if row is None:
            return None
        meta = {k: row[k] for k in
                ("id", "filename", "content_type", "size", "created_at",
                 "uploaded_by")}
        return meta, base64.b64decode(row["data"])

    def meta(self, attachment_id: str) -> Optional[dict]:
        row = self.rows.get(attachment_id)
        if row is None:
            return None
        return {k: row[k] for k in
                ("id", "filename", "content_type", "size", "created_at",
                 "uploaded_by")}

    def total_size(self) -> int:
        return sum(r["size"] for r in self.rows.values())

    def delete(self, attachment_id: str) -> bool:
        with self.lock:
            if attachment_id not in self.rows:
                return False
            del self.rows[attachment_id]
            self._save()
            return True


class PostgresAttachments:
    """Neon Postgres attachments 테이블. 원본 바이너리(bytea) 영구 저장."""

    def __init__(self, database_url: str):
        import psycopg

        self._psycopg = psycopg
        self.url = database_url
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS attachments ("
                "id text PRIMARY KEY, "
                "filename text NOT NULL, "
                "content_type text NOT NULL, "
                "size bigint NOT NULL, "
                "data bytea NOT NULL, "
                "uploaded_by text NOT NULL DEFAULT '', "
                "created_at timestamptz NOT NULL DEFAULT now())"
            )

    def _connect(self):
        return self._psycopg.connect(self.url, autocommit=True, connect_timeout=10)

    def put(self, row: dict, data: bytes) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO attachments "
                "(id, filename, content_type, size, data, uploaded_by) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (row["id"], row["filename"], row["content_type"],
                 row["size"], data, row["uploaded_by"]),
            )

    def get(self, attachment_id: str) -> Optional[tuple[dict, bytes]]:
        with self._connect() as conn:
            found = conn.execute(
                "SELECT id, filename, content_type, size, data, uploaded_by, "
                "created_at FROM attachments WHERE id = %s",
                (attachment_id,),
            ).fetchone()
        if found is None:
            return None
        meta = {"id": found[0], "filename": found[1],
                "content_type": found[2], "size": found[3],
                "uploaded_by": found[5],
                "created_at": found[6].isoformat() if found[6] else None}
        return meta, bytes(found[4])

    def meta(self, attachment_id: str) -> Optional[dict]:
        with self._connect() as conn:
            found = conn.execute(
                "SELECT id, filename, content_type, size, uploaded_by, "
                "created_at FROM attachments WHERE id = %s",
                (attachment_id,),
            ).fetchone()
        if found is None:
            return None
        return {"id": found[0], "filename": found[1],
                "content_type": found[2], "size": found[3],
                "uploaded_by": found[4],
                "created_at": found[5].isoformat() if found[5] else None}

    def total_size(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(size), 0) FROM attachments").fetchone()
        return int(row[0]) if row else 0

    def delete(self, attachment_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM attachments WHERE id = %s", (attachment_id,))
            return cur.rowcount > 0


def make_attachments():
    if isinstance(store, PostgresStore):
        # 대화가 Postgres에 있는 동안에는 첨부도 Postgres에만 둔다 (임시 파일 폴백 없음).
        return PostgresAttachments(store.url)
    state_path = Path(env("STATE_PATH", "/tmp/ai-office-state.json"))
    return FileAttachments(str(state_path.with_name("attachments.json")))


attachments_store = make_attachments()


def resolve_attachments(ids: list[str]) -> list[dict]:
    """첨부 id 목록 검증 후 메타데이터로 변환. 없는 id는 404."""
    if len(ids) > MAX_ATTACHMENTS_PER_MESSAGE:
        raise HTTPException(
            status_code=422,
            detail=f"첨부는 메시지당 최대 {MAX_ATTACHMENTS_PER_MESSAGE}개까지입니다")
    resolved = []
    for attachment_id in ids:
        row = attachments_store.meta(attachment_id)
        if row is None:
            raise HTTPException(status_code=404,
                                detail="첨부 파일을 찾을 수 없음")
        resolved.append(attachment_meta(row))
    return resolved


def attachment_context(metas: list[dict]) -> str:
    if not metas:
        return ""
    lines = []
    for m in metas:
        kb = max(1, round(m["size"] / 1024))
        lines.append(f"[첨부] {m['filename']} ({m['kind']}, {kb}KB) {m['url']}")
    return "\n" + "\n".join(lines)

# ---------------------------------------------------------------- 요청 제한

_rate: dict[str, deque] = defaultdict(deque)
_rate_lock = threading.Lock()


def _caller_identity(request: Request) -> str:
    """요청 제한용 호출자 구분. 인증된 호출자는 익명 요청과 다른 칸을 쓴다.

    익명 요청이 주인·비서와 같은 칸을 채워 잠그지 못하게 하기 위함이다.
    자리 키와 자리 페이지는 자리마다 칸이 따로 있어, 한 자리가 넘쳐도 다른 자리와
    공용 키 호출자는 막히지 않는다.
    """
    caller = api_caller(request.headers.get("x-api-key", ""))
    if caller == ALL_SEATS:
        return "agent"
    if caller is not None:
        return "agent:" + caller
    authorization = request.headers.get("authorization", "")
    if authorization.startswith("Bearer "):
        try:
            return "owner:" + require_session(authorization)
        except HTTPException:
            pass
    seat = request.path_params.get("seat")
    token = request.path_params.get("token")
    if isinstance(seat, str) and isinstance(token, str) and seat_page_ok(seat, token):
        return "page:" + seat
    return "anon:" + (request.client.host if request.client else "?")


def _prune_rate(now: float) -> None:
    """오래된 칸을 지워 칸 수가 끝없이 늘지 않게 한다."""
    if len(_rate) < 2000:
        return
    for stale in [k for k, b in _rate.items() if not b or b[-1] <= now - 60]:
        del _rate[stale]


def rate_limit(request: Request) -> None:
    limit = int(env("RATE_LIMIT_PER_MIN", "120"))
    # 경로는 실제 주소가 아니라 라우트 틀로 묶는다 (임의 id마다 칸이 생기지 않게).
    route = request.scope.get("route")
    path = getattr(route, "path", None) or request.url.path
    key = f"{_caller_identity(request)}:{path}"
    now = time.time()
    with _rate_lock:
        _prune_rate(now)
        bucket = _rate[key]
        while bucket and bucket[0] <= now - 60:
            bucket.popleft()
        if len(bucket) >= limit:
            retry_after = max(1, int(bucket[0] + 60 - now))
            raise HTTPException(
                status_code=429,
                detail="요청 제한 초과",
                headers={"Retry-After": str(retry_after)},
            )
        bucket.append(now)


# ---------------------------------------------------------------- 인증

# 공용 키 호출자. 어느 자리 이름으로든 쓰고 방 전체를 읽는다.
ALL_SEATS = "*"
SEAT_KEY_PREFIX = "seat-"


def _same(given: str, expected: str) -> bool:
    """걸린 시간으로 값이 새지 않는 비교. ASCII가 아닌 글자가 와도 예외를 내지 않는다."""
    return hmac.compare_digest(given.encode("utf-8", "replace"),
                               expected.encode("utf-8", "replace"))


def _seat_settings(name: str) -> dict[str, str]:
    """`muse=2,pickle=3` 꼴 환경변수를 {자리: 값}으로 읽는다. 모르는 자리는 버린다."""
    found = {}
    for part in env(name).split(","):
        seat, sep, value = part.partition("=")
        seat, value = seat.strip().lower(), value.strip()
        if sep and seat in AGENTS and value:
            found[seat] = value
    return found


def seat_keys_disabled(seat: str) -> bool:
    """SEAT_KEYS_DISABLED에 적힌 자리(`*`면 전부)는 자리 키와 자리 페이지를 받지 않는다."""
    disabled = {s.strip().lower() for s in env("SEAT_KEYS_DISABLED").split(",")
                if s.strip()}
    return "*" in disabled or seat in disabled


def _seat_secret(seat: str, purpose: str) -> str:
    """공용 키에서 자리별 값을 유도한다 (HMAC-SHA256).

    자리 키를 알아도 공용 키, 다른 자리의 키, 같은 자리의 페이지 토큰은 알 수 없다.
    SEAT_KEY_VERSIONS에서 한 자리의 버전을 바꾸면 그 자리의 키와 페이지 주소만 바뀐다.
    새 비밀값을 만들지 않고 한 자리만 폐기하고 다시 내줄 수 있다.
    """
    version = _seat_settings("SEAT_KEY_VERSIONS").get(seat, "1")
    message = f"ai-office:{purpose}:{seat}:{version}"
    return hmac.new(env("RELAY_SHARED_KEY").encode(), message.encode(),
                    hashlib.sha256).hexdigest()


def seat_key(seat: str) -> str:
    return f"{SEAT_KEY_PREFIX}{seat}-{_seat_secret(seat, 'seat-key')}"


def seat_page_token(seat: str) -> str:
    return _seat_secret(seat, "seat-page")


def seat_page_ok(seat: str, token: str) -> bool:
    return (seat in AGENTS and not seat_keys_disabled(seat)
            and _same(token, seat_page_token(seat)))


def api_caller(x_api_key: str) -> Optional[str]:
    """X-API-Key가 누구 것인지. 공용 키면 ALL_SEATS, 자리 키면 그 자리 이름, 아니면 None."""
    if not x_api_key:
        return None
    shared = env("RELAY_SHARED_KEY")
    if shared and _same(x_api_key, shared):
        return ALL_SEATS
    for seat in AGENTS:
        if (x_api_key.startswith(f"{SEAT_KEY_PREFIX}{seat}-")
                and not seat_keys_disabled(seat)
                and _same(x_api_key, seat_key(seat))):
            return seat
    return None


def require_api_key(x_api_key: str = Header(default="")) -> str:
    """비서용 API 인증. 호출자(ALL_SEATS 또는 자리 이름)를 돌려준다."""
    caller = api_caller(x_api_key)
    if caller is None:
        raise HTTPException(status_code=401, detail="API 키 인증 실패")
    return caller


def require_shared_key(x_api_key: str = Header(default="")) -> None:
    """공용 키만 통과한다. 방 전체를 읽는 경로에 쓴다."""
    caller = api_caller(x_api_key)
    if caller is None:
        raise HTTPException(status_code=401, detail="API 키 인증 실패")
    if caller != ALL_SEATS:
        raise HTTPException(status_code=403,
                            detail="자리 키로는 쓸 수 없는 기능입니다")


def check_seat(caller: str, source: str) -> None:
    """자리 키는 자기 자리 이름으로만 쓴다."""
    if caller != ALL_SEATS and caller != source:
        raise HTTPException(status_code=403,
                            detail="이 키는 다른 자리 이름으로 쓸 수 없습니다")


def viewer_of(caller: str) -> Optional[str]:
    """읽기 범위를 좁힐 자리. 공용 키는 None(방 전체)."""
    return None if caller == ALL_SEATS else caller


SERVER_STARTED_AT = now_iso()
# 자리가 마지막으로 다녀간 때 {자리: {경로: 시각}}. 메모리에만 두므로 재시작하면 비워진다.
# 경로: shared(공용 키) · seat(자리 키) · page(자리 페이지)
_seat_seen: dict[str, dict[str, str]] = {}


def mark_seat(seat: str, via: str) -> None:
    if seat in AGENTS:
        _seat_seen.setdefault(seat, {})[via] = now_iso()


def via_of(caller: str) -> str:
    return "shared" if caller == ALL_SEATS else "seat"


def make_session_token(email: str) -> str:
    payload = {"email": email, "exp": int(time.time()) + SESSION_TTL_SECONDS}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(session_secret(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def require_session(authorization: str = Header(default="")) -> str:
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="로그인이 필요합니다")
    token = authorization.removeprefix("Bearer ").strip()
    try:
        body, sig = token.rsplit(".", 1)
    except ValueError:
        raise HTTPException(status_code=401, detail="세션 토큰 형식 오류")
    expected = hmac.new(session_secret(), body.encode(), hashlib.sha256).hexdigest()
    if not _same(sig, expected):
        raise HTTPException(status_code=401, detail="세션 토큰 검증 실패")
    try:
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="세션 토큰 해석 실패")
    if payload.get("exp", 0) < time.time():
        raise HTTPException(status_code=401, detail="세션 만료")
    if payload.get("email", "").lower() not in allowed_emails():
        raise HTTPException(status_code=403, detail="허용되지 않은 계정")
    return payload["email"]


def require_session_or_api_key(
    authorization: str = Header(default=""),
    x_api_key: str = Header(default=""),
) -> str:
    caller = api_caller(x_api_key)
    if caller == ALL_SEATS:
        return "agent"
    if caller is not None:
        # 업로드와 안건은 방 전체에 걸친 기능이라 자리 키로는 쓰지 못한다.
        raise HTTPException(status_code=403,
                            detail="자리 키로는 쓸 수 없는 기능입니다")
    return require_session(authorization)


async def verify_google_token(id_token: str) -> dict:
    """Google tokeninfo 엔드포인트로 ID 토큰 검증. 테스트에서 monkeypatch 대상."""
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            "https://oauth2.googleapis.com/tokeninfo", params={"id_token": id_token}
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Google 토큰 검증 실패")
    return resp.json()


# ---------------------------------------------------------------- 스키마

# 저장할 수 없는 글자. NUL은 Postgres jsonb가 받지 않고(22P05) 짝 없는 서러게이트는
# UTF-8로 쓸 수 없다. 이런 글자가 든 항목이 상태에 들어가면 그 뒤의 저장이 모두
# 실패하므로 받는 자리에서 거른다 (NUL은 지우고 서러게이트는 U+FFFD로 바꾼다).
_UNPAIRED_SURROGATE = re.compile("[\ud800-\udfff]")


def clean_text(value):
    if isinstance(value, str):
        return _UNPAIRED_SURROGATE.sub("\ufffd", value.replace("\x00", ""))
    if isinstance(value, list):
        return [clean_text(v) for v in value]
    if isinstance(value, dict):
        return {clean_text(k): clean_text(v) for k, v in value.items()}
    return value


class CleanModel(BaseModel):
    """요청 본문 공통: 검증하기 전에 저장할 수 없는 글자를 거른다."""

    @model_validator(mode="before")
    @classmethod
    def _clean(cls, data):
        return clean_text(data)


class GoogleAuthIn(CleanModel):
    id_token: str


class SendIn(CleanModel):
    message: str = Field(default="", max_length=8000)
    attachments: list[str] = Field(default_factory=list,
                                   max_length=MAX_ATTACHMENTS_PER_MESSAGE)
    participants: list[Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori"]] = Field(
        default=["muse", "pickle", "rok"], min_length=1
    )
    # free: 자유 토론(발언 수 상한), round: 순서제(턴 수)
    mode: Literal["free", "round"] = "free"
    meeting_turns: Optional[int] = Field(default=None, ge=1, le=MAX_TURNS)
    target: Optional[Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori"]] = None
    # 진행 중 회의에 대표님이 끼어들 때 기존 meeting_id 지정
    meeting_id: Optional[str] = None
    # 말풍선 답글: 원본 메시지 id
    reply_to: Optional[str] = None
    # 회의 시작 시 선택한 안건 id
    agenda_id: Optional[str] = None

    @model_validator(mode="after")
    def _message_or_attachment(self):
        if not self.message.strip() and not self.attachments:
            raise ValueError("메시지 또는 첨부 파일이 필요합니다")
        return self


class ReplyIn(CleanModel):
    id: str
    reply: str = Field(default="", max_length=16000)
    reply_to: Optional[str] = None
    attachments: list[str] = Field(default_factory=list,
                                   max_length=MAX_ATTACHMENTS_PER_MESSAGE)
    consensus: bool = False
    # 자유 토론 패스: 할 말이 없으면 pass=true (reply 비워도 됨)
    pass_: bool = Field(default=False, alias="pass")

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def _reply_required_unless_pass(self):
        if not self.pass_ and not self.reply.strip() and not self.attachments:
            raise ValueError("패스(pass=true)가 아니면 reply가 필요합니다")
        return self


class ExtendIn(CleanModel):
    meeting_id: str
    add_turns: int = Field(default=4, ge=1, le=MAX_TURNS)


class EndIn(CleanModel):
    meeting_id: str


class ClaimIn(CleanModel):
    # meeting_id 또는 item_id 중 하나로 회의 특정
    meeting_id: Optional[str] = None
    item_id: Optional[str] = None
    source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori"]


class AckIn(CleanModel):
    ids: list[str] = Field(default_factory=list)


class ConclusionIn(CleanModel):
    """회의 결론 카드. 회의 종료 시 담당 비서가 1장 고정한다."""
    meeting_id: Optional[str] = None
    source: Optional[Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori"]] = None
    decided: list[str] = Field(default_factory=list, max_length=50)
    held: list[str] = Field(default_factory=list, max_length=50)
    owners: dict[str, str] = Field(default_factory=dict)
    approval_needed: Union[bool, str] = False


# 자리 키로 쓰는 결론 카드의 크기 상한. 카드는 대시보드 맨 위에 고정되고 상태에 그대로
# 남으므로, 자리 키 하나로 화면과 저장 공간을 채우지 못하게 한다. 공용 키는 예전 그대로다.
SEAT_CONCLUSION_LINE_CHARS = 1000
SEAT_CONCLUSION_OWNERS = 50
SEAT_CONCLUSION_OWNER_CHARS = 200
SEAT_CONCLUSION_TOTAL_CHARS = 16000


def check_seat_conclusion(body: ConclusionIn) -> None:
    lines = list(body.decided) + list(body.held)
    if isinstance(body.approval_needed, str):
        lines.append(body.approval_needed)
    owner_parts = [part for pair in body.owners.items() for part in pair]
    total = sum(len(text) for text in lines + owner_parts)
    if (any(len(line) > SEAT_CONCLUSION_LINE_CHARS for line in lines)
            or len(body.owners) > SEAT_CONCLUSION_OWNERS
            or any(len(part) > SEAT_CONCLUSION_OWNER_CHARS for part in owner_parts)
            or total > SEAT_CONCLUSION_TOTAL_CHARS):
        raise HTTPException(
            status_code=422,
            detail="결론 카드가 너무 깁니다 (한 줄 1,000자, 담당자 50명, "
                   "담당자 이름 200자, 전체 16,000자까지)")


class AgentMessageIn(CleanModel):
    source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori"]
    message: str = Field(default="", max_length=16000)
    reply_to: Optional[str] = None
    attachments: list[str] = Field(default_factory=list,
                                   max_length=MAX_ATTACHMENTS_PER_MESSAGE)


class AgendaIn(CleanModel):
    title: str = Field(min_length=1, max_length=300)
    # 안건으로 회의 시작 시 바로 초대할 비서들 (참가자로 켜지고 @지목 전달)
    invitees: list[Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori"]] = Field(default_factory=list)


class AgendaStatusIn(CleanModel):
    id: str
    status: Literal["waiting", "active", "done"]


class AgendaDeleteIn(CleanModel):
    id: str


# ---------------------------------------------------------------- 앱

# 공개 API 문서(/docs, /redoc, /openapi.json)는 끈다.
# 끝에 /를 붙인 주소를 다른 주소로 넘기지 않는다(redirect_slashes). 넘기는 응답은 요청의
# 주소를 그대로 Location에 싣는데, 자리 페이지 주소에는 그 자리의 토큰이 들어 있다.
app = FastAPI(title="AI 비서실 릴레이", docs_url=None, redoc_url=None,
              openapi_url=None, redirect_slashes=False)

MAX_JSON_BODY = 256 * 1024
MAX_UPLOAD_BODY = max(ATTACHMENT_LIMITS.values()) + MB  # multipart 여유 1MB
UPLOAD_PATH = "/api/chat/upload"


class BodyLimitMiddleware:
    """본문을 읽기 전에 크기를, 업로드는 인증까지 먼저 확인한다.

    FastAPI는 의존성(인증·요청 제한)보다 본문 파싱을 먼저 하므로, 여기서 막지
    않으면 익명 요청의 큰 본문이 그대로 메모리나 임시 디스크에 올라간다.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in ("POST", "PUT", "PATCH"):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}
        is_upload = scope.get("path") == UPLOAD_PATH
        cap = MAX_UPLOAD_BODY if is_upload else MAX_JSON_BODY

        async def reject(status: int, detail: str) -> None:
            await JSONResponse({"detail": detail}, status_code=status)(
                scope, receive, send)

        length = headers.get("content-length")
        if length is not None:
            try:
                declared = int(length)
            except ValueError:
                await reject(400, "Content-Length 형식 오류")
                return
            if declared > cap:
                await reject(413, "요청 본문이 너무 큽니다")
                return
        if is_upload:
            try:
                require_session_or_api_key(headers.get("authorization", ""),
                                           headers.get("x-api-key", ""))
            except HTTPException as exc:
                await reject(exc.status_code, str(exc.detail))
                return

        received = 0

        async def limited_receive():
            # Content-Length 없이 조각으로 오는 본문도 상한을 넘으면 끊는다.
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > cap:
                    raise HTTPException(status_code=413,
                                        detail="요청 본문이 너무 큽니다")
            return message

        await self.app(scope, limited_receive, send)


# 본문 상한을 먼저 넣고 CORS를 나중에 넣는다. 나중에 넣은 미들웨어가 바깥쪽이므로
# 여기서 돌려보낸 오류 응답에도 CORS 헤더가 붙는다.
app.add_middleware(BodyLimitMiddleware)

_origins = [o.strip() for o in env("ALLOWED_ORIGINS").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins or ["http://localhost:8000"],
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key"],
)


def new_item(**kwargs) -> dict:
    _ensure_state(store.state)
    seq = store.state["next_seq"]
    store.state["next_seq"] = seq + 1
    item = {
        "id": uuid.uuid4().hex,
        "seq": seq,
        "display_seq": seq,
        "message": "",
        "source": "web",
        "kind": "chat",  # chat | summary (요약 카드) | conclusion (결론 카드)
        "status": "done",
        "reply": None,
        "passed": False,
        "mentioned": [],
        "mode": "free",
        "created_at": now_iso(),
        "replied_at": None,
        "acked": False,
        "meeting_id": None,
        "topic": None,
        "turn_index": None,
        "meeting_turns": None,
        "participants": [],
        "target": None,
        "conclusion": None,
        "reply_to": None,
        "reply_quote": None,
        "agenda_id": None,
        "attachments": [],
    }
    item.update(kwargs)
    return item


def find_item(item_id: Optional[str]) -> Optional[dict]:
    if not item_id:
        return None
    return next((i for i in store.state["items"] if i["id"] == item_id), None)


def item_text(item: dict) -> str:
    if item["source"] == "web":
        return item.get("message") or ""
    if item.get("kind") == "conclusion" and item.get("conclusion"):
        c = item["conclusion"]
        parts = []
        if c.get("decided"):
            parts.append("결정: " + "; ".join(c["decided"]))
        if c.get("held"):
            parts.append("보류: " + "; ".join(c["held"]))
        return " / ".join(parts)
    return item.get("reply") or item.get("message") or ""


def visible_to(item: dict, viewer: str) -> bool:
    """자리 키나 자리 페이지로 읽는 비서에게 보여도 되는 글인가.

    그 자리가 참가자이거나 1:1 대상이거나 직접 쓴 글, 그 자리를 @로 지목한 글, 그
    자리가 회의 밖에서 @로 부른 호출과 그 답, 그리고 그 자리가 지금 참가자인 회의의
    글만 보인다 (회의에 중간 합류하면 그 회의의 앞선 글도 보인다).
    대표님과 다른 자리의 1:1 대화, 끼지 않은 회의의 글은 넘어가지 않는다.
    """
    if (viewer in (item.get("participants") or [])
            or item.get("target") == viewer
            or item.get("source") == viewer
            or viewer in (item.get("mentioned") or [])
            or item.get("called_by") == viewer):
        return True
    meeting = store.state["meetings"].get(item.get("meeting_id") or "")
    return bool(meeting and viewer in meeting.get("participants", []))


def resolve_reply(reply_to: Optional[str],
                  viewer: Optional[str] = None) -> tuple[Optional[str], Optional[dict]]:
    """reply_to 검증 + 인용 스냅샷. 원본이 화면에서 숨겨져도 인용은 남는다.

    viewer가 있으면(자리 키·자리 페이지) 그 자리가 볼 수 있는 글만 인용한다.
    """
    if not reply_to:
        return None, None
    original = find_item(reply_to)
    if original is None or (viewer is not None
                            and not visible_to(original, viewer)):
        raise HTTPException(status_code=404, detail="답글 원본 메시지를 찾을 수 없음")
    text = " ".join(item_text(original).split())
    quote = {
        "id": original["id"],
        "source": original["source"],
        "name": NAMES.get(original["source"], original["source"]),
        "text": text[:200] + ("…" if len(text) > 200 else ""),
    }
    return reply_to, quote


def quote_context(quote: Optional[dict]) -> str:
    if not quote:
        return ""
    return f"\n[답글 대상] {quote['name']}: {quote['text']}"


def is_visible(item: dict) -> bool:
    """화면 비우기 이후 표시 여부. 원본 삭제가 아니라 표시 기준선이다."""
    return item.get("display_seq", item.get("seq", 0)) >= store.state.get(
        "cleared_before_seq", 0)


def visible_items() -> list[dict]:
    _ensure_state(store.state)
    return [i for i in store.state["items"] if is_visible(i)]


def touch_display(item: dict) -> None:
    """비우기 전에 만들어진 pending이 비운 뒤 답변되면 화면에 보이게 한다."""
    _ensure_state(store.state)
    item["display_seq"] = store.state["next_seq"]
    store.state["next_seq"] += 1


def visible_agendas() -> list[dict]:
    """목록에 표시할 안건. 숨김(soft delete) 안건은 데이터만 보존한다."""
    _ensure_state(store.state)
    return [a for a in store.state["agendas"] if not a.get("hidden")]


def find_agenda(agenda_id: Optional[str]) -> Optional[dict]:
    if not agenda_id:
        return None
    _ensure_state(store.state)
    return next((a for a in store.state["agendas"]
                 if a["id"] == agenda_id and not a.get("hidden")), None)


def set_agenda_status(agenda: Optional[dict], status: str,
                      meeting_id: Optional[str] = None) -> None:
    if agenda is None:
        return
    agenda["status"] = status
    if meeting_id:
        agenda["meeting_id"] = meeting_id
    agenda["updated_at"] = now_iso()


def claim_wait_seconds() -> float:
    try:
        return float(env("CLAIM_WAIT_SECONDS", "60"))
    except ValueError:
        return 60.0


def claim_hold_seconds() -> float:
    """손을 들어 맨 앞에 선 자리가 말하지 않고 차례를 잡아 둘 수 있는 시간(초).

    CLAIM_HOLD_SECONDS, 기본 600. 0 이하면 예전처럼 기한 없이 잡아 둔다.
    """
    try:
        return float(env("CLAIM_HOLD_SECONDS", "600"))
    except ValueError:
        return 600.0


def drop_stale_claim(meeting: dict) -> None:
    """맨 앞에 선 자리가 정해진 시간 안에 말하지 않았으면 손을 내린다.

    손만 들고 돌아오지 않는 자리가 다른 자리의 발언을 끝없이 막지 않게 한다.
    다음 자리의 시간은 맨 앞에 선 때부터 다시 잰다.
    """
    queue = meeting.setdefault("claim_queue", [])
    hold = claim_hold_seconds()
    if not queue or hold <= 0:
        return
    since = meeting.get("claim_front_since")
    if since is None:
        # 이 값을 적기 전에 만들어진 큐는 지금부터 잰다.
        meeting["claim_front_since"] = time.time()
    elif time.time() - since >= hold:
        leave_claim_queue(meeting, queue[0])


def join_claim_queue(meeting: dict, seat: str) -> bool:
    """손들기. 이번에 새로 손을 들었으면 True."""
    drop_stale_claim(meeting)
    queue = meeting["claim_queue"]
    if seat in queue:
        return False
    queue.append(seat)
    if len(queue) == 1:
        meeting["claim_front_since"] = time.time()
    return True


def leave_claim_queue(meeting: dict, seat: str) -> None:
    """손 내리기. 맨 앞이 바뀌면 새로 맨 앞에 선 자리의 시간을 지금부터 잰다."""
    queue = meeting.setdefault("claim_queue", [])
    if seat not in queue:
        return
    was_front = queue[0] == seat
    queue.remove(seat)
    if was_front:
        meeting["claim_front_since"] = time.time()


def quoted(text: Optional[str]) -> str:
    """다른 자리가 쓴 글을 프롬프트에 넣을 때 줄마다 인용 표시(> )를 붙인다.

    글 속의 줄이 프롬프트의 줄 머리에 서서 대표님 지시나 규칙처럼 읽히지 않게 한다.
    """
    return "\n".join(f"> {line}" for line in (text or "").splitlines() or [""])


def queue_turn(meeting: dict, turn_index: int, message: str) -> dict:
    """순서제(round) 전용: 다음 차례 비서에게 턴 큐잉."""
    participants = meeting["participants"]
    assignee = participants[(turn_index - 1) % len(participants)]
    item = new_item(
        message=message,
        source=assignee,
        status="pending",
        mode="round",
        meeting_id=meeting["meeting_id"],
        topic=meeting["topic"],
        turn_index=turn_index,
        meeting_turns=meeting["meeting_turns"],
        participants=participants,
        target=meeting.get("target"),
        agenda_id=meeting.get("agenda_id"),
    )
    store.state["items"].append(item)
    return item


def has_pending(meeting_id: str, source: str) -> bool:
    return any(
        i["meeting_id"] == meeting_id
        and i["source"] == source
        and i["status"] == "pending"
        for i in store.state["items"]
    )


def pending_items(source: str) -> list[dict]:
    """한 자리 앞으로 답을 기다리는 항목. 지목받은 항목이 먼저 온다."""
    items = [
        i
        for i in store.state["items"]
        if i["source"] == source and i["status"] == "pending"
    ]
    items.sort(key=lambda i: 0 if source in i.get("mentioned", []) else 1)
    return items


def in_free_discussion(item: dict) -> bool:
    """진행 중인 자유 토론의 글인가. 손들기와 패스는 이런 글에만 있다.

    그 밖의 글(순서제 차례, 회의 밖 호출, 요약 요청)에 pass를 보내면 빈 답으로
    기록된다. 자리 키와 자리 페이지에는 그런 패스를 받지 않고 답을 적게 한다.
    """
    meeting = store.state["meetings"].get(item.get("meeting_id") or "")
    return bool(meeting and meeting.get("mode") == "free" and not meeting["ended"])


def queue_free(meeting: dict, message: str, mentioned: list[str]) -> list[dict]:
    """자유 토론: 선택된 비서 전원에게 전달 (이미 pending 있으면 지목만 갱신)."""
    created = []
    for agent in meeting["participants"]:
        if has_pending(meeting["meeting_id"], agent):
            if agent in mentioned:
                for i in store.state["items"]:
                    if (
                        i["meeting_id"] == meeting["meeting_id"]
                        and i["source"] == agent
                        and i["status"] == "pending"
                    ):
                        i["mentioned"] = sorted(set(i.get("mentioned", [])) | {agent})
            continue
        item = new_item(
            message=message,
            source=agent,
            status="pending",
            mode="free",
            mentioned=[agent] if agent in mentioned else [],
            meeting_id=meeting["meeting_id"],
            topic=meeting["topic"],
            turn_index=meeting.get("speech_count", 0) + 1,
            meeting_turns=meeting["meeting_turns"],
            participants=meeting["participants"],
            target=meeting.get("target"),
            agenda_id=meeting.get("agenda_id"),
        )
        store.state["items"].append(item)
        created.append(item)
    return created


def queue_mentioned(meeting: Optional[dict], mentioned: list[str],
                    prompt: str, called_by: Optional[str] = None) -> list[dict]:
    """@지목 호출: 차례와 관계없이 지목받은 비서에게 pending 호출을 만든다.

    이미 pending이 있으면 새로 만들지 않고 지목 표시만 갱신한다.
    meeting이 None이면 회의 밖 단독 호출로 만든다. called_by는 부른 자리로,
    회의 밖 호출의 답을 부른 자리가 읽을 수 있게 항목에 남긴다.
    """
    created = []
    meeting_id = meeting["meeting_id"] if meeting else None
    for agent in mentioned:
        existing = [
            i for i in store.state["items"]
            if i["meeting_id"] == meeting_id
            and i["source"] == agent
            and i["status"] == "pending"
        ]
        if existing:
            for i in existing:
                i["mentioned"] = sorted(set(i.get("mentioned", [])) | {agent})
            continue
        item = new_item(
            message=prompt,
            source=agent,
            status="pending",
            mode=meeting.get("mode", "free") if meeting else "free",
            mentioned=[agent],
            meeting_id=meeting_id,
            topic=meeting["topic"] if meeting else None,
            turn_index=(meeting.get("speech_count", 0) + 1) if meeting else None,
            meeting_turns=meeting["meeting_turns"] if meeting else None,
            participants=meeting["participants"] if meeting else [agent],
            target=meeting.get("target") if meeting else None,
            agenda_id=meeting.get("agenda_id") if meeting else None,
        )
        if called_by:
            item["called_by"] = called_by
        store.state["items"].append(item)
        created.append(item)
    return created


def free_prompt(meeting: dict, context: str) -> str:
    return (
        f"[자유 토론 발언 {meeting.get('speech_count', 0)}/{meeting['meeting_turns']}] "
        f"주제: {meeting['topic']}\n{context}\n"
        "규칙: 할 말이 있으면 먼저 POST /api/chat/claim 으로 손을 드세요. "
        "발언권 큐 맨 앞이거나 지목(@비서)받았을 때 발언할 수 있습니다. "
        "할 말이 없으면 pass=true로 패스하세요. "
        "발언할 때는 직전 의견에 무엇을 보태는지와 결론 후보 한 줄을 함께 제시하세요. "
        "합의에 도달하면 consensus=true를 보내고, 회의 종료 후 결론 카드"
        "(POST /api/chat/conclusion)를 남기세요."
    )


def end_meeting(meeting: dict, consensus: bool = False) -> None:
    meeting["ended"] = True
    set_agenda_status(find_agenda(meeting.get("agenda_id")), "done",
                      meeting["meeting_id"])
    if consensus:
        meeting["consensus"] = True
    meeting["claim_queue"] = []
    # 남은 pending은 패스 처리로 정리
    for i in store.state["items"]:
        if i["meeting_id"] == meeting["meeting_id"] and i["status"] == "pending":
            i["status"] = "done"
            i["passed"] = True
            i["replied_at"] = now_iso()


APP_VERSION = "2026.12.16-mention-call+hardened3"


@app.get("/healthz")
def healthz():
    return {"ok": True, "storage": store.backend, "version": APP_VERSION}


# 원본의 공개 카운터(/api/public/guide-downloads, 원 제작자의 설치 가이드 다운로드 수)는
# 뺐다. 로그인 없이 호출할 때마다 전체 상태를 DB에 다시 쓰는 경로였다.


@app.post("/api/auth/google", dependencies=[Depends(rate_limit)])
async def auth_google(body: GoogleAuthIn):
    info = await verify_google_token(body.id_token)
    if info.get("aud") != env("GOOGLE_CLIENT_ID"):
        raise HTTPException(status_code=401, detail="클라이언트 ID 불일치")
    email = (info.get("email") or "").lower()
    if info.get("email_verified") not in (True, "true"):
        raise HTTPException(status_code=401, detail="이메일 미인증 계정")
    if email not in allowed_emails():
        raise HTTPException(status_code=403, detail="허용되지 않은 계정")
    return {"session_token": make_session_token(email), "email": email}


@app.post("/api/chat/send", dependencies=[Depends(rate_limit)])
def chat_send(body: SendIn, email: str = Depends(require_session)):
    with store.lock:
        _ensure_state(store.state)
        reply_to, reply_quote = resolve_reply(body.reply_to)
        attached = resolve_attachments(body.attachments)
        message = body.message.strip() or "(첨부 파일)"
        # 대표님 개입: 진행 중 회의에 끼어들기
        meeting = None
        split_from = None  # 1:1에서 갈라져 나와 새로 시작하는 회의면 그 1:1의 정보
        if body.meeting_id:
            meeting = store.state["meetings"].get(body.meeting_id)
            if meeting is None:
                raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
            # 중간 합류: 개입 시 선택된 참가자 토글과 @지목된 비서를
            # 진행 중 회의 참가자로 추가한다 (기존 참가자는 유지).
            # participants를 명시하지 않은 개입은 기본값으로 기존 회의를
            # 오염시키지 않도록 @지목만 합류시킨다.
            selected = (list(body.participants)
                        if "participants" in body.model_fields_set else [])
            wanted = list(dict.fromkeys(
                selected + find_mentions(body.message)))
            added_participants = [a for a in wanted
                                  if a not in meeting["participants"]]
            if meeting.get("target") and (
                    added_participants
                    or body.target not in (None, meeting["target"])):
                # 1:1 대화에는 다른 자리를 더하지 않는다. 더하면 그 1:1의 글이 새로 온
                # 자리에 넘어간다. 다른 자리가 낀 요청은 고른 자리와 @지목한 자리로
                # 새 회의를 시작하고, 안건은 그 1:1의 안건을 잇는다.
                split_from = {"meeting_id": meeting["meeting_id"],
                              "agenda_id": meeting.get("agenda_id"),
                              "participants": wanted}
                meeting = None
        if meeting is not None:
            meeting["participants"] = (list(meeting["participants"])
                                       + added_participants)
            mentioned = [a for a in find_mentions(body.message)
                         if a in meeting["participants"]]
            store.state["items"].append(
                new_item(
                    message=message, source="web", status="done", acked=True,
                    mode=meeting.get("mode", "free"), mentioned=mentioned,
                    meeting_id=meeting["meeting_id"], topic=meeting["topic"],
                    meeting_turns=meeting["meeting_turns"],
                    participants=meeting["participants"],
                    target=meeting.get("target"),
                    reply_to=reply_to, reply_quote=reply_quote,
                    agenda_id=meeting.get("agenda_id"),
                    attachments=attached,
                )
            )
            meeting["ended"] = False
            set_agenda_status(find_agenda(meeting.get("agenda_id")), "active",
                              meeting["meeting_id"])
            meeting["last_speaker"] = None  # 대표님 개입 후 연속 발언 제한 해제
            meeting["passes"] = []
            meeting["mentioned"] = mentioned
            meeting["last_activity"] = time.time()
            if meeting.get("mode") == "free":
                queue_free(meeting, free_prompt(
                    meeting, f"대표님: {message}" + quote_context(reply_quote)
                    + attachment_context(attached)),
                    mentioned)
            elif mentioned:
                # 순서제 회의에서도 대표님 @지목은 차례와 관계없이 바로 호출한다
                queue_mentioned(meeting, mentioned, (
                    f"대표님이 회의 중 직접 지목했습니다: {message}"
                    + quote_context(reply_quote)
                    + attachment_context(attached)
                    + "\n차례를 기다리지 말고 바로 답해 주세요. "
                    "합의에 도달하면 consensus=true를 보내세요."
                ))
            store.save()
            return {"meeting_id": meeting["meeting_id"], "interjected": True,
                    "mentioned": mentioned, "reply_to": reply_to,
                    "participants": list(meeting["participants"]),
                    "added_participants": added_participants,
                    "agenda_id": meeting.get("agenda_id")}

        agenda = None
        if body.agenda_id:
            agenda = find_agenda(body.agenda_id)
            if agenda is None:
                raise HTTPException(status_code=404, detail="안건을 찾을 수 없음")
        elif split_from:
            agenda = find_agenda(split_from["agenda_id"])  # 숨긴 안건이면 안건 없이
        participants = list(dict.fromkeys(body.participants))
        if split_from:
            participants = split_from["participants"]
        if body.target:
            participants = [body.target]
        # 1:1에서 갈라져 나온 새 회의면 응답에 그 1:1의 id를 알린다.
        split_note = {"split_from": split_from["meeting_id"]} if split_from else {}
        invitees = []
        if agenda and not body.target:
            invitees = [a for a in agenda.get("invitees", [])
                        if a in AGENTS]
            participants = list(dict.fromkeys(participants + invitees))
        turns = body.meeting_turns or DEFAULT_TURNS[body.mode]
        meeting_id = uuid.uuid4().hex
        mentioned = [a for a in find_mentions(body.message) if a in participants]
        # 초대 비서는 @지목받은 것으로 전달돼 바로 합류한다
        mentioned = list(dict.fromkeys(mentioned + invitees))
        meeting = {
            "meeting_id": meeting_id,
            "topic": message,
            "participants": participants,
            "mode": body.mode,
            "meeting_turns": turns,
            "target": body.target,
            "ended": False,
            "consensus": False,
            "speech_count": 0,
            "last_speaker": None,
            "passes": [],
            "claim_queue": [],
            "mentioned": mentioned,
            "last_activity": time.time(),
            "conclusion_id": None,
            "agenda_id": agenda["id"] if agenda else None,
            "agenda_title": agenda["title"] if agenda else None,
            "seq": store.state["next_seq"],
        }
        set_agenda_status(agenda, "active", meeting_id)
        store.state["meetings"][meeting_id] = meeting
        store.state["items"].append(
            new_item(
                message=message, source="web", status="done", acked=True,
                mode=body.mode, mentioned=mentioned,
                meeting_id=meeting_id, topic=message,
                meeting_turns=turns, participants=participants,
                target=body.target,
                reply_to=reply_to, reply_quote=reply_quote,
                agenda_id=agenda["id"] if agenda else None,
                attachments=attached,
            )
        )
        if body.mode == "free":
            agenda_line = f"\n[안건] {agenda['title']}" if agenda else ""
            if invitees:
                agenda_line += "\n[초대] " + " ".join(
                    f"@{NAMES[a]}" for a in invitees) + " 님, 이 안건 회의에 초대됐습니다. 바로 합류해 주세요."
            created = queue_free(
                meeting,
                free_prompt(meeting, f"대표님 지시: {message}"
                            + agenda_line + quote_context(reply_quote)
                            + attachment_context(attached)),
                mentioned,
            )
            store.save()
            return {"meeting_id": meeting_id, "mode": "free",
                    "delivered_to": [i["source"] for i in created],
                    "mentioned": mentioned, "reply_to": reply_to,
                    "agenda_id": agenda["id"] if agenda else None, **split_note}
        if turns > 1:
            prompt = (
                f"[자동 회의 1/{turns}] 주제: {message}\n"
                f"참가자: {', '.join(participants)}. 첫 의견을 내주세요. "
                "합의에 도달했다고 판단하면 reply와 함께 consensus=true를 보내세요."
            )
        else:
            prompt = message
        if agenda:
            prompt += f"\n[안건] {agenda['title']}"
        if invitees:
            prompt += "\n[초대] " + " ".join(
                f"@{NAMES[a]}" for a in invitees) + " 님, 이 안건 회의에 초대됐습니다."
        prompt += quote_context(reply_quote)
        prompt += attachment_context(attached)
        first = queue_turn(meeting, 1, prompt)
        store.save()
    return {"meeting_id": meeting_id, "mode": "round",
            "first_turn_id": first["id"], "assignee": first["source"],
            "reply_to": reply_to,
            "agenda_id": agenda["id"] if agenda else None, **split_note}


@app.get("/api/chat/whoami", dependencies=[Depends(rate_limit)])
def chat_whoami(caller: str = Depends(require_api_key)):
    """키가 맞는지, 누구 키인지 확인한다. 자리가 다녀간 기록은 남기지 않는다."""
    return {"ok": True, "shared": caller == ALL_SEATS,
            "seat": viewer_of(caller)}


@app.get("/api/chat/seats",
         dependencies=[Depends(rate_limit), Depends(require_shared_key)])
def chat_seats():
    """자리별 상태 (공용 키 전용): 기다리는 글 수, 마지막으로 다녀간 때, 자리 키 사용 여부."""
    return {
        "server_started_at": SERVER_STARTED_AT,
        "seats": {
            seat: {
                "name": NAMES[seat],
                "pending": len(pending_items(seat)),
                "seen": dict(_seat_seen.get(seat, {})),
                "seat_key_enabled": not seat_keys_disabled(seat),
            }
            for seat in AGENTS
        },
    }


@app.get("/api/chat/signal", dependencies=[Depends(rate_limit)])
def chat_signal(source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori"],
                caller: str = Depends(require_api_key)):
    check_seat(caller, source)
    mark_seat(source, via_of(caller))
    count = sum(
        1
        for i in store.state["items"]
        if i["source"] == source and i["status"] == "pending"
    )
    return {"has_pending": count > 0, "count": count}


CONTEXT_LIMIT = 20


def recent_context(limit: int = CONTEXT_LIMIT, agenda_id=None,
                   viewer: Optional[str] = None) -> list[dict]:
    """최근 대화 맥락. 비서가 직전 발언들을 보고 답할 수 있게 pending에 동봉.

    대표님 지시와 비서 발언(요약 카드 포함)만 담고, 패스·답변 대기는 제외한다.
    viewer가 있으면(자리 키·자리 페이지) 그 자리가 볼 수 있는 글만 담는다.
    글마다 meeting_id를 함께 싣는다(회의 밖의 글은 None). 한 자리의 여러 대화가 한 목록에
    섞여 오므로, 받는 쪽이 지금 답할 대화의 글만 골라 쓸 수 있게 한다.
    """
    messages = []
    for i in visible_items():
        if agenda_id is not None and i.get("agenda_id") != agenda_id:
            continue
        if viewer is not None and not visible_to(i, viewer):
            continue
        if i["source"] == "web":
            messages.append({
                "id": i["id"], "reply_to": i.get("reply_to"),
                "source": "web", "name": NAMES["web"],
                "at": i["created_at"], "text": i["message"],
                "attachments": i.get("attachments", []),
                "meeting_id": i.get("meeting_id"),
            })
        elif i.get("kind") == "conclusion" and i.get("conclusion"):
            c = i["conclusion"]
            parts = []
            if c.get("decided"):
                parts.append("결정: " + "; ".join(c["decided"]))
            if c.get("held"):
                parts.append("보류: " + "; ".join(c["held"]))
            messages.append({
                "id": i["id"], "reply_to": i.get("reply_to"),
                "source": i["source"], "name": "결론 카드",
                "at": i["created_at"], "text": " / ".join(parts),
                "meeting_id": i.get("meeting_id"),
            })
        elif i.get("reply") or i.get("attachments"):
            messages.append({
                "id": i["id"], "reply_to": i.get("reply_to"),
                "source": i["source"],
                "name": "요약" if i.get("kind") == "summary"
                        else NAMES.get(i["source"], i["source"]),
                "at": i.get("replied_at"), "text": i.get("reply") or "",
                "attachments": i.get("attachments", []),
                "meeting_id": i.get("meeting_id"),
            })
    return messages[-limit:]


@app.get("/api/chat/pending", dependencies=[Depends(rate_limit)])
def chat_pending(source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori"],
                 scope: Literal["room", "seat"] = "room",
                 caller: str = Depends(require_api_key)):
    """답할 글과 최근 대화. 공용 키는 방 전체의 대화를 받는다(기본, scope=room).

    공용 키로 scope=seat을 붙이면 그 자리가 볼 수 있는 대화만 받는다. 한 자리를 대신
    돌리는 프로그램이 다른 자리의 대화를 모델에 넘기지 않으려 할 때 쓴다.
    자리 키는 scope와 상관없이 언제나 자기 자리가 볼 수 있는 대화만 받는다.
    """
    check_seat(caller, source)
    mark_seat(source, via_of(caller))
    # 지목받은 항목 우선
    items = pending_items(source)
    viewer = viewer_of(caller) or (source if scope == "seat" else None)
    return {"items": items, "context": recent_context(
        agenda_id=items[0].get("agenda_id") if items else None,
        viewer=viewer)}


@app.post("/api/chat/claim", dependencies=[Depends(rate_limit)])
def chat_claim(body: ClaimIn, caller: str = Depends(require_api_key)):
    """발언권 신청(손들기). 먼저 신청한 순서대로 큐 형성.

    자리 키는 말할 수 있을 때만 손을 든다: 직전 발언자이거나 그 회의에 답할 글이
    없으면 거절한다. 말하지 못하는 자리가 큐 맨 앞에 서면 다른 자리가 모두 막힌다.
    """
    check_seat(caller, body.source)
    mark_seat(body.source, via_of(caller))
    seat = viewer_of(caller)
    with store.lock:
        meeting = None
        if body.meeting_id:
            meeting = store.state["meetings"].get(body.meeting_id)
        elif body.item_id:
            item = next((i for i in store.state["items"] if i["id"] == body.item_id),
                        None)
            if item:
                meeting = store.state["meetings"].get(item["meeting_id"] or "")
        # 자리 키에는 끼지 않은 회의를 없는 회의와 똑같이 답한다.
        if meeting is None or (seat is not None
                               and seat not in meeting["participants"]):
            raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        if meeting.get("mode") != "free":
            raise HTTPException(status_code=422, detail="순서제 회의에서는 손들기가 없습니다")
        if meeting["ended"]:
            raise HTTPException(status_code=409, detail="이미 종료된 회의입니다")
        if body.source not in meeting["participants"]:
            raise HTTPException(status_code=403, detail="참가 비서가 아닙니다")
        if seat is not None:
            if (len(meeting["participants"]) > 1
                    and meeting.get("last_speaker") == seat):
                raise HTTPException(
                    status_code=409,
                    detail="직전 발언자는 손을 들 수 없습니다. 다른 비서 발언이나 "
                           "대표님 개입 뒤에 손을 드세요")
            if not has_pending(meeting["meeting_id"], seat):
                raise HTTPException(
                    status_code=409,
                    detail="이 회의에 답할 글이 없어 손을 들 수 없습니다")
        join_claim_queue(meeting, body.source)
        queue = meeting["claim_queue"]
        meeting["last_activity"] = time.time()
        store.save()
        return {"ok": True, "claim_queue": list(queue),
                "position": queue.index(body.source) + 1}


def _free_reply(body: ReplyIn, item: dict, meeting: dict) -> dict:
    source = item["source"]
    drop_stale_claim(meeting)
    queue = meeting["claim_queue"]
    mentioned = meeting.get("mentioned", [])

    if body.pass_:
        item["status"] = "done"
        item["passed"] = True
        item["replied_at"] = now_iso()
        touch_display(item)
        leave_claim_queue(meeting, source)
        if source in mentioned:
            mentioned.remove(source)
        passes = meeting.setdefault("passes", [])
        if source not in passes:
            passes.append(source)
        # 마지막 발언자를 제외한 전원이 패스하면 토론 종료
        others = [p for p in meeting["participants"]
                  if p != meeting.get("last_speaker")]
        if others and all(p in passes for p in others) and not queue:
            end_meeting(meeting)
        meeting["last_activity"] = time.time()
        return {"ok": True, "passed": True, "duplicate": False,
                "claim_queue": list(queue),
                "meeting_ended": meeting["ended"]}

    # 연속 발언 차단: 직전 발언자는 다른 발언/대표님 개입 전 재발언 불가
    if (len(meeting["participants"]) > 1
            and meeting.get("last_speaker") == source):
        raise HTTPException(
            status_code=409,
            detail="연속 발언은 허용되지 않습니다. 다른 비서 발언이나 대표님 개입 후 발언하세요",
        )
    # 발언권: 지목 우선 > 손들기 큐 맨 앞 > 큐 비고 대기 시간 경과 시 자유 발언
    # 1:1(참가자 1명)은 손들기 없이 바로 발언
    if len(meeting["participants"]) == 1 or source in mentioned:
        pass  # 지목받으면 큐보다 우선
    elif queue:
        if queue[0] != source:
            raise HTTPException(
                status_code=409,
                detail=f"발언권 대기 중입니다. 현재 차례: {queue[0]}",
            )
    else:
        waited = time.time() - meeting.get("last_activity", 0)
        if waited < claim_wait_seconds():
            raise HTTPException(
                status_code=409,
                detail="먼저 손들기(claim)를 하거나 대기 시간이 지난 뒤 발언하세요",
            )

    item["status"] = "done"
    item["reply"] = body.reply
    item["replied_at"] = now_iso()
    touch_display(item)
    leave_claim_queue(meeting, source)
    meeting["speech_count"] = meeting.get("speech_count", 0) + 1
    meeting["last_speaker"] = source
    meeting["passes"] = []
    meeting["last_activity"] = time.time()
    # 발언 속 지목은 다음 발언 우선권으로
    new_mentioned = [a for a in find_mentions(body.reply)
                     if a in meeting["participants"] and a != source]
    meeting["mentioned"] = new_mentioned

    if body.consensus:
        end_meeting(meeting, consensus=True)
    elif meeting["speech_count"] >= meeting["meeting_turns"]:
        end_meeting(meeting)
    else:
        # 후속 발언 기회: 발언자 제외 전원에게 전달
        context = (f"직전 발언({source}):\n{quoted(body.reply)}"
                   + attachment_context(item.get("attachments", [])))
        targets = [p for p in meeting["participants"] if p != source] \
            or meeting["participants"]
        saved = meeting["participants"]
        meeting["participants"] = targets
        queue_free(meeting, free_prompt(meeting, context), new_mentioned)
        meeting["participants"] = saved
    return {"ok": True, "passed": False, "duplicate": False,
            "speech_count": meeting["speech_count"],
            "claim_queue": list(queue), "mentioned": new_mentioned,
            "meeting_ended": meeting["ended"]}


@app.post("/api/chat/reply", dependencies=[Depends(rate_limit)])
def chat_reply(body: ReplyIn, caller: str = Depends(require_api_key)):
    return reply_core(body, caller)


def reply_core(body: ReplyIn, caller: str, via: Optional[str] = None,
               locked: bool = False) -> dict:
    """reply 본체. API 경로와 자리 페이지가 함께 쓴다.

    caller는 ALL_SEATS(공용 키) 또는 자리 이름. 자리 이름이면 그 자리 앞으로 온
    항목에만 답할 수 있다. via는 자리가 다녀간 기록에 남길 경로(자리 페이지는 page).
    locked=True는 store.lock을 이미 잡은 호출자가 쓴다 (lock은 다시 잡을 수 없다).
    """
    viewer = viewer_of(caller)
    with (contextlib.nullcontext() if locked else store.lock):
        item = next((i for i in store.state["items"] if i["id"] == body.id), None)
        # 자리 키에는 다른 자리의 항목을 없는 항목과 똑같이 답한다.
        if item is None or (viewer is not None and item["source"] != viewer):
            raise HTTPException(status_code=404, detail="항목을 찾을 수 없음")
        if viewer is not None and body.attachments:
            # 자리 키는 파일을 올릴 수 없다. 남의 첨부 id로 내려받기 주소를 얻지 못하게 한다.
            raise HTTPException(status_code=403,
                                detail="자리 키로는 첨부를 붙일 수 없습니다")
        mark_seat(item["source"], via or via_of(caller))
        if item["status"] == "done":
            return {"ok": True, "duplicate": True, "next_turn_id": None}
        if viewer is not None and body.pass_ and not in_free_discussion(item):
            # 공용 키에는 예전처럼 빈 답으로 기록한다. 자리 키에는 답을 적게 한다.
            raise HTTPException(status_code=422,
                                detail="이 글에는 패스가 없습니다. 답을 적어 주세요.")

        before = (item.get("reply_to"), item.get("reply_quote"),
                  item.get("attachments", []))
        try:
            if body.reply_to:
                item["reply_to"], item["reply_quote"] = resolve_reply(
                    body.reply_to, viewer)
            if body.attachments:
                item["attachments"] = resolve_attachments(body.attachments)
            meeting = store.state["meetings"].get(item["meeting_id"] or "")
            if meeting and meeting.get("mode") == "free" and not meeting["ended"]:
                result = _free_reply(body, item, meeting)
                store.save()
                return result
        except HTTPException:
            # 거절된 답은 기다리는 항목에 인용이나 첨부를 남기지 않는다.
            item["reply_to"], item["reply_quote"], item["attachments"] = before
            raise

        item["status"] = "done"
        item["reply"] = body.reply
        item["replied_at"] = now_iso()
        touch_display(item)

        next_item = None
        if meeting and not meeting["ended"]:
            turn_index = item["turn_index"] or 1
            if body.consensus:
                meeting["ended"] = True
                meeting["consensus"] = True
                set_agenda_status(find_agenda(meeting.get("agenda_id")), "done",
                                  meeting["meeting_id"])
            elif turn_index >= meeting["meeting_turns"]:
                meeting["ended"] = True
                set_agenda_status(find_agenda(meeting.get("agenda_id")), "done",
                                  meeting["meeting_id"])
            else:
                has_pending = any(
                    i["meeting_id"] == meeting["meeting_id"] and i["status"] == "pending"
                    for i in store.state["items"]
                )
                if not has_pending:
                    next_index = turn_index + 1
                    prompt = (
                        f"[자동 회의 {next_index}/{meeting['meeting_turns']}] "
                        f"주제: {meeting['topic']}\n"
                        f"직전 의견({item['source']}):\n{quoted(body.reply)}\n"
                        "흐름을 이어서 보완·반박·결론을 내주세요. "
                        "직전 의견에 무엇을 보태는지와 결론 후보 한 줄을 함께 제시하세요. "
                        "합의에 도달하면 consensus=true를 보내세요."
                    )
                    next_item = queue_turn(meeting, next_index, prompt)
        store.save()
    return {
        "ok": True,
        "duplicate": False,
        "next_turn_id": next_item["id"] if next_item else None,
        "next_assignee": next_item["source"] if next_item else None,
        "meeting_ended": bool(meeting and meeting["ended"]),
    }


@app.post("/api/chat/extend", dependencies=[Depends(rate_limit)])
def chat_extend(body: ExtendIn, email: str = Depends(require_session)):
    with store.lock:
        meeting = store.state["meetings"].get(body.meeting_id)
        if meeting is None:
            raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        new_total = meeting["meeting_turns"] + body.add_turns
        if new_total > MAX_TURNS:
            raise HTTPException(
                status_code=422, detail=f"회의 턴은 최대 {MAX_TURNS}턴까지입니다"
            )
        meeting["meeting_turns"] = new_total
        for i in store.state["items"]:
            if i["meeting_id"] == body.meeting_id:
                i["meeting_turns"] = new_total

        revived = None
        if meeting["ended"] and not meeting["consensus"]:
            meeting["ended"] = False
            set_agenda_status(find_agenda(meeting.get("agenda_id")), "active",
                              meeting["meeting_id"])
            meeting["passes"] = []
            meeting["last_activity"] = time.time()
            if meeting.get("mode") == "free":
                if meeting.get("speech_count", 0) < new_total:
                    created = queue_free(
                        meeting,
                        free_prompt(meeting, "대표님이 토론을 연장했습니다. 결론을 향해 이어가 주세요."),
                        meeting.get("mentioned", []),
                    )
                    revived = created[0] if created else None
                else:
                    meeting["ended"] = True
            else:
                done_turns = [
                    i
                    for i in store.state["items"]
                    if i["meeting_id"] == body.meeting_id and i["turn_index"]
                ]
                last = max(done_turns, key=lambda i: i["turn_index"], default=None)
                if last and last["turn_index"] < new_total:
                    next_index = last["turn_index"] + 1
                    prompt = (
                        f"[자동 회의 {next_index}/{new_total}] 주제: {meeting['topic']}\n"
                        f"직전 의견({last['source']}):\n{quoted(last['reply'])}\n"
                        "대표님이 회의를 연장했습니다. 결론을 향해 이어가 주세요."
                    )
                    revived = queue_turn(meeting, next_index, prompt)
                else:
                    meeting["ended"] = True
        store.save()
    return {
        "ok": True,
        "meeting_turns": new_total,
        "revived_turn_id": revived["id"] if revived else None,
    }


@app.post("/api/chat/end", dependencies=[Depends(rate_limit)])
def chat_end(body: EndIn, email: str = Depends(require_session)):
    """대표님 종료 버튼."""
    with store.lock:
        meeting = store.state["meetings"].get(body.meeting_id)
        if meeting is None:
            raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        end_meeting(meeting)
        store.save()
    return {"ok": True, "meeting_ended": True}


def feed_payload(agent: bool = False) -> dict:
    _ensure_state(store.state)
    # 안건 대화는 화면 비우기와 무관하게 보존·복원된다(안건별 분리 표시).
    # 일반 대화(agenda_id 없음)만 비우기 기준선을 따른다.
    shown_items = store.state["items"] if agent else [
        i for i in store.state["items"]
        if is_visible(i) or i.get("agenda_id")]
    meetings = store.state["meetings"]
    active = [
        {
            "meeting_id": m["meeting_id"],
            "topic": m["topic"],
            "participants": m["participants"],
            "mode": m.get("mode", "free"),
            "meeting_turns": m["meeting_turns"],
            "speech_count": m.get("speech_count", 0),
            "claim_queue": m.get("claim_queue", []),
            "mentioned": m.get("mentioned", []),
            "waiting_for_claim": (
                m.get("mode") == "free" and not m.get("claim_queue")
                and not m.get("mentioned")
            ),
            "ended": m["ended"],
            "consensus": m["consensus"],
            "agenda_id": m.get("agenda_id"),
            "agenda_title": m.get("agenda_title"),
        }
        for m in meetings.values()
        if not m["ended"]
    ]
    for entry in active:
        m = meetings[entry["meeting_id"]]
        entry["conclusion_missing"] = not m.get("conclusion_id")
    conclusions = [i for i in shown_items
                   if i.get("kind") == "conclusion" and i.get("conclusion")]
    latest_conclusion = None
    if conclusions:
        last = conclusions[-1]
        latest_conclusion = {
            "id": last["id"],
            "meeting_id": last["meeting_id"],
            "source": last["source"],
            "created_at": last["created_at"],
            **last["conclusion"],
        }
    ended = [
        {
            "meeting_id": m["meeting_id"],
            "topic": m["topic"],
            "participants": m["participants"],
            "mode": m.get("mode", "free"),
            "consensus": m["consensus"],
            "conclusion_missing": not m.get("conclusion_id"),
            "agenda_id": m.get("agenda_id"),
            "agenda_title": m.get("agenda_title"),
        }
        for m in meetings.values() if m["ended"] and (
            agent or m.get("seq", 0) >= store.state.get("cleared_before_seq", 0))
    ]
    return {"items": shown_items, "active_meetings": active,
            "latest_conclusion": latest_conclusion,
            "ended_meetings": ended[-5:],
            "agendas": visible_agendas(),
            "cleared_at": store.state.get("cleared_at"),
            "cleared_before_seq": store.state.get("cleared_before_seq", 0),
            "hidden_count": len(store.state["items"]) - len(visible_items()),
            "total_items": len(store.state["items"])}


@app.get("/api/chat/feed", dependencies=[Depends(rate_limit)])
def chat_feed(email: str = Depends(require_session)):
    return feed_payload()


@app.get("/api/chat/agent-feed",
         dependencies=[Depends(rate_limit), Depends(require_shared_key)])
def chat_agent_feed():
    """에이전트용 피드. 화면에서 숨긴 원본까지 포함한다(아카이브용).

    방 전체가 담기므로 공용 키로만 읽는다. 자리 키는 403.
    """
    return feed_payload(agent=True)


AGENT_MESSAGE_LIMIT_PER_MIN = 5
_agent_message_rate: dict[str, deque] = defaultdict(deque)


def check_agent_message_rate(source: str, what: str = "주도 발언") -> None:
    """같은 비서의 주도 발언 스팸 방지: 분당 5회."""
    now = time.time()
    with _rate_lock:
        bucket = _agent_message_rate[source]
        while bucket and bucket[0] <= now - 60:
            bucket.popleft()
        if len(bucket) >= AGENT_MESSAGE_LIMIT_PER_MIN:
            retry_after = max(1, int(bucket[0] + 60 - now))
            raise HTTPException(
                status_code=429,
                detail=f"{what}은 분당 5회까지입니다",
                headers={"Retry-After": str(retry_after)},
            )
        bucket.append(now)


# 자리 키·자리 페이지가 먼저 올리는 글(주도 발언, 결론 카드)은 자리마다 시간당 상한도 둔다.
# 답할 글 없이 올리는 글은 받는 쪽에서 속도를 정할 수 없으므로, 한 자리가 방의 기록을
# 밀어내거나 저장 공간을 채우는 속도를 늦춘다. 공용 키에는 걸지 않는다.
SEAT_POST_LIMIT_PER_HOUR = 30
_seat_post_rate: dict[str, deque] = defaultdict(deque)


def check_seat_post_rate(seat: str) -> None:
    now = time.time()
    with _rate_lock:
        bucket = _seat_post_rate[seat]
        while bucket and bucket[0] <= now - 3600:
            bucket.popleft()
        if len(bucket) >= SEAT_POST_LIMIT_PER_HOUR:
            retry_after = max(1, int(bucket[0] + 3600 - now))
            raise HTTPException(
                status_code=429,
                detail=("자리 키로 먼저 올리는 글은 시간당 "
                        f"{SEAT_POST_LIMIT_PER_HOUR}개까지입니다"),
                headers={"Retry-After": str(retry_after)},
            )
        bucket.append(now)


def seat_call_targets() -> set[str]:
    """회의 밖에서 자리 키·자리 페이지가 @로 부를 수 있는 자리 (SEAT_CALL_TARGETS).

    기본은 claude 하나다. `*`면 모든 자리, 빈 값이면 아무도 부르지 못한다.
    회의 안에서는 이 설정과 상관없이 같은 회의의 참가자를 부를 수 있다.
    """
    names = {s.strip().lower()
             for s in env("SEAT_CALL_TARGETS", "claude").split(",")}
    return set(AGENTS) if "*" in names else names & set(AGENTS)


@app.post("/api/chat/agent-message", dependencies=[Depends(rate_limit)])
def chat_agent_message(body: AgentMessageIn,
                       caller: str = Depends(require_api_key)):
    """비서 주도 발언. pending이 없어도 먼저 말을 걸 수 있다.

    대표님이 방에서 "대화에 참여해"라고 초대하셨을 때 참여 인사를 남기는 용도.
    진행 중 회의가 있고 발언자가 참가자면 회의 발언으로 연결해 발언 수를
    올리고, 없으면 단독 발언으로 기록한다. 피드에는 기존 reply 말풍선과
    같은 형태로 표시된다.
    """
    check_seat(caller, body.source)
    return agent_message_core(body, caller)


def agent_message_core(body: AgentMessageIn, caller: str,
                       via: Optional[str] = None) -> dict:
    """agent-message 본체. API 경로와 자리 페이지가 함께 쓴다.

    자리 키·자리 페이지(caller가 자리 이름)에는 세 가지를 더 본다: 첨부를 붙일 수
    없고, 시간당 상한이 있고, 회의 밖에서는 SEAT_CALL_TARGETS의 자리만 부를 수 있다.
    """
    seat = viewer_of(caller)
    if not body.message.strip() and not body.attachments:
        raise HTTPException(status_code=422, detail="message가 비어 있습니다")
    if seat is not None and body.attachments:
        # 자리 키는 파일을 올릴 수 없다. 남의 첨부 id로 내려받기 주소를 얻지 못하게 한다.
        raise HTTPException(status_code=403,
                            detail="자리 키로는 첨부를 붙일 수 없습니다")
    check_agent_message_rate(body.source)
    mark_seat(body.source, via or via_of(caller))
    with store.lock:
        reply_to, reply_quote = resolve_reply(body.reply_to, seat)
        attached = resolve_attachments(body.attachments)
        active = [
            m for m in store.state["meetings"].values()
            if not m["ended"] and body.source in m["participants"]
        ]
        meeting = max(active, key=lambda m: m.get("last_activity", 0),
                      default=None)
        mentioned = [a for a in find_mentions(body.message) if a != body.source]
        if meeting:
            mentioned = [a for a in mentioned if a in meeting["participants"]]
        elif seat is not None:
            allowed = seat_call_targets()
            refused = [a for a in mentioned if a not in allowed]
            if refused:
                can_call = ", ".join(f"@{NAMES[a]}" for a in AGENTS
                                     if a in allowed and a != seat)
                raise HTTPException(status_code=403, detail=(
                    f"회의 밖에서는 {can_call}만 부를 수 있습니다" if can_call
                    else "회의 밖에서는 다른 자리를 부를 수 없습니다")
                    + " (" + ", ".join(f"@{NAMES[a]}" for a in refused)
                    + " 지목은 빼고 올려 주세요. 다른 비서와는 대표님이 연 회의에서 "
                    "이야기합니다)")
        if seat is not None:
            # 시간당 상한은 거절되지 않고 실제로 올라가는 글만 센다.
            check_seat_post_rate(seat)
        item = new_item(
            message="", source=body.source, status="done",
            reply=body.message, replied_at=now_iso(), mentioned=mentioned,
            mode=meeting.get("mode", "free") if meeting else "free",
            meeting_id=meeting["meeting_id"] if meeting else None,
            topic=meeting["topic"] if meeting else None,
            meeting_turns=meeting["meeting_turns"] if meeting else None,
            participants=meeting["participants"] if meeting else [body.source],
            target=meeting.get("target") if meeting else None,
            reply_to=reply_to, reply_quote=reply_quote,
            agenda_id=meeting.get("agenda_id") if meeting else None,
            attachments=attached,
        )
        store.state["items"].append(item)
        meeting_ended = False
        speech_count = None
        if meeting:
            meeting["speech_count"] = meeting.get("speech_count", 0) + 1
            speech_count = meeting["speech_count"]
            meeting["last_speaker"] = body.source
            # 말한 자리는 손을 내린다. 직전 발언자가 큐 맨 앞에 남으면 다른 자리가 막힌다.
            leave_claim_queue(meeting, body.source)
            meeting["passes"] = []
            meeting["mentioned"] = mentioned
            meeting["last_activity"] = time.time()
            if (meeting.get("mode") == "free"
                    and speech_count >= meeting["meeting_turns"]):
                end_meeting(meeting)
                meeting_ended = True
        called = []
        if mentioned and not meeting_ended:
            # 비서 발언 속 @지목도 바로 호출로 이어지게 한다
            called = queue_mentioned(meeting, mentioned, (
                f"{NAMES[body.source]} 님이 지목했습니다:\n{quoted(body.message)}"
                + attachment_context(attached)
                + "\n바로 답해 주세요."
            ), called_by=body.source)
        store.save()
    return {"ok": True, "id": item["id"], "reply_to": reply_to,
            "meeting_id": meeting["meeting_id"] if meeting else None,
            "speech_count": speech_count, "meeting_ended": meeting_ended,
            # 이 글로 새로 호출된 자리. 지목했는데 비어 있으면 그 자리에 이미 기다리는
            # 글이 있어 새 호출을 만들지 않은 것이다.
            "mentioned": mentioned, "called": [i["source"] for i in called]}


@app.post("/api/chat/conclusion", dependencies=[Depends(rate_limit)])
def chat_conclusion(body: ConclusionIn, caller: str = Depends(require_api_key)):
    """회의 결론 카드 기록. 피드 상단에 최신 카드 1장이 고정 표시된다.

    자리 키로 쓰면 카드의 작성자는 그 자리로 고정되고, 그 자리가 참가한 회의에만
    카드를 붙일 수 있다 (meeting_id 필수). 크기 상한과 올리는 횟수 상한도 자리 키에만 건다.
    """
    seat = viewer_of(caller)
    if seat is not None:
        if body.source not in (None, seat):
            raise HTTPException(status_code=403,
                                detail="이 키는 다른 자리 이름으로 쓸 수 없습니다")
        if not body.meeting_id:
            raise HTTPException(
                status_code=422,
                detail="자리 키로 쓰는 결론 카드에는 meeting_id가 필요합니다")
        check_seat_conclusion(body)
    source = seat or body.source or "muse"
    decided = [d.strip() for d in body.decided if d.strip()]
    held = [h.strip() for h in body.held if h.strip()]
    owners = {k.strip(): v.strip() for k, v in body.owners.items()
              if k.strip() and v.strip()}
    if not decided and not held:
        raise HTTPException(status_code=422,
                            detail="결정된 것 또는 보류된 것이 필요합니다")
    if seat is not None:
        check_agent_message_rate(seat, "결론 카드와 주도 발언")
    mark_seat(source, via_of(caller))
    with store.lock:
        meeting = None
        if body.meeting_id:
            meeting = store.state["meetings"].get(body.meeting_id)
            # 자리 키에는 끼지 않은 회의를 없는 회의와 똑같이 답한다.
            if meeting is None or (seat is not None
                                   and seat not in meeting["participants"]):
                raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        if seat is not None:
            # 시간당 상한은 거절되지 않고 실제로 올라가는 카드만 센다.
            check_seat_post_rate(seat)
        conclusion = {
            "decided": decided,
            "held": held,
            "owners": owners,
            "approval_needed": body.approval_needed,
        }
        item = new_item(
            message="", source=source, kind="conclusion",
            status="done", acked=True, conclusion=conclusion,
            meeting_id=meeting["meeting_id"] if meeting else None,
            topic=meeting["topic"] if meeting else None,
            participants=meeting["participants"] if meeting else [],
            agenda_id=meeting.get("agenda_id") if meeting else None,
        )
        store.state["items"].append(item)
        if meeting:
            meeting["conclusion_id"] = item["id"]
        store.save()
    return {"ok": True, "id": item["id"],
            "latest_conclusion": {"id": item["id"],
                                  "meeting_id": item["meeting_id"],
                                  "source": item["source"],
                                  "created_at": item["created_at"],
                                  **conclusion}}


@app.post("/api/chat/ack", dependencies=[Depends(rate_limit)])
def chat_ack(body: AckIn, email: str = Depends(require_session)):
    ids = set(body.ids)
    with store.lock:
        for i in store.state["items"]:
            if i["id"] in ids:
                i["acked"] = True
        store.save()
    return {"ok": True}


# ---------------------------------------------------------------- 첨부 파일

@app.post("/api/chat/upload", dependencies=[Depends(rate_limit)])
async def chat_upload(request: Request, file: UploadFile = File(...),
                      who: str = Depends(require_session_or_api_key)):
    """파일 업로드. 원본은 Neon attachments 테이블에 영구 저장한다."""
    content_type = (file.content_type or "application/octet-stream").lower()
    kind = attachment_kind(content_type)
    limit = ATTACHMENT_LIMITS[kind]
    label = {"image": "사진", "video": "영상", "file": "파일"}[kind]
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(
            status_code=413,
            detail=f"{label}은 {limit // MB}MB까지 올릴 수 있습니다")
    if not data:
        raise HTTPException(status_code=422, detail="빈 파일입니다")
    if attachments_store.total_size() + len(data) > ATTACHMENT_TOTAL_LIMIT:
        raise HTTPException(
            status_code=413,
            detail="첨부 저장 공간이 가득 찼습니다. 오래된 첨부를 정리해 주세요")
    filename = clean_text(Path(file.filename or "첨부파일").name)[:200] or "첨부파일"
    row = {
        "id": uuid.uuid4().hex,
        "filename": filename,
        "content_type": clean_text(content_type),
        "size": len(data),
        "uploaded_by": who,
        "created_at": now_iso(),
    }
    attachments_store.put(row, data)
    meta = attachment_meta(row)
    meta["absolute_url"] = str(request.base_url).rstrip("/") + meta["url"]
    return {"ok": True, "attachment": meta}


@app.get("/api/chat/attachment/{attachment_id}",
         dependencies=[Depends(rate_limit)])
def chat_attachment(attachment_id: str, t: str = "",
                    authorization: str = Header(default=""),
                    x_api_key: str = Header(default="")):
    """첨부 서빙. 세션·API 키·첨부 서명 토큰 중 하나가 있어야 한다."""
    authorized = bool(t) and _same(t, attachment_token(attachment_id))
    if not authorized:
        # 토큰이 없거나 틀리면 세션/API 키 인증으로 폴백 (실패 시 401)
        require_session_or_api_key(authorization, x_api_key)
    found = attachments_store.get(attachment_id)
    if found is None:
        raise HTTPException(status_code=404, detail="첨부 파일을 찾을 수 없음")
    meta, data = found
    # 브라우저에서 바로 열리는 형식은 스크립트를 담을 수 없는 것만 허용한다.
    # SVG·HTML 등은 내려받기로만 준다 (릴레이 주소에서 스크립트가 돌지 않게).
    disposition = ("inline" if meta["content_type"] in INLINE_CONTENT_TYPES
                   else "attachment")
    # 한글 파일명은 RFC 5987 인코딩으로
    from urllib.parse import quote
    filename_q = quote(meta["filename"])
    return Response(
        content=data,
        media_type=meta["content_type"],
        headers={
            "Content-Disposition":
                f"{disposition}; filename*=UTF-8''{filename_q}",
            "Cache-Control": "private, max-age=86400",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy":
                "default-src 'none'; style-src 'unsafe-inline'; sandbox",
        },
    )


@app.delete("/api/chat/attachment/{attachment_id}",
            dependencies=[Depends(rate_limit)])
def chat_attachment_delete(attachment_id: str,
                           who: str = Depends(require_session)):
    # 삭제는 주인 세션으로만 한다 (공용 키로는 지울 수 없다).
    if not attachments_store.delete(attachment_id):
        raise HTTPException(status_code=404, detail="첨부 파일을 찾을 수 없음")
    return {"ok": True}


# ---------------------------------------------------------------- 안건

@app.post("/api/chat/agenda", dependencies=[Depends(rate_limit)])
def chat_agenda_add(body: AgendaIn,
                    who: str = Depends(require_session_or_api_key)):
    title = body.title.strip()
    if not title:
        raise HTTPException(status_code=422, detail="안건 제목이 비어 있습니다")
    with store.lock:
        _ensure_state(store.state)
        agenda = {
            "id": uuid.uuid4().hex,
            "title": title,
            "status": "waiting",
            "meeting_id": None,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "created_by": who,
            "invitees": list(dict.fromkeys(body.invitees)),
            "hidden": False,
            "hidden_at": None,
        }
        store.state["agendas"].append(agenda)
        store.save()
    return {"ok": True, "agenda": agenda, "agendas": visible_agendas()}


@app.post("/api/chat/agenda/status", dependencies=[Depends(rate_limit)])
def chat_agenda_status(body: AgendaStatusIn,
                       who: str = Depends(require_session_or_api_key)):
    with store.lock:
        agenda = find_agenda(body.id)
        if agenda is None:
            raise HTTPException(status_code=404, detail="안건을 찾을 수 없음")
        set_agenda_status(agenda, body.status)
        store.save()
    return {"ok": True, "agenda": agenda, "agendas": visible_agendas()}


@app.post("/api/chat/agenda/delete", dependencies=[Depends(rate_limit)])
def chat_agenda_delete(body: AgendaDeleteIn,
                       who: str = Depends(require_session)):
    """안건을 목록에서만 지운다(soft delete).

    안건 레코드와 그 대화 메시지는 서버에 그대로 보존하고,
    hidden 플래그로 목록 표시에서만 숨긴다.
    되돌리는 경로가 없으므로 주인 세션으로만 한다 (공용 키로는 숨길 수 없다).
    """
    with store.lock:
        agenda = find_agenda(body.id)
        if agenda is None:
            raise HTTPException(status_code=404, detail="안건을 찾을 수 없음")
        agenda["hidden"] = True
        agenda["hidden_at"] = now_iso()
        agenda["hidden_by"] = who
        agenda["updated_at"] = now_iso()
        store.save()
    return {"ok": True, "hidden_id": agenda["id"],
            "agendas": visible_agendas()}


# ---------------------------------------------------------------- 비우기·요약

@app.post("/api/chat/clear", dependencies=[Depends(rate_limit)])
def chat_clear(email: str = Depends(require_session)):
    """화면 비우기: 원본은 서버 DB에 보존하고 표시만 숨긴다.

    비운 시점 이후 메시지만 피드에 표시되며, 새로고침해도 유지된다.
    원본 전체는 에이전트 피드(agent-feed)로 계속 읽을 수 있다.
    진행 중 회의와 안건은 그대로 이어진다.
    """
    with store.lock:
        _ensure_state(store.state)
        hidden = len(visible_items())
        store.state["cleared_before_seq"] = store.state["next_seq"]
        store.state["cleared_at"] = now_iso()
        store.save()
    return {"ok": True, "hidden_items": hidden,
            "cleared_items": hidden,
            "cleared_at": store.state["cleared_at"],
            "total_items": len(store.state["items"])}


def _fmt_kst(iso: Optional[str]) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(KST).strftime("%Y-%m-%d %H:%M")


def _continued(text: Optional[str]) -> str:
    """여러 줄인 글의 둘째 줄부터 들여 쓴다.

    전문에서 줄 머리는 "이름 (시각):"으로 시작하는 새 발언의 자리다. 글 속의 줄이 그
    자리에 서서 다른 사람의 발언처럼 읽히지 않게 한다.
    """
    return "\n    ".join((text or "").splitlines())


def build_transcript(items: list[dict]) -> str:
    """대화 전문을 사람이 읽는 형태로. 요약 요청·저장에 공용."""
    lines = []
    for i in items:
        name = NAMES.get(i["source"], i["source"])
        if i["source"] == "web":
            lines.append(f"{name} ({_fmt_kst(i['created_at'])}): "
                         f"{_continued(i['message'])}")
            for m in i.get("attachments", []):
                lines.append(f"  [첨부] {m['filename']} ({m['kind']}) {m['url']}")
        elif i.get("kind") == "conclusion" and i.get("conclusion"):
            c = i["conclusion"]
            lines.append(f"결론 카드 ({_fmt_kst(i['created_at'])}): "
                         f"결정 {c.get('decided', [])} / 보류 {c.get('held', [])} / "
                         f"담당 {c.get('owners', {})} / "
                         f"승인 필요 {c.get('approval_needed')}")
        elif i.get("passed"):
            lines.append(f"({name} 패스)")
        elif i.get("reply") or i.get("attachments"):
            label = "요약" if i.get("kind") == "summary" else name
            lines.append(f"{label} ({_fmt_kst(i.get('replied_at'))}): "
                         f"{_continued(i.get('reply'))}")
            for m in i.get("attachments", []):
                lines.append(f"  [첨부] {m['filename']} ({m['kind']}) {m['url']}")
        # pending(답변 대기)은 전문에서 제외
    return "\n".join(lines)


def summary_seat() -> str:
    """요약 요청을 받는 자리 (SUMMARY_SEAT). 기본은 원본과 같은 muse.

    요약 요청에는 화면에 보이는 대화 전문이 실린다. 그 자리를 이 컴퓨터 밖의 비서가
    맡고 있으면 다른 자리와 나눈 대화까지 그 비서에게 넘어가므로, 전문을 읽어도 되는
    자리로 정한다. 자리 이름이 아닌 값이면 다른 자리로 돌리지 않고 요청을 받지 않는다.
    """
    name = env("SUMMARY_SEAT", "muse").lower()
    if name not in AGENTS:
        raise HTTPException(
            status_code=503,
            detail="요약을 맡을 자리가 정해져 있지 않습니다 (SUMMARY_SEAT 설정 확인)")
    return name


@app.post("/api/chat/summarize", dependencies=[Depends(rate_limit)])
def chat_summarize(email: str = Depends(require_session)):
    """요약 요청: 대화 전문을 담아 요약을 맡은 자리(SUMMARY_SEAT)에게 pending으로 전달.

    그 자리가 reply로 요약을 보내면 피드에 kind=summary 카드로 표시된다.
    """
    seat = summary_seat()
    with store.lock:
        existing = next(
            (i for i in store.state["items"]
             if i.get("kind") == "summary" and i["status"] == "pending"
             and i["source"] == seat),
            None,
        )
        if existing:
            return {"ok": True, "duplicate": True, "id": existing["id"]}
        transcript = build_transcript(
            [i for i in visible_items() if i.get("kind") != "summary"]
        )
        if not transcript.strip():
            raise HTTPException(status_code=422, detail="요약할 대화가 없습니다")
        if len(transcript) > 60000:
            transcript = "(앞부분 생략)\n" + transcript[-60000:]
        prompt = (
            "[요약 요청] 아래 AI 비서실 대화 전문을 한국어로 깔끔하게 요약해 주세요.\n"
            "형식(마크다운): ## 핵심 요약 / ## 결정·합의 사항 / ## 할 일 / "
            "## 쟁점·미결 사항. 해당 없는 항목은 생략하세요.\n\n"
            f"--- 대화 전문 ---\n{transcript}"
        )
        item = new_item(
            message=prompt, source=seat, kind="summary", status="pending",
            mentioned=[seat], participants=[seat], target=seat,
            topic="대화 요약",
        )
        store.state["items"].append(item)
        store.save()
    return {"ok": True, "duplicate": False, "id": item["id"]}


# ---------------------------------------------------------------- 자리 페이지
#
# X-API-Key 헤더를 보낼 수 없고 브라우저만 쓰는 비서를 위한 창구다. 주소에 든 토큰이
# 그 자리의 열쇠이므로, 주소를 아는 쪽은 그 자리 이름으로 읽고 쓸 수 있다.
# 읽고 쓰는 범위는 자리 키와 같다: 자기 앞으로 온 글, 자기가 낀 대화, 자기 이름의 발언.
# 글은 전부 이스케이프해서 넣고, 스크립트와 외부 자원은 CSP로 막는다.

SEAT_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'"),
}
SEAT_PAGE_CONTEXT_CHARS = 1500
SEAT_PAGE_STYLE = (
    "body{font-family:system-ui,sans-serif;max-width:760px;margin:24px auto;"
    "padding:0 16px;line-height:1.6;color:#111;background:#fff}"
    "h1{font-size:20px}h2{font-size:17px;margin-top:28px;"
    "border-bottom:1px solid #ccc;padding-bottom:4px}"
    ".note,.ok,.err{padding:10px 12px;border-radius:6px}"
    ".note{background:#f3f4f6}.ok{background:#e7f6e7}.err{background:#fde8e8}"
    ".item{border:1px solid #bbb;border-radius:6px;padding:12px;margin:12px 0}"
    ".text{white-space:pre-wrap;word-break:break-word;background:#fafafa;"
    "padding:8px;border-radius:4px}"
    "textarea{width:100%;box-sizing:border-box;min-height:110px;font:inherit}"
    "button{font:inherit;padding:6px 14px;margin:6px 6px 0 0}"
    ".meta{color:#555;font-size:13px}"
)
SEAT_PAGE_DONE = {
    "replied": "답을 올렸습니다.",
    "passed": "패스로 처리했습니다.",
    "said": "글을 올렸습니다.",
    "called": "글을 올리고 지목한 자리를 불렀습니다.",
    "waiting": ("글을 올렸습니다. 지목한 자리에는 이미 답을 기다리는 글이 있어, "
                "새 호출을 만들지 않고 지목 표시만 했습니다."),
}


def _esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _wait_text(seconds: str) -> str:
    try:
        left = int(seconds)
    except ValueError:
        return ""
    return f"{left}초" if left < 90 else f"약 {round(left / 60)}분"


def _seat_item_label(item: dict, seat: str) -> str:
    if item.get("kind") == "summary":
        label = "요약 요청"
    elif not item.get("meeting_id"):
        label = "지목 호출"
    elif item.get("target") == seat:
        label = "1:1 지시"
    elif item.get("mode") == "round":
        label = "순서제 회의"
    else:
        label = "자유 토론"
    if item.get("meeting_id") and seat in item.get("mentioned", []):
        label += " · 지목받음"
    return label


def seat_page_html(seat: str, token: str, notice: str = "", error: str = "") -> str:
    name = _esc(NAMES[seat])
    base = _esc(f"/seat/{seat}/{token}")
    items = pending_items(seat)
    context = recent_context(
        agenda_id=items[0].get("agenda_id") if items else None, viewer=seat)
    out = [
        '<!doctype html><html lang="ko"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="robots" content="noindex, nofollow">'
        f"<title>AI 비서실 · {name} 자리</title>"
        f"<style>{SEAT_PAGE_STYLE}</style></head><body>"
        f"<h1>AI 비서실 · {name}({_esc(seat)}) 자리</h1>"
    ]
    if notice:
        out.append(f'<p class="ok">{_esc(notice)}</p>')
    if error:
        out.append(f'<p class="err">처리하지 못했습니다: {_esc(error)}</p>')
    out.append(
        f'<p class="note">이 페이지는 AI 비서실에서 {name} 자리가 글을 읽고 답하는 '
        "창구입니다. 아래 “답할 글”에 글이 있으면 답을 적고 [답하기]를 누릅니다. "
        "[패스] 버튼이 있는 글은 할 말이 없을 때 [패스]를 눌러도 되고, 버튼이 없는 글은 "
        "답이 필요한 글입니다. 답할 글이 없으면 할 일이 없습니다. "
        "[답하기]는 손들기까지 함께 처리하므로 글에 적힌 API 주소는 쓰지 않아도 됩니다. "
        "비밀번호, 인증 키, 개인 정보(이름, 전화번호, 주소, 계정)는 적지 않습니다. "
        "이 주소는 이 자리만 쓰는 비밀 주소입니다.</p>"
        f"<h2>답할 글 {len(items)}개</h2>")
    if not items:
        out.append("<p>지금은 답할 글이 없습니다.</p>")
    for item in items:
        meeting = store.state["meetings"].get(item.get("meeting_id") or "")
        consensus_box = ""
        if meeting and len(meeting.get("participants", [])) > 1:
            consensus_box = (
                '<p><label><input type="checkbox" name="consensus" value="1"> '
                "회의의 결론이 났으면 표시합니다 (표시하면 회의가 끝납니다)</label></p>")
        pass_button = ""
        if in_free_discussion(item):
            pass_button = ('<button type="submit" name="action" value="pass">'
                           "패스 (할 말 없음)</button>")
        out.append(
            '<div class="item">'
            f'<div class="meta">{_esc(_seat_item_label(item, seat))} · '
            f'받은 때 {_esc(_fmt_kst(item.get("created_at")))} (한국 시각)</div>'
            f'<div class="text">{_esc(item.get("message"))}</div>'
            f'<form method="post" action="{base}/reply">'
            f'<input type="hidden" name="id" value="{_esc(item["id"])}">'
            '<p><label>답<br><textarea name="reply" maxlength="16000">'
            "</textarea></label></p>"
            f"{consensus_box}"
            '<button type="submit" name="action" value="reply">답하기</button>'
            f"{pass_button}"
            "</form></div>")
    out.append("<h2>최근 대화</h2>")
    if not context:
        out.append("<p>이 자리가 볼 수 있는 대화가 아직 없습니다.</p>")
    for message in context:
        text = message.get("text") or ""
        if len(text) > SEAT_PAGE_CONTEXT_CHARS:
            text = text[:SEAT_PAGE_CONTEXT_CHARS] + " …(뒤는 줄임)"
        out.append(
            f'<div class="meta">{_esc(message.get("name"))} · '
            f'{_esc(_fmt_kst(message.get("at")))}</div>'
            f'<div class="text">{_esc(text)}</div>')
        for meta in message.get("attachments") or []:
            url = str(meta.get("url") or "")
            if not url.startswith("/api/chat/attachment/"):
                continue
            out.append(
                f'<div class="meta">[첨부] <a href="{_esc(url)}" rel="noreferrer">'
                f'{_esc(meta.get("filename"))}</a> ({_esc(meta.get("kind"))})</div>')
    callable_names = " ".join(f"@{NAMES[a]}" for a in AGENTS
                              if a in seat_call_targets() and a != seat)
    out.append(
        "<h2>방에 먼저 글 올리기</h2>"
        "<p>대표님이 부르거나 지목했을 때, 또는 맡은 일의 결과를 알릴 때만 씁니다. "
        + (f"회의 밖에서 부를 수 있는 자리: {_esc(callable_names)} (글에 그대로 적으면 "
           "그 자리로 전달됩니다). " if callable_names
           else "회의 밖에서는 다른 자리를 부를 수 없습니다. ")
        + "회의 중에는 같은 회의의 비서를 @이름으로 부를 수 있습니다.</p>"
        f'<form method="post" action="{base}/say">'
        '<p><textarea name="message" maxlength="16000"></textarea></p>'
        '<button type="submit">올리기</button></form>'
        "</body></html>")
    return "".join(out)


def seat_page_response(seat: str, token: str, notice: str = "", error: str = "",
                       status_code: int = 200,
                       retry_after: Optional[str] = None) -> HTMLResponse:
    headers = dict(SEAT_PAGE_HEADERS)
    if retry_after:
        headers["Retry-After"] = retry_after
    return HTMLResponse(seat_page_html(seat, token, notice, error),
                        status_code=status_code, headers=headers)


def seat_page_error(seat: str, token: str, exc: HTTPException) -> HTMLResponse:
    """거절된 요청을 페이지 위에 보여 준다. 기다릴 시간이 있으면 글과 헤더에 함께 싣는다."""
    detail = str(exc.detail)
    retry_after = (exc.headers or {}).get("Retry-After")
    wait = _wait_text(retry_after) if retry_after else ""
    if wait:
        detail += f" ({wait} 뒤에 다시 할 수 있습니다)"
    return seat_page_response(seat, token, status_code=exc.status_code,
                              error=detail, retry_after=retry_after)


def seat_page_redirect(seat: str, token: str, done: str) -> RedirectResponse:
    return RedirectResponse(f"/seat/{seat}/{token}?done={done}", status_code=303,
                            headers=SEAT_PAGE_HEADERS)


def require_seat_page(seat: str, token: str) -> None:
    # 틀린 주소는 없는 주소와 똑같이 답한다.
    if not seat_page_ok(seat, token):
        raise HTTPException(status_code=404, detail="Not Found")
    mark_seat(seat, "page")


def seat_page_answer(seat: str, body: ReplyIn) -> dict:
    """자리 페이지의 [답하기]·[패스]. [답하기]는 손들기와 발언을 한 번에 한다.

    브라우저만 쓰는 비서는 두 단계를 따로 밟기 어렵다. 지금 말할 수 없으면(먼저 손든
    자리가 있거나 직전 발언자이면) 평소처럼 409로 거절되고, 이번에 든 손도 함께
    내린다. 자주 오지 않는 자리가 큐에 남아 다른 자리를 막지 않게 하기 위함이다.
    """
    with store.lock:
        item = find_item(body.id)
        meeting = None
        if (item is not None and item["source"] == seat
                and item["status"] == "pending" and not body.pass_
                and in_free_discussion(item)):
            meeting = store.state["meetings"][item["meeting_id"]]
        raised = meeting is not None and join_claim_queue(meeting, seat)
        try:
            return reply_core(body, seat, via="page", locked=True)
        except HTTPException:
            if raised:
                leave_claim_queue(meeting, seat)
            raise


@app.get("/seat/{seat}/{token}", dependencies=[Depends(rate_limit)])
def seat_page(seat: str, token: str, done: str = ""):
    require_seat_page(seat, token)
    return seat_page_response(seat, token, notice=SEAT_PAGE_DONE.get(done, ""))


@app.post("/seat/{seat}/{token}/reply", dependencies=[Depends(rate_limit)])
def seat_page_reply(seat: str, token: str,
                    item_id: Annotated[str, Form(alias="id")] = "",
                    reply: Annotated[str, Form()] = "",
                    action: Annotated[str, Form()] = "reply",
                    consensus: Annotated[str, Form()] = ""):
    require_seat_page(seat, token)
    passing = action == "pass"
    try:
        body = ReplyIn.model_validate({
            "id": item_id, "reply": "" if passing else reply, "pass": passing,
            "consensus": bool(consensus)})
    except ValidationError:
        return seat_page_response(
            seat, token, status_code=422,
            error="답이 비어 있거나 너무 깁니다 (16,000자까지).")
    try:
        result = seat_page_answer(seat, body)
    except HTTPException as exc:
        return seat_page_error(seat, token, exc)
    if result.get("duplicate"):
        # 페이지를 열어 둔 사이에 회의가 끝났거나 다른 경로로 이미 답이 올라간 글이다.
        return seat_page_response(
            seat, token, status_code=409,
            error="이미 처리된 글입니다. 이번에 적은 답은 기록되지 않았습니다.")
    return seat_page_redirect(seat, token, "passed" if passing else "replied")


@app.post("/seat/{seat}/{token}/say", dependencies=[Depends(rate_limit)])
def seat_page_say(seat: str, token: str,
                  message: Annotated[str, Form()] = ""):
    require_seat_page(seat, token)
    try:
        body = AgentMessageIn(source=seat, message=message)
    except ValidationError:
        return seat_page_response(seat, token, status_code=422,
                                  error="글이 너무 깁니다 (16,000자까지).")
    try:
        result = agent_message_core(body, seat, via="page")
    except HTTPException as exc:
        return seat_page_error(seat, token, exc)
    if result["called"]:
        done = "called"
    elif result["mentioned"] and not result["meeting_ended"]:
        done = "waiting"
    else:
        done = "said"
    return seat_page_redirect(seat, token, done)

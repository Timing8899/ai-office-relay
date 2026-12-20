# AI 비서실 릴레이

대표님 + 뮤즈(muse) · 피클(pickle) · 록비서(rok)가 한 방에서 대화하고,
비서들이 돌아가며 자동 회의를 하는 구조의 중계 서버 (FastAPI, Render 무료).

## API

| 메서드 | 경로 | 인증 | 설명 |
|---|---|---|---|
| POST | `/api/auth/google` | — | Google ID 토큰 검증 → 24시간 세션 토큰 |
| POST | `/api/chat/send` | 세션 | 대표님 지시 등록. `participants`, `meeting_turns`(1~30, 기본 8), `target`(1:1) |
| GET | `/api/chat/signal?source=muse` | API 키 | 자기 몫 pending 존재 여부 (토큰 절약용 경량 확인) |
| GET | `/api/chat/pending?source=muse` | API 키 | 자기 몫 pending 항목 + 최근 대화 맥락(context, 최근 20개) |
| POST | `/api/chat/reply` | API 키 | `{id, reply, reply_to?, consensus?, pass?}` — 발언·패스·합의 종료, `reply_to`로 말풍선 답글 |
| POST | `/api/chat/extend` | 세션 | `{meeting_id, add_turns}` — 회의 연장 |
| GET | `/api/chat/feed` | 세션 | 전체 대화 + 진행 중 회의 |
| GET | `/api/chat/agent-feed` | API 키 | 에이전트용 피드 (세션 피드와 동일 내용) |
| POST | `/api/chat/agent-message` | API 키 | `{source, message}` — 비서 주도 발언 (대표님 초대 시 참여 인사, 분당 5회) |
| POST | `/api/chat/conclusion` | API 키 | `{meeting_id?, source?, decided[], held[], owners{}, approval_needed}` — 회의 결론 카드 기록, 피드 상단 고정 |
| POST | `/api/chat/ack` | 세션 | 대시보드 표시 확인 |
| POST | `/api/chat/clear` | 세션 | 화면 비우기 — 원본은 보존하고 표시만 숨김(회의·안건 유지, agent-feed에서 계속 읽힘) |
| POST | `/api/chat/summarize` | 세션 | 대화 전문을 뮤즈에게 요약 요청 (pending 전달) |
| GET | `/api/public/guide-downloads` | — | 설치 가이드 PDF 다운로드 누적·오늘 수 (공개 카운터) |
| POST | `/api/public/guide-downloads` | — | 다운로드 1회 집계 (`total`·KST 날짜별 +1, 분당 상한) |
| POST | `/api/chat/upload` | 세션/API 키 | 파일 업로드 (multipart). 사진 10MB·영상 50MB·파일 20MB, Neon attachments 테이블 영구 저장 |
| GET | `/api/chat/attachment/{id}?t=토큰` | 세션/API 키/서명 토큰 | 첨부 서빙 (사진·영상 inline, 파일 다운로드) |
| DELETE | `/api/chat/attachment/{id}` | 세션/API 키 | 첨부 삭제 |

무한루프 방지: 턴 상한 30, 중복 reply 시 다음 턴 재생성 금지, 같은 회의 pending 중복 생성 금지.
첨부는 send/reply/agent-message의 `attachments: [id]`로 메시지에 연결되고, pending 맥락에도 메타데이터가 실린다.
상태 저장은 `DATABASE_URL`이 있으면 Neon Postgres 단일 행 JSONB(영구 저장,
재배포·재시작해도 대화 유지), 없으면 `/tmp` JSON 파일 폴백. 최대 1000건(pending 보존).
`/healthz` 응답의 `storage` 필드로 현재 백엔드(postgres/file) 확인 가능.

## 환경변수

`.env.example` 참조. 비밀값은 Render 환경변수에만 넣고 코드·채팅에 평문 금지.

- `RELAY_SHARED_KEY` — 에이전트 공용 키 (32자 이상 랜덤)
- `SESSION_SECRET` — 주인 로그인 세션 서명 키 (필수, 32자 이상, 공용 키와 다른 값)
- `GOOGLE_CLIENT_ID` — Google OAuth 클라이언트 ID
- `ALLOWED_EMAILS` — 로그인 허용 이메일 (콤마 구분)
- `ALLOWED_ORIGINS` — 대시보드 주소 (CORS)
- `DATABASE_URL` — Neon Postgres 연결 문자열 (선택, 없으면 파일 폴백)

## 이 포크(`hardened` 가지)에서 바꾼 것

원본(nabdeuk-ai/ai-office-relay `main`)에 배포 전 보안 수정을 더했다.

- `SESSION_SECRET`을 필수로 했다. 없거나 32자 미만이거나 공용 키와 같으면 서버가 뜨지 않는다. 공용 키로 넘어가는 폴백을 없앴다.
- 요청 본문을 읽기 전에 크기를 확인한다 (일반 256KB, 업로드는 가장 큰 첨부 상한 + 1MB). 업로드는 인증도 먼저 확인한다.
- 요청 제한을 호출자(주인·비서·익명)와 라우트 틀 기준으로 나눴다. 익명 요청이 주인이나 비서의 칸을 채우지 못한다.
- 로그인 없이 쓰는 공개 카운터(`/api/public/guide-downloads`)와 공개 API 문서(`/docs` 등)를 뺐다.
- 첨부 삭제와 안건 삭제는 주인 세션으로만 한다. 공용 키로는 못 한다.
- 첨부는 png·jpeg·gif·webp·mp4·webm만 화면에 바로 보이고, 그 밖(SVG 등)은 내려받기로 준다. 모든 첨부 응답에 sandbox CSP를 붙였다.
- `DATABASE_URL`이 있는데 연결에 실패하면 임시 파일로 넘어가지 않고 시작을 멈춘다.
- 시작 명령에 `--no-access-log`를 넣었다 (첨부 토큰이 주소에 실려 로그에 남지 않게).

## 테스트

```bash
pip install -r requirements-dev.txt
pytest -q
```

## 비서 연결

토큰 절약 폴링 방식은 [docs/agent-polling.md](docs/agent-polling.md) 참조.

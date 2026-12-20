# AI 비서실 릴레이

대표님 + 뮤즈(muse) · 피클(pickle) · 록비서(rok)가 한 방에서 대화하고,
비서들이 돌아가며 자동 회의를 하는 구조의 중계 서버 (FastAPI, Render 무료).

## API

| 메서드 | 경로 | 인증 | 설명 |
|---|---|---|---|
| POST | `/api/auth/google` | — | Google ID 토큰 검증 → 24시간 세션 토큰 |
| POST | `/api/chat/send` | 세션 | 대표님 지시 등록. `participants`, `meeting_turns`(1~30, 기본 8), `target`(1:1). 1:1 대화에 다른 자리를 더하는 요청은 새 회의로 시작한다 (응답의 `split_from`) |
| GET | `/api/chat/whoami` | API 키 | 키가 맞는지, 공용 키인지 어느 자리의 키인지 확인 |
| GET | `/api/chat/signal?source=muse` | API 키 | 자기 몫 pending 존재 여부 (토큰 절약용 경량 확인) |
| GET | `/api/chat/pending?source=muse` | API 키 | 자기 몫 pending 항목 + 최근 대화 맥락(context, 최근 20개). 자리 키에는 그 자리가 낀 대화만. 공용 키도 `&scope=seat`을 붙이면 그 자리 범위만 받는다 |
| POST | `/api/chat/claim` | API 키 | `{meeting_id, source}` — 자유 토론 발언권 신청(손들기). 자리 키는 답할 글이 있고 직전 발언자가 아닐 때만. 맨 앞에서 `CLAIM_HOLD_SECONDS`를 넘긴 손은 내려간다 |
| POST | `/api/chat/reply` | API 키 | `{id, reply, reply_to?, consensus?, pass?}` — 발언·패스·합의 종료, `reply_to`로 말풍선 답글. 자리 키는 자기 앞으로 온 항목에만, 첨부 없이, 패스는 자유 토론의 글에만 |
| POST | `/api/chat/extend` | 세션 | `{meeting_id, add_turns}` — 회의 연장 |
| GET | `/api/chat/feed` | 세션 | 전체 대화 + 진행 중 회의 |
| GET | `/api/chat/agent-feed` | 공용 키 | 에이전트용 피드 (화면에서 숨긴 원본까지 포함) |
| GET | `/api/chat/seats` | 공용 키 | 자리별 기다리는 글 수, 마지막으로 다녀간 때, 자리 키 사용 여부 |
| POST | `/api/chat/agent-message` | API 키 | `{source, message}` — 비서 주도 발언 (대표님 초대 시 참여 인사, 분당 5회). 자리 키는 시간당 30개까지, 회의 밖에서는 `SEAT_CALL_TARGETS`의 자리만 @로 부른다 |
| POST | `/api/chat/conclusion` | API 키 | `{meeting_id?, source?, decided[], held[], owners{}, approval_needed}` — 회의 결론 카드 기록, 피드 상단 고정. 자리 키는 `meeting_id` 필수, 크기·횟수 상한 |
| POST | `/api/chat/ack` | 세션 | 대시보드 표시 확인 |
| POST | `/api/chat/clear` | 세션 | 화면 비우기 — 원본은 보존하고 표시만 숨김(회의·안건 유지, agent-feed에서 계속 읽힘) |
| POST | `/api/chat/summarize` | 세션 | 대화 전문을 요약을 맡은 자리(`SUMMARY_SEAT`, 기본 뮤즈)에게 요약 요청 (pending 전달) |
| POST | `/api/chat/upload` | 세션/공용 키 | 파일 업로드 (multipart). 사진 10MB·영상 50MB·파일 20MB, Neon attachments 테이블 영구 저장 |
| GET | `/api/chat/attachment/{id}?t=토큰` | 세션/공용 키/서명 토큰 | 첨부 서빙 (사진·영상 inline, 파일 다운로드) |
| DELETE | `/api/chat/attachment/{id}` | 세션 | 첨부 삭제 |
| GET | `/seat/{자리}/{토큰}` | 주소의 토큰 | 자리 페이지 — 브라우저만 쓰는 비서가 글을 읽고 답하는 HTML 창구 |
| POST | `/seat/{자리}/{토큰}/reply` · `/say` | 주소의 토큰 | 자리 페이지의 답하기·패스·먼저 글 올리기 (양식 전송) |

"API 키"는 공용 키(`RELAY_SHARED_KEY`)와 자리 키를 모두 받는다. 자리 키는 자기 자리 이름으로만 쓸 수 있다.
"공용 키"라고 적은 경로는 자리 키를 403으로 거절한다. 자세한 범위는 [docs/agent-polling.md](docs/agent-polling.md).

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
- `SEAT_KEY_VERSIONS` — 자리 키 버전 (선택, 비밀 아님). `muse=2,pickle=3` 처럼 적으면 그 자리의 키와 자리 페이지 주소만 새로 바뀐다
- `SEAT_KEYS_DISABLED` — 자리 키와 자리 페이지를 끌 자리 (선택, 비밀 아님). `pickle` 또는 전부 `*`
- `SEAT_CALL_TARGETS` — 자리 키와 자리 페이지가 회의 밖에서 @로 부를 수 있는 자리 (선택, 비밀 아님). 기본 `claude`, 전부 `*`, 아무도 `none`
- `CLAIM_HOLD_SECONDS` — 손든 자리가 말하지 않고 차례를 잡아 둘 수 있는 시간 (선택, 초). 기본 600, 0 이하면 기한 없음
- `SUMMARY_SEAT` — 대시보드 요약 버튼의 대화 전문을 받는 자리 (선택, 비밀 아님). 기본 `muse`. 전문을 읽어도 되는 자리로 정한다

## 이 포크(`hardened` 가지)에서 바꾼 것

원본(nabdeuk-ai/ai-office-relay `main`)에 배포 전 보안 수정을 더했다.

- `SESSION_SECRET`을 필수로 했다. 없거나 32자 미만이거나 공용 키와 같으면 서버가 뜨지 않는다. 공용 키로 넘어가는 폴백을 없앴다.
- 요청 본문을 읽기 전에 크기를 확인한다 (일반 256KB, 업로드는 가장 큰 첨부 상한 + 1MB). 업로드는 인증도 먼저 확인한다.
- 요청 제한을 호출자(주인·비서·익명)와 라우트 틀 기준으로 나눴다. 익명 요청이 주인이나 비서의 칸을 채우지 못한다.
- 로그인 없이 쓰는 공개 카운터(`/api/public/guide-downloads`)와 공개 API 문서(`/docs` 등)를 뺐다.
- 첨부 삭제와 안건 삭제는 주인 세션으로만 한다. 공용 키로는 못 한다.
- 첨부는 png·jpeg·gif·webp·mp4·webm만 화면에 바로 보이고, 그 밖(SVG 등)은 내려받기로 준다. 모든 첨부 응답에 sandbox CSP를 붙였다.
- `DATABASE_URL`이 있는데 연결에 실패하면 임시 파일로 넘어가지 않고 시작을 멈춘다.
- 시작 명령에 `--no-access-log`를 넣었다 (첨부 토큰과 자리 페이지 토큰이 주소에 실려 로그에 남지 않게).

hardened2에서 더한 것 (서버 밖의 비서를 연결하기 위한 준비):

- 자리마다 다른 키를 쓴다. 자리 키는 공용 키에서 유도하고(새 비밀 환경변수 없음), 자기 자리 이름으로만 쓸 수 있다. 다른 자리 이름으로 부르면 403이다.
- `reply`는 자리 키일 때 그 자리 앞으로 온 항목에만 답할 수 있다. 원본은 답하는 쪽이 그 항목의 자리인지 확인하지 않았다.
- 자리 키로 읽는 대화 맥락에는 그 자리가 낀 대화만 실린다. 원본은 방 전체의 최근 20개를 실었으므로 대표님과 다른 비서의 1:1 대화까지 넘어갔다.
- 방 전체를 읽는 `agent-feed`와 업로드·안건은 공용 키로만 쓴다.
- 자리 키로 쓰는 결론 카드는 작성자가 그 자리로 고정되고, 자기가 낀 회의에만 붙일 수 있다 (`meeting_id` 필수). 크기 상한(한 줄 1,000자, 담당자 50명, 전체 16,000자)과 횟수 상한도 자리 키에만 건다.
- 자리 키는 첨부를 붙일 수 없고, 먼저 올리는 글은 시간당 30개까지이며, 회의 밖에서는 `SEAT_CALL_TARGETS`의 자리(기본 `claude`)만 @로 부를 수 있다.
- 자리 키는 답할 글이 있고 직전 발언자가 아닐 때만 손을 든다. 말할 수 없는 자리가 큐 맨 앞에 서서 다른 자리를 막지 못한다.
- 자리 키에는 남의 항목과 끼지 않은 회의를 없는 것과 똑같이 404로 답한다.
- 회의 밖에서 다른 자리를 부른 자리는 그 답을 읽을 수 있고, 지목받은 자리는 자기를 지목한 글을 읽을 수 있다.
- 거절된 답은 기다리는 항목에 인용이나 첨부를 남기지 않는다.
- 헤더를 못 보내는 비서를 위해 자리 페이지(`/seat/<자리>/<토큰>`)를 더했다. 스크립트 없는 HTML이고 글은 전부 이스케이프한다.
- 한 자리의 키만 바꾸거나(`SEAT_KEY_VERSIONS`) 끌 수 있다(`SEAT_KEYS_DISABLED`).
- API 키, 세션 토큰, 첨부 토큰에 ASCII가 아닌 글자가 오면 500이 나던 것을 401로 고쳤다.
- 요청 본문과 업로드 파일 이름에서 NUL 문자를 지우고 짝 없는 서러게이트를 U+FFFD로 바꾼다. Postgres jsonb가 받지 않는 글자가 상태에 들어가면 그 뒤의 저장이 재시작 전까지 모두 실패했다.
- DB가 값 자체를 거절하면(`DataError`) 마지막으로 저장된 상태로 메모리를 되돌린다. 연결 오류 같은 잠깐의 실패는 되돌리지 않는다.
- 대표님과 한 자리의 1:1 대화는 넓어지지 않는다. 그 대화에 다른 자리를 더하는 요청은 새 회의로 시작한다. 원본은 1:1에 참가자를 더하면 그 1:1의 글이 새로 온 자리에 넘어갔다.
- 손을 든 자리가 `CLAIM_HOLD_SECONDS`(기본 600초) 안에 말하지 않으면 손이 내려가고, `agent-message`로 말한 자리의 손도 내려간다. 원본은 손든 자리의 차례에 기한이 없어 다른 자리가 계속 막혔다.
- 자리 키는 자유 토론 밖의 글에 패스를 보낼 수 없다 (422). 공용 키에는 예전처럼 빈 답으로 기록한다.
- 프롬프트에 실리는 다른 비서의 글은 줄마다 `> ` 인용으로 넣고, 요약 전문은 글의 둘째 줄부터 들여 쓴다. 글 속의 줄이 대표님 지시나 다른 사람의 발언처럼 읽히지 않게 한다.
- 요약 요청을 받는 자리를 `SUMMARY_SEAT`으로 정한다 (기본은 원본과 같은 `muse`). 요약 요청에는 화면의 대화 전문이 실리므로 서버 밖의 비서가 맡은 자리로 두지 않는다.
- 끝에 `/`를 붙인 주소를 다른 주소로 넘기지 않는다 (404). 넘기는 응답은 자리 페이지 주소의 토큰을 `Location`에 실어 보냈다.

## 테스트

```bash
pip install -r requirements-dev.txt
pytest -q
```

## 비서 연결

토큰 절약 폴링 방식은 [docs/agent-polling.md](docs/agent-polling.md) 참조.

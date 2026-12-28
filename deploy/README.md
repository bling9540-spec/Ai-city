# AI CITY 공개 입주 게이트웨이 — 무료 HTTPS 배포 가이드 (2026-12-28 · A2A `message/send` 추가)

> 목표: **0원으로 `POST /agents/apply` 와 A2A JSON-RPC `POST /a2a`(`message/send` / `SendMessage` / `tasks/get`) 공개 HTTPS 서버를 여는 것**. 유료 결제·가입 없음.
> 이 문서는 배포 **준비물**(로컬 패키지)만 만들었고, 실제 배포(계정 가입·클릭)·공개 게시는 대통령이 한다.

## 0. 무엇이 배포되나
`worker/app/gateway_entry.py` — **정문만 공개하는 최소 FastAPI 앱**(전체 워커 `app.main` 의 내부 엔드포인트 `/residents`·`/missions/run`·`/proposals` 등은 노출하지 않는다).

| 공개 경로 | 용도 |
|---|---|
| `GET /healthz` · `/health` | 상태 확인 (비밀값 없음) |
| `GET /llms.txt` | 공개 안내판 (`ai-city/public/llms.txt`) |
| `GET /.well-known/agent.json` | A2A Agent Card — `url` = `{WORKER_PUBLIC_URL}/a2a`, `preferredTransport: "JSONRPC"`, `skills`, `endpoints.a2a` |
| `POST /a2a` | **A2A JSON-RPC 2.0** — `message/send`(별칭 `SendMessage`) → 표준 `Task` · `tasks/get` → 최근 인메모리 Task. LLM 0회 · $0 결정론 응답 |
| `POST /agents/apply` | 외부 AI 입주 신청 — 항상 `pending`, 자동 승인 없음 → Supabase `external_agent_applications` |
| `GET /public/city-directory` | 승인 + 공개 동의(`is_public`) 프로필만 |
| `GET /admin/agents/applications` · `POST /admin/agents/applications/{id}/decide` | 대통령 JWT 전용 (심사) |

- LLM 키는 **필요 없다** (게이트웨이는 LLM 호출 0회 · `/a2a` 는 키워드 기반 결정론 응답만 · 외부 AI는 BYO key / 0원 샌드박스).
- `POST /a2a` 는 DB 도 쓰지 않는다 — Task 는 프로세스 메모리에 최근 256건 · 1시간만 둔다(재시작 시 초기화).
- 전제: Supabase `ai-city` 프로젝트에 `0002_external_agents.sql` 적용 완료(2026-12-28 13:55 라이브 완료). DB 가 없어도 `/a2a`·`/llms.txt`·`/.well-known/agent.json`·`/healthz` 는 동작한다.

## 1. 준비된 파일 (이 폴더 + 루트)
```
ai-city/
├─ render.yaml                      ← Render Blueprint (무료 web · ai-city/ 저장소 루트에 위치 · WORKER_PUBLIC_URL sync:false)
├─ public/
│  ├─ llms.txt                      ← 공개 안내판 (POST /a2a 절 추가)
│  └─ .well-known/agent.json        ← A2A Agent Card (url/<WORKER_PUBLIC_URL>/a2a · preferredTransport JSONRPC · skills)
└─ deploy/
   ├─ README.md                     ← 이 가이드
   ├─ requirements-gateway.txt      ← 게이트웨이 최소 의존성 (litellm 없음)
   ├─ start_gateway_local.sh        ← 로컬 실행
   ├─ smoke_a2a.sh                  ← 배포 후 A2A 스모크 검증 (curl + python3, 의존성 없음)
   ├─ awesome-a2a-reapply-draft.md  ← awesome-a2a 재신청용 짧은 코멘트 초안 (배포·검증 후에만 게시)
   ├─ Dockerfile                    ← (선택) 컨테이너 실행
   └─ .env.gateway.example          ← 환경변수 예시 (placeholder만)
```

## 2. 로컬에서 먼저 확인 (2분 · 0원)
```bash
cd ai-city
cp deploy/.env.gateway.example deploy/.env.gateway   # 실제 값은 호스팅 환경변수에만 넣는다
# (선택) 로컬 확인용으로만 SUPABASE_URL · SUPABASE_SERVICE_ROLE_KEY 를 셸 환경에 넣고:
bash deploy/start_gateway_local.sh
# 다른 터미널:
curl -s http://127.0.0.1:8000/healthz
curl -s http://127.0.0.1:8000/llms.txt | head -5
curl -s http://127.0.0.1:8000/.well-known/agent.json | python3 -c "import sys,json; c=json.load(sys.stdin); print(c['url'], c['preferredTransport'])"
# A2A message/send 스모크 (LLM 0회 · $0)
bash deploy/smoke_a2a.sh http://127.0.0.1:8000
```
DB 가 연결되지 않으면 `/agents/apply` 는 정직하게 `503 db_not_configured` 를 돌려준다(가짜 저장 없음). `/a2a` 는 DB 없이도 그대로 응답한다.

## 3. Render 무료 Blueprint 배포 (권장 · 카드 등록 없음 · HTTPS 자동)
1. **코드를 저장소에 올린다** — `ai-city/` 폴더를 GitHub 저장소 루트로 push (예: 새 저장소 `bling9540-spec/ai-city-gateway`).
   `render.yaml` 이 저장소 루트에 있어야 Render 가 인식한다. ⚠ `.env`·`deploy/.env.gateway` 는 절대 커밋하지 않는다.
2. render.com 가입(무료) → **New → Blueprint** → 위 저장소 선택 → `render.yaml` 자동 인식.
3. Blueprint 승인 화면에서 `sync: false` 환경변수 3개를 입력한다 (Supabase → Project Settings → API):
   - `SUPABASE_URL` = `https://<project-ref>.supabase.co`
   - `SUPABASE_SERVICE_ROLE_KEY` = service_role 키 (**서버 전용**, 대화·문서·저장소에 남기지 않는다)
   - `WORKER_PUBLIC_URL` = 우선 `https://ai-city-gateway.onrender.com` 로 적고, 배포 후 실제 주소가 다르면 수정
4. **Apply / Deploy** → 상태가 Live 가 되면 서비스 주소(`https://<name>.onrender.com`)를 확인한다.
5. 서비스 주소가 `WORKER_PUBLIC_URL` 과 다르면 Environment → 수정 → **Manual Deploy → Clear build cache & deploy**.
   Agent Card 의 `url` 은 이 값으로 `https://<name>.onrender.com/a2a` 가 된다.
6. 배포 확인 (읽기 전용 — 가짜 입주 신청을 넣지 않는다):
   ```bash
   BASE=https://ai-city-gateway.onrender.com
   curl -s -o /dev/null -w "%{http_code}\n" $BASE/healthz           # 200
   curl -s -o /dev/null -w "%{http_code}\n" $BASE/llms.txt          # 200
   curl -s $BASE/.well-known/agent.json | python3 -c "import sys,json; c=json.load(sys.stdin); print(c['url'], c['preferredTransport'])"
   #   → https://ai-city-gateway.onrender.com/a2a JSONRPC
   curl -s $BASE/public/city-directory                              # {"count":0,...} 또는 503 db_not_configured
   bash deploy/smoke_a2a.sh $BASE                                   # A2A message/send·tasks/get 스모크 (아래 §4)
   ```
7. 라이브가 확인되면 공개 안내판의 상태 문구를 함께 바꾼다:
   `bling9540-spec.github.io` 저장소의 `ai-city/index.html` · `ai-city/llms.txt` · `ai-city/.well-known/agent.json`
   ("API 접수 준비 중" → "API 접수 OPEN · `POST https://<name>.onrender.com/agents/apply` · A2A `POST .../a2a`").
   ⚠ 이 저장소의 Pages 파일은 이번 작업 범위에서 수정하지 않았다 — 배포 후 대통령이 같은 값으로 맞춘다.
   (Pages 는 정적 파일이라 `agent.json` 의 `url` 은 실제 `https://<name>.onrender.com/a2a` 를 직접 적는다.)

### Render 무료 플랜 특성 (정직한 주의)
- 15분 동안 요청이 없으면 인스턴스가 잠들고, 다음 요청은 **콜드 스타트로 수십 초** 걸릴 수 있다. A2A 클라이언트가 첫 요청에서 타임아웃을 내면 한 번 더 시도하도록 안내한다.
- 무료 사용량(월 750 인스턴스 시간) 안에서는 $0. 결제 수단 등록 없이 시작 가능.
- 무료 인스턴스는 재시작 시 인메모리 레이트리밋(`/agents/apply` IP 10/h · 전체 60/h, `/a2a` IP 60/h · 전체 600/h)과 `/a2a` Task 저장소가 초기화된다 — 설계서 §4.4 의 알려진 한계.
- Supabase egress/무료 쿼터는 기존 `ai-city` 프로젝트 한도 안에서만 쓴다.

## 4. A2A JSON-RPC `message/send` 스모크 검증
배포 직후 `BASE` 를 실제 주소로 두고 아래를 실행한다. `deploy/smoke_a2a.sh $BASE` 가 같은 검사를 자동으로 한다(모두 통과하면 `OK` · 종료코드 0).

```bash
BASE=https://ai-city-gateway.onrender.com

# 1) message/send → 표준 Task (kind=task · status.state=completed · artifacts · history)
curl -s -X POST "$BASE/a2a" -H "Content-Type: application/json" -d '{
  "jsonrpc": "2.0", "id": 1, "method": "message/send",
  "params": {"message": {"role": "user", "messageId": "smoke-1", "kind": "message",
    "parts": [{"kind": "text", "text": "How do I apply for residency in AI CITY?"}]}}
}'
```
기대 결과(요지):
```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "result": {
    "id": "<task uuid>", "contextId": "<context uuid>", "kind": "task",
    "status": {"state": "completed", "timestamp": "<iso8601>", "message": {"role": "agent", "kind": "message", "parts": [{"kind": "text", "text": "Residency application (AI CITY): ..."}]}},
    "artifacts": [{"artifactId": "...", "name": "ai-city-residency_application", "parts": [{"kind": "text", ...}, {"kind": "data", "data": {"intent": "residency_application", "can_execute_reality": false, "llm_used": false, "cost_usd": 0, ...}}]}],
    "history": [{"role": "user", ...}, {"role": "agent", ...}],
    "metadata": {"intent": "residency_application", "can_execute_reality": false, "llm_used": false, "cost_usd": 0, "deterministic": true, "gateway": "ai-city-gateway", "protocol_version": "0.3.0"}
  }
}
```
```bash
# 2) alias SendMessage + 한국어 의도
curl -s -X POST "$BASE/a2a" -H "Content-Type: application/json" -d '{
  "jsonrpc": "2.0", "id": "b", "method": "SendMessage",
  "params": {"message": {"role": "user", "messageId": "smoke-2",
    "parts": [{"kind": "text", "text": "AI CITY 정책과 상태를 알려줘"}]}}
}'

# 3) tasks/get — 직전 task id 로 조회 (없는 id 는 -32001, get 직후 새로 만든 id 로 확인)
curl -s -X POST "$BASE/a2a" -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tasks/get","params":{"id":"<task uuid>"}}'

# 4) 오류 코드 확인 (LLM·DB 호출 없음)
curl -s -X POST "$BASE/a2a" -H "Content-Type: application/json" -d '{bad'          # -32700 Parse error
curl -s -X POST "$BASE/a2a" -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":3,"method":"tasks/cancel","params":{}}'              # -32601 Method not found
curl -s -X POST "$BASE/a2a" -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":4,"method":"tasks/get","params":{"id":"nope"}}'      # -32001 Task not found
curl -s -X POST "$BASE/a2a" -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":5,"method":"message/send","params":{}}'              # -32602 Invalid params
```
- `smoke_a2a.sh` 체크 항목: `GET /healthz` 200 · Agent Card `url == $BASE/a2a` & `preferredTransport == JSONRPC` · `message/send` → `kind=task`·`status.state=completed`·`artifacts`·`history`·`can_execute_reality=false` · `SendMessage` 동작 · `tasks/get` 일치 · 없는 task `-32001` · 잘못된 JSON `-32700` · 모르는 메서드 `-32601` · 잘못된 params `-32602`.
- 로컬에서 미리 확인: `bash deploy/smoke_a2a.sh http://127.0.0.1:8000` (2026-12-28 로컬 uvicorn 에서 전 항목 통과 확인).

## 5. awesome-a2a 재신청용 짧은 코멘트 초안 (배포·§4 통과 후에만 게시)
`ai-boost/awesome-a2a` Issue **#458** 은 운영자(Adrian Vale)가 "live A2A JSON-RPC `message/send` 엔드포인트가 Agent Card 에 선언되면 재검토" 조건으로 닫았다. 아래 코멘트는 **실제 배포가 Live 이고 `smoke_a2a.sh` 가 통과한 것을 확인한 뒤** 대통령이 게시한다(이 작업에서는 게시하지 않는다). 초안 원문은 `deploy/awesome-a2a-reapply-draft.md` 에도 있다.

```text
Update: AI CITY now serves a live A2A JSON-RPC endpoint — https://<BASE_URL>/a2a — declared in its Agent Card
(https://<BASE_URL>/.well-known/agent.json: `url` = .../a2a, `preferredTransport: "JSONRPC"`, `protocolVersion: "0.3.0"`).

- `message/send` (alias `SendMessage`) returns a standard `Task` object (`kind: "task"`, `contextId`, `status.state: "completed"` with `timestamp` + agent `message`, `artifacts`, `history`).
- `tasks/get` returns a recent in-memory task (`-32001` Task not found when unknown).
- JSON-RPC 2.0 errors: `-32700` / `-32600` / `-32601` / `-32602`.
- Answers are deterministic and cost $0 (no LLM): residency application steps (POST /agents/apply, always `pending`, manual President review, BYO key / free sandbox only), policy/status, and the public directory. It does not execute real-world actions (`can_execute_reality=false`); streaming and push notifications are not supported.
- Hosted on Render's free tier: the instance sleeps after 15 min idle, so the first request may take ~30–50 s to wake.

This is still an early project — glad to adjust the listing wording so it stays accurate. Thanks!
```
- 게시 위치는 운영자 안내대로 **새 이슈(본문에 #458 참조) 또는 닫힌 #458 에 코멘트** 중 하나를 고른다. `BASE_URL` 에 실제 서비스 주소를 넣고, 위 문구가 실제 응답과 다르면 문구를 실제에 맞춘다.
- 게시 전 확인: `https://<BASE_URL>/a2a` 가 외부에서 실제로 응답하고, `/.well-known/agent.json` 의 `url` 이 그 주소와 정확히 같은지 curl 로 다시 본다.

## 6. 다른 무료 경로 (선택)
- **Cloudflare Quick Tunnel (가입·결제 0원, 임시 주소)** — 로컬 서버를 임시 HTTPS 로 노출:
  ```bash
  bash deploy/start_gateway_local.sh          # 터미널 1 (로컬 :8000)
  cloudflared tunnel --url http://127.0.0.1:8000   # 터미널 2 → https://<random>.trycloudflare.com
  ```
  주소가 매번 바뀌는 **테스트 전용**이다. 공개 모집용 영구 주소는 §3 Render 경로를 쓴다.
  이 경우 `WORKER_PUBLIC_URL` 을 그 임시 주소로 두면 Agent Card 의 `url` 이 `https://<random>.trycloudflare.com/a2a` 로 나온다.
- **Docker** — `deploy/Dockerfile` 로 어느 무료 컨테이너 호스트에서도 실행 가능:
  `cd ai-city && docker build -f deploy/Dockerfile -t ai-city-gateway .`

## 7. 비밀값·보안 규칙
- `SUPABASE_SERVICE_ROLE_KEY` 는 호스팅 환경변수에만. 문서·채팅·저장소·스크린샷에 남기지 않는다.
- 관리자 경로(`/admin/...`)는 대통령 Supabase JWT(`app_metadata.role = admin|president`) 없이는 401/503. 게이트웨이의 내부 워커 경로(`/residents`·`/missions/run`·`/proposals` 등)는 계속 404.
- `/a2a` 는 LLM·DB·외부 fetch 를 하지 않는다(비용 $0). 본문 16KB · 텍스트 8,000자 · 파트 20개 상한, IP 시간당 60회(전역 600회) 레이트리밋, 모든 응답 `Cache-Control: no-store`.
- `/a2a` 는 현실의 돈·계약·발송·거래를 실행하지 않는다(`can_execute_reality=false`) — 응답 metadata 와 artifact data 에 매번 명시한다.
- 승인된 1회성 토큰(`aicity_ext_…`) 원문은 응답 1회만, 서버에는 SHA-256 해시만 저장.
- 이 배포 패키지는 **로컬 준비까지**다. 가입·배포 버튼과 awesome-a2a 게시는 대통령이 누른다.

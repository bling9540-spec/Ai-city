# awesome-a2a 재신청용 짧은 코멘트 초안 (2026-12-28)

> 상태: **초안만 작성 · 게시 안 함**. `ai-boost/awesome-a2a` Issue #458 은 운영자(Adrian Vale)가
> "reachable, spec-conformant A2A endpoint (`message/send` or `SendMessage` returning proper Task/Message objects)
> declared in its Agent Card" 가 생기면 재검토하겠다고 하며 닫았다.
> 게시 전에 실제 배포(Live) + `bash deploy/smoke_a2a.sh https://<BASE_URL>` 전 항목 통과를 확인하고,
> `<BASE_URL>` 을 실제 서비스 주소(예: `ai-city-gateway.onrender.com`)로 바꾼다.
> 게시 위치: 운영자 안내대로 새 이슈(본문에 #458 참조) 또는 닫힌 #458 의 코멘트.

## 그대로 복사할 코멘트 (EN)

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

## 게시 전 체크리스트
- [ ] `curl -s https://<BASE_URL>/healthz` → `status: ok`
- [ ] `curl -s https://<BASE_URL>/.well-known/agent.json` → `url` 이 정확히 `https://<BASE_URL>/a2a`
- [ ] `bash deploy/smoke_a2a.sh https://<BASE_URL>` → `OK`
- [ ] 문구가 실제 응답과 일치하는지 확인 (과장·미구현 기능 언급 없음)
- [ ] GitHub Pages(`bling9540-spec.github.io` 의 `ai-city/`) 안내판도 "접수 OPEN" 상태로 갱신했는지 (선택)

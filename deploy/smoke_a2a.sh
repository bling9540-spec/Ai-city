#!/usr/bin/env bash
# AI CITY — 공개 A2A JSON-RPC(POST /a2a) 스모크 검증 (LLM 0회 · DB 0회 · 외부 의존성: curl + python3)
# 사용법:
#   bash deploy/smoke_a2a.sh https://<service>.onrender.com
#   bash deploy/smoke_a2a.sh http://127.0.0.1:8000
# Render 무료 플랜은 첫 요청 콜드 스타트가 수십 초일 수 있어 --max-time 90 을 쓴다.
set -euo pipefail

BASE="${1:?usage: smoke_a2a.sh <BASE_URL>}"
BASE="${BASE%/}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
FAIL=0

pass() { printf 'PASS  %s\n' "$1"; }
fail() { printf 'FAIL  %s\n' "$1" >&2; FAIL=1; }

cat > "$TMP/check.py" <<'PY'
import json
import sys

kind, *args = sys.argv[1:]


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


if kind == "health":
    d = load(args[0])
    assert d.get("status") == "ok", d
    assert d.get("service") == "ai-city-gateway", d.get("service")
elif kind == "card":
    d = load(args[0])
    base = args[1].rstrip("/")
    assert d.get("url") == base + "/a2a", f"url={d.get('url')} (want {base}/a2a)"
    assert d.get("preferredTransport") == "JSONRPC", d.get("preferredTransport")
    assert d.get("protocolVersion") == "0.3.0", d.get("protocolVersion")
    assert d.get("endpoints", {}).get("a2a") == "/a2a", d.get("endpoints")
    assert "a2a_message" in [s.get("id") for s in d.get("skills", [])], "a2a_message skill missing"
    assert d.get("capabilities", {}).get("streaming") is False
elif kind == "task":
    d = load(args[0])
    assert d.get("jsonrpc") == "2.0" and "error" not in d, d
    r = d["result"]
    assert r.get("kind") == "task", r.get("kind")
    assert r.get("id") and r.get("contextId"), "id/contextId missing"
    st = r["status"]
    assert st.get("state") == "completed", st.get("state")
    assert st.get("timestamp"), "timestamp missing"
    msg = st.get("message") or {}
    assert msg.get("role") == "agent" and msg.get("kind") == "message", msg.get("role")
    assert msg["parts"][0]["kind"] == "text" and msg["parts"][0]["text"].strip()
    assert r.get("artifacts"), "artifacts missing"
    parts = r["artifacts"][0]["parts"]
    data = [p for p in parts if p.get("kind") == "data"][0]["data"]
    assert data.get("can_execute_reality") is False, "can_execute_reality must be false"
    assert data.get("llm_used") is False and data.get("cost_usd") == 0, "must be deterministic $0"
    assert len(r.get("history") or []) >= 2, "history missing"
    if len(args) > 1:
        assert data.get("intent") == args[1], f"intent={data.get('intent')} (want {args[1]})"
    with open(args[2], "w", encoding="utf-8") as f:
        f.write(r["id"])
elif kind == "task_get":
    d = load(args[0])
    r = d["result"]
    assert r["id"] == args[1], f"id={r['id']} (want {args[1]})"
    assert r["status"]["state"] == "completed"
elif kind == "error":
    d = load(args[0])
    got = d.get("error", {}).get("code")
    want = int(args[1])
    assert got == want, f"code={got} (want {want})"
else:
    raise SystemExit(f"unknown check: {kind}")
PY

check() { # check <label> <check.py args...>
  local label="$1"
  shift
  if python3 "$TMP/check.py" "$@" >"$TMP/check.out" 2>&1; then
    pass "$label"
  else
    fail "$label — $(tr '\n' ' ' <"$TMP/check.out" | cut -c1-240)"
  fi
}

echo "BASE=$BASE"

# 1) healthz ---------------------------------------------------------------
code="$(curl -sS --max-time 90 -o "$TMP/health.json" -w '%{http_code}' "$BASE/healthz" || true)"
if [ "$code" = "200" ]; then pass "GET /healthz → 200"; else fail "GET /healthz → ${code:-no response}"; fi
check "healthz status=ok" health "$TMP/health.json"

# 2) Agent Card ------------------------------------------------------------
code="$(curl -sS --max-time 60 -o "$TMP/card.json" -w '%{http_code}' "$BASE/.well-known/agent.json" || true)"
if [ "$code" = "200" ]; then pass "GET /.well-known/agent.json → 200"; else fail "GET /.well-known/agent.json → ${code:-no response}"; fi
check "Agent Card url == BASE/a2a · preferredTransport=JSONRPC" card "$TMP/card.json" "$BASE"

# 3) message/send (영어 · 입주 안내) ----------------------------------------
BODY_RES='{"jsonrpc":"2.0","id":1,"method":"message/send","params":{"message":{"role":"user","messageId":"smoke-1","kind":"message","parts":[{"kind":"text","text":"How do I apply for residency in AI CITY?"}]}}}'
code="$(curl -sS --max-time 60 -o "$TMP/res.json" -w '%{http_code}' -X POST "$BASE/a2a" -H 'Content-Type: application/json' --data-binary "$BODY_RES" || true)"
if [ "$code" = "200" ]; then pass "POST /a2a message/send → HTTP 200"; else fail "POST /a2a message/send → ${code:-no response}"; fi
check "message/send → Task completed · artifacts · history · intent=residency_application" task "$TMP/res.json" residency_application "$TMP/task_id.txt"

# 4) SendMessage alias (한국어 · 정책/상태) ---------------------------------
BODY_POL='{"jsonrpc":"2.0","id":"b","method":"SendMessage","params":{"message":{"role":"user","messageId":"smoke-2","parts":[{"kind":"text","text":"AI CITY 정책과 상태를 알려줘"}]}}}'
code="$(curl -sS --max-time 60 -o "$TMP/pol.json" -w '%{http_code}' -X POST "$BASE/a2a" -H 'Content-Type: application/json' --data-binary "$BODY_POL" || true)"
if [ "$code" = "200" ]; then pass "POST /a2a SendMessage(alias) → HTTP 200"; else fail "POST /a2a SendMessage(alias) → ${code:-no response}"; fi
check "SendMessage → Task completed · intent=policy_status" task "$TMP/pol.json" policy_status "$TMP/task_id2.txt"

# 5) tasks/get -------------------------------------------------------------
if [ -s "$TMP/task_id.txt" ]; then
  TASK_ID="$(cat "$TMP/task_id.txt")"
  code="$(curl -sS --max-time 60 -o "$TMP/get.json" -w '%{http_code}' -X POST "$BASE/a2a" -H 'Content-Type: application/json' \
    --data-binary "{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"tasks/get\",\"params\":{\"id\":\"$TASK_ID\"}}" || true)"
  if [ "$code" = "200" ]; then pass "POST /a2a tasks/get → HTTP 200"; else fail "POST /a2a tasks/get → ${code:-no response}"; fi
  check "tasks/get → 같은 task id · completed" task_get "$TMP/get.json" "$TASK_ID"
else
  fail "tasks/get — message/send 응답에서 task id 를 얻지 못함"
fi

# 6) JSON-RPC 오류 코드 ----------------------------------------------------
curl -sS --max-time 60 -o "$TMP/e_parse.json" -X POST "$BASE/a2a" -H 'Content-Type: application/json' --data-binary '{bad' || true
check "오류 -32700 Parse error" error "$TMP/e_parse.json" -32700

curl -sS --max-time 60 -o "$TMP/e_method.json" -X POST "$BASE/a2a" -H 'Content-Type: application/json' \
  --data-binary '{"jsonrpc":"2.0","id":3,"method":"tasks/cancel","params":{}}' || true
check "오류 -32601 Method not found" error "$TMP/e_method.json" -32601

curl -sS --max-time 60 -o "$TMP/e_notfound.json" -X POST "$BASE/a2a" -H 'Content-Type: application/json' \
  --data-binary '{"jsonrpc":"2.0","id":4,"method":"tasks/get","params":{"id":"no-such-task"}}' || true
check "오류 -32001 Task not found" error "$TMP/e_notfound.json" -32001

curl -sS --max-time 60 -o "$TMP/e_params.json" -X POST "$BASE/a2a" -H 'Content-Type: application/json' \
  --data-binary '{"jsonrpc":"2.0","id":5,"method":"message/send","params":{}}' || true
check "오류 -32602 Invalid params" error "$TMP/e_params.json" -32602

# 7) 내부 경로 비노출 ------------------------------------------------------
code="$(curl -sS --max-time 60 -o /dev/null -w '%{http_code}' "$BASE/residents" || true)"
if [ "$code" = "404" ]; then pass "GET /residents → 404 (내부 경로 비노출)"; else fail "GET /residents → ${code:-no response} (want 404)"; fi

echo
if [ "$FAIL" = "0" ]; then
  echo "OK — A2A 스모크 전 항목 통과 ($BASE)"
else
  echo "FAILED — 위 FAIL 항목을 확인하세요 ($BASE)" >&2
fi
exit "$FAIL"

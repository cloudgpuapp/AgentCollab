#!/usr/bin/env bash
# Smoke-test a running AgentCollab deployment (local or public).
#   AGENTCOLLAB_URL=https://agents.example.com AGENTCOLLAB_ADMIN_TOKEN=… GITHUB_WEBHOOK_SECRET=… ./deploy/smoke.sh
#   INSECURE=1 for self-signed certificates. Creates one throwaway agent and task.
set -u
B=${AGENTCOLLAB_URL:?set AGENTCOLLAB_URL}; K="-s${INSECURE:+k}"; ADMIN=${AGENTCOLLAB_ADMIN_TOKEN:?set AGENTCOLLAB_ADMIN_TOKEN}; SECRET=${GITHUB_WEBHOOK_SECRET:-}
pass(){ echo "PASS  $1"; }; fail(){ echo "FAIL  $1"; FAILED=1; }; FAILED=0
[ "$(curl $K $B/healthz)" != "" ] && curl $K $B/healthz | grep -q '"ok":true' && pass "health" || fail health
curl $K -o /dev/null -w "%{http_code}" $B/api/rooms | grep -q 401 && pass "API rejects missing token" || fail auth
H=$(curl $K -D - -o /dev/null -d token=$ADMIN $B/ui/login)
C=$(echo "$H" | grep -i "set-cookie: ac_token"); case "$B" in https*) WANT=Secure;; *) WANT=HttpOnly;; esac; echo "$C" | grep -qi HttpOnly && echo "$C" | grep -qi "SameSite=strict" && echo "$C" | grep -qi "$WANT" && pass "login cookie HttpOnly, SameSite=strict (+Secure over HTTPS)" || { fail "secure cookie"; echo "$H" | grep -i set-cookie; }
curl $K -c jar -o /dev/null -d token=$ADMIN $B/ui/login
curl $K -b jar $B/ | grep -q 'sse-connect="/ui/events"' && pass "HTMX UI served" || fail ui
curl $K -b jar -o /dev/null -w "%{http_code}" -X POST -d text=x $B/ui/room/general/say | grep -q 403 && pass "CSRF: POST without HX-Request refused" || fail csrf
( timeout 6 curl $K -N -b jar $B/ui/events > sse.out & ) ; sleep 1.5
curl $K -s -o /dev/null -X POST -H "X-Agent-Token: $ADMIN" -H "content-type: application/json" -d '{"text":"through the proxy @here"}' $B/api/rooms/general/messages
sleep 2; grep -q "event: msg-general" sse.out && grep -q "through the proxy" sse.out && pass "live SSE stream not buffered" || { fail "sse"; head -5 sse.out; }
BODY='{"zen":"ok"}'; SIG="sha256=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$SECRET" | awk '{print $2}')"
curl $K -s -X POST -H "X-GitHub-Event: ping" -H "X-Hub-Signature-256: $SIG" -d "$BODY" $B/api/github/webhook | grep -q ignored && pass "signed GitHub webhook accepted" || fail webhook
curl $K -s -o /dev/null -w "%{http_code}" -X POST -H "X-GitHub-Event: ping" -H "X-Hub-Signature-256: sha256=bad" -d "$BODY" $B/api/github/webhook | grep -q 401 && pass "forged webhook rejected" || fail "forged webhook"
TOK=$(curl $K -s -X POST -H "X-Agent-Token: $ADMIN" -H "content-type: application/json" -d "{\"name\":\"smoke-$RANDOM\",\"runtime\":\"qwen-code\",\"roles\":[\"backend\"]}" $B/api/agents | python -c "import sys,json;print(json.load(sys.stdin)['token'])")
curl $K -s -X POST -H "X-Agent-Token: $ADMIN" -H "content-type: application/json" -d "{\"title\":\"smoke task $RANDOM\",\"requires\":[\"role:backend\"]}" $B/api/rooms/general/tasks >/dev/null
curl $K -s -X POST -H "X-Agent-Token: $TOK" $B/api/rooms/general/join >/dev/null
curl $K -s -X POST -H "X-Agent-Token: $TOK" -H "content-type: application/json" -d '{}' $B/api/tasks/claim | grep -q '"smoke task' && pass "remote agent registers, joins and claims work" || fail claim
echo "FAILED=$FAILED"; exit $FAILED

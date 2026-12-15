# Local API walkthrough

Start `python lab.py serve`. The [interactive reference](http://127.0.0.1:8765/docs) lists schemas; the [HTTP demo](../lab.py) is an executable client. Example below uses Bash/zsh and Python from your activated environment. Do not paste real tokens into tickets.

```bash
base=http://127.0.0.1:8765/api/v1
demo_token=$(curl -fsS -H 'Content-Type: application/json' -d '{"username":"operator","password":"operator123"}' "$base/auth/login" | python -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
auth="Authorization: Bearer $demo_token"
curl -fsS -G -H "$auth" --data-urlencode 'q=数据库连接池耗尽' "$base/knowledge/search"
curl -i -H "$auth" -H 'Content-Type: application/json' -H 'Idempotency-Key: walk-01' -d '{"prompt":"order-service postgres timeout","service_name":"order-service","require_approval":true}' "$base/incidents"
```

Save the returned `id` as `incident` in the terminal. Repeat the last request unchanged: compare IDs. Change only the prompt with the same key: expect 409. A cached create response is a receipt; read current state separately.

```bash
incident=REPLACE_WITH_INCIDENT_ID
curl -fsS -H "$auth" "$base/incidents/$incident"
curl -fsS -H "$auth" "$base/approvals?status=pending"
```

In the UI verify the incident ID and tool name before selecting 批准一次. Alternatively use `POST /api/v1/approvals/{approval_id}/decision` with JSON `{"decision":"approved","remember_scope":"once","reason":"local demo"}` **only on your own simulated request**. After completion:

```bash
curl -fsS -H "$auth" "$base/incidents/$incident/trace"
curl -fsS -H "$auth" "$base/incidents/$incident/artifact"
curl -fsS -H "$auth" "$base/incidents/$incident/audit/verify"
curl -N -H "$auth" -H 'Last-Event-ID: 1' "$base/incidents/$incident/stream"
unset auth demo_token
```

401: missing/expired login. 403: insufficient role. 404: not visible or no artifact yet. 409: idempotency or approval state conflict. 422: invalid schema. 429: slow down according to Retry-After. Use the response trace ID, not the access token, for correlation.

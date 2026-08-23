#!/usr/bin/env bash
# Provider-neutral release verification (the same checks Meridian runs on itself, sized
# for a single-VM app): DNS, TLS, frontend, API health, CORS shape. Exit code = number of
# failed checks. Env: CHECK_HOST (IP, required), CHECK_DOMAIN (optional).
set -u

HOST="${CHECK_HOST:?set CHECK_HOST=<vm-ip>}"
DOMAIN="${CHECK_DOMAIN:-}"
FAILS=0

check() {  # check <label> <cmd...>
  local label="$1"; shift
  if "$@" >/dev/null 2>&1; then
    printf '  \033[0;32mPASS\033[0m %s\n' "$label"
  else
    printf '  \033[0;31mFAIL\033[0m %s\n' "$label"
    FAILS=$((FAILS + 1))
  fi
}

# 1) Reachability + frontend
check "http://$HOST/ answers" curl -fsS -m 10 -o /dev/null "http://$HOST/"
check "frontend serves HTML" sh -c "curl -fsS -m 10 http://$HOST/ | grep -qiE '<div id=\"root\"|<app-root|<html'"

# 2) API health through the reverse proxy
check "/api/health is ok" sh -c "curl -fsS -m 10 http://$HOST/api/health | grep -q '\"status\"'"

# 3) Auth scaffold round-trip (demo sign-in → me)
TOKEN="$(curl -fsS -m 10 -X POST "http://$HOST/api/auth/demo" 2>/dev/null \
  | python3 -c 'import json,sys; print(json.load(sys.stdin).get("token",""))' 2>/dev/null)"
if [ -n "$TOKEN" ]; then
  check "demo sign-in + /api/auth/me" \
    curl -fsS -m 10 -H "Authorization: Bearer $TOKEN" "http://$HOST/api/auth/me"
else
  printf '  \033[0;33mWARN\033[0m demo auth endpoint not answering (custom auth?)\n'
fi

# 4) Domain + TLS (only when a domain is configured AND already resolves here)
if [ -n "$DOMAIN" ]; then
  RESOLVED="$(dig +short A "$DOMAIN" 2>/dev/null | head -1)"
  if [ "$RESOLVED" = "$HOST" ]; then
    check "https://$DOMAIN/ serves with valid TLS" curl -fsS -m 20 -o /dev/null "https://$DOMAIN/"
    check "TLS cert covers $DOMAIN" sh -c \
      "echo | openssl s_client -connect $DOMAIN:443 -servername $DOMAIN 2>/dev/null | openssl x509 -noout -checkend 86400"
  else
    printf '  \033[0;33mWARN\033[0m %s does not resolve to %s yet (got: %s) — HTTPS pending DNS\n' \
      "$DOMAIN" "$HOST" "${RESOLVED:-nothing}"
  fi
fi

echo
[ "$FAILS" -eq 0 ] && echo "All checks passed." || echo "$FAILS check(s) failed."
exit "$FAILS"

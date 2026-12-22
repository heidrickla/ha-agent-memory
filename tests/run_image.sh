#!/bin/bash
# Starts the built image with two clients set up by hand and checks, from outside:
# a token per client is logged once, it authenticates over MCP and REST, a call without
# one is refused, a restart keeps the token without logging a new one, and the HEALTHCHECK passes.
# No token is printed.
set -euo pipefail
image=${1:?usage: run_image.sh <image> [platform]}
platform=${2:-}
name=agent-memory-test-$$
data=$(mktemp -d)
port=18765
cleanup() {
  docker rm -f "$name" > /dev/null 2>&1 || true
  rm -rf "$data"
}
trap cleanup EXIT
fail() {
  echo "FAIL $*"
  exit 1
}
grep -qx '  clients: \[\]' "$(dirname "$0")/../agent_memory/config.yaml" || fail "a fresh install lists no client, so it logs no token"
# Two clients set up by hand, which are given their tokens in the log.
scopes='"scopes": ["read", "write", "delete"]'
echo "{\"clients\": [{\"name\": \"claude-code\", $scopes}, {\"name\": \"codex\", $scopes}], \"project_links\": [], \"namespace_renames\": []}" > "$data/options.json"
wait_ready() {
  for _ in $(seq 1 60); do
    docker exec "$name" python3 /tmp/agent-memory-check-image.py > /dev/null 2>&1 && return 0
    sleep 1
  done
  fail "the unprivileged server did not become ready within 60 s"
}
docker run -d --name "$name" ${platform:+--platform "$platform"} -v "$data:/data" -p "127.0.0.1:$port:8765" "$image" > /dev/null
docker cp "$(dirname "$0")/check_image.py" "$name:/tmp/agent-memory-check-image.py"
wait_ready
logs=$(docker logs "$name" 2>&1)
[ "$(grep -c 'new token, shown once' <<< "$logs")" = 2 ] || fail "two new tokens logged on first start"
token=$(sed -nE "s/.*client 'claude-code': new token, shown once: ([A-Za-z0-9_-]+)$/\1/p" <<< "$logs")
echo "claude-code token logged, ${#token} characters"
[ "${#token}" -ge 40 ] || fail "a token of at least 40 characters"
grep -q "claude mcp add --scope user --transport http agent-memory" <<< "$logs" || fail "the Claude Code command is logged"
grep -q 'bearer_token_env_var = "AGENT_MEMORY_TOKEN"' <<< "$logs" || fail "the Codex setting is logged"
version=$(curl -fsS "http://127.0.0.1:$port/health" | python3 -c 'import json,sys; print(json.load(sys.stdin)["version"])')
grep -qx "version: \"$version\"" "$(dirname "$0")/../agent_memory/config.yaml" || fail "/health version $version matches config.yaml"
echo "health version $version"
mcp() {
  curl -sS -o "$data/reply.json" -w '%{http_code}' -H 'Content-Type: application/json' ${1:+-H "Authorization: Bearer $1"} \
    -d "$2" "http://127.0.0.1:$port/mcp"
}
[ "$(mcp "" '{"jsonrpc":"2.0","id":1,"method":"tools/list"}')" = 401 ] || fail "a call without a token is refused"
[ "$(mcp "$token" '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}')" = 200 ] || fail "initialize with the token"
grep -q "\"version\": \"$version\"" "$data/reply.json" || fail "serverInfo carries the version"
store='{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"memory_store","arguments":{"namespace":"github/octo/tools","type":"constraint","title":"Image check","content":"The image stores and finds a record."}}}'
[ "$(mcp "$token" "$store")" = 200 ] || fail "memory_store with the token"
grep -q '"agent\\": \\"claude-code\\"' "$data/reply.json" || fail "the record names the client as its writer"
check_record() {
  local code
  code=$(curl -sS -o "$data/boot.json" -w '%{http_code}' -H "Authorization: Bearer $token" "http://127.0.0.1:$port/api/bootstrap?namespace=github/octo/tools")
  [ "$code" = 200 ] || fail "REST bootstrap answers with the token"
  grep -q "Image check" "$data/boot.json" || fail "REST bootstrap returns the stored record"
}
check_record
[ "$(stat -c %a "$data/client_tokens.json")" = 600 ] || fail "client_tokens.json is mode 600"
printf '%s' "$token" | docker exec -i "$name" python3 -c 'import sys; from pathlib import Path; assert sys.stdin.buffer.read() not in Path("/data/client_tokens.json").read_bytes()' || fail "the token itself is not kept"
echo "first start: tokens logged, MCP and REST answer with the token, refused without"
docker restart "$name" > /dev/null
wait_ready
[ "$(docker logs "$name" 2>&1 | grep -c 'new token, shown once')" = 2 ] || fail "a restart logs no new token"
[ "$(mcp "$token" '{"jsonrpc":"2.0","id":3,"method":"tools/list"}')" = 200 ] || fail "the token still works after a restart"
check_record
echo "restart: the existing token and record are retained"
# The installer a computer fetches: it runs, and without a code from the page it gets nothing.
url="http://127.0.0.1:$port"
home=$(mktemp -d)
curl -fsS -o "$home/connect.pyz" "$url/connect.pyz" || fail "the image serves the installer"
curl -fsS "$url/connect?code=0123456789abcdef0123" | grep -qx main || fail "the image serves the script"
mkdir "$home/.codex"
if HOME="$home" CODEX_HOME="$home/.codex" CONNECT_YES=1 python3 -I "$home/connect.pyz" connect "$url" 0123456789abcdef0123 > "$home/out"; then fail "a made-up code connects nothing"; fi
grep -q "already used or is too old" "$home/out" || fail "the installer says why"
[ -z "$(ls -A "$home/.codex")" ] || fail "a refused computer is left as it was"
rm -rf "$home"
echo "connect: the installer runs, a made-up code is refused"
health=""
for _ in $(seq 1 90); do
  health=$(docker inspect --format '{{.State.Health.Status}}' "$name")
  [ "$health" = healthy ] && break
  sleep 1
done
[ "$health" = healthy ] || fail "the image's HEALTHCHECK reports healthy (got $health)"
echo "HEALTHCHECK: healthy"
echo "image test passed"

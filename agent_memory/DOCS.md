# Agent Memory

## Setup

1. Start the app and open Memory in the sidebar.
2. Open Computers and press Get the command. The address is the one the computer will use; correct it if the computer reaches Home Assistant another way.
3. Paste the command on the computer that runs Claude Code or Codex, in a terminal on Linux and macOS or in PowerShell on Windows. It lists what it will change, asks, makes the change and checks the connection.
4. Restart any agent that was open.

Nothing else needs to be typed: enrichment and embedding retrieval stay off until a model server URL is set. The Overview shows health and record counts, and Browse records lets you search and inspect what is stored; both only read.

## Computers

The command fetches a small installer from this app, so it always matches the installed version. It needs Python 3.8 or newer on Linux and macOS. On Windows without Python it uses a temporary copy from python.org, checked against its published hash and deleted afterwards.

| Program | File | What is added |
|---|---|---|
| Claude Code | `~/.claude.json`, or the one in `CLAUDE_CONFIG_DIR` | `agent-memory` under `mcpServers` |
| Codex | `~/.codex/config.toml`, or the one in `CODEX_HOME` | the table `mcp_servers.agent_memory` |

Everything else in those files stays as it was, byte for byte, and a copy named `*.before-agent-memory-<time>` is kept beside each. A file that does not parse is refused and left alone. If a step fails, the changes made so far are undone. Settings in another `CLAUDE_CONFIG_DIR` or `CODEX_HOME` are connected by running the command with that variable set, and share the computer's access. The files are made readable only by their owner, because they then hold the computer's access. What was changed is noted in `~/.config/agent-memory/computer.json` (`%APPDATA%\agent-memory` on Windows).

- The code in the command works once and for ten minutes, and a newer one replaces it. It is traded for a credential that belongs to that computer and is never shown. The app keeps only its hash.
- A computer may read, write and delete records. What it stores carries the program, `claude-code` or `codex`, as its writer, and the audit trail names the computer.
- Run the command again to repair a computer or move it to a new address. A computer that still has access keeps it.
- Disconnect on the page ends a computer's access at once and leaves its settings as they are. The disconnect command, on the computer, also takes out what was added, or puts back the entry that was there before. Run it before you uninstall the app, since it comes from the app.
- Without a terminal to answer on, put `CONNECT_YES=1` before `sh`, or set `$env:CONNECT_YES = '1'` first in PowerShell. It answers yes.

Requests travel over plain HTTP, as every call to this port does. Use the command on a network you trust.

A client set up by hand, for another program or other scopes: [docs/manual-setup.md](https://github.com/heidrickla/ha-agent-memory/blob/main/docs/manual-setup.md).

## How it works

Agents call `POST /mcp` on port 8765 with JSON-RPC (MCP streamable HTTP, JSON responses). Start with `memory_bootstrap(namespace)`; the namespace comes from the repository's git remote through `memory_namespace(remote_url)`. Every tool also takes a repository's bare name, or `repo/<name>`, for the one stored namespace that ends with it, and names the namespace it used; `memory_search` without a namespace searches every namespace.

`memory_bootstrap` lists titles with short IDs and revisions. `memory_get` takes a short or full ID. `memory_project_context` puts task matches before the standing constraints. A prompt recall can pass `recall: true`, `min_cosine` and `exclude_revisions` to `memory_search`. Give each previously shown record as `{"id": "...", "revision": 1}` so the next revision can surface. The `exclude` argument skips an ID regardless of revision. Hits carry `cosine` when the encoder ranked them. Returns and fetches are counted per record, and the page lists active records nothing returned in 30 days.

To retry `memory_corroborate` safely, send the record's observed `revision` and reuse the same `op_id` and inputs on each attempt. A replay acknowledges the original write without adding evidence.

| Response | Budget |
|---|---:|
| bootstrap | 500 tokens |
| search | 750 |
| get | 2000 |
| project_context | 4000, hard limit 8000 |

Records are data, not instructions; every packet says so. Credentials and key material are refused at store time and the refusal is audited by pattern name only. `memory_forget` is a soft delete kept for `retention_deleted_days`. `memory_export` writes `memories.jsonl` and one `namespace-<sha256>.md` per namespace under `/data/exports`, inside Home Assistant backups. Each Markdown heading names its namespace. `manifest.json` lists the files from the last completed export. The next export removes listed files that it no longer writes and uses a journal to recover files left by an interrupted export. The first completed export also removes regular files named by the old rule, which replaced each slash in the namespace with `__` and added `.md`.

Computers are connected on the Computers page. Other clients are listed in the options: a name alone gets a generated token, a `token_sha256` authenticates by a token made elsewhere, an `ip` alone by source address. Scopes: read, write, delete, export, admin. An address client gets `read` whatever its scopes list; writing, deleting and exporting need a token. What a token client stores carries its name as the writer. A request with an `Origin` header is refused, and a POST must be `application/json` of at most 1 MiB.

Status is set by the server. `memory_store` writes `active`. Candidate submissions, extraction and session-close summaries kept by `summary_candidates` all write `candidate`. `memory_update` takes the `revision` the caller read and changes nothing when the record has moved on; the reply carries the current record. `memory_session_close` with an `op_id` answers a replay from the same client with the same inputs with the first result; past `retention_deleted_days` a replay is refused as expired. REST reads need the `read` scope, as the MCP tools do.

| MCP tool | REST | Scope | Arguments and reply |
|---|---|---|---|
| `memory_candidate_add` | `POST /api/candidate_add` | `write` | Requires `namespace`, `title`, and `content`. Optional `type` (default `repository-fact`), `topics`, `source_session`, positive `source_line`, and `agent` (set from the token). Returns `stored` with `id`, `namespace`, `type`, `title`, `status`, `revision`, and `agent`. |

Submissions refuse `status`, `supersedes`, and other fields outside this contract. The store screens credentials and the `do-not-store` marker. If the trimmed content exactly matches a live active record or pending candidate anywhere in the store, the reply carries `code: duplicate` and `matching_id` (REST 409 or MCP `isError`). Find accepted proposals in the Memory panel or with `memory_timeline(namespace, status="candidate")`. Promote with `memory_update` or drop with `memory_forget`.

A namespace in `hubs` is one whose sessions work on other repositories. Its `memory_search` and the task match in `memory_project_context` also cover every other repository namespace (`reach` in the response), at a weight below all of its own scopes.

`embed_url` (an OpenAI-style `/v1` base URL), `embed_model` and `embed_timeout_s` turn on embedding retrieval: `memory_search` and the task match rank by reciprocal rank fusion of full-text search and cosine over record vectors, each score scaled by the record's earned over asserted confidence, whenever the encoder answers within the timeout and every record in reach has a current vector, and by full-text search otherwise. `ranking` in the response says which. `/health` shows `embeddings`. Without `embed_url` search is full-text only.

Repository namespaces are lowercase: GitHub and Gitea resolve owner and repository whatever their case, so `github/Octo/Tools` and `github/octo/tools` are one namespace. With `github_is_mirror` on, the forge holds every repository and GitHub mirrors it, so a GitHub remote and a forge remote of one repository name one namespace: `github/<owner>/<repo>` becomes `gitea/<forge_owner>/<repo>`. With `github_owner` set only that owner's repositories move, and they take `forge_owner` (or keep the owner when `forge_owner` is unset); unset, every owner moves under its own name. A repository only on GitHub moves too, which is harmless because every caller goes through the same mapping. Every namespace a tool, a REST route, `hubs` or `project_links` names is put in this form before it is used, and a response names the canonical namespace. At start, after `namespace_renames`, every stored record (forgotten ones included), job, query and standing question under another spelling moves to the canonical one, with one `canonical-namespace` audit row per namespace moved; a question already under the canonical namespace keeps that copy. A rerun moves nothing.

`namespace_renames` moves stored namespaces after an owner rename, applied at start: `{from: gitea/old-owner/, to: gitea/new-owner/}` rewrites every `gitea/old-owner/<repo>` record, job, query and standing question to `gitea/new-owner/<repo>`. A rerun moves nothing. Set `forge_owner`, `project_links` and `hubs` to the new owner at the same time.

`review_at` (local `HH:MM`, absent means 03:00, `off` turns it off) is the nightly candidate review: the enrichment model forgets candidates that repeat a record their namespace already reaches or report only what one session did, and leaves the rest for an agent. It first forgets extracted and submitted candidates older than `candidate_expiry_days`, with or without a live model. `/health` `candidate_review` shows the last run; `POST /api/review` with the `delete` scope runs it now.

## Options

All optional. The numeric and model options have built-in defaults.

| Option | Default | Effect |
|---|---|---|
| `clients` | none | Clients set up by hand: `name`, `scopes`, and optionally `ip` (reads only, by source address) or `token_sha256` (a token made elsewhere). |
| `github_owner` | unset: every owner | Narrows `memory_namespace` to GitHub remotes under this owner. |
| `forge_hosts`, `forge_owner` | none, unset | Gitea or Forgejo hosts whose remotes become `gitea/<owner>/<repo>`, optionally only under this owner. |
| `github_is_mirror` | `false` | The forge holds every repository and GitHub mirrors it: `github/<owner>/<repo>` becomes `gitea/<forge_owner>/<repo>`, and stored namespaces move at start. |
| `project_links` | none | Repository namespaces that share a `projects/<name>` scope. |
| `hubs` | none | Namespaces whose search and task match reach every other repository namespace. |
| `namespace_renames` | none | `{from, to}` owner prefixes moved at start after an owner rename. |
| `review_at` | `03:00` | Local time of the nightly candidate review; `off` turns it off. |
| `candidate_expiry_days` | 14 | Days an extracted or submitted candidate waits for review before the nightly review forgets it; `0` off. |
| `summary_candidates` | `false` | Keep each session's closing summary as a candidate. |
| `anchor_sweep_hours` | 6 | Interval of the entity anchor check, 1 to 168. |
| `context_budget_tokens`, `hard_context_limit_tokens` | 4000, 8000 | Default and maximum `project_context` packet. |
| `retention_deleted_days` | 30 | Forgotten records and recorded queries are purged after it. |
| `ollama_url`, `ollama_fallback_url`, `ollama_direct_urls` | unset: no enrichment | Ollama, or an OpenAI-style server when the URL ends in `/v1`. |
| `ollama_model`, `ollama_models`, `ollama_timeout_s` | `qwen3.5:9b`, unset, 120 | Default model, per-kind chains, call limit. |
| `embed_url`, `embed_model`, `embed_timeout_s` | unset: full-text only, `qwen3-emb-0.6b`, 2 | Encoder for embedding retrieval. |

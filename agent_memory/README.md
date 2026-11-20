# Agent Memory

One shared, bounded memory for Claude Code, Codex and other MCP agents, served from Home Assistant: SQLite full-text search, optional embedding ranking and local-model enrichment, and a dark sidebar panel. It starts with nothing typed: a token for each default client is generated on first start and shown once in the log with the command that uses it. See the Documentation tab.

| MCP tool | REST | Purpose |
|---|---|---|
| `memory_candidate_add` | `POST /api/candidate_add` | Propose a screened record for nightly review with the `write` scope. Exact duplicates return the matching ID. |

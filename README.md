# Agent Memory for Home Assistant

Agent Memory gives Claude Code, Codex and other MCP clients a shared store for decisions, requirements and troubleshooting across sessions.

![The Agent Memory overview with health, record counts and model status](docs/images/agent-memory-overview-review.png)

## Install

[![Add the repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fheidrickla%2Fha-agent-memory)
[![Open the add-on in Home Assistant](https://my.home-assistant.io/badges/supervisor_addon.svg)](https://my.home-assistant.io/redirect/supervisor_addon/?addon=d6a204a0_agent_memory&repository_url=https%3A%2F%2Fgithub.com%2Fheidrickla%2Fha-agent-memory)

Add the repository with the first button, then open, install and start Agent Memory with the second. You can also add `https://github.com/heidrickla/ha-agent-memory` in the app store's Repositories menu.

| Requirement | What to use |
|---|---|
| Home Assistant | Home Assistant OS or Supervised on amd64 or aarch64 |
| Agent | An MCP client that supports streamable HTTP |
| Network | The client can reach your Home Assistant host on the app's published port, 8765 by default |
| Optional | An Ollama or OpenAI-compatible model server for enrichment, and an OpenAI-compatible encoder for semantic search |

## Connect a client

On first start, the Log tab shows a token once for each default client, `claude-code` and `codex`. Use the token for the client you are configuring.

- Claude Code. Run the command shown in the log, using the address you reach Home Assistant at.
- Codex. Set the `AGENT_MEMORY_TOKEN` environment variable to the Codex token. Add the following to `~/.codex/config.toml` and restart Codex.

```toml
[mcp_servers.agent_memory]
url = "http://homeassistant.local:8765/mcp"
bearer_token_env_var = "AGENT_MEMORY_TOKEN"
```

Replace `homeassistant.local` with the name or address the agent can reach. If you mapped port 8765 to another port under Network, use that port in the URL. Check the service from the same client host.

```sh
curl http://homeassistant.local:8765/health
```

A ready store returns `"status":"ok"` and `"ready":true`. If the client cannot connect, compare its host and port with the Network tab. The Memory sidebar panel lists configured clients and their setup commands.

## Example

Open an agent session in a repository and ask it to use Agent Memory before changing a feature. Have it look up the Git remote with `memory_namespace` and pass the resulting namespace to `memory_project_context` with the task. The response gives the most relevant records first and explains why each was included. Use `memory_get` with a returned record ID to read the complete record. If the new work settles a decision future sessions will need, save it with `memory_store` in the same namespace.

## What you get

- Repository, shared project, topic and global scopes. GitHub and Forge namespaces can map together when GitHub mirrors the Forge. Hubs can search across repositories.
- Full-text search on SQLite and optional semantic ranking. Bootstrap lists record titles and short IDs. Task context returns a bounded packet, while standing questions keep a sourced answer available for reuse.
- Scoped client access, revision-checked writes, supersession and an audit trail. Evidence and anchor checks record when a source supports a claim or stops resolving. Exports stay with the app's data.
- Candidate submission and review, optional extraction from session notes, and optional model-assisted review and standing answers. Review the candidate queue before promoting an item to active memory.
- A read-only Home Assistant panel with service health, model status, maintenance, namespaces, recent activity and a record browser. Search, filter and inspect a record's revision and provenance in the sidebar.

![The Memory record browser showing sample records and selected-record provenance](docs/images/agent-memory-browser-review.png)

## Documentation

- [Client setup and app options](agent_memory/DOCS.md)
- [How agents share memory](docs/shared-memory.md)
- [API, records and model routing reference](docs/reference.md)
- [Development and checks](docs/development.md)
- [License](LICENSE)

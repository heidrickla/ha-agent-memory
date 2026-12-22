# Agent Memory for Home Assistant

Agent Memory gives Claude Code, Codex and other MCP clients a shared store for decisions, requirements and troubleshooting across sessions.

![The Agent Memory overview with health, record counts and model status](docs/images/agent-memory-overview.png)

## Install

[![Add the repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fheidrickla%2Fha-agent-memory)
[![Open the add-on in Home Assistant](https://my.home-assistant.io/badges/supervisor_addon.svg)](https://my.home-assistant.io/redirect/supervisor_addon/?addon=d6a204a0_agent_memory&repository_url=https%3A%2F%2Fgithub.com%2Fheidrickla%2Fha-agent-memory)

Add the repository with the first button, then open, install and start Agent Memory with the second. You can also add `https://github.com/heidrickla/ha-agent-memory` in the app store's Repositories menu.

| Requirement | What to use |
|---|---|
| Home Assistant | Home Assistant OS or Supervised on amd64 or aarch64 |
| Agent | Claude Code or Codex, or another MCP client that supports streamable HTTP |
| Network | The client can reach your Home Assistant host on the app's published port, 8765 by default |
| Optional | An Ollama or OpenAI-compatible model server for enrichment, and an OpenAI-compatible encoder for semantic search |

## Connect a computer

1. Open Memory in the sidebar, then Computers, and press Get the command.
2. Paste the command on the computer that runs Claude Code or Codex. There is one for Linux and macOS and one for PowerShell on Windows.
3. Read what it will change and press Enter. It adds the server to the settings of each program it finds and tests the connection.

It ends with a line for each program, such as `Claude Code: connected, 19 memory tools`. Restart any agent that was open.

![The Computers page with the commands to connect a computer and the computers connected so far](docs/images/agent-memory-computers.png)

The Computers page lists each computer with the time it was last seen, and Disconnect there ends its access at once. A command works once, for ten minutes; get a new one to repair a computer. To take everything out again, run the disconnect command from the same page. Linux and macOS need Python 3.8 or newer.

If the command cannot reach the app, check the address on the Computers page and the port under Network on the app's Configuration tab, then try `curl http://homeassistant.local:8765/health` from that computer. A ready store answers with `"ready":true`.

Another MCP client, or a setup without the command, is described in [Set a client up by hand](docs/manual-setup.md).

## Example

Open an agent session in a repository and ask it to use Agent Memory before changing a feature. Have it look up the Git remote with `memory_namespace` and pass the resulting namespace to `memory_project_context` with the task. The response gives the most relevant records first and explains why each was included. Use `memory_get` with a returned record ID to read the complete record. If the new work settles a decision future sessions will need, save it with `memory_store` in the same namespace.

## What you get

- Repository, shared project, topic and global scopes. GitHub and Forge namespaces can map together when GitHub mirrors the Forge. Hubs can search across repositories.
- Full-text search on SQLite and optional semantic ranking. Bootstrap lists record titles and short IDs. Task context returns a bounded packet, and a later search can skip the record revisions an agent has already seen. Standing questions keep a sourced answer available for reuse.
- A credential for each computer that can be ended alone, scoped client access, revision-checked writes, supersession and an audit trail. Text that looks like a password, token or key is refused before it is stored.
- Evidence for and against each record, safe to send again after a lost reply. An anchor ties a record to a Home Assistant entity, and a regular check notes when that entity is gone.
- The same tools over REST, and exports as JSON lines and Markdown that Home Assistant backups include.
- Candidate submission and review, optional extraction from session notes, and optional model-assisted review and standing answers. Review the candidate queue before promoting an item to active memory.
- A Home Assistant panel with service health, model status, maintenance, namespaces, recent activity, unused records and a record browser, in dark, light or Home Assistant's own theme. Search, filter and inspect a record's revision and provenance in the sidebar.

![The Memory record browser showing sample records and selected-record provenance](docs/images/agent-memory-browser.png)

## Documentation

- [App options and how it works](agent_memory/DOCS.md)
- [Set a client up by hand](docs/manual-setup.md)
- [How agents share memory](docs/shared-memory.md)
- [API, records and model routing reference](docs/reference.md)
- [Development and checks](docs/development.md)
- [License](LICENSE)

# Set a client up by hand

The command on the Computers page does this for Claude Code and Codex ([README](../README.md#connect-a-computer)). Do it by hand for another MCP client, for other scopes, or where the command cannot run.

1. On the app's Configuration tab add a client with a name and its scopes, and restart the app. Its token appears once in the Log tab, with the commands below filled in except for Home Assistant's address.
2. Claude Code: `claude mcp add --scope user --transport http agent-memory http://<home-assistant-host>:8765/mcp --header 'Authorization: Bearer <token>'`.
3. Codex: set the `AGENT_MEMORY_TOKEN` environment variable to the token, add this to `~/.codex/config.toml` and restart Codex.

```toml
[mcp_servers.agent_memory]
url = "http://homeassistant.local:8765/mcp"
bearer_token_env_var = "AGENT_MEMORY_TOKEN"
```

Any other client needs the same address and an `Authorization: Bearer <token>` header. If port 8765 is mapped to another port under Network, use that port.

To replace a token, remove the client, restart, add it back and restart. Clients in the options are ended there, not on the Computers page.

Up to version 0.28 the app came with two such clients, `claude-code` and `codex`. If you never changed that option, their tokens keep working after the update and are listed on the Computers page as set up by hand, where each can be disconnected. Running the command on such a computer replaces the entry made by hand with that computer's own access, and the disconnect command puts the earlier entry back.

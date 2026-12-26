# slack-self-mcp

A single-tool MCP server that sends a Slack DM to **only** the authenticated caller.

```text
tools/list → slack_message_self
tools/call → auth.test → chat.postMessage(channel=<own user_id>)
```

The caller cannot choose a recipient. The tool accepts one argument, `message`.

## Credential flow

LiteLLM owns the Slack OAuth grant. It stores the per-user Slack token and injects it as
`Authorization: Bearer <token>` on every MCP request to this server. This server stores no
credential and needs no Slack client secret.

```text
LiteLLM (OAuth client, token store)
  → Authorization: Bearer <slack user token>
    → slack-self-mcp
      → Slack Web API
```

## LiteLLM configuration

```yaml
mcp_servers:
  slack_self:
    transport: http
    url: http://slack-self-mcp.internal:8000/mcp
    auth_type: oauth2
    oauth2_flow: authorization_code
    issuer: https://mcp.slack.com
    client_id: os.environ/SLACK_CLIENT_ID
    client_secret: os.environ/SLACK_CLIENT_SECRET
    scopes:
      - chat:write
      - im:write
      - users:read
    available_on_public_internet: false
    allow_all_keys: false
```

Pinning `issuer` makes LiteLLM anchor on Slack's RFC 8414 metadata, so this server never has
to publish OAuth metadata. Users authorize Slack once per server entry; a separate entry from
the official Slack MCP server means a second authorization.

Gating uses the standard MCP mechanisms: `allowed_tools`, `mcp_tool_permissions`, and
`mcp_toolsets`.

## Channel posting

LiteLLM allows four write tools from Slack's MCP server: `slack_send_message`,
`slack_send_message_draft`, `slack_schedule_message`, and `slack_add_reaction`. They act as the
signed-in user, through the `chat:write` and `reactions:write` user scopes in
`config/mcp-servers.yml`. File results in `slack_search_public` use `search:read.files`.

The channel allowlist applies to writes exactly as to reads. A write must name an allowlisted
channel, or it is refused before reaching Slack. That rules out:

- DMs: a user ID (`U…`) or DM ID (`D…`) is never on the allowlist;
- channels outside `channels.txt`;
- any call that names no channel.

A call may name a channel by ID or by its name in `channels.txt`; either way the proxy forwards
the listed ID. Slack resolves names when the call runs, so a renamed channel's old name could
otherwise reach a different, unlisted channel. Each name in `channels.txt` must therefore
belong to exactly one channel ID.

The proxy does not post to a channel the user cannot already post to; Slack's own permissions
still apply. Requested scopes exclude DM and group-DM access, private-channel history, new
conversations, canvases, lists, and file uploads. Users who authorized Slack before a scope
was added must reconnect Slack in LiteLLM to grant it.

## Build and run

`buildmcp.sh` (invoked by `deploy.sh`) packages locked Linux artifacts for each deployed image
architecture, and `aven.Dockerfile` copies the matching artifact into the LiteLLM image:

```bash
./buildmcp.sh
# .mcp-build/slack-mcp/{amd64,arm64}/site-packages/{slack_self_mcp,uvicorn,...}
# .mcp-build/figma-mcp/{dist,node_modules} (shared by both architectures)
```

Building requires `uv`, Node.js 20.20 or later, and Corepack. The production image supplies
Python and Node.js runtimes for the packaged servers.

The dependency trees are relocatable, not virtual environments. Each tree contains native
extensions compiled for its target Linux architecture and is run with the consuming image's
interpreter and `PYTHONPATH`:

```bash
PYTHONPATH=/app/mcp/slack-mcp/site-packages \
  python3 -m uvicorn slack_self_mcp.mcp_server:app --host 0.0.0.0 --port 8000
```

The image also starts Figma MCP on `127.0.0.1:3333` with image downloads disabled. Set
`FIGMA_OAUTH_CLIENT_ID`, `FIGMA_OAUTH_CLIENT_SECRET`, and `PROXY_BASE_URL` in the deployment;
register `<PROXY_BASE_URL>/callback` with the Figma OAuth app and grant it `file_content:read`.
LiteLLM stores each user's OAuth token and forwards it to the local Figma process.

Requires Python >= 3.12 in the consuming image. In the LiteLLM image that means running it as
its own process with a command override, since the image entrypoint starts the proxy.

For local development, run straight from the source tree:

```bash
uv run --with mcp --with httpx --with starlette --with uvicorn \
  uvicorn slack_self_mcp.server:app --host 127.0.0.1 --port 8099
```

Endpoints:

```text
GET  /health → {"status": "ok"}
POST /mcp    → MCP streamable HTTP
```

`tools/list` is unauthenticated so clients can enumerate before holding a credential. `tools/call` fails closed when no bearer token was forwarded.

## Behavior

- Missing or blank `message` → `isError` result, no Slack call
- No forwarded token → `isError` result, no Slack call
- Slack token error (`invalid_auth`, `token_revoked`, ...) → `isError` result naming the code
- Success → JSON `{"message_link": ..., "message_context": {"message_ts": ..., "channel_id": ...}}`

The token is never logged and never returned in a tool result.

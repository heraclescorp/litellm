ARG LITELLM_BASE_IMAGE=litellm-base:local
FROM ${LITELLM_BASE_IMAGE}

ARG MCP_HOME=/app/mcp
ARG TARGETARCH

COPY --chown=65534:0 .mcp-build/slack-mcp/${TARGETARCH}/ ${MCP_HOME}/slack-mcp/
COPY --chown=65534:0 .mcp-build/google-all-mcp/${TARGETARCH}/ ${MCP_HOME}/google-all-mcp/
COPY --chown=65534:0 .mcp-build/figma-mcp/ ${MCP_HOME}/figma-mcp/
COPY --chown=65534:0 config/mcp-servers.yml ${MCP_HOME}/mcp-servers.yml
COPY --chown=65534:0 mcp-servers/slack-mcp/channels.txt ${MCP_HOME}/channels.txt
COPY --chown=65534:0 docker/merge_and_start.py /app/docker/merge_and_start.py
COPY --chown=65534:0 docker/start_with_mcp.py /app/docker/start_with_mcp.py
# The bundled Slack MCP server proxies Slack's official MCP server, restricted to channels.txt
ENV SLACK_MCP_UPSTREAM_URL=https://mcp.slack.com/mcp \
    SLACK_MCP_CHANNELS_FILE=${MCP_HOME}/channels.txt \
    SLACK_MCP_SEARCH_TOOLS=slack_search_public \
    SLACK_MCP_ALLOWED_WITHOUT_CHANNEL=slack_read_file,slack_search_users
RUN PYTHONPATH=${MCP_HOME}/slack-mcp/site-packages python -c "from slack_self_mcp.mcp_server import app; assert app is not None"
RUN cd ${MCP_HOME}/google-all-mcp/site-packages && PYTHONPATH=. MCP_ENABLE_OAUTH21=true EXTERNAL_OAUTH21_PROVIDER=true WORKSPACE_MCP_STATELESS_MODE=true python -c "import main, gmail.gmail_tools, gdrive.drive_tools, gcalendar.calendar_tools, gdocs.docs_tools, gsheets.sheets_tools, gforms.forms_tools, gslides.slides_tools, gtasks.tasks_tools"
RUN node -e "const [major, minor] = process.versions.node.split('.').map(Number); if (major < 20 || (major === 20 && minor < 20)) throw new Error('Figma MCP requires Node.js >= 20.20.0')"
RUN node "${MCP_HOME}/figma-mcp/dist/bin.js" --help >/dev/null

USER 65534

ENTRYPOINT ["python", "/app/docker/start_with_mcp.py"]
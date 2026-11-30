# MCP stdio server (catalog + thin client to a verbdesk gateway).
# The gateway itself runs on Windows; set DV_GATEWAY_URL and DV_API_KEY to reach it.
# Without them the server still starts: tools/list and dv_verbs work, dv returns not_configured.
FROM python:3.12-slim
WORKDIR /app
COPY dv ./dv
COPY verbs ./verbs
COPY tools/agent_access.py ./tools/agent_access.py
COPY LICENSE README.md README.en.md ./
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-m", "dv.entry.mcp"]

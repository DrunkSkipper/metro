# metro's Telegram MCP server — one long-lived process over streamable HTTP.
#
#   docker compose -f docker/telegram/compose.yaml up -d --build
#   curl -s http://127.0.0.1:8765/mcp -d '{}'     # 406: it is an MCP endpoint, not a page — alive
#
# metro is installed from the checkout (COPY . .), so a `--build` picks up a change; the image
# carries no token: it comes from the environment at run time (compose: `.env`).
FROM python:3.12-slim AS build
WORKDIR /src
COPY pyproject.toml uv.lock ./
RUN pip install --no-cache-dir uv && uv sync --frozen --no-dev --no-install-project
COPY . .
# --no-editable: the runtime image gets the venv alone, so metro must be IN it — an editable
# install is a .pth pointing at /src, which the runtime stage does not carry (the first run: "No
# module named 'metro'"). uvicorn comes with the mcp SDK; the explicit line is for the pin's sake.
RUN uv sync --frozen --no-dev --no-editable && uv pip install --no-cache-dir uvicorn

FROM python:3.12-slim
WORKDIR /app
COPY --from=build /src/.venv /opt/venv
COPY docker/telegram/server.py /app/server.py
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    TELEGRAM_STATE_DIR=/state
VOLUME /state
EXPOSE 8765
# the port is published on 127.0.0.1 by compose; the server binds the interface it is told
CMD ["python", "/app/server.py", "--host", "0.0.0.0", "--port", "8765", "--state", "/state"]

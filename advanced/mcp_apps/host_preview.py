"""Minimal local MCP Apps host for previewing `case-review` in any browser."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import uvicorn
from mcp import Client
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from .server import REVIEW_UI_URI, create_case_review_server

_HOST_HTML = """<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>MCP Apps Host · Case Review</title>
<style>
  body { margin: 0; font-family: system-ui, sans-serif; background: #020617; color: #e2e8f0; }
  .bar {
    display: flex; align-items: center; gap: 10px; padding: 12px 18px;
    background: #0f172a; border-bottom: 1px solid #1e293b;
  }
  .bar h1 { margin: 0; font-size: 16px; margin-right: auto; }
  select, button {
    background: #1e293b; color: #f8fafc; border: 1px solid #334155;
    border-radius: 6px; padding: 6px 10px; font-size: 13px;
  }
  button { background: #2563eb; border-color: #3b82f6; cursor: pointer; font-weight: 600; }
  .wrap { max-width: 1080px; margin: 16px auto; padding: 0 16px; }
  iframe {
    width: 100%; min-height: 760px; border: 1px solid #334155;
    border-radius: 10px; background: #0f172a;
  }
</style>
</head>
<body>
  <div class="bar">
    <h1>MCP Apps Host · case-review</h1>
    <select id="case-select"></select>
    <button id="load-btn">Review Case</button>
  </div>
  <div class="wrap">
    <iframe id="app-frame" sandbox="allow-scripts" src="/ui/review.html"></iframe>
  </div>
<script>
(function () {
  "use strict";
  const frame = document.getElementById("app-frame");
  const select = document.getElementById("case-select");
  let uiReady = false;

  async function apiCall(tool, args) {
    const resp = await fetch("/api/call", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: tool, arguments: args || {} })
    });
    return resp.json();
  }

  async function loadCase(caseId) {
    if (!caseId) return;
    frame.contentWindow.postMessage({
      jsonrpc: "2.0",
      method: "ui/notifications/tool-input",
      params: { arguments: { case_id: caseId } }
    }, "*");
    const result = await apiCall("review_case", { case_id: caseId });
    frame.contentWindow.postMessage({
      jsonrpc: "2.0",
      method: "ui/notifications/tool-result",
      params: result
    }, "*");
  }

  window.addEventListener("message", async (event) => {
    if (event.source !== frame.contentWindow) return;
    const msg = event.data;
    if (!msg || msg.jsonrpc !== "2.0") return;

    if (msg.method === "ui/initialize") {
      frame.contentWindow.postMessage({
        jsonrpc: "2.0",
        id: msg.id,
        result: { protocolVersion: "2026-01-26", hostCapabilities: {} }
      }, "*");
    } else if (msg.method === "ui/notifications/initialized") {
      uiReady = true;
      if (select.value) loadCase(select.value);
    } else if (msg.method === "ui/notifications/size-changed") {
      if (msg.params && msg.params.height) {
        frame.style.height = Math.max(500, msg.params.height + 24) + "px";
      }
    } else if (msg.method === "tools/call") {
      try {
        const res = await apiCall(msg.params.name, msg.params.arguments);
        frame.contentWindow.postMessage({ jsonrpc: "2.0", id: msg.id, result: res }, "*");
      } catch (err) {
        frame.contentWindow.postMessage({
          jsonrpc: "2.0", id: msg.id, error: { code: -32000, message: String(err) }
        }, "*");
      }
    }
  });

  document.getElementById("load-btn").addEventListener("click", () => loadCase(select.value));

  apiCall("list_cases", {}).then((res) => {
    const cases = (res.structuredContent && res.structuredContent.cases) || [];
    const featured = ["L3A_MOCK_021", "L3A_MOCK_007", "L3A_MOCK_022"];
    const rest = cases.filter((c) => !featured.includes(c));
    const ordered = [...featured.filter((c) => cases.includes(c)), ...rest];
    ordered.forEach((cid) => {
      const opt = document.createElement("option");
      opt.value = cid;
      opt.textContent = cid;
      select.appendChild(opt);
    });
    const params = new URLSearchParams(window.location.search);
    if (params.get("case") && ordered.includes(params.get("case"))) {
      select.value = params.get("case");
    }
    if (uiReady && select.value) loadCase(select.value);
  });
})();
</script>
</body>
</html>
"""


def create_host_app(root: Path | None = None) -> Starlette:
    server = create_case_review_server(root)

    async def index(_request: Request) -> HTMLResponse:
        return HTMLResponse(_HOST_HTML)

    async def ui_html(_request: Request) -> HTMLResponse:
        async with Client(server) as client:
            res = await client.read_resource(REVIEW_UI_URI)
            html = res.contents[0].text
            return HTMLResponse(html, media_type="text/html; charset=utf-8")

    async def api_call(request: Request) -> JSONResponse:
        body: dict[str, Any] = await request.json()
        name = str(body.get("name") or "")
        arguments = body.get("arguments") or {}
        async with Client(server) as client:
            result = await client.call_tool(name, arguments)
            return JSONResponse(result.model_dump(by_alias=True, exclude_none=True))

    return Starlette(
        routes=[
            Route("/", index),
            Route("/ui/review.html", ui_html),
            Route("/api/call", api_call, methods=["POST"]),
        ]
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Local MCP Apps host preview")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8011)
    args = parser.parse_args()
    uvicorn.run(create_host_app(Path.cwd()), host=args.host, port=args.port)


if __name__ == "__main__":
    main()


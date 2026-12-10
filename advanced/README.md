# Bài tập nâng cao (Bonus) · Day 24 · Track 3

Thư mục này chứa cả 2 bài tập nâng cao (không sửa `solve_case()`, không sửa `tests/` hay hạ tầng bắt buộc):

- **`advanced/mcp_apps/` (Bài 1 · MCP Apps):** MCP server `case-review` dùng `mcp.server.apps.Apps`, chỉ đọc `outputs/` và `traces/trace.jsonl`, gắn giao diện tự chứa `ui://case-review/review.html` (MIME `text/html;profile=mcp-app`, dùng `textContent`, nói chuyện với host qua JSON-RPC `postMessage`).
  - `review_case(case_id)`: trả `structuredContent` + text fallback; phát hiện `evidence_ref` không có `tool_result_consumed` tương ứng; chặn path traversal bằng `CASE_ID_PATTERN`.
  - `flag_case(case_id, reason_code)`: tool chỉ cho UI gọi (`visibility=["app"]`), ghi idempotent vào `review/flags.jsonl`, không sửa `outputs/`.
  - `list_cases()`, `list_flagged()`: cho model liệt kê case và danh sách đã gắn cờ.
- **`advanced/ag_ui/` (Bài 2 · AG-UI):** Web app hai khung (Timeline điều tra + Chat hỏi đáp) stream sự kiện SSE theo `ag-ui-protocol` bằng cách bọc `solve_case()` với `ObservingGateway` và `ObservingTrace` (ghi trace riêng vào `traces/agui-trace.jsonl`).
- **`advanced/tests/`:** Bộ kiểm thử tự động cho cả 2 bài bonus (client in-process `mcp.Client`, thứ tự sự kiện AG-UI, JSON Patch `STATE_SNAPSHOT` + `STATE_DELTA`, chat follow-up cùng `threadId`, và xử lý `RUN_ERROR`).
- **`advanced/screenshots/`:** Ảnh chụp giao diện của cả 2 ứng dụng.

## Cài đặt

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev,advanced]"
```

## Chạy kiểm thử

```powershell
.\.venv\Scripts\pytest.exe -q advanced/tests
```

## Chạy demo

### 1. MCP Apps (`case-review`)
- Chạy MCP server (stdio) cho host hỗ trợ MCP Apps:
  ```powershell
  .\.venv\Scripts\python.exe -m advanced.mcp_apps.server
  ```
- Hoặc mở host preview tích hợp trên trình duyệt tại `http://127.0.0.1:8011`:
  ```powershell
  .\.venv\Scripts\python.exe -m advanced.mcp_apps.host_preview --port 8011
  ```

### 2. AG-UI (Timeline điều tra + Chat thời gian thực)
- Terminal 1: khởi động MCP Evidence Gateway (có thể thêm `--fault-rate 0.05` để thấy retry trên UI):
  ```powershell
  .\.venv\Scripts\day24.exe mock-server --fault-rate 0.05
  ```
- Terminal 2: khởi động AG-UI web app tại `http://127.0.0.1:8012`:
  ```powershell
  .\.venv\Scripts\python.exe -m advanced.ag_ui.server --port 8012
  ```


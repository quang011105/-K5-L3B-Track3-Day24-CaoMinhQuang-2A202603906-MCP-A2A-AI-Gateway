# Architecture Record · Day 24 · Track 3

## 1. System overview

Hệ thống xử lý từng khiếu nại từ `inputs/<case_id>.json` theo kiến trúc **Coordinator → Specialist Agents → Verifier** cài đặt trong `src/student_agent/workflow.py`. Mọi truy vấn dữ liệu bắt buộc đi qua `ResilientGateway` tới MCP Evidence Gateway (`day24 mock-server`); mọi sự kiện điều phối và sử dụng bằng chứng được ghi vào `traces/trace.jsonl`.

```mermaid
flowchart LR
    IN["inputs/<case_id>.json"] --> COORD["Coordinator<br/>(solve_case)"]
    COORD -- "task_assigned" --> ORD["order-agent"]
    COORD -- "task_assigned" --> PAY["payment-agent"]
    COORD -- "task_assigned" --> SHIP["shipment-agent"]
    COORD -- "task_assigned" --> REF["refund-agent"]
    COORD -- "task_assigned" --> POL["policy-agent"]
    ORD & PAY & SHIP & REF & POL -- "gateway.call()" --> RG["ResilientGateway<br/>(idempotency · retry · timeout)"]
    RG -- "MCP / HTTP" --> MCP["MCP Evidence Gateway"]
    ORD & PAY & SHIP & REF & POL -- "handoff + evidence_ref" --> COORD
    COORD -- "draft output" --> VER["verifier<br/>(không gọi tool)"]
    VER -- "verification_completed" --> OUT["outputs/<case_id>.json<br/>traces/trace.jsonl"]
```

Luồng thực thi theo thứ tự:
1. CLI (`day24 run`) ghi `case_received` và gọi `solve_case(case, gateway, trace)`.
2. `coordinator` đọc `referenced_order_ids` và phân loại sơ bộ `customer_message` bằng luật từ khóa (`_classify_complaint`, không phụ thuộc LLM).
3. `order-agent` tra cứu `get_order` trước để xác định đơn tồn tại hay không và lấy `order_status`. Nếu `found=false`, hệ thống bỏ qua các specialist khác và chuyển ngay sang `verifier` với kết luận `insufficient_evidence` (trích dẫn chính `evidence_ref` vắng mặt này).
4. Với đơn tồn tại, `coordinator` định tuyến tới luồng chuyên trách phù hợp (`_handle_canceled_or_refund`, `_handle_unavailable`, `_handle_payment_complaint`, hoặc `_handle_delivery_complaint`) và gọi `policy-agent` theo đúng topic cần áp dụng.
5. `verifier` kiểm tra toàn bộ bất biến (invariant) trên output nháp trước khi chốt; nếu vi phạm thì hạ cấp về `insufficient_evidence` / `needs_investigation`. CLI validate schema và ghi `case_finalized`.

## 2. Agent ownership

Mỗi actor chỉ được phép gọi đúng tập tool thuộc miền trách nhiệm của mình (nguyên tắc tối thiểu đặc quyền):

| Actor | Input | Trách nhiệm & quyền gọi tool | Output / handoff |
| --- | --- | --- | --- |
| `coordinator` | `case` (`case_id`, `referenced_order_ids`, `customer_message`) | Không gọi tool MCP. Phân loại ý định khiếu nại, giao việc (`task_assigned`), ghép kết quả từ các specialist thành output nháp và chuyển cho `verifier`. | `task_assigned` tới từng specialist và `verifier`; output nháp. |
| `order-agent` | `case_id`, `order_id` | Chỉ gọi `get_order` và `get_order_items` (khi cần tổng tiền hàng/phí ship hoặc `shipping_limit_date`). Kiểm tra sự tồn tại của đơn, trạng thái đơn, danh sách item và seller. | `handoff` (`ORDER_FOUND_*`, `ORDER_NOT_FOUND`, `ITEMS_FOUND`, `NO_ITEMS_LISTED`, `ORDER_TOTAL_COMPUTED`, `ITEMS_AND_FREIGHT_LOADED`) kèm `evidence_ref`. |
| `payment-agent` | `case_id`, `order_id`, tổng tiền hàng kỳ vọng | Chỉ gọi `get_payments`. Tính tổng tiền đã `captured`, phát hiện trừ tiền trùng (cùng `authorization_id` và cùng `payment_value`), thu thừa so với `price + freight`, hoặc trả nhiều phần hợp lệ. | `handoff` (`CAPTURED_PAYMENT_FOUND`, `DUPLICATE_CAPTURE_DETECTED`, `PAYMENT_OVERCHARGE_DETECTED`, `VALID_SPLIT_PAYMENT_CONFIRMED`, `PAYMENT_MATCHES_ORDER`) kèm `evidence_ref`. |
| `shipment-agent` | `case_id`, `order_id` | Chỉ gọi `get_shipment`. Lấy mốc giao hàng thực tế `delivered_at`, `estimated_delivery_date`, `handed_to_carrier_at`, `carrier_id`, phát hiện xung đột ngày giao với `order`. | `handoff` (`SHIPMENT_FOUND`, `SHIPMENT_NOT_FOUND`) kèm `evidence_ref`. |
| `refund-agent` | `case_id`, `order_id` | Chỉ gọi `get_refunds`. Kiểm tra danh sách hoàn tiền (`pending`, `failed`, hoặc rỗng) để phân biệt `refund_pending`, `refund_failed` và `canceled_order_paid`. | `handoff` (`REFUNDS_FOUND`, `NO_REFUNDS_FOUND`) kèm `evidence_ref`. |
| `policy-agent` | `case_id`, `topic` | Chỉ gọi `get_policy(topic)` với 5 topic hợp lệ (`refund`, `late_delivery`, `refund_sla`, `payments`, `data_sources`). Ghi `policy_decided` khi áp luật. | `policy_decided` + `handoff` (`POLICY_<TOPIC>_READY`) kèm `evidence_ref`. |
| `verifier` | Output nháp + tập `consumed_refs` trong `_CaseContext` | Không gọi bất kỳ tool MCP nào. Kiểm tra tính toàn vẹn của bằng chứng, tổng tiền hoàn, tính nhất quán giữa trạng thái/hành động và khoảng `confidence`; hạ cấp nếu có vi phạm. | `verification_completed` (`PASS` hoặc `DOWNGRADED_<ISSUE>`) và output cuối cùng. |

## 3. Giao tiếp giữa các agent

- **Ngữ cảnh dùng chung (`_CaseContext`):** Mỗi case khởi tạo một đối tượng `_CaseContext` độc lập gắn chặt với `case_id`, chứa `gateway`, `trace`, tập `consumed_refs` và ánh xạ `ref_to_domain`. Không chia sẻ trạng thái giữa các case.
- **Message envelope & Trace:** Giao tiếp giữa `coordinator` và các specialist được chuẩn hóa qua các sự kiện quan sát được tuân theo `contracts/schemas/trace-event-v1.schema.json`:
  - `task_assigned` (`actor="coordinator"`, `target=<specialist>`, `decision_code=<MÃ_VIỆC>`)
  - `tool_result_consumed` (`actor=<specialist>`, `tool_name=<tool>`, `evidence_refs=[ref]`)
  - `policy_decided` (`actor="policy-agent"`, `decision_code=<MÃ_LUẬT>`, `evidence_refs=[ref]`, `attributes={"topic": ...}`)
  - `handoff` (`actor=<specialist>`, `target="coordinator"`, `decision_code=<MÃ_KẾT_QUẢ>`, `evidence_refs=[ref]`)
  - `verification_completed` (`actor="verifier"`, `decision_code="PASS" | "DOWNGRADED_..."`, `evidence_refs=[...]`)
- **Tránh vòng lặp và giới hạn thời gian:** Đồ thị điều phối là **DAG một chiều** (Order → Specialist theo nhánh → Policy → Verifier, không có cạnh quay ngược từ Verifier về Specialist). Mỗi lời gọi MCP bị chặn thời gian bởi `RetryPolicy.call_timeout = 60.0s` và tối đa `max_attempts = 3` trong `ResilientGateway`. Không ghi prompt, nội dung suy luận riêng hay PII vào trace.

## 4. Evidence lifecycle

1. **Thu nhận và xác thực:** Mọi lời gọi qua `ResilientGateway.call()` đều đi qua `MCPGateway`, tự động kiểm tra envelope `day24-mcp-evidence-v1` bằng `Contracts.validate_evidence`.
2. **Ghi nhận tiêu thụ:** Ngay khi specialist nhận được evidence hợp lệ, `_CaseContext.call_tool()` lưu `evidence_ref` vào `ctx.consumed_refs` (thuộc phạm vi `case_id` hiện tại) và phát ngay sự kiện `tool_result_consumed`.
3. **Liên kết vào kết luận:** Chỉ những `evidence_ref` thực sự tham gia suy luận cho nhánh kết luận (kể cả bằng chứng vắng mặt `found=false` hoặc `items: []`) mới được đưa vào `output["evidence_refs"]` (đã khử trùng lặp theo thứ tự).
4. **Cô lập theo case:** `idempotency_key(case_id, tool, args)` luôn băm kèm `case_id`, và CLI gọi `gateway.forget_case(case_id)` trong khối `finally` sau mỗi case nên không bao giờ tái sử dụng evidence giữa các case.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff (`base_delay=0.5s`, `max_delay=8.0s`) + jitter 25%, `call_timeout=60s` (`resilience.py`) | Hết lần retry thì raise `GatewayError(transient)`, CLI ghi `insufficient_evidence` / `needs_investigation`, `confidence=0.2`, hoàn `0 BRL` (`fallback.py`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found (tool error) | Không: cache âm theo idempotency key | Raise `GatewayError(not_found)` hoặc dùng `try_call` để hạ cấp; riêng trường hợp server trả `data.found=false` thì xem là bằng chứng vắng mặt hợp lệ và kết luận `insufficient_evidence` | `FALLBACK_TOOL_NOT_FOUND` hoặc `ORDER_NOT_FOUND` + `verification_completed (PASS)` |
| Response sai evidence contract | Không | Raise `GatewayError(invalid_response)`, CLI fallback `insufficient_evidence`, không dùng dữ liệu hỏng | `verification_completed`, `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Failover qua provider kế tiếp, circuit breaker (`llm_gateway.py`) | Rule fallback bắt buộc (`_classify_complaint`); cấu hình mặc định chạy 100% rules-only (`LLM_PROVIDER=""`) | Không trace prompt; chỉ ghi decision code quan sát được |
| Source conflict (`order.delivered_at` ≠ `shipment.delivered_at`) | Không (không phải lỗi mạng) | `policy-agent` gọi `get_policy(topic="data_sources")`, chọn nguồn thẩm quyền `shipment` (carrier tracking), hạ nhẹ `confidence` từ `0.95` xuống `0.90` và ghi bản ghi vào `data_conflicts` | `policy_decided` (`RESOLVE_DELIVERY_DATE_CONFLICT`), `verification_completed` (`PASS`) |
| Invalid specialist result (vi phạm invariant ở `verifier`) | Không (tránh vòng lặp) | `verifier` không sửa chắp vá mà hạ cấp toàn bộ case về `insufficient_evidence` / `needs_investigation`, `confidence=0.25`, hoàn `0 BRL`, hành động `ESCALATE_TO_MANUAL_REVIEW`, chỉ giữ các `evidence_ref` hợp lệ đã tiêu thụ | `verification_completed` (`DOWNGRADED_<ISSUE_CODE>`) |

Kiểm thử offline: `day24 simulate` và `pytest -q` (xem `docs/resilience.md`). Retry luôn có giới hạn và idempotent; không bao giờ chuyển thiếu bằng chứng thành dữ liệu phỏng đoán.

## 6. Verification invariants

Trước khi trả kết quả ra CLI, `verifier` (`_verify_and_finalize`) kiểm tra 6 bất biến xác định:

1. **Evidence ownership & linkage:** Mọi `evidence_ref` trong `output["evidence_refs"]` phải nằm trong `ctx.consumed_refs` (đã thực sự nhận từ MCP và phát `tool_result_consumed` trong đúng `case_id` này); khử trùng lặp trước khi xuất.
2. **Money totals:** Tổng `refund_lines[].amount_brl` (làm tròn 2 chữ số thập phân) phải khớp `financial_resolution.recommended_refund_brl` trong sai số `<= 0.01 BRL`.
3. **Status / refund / action consistency:**
   - `case_status == "no_action"` bắt buộc `recommended_refund_brl == 0.0`.
   - `case_status == "action_required"` bắt buộc `resolution_actions` không rỗng.
   - Không có mã hành động trùng lặp trong `resolution_actions`.
4. **Insufficient evidence invariant:** Nếu `primary_issue == "insufficient_evidence"` thì bắt buộc `recommended_refund_brl == 0.0` và `confidence <= 0.4`.
5. **Confidence bounds:** `0.0 <= confidence <= 1.0`.
6. **Entity & Schema compliance:** Các trường `order_ids`, `item_ids`, `seller_ids`, `payment_references`, `shipment_ids` chỉ lấy trực tiếp từ payload MCP của case; sau khi `verifier` trả về, CLI kiểm tra toàn bộ JSON Schema `day24-l3a-output-v2` và xác nhận `output["case_id"] == case_id`.

## 7. Reproducibility

- **Môi trường & phụ thuộc:** Python 3.12.0 trong `.venv`, cài đặt editable từ `pyproject.toml` (`python -m pip install -e ".[dev]"`), gồm `mcp>=2,<3`, `httpx2>=2,<3`, `jsonschema[format]>=4.25,<5`, `pytest>=8.4,<9`.
- **Cấu hình suy luận:** Chạy 100% xác định theo luật (`LLM_PROVIDER=""` trong `.env`), không có yếu tố ngẫu nhiên trong `solve_case`. Yếu tố ngẫu nhiên duy nhất khi thử nghiệm là độ trễ jitter (25%) của `RetryPolicy` và lỗi 503 tiêm bởi `day24 mock-server --fault-rate F`.
- **Concurrency:** Các case chạy tuần tự trong `day24 run` (1 case tại một thời điểm), mỗi lần gọi MCP có `call_timeout=60s`, không cần GPU.
- **Lệnh tái lập kết quả:**
  ```powershell
  .\.venv\Scripts\day24.exe mock-server          # terminal 1 (fault-rate 0)
  .\.venv\Scripts\day24.exe run --note "final"   # terminal 2
  .\.venv\Scripts\day24.exe validate
  .\.venv\Scripts\day24.exe package
  .\.venv\Scripts\day24.exe verify --mssv 2A202603906
  .\.venv\Scripts\pytest.exe -q
  ```
- **Bảo mật:** `MCP_API_KEY` được nạp từ `.env` (bị chặn bởi `.gitignore`) và không bao giờ xuất hiện trong mã nguồn, trace hay tài liệu này.

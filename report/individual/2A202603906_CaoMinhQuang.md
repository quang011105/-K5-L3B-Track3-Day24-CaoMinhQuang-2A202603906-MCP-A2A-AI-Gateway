# Báo cáo Day 24 · Track 3 · Cao Minh Quang · 2A202603906

Fork: https://github.com/quang011105/-K5-L3B-Track3-Day24-CaoMinhQuang-2A202603906-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `ef72f4f`

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | `0` | `0` | Server không tiêm lỗi 503 nên toàn bộ khoảng 352 lời gọi MCP đều thành công ngay ở lần thử đầu tiên (`attempt=1`), không phát sinh retry hay fallback. |
| `fault=0.05` | `15–22` (kỳ vọng ~18–19) | `0` | Với `RetryPolicy(max_attempts=3)` và khoảng 352 lời gọi độc lập có xác suất lỗi 503 là $F = 0.05$, số retry kỳ vọng xấp xỉ $352 \times (0.05 + 0.05^2) \approx 18.5$. Xác suất một lời gọi thất bại cả 3 lần liên tiếp là $0.05^3 = 0.000125$, nên số lời gọi kiệt retry kỳ vọng chỉ khoảng $352 \times 0.000125 \approx 0.044 \Rightarrow$ nhiều khả năng retry che được toàn bộ lỗi và `fallback_cases = 0`. |
| `fault=0.2` | `75–95` (kỳ vọng ~84) | `2–4` | Với $F = 0.2$ và khoảng 352 lời gọi, số retry kỳ vọng xấp xỉ $352 \times (0.2 + 0.2^2) \approx 84.5$ (có thể thấp hơn một chút nếu một số case fallback sớm ở lời gọi `get_order` và bỏ qua các tool sau). Xác suất kiệt cả 3 lần thử là $0.2^3 = 0.008$, tương ứng kỳ vọng $352 \times 0.008 \approx 2.8$ lời gọi thất bại, tức khoảng 2–4 case rơi vào fallback `insufficient_evidence`. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

- Ở điều kiện `fault=0` (`retries = 0`, `fallback_cases = 0`) và `fault=0.05` (`retries = 15`, `fallback_cases = 0`), kết quả thực đo nằm đúng trong khoảng dự đoán (`retries` dự đoán `0` và `15–22`, `fallback_cases` dự đoán `0` và `0`).
- Ở điều kiện `fault=0.2`, dự đoán `retries` (`75–95`) khớp với thực đo (`retries = 80`), **nhưng dự đoán `fallback_cases` (`2–4`) bị lệch so với thực đo (`fallback_cases = 0`)**. Nguyên nhân là do **biến thiên lấy mẫu ngẫu nhiên (sampling variance)** của phân phối nhị thức: mỗi trong 352 lời gọi độc lập có xác suất thất bại cả 3 lần thử liên tiếp là $p = 0.2^3 = 0.008$, nên xác suất xảy ra đúng 0 lần kiệt retry trên toàn bộ 352 lời gọi là $(1 - 0.008)^{352} \approx 5.9\%$. Trong lần chạy này, không có lời gọi nào gặp 3 lỗi 503 liên tiếp nên cơ chế `max_attempts = 3` đã hấp thụ toàn bộ 80 lỗi tạm thời.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`, `fallback_cases`):

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `29045aaa24b1` | 352 | 352 | 0 | 0 | 0 |
| `fault=0.05` | `29045aaa24b1` | 352 | 367 | 15 | 0 | 0 |
| `fault=0.2` | `29045aaa24b1` | 352 | 432 | 80 | 0 | 0 |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- **Retry che được lỗi tới mức `fault` nào?** Trong 3 điều kiện đo trên cùng 100 case (`workflow_sha = 29045aaa24b1`, `requests = 352`), cơ chế retry với `max_attempts = 3` đã che hoàn toàn lỗi 503 ở cả `fault=0.05` (`retries = 15`, `failures = 0`, `fallback_cases = 0`) lẫn `fault=0.2` (`retries = 80`, `failures = 0`, `fallback_cases = 0`), tương đương giảm tỷ lệ thất bại ở mức case xuống `0%` tại `fault=0.2` (so với mức kỳ vọng không retry là khoảng 20% số lời gọi bị crash ngay lần đầu). Về mặt lý thuyết, `max_attempts = 3` chỉ bắt đầu phát sinh `fallback_cases > 0` thường xuyên khi $352 \times F^3 \gtrsim 1 \Leftrightarrow F \gtrsim 0.14$, nên `fault=0.2` đã ở ngưỡng biên (kỳ vọng ~2.8 fallback/lần chạy, lần đo này rơi vào đuôi 5.9% có 0 fallback).
- **Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu?** Trong `ResilientGateway`, mỗi lời gọi logic của agent chỉ tăng `requests` thêm 1, nhưng mỗi lần thử gửi xuống MCP server (lần đầu + các lần retry sau lỗi 503) đều tăng `server_calls` thêm 1. Do đó với `cache_hits = 0` và `inflight_joins = 0`, ta luôn có đẳng thức `server_calls = requests + retries`:
  - Tại `fault=0`: `server_calls = 352`, bằng `requests = 352` (chênh lệch `0`, tức `+0.0%`).
  - Tại `fault=0.05`: `server_calls = 367` lớn hơn `requests = 352` đúng `15` lời gọi (`+4.26%`, bằng đúng `retries = 15`).
  - Tại `fault=0.2`: `server_calls = 432` lớn hơn `requests = 352` đúng `80` lời gọi (`+22.73%`, bằng đúng `retries = 80`).
- **Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case?** Ở lần chạy `fault=0.2` trong `results/runs.csv`, có `0` case bị fallback (`fallback_cases = 0`, `failures = 0`) vì mọi lời gọi 503 đều hồi phục trước khi chạm giới hạn 3 lần thử. Tuy nhiên, nếu ở một lần chạy khác một case gặp 3 lỗi 503 liên tiếp, CLI (`cli.py` + `fallback.py`) sẽ không làm chết 99 case còn lại mà ghi output `insufficient_evidence` / `needs_investigation`, `confidence = 0.2`, `recommended_refund_brl = 0.0`, `evidence_refs = []` và emit `FALLBACK_TOOL_TRANSIENT` — khiến case đó mất toàn bộ điểm nghiệp vụ và bị cổng cứng `missing_required_evidence` chấm 0 điểm nếu nộp nhầm output của lần chạy có lỗi. Vì vậy, sau thí nghiệm tôi đã khởi động lại server với `fault=0` và chạy lại `day24 run --note "final"` (`requests = 352`, `server_calls = 352`, `retries = 0`, `fallback_cases = 0`).

## 2. Naive so với resilient (`day24 simulate`)

Kết quả chạy `day24 simulate` (môi trường giả lập offline, 11 kịch bản lỗi MCP và LLM):

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
-----------------------------------------------------------------------------------
happy_path         OK          4 | OK            4     0     0 -             
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -             
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -             
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Phân tích kịch bản naive crash / gọi trùng và cơ chế sửa trong `src/student_agent/resilience.py`:

- **Kịch bản `server_503_twice` (naive CRASH):** Ở chế độ naive, lần gọi `get_order` đầu tiên nhận `RuntimeError: 503 service unavailable` và làm sập toàn bộ case ngay tại `calls = 1`. Trong `resilience.py`, hàm `classify()` khớp chuỗi `"503"` / `"unavailable"` trong `TRANSIENT_MARKERS` thành `ErrorKind.TRANSIENT`, sau đó `_call_with_retry()` thực hiện exponential backoff + jitter (`RetryPolicy.delay()`) tối đa `max_attempts = 3`, thực hiện `2` lần retry để lời gọi thành công ở lần thứ 3 (`resilient = OK`, `calls = 4`, `retry = 2`).
- **Kịch bản `duplicate_calls` (naive gọi trùng):** Ở chế độ naive, 5 lời gọi trùng lặp `(case_id, tool, args)` đều đi thẳng xuống server (`naive calls = 5`). Trong `resilience.py`, `idempotency_key(case_id, tool, args)` băm chuẩn hóa bằng SHA-256 kết hợp cache `_results` và gộp lời gọi đồng thời `_inflight` (`asyncio.shield`), giúp giảm số lời gọi thực tế xuống server từ `5` xuống còn `2` (`dedup = 3`, giảm `60%` số server calls).

## 3. Phân tích 3 case

### 3.1 Một case `insufficient_evidence`: `L3A_MOCK_007`

- **Lời khách:** `"I paid for order 17730abfa8d9d28e57620c6e99043790 and never heard back. What happened?"` (`customer_id = null`).
- **Luồng agent & tool:** `coordinator` giao `LOOKUP_ORDER` cho `order-agent`. `order-agent` gọi `get_order(order_id="17730abfa8d9d28e57620c6e99043790")`, nhận `evidence_ref = ev_MOCK_1hcee9gJtGQgJwF6wV6aClxSctLEx79a` với `data = {"order_id": "17730abfa8d9d28e57620c6e99043790", "found": false}`. `order-agent` emit `tool_result_consumed` và `handoff (ORDER_NOT_FOUND)` về `coordinator`, sau đó `verifier` kiểm và emit `verification_completed (PASS)`.
- **Kết luận:** `primary_issue = "insufficient_evidence"`, `case_status = "needs_investigation"`, `confidence = 0.25`, `recommended_refund_brl = 0.0`, `responsible_parties = [{"party_type": "unknown", "party_id": null}]`, `resolution_actions = ["ESCALATE_TO_MANUAL_REVIEW"]`.
- **Lý do:** `data.found = false` là bằng chứng của sự vắng mặt (không có bản ghi đơn hàng trong hệ thống để chứng minh hay bác bỏ việc thanh toán), nên không được kết luận `unsupported_claim` và không được đoán tiền hoàn.

### 3.2 Một case có `data_conflicts`: `L3A_MOCK_021`

- **Lời khách:** `"Order be8e82214fcaada34c6b645f54e20737 arrived 22 days late. I want compensation."`
- **Luồng agent, tool & `evidence_ref`:**
  1. `order-agent` gọi `get_order` (`ev_MOCK_S4xG_oUPDhiJtJaaNHHM2mV67pu7YPNN`): `order_delivered_customer_date = "2018-01-08 17:35:24"`, `order_estimated_delivery_date = "2017-12-18 00:00:00"`.
  2. `shipment-agent` gọi `get_shipment` (`ev_MOCK_v928tebM8GHd3hkaclrzteqh3rVRZqF9`): `shipment_id = "shp_e7b02ba14ca27a5b"`, `carrier_id = "carrier_loggi"`, `handed_to_carrier_at = "2017-11-29 18:59:01"`, `delivered_at = "2018-01-09 19:35:24"`. Phát hiện xung đột giữa `order` (`2018-01-08`) và `shipment` (`2018-01-09`).
  3. `policy-agent` gọi `get_policy(topic="data_sources")` (`ev_MOCK_TVDbRqVb7TkWsiQbwCs6fQ7lh0ScETk8`, `RESOLVE_DELIVERY_DATE_CONFLICT`) xác nhận `shipment` (carrier tracking) là nguồn thẩm quyền, và gọi `get_policy(topic="late_delivery")` (`ev_MOCK_8VXmZi8pW12v5-XZF4VlO6RfqpOZj8M8`, `APPLY_LATE_DELIVERY_POLICY`).
  4. `order-agent` gọi `get_order_items` (`ev_MOCK_1t1zz5W-JDlX3w9Q7xlAdmUUKS4VpabO`): `shipping_limit_date = "2017-12-04 03:31:44"`, `freight_value = 14.1`.
  5. `verifier` kiểm toàn bộ 5 `evidence_ref` và emit `verification_completed (PASS)`.
- **Kết luận:** `primary_issue = "late_delivery_logistics"`, `case_status = "action_required"`, `confidence = 0.90` (hạ nhẹ từ `0.95` vì có xung đột nguồn), `recommended_refund_brl = 14.1`, `responsible_parties = [{"party_type": "logistics_provider", "party_id": "carrier_loggi"}]`, `data_conflicts = [{"field": "delivered_at", "sources": ["order", "shipment"], "selected_source": "shipment", "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE"}]`.
- **Lý do:** Theo nguồn `shipment`, ngày giao `2018-01-09` trễ hơn ngày hẹn `2017-12-18` (22 ngày lịch), nhưng seller bàn giao lúc `2017-11-29 18:59:01` trước hạn `2017-12-04 03:31:44`, nên trách nhiệm thuộc hãng vận chuyển `carrier_loggi` và hoàn đúng phí vận chuyển `14.10 BRL`.

### 3.3 Một case không chắc chắn / phức tạp: `L3A_MOCK_022`

- **Lời khách:** `"Order e6b23db78d4473c921fb9315e04b5c0f arrived 11 days late. I want compensation."`
- **Luồng agent, tool & `evidence_ref`:**
  1. `order-agent` gọi `get_order` (`ev_MOCK_dlLvfcpHkhi5VeWlRaqc6920V5T0z4HD`) và `get_order_items` (`ev_MOCK_MJK4xqFRy3w7PTSGp1sFpGMKcKK1deBt`) thấy đơn có **2 item từ 2 seller khác nhau**: `c1d1ebb4745cc43cb6f05e9c8a705c9a` và `cac4c8e7b1ca6252d8f20b2fc1a2e4af`, tổng `freight_value = 32.65 BRL`.
  2. `shipment-agent` gọi `get_shipment` (`ev_MOCK_1SUMmJF5rpYcvQufktMfXSvdW7pST8Fq`, `shp_11877dc23be99ccb`) phát hiện vừa có **xung đột `delivered_at`** giữa `order` và `shipment`, vừa bàn giao cho hãng vận chuyển sau mốc `shipping_limit_date` muộn nhất.
  3. `policy-agent` gọi `get_policy(topic="data_sources")` (`ev_MOCK_DVQnBI-s_PnuVD0LnM_CSLMVWhtYXnWj`) và `get_policy(topic="late_delivery")` (`ev_MOCK_4IRyHlqONxa7XZ3w-QF0kYbmKMPKlbFa`).
- **Kết luận:** `primary_issue = "late_delivery_seller"`, `case_status = "action_required"`, `confidence = 0.90`, `recommended_refund_brl = 32.65`, `responsible_parties` liệt kê cả hai `seller_id`.
- **Vì sao chưa chắc chắn tuyệt đối & hướng cải thiện:** Dữ liệu `get_shipment` chỉ ghi một mốc `handed_to_carrier_at` chung cho cả đơn hàng chứ không tách thời điểm bàn giao theo từng kiện/từng seller. Do đó, khi một đơn có 2 seller có `shipping_limit_date` khác nhau, việc quy trách nhiệm cho cả 2 seller có thể phạt oan seller bàn giao đúng hạn. Cách sửa ở môi trường thực tế là mở rộng schema `get_shipment` để trả về danh sách `packages[]` gắn `item_id` và `handed_to_carrier_at` riêng từng kiện, chỉ đưa vào `responsible_parties` những seller thực sự bàn giao trễ hạn.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, một hệ quả cụ thể cho kết luận:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Các tình huống hoàn tiền, trừ tiền trùng, thu thừa và xung đột nguồn được sinh nhân tạo nên sạch và tách bạch rõ rệt hơn thực tế; quy tắc xác định hiện tại sẽ gặp khó khăn với các trường hợp thực tế như hoàn tiền một phần (partial refund), phí đổi trả hay chargeback từ ngân hàng. |
| Lời khiếu nại sinh từ mẫu câu | Bộ phân loại từ khóa `_classify_complaint()` đạt độ chính xác cao trên 18 mẫu câu tiếng Anh cố định, nhưng sẽ giảm mạnh độ chính xác nếu gặp tin nhắn thật nhiều ngôn ngữ, sai chính tả, mỉa mai hoặc ghép nhiều khiếu nại trong cùng một hội thoại. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi 503 độc lập theo phân phối Bernoulli bỏ qua các hiện tượng sự cố thực tế như lỗi dây chuyền (correlated outage), sập một dịch vụ trong nhiều phút hoặc tăng độ trễ đột biến (tail latency); do đó kết quả `fallback_cases = 0` tại `fault=0.2` không bảo đảm tỷ lệ hồi phục tương đương ngoài sản phẩm thật. |
| Chấm bằng scorer so với đáp án có sẵn | Đánh giá tập trung vào khớp nhãn, số tiền và mã quy tắc xác định trên 100 case, chưa đo được trải nghiệm khách hàng, độ dễ hiểu của lời giải thích hay chi phí vận hành khi chuyển case cho nhân viên chăm sóc khách hàng thật. |

## 5. Ghi nhận hỗ trợ

- **Công cụ AI đã dùng:** Sử dụng trợ lý AI Antigravity để hỗ trợ đọc hiểu cấu trúc repo, thiết kế khung multi-agent trong `src/student_agent/workflow.py`, kiểm tra phân bố 100 case, chạy thí nghiệm độ bền và rà soát tài liệu `ARCHITECTURE.md` cùng báo cáo cá nhân. Toàn bộ mã nguồn và số liệu đã được kiểm tra lại trực tiếp qua `day24 run`, `day24 validate`, `day24 simulate`, `day24 verify` và `pytest`.
- **Tài liệu đã đọc:** `README.md`, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`, `CHECKPOINTS.md`, `RUBRIC.md`, `RULES.md`, `SUBMISSION.md`, `contracts/schemas/l3a-output-v2.schema.json`, `contracts/schemas/trace-event-v1.schema.json`, `contracts/scoring/scoring-policy-v2.json`.
- **Người đã trao đổi:** Không trao đổi code hay số liệu với học viên khác.

## 6. Bonus (nếu làm)

Đã hoàn thành cả **2 bài tập nâng cao** trong thư mục `advanced/` (hướng dẫn chạy chi tiết tại `advanced/README.md`). Kết quả chạy kiểm thử: `pytest -q advanced/tests tests` → **70 passed** (65 test gốc + 5 test bonus).

### 6.1 Bài 1 · MCP Apps (`advanced/mcp_apps/`)

- **Triển khai:** MCP server `case-review` dùng `mcp.server.apps.Apps` (`advanced/mcp_apps/server.py`), chỉ đọc `outputs/` và `traces/trace.jsonl`, tuyệt đối không gọi Evidence Gateway và không sửa `outputs/`.
  - `review_case(case_id)` gắn `_meta.ui.resourceUri = "ui://case-review/review.html"`, trả cả `content` (text fallback) lẫn `structuredContent` (kết luận, `refund_lines`, `responsible_parties`, `data_conflicts`, timeline trace và danh sách `evidence_refs` kèm agent đã `tool_result_consumed` hoặc đánh dấu `"không liên kết"`).
  - `flag_case(case_id, reason_code)` khai báo `visibility=["app"]`, kiểm tra `CASE_ID_PATTERN` (chặn path traversal như `../secrets`) và `^[A-Z][A-Z0-9_]{2,79}$`, ghi idempotent vào `review/flags.jsonl`.
  - Giao diện HTML tự chứa (`advanced/mcp_apps/review.html`, MIME `text/html;profile=mcp-app`, không CDN, chỉ dùng `textContent`, lọc `event.source === window.parent`, đủ vòng đời `ui/initialize` → `ui/notifications/initialized` → `tool-input`/`tool-result` → `tools/call` → `size-changed`).
- **Kiểm thử in-process (`advanced/tests/test_mcp_apps.py`):** 3 test dùng `mcp.Client(server)` kiểm tra metadata tool, MIME resource, phát hiện `evidence_ref` chưa liên kết, chặn `../secrets`, và tính idempotent của `flag_case`.
- **Cách chạy preview:** `.\.venv\Scripts\python.exe -m advanced.mcp_apps.host_preview --port 8011`

![MCP Apps Case Review UI](../../advanced/screenshots/mcp-apps-review.png)

### 6.2 Bài 2 · AG-UI (`advanced/ag_ui/`)

- **Triển khai:** Web app hai khung (`advanced/ag_ui/server.py`, `advanced/ag_ui/index.html`) stream sự kiện SSE qua `ag_ui.encoder.EventEncoder` mà **không sửa `solve_case()`**:
  - `ObservingGateway` bọc `ResilientGateway` để phát `TOOL_CALL_START` → `TOOL_CALL_ARGS` → `TOOL_CALL_END` → `TOOL_CALL_RESULT` (chỉ truyền tóm tắt `{evidence_ref, domain, found, retries}`, không rò rỉ PII).
  - `ObservingTrace` bọc `TraceWriter` (ghi riêng vào `traces/agui-trace.jsonl`) để phát `STEP_STARTED` / `STEP_FINISHED` khớp `stepName` và `STATE_DELTA` (`add /timeline/-`), kết thúc bằng `STATE_DELTA` (`replace /output`, `replace /status="done"`), tin nhắn tóm tắt `TEXT_MESSAGE_*` và `RUN_FINISHED` (hoặc `RUN_ERROR` nếu solver ném ngoại lệ).
  - Khung chat trả lời các câu hỏi tiếp theo trong cùng `threadId` hoàn toàn dựa trên `output` đã có.
- **Kiểm thử (`advanced/tests/test_ag_ui.py`):** 2 test kiểm tra đầy đủ thứ tự event, không rò rỉ PII, ghép tuần tự `STATE_SNAPSHOT` + mọi `STATE_DELTA` thu được `status="done"` và đủ 5 loại event bắt buộc của workflow, hỏi đáp tiếp theo trên cùng `threadId`, và luồng `RUN_ERROR` khi solver lỗi.
- **Cách chạy demo (với `--fault-rate 0.05`):** chạy `day24 mock-server --fault-rate 0.05`, sau đó `.\.venv\Scripts\python.exe -m advanced.ag_ui.server --port 8012`

![AG-UI Live Timeline and Chat](../../advanced/screenshots/ag-ui-timeline-chat.png)

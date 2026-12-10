# Báo cáo Day 24 · Track 3 · Cao Minh Quang · 2A202603906

Fork: https://github.com/quang011105/-K5-L3B-Track3-Day24-CaoMinhQuang-2A202603906-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: <điền mã commit sau khi commit>

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | `0` | `0` | Server không tiêm lỗi 503 nên toàn bộ khoảng 352 lời gọi MCP đều thành công ngay ở lần thử đầu tiên (`attempt=1`), không phát sinh retry hay fallback. |
| `fault=0.05` | `15–22` (kỳ vọng ~18–19) | `0` | Với `RetryPolicy(max_attempts=3)` và khoảng 352 lời gọi độc lập có xác suất lỗi 503 là $F = 0.05$, số retry kỳ vọng xấp xỉ $352 \times (0.05 + 0.05^2) \approx 18.5$. Xác suất một lời gọi thất bại cả 3 lần liên tiếp là $0.05^3 = 0.000125$, nên số lời gọi kiệt retry kỳ vọng chỉ khoảng $352 \times 0.000125 \approx 0.044 \Rightarrow$ nhiều khả năng retry che được toàn bộ lỗi và `fallback_cases = 0`. |
| `fault=0.2` | `75–95` (kỳ vọng ~84) | `2–4` | Với $F = 0.2$ và khoảng 352 lời gọi, số retry kỳ vọng xấp xỉ $352 \times (0.2 + 0.2^2) \approx 84.5$ (có thể thấp hơn một chút nếu một số case fallback sớm ở lời gọi `get_order` và bỏ qua các tool sau). Xác suất kiệt cả 3 lần thử là $0.2^3 = 0.008$, tương ứng kỳ vọng $352 \times 0.008 \approx 2.8$ lời gọi thất bại, tức khoảng 2–4 case rơi vào fallback `insufficient_evidence`. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

<điền đối chiếu>

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.05` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.2` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? <điền>
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? <điền>
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? <điền>

## 2. Naive so với resilient (`day24 simulate`)

<điền bảng kết quả `day24 simulate`>

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó: <điền>

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

<điền case_id và phân tích>

### 3.2 Một case có `data_conflicts`

<điền case_id và phân tích>

### 3.3 Một case bạn làm sai hoặc không chắc

<điền case_id, vì sao sai hoặc không chắc, sẽ sửa thế nào>

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | <điền> |
| Lời khiếu nại sinh từ mẫu câu | <điền> |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | <điền> |
| Chấm bằng scorer so với đáp án có sẵn | <điền> |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

<điền>

## 6. Bonus (nếu làm)

Không thực hiện phần bonus.

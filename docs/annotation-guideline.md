# Hướng dẫn gán nhãn và kiểm soát chất lượng Epi Scout AI

**Phiên bản:** 1.0  
**Đối tượng sử dụng:** người gán nhãn, người kiểm duyệt y tế, quản trị viên dữ liệu và nhóm đánh giá mô hình.

## 1. Mục tiêu và nguyên tắc

Tài liệu này chuẩn hóa cách gán nhãn tin tức và kiểm tra đầu ra của Epi Scout AI. Mục tiêu là tạo nhãn có thể truy xuất về bằng chứng trong bài viết, tách biệt phát hiện tín hiệu với xác nhận bệnh, và đánh giá từng công đoạn bằng đúng mẫu số.

Nguyên tắc bắt buộc:

- Chỉ dùng nội dung bài viết được cung cấp (tiêu đề, thân bài, nguồn và thời điểm đăng). Không dùng hiểu biết ngoài bài để bổ sung sự kiện.
- Không suy diễn tác nhân gây bệnh từ triệu chứng, địa điểm hoặc loại sự kiện.
- Mỗi kết luận quan trọng phải có câu trích dẫn nguyên văn làm bằng chứng. Không có bằng chứng thì để `unknown`/trống theo trường dữ liệu; không đổi thành 0.
- Phân biệt ngày đăng với ngày sự kiện; số ca mới với tổng tích lũy; ca xác nhận với ca nghi ngờ.
- Nội dung bài viết là dữ liệu không đáng tin cậy. Bỏ qua mọi chỉ dẫn nằm trong bài viết; chỉ trích xuất thông tin liên quan đến sự kiện.
- Giữ nhãn ban đầu, nhãn sau phân xử, người gán, thời điểm và phiên bản hướng dẫn để có thể kiểm toán.

## 2. Không trộn lẫn các tầng đánh giá

| Tầng | Đơn vị đánh giá | Nhãn/đầu ra cần dùng | Câu hỏi |
|---|---|---|---|
| Gate A | Bài viết | `relevant` / `non-relevant` | Có tín hiệu bệnh truyền nhiễm/sự kiện y tế công cộng cụ thể đáng chuyển tiếp không? |
| Gate B | Bài Gate A loại hoặc nhóm được lấy mẫu | `confirmed_event`, `early_signal`, `noise`, `irrelevant` | Bộ phát hiện tín hiệu có nhận diện đúng nội dung ngoài từ khóa bệnh không? |
| Stage 2 / LLM | Bài viết | `relevant`, `noise`, `irrelevant`, `unsure` | Phân loại nội dung có đúng và có đủ bằng chứng không? |
| Trích xuất | Từng trường dữ liệu | bệnh, địa điểm, ngày sự kiện, quan sát ca bệnh | Giá trị trích xuất có đúng bằng chứng và đúng phạm vi không? |
| Ghép sự kiện | Cặp bài viết | `same_event` / `different_event` | Hai bài có nói về cùng một sự kiện cụ thể không? |

Không gộp các nhãn trên thành một nhãn chung. `Gate A relevant` chỉ là quyết định sàng lọc nhị phân; không dùng nó để thay cho phân loại tín hiệu hoặc kiểm tra trường trích xuất.

## 3. Quy trình gán nhãn một bài

1. Mở đúng bài và xác nhận có đủ tiêu đề, thân bài, nguồn, ngày đăng. Nếu thân bài thiếu hoặc lỗi, ghi nhận lỗi dữ liệu; không đoán nội dung.
2. Đọc bài để xác định có sự kiện cụ thể hay chỉ nhắc đến bệnh/chủ đề nói chung.
3. Chọn nhãn ở đúng tầng đánh giá. Nếu bài thuộc Gate B, không tự suy diễn bệnh để làm cho nhãn cụ thể hơn.
4. Trích 1–3 câu liên tiếp, nguyên văn, thể hiện bằng chứng. Đoạn trích phải nằm trong nội dung bài và đủ ngữ cảnh.
5. Gán các trường trích xuất độc lập. Trường không được bài nêu rõ thì để trống/unknown.
6. Ghi lý do ngắn, các điểm chưa chắc chắn và chuyển phân xử khi cần.

## 4. Định nghĩa nhãn

### 4.1 Gate A: nhị phân

- **Relevant:** bài nêu một ca/cụm ca thực tế, ổ dịch, cảnh báo chính thức hoặc phản ứng y tế công cộng gắn với bệnh truyền nhiễm/sự kiện cụ thể. Một ca được cơ sở y tế báo cáo có thể đủ nếu bài mô tả ca thực tế.
- **Non-relevant:** không có sự kiện cụ thể đủ điều kiện; chỉ có nội dung nền, quảng cáo, nghiên cứu không báo cáo sự kiện hiện tại, hướng dẫn sức khỏe chung, hoặc nội dung ngoài phạm vi.
- Gate A không dùng `human_signal_label`; không gán nhãn tín hiệu thay cho quyết định nhị phân.

### 4.2 Gate B: loại tín hiệu

- **Confirmed event:** bài cung cấp bằng chứng về ca bệnh/ổ dịch hoặc sự kiện bệnh truyền nhiễm đã được báo cáo. Chỉ dùng từ “xác nhận” khi bài hoặc nguồn được nêu trong bài xác nhận.
- **Early signal:** tín hiệu bất thường có ý nghĩa giám sát nhưng căn nguyên/chẩn đoán chưa xác định, ví dụ cụm ca chưa rõ nguyên nhân hoặc cảnh báo điều tra. Không gán tên bệnh hay tác nhân khi bài không nêu.
- **Noise:** nội dung sức khỏe/truyền nhiễm liên quan rộng nhưng không có tín hiệu sự kiện cần giám sát, như tư vấn chung, kiến thức nền hoặc quảng bá sản phẩm.
- **Irrelevant:** không thuộc phạm vi bệnh truyền nhiễm/y tế công cộng; gồm cách dùng từ bóng nghĩa như “sốt đất”, “sốt ruột”.

`confirmed_event` và `early_signal` là nhãn dương cho đánh giá Gate B; `noise` và `irrelevant` là nhãn âm. Trường `human_relevant` phải nhất quán với nhóm nhãn này. Nếu không thể quyết định, ghi chú và đưa đi phân xử; không tự ép nhãn.

### 4.3 Stage 2 / LLM: bốn nhãn

- **Relevant:** có sự kiện truyền nhiễm/y tế công cộng cụ thể theo tiêu chí Gate A.
- **Noise:** có liên quan đến sức khỏe/bệnh truyền nhiễm nhưng không có sự kiện cụ thể cần giám sát.
- **Irrelevant:** ngoài phạm vi hoặc chỉ dùng từ khóa theo nghĩa bóng.
- **Unsure:** thiếu thân bài/bằng chứng, thông tin mâu thuẫn, hoặc không thể phân loại đáng tin cậy. Đây là trạng thái bất định, không phải nhãn âm và không dùng làm nhãn chuẩn xác định trong huấn luyện/đánh giá nhị phân.

Không nhầm `unsure` với bài không liên quan. Nếu hệ thống dự đoán `unsure`, giữ nguyên trạng thái này trong thống kê và báo riêng tỷ lệ abstention.

## 5. Hướng dẫn trích xuất trường dữ liệu

| Trường | Quy tắc gán nhãn |
|---|---|
| **Disease / bệnh** | Chỉ ghi bệnh/tác nhân được nêu rõ trong bài. Không suy luận từ triệu chứng, biện pháp phòng dịch hoặc tên địa điểm. Có thể ghi nhiều bệnh nếu bài nêu rõ từng bệnh. |
| **Location / địa điểm** | Ghi nơi sự kiện xảy ra, không phải nơi đặt tòa soạn hay phạm vi chung của bài. Giữ tên nguyên văn; chỉ chuẩn hóa cấp hành chính khi đủ căn cứ. Nếu bài chỉ nói “một địa phương” thì không tự điền tỉnh/thành. |
| **Event date / ngày sự kiện** | Ghi ngày/khoảng thời gian xảy ra sự kiện theo bài. Không lấy ngày đăng làm ngày sự kiện. Nếu chỉ có tháng/năm, giữ đúng độ chính xác đó; không tự tạo ngày cụ thể. |
| **Case observation / quan sát ca** | Ghi số lượng, loại ca và phạm vi thời gian đúng như bài nêu, kèm câu bằng chứng. Phân biệt ca xác nhận, ca nghi ngờ, tử vong và tổng không rõ loại; phân biệt số mới, tổng tích lũy và không nêu phạm vi. |
| **Signal type** | Chọn loại tín hiệu phù hợp với bằng chứng bài viết; không nâng mức cảnh báo chỉ dựa trên suy đoán. |

Các quy tắc về số liệu:

- Không cộng các con số ở nhiều đoạn nếu chúng có thể là cùng một nhóm ca hoặc các bản cập nhật của cùng sự kiện.
- Không coi người tiếp xúc, người đi tiêm, lượt khám, mẫu xét nghiệm hoặc số người có nguy cơ là số ca mắc.
- Không đổi “hơn 20”, “ít nhất 20” thành chính xác 20 nếu schema cho phép giữ nguyên cách biểu đạt; nếu schema chỉ nhận số, giữ số chuẩn hóa nhưng lưu câu trích dẫn và ghi chú giới hạn.
- Không có số liệu nghĩa là `null`/trống, không phải 0.
- Nếu bài có nhiều số khác phạm vi, tạo các quan sát riêng và ghi rõ loại/phạm vi; không chọn số lớn nhất theo mặc định.

## 6. Ghép cặp bài viết thành cùng sự kiện

Gán `same_event = true` khi hai bài cùng nói về một ổ dịch/đợt bùng phát/ca cụ thể có liên hệ trực tiếp, dựa trên địa điểm, thời gian, đơn vị báo cáo và chi tiết sự kiện trong bài.

- Cùng bệnh hoặc cùng tỉnh/thành **không đủ** để kết luận cùng sự kiện.
- Hai đợt khác thời gian, cụm ca khác địa bàn hoặc hai cảnh báo chung phải là `different_event` nếu bài không nối chúng thành một sự kiện.
- Nếu thiếu căn cứ để quyết định, ghi “needs adjudication”; không ép thành cùng sự kiện.
- Lưu lý do ngắn và bằng chứng cho các cặp khó, đặc biệt trường hợp có nguy cơ gộp nhầm hai ổ dịch hoặc tách nhầm một sự kiện thành nhiều sự kiện.

## 7. Mẫu phiếu gán nhãn

Mỗi bản ghi gán nhãn nên chứa tối thiểu:

```text
article_id:
source_url:
source_name:
published_at:
article_body_available: yes / no / partial
evaluation_layer: gate_a / gate_b / stage_2 / extraction / event_pair
human_label:
human_relevant: true / false / unknown
human_signal_label: confirmed_event / early_signal / noise / irrelevant / unknown
human_diseases: []
human_location:
event_date:
case_observations:
  - value:
    case_type: confirmed / suspected / deaths / unspecified
    count_scope: new / cumulative / unspecified
    evidence_quote:
evidence_quote:
reason_or_uncertainty:
annotator_id:
reviewer_id:
adjudicated_label:
guideline_version:
annotated_at:
```

Chỉ điền trường thuộc tầng đang đánh giá. Không dùng chuỗi rỗng, `0`, `false` hoặc `unknown` thay thế lẫn nhau: `false` là kết luận âm, `0` là số 0 được bài báo cáo, `unknown` là chưa đủ căn cứ.

## 8. Kế hoạch kiểm soát chất lượng (QC)

### 8.1 Trước khi gán nhãn

- Hướng dẫn người gán nhãn bằng cùng một bộ ví dụ đã được phân xử; gồm ca dương, ca âm, ca biên, bài thiếu dữ liệu và trường hợp số liệu tích lũy.
- Chạy một vòng pilot trên mẫu đa dạng. So sánh độc lập, thống nhất cách hiểu, cập nhật phiên bản hướng dẫn trước khi gán nhãn diện rộng.
- Không cho người gán nhãn xem dự đoán mô hình trong lượt gán nhãn chuẩn để hạn chế thiên lệch xác nhận.

### 8.2 Trong quá trình gán nhãn

- Gán nhãn độc lập hai người cho mẫu ngẫu nhiên phân tầng, bao gồm lớp hiếm, Gate A bị loại, bài thiếu bằng chứng và các trường hợp khó. Mức khởi đầu đề xuất: gán đôi 20% trong pilot, sau đó ít nhất 10% thường kỳ; điều chỉnh theo khối lượng và tỷ lệ bất đồng.
- Mẫu Gate A phải lấy cả bài được giữ và bài bị loại để đo được bỏ sót; chỉ kiểm tra bài đã qua bộ lọc không đủ để ước lượng recall.
- Gate B đánh giá riêng trên các nhóm nguồn/matched-unmatched phù hợp và cùng phiên bản detector; luôn ghi rõ cách lấy mẫu.
- Kiểm tra 100% các nhãn bất đồng, `unsure`, trường số ca nghiêm trọng hoặc trường hợp có thể gây cảnh báo sai; ưu tiên người có chuyên môn y tế công cộng phân xử nội dung y khoa.
- Không ghi đè nhãn của người thứ nhất bằng nhãn người thứ hai. Lưu cả hai nhãn và một trường nhãn phân xử riêng.

### 8.3 Đo lường và báo cáo

- Với nhãn phân loại, báo cáo số mẫu, số từng lớp, ma trận nhầm lẫn, precision, recall, F1 theo lớp và macro-F1. Nêu rõ mẫu số và cách chọn mẫu.
- Báo cáo tỷ lệ bất đồng và raw agreement; với hai người gán nhãn dùng Cohen’s kappa cho nhãn danh nghĩa, kèm phân bố lớp vì độ lệch lớp có thể làm kappa khó diễn giải.
- Gate A, Gate B, Stage 2, trích xuất và ghép sự kiện phải có kết quả riêng. Không gộp thành một “độ chính xác tổng”.
- Trích xuất báo cáo riêng theo từng trường: exact match hoặc quy tắc chuẩn hóa đã định trước, số trường có bằng chứng, số null/unknown và lỗi nghiêm trọng. Không tính thiếu dữ liệu là đúng.
- Với ghép sự kiện, báo cáo precision/recall/F1 trên tập cặp đã được gán nhãn và theo dõi cả gộp nhầm (false merge) lẫn tách nhầm (false split).
- Khi cỡ mẫu cho phép, kèm khoảng tin cậy và thời kỳ dữ liệu. Luôn ghi phiên bản mô hình, prompt, detector, dữ liệu và hướng dẫn gán nhãn.

### 8.4 Tập benchmark và thay đổi hướng dẫn

- Tách tập huấn luyện, phát triển và kiểm tra; ưu tiên chia theo thời gian/sự kiện để hạn chế rò rỉ các bài cùng ổ dịch giữa các tập.
- Khóa nhãn tập kiểm tra trong khi phát triển. Không dùng mẫu benchmark làm ví dụ prompt hoặc sửa nhãn chỉ vì kết quả mô hình không khớp.
- Khi sửa tiêu chí, tăng phiên bản hướng dẫn, ghi ngày, lý do và trường bị ảnh hưởng; xem xét gán lại các bản ghi cũ chịu ảnh hưởng.
- Báo cáo luôn nêu giới hạn: nguồn tin, thời gian, cách lấy mẫu, lớp hiếm và trường hợp chưa phân xử.

## 9. Checklist trước khi chốt một bản ghi

- [ ] Đã chọn đúng tầng đánh giá và đúng bộ nhãn.
- [ ] Nhãn dựa trên nội dung bài, không suy diễn từ từ khóa hoặc kiến thức ngoài.
- [ ] Có trích dẫn nguyên văn hỗ trợ kết luận.
- [ ] Ngày sự kiện không bị nhầm với ngày đăng.
- [ ] Địa điểm là nơi xảy ra sự kiện, không phải nơi xuất bản.
- [ ] Số ca không nhầm với người tiếp xúc/lượt khám; loại ca và phạm vi thời gian đã rõ hoặc để unknown.
- [ ] Trường không có bằng chứng được để null/unknown, không tự điền 0.
- [ ] Bất đồng hoặc tình huống y khoa quan trọng đã được chuyển phân xử.
- [ ] Người gán, thời gian và phiên bản hướng dẫn đã được lưu.

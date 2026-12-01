import feedparser
from sqlalchemy.orm import Session
from . import crud, models, schemas, event_service
from .html_utils import decode_html_entities, trim_feed_related_titles
from .google_news import resolve_google_news_url
from .stage1_context import is_advisory_without_outbreak_evidence
from .llm_prompt_rules import CONTEXT_ROUTE_CRITERIA, KEYWORD_ROUTE_CRITERIA, SYSTEM_PROMPT
from .article_content import fetch_article_content, valid_relevance_evidence, canonical_relevance_evidence, RELEVANCE_EVIDENCE_RULES
from .case_evidence import ground_disease_entries, source_date, source_location
from .signal_detector import DETECTOR_VERSION, detect_context_signal
from .disease_catalog import (
    LLM_DISEASE_RULES, canonical_disease, disease_names, keyword_aliases,
    normalize_disease_entries,
)
from datetime import datetime, timedelta
from urllib.parse import urlparse, quote, unquote
from email.utils import parsedate_to_datetime
import re
import html
import json
import os
import time
import unicodedata
import base64
import hashlib
import uuid
from dateutil import parser
import pytz
from bs4 import BeautifulSoup

# -------- GITHUB HELPERS (rs.py from nghait) --------
TZ_INFOS = {
    "UTC": pytz.utc,
    "EDT": pytz.timezone("America/New_York"),
    "EST": pytz.timezone("America/New_York"),
    "PDT": pytz.timezone("America/Los_Angeles"),
    "PST": pytz.timezone("America/Los_Angeles"),
    "CST": pytz.timezone("America/Chicago"),
    "CDT": pytz.timezone("America/Chicago"),
    "MST": pytz.timezone("America/Denver"),
    "MDT": pytz.timezone("America/Denver"),
    "BST": pytz.timezone("Europe/London"),
    "GMT": pytz.utc,
    "CET": pytz.timezone("Europe/Paris"),
    "CEST": pytz.timezone("Europe/Paris"),
    "ICT": pytz.timezone("Asia/Bangkok"),
    "SGT": pytz.timezone("Asia/Singapore"),
    "JST": pytz.timezone("Asia/Tokyo"),
    "IST": pytz.timezone("Asia/Kolkata"),
}

def parse_date_advanced(entry) -> datetime:
    """Tự viết hàm giải mã date bằng dateutil chống lỗi thư viện feedparser"""
    hcm_tz = pytz.timezone("Asia/Ho_Chi_Minh")
    date_string = entry.get("published", "") or entry.get("updated", "")
    if not date_string:
        return datetime.now(hcm_tz)
    try:
        dt = parser.parse(date_string, tzinfos=TZ_INFOS)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=pytz.utc)
        return dt.astimezone(hcm_tz)
    except ValueError:
        return datetime.now(hcm_tz)

def get_source_url(source_url: str) -> str:
    """Return the publisher URL when Google News can be resolved."""
    source_url = source_url.strip()
    if re.fullmatch(r"AU_[A-Za-z0-9_-]+", source_url):
        article_id = source_url.encode("ascii")
        size = len(article_id)
        length = bytearray()
        while size >= 0x80:
            length.append((size & 0x7F) | 0x80)
            size >>= 7
        length.append(size)
        token = base64.urlsafe_b64encode(b"\x08\x13\x22" + bytes(length) + article_id).decode("ascii").rstrip("=")
        source_url = f"https://news.google.com/rss/articles/{token}?oc=5"

    parsed = urlparse(source_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return resolve_google_news_url(source_url)

# --------------------------------

import requests
from ...core.logger import get_logger
from sentence_transformers import SentenceTransformer, util
from ...utils.vietnam_provinces import parse_location_list, extract_locations_from_text

logger = get_logger("backend.news.crawler")

# --- Global Flags ---
is_scanning_flag = False

# --- Global Embedding Model (Lazy Loaded) ---
_embedding_model = None

def get_embedding_model() -> SentenceTransformer:
    global _embedding_model
    if _embedding_model is None:
        logger.info("Initializing SentenceTransformer (bge-m3)...")
        _embedding_model = SentenceTransformer("BAAI/bge-m3")
    return _embedding_model

def fetch_sapo(url: str) -> str | None:
    """Fetch and return a clean article lead, or ``None`` when unavailable."""
    try:
        resp = requests.get(
            url,
            timeout=5,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/121.0.0.0 Safari/537.36"
                )
            },
        )
        resp.raise_for_status()

        # Some publishers redirect missing articles to their home page. Its
        # description and forms must not be treated as the article lead.
        requested_path = urlparse(url).path.rstrip("/")
        final_path = urlparse(resp.url).path.rstrip("/")
        if requested_path and requested_path != final_path:
            return None

        soup = BeautifulSoup(resp.content, "html.parser")

        def valid_candidate(value: str | None) -> str | None:
            candidate = normalize_text(value or "")
            if not 30 <= len(candidate) <= 1000:
                return None
            normalized = candidate.casefold()
            boilerplate = (
                "vui lòng điền đầy đủ thông tin",
                "đăng ký để nhận bản tin",
                "nội dung đang được cập nhật",
                "trình duyệt của bạn không hỗ trợ",
            )
            if any(marker in normalized for marker in boilerplate):
                return None
            return candidate[:500]

        # Metadata is usually cleaner than the page body and does not include
        # related-story blocks nested beside the visible lead.
        for selector in (
            'meta[property="og:description"]',
            'meta[name="description"]',
            'meta[name="twitter:description"]',
        ):
            element = soup.select_one(selector)
            candidate = valid_candidate(element.get("content") if element else None)
            if candidate:
                return candidate

        for element in soup(["script", "style", "noscript", "header", "footer", "nav", "aside"]):
            element.decompose()
        _strip_structural_noise(soup)

        for selector in (
            ".article_footer", ".article-footer", ".related-news", ".related_news",
            ".article_tag", ".article-tag", "#comment", "#ads", ".ads",
            "div[id*='adsweb']", "div[class*='related']", "div[class*='relate']",
            "[data-source*='related']", "[data-tag*='related']",
            ".box_comment_vne", ".box-tinlienquanv2", ".box-item-vne",
            "article.story", ".story",
        ):
            for element in soup.select(selector):
                element.decompose()

        # Exact selectors avoid generic containers such as ``description`` or
        # ``content`` that often wrap forms, recommendations, or the whole page.
        for selector in (
            ".sapo", ".lead", ".article-sapo", ".article_sapo",
            ".article-desc", ".article_description", ".detail-sapo",
        ):
            for element in soup.select(selector):
                candidate = valid_candidate(element.get_text(separator=" ", strip=True))
                if candidate:
                    return candidate

        for selector in (
            ".article-body p", ".article_body p", ".article-content p",
            ".post-content p", ".entry-content p", ".detail-content p",
        ):
            for element in soup.select(selector):
                candidate = valid_candidate(element.get_text(separator=" ", strip=True))
                if candidate:
                    return candidate
        return None
    except Exception as exc:
        logger.debug(f"Failed to fetch sapo for {url}: {exc}")
        return None

# ---------------------------------------------------------------------------
# Keyword filter lists
# ---------------------------------------------------------------------------

# Hard-exclude on title only — lifestyle / ads / personal advice.
# Intentionally narrow: loại sai còn nguy hiểm hơn giữ thừa,
# vì LLM sẽ xử lý phần còn lại.
HARD_EXCLUDE_TITLE_TERMS = [
    "nên ăn gì", "uống gì", "làm đẹp", "giảm cân",
    "thực phẩm chức năng", "bí quyết", "mẹo hay", "mẹo vặt",
    "review ", "quảng cáo", "khuyến mãi", "24/7", "infographic",
    "dấu hiệu sớm", "dấu hiệu", "tư vấn bác sĩ", "kinh nghiệm",
    "hướng dẫn", "linh vật", "lao động", "bài thuốc dân gian",
    "lao lý", "lao đao", "lao vào", "lao đến", "lao đi", "loa từ",
    "lao xuống", "lao lên", "lao về", "lao bảo", "lao thẳng", "lao vào",
    "có chữa khỏi không", "đề cử", "hiệu quả", "giúp trị khỏi", 
    "tin tức sáng", "tin tức 24h", "tin tức hôm nay", "tin tức chiều",
    "hồi sinh", "hội thảo", "hội nghị", "lao như", "giành giật",
    "clip", "nổ súng", "lao sang", "lao ra", "lao thẳng", "lao về phía",
    "lao tới", "kết thúc ", "nâng cao", "lao khỏi", "video", "lao qua",
    "mô tả", "miêu tả", "buôn lậu", "gây sốt", "nhập lậu", "vàng lậu",
    "sốt ruột", "sốt mạng"
]

# Context terms that raise the epidemiological signal score
EPIDEMIC_CONTEXT_TERMS = [
    "bệnh", "dịch", "ổ dịch", "ca bệnh", "ca mắc", "nhiễm", "lây", "lây lan",
    "virus", "vi rút", "xét nghiệm", "dương tính", "tử vong", "nhập viện",
    "điều trị", "triệu chứng", "bùng phát", "kiểm soát", "giám sát", "khẩn cấp",
    "y tế", "truyền nhiễm", "nghi nhiễm", "ca tử vong", "ngộ độc",
]

# Context terms that reduce the signal score (lifestyle / non-epidemic / advisory usage)
NON_EPIDEMIC_CONTEXT_TERMS = [
    "đau", "nhức", "vùng kín", "tinh hoàn", "sinh lý", "nam sinh", "quan hệ",
    "thẩm mỹ", "làm đẹp", "giảm cân", "thực đơn", "món ăn", "ăn uống", "tâm lý",
    "chuyện ấy", "sẹo", "da mặt", "mụn", "xương khớp", "phòng the",
    "tư vấn", "hướng dẫn", "cách phòng", "nhầm với", "bài thuốc", 
    "chữa bệnh", "tự chữa", "cách giải quyết", "có gì đặc biệt",
    "cách tốt nhất", "dễ nhầm lẫn"
]

# ---------------------------------------------------------------------------
# Extended Scan deduplication config
# ---------------------------------------------------------------------------
MATCH_THRESHOLD_EXTENDED = 0.8  # Tự động lọc các bài báo mở rộng có độ tương đồng > 0.8

# ---------------------------------------------------------------------------
# LLM re-check config
# ---------------------------------------------------------------------------
LLM_RECHECK_ENABLED = os.getenv("LLM_RECHECK_ENABLED", "false").lower() == "true"
GATE_B_ENABLED = os.getenv("GATE_B_ENABLED", "true").lower() == "true"
GATE_B_LLM_ENABLED = os.getenv("GATE_B_LLM_ENABLED", "false").lower() == "true"
_gate_b_allowlist_raw = os.getenv("GATE_B_LLM_FEED_ALLOWLIST", "").strip()
GATE_B_LLM_FEED_ALLOWLIST = (
    {"*"} if _gate_b_allowlist_raw == "*"
    else {feed.strip() for feed in _gate_b_allowlist_raw.split(",") if feed.strip()}
)
LLM_RECHECK_MODEL = os.getenv("LLM_RECHECK_MODEL", "").strip()
LLM_FALLBACK_MODEL = os.getenv("LLM_FALLBACK_MODEL", "").strip()
LLM_RECHECK_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
LLM_RECHECK_BASE_URL = os.getenv("OPENAI_BASE_URL", "").rstrip("/")
LLM_RECHECK_TIMEOUT_SECONDS = int(os.getenv("LLM_RECHECK_TIMEOUT_SECONDS", "20"))
LLM_REASONING_EFFORT = os.getenv("LLM_REASONING_EFFORT", "").strip()
LLM_MAX_INPUT_BYTES = max(0, int(os.getenv("LLM_MAX_INPUT_BYTES", "0")))
LLM_CIRCUIT_BREAKER_THRESHOLD = max(int(os.getenv("LLM_CIRCUIT_BREAKER_THRESHOLD", "3")), 1)
LLM_MAX_RETRIES = max(int(os.getenv("LLM_MAX_RETRIES", "2")), 1)
LLM_RECHECK_RATE_LIMIT_COOLDOWN_SECONDS = int(
    os.getenv("LLM_RECHECK_RATE_LIMIT_COOLDOWN_SECONDS", "300")
)
LLM_RECHECK_TIMEOUT_COOLDOWN_SECONDS = int(
    os.getenv("LLM_RECHECK_TIMEOUT_COOLDOWN_SECONDS", "60")
)
LLM_FEW_SHOT_DATASET_PATH = os.getenv("LLM_FEW_SHOT_DATASET_PATH", "data/llm_evaluation_dataset.xlsx").strip()
LLM_FEW_SHOT_DATASET_MAX_EXAMPLES = min(
    max(int(os.getenv("LLM_FEW_SHOT_DATASET_MAX_EXAMPLES", "5")), 0),
    5,
)

# ---------------------------------------------------------------------------
# LLM prompt constants  (defined at module level → zero per-call overhead)
# ---------------------------------------------------------------------------

LLM_SYSTEM_PROMPT = SYSTEM_PROMPT

# Few-shot examples (7 examples covering 4 labels):
#   2 relevant  (ổ dịch cụ thể + nhiều bệnh cùng lúc)
#   2 noise     (tư vấn cá nhân + bài dịch vụ/so sánh)
#   1 irrelevant (tổng kết lịch sử hoàn toàn không liên quan)
#   1 unsure    (thông tin mơ hồ, chưa xác nhận)
_FEW_SHOT_BLOCK = """
## Ví dụ tham khảo

### Ví dụ 1 — relevant (ổ dịch cụ thể, có số liệu mới)
Tiêu đề: Hà Nội, TP.HCM ghi nhận thêm 23 ca sốt xuất huyết trong một tuần, cảnh báo bùng phát
Tóm tắt: CDC xác nhận phát sinh 23 ca mắc mới bệnh sốt xuất huyết tại hai thành phố.
→ {"label":"relevant","normalized_title":"Dịch sốt xuất huyết tại Hà Nội và TP.HCM","matched_keywords":["sốt xuất huyết"],"location":"Hà Nội, TP.HCM","diseases":[{"disease_name":"sốt xuất huyết","cumulative_cases":0,"new_cases":23,"suspected_cases":0,"case_status":"confirmed","event_start_date":null,"event_end_date":null}],"severity":"medium","reason":"Ổ dịch cụ thể, nói rõ số ca phát sinh mới tại nhiều tỉnh."}

### Ví dụ 2 — relevant (bài đề cập NHIỀU BỆNH cùng lúc — TÁCH RIÊNG từng bệnh)
Tiêu đề: Phát hiện ổ dịch thuỷ đậu tại một điểm trường tiểu học ở Đắk Lắk
Tóm tắt: Đến nay, tại ổ dịch này đã ghi nhận 26 trường hợp mắc bệnh thủy đậu (23 học sinh, 3 giáo viên), 1 trường hợp mắc bệnh tay chân miệng.
→ {"label":"relevant","normalized_title":"Dịch thủy đậu và tay chân miệng tại trường học ở Đắk Lắk","matched_keywords":["thủy đậu","tay chân miệng"],"location":"Đắk Lắk","diseases":[{"disease_name":"thủy đậu","cumulative_cases":26,"new_cases":0,"suspected_cases":0,"case_status":"confirmed","event_start_date":null,"event_end_date":null},{"disease_name":"tay chân miệng","cumulative_cases":0,"new_cases":1,"suspected_cases":0,"case_status":"confirmed","event_start_date":null,"event_end_date":null}],"severity":"medium","reason":"Ổ dịch trường học, nhiều loại bệnh cùng được ghi nhận."}

### Ví dụ 8 — relevant (CHỈ CÓ CA NGHI NHIỄM, KHÔNG CÓ CA XÁC NHẬN)
Tiêu đề: Congo ghi nhận 1.028 trường hợp nghi nhiễm Ebola
Tóm tắt: Bộ Y tế Congo cho biết có 1.028 trường hợp nghi nhiễm Ebola, trong đó 24 ca đã được xác nhận dương tính.
→ {"label":"relevant","normalized_title":"Dịch Ebola bùng phát tại Congo","matched_keywords":["Ebola"],"location":"Congo","diseases":[{"disease_name":"Ebola","cumulative_cases":24,"new_cases":0,"suspected_cases":1028,"case_status":"confirmed+suspected","event_start_date":null,"event_end_date":null}],"severity":"high","reason":"1.028 ca nghi nhiễm nhưng CHỈ 24 ca xác nhận, phân biệt rõ."}

### Ví dụ 9 — relevant (BÀI CHỈ NÓI CA NGHI NHIỄM, KHÔNG CÓ SỐ XÁC NHẬN)
Tiêu đề: TP.HCM phát hiện 15 trường hợp nghi nhiễm cúm A/H5N1
Tóm tắt: Sở Y tế TP.HCM đang theo dõi 15 trường hợp nghi nhiễm cúm A/H5N1, chưa có ca nào được xác nhận.
→ {"label":"relevant","normalized_title":"Nghi nhiễm cúm A/H5N1 tại TP.HCM","matched_keywords":["cúm A/H5N1"],"location":"TP.HCM","diseases":[{"disease_name":"cúm A/H5N1","cumulative_cases":0,"new_cases":0,"suspected_cases":15,"case_status":"suspected_only","event_start_date":null,"event_end_date":null}],"severity":"medium","reason":"15 ca nghi nhiễm, chưa xác nhận. Số xác nhận = 0."}

### Ví dụ 3 — noise (tư vấn điều trị cá nhân — có đề cập bệnh nhưng không có sự kiện dịch tễ)
Tiêu đề: 5 sai lầm thường gặp khi điều trị sốt xuất huyết tại nhà
Tóm tắt: Nhiều người tự ý uống thuốc hạ sốt gây nguy hiểm, chuyên gia chỉ ra 5 lỗi phổ biến.
→ {"label":"noise","normalized_title":"","matched_keywords":[],"location":"unknown","diseases":[],"severity":null,"reason":"Bài tư vấn điều trị cá nhân, tên bệnh chỉ là ngữ cảnh, không có ổ dịch."}

### Ví dụ 4 — noise (bài dịch vụ / dinh dưỡng — dùng tên bệnh để so sánh hoặc tiếp thị)
Tiêu đề: Bị sốt xuất huyết nên ăn gì để mau khỏi?
Tóm tắt: Chuyên gia dinh dưỡng gợi ý thực đơn cho bệnh nhân sốt xuất huyết đang hồi phục tại nhà.
→ {"label":"noise","normalized_title":"","matched_keywords":[],"location":"unknown","diseases":[],"severity":null,"reason":"Bài dịch vụ/dinh dưỡng, tên bệnh chỉ là bối cảnh tư vấn."}

### Ví dụ 5 — noise (thảo luận / so sánh — đề cập bệnh như ví dụ minh họa)
Tiêu đề: Vì sao sốt xuất huyết nguy hiểm hơn COVID-19 ở trẻ em?
Tóm tắt: Bài viết phân tích, so sánh mức độ nguy hiểm của hai bệnh, không báo cáo ca bệnh cụ thể.
→ {"label":"noise","normalized_title":"","matched_keywords":[],"location":"unknown","diseases":[],"severity":null,"reason":"Bài thảo luận/so sánh, đề cập bệnh để minh họa, không có sự kiện dịch tễ."}

### Ví dụ 6 — irrelevant (bài hoàn toàn không liên quan — tổng kết lịch sử xa)
Tiêu đề: Nhìn lại đại dịch COVID-19: 3 năm Việt Nam ứng phó như thế nào?
Tóm tắt: Bài viết tổng kết quá trình chống dịch COVID 2020–2023, các bài học cho tương lai.
→ {"label":"irrelevant","normalized_title":"","matched_keywords":[],"location":"unknown","diseases":[],"severity":null,"reason":"Tổng kết lịch sử xa, không có sự kiện đang diễn ra."}

### Ví dụ 7 — unsure (thông tin mơ hồ, chưa xác nhận chính thức)
Tiêu đề: Xuất hiện bệnh lạ tại miền Trung khiến nhiều người lo ngại
Tóm tắt: Một số người dân phản ánh triệu chứng bất thường, ngành y tế địa phương đang xác minh.
→ {"label":"unsure","normalized_title":"","matched_keywords":["bệnh lạ"],"location":"miền Trung","diseases":[{"disease_name":"bệnh lạ","cumulative_cases":0,"new_cases":0,"event_start_date":null,"event_end_date":null}],"severity":null,"reason":"Chưa có xác nhận chính thức, cần theo dõi thêm."}

### Ví dụ 10 — noise (độc giả hỏi về mẹo ăn uống, tên tuổi và địa chỉ không phải ca bệnh báo cáo)
Tiêu đề: Canh giá đỗ, huyết heo có giúp nhanh khỏi cúm?
Tóm tắt: Tôi mắc cúm A, vợ khuyên mua giá đỗ và huyết heo nấu canh để bệnh nhanh khỏi. Cách này có hiệu quả không? (Huy Minh, 45 tuổi, Thanh Hóa)
→ {"label":"noise","normalized_title":"","matched_keywords":[],"location":"unknown","diseases":[],"severity":null,"reason":"Hỏi đáp dinh dưỡng cá nhân, không có sự kiện dịch tễ."}

### Ví dụ 11 — relevant (báo cáo chùm ca từ cơ quan y tế)
Tiêu đề: Thanh Hóa ghi nhận thêm 15 ca mắc cúm A phải nhập viện
Tóm tắt: CDC tỉnh Thanh Hóa cho biết vừa phát hiện chùm 15 ca mắc cúm A tại một trường mầm non.
→ {"label":"relevant","normalized_title":"Chùm 15 ca cúm A tại trường mầm non ở Thanh Hóa","matched_keywords":["cúm A"],"location":"Thanh Hóa","diseases":[{"disease_name":"cúm A","cumulative_cases":0,"new_cases":15,"suspected_cases":0,"case_status":"confirmed","event_start_date":null,"event_end_date":null}],"severity":"medium","reason":"CDC báo cáo chùm 15 ca cúm A tại trường mầm non."}

### Ví dụ bổ sung — relevant (công văn hỏa tốc chính thức, chưa có ca bệnh được báo cáo)
Tiêu đề: Bộ Y tế ra công văn hỏa tốc yêu cầu chủ động phòng chống bệnh do virus Ebola
Tóm tắt: Cục Quản lý Khám, chữa bệnh ban hành công văn hỏa tốc gửi các cơ sở y tế, yêu cầu tăng cường giám sát và sàng lọc nghiêm ngặt bệnh Ebola.
→ {"label":"relevant","relevance_evidence":{"signal_type":"official_alert","quote":"Cục Quản lý Khám, chữa bệnh ban hành công văn hỏa tốc gửi các cơ sở y tế, yêu cầu tăng cường giám sát và sàng lọc nghiêm ngặt bệnh Ebola."},"normalized_title":"Công văn hỏa tốc tăng cường giám sát Ebola","matched_keywords":["Ebola"],"location":"unknown","diseases":[{"disease_name":"Ebola","cumulative_cases":0,"new_cases":0,"suspected_cases":0,"case_status":"unknown","event_start_date":null,"event_end_date":null}],"severity":"medium","reason":"Công văn khẩn chính thức yêu cầu tăng cường giám sát và sàng lọc Ebola."}

### Ví dụ 12 — noise (di chứng cá nhân của bệnh cũ, không phải ca mắc mới)
Tiêu đề: Thay khớp gối trái cho người phụ nữ liệt chân phải
Tóm tắt: Bà 63 tuổi bị liệt chân phải từ nhỏ do bại liệt; hiện được phẫu thuật thay khớp gối trái vì thoái hóa sau nhiều năm chịu lực.
Từ khóa ứng viên: sốt, bại liệt
→ {"label":"noise","normalized_title":"","matched_keywords":[],"location":"unknown","diseases":[],"severity":null,"reason":"Bài nói về di chứng bại liệt từ nhỏ và phẫu thuật thoái hóa khớp, không có ca mắc mới hay sự kiện dịch tễ."}
""".strip()

_CRITERIA_BLOCK = f"""
## Tiêu chí phân loại

{KEYWORD_ROUTE_CRITERIA}

**noise** — Bài CÓ ĐỀ CẬP tên dịch bệnh nhưng không có sự kiện dịch tễ thực. Gồm:
- Tư vấn cá nhân: "nên ăn gì", "uống gì", "mẹo hay", "bí quyết", "kinh nghiệm", "hướng dẫn", "5 sai lầm", "7 lưu ý".
- Bài dịch vụ / quảng cáo / review sản phẩm có nhắc đến bệnh như ngữ cảnh.
- Bài thảo luận, so sánh hoặc giải thích triệu chứng — bệnh được nhắc để minh họa, không có ca mắc.
- Bài thuốc dân gian, trị mẹo không có bằng chứng dịch tễ cụ thể.
- Bài kể tiền sử bệnh cá nhân, bệnh mắc từ nhỏ, di chứng hoặc điều trị/phẫu thuật hậu quả của bệnh cũ không phải ca mắc mới. Chỉ chọn relevant nếu bài nêu rõ một ca mới hoặc sự kiện dịch tễ hiện tại.
- Hỏi đáp độc giả / bác sĩ trả lời: "Tôi mắc cúm A", "Con tôi bị sốt" trong câu hỏi tư vấn KHÔNG phải ca bệnh báo cáo dịch tễ. Tên, tuổi, địa chỉ người hỏi (ví dụ "Huy Minh, 45 tuổi, Thanh Hóa") KHÔNG được dùng làm số ca hoặc địa điểm dịch tễ.
- Các bài hỏi ăn gì, kiêng gì, nấu canh, xông hơi, có giúp nhanh khỏi bệnh không là noise nếu không có báo cáo dịch tễ độc lập.
- Với noise hoặc irrelevant: bắt buộc matched_keywords=[], diseases=[], normalized_title="", location="unknown", severity=null; không suy ra 1 ca từ người gửi câu hỏi.
- **PHÂN BIỆT noise vs irrelevant:** Nếu tên bệnh XUẤT HIỆN trong bài → noise. Nếu bài hoàn toàn không liên quan đến y tế / dịch bệnh → irrelevant.

**irrelevant** — Bài KHÔNG liên quan đến dịch bệnh (PHẢI LOẠI BỎ):
- Tổng kết lịch sử lâu đời, hồi ký, không có sự kiện đang diễn ra.
- Bài xã hội/hành động: "lao động", "lao lý", "lao đao", "lao vào"...
- Không có keyword dịch bệnh nào trong bài.
- **QUY TẮC BỆNH CHÍNH:** Nếu bệnh chính của bài (ví dụ: Melioidosis) KHÔNG trong danh sách keyword → irrelevant, dù có nhắc biến chứng trùng keyword.

**unsure** — bài có dấu hiệu về một sự kiện mắc mới/ổ dịch/thống kê cụ thể nhưng thông tin đầu vào quá mơ hồ hoặc không đủ để xác định đó có phải sự kiện thực tế hay không. Không dùng unsure chỉ vì bài thiếu một số chi tiết phụ nếu sự kiện đã rõ.

## QUY TẮC XÁC ĐỊNH BỆNH (CỰC KỲ QUAN TRỌNG)

Khi trích xuất 'disease_name' từ mảng 'diseases', bạn PHẢI xác nhận từ khóa đó thực sự là TÊN BỆNH, không phải từ đồng nghĩa hoặc ngữ cảnh khác:
### Ví dụ về từ KHÔNG PHẢI bệnh (LOẠI BỎ):
- **"lao"** trong ngữ cảnh: "lao động", "lao xuống", "lao lực", "lao tâm", "lao đao", "lao vào"→ LOẠI (không phải bệnh lao)
- **"sốt"** trong ngữ cảnh: "sốt đất", "cơn sốt giá cả", "sốt vé", "sốt hàng", "sốt ruột" → LOẠI (không phải bệnh sốt)
- **"cúm"** trong ngữ cảnh: "cúm giá", "cúm cầu" → LOẠI (không phải cúm)
- **"ho"** trong ngữ cảnh: "hoàn thành", "hoa hồng" → LOẠI (không phải bệnh ho)

### Cách xác định:
1. **Xem ngữ cảnh trong câu**: Từ khóa có đi với các từ chỉ bệnh không? (VD: "mắc bệnh lao", "nhiễm bệnh lao", "bệnh lao", "ca bệnh lao", "ổ dịch lao")
2. **Xem có số liệu ca bệnh không**: Nếu có "X ca", "X người mắc", "X bệnh nhân" → có khả năng là bệnh thật
3. **Xem có từ chỉ địa điểm dịch tễ không**: "tại X", "ở X", "tỉnh X", "thành phố X"
4. **Xem có từ chỉ thời gian dịch tễ không**: "hôm nay", "tuần này", "tháng này", "ghi nhận", "phát hiện"

### QUYẾT ĐỊNH:
- Nếu KHÔNG chắc chắn → KHÔNG cho vào 'diseases', để mảng rỗng.
- Nếu từ khóa trong ngữ cảnh rõ ràng là hoạt động/hành động/tiếng Việt thuần → LOẠI BỎ.
- Chỉ ghi nhận 'disease_name' khi có bằng chứng rõ ràng đang nói về BỆNH truyền nhiễm.
""".strip()

_SCHEMA_BLOCK = """
## Output schema (JSON hợp lệ — không thêm bất kỳ text nào ngoài JSON)
{
  "label": "relevant" | "noise" | "irrelevant" | "unsure",
  "relevance_evidence": {"signal_type": "case_report|outbreak|official_alert|field_response", "quote": "Trích nguyên văn 30-1500 ký tự từ thân bài chứng minh relevant; null nếu không relevant"},
  "normalized_title": "<Sinh một tiêu đề CHUẨN HÓA ngắn gọn (tối đa 15 từ) cho sự kiện dịch tễ này. VD: 'Dịch Ebola bùng phát tại CHDC Congo' — dùng để gom các bài báo cùng sự kiện. Nếu không phải relevant, ghi ''>",
  "matched_keywords": [<chỉ chọn từ danh sách keyword bên dưới, mảng rỗng nếu irrelevant>],
  "location": "<Tỉnh/thành phố ghi cách nhau bằng dấu phẩy. Nếu không có địa điểm mắc bệnh, ghi 'unknown'>",
  "diseases": [
    {
      "disease_name": "<tên bệnh, PHẢI nằm trong danh sách keyword bên dưới>",
      "cumulative_cases": <số nguyên — CHỈ đếm ca ĐÃ XÁC NHẬN (confirmed), 0 nếu không đề cập hoặc chỉ có ca nghi nhiễm>,
      "new_cases": <số nguyên — CHỈ đếm ca mới ĐÃ XÁC NHẬN (confirmed), 0 nếu không đề cập hoặc chỉ có ca nghi nhiễm>,
      "suspected_cases": <số nguyên — số ca NGHI NHIỄM (suspected/probable/chưa xác nhận), 0 nếu không đề cập>,
      "case_status": "<confirmed | suspected_only | confirmed+suspected | unknown>",
      "event_start_date": "<YYYY-MM-DD tương ứng với thời gian bắt đầu sự kiện thực tế được nhắc đến, null nếu không rõ>",
      "event_end_date": "<YYYY-MM-DD tương ứng với thời gian kết thúc sự kiện, null nếu không rõ>",
      "observations": [{"reported_value": 120, "case_type": "confirmed|suspected|total_unspecified|deaths", "count_scope": "new|cumulative|period_total|unknown", "report_period_start": "YYYY-MM-DD|null", "report_period_end": "YYYY-MM-DD|null", "location": "địa bàn gắn trực tiếp với số này", "evidence_quote": "đoạn nguyên văn <=300 ký tự trong title hoặc summary chứa số này"}]
    }
  ],
  "validation_note": "<Giải thích ngắn tại sao bạn chọn các số liệu này, ĐẶC BIỆT giải thích cách bạn phân biệt ca xác nhận vs ca nghi nhiễm>",
  "severity": "low" | "medium" | "high" | null,
  "reason": "<tối đa 20 từ tiếng Việt>"
}

**QUY TẮC PHÂN BIỆT CA XÁC NHẬN vs CA NGHI NHIỄM (CỰC KỲ QUAN TRỌNG — ƯU TIÊN CAO NHẤT):**
- **CA XÁC NHẬN (confirmed)**: Là ca đã được xét nghiệm dương tính, đã được cơ quan y tế công bố chính thức. Từ khóa nhận biết: "xác nhận", "dương tính", "confirmed", "positive", "ca mắc", "ca bệnh", "đã xác nhận", "kết quả xét nghiệm dương tính".
- **CA NGHI NHIỄM (suspected)**: Là ca chưa có kết quả xét nghiệm hoặc đang chờ xác nhận. Từ khóa nhận biết: "nghi nhiễm", "nghi ngờ", "nghi mắc", "suspected", "probable", "trường hợp nghi", "chưa xác nhận", "đang theo dõi", "đang chờ kết quả".
- **QUY TẮC VÀNG**: Nếu bài báo chỉ nói "X trường hợp nghi nhiễm" mà KHÔNG nói rõ bao nhiêu ca đã xác nhận → cumulative_cases = 0, new_cases = 0, suspected_cases = X.
- **QUY TẮC KẾT HỢP**: Nếu bài báo nói "X trường hợp nghi nhiễm, trong đó Y ca đã xác nhận" → cumulative_cases = Y (chỉ số xác nhận), suspected_cases = X (tổng nghi nhiễm).
- **TUYỆT ĐỐI KHÔNG** lấy số ca nghi nhiễm gán vào cumulative_cases hoặc new_cases.

**QUY TẮC BÓC TÁCH SỐ CA CỦA MẢNG 'diseases' (CỰC KỲ QUAN TRỌNG):**
- Với số lũy kế, đặt count_scope=cumulative trong observations; KHÔNG cộng với số ca mới hoặc số của bài khác. Trích nguyên văn evidence_quote từ title hoặc summary.
- Trích cả số lũy kế và số trong kỳ thành các observation riêng; giữ rõ count_scope và report_period, không cộng hoặc chia đều.
- CHÚ Ý VỀ THỜI GIAN SỰ KIỆN (event_start_date, event_end_date): Trích xuất chính xác thời gian thực tế mà sự kiện bùng phát (vd: "hôm qua", "tuần trước" phải được quy đổi ra ngày YYYY-MM-DD dựa trên ngữ cảnh). Nếu sự kiện đã quá cũ, hệ thống sẽ tự động lọc. Mọi từ khóa ngoại ngữ (ví dụ flu, dengue) phải được quy chuẩn thành tiếng Việt (cúm, sốt xuất huyết).
- **QUY TẮC VỀ BIẾN CHỨNG/TRIỆU CHỨNG (QUAN TRỌNG):** Tuyệt đối KHÔNG đưa các triệu chứng hoặc biến chứng (ví dụ: sốc nhiễm khuẩn, suy thận) vào danh sách 'diseases' nếu bài báo đang nói về một bệnh chính khác (ví dụ: Melioidosis, Sốt xuất huyết). Chỉ ghi nhận bệnh chính là đối tượng đang được giám sát.
- Nếu bài chỉ đề cập MỘT bệnh: mảng có 1 phần tử.
- Nếu bài đề cập NHIỀU bệnh: tạo một phần tử riêng cho MỖI bệnh. KHÔNG gộp số ca.
- Mỗi phần tử PHẢI có trường 'disease_name' khớp với một keyword.
""".strip()

_NUMERIC_EVIDENCE_RULES = """
## Kiểm tra dữ kiện trước khi trả JSON (áp dụng cả Cửa A và Cửa B)
- Đọc chẩn đoán/kết luận cuối cùng. Một bệnh chỉ được gia đình nghi ngờ, đã bị
  bác sĩ loại trừ hoặc nằm trong câu phủ định không phải bệnh thực tế của ca này.
- disease_name và matched_keywords ở Cửa A phải chọn nguyên tên trong danh sách
  keyword được phép; không tự đổi thành tên khác dù tên đó xuất hiện trong bài.
- Với mỗi số, xác định đúng đại lượng trong câu nguồn: ca mắc, nghi nhiễm,
  tử vong, tuổi, người tiếp xúc hay đại lượng khác. Tuổi, số người tiếp xúc,
  số ngày điều trị, phần trăm và số thứ tự không được biến thành số ca mắc.
- Số tử vong chỉ thuộc observation case_type=deaths. Không dùng số tử vong
  làm new_cases, cumulative_cases hoặc observation confirmed/total_unspecified.
- new_cases chỉ dành cho ca mắc được nói rõ là mới; cumulative_cases chỉ dành
  cho số ca mắc lũy kế được nguồn nêu rõ. Số ca trong một kỳ chưa rõ mới/lũy kế
  giữ trong observations với count_scope=period_total hoặc unknown; không tự
  cộng số ca mới với lũy kế và không gán cùng một số cho nhiều loại bệnh.
- Mỗi observation dương phải trích nguyên văn câu chứa số và đại lượng tương
  ứng. Nếu không có câu chứng minh, bỏ observation đó thay vì đoán hoặc tính.
- Không tự chọn năm từ kiến thức ngoài bài hoặc từ ngày hiện tại. Ngày chỉ có
  ngày-tháng, mốc hôm qua/tuần trước hoặc 'năm nay' không đủ căn cứ quy đổi khi
  chưa có mốc ngày xuất bản đầy đủ; để các trường ngày tương ứng là null.
""".strip()

_GATE_B_CRITERIA = f"""
{CONTEXT_ROUTE_CRITERIA}
Tín hiệu động vật/môi trường hoặc phản ứng chống dịch chỉ relevant khi gắn với
một nghi vấn cụ thể về ca mới/chùm ca/bùng phát hoặc thống kê dịch tễ; cảnh báo
hay hoạt động phòng ngừa chung không đủ. Ngoại lệ: công văn khẩn chính thức của
cơ quan y tế đứng đầu về bệnh truyền nhiễm cụ thể, yêu cầu hành động ứng phó rõ
ràng như tăng cường giám sát, sàng lọc, báo cáo hoặc kiểm soát lây nhiễm là
relevant và có thể đưa vào thông báo khẩn khi địa bàn được cảnh báo chưa có ca
mới. Nếu địa bàn đó đã ghi nhận ca mới, bài vẫn relevant nhưng signal_type phải
là case_report hoặc outbreak để không đưa vào thông báo khẩn. Bằng chứng phải
được trích nguyên văn từ thân bài.
Không suy đoán tên bệnh; khi chưa rõ bệnh trả diseases=[].
""".strip()

_SCHEMA_BLOCK_GATE_B = """
Chỉ trả một object JSON hợp lệ. Ví dụ khi chưa xác định bệnh:
{"label":"relevant","normalized_title":"Chùm ca sốt tại trường X",
 "matched_keywords":[],"location":"Hà Nội","diseases":[],
 "relevance_evidence":{"signal_type":"outbreak","quote":"Trích nguyên văn câu từ thân bài chứng minh chùm ca thực tế"},
 "severity":null,"reason":"Có chùm ca bất thường tại địa phương"}

Ví dụ cảnh báo chính thức có thể relevant dù chưa có ca:
Tiêu đề: Bộ Y tế ra công văn hỏa tốc yêu cầu chủ động phòng chống bệnh do virus Ebola
Nội dung: Cơ quan y tế ban hành công văn hỏa tốc về Ebola, yêu cầu cơ sở y tế tăng cường giám sát và sàng lọc.
{"label":"relevant","normalized_title":"Công văn hỏa tốc tăng cường giám sát Ebola",
 "matched_keywords":[],"location":"unknown","diseases":[],
 "relevance_evidence":{"signal_type":"official_alert","quote":"Trích nguyên văn đoạn thân bài nêu công văn chính thức và biện pháp giám sát, sàng lọc"},
 "severity":"medium","reason":"Công văn khẩn yêu cầu giám sát và sàng lọc bệnh truyền nhiễm cụ thể"}

label phải là một trong relevant, noise, irrelevant, unsure.
matched_keywords luôn là mảng rỗng vì bài không qua cửa từ khóa.
Nếu bài nêu rõ tên bệnh, diseases có thể gồm object với disease_name,
cumulative_cases, new_cases, suspected_cases, case_status,
event_start_date, event_end_date và observations như luồng cửa A.
Nếu chưa xác định bệnh, diseases phải là mảng rỗng. Không bịa bệnh hoặc số ca.
Relevant cũng có thể là tín hiệu thực địa chưa xác định bệnh.
""".strip()

# ---------------------------------------------------------------------------
# LLM preflight cache
# ---------------------------------------------------------------------------
_LLM_PREFLIGHT_CHECKED = False
_LLM_PREFLIGHT_STATUS: dict[str, str | bool] = {
    "ok": False,
    "message": "LLM preflight has not run",
}
_LLM_COOLDOWN_UNTIL: datetime | None = None
_LLM_COOLDOWN_REASON = ""
_llm_active_model: str = LLM_RECHECK_MODEL
_llm_last_actual_model: str | None = None
_llm_session_is_fallback = False
_llm_session_fallback_count = 0
_llm_session_id: str | None = None
_llm_session_fallback_reason = ""
_llm_recent_sessions: list[dict] = []
_llm_circuit_failures = 0
_llm_circuit_state = "CLOSED"
_llm_last_fallback_at: datetime | None = None
_llm_primary_attempts_today = 0
_llm_primary_failures_today = 0
_LABELED_DATASET_FEW_SHOT_CACHE: dict[str, object] = {
    "path": "",
    "mtime": None,
    "block": "",
}

# ===========================================================================
# Utility helpers
# ===========================================================================

def get_domain(url: str) -> str:
    try:
        netloc = urlparse(url).netloc
        return netloc.lower().replace("www.", "")
    except Exception:
        return ""

def get_domain_and_path(url: str) -> str:
    """Trả về domain + path, loại bỏ query params và fragment để chuẩn hóa link fetch sapo."""
    try:
        parsed = urlparse(url)
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    except Exception:
        return url



# ---------------------------------------------------------------------------
# Danh sách các từ ghép "Lao" gây nhiễu (Pre-processing compound blacklist)
# ---------------------------------------------------------------------------
# Các từ ghép này được xóa khỏi title/summary TRƯỚC khi dò keywords,
# tránh nhầm "lao động", "lao lực"... với bệnh "Lao" (Tuberculosis).
LAO_COMPOUND_BLACKLIST = [
    "người lao động", "lao động", "lao lực", "lao lý", "thù lao",
    "gian lao", "công lao", "lao đao", "lao dốc", "lao vào",
    "lao đến", "lao đi", "lao xuống", "lao lên", "lao về",
    "lao bảo", "lao thẳng", "lao ra", "lao theo", "lao tới",
    "lao nhanh", "lao phóng", "cật lao", "lao tâm", "lao khổ",
    "lao nhọc", "hao lao", "thao lao", "lao từ"
]


def _strip_structural_noise(soup) -> None:
    """
    Bước 1: Loại bỏ toàn bộ nội dung trong các thẻ cấu trúc trang
    (header, footer, nav, aside) và các khối "xem thêm / tin liên quan"
    TRƯỚC KHI lấy text thuần.

    Quy trình:
      1a. Xóa các thẻ HTML5 ngữ nghĩa tiêu chuẩn: header, footer, nav, aside
      1b. Xóa các div/section/ul/li có class/id trùng pattern báo quản
      1c. Xóa các liên kết/nút "Xem thêm", "Tin liên quan", "Đọc thêm"
    """
    # 1a. Thẻ cấu trúc HTML5 — xóa toàn bộ nội dung bên trong
    for tag_name in ("header", "footer", "nav", "aside"):
        for tag in soup.find_all(tag_name):
            tag.decompose()

    # 1b. Khối class/id/role trông giống sidebar, footer, widget quảng cáo...
    junk_class_pattern = re.compile(
        r"(relat|sidebar|footer|widget|comment|breadcrumb|social|share"
        r"|recommend|trending|popular|doc[-_]them|xem[-_]them|tin[-_]lien[-_]quan"
        r"|bai[-_]viet[-_]lien[-_]quan|cung[-_]chu[-_]de|tin[-_]khac"
        r"|nav|menu|ads|banner|advert|promo|signup|subscribe|newsletter"
        r"|tag[-_]cloud|author[-_]bio|related[-_]post|most[-_]read"
        r"|related[-_]new|related[-_]news"
        r"|box[-_]category|box[-_]tag|box[-_]related|zone[-_]article"
        r"|article[-_]related|article[-_]story|cate[-_]new|other[-_]news|more[-_]news"
        r"|story|article[._]story|related-news"
        r"|zone zone--dont-miss|zone zone--more)",
        re.IGNORECASE,
    )
    for tag in soup.find_all(True):
        if tag.parent is None:
            continue  # đã bị decompose bởi bước trước
        classes = " ".join(tag.get("class", []))
        tag_id = tag.get("id", "") or ""
        tag_role = tag.get("role", "") or ""
        combined = f"{classes} {tag_id} {tag_role}"
        if junk_class_pattern.search(combined):
            tag.decompose()

    # 1c. Thẻ chứa text "Xem thêm / Tin liên quan / Đọc thêm" (ngắn, < 120 ký tự)
    junk_text_pattern = re.compile(
        r"^(xem\s+thêm|tin\s+liên\s+quan|đọc\s+thêm|bài\s+liên\s+quan"
        r"|bài\s+viết\s+liên\s+quan|cùng\s+chuyên\s+mục|bạn\s+có\s+thể\s+quan\s+tâm"
        r"|mời\s+đọc\s+thêm|xem\s+chi\s+tiết|đọc\s+tiếp|tin\s+khác"
        r"|xem\s+thêm\s+nhiều|đọc\s+thêm\s+bài|xem\s+toàn\s+bộ|có\s+thể\s+bạn\s+thích)",
        re.IGNORECASE,
    )
    for tag in soup.find_all(["a", "li", "p", "h2", "h3", "h4", "div", "span", "strong", "button"]):
        if tag.parent is None:
            continue
        text_content = tag.get_text(separator=" ", strip=True)
        if 0 < len(text_content) < 120 and junk_text_pattern.search(text_content):
            tag.decompose()


def normalize_text(text: str) -> str:
    """
    Trích xuất nội dung text thuần từ HTML theo 2 bước tách biệt:

    Bước 1 (_strip_structural_noise):
        Xóa toàn bộ nội dung bên trong thẻ header, footer, nav, aside,
        các div sidebar/widget/ads và các cụm "Xem thêm / Tin liên quan"
        TRƯỚC KHI tước bỏ thẻ HTML.

    Bước 2 (normalize):
        Sau khi Bước 1 hoàn tất, mới loại bỏ script/style/noscript còn sót
        rồi lấy text thuần (plain text) sạch cuối cùng.
    """
    if not text:
        return ""
    from bs4 import BeautifulSoup

    decoded = decode_html_entities(text)

    # Nếu không có HTML tag → trả luôn, không cần parse
    if "<" not in decoded:
        return re.sub(r"\s+", " ", decoded).strip()

    soup = BeautifulSoup(decoded, "html.parser")

    # =========================================================
    # BƯỚC 1: Loại bỏ cấu trúc rác (header, footer, xem thêm)
    # =========================================================
    _strip_structural_noise(soup)

    # =========================================================
    # BƯỚC 2: Dọn sạch thẻ kỹ thuật còn sót, lấy text thuần
    # =========================================================
    for tag in soup.find_all(["script", "style", "noscript", "iframe", "svg"]):
        tag.decompose()

    clean_text = soup.get_text(separator=" ")
    return re.sub(r"\s+", " ", clean_text).strip()




def slugify_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", normalize_text(text).lower())
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")


def _normalize_excel_key(value) -> str:
    normalized = unicodedata.normalize("NFKD", str(value or "").strip().lower())
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", " ", ascii_text).strip()


def _normalize_dataset_label(value) -> str | None:
    label = _normalize_excel_key(value)
    if label in {"relevant", "lien quan"}:
        return "relevant"
    if label in {"noise", "nhieu", "nhieu lieu", "tap am", "co de cap nhung khong co su kien", "khong phu hop noi dung"}:
        return "noise"
    if label in {"irrelevant", "khong lien quan", "khong phu hop"}:
        return "irrelevant"
    if label in {"unsure", "khong chac", "khong ro", "chua ro", "can xem lai"}:
        return "unsure"
    return None


def _truncate_prompt_text(value, max_length: int = 500) -> str:
    text = normalize_text(str(value or ""))
    if len(text) <= max_length:
        return text
    return f"{text[:max_length].rstrip()}..."


def _resolve_labeled_dataset_path() -> str | None:
    if not LLM_FEW_SHOT_DATASET_PATH:
        return None

    candidates = [LLM_FEW_SHOT_DATASET_PATH]
    if not os.path.isabs(LLM_FEW_SHOT_DATASET_PATH):
        candidates.extend([
            os.path.join(os.getcwd(), LLM_FEW_SHOT_DATASET_PATH),
            os.path.join(os.getcwd(), "backend", LLM_FEW_SHOT_DATASET_PATH),
            os.path.join(os.getcwd(), "data", LLM_FEW_SHOT_DATASET_PATH),
            os.path.join(os.getcwd(), "backend", "data", LLM_FEW_SHOT_DATASET_PATH),
        ])

    for candidate in dict.fromkeys(candidates):
        if candidate and os.path.isfile(candidate):
            return os.path.abspath(candidate)
    return None


def _find_labeled_dataset_columns(header_row) -> dict[str, int] | None:
    aliases = {
        "title": {"title", "headline", "tieu de"},
        "summary": {"summary", "description", "sapo", "tom tat", "mo ta"},
        "llm_label": {"llm label", "nhan llm", "du doan", "label llm"},
        "human_label": {"human label", "nhan thu cong", "nhan nguoi dung", "ground truth", "label dung"},
    }
    normalized_headers = [_normalize_excel_key(cell) for cell in header_row]
    columns: dict[str, int] = {}

    for field, field_aliases in aliases.items():
        for index, header in enumerate(normalized_headers):
            if any(alias == header or alias in header for alias in field_aliases):
                columns[field] = index
                break

    required = {"title", "summary", "llm_label", "human_label"}
    return columns if required.issubset(columns.keys()) else None


def _select_labeled_examples(examples: list[dict[str, str]], max_examples: int) -> list[dict[str, str]]:
    if max_examples <= 0:
        return []

    selected: list[dict[str, str]] = []
    selected_ids: set[int] = set()
    # Thêm bucket "noise" để đảm bảo luôn có ví dụ noise trong few-shot
    by_label: dict[str, list[tuple[int, dict[str, str]]]] = {
        "relevant": [],
        "noise": [],
        "irrelevant": [],
        "unsure": [],
    }

    for index, example in enumerate(examples):
        label = example.get("label", "")
        if label in by_label:
            by_label[label].append((index, example))

    for label in ("relevant", "noise", "irrelevant", "unsure"):
        if by_label[label] and len(selected) < max_examples:
            index, example = by_label[label][0]
            selected.append(example)
            selected_ids.add(index)

    for index, example in enumerate(examples):
        if len(selected) >= max_examples:
            break
        if index in selected_ids:
            continue
        selected.append(example)

    return selected


def _format_labeled_dataset_few_shot_block(examples: list[dict[str, str]]) -> str:
    lines = [
        "## Ví dụ bổ sung từ Labeled Dataset",
        "Các ví dụ này lấy từ mẫu mà LLM và người đánh giá đồng thuận; dùng để hiệu chỉnh nhãn, vẫn phải trả JSON theo schema bên dưới.",
    ]

    for index, example in enumerate(examples, start=1):
        lines.extend([
            "",
            f"### Ví dụ Excel {index} — {example['label']}",
            f"Tiêu đề: {example['title']}",
            f"Tóm tắt: {example['summary']}",
            f"Nhãn đúng: {example['label']}",
        ])

    return "\n".join(lines).strip()


def _get_excel_row_value(row, index: int):
    return row[index] if index < len(row) else None


def get_labeled_dataset_few_shot_block() -> str:
    global _LABELED_DATASET_FEW_SHOT_CACHE

    dataset_path = _resolve_labeled_dataset_path()
    if not dataset_path:
        return ""

    mtime = os.path.getmtime(dataset_path)
    if (
        _LABELED_DATASET_FEW_SHOT_CACHE.get("path") == dataset_path
        and _LABELED_DATASET_FEW_SHOT_CACHE.get("mtime") == mtime
    ):
        return str(_LABELED_DATASET_FEW_SHOT_CACHE.get("block") or "")

    try:
        import openpyxl

        workbook = openpyxl.load_workbook(dataset_path, read_only=True, data_only=True)
        try:
            sheet = workbook.active
            rows = sheet.iter_rows(values_only=True)
            header_row = next(rows, None)
            columns = _find_labeled_dataset_columns(header_row or [])
            if not columns:
                logger.warning("Few-shot dataset skipped | reason=missing_required_columns path={}", dataset_path)
                block = ""
            else:
                examples: list[dict[str, str]] = []
                for row in rows:
                    llm_label = _normalize_dataset_label(_get_excel_row_value(row, columns["llm_label"]))
                    human_label = _normalize_dataset_label(_get_excel_row_value(row, columns["human_label"]))
                    title = _truncate_prompt_text(_get_excel_row_value(row, columns["title"]), max_length=240)
                    summary = _truncate_prompt_text(_get_excel_row_value(row, columns["summary"]), max_length=500)

                    if not human_label or not title or not summary:
                        continue

                    examples.append({
                        "title": title,
                        "summary": summary,
                        "llm_label": llm_label or "",
                        "label": human_label,
                    })

                selected_examples = _select_labeled_examples(examples, LLM_FEW_SHOT_DATASET_MAX_EXAMPLES)
                block = _format_labeled_dataset_few_shot_block(selected_examples) if selected_examples else ""
                logger.info(
                    "Few-shot dataset loaded | path={} valid_examples={} selected_examples={}",
                    dataset_path,
                    len(examples),
                    len(selected_examples),
                )
        finally:
            workbook.close()
    except Exception as exc:
        logger.warning("Few-shot dataset skipped | path={} error={}", dataset_path, exc)
        block = ""

    _LABELED_DATASET_FEW_SHOT_CACHE = {
        "path": dataset_path,
        "mtime": mtime,
        "block": block,
    }
    return block


def text_contains_term(text: str, term: str) -> bool:
    try:
        normalized_term = re.escape(term.lower().strip())
        if not normalized_term:
            return False
        # Allow flexible whitespace between tokens for multi-word terms
        normalized_term = normalized_term.replace(r"\ ", r"\s+")
        pattern = rf"(?<!\w){normalized_term}(?!\w)"
        return re.search(pattern, text) is not None
    except Exception as e:
        logger.error("Regex error on term='{}' pattern='{}' error={}", term, pattern if 'pattern' in locals() else 'N/A', e)
        raise e


def score_keyword_context(text: str, keyword: str) -> int:
    """
    Returns an integer score indicating how epidemiologically relevant
    the keyword appears within the given text.

    Positive signals  : keyword present (+3), epidemic context terms (+2 each hit)
    Negative signals  : non-epidemic / lifestyle context terms (-2 each hit)
    """
    score = 0
    if text_contains_term(text, keyword):
        score += 3
    if any(text_contains_term(text, term) for term in EPIDEMIC_CONTEXT_TERMS):
        score += 2
    if any(text_contains_term(text, term) for term in NON_EPIDEMIC_CONTEXT_TERMS):
        score -= 2
    return score


CASE_COUNT_PATTERN = re.compile(
    r"\d+[\d.,]*\s*(ca mắc|trường hợp|người mắc|ca tử vong|tử vong|f0|nhiễm|dương tính)",
    re.IGNORECASE,
)
HISTORICAL_PATTERN = re.compile(
    r"(năm 20[0-2][0-9]|từ đầu năm đến nay|nhìn lại|hồi tưởng|trong đại dịch covid 2020)",
    re.IGNORECASE,
)
COMPARATIVE_PATTERN = re.compile(
    r"(như bệnh|tương tự|giống như trường hợp)",
    re.IGNORECASE,
)
CURRENT_OUTBREAK_PATTERN = re.compile(
    r"(hôm nay|tuần này|vừa phát hiện|mới ghi nhận)",
    re.IGNORECASE,
)
DISCUSSION_PATTERN = re.compile(
    r"(hội thảo|hội nghị|tổng kết|nhìn lại)",
    re.IGNORECASE,
)
PREVENTION_PATTERN = re.compile(
    r"(hướng dẫn|kinh nghiệm|bí quyết|tư vấn|cách phòng)",
    re.IGNORECASE,
)


def calculate_outbreak_relevance_score(title: str, summary: str, keywords: list[str]) -> float:
    text = normalize_text(f"{title} {summary}").lower()
    title_text = normalize_text(title).lower()
    score = 0
    if any(text_contains_term(title_text, keyword.lower()) for keyword in keywords):
        score += 3
    if any(text_contains_term(text, term) for term in EPIDEMIC_CONTEXT_TERMS):
        score += 2
    if CASE_COUNT_PATTERN.search(text):
        score += 2
    if CURRENT_OUTBREAK_PATTERN.search(text):
        score += 1
    if DISCUSSION_PATTERN.search(text):
        score -= 2
    if PREVENTION_PATTERN.search(text):
        score -= 2
    if COMPARATIVE_PATTERN.search(text):
        score -= 2
    if HISTORICAL_PATTERN.search(text):
        score -= 3
    return float(max(score, 0))


def _redact_api_key(api_key: str) -> str:
    if not api_key:
        return "<missing>"
    if len(api_key) <= 8:
        return f"{api_key[:2]}***"
    return f"{api_key[:4]}...{api_key[-4:]}"


def extract_potential_numbers(text: str) -> list[str]:
    """
    Tìm tất cả các cụm từ chứa số và ngữ cảnh xung quanh để gợi ý cho LLM.
    Ví dụ: ['858 trường hợp', 'tăng 66,9%', '29 trường hợp', '17 ca']
    """
    if not text:
        return []
    # Tìm các con số đi kèm với các từ khóa dịch tễ
    patterns = [
        r"(\d+[\d.,]*)\s*(ca mắc|trường hợp|người mắc|ca tử vong|tử vong|f0|nhiễm|dương tính)",
        r"(tăng|giảm|thêm)\s*(\d+[\d.,]*)",
        r"ghi nhận\s*(\d+[\d.,]*)",
        # Pattern phát hiện ca nghi nhiễm / suspected
        r"(\d+[\d.,]*)\s*(ca nghi|trường hợp nghi|nghi nhiễm|nghi mắc|nghi ngờ|suspected|probable)",
        r"(nghi nhiễm|nghi mắc|nghi ngờ)\s*(\d+[\d.,]*)",
        # Pattern phát hiện ca xác nhận / confirmed
        r"(\d+[\d.,]*)\s*(ca xác nhận|đã xác nhận|confirmed|positive|dương tính)",
    ]
    suggestions = []
    for p in patterns:
        matches = re.finditer(p, text, re.IGNORECASE)
        for m in matches:
            suggestions.append(m.group(0))
    return list(set(suggestions)) # Xóa trùng


def extract_case_count(text: str, keywords: list[str]) -> int:
    # Hàm này giữ lại làm fallback dự phòng nếu LLM lỗi hoàn toàn
    if not text:
        return 0
    pattern = r"(\d+[\d.,]*)\s*(ca mắc|trường hợp|người mắc|ca tử vong|tử vong|f0)"
    matches = re.finditer(pattern, text, re.IGNORECASE)
    for m in matches:
        start_idx = max(0, m.start() - 30)
        context = text[start_idx:m.end()].lower()
        if "lũy kế" in context or "tích lũy" in context or "từ đầu năm" in context:
            continue
        try:
            num_str = m.group(1).replace(".", "").replace(",", "")
            return int(num_str)
        except (ValueError, IndexError):
            continue
    return 0


def parse_date(entry) -> datetime:
    if hasattr(entry, "published_parsed") and entry.published_parsed:
        dt = datetime(*entry.published_parsed[:6])
        if dt.year > 2000:
            return dt
    if hasattr(entry, "updated_parsed") and entry.updated_parsed:
        dt = datetime(*entry.updated_parsed[:6])
        if dt.year > 2000:
            return dt
            
    # Try parsing string directly if feedparser wasn't able to extract tuples
    if hasattr(entry, "published") and entry.published:
        try:
            return parsedate_to_datetime(entry.published).replace(tzinfo=None)
        except Exception:
            pass
    if hasattr(entry, "pubDate") and entry.pubDate:
        try:
            return parsedate_to_datetime(entry.pubDate).replace(tzinfo=None)
        except Exception:
            pass

    return datetime.utcnow()


def extract_primary_keyword(matched_keywords: str | None) -> str | None:
    if not matched_keywords:
        return None
    first = matched_keywords.split(",")[0].strip()
    return first or None


def compute_title_similarity(title_a: str, title_b: str) -> float:
    if not title_a or not title_b:
        return 0.0
    
    model = get_embedding_model()
    # Tính toán vector embedding bên trong vòng lặp (không tối ưu số lần gọi encode đối với bài báo mới theo yêu cầu)
    emb_a = model.encode(title_a, convert_to_tensor=True)
    emb_b = model.encode(title_b, convert_to_tensor=True)
    
    cos_sim = float(util.cos_sim(emb_a, emb_b)[0][0])
    return max(0.0, min(cos_sim, 1.0))


def build_event_fingerprint(
    primary_keyword: str,
    location: str | None,
    pub_date: datetime,
) -> str:
    location_part = slugify_text(location or "unknown") or "unknown"
    disease_part = slugify_text(primary_keyword) or "unknown"
    return f"{disease_part}|{location_part}|{pub_date.strftime('%Y-%m-%d')}"


def compute_event_similarity_score(
    title: str,
    summary: str,
    pub_date: datetime,
    location: str | None,
    case_count: int,
    event,
) -> tuple[float, dict[str, float]]:
    title_similarity = compute_title_similarity(title, event.canonical_title)
    title_score = title_similarity * 0.35

    # Lấy summary của bài viết mẫu (sự kiện) bằng cách fallback về canonical_title nếu chưa có
    # Tuy nhiên NewsEvent không lưu summary, nên ta so sánh summary bài mới với title của Event
    summary_similarity = compute_title_similarity(summary[:200], event.canonical_title)
    summary_score = summary_similarity * 0.25

    normalized_location = normalize_text(location or "")
    event_location = normalize_text(event.location or "")
    if normalized_location and event_location:
        if normalized_location == event_location:
            location_score = 0.20
        elif normalized_location in event_location or event_location in normalized_location:
            location_score = 0.10
        else:
            location_score = 0.0
    elif not normalized_location and not event_location:
        location_score = 0.10
    else:
        location_score = 0.05

    day_diff = abs((pub_date.date() - event.event_date.date()).days)
    if day_diff == 0:
        date_score = 0.15
    elif day_diff == 1:
        date_score = 0.10
    elif day_diff == 2:
        date_score = 0.05
    else:
        date_score = 0.0

    if case_count > 0 and (event.case_count or 0) > 0:
        delta = abs(case_count - event.case_count)
        tolerance = max(3, int(max(case_count, event.case_count) * 0.3))
        if delta == 0:
            case_score = 0.05
        elif delta <= tolerance:
            case_score = 0.03
        else:
            case_score = 0.0
    else:
        case_score = 0.02

    breakdown = {
        "title": round(title_score, 3),
        "summary": round(summary_score, 3),
        "location": round(location_score, 3),
        "date": round(date_score, 3),
        "case_count": round(case_score, 3),
    }
    return round(sum(breakdown.values()), 3), breakdown


def format_dedupe_reason(breakdown: dict[str, float], matched: bool) -> str:
    status = "matched_existing_event" if matched else "new_event_created"
    parts = ", ".join(f"{key}={value}" for key, value in breakdown.items())
    return f"{status}: {parts}"


# ===========================================================================
# LLM preflight
# ===========================================================================

def get_llm_preflight_status(force_refresh: bool = False) -> dict[str, str | bool]:
    global _LLM_PREFLIGHT_CHECKED, _LLM_PREFLIGHT_STATUS

    if _LLM_PREFLIGHT_CHECKED and not force_refresh:
        return _LLM_PREFLIGHT_STATUS

    status: dict[str, str | bool] = {
        "ok": False,
        "enabled": LLM_RECHECK_ENABLED,
        "model": LLM_RECHECK_MODEL or "<missing>",
        "base_url": LLM_RECHECK_BASE_URL,
        "api_key": _redact_api_key(LLM_RECHECK_API_KEY),
        "message": "",
    }

    if not LLM_RECHECK_ENABLED:
        status["ok"] = True
        status["message"] = "LLM re-check is disabled"
        _LLM_PREFLIGHT_CHECKED = True
        _LLM_PREFLIGHT_STATUS = status
        return status

    if not LLM_RECHECK_MODEL:
        status["message"] = "Missing LLM_RECHECK_MODEL"
        _LLM_PREFLIGHT_CHECKED = True
        _LLM_PREFLIGHT_STATUS = status
        return status

    if not LLM_RECHECK_API_KEY:
        status["message"] = "Missing OPENAI_API_KEY / Gemini API key"
        _LLM_PREFLIGHT_CHECKED = True
        _LLM_PREFLIGHT_STATUS = status
        return status

    try:
        is_openrouter = "openrouter.ai" in LLM_RECHECK_BASE_URL.lower()
        url = f"{LLM_RECHECK_BASE_URL}/models" if is_openrouter else f"{LLM_RECHECK_BASE_URL}/models/{LLM_RECHECK_MODEL}"
        
        response = requests.get(
            url,
            headers={"Authorization": f"Bearer {LLM_RECHECK_API_KEY}"},
            timeout=LLM_RECHECK_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        status["message"] = f"LLM preflight network error: {exc}"
        _LLM_PREFLIGHT_CHECKED = True
        _LLM_PREFLIGHT_STATUS = status
        return status

    if response.status_code == 200:
        if is_openrouter:
            try:
                data = response.json().get("data", [])
                available_models = [m.get("id") for m in data if m.get("id")]
                if LLM_RECHECK_MODEL in available_models:
                    status["ok"] = True
                    status["message"] = "LLM preflight OK"
                else:
                    status["message"] = f"LLM preflight failed: model '{LLM_RECHECK_MODEL}' not found on OpenRouter"
            except Exception:
                status["ok"] = True
                status["message"] = "LLM preflight OK"
        else:
            status["ok"] = True
            status["message"] = "LLM preflight OK"
    elif response.status_code in {401, 403}:
        status["message"] = "LLM preflight failed: API key rejected or unauthorized"
    elif response.status_code == 404:
        status["message"] = "LLM preflight failed: model or base URL not found"
    else:
        preview = response.text[:300].replace("\n", " ").strip()
        status["message"] = f"LLM preflight failed: HTTP {response.status_code} - {preview}"

    _LLM_PREFLIGHT_CHECKED = True
    _LLM_PREFLIGHT_STATUS = status
    return status


def log_llm_preflight_status(force_refresh: bool = False) -> dict[str, str | bool]:
    status = get_llm_preflight_status(force_refresh=force_refresh)
    log_fn = logger.info if status.get("ok") else logger.warning
    log_fn(
        "LLM preflight | enabled={} model={} base_url={} api_key={} status={}",
        status.get("enabled"),
        status.get("model"),
        status.get("base_url"),
        status.get("api_key"),
        status.get("message"),
    )
    return status


# ===========================================================================
# LLM prompt builder
# ===========================================================================

def build_llm_recheck_prompt(title: str, summary: str, keywords: list[str], suggestions: list[str] = [], is_context: bool = False) -> str:
    """
    Assemble the user-turn prompt for the LLM classifier.
    """
    if is_context:
        return "\n\n".join([
            _GATE_B_CRITERIA,
            _SCHEMA_BLOCK_GATE_B,
            RELEVANCE_EVIDENCE_RULES,
            _NUMERIC_EVIDENCE_RULES,
            f"Tiêu đề: {title}\nNội dung bài: {summary}",
        ])
    few_shot_blocks = [_FEW_SHOT_BLOCK]
    labeled_dataset_block = get_labeled_dataset_few_shot_block()
    if labeled_dataset_block:
        few_shot_blocks.extend(["---", labeled_dataset_block])
    few_shot_section = "\n\n".join(few_shot_blocks)

    keyword_block = "\n".join(
        f"- {kw} (tên đồng nghĩa: {', '.join(keyword_aliases(kw))})" for kw in keywords
    )
    keyword_section = f"## Keyword được phép chọn (CHỈ từ danh sách này)\n{keyword_block}"

    suggestion_block = ""
    if suggestions:
        suggestion_block = f"## Gợi ý số liệu từ Regex (Hãy thẩm định kỹ):\n" + "\n".join([f"- {s}" for s in suggestions])

    article_block = (
        f"## Bài báo cần phân tích\n"
        f"Tiêu đề: {title}\n"
        f"Nội dung bài: {summary}"
    )

    return "\n\n".join([
        few_shot_section,
        "---",
        _CRITERIA_BLOCK,
        LLM_DISEASE_RULES,
        keyword_section,
        suggestion_block,
        _SCHEMA_BLOCK,
        RELEVANCE_EVIDENCE_RULES,
        _NUMERIC_EVIDENCE_RULES,
        article_block,
    ])


def get_llm_prompt_tracking(is_context: bool) -> tuple[str, str | None]:
    if is_context:
        template = LLM_SYSTEM_PROMPT + _GATE_B_CRITERIA + _SCHEMA_BLOCK_GATE_B + RELEVANCE_EVIDENCE_RULES + _NUMERIC_EVIDENCE_RULES
        return hashlib.sha256(template.encode("utf-8")).hexdigest(), None
    template = LLM_SYSTEM_PROMPT + _CRITERIA_BLOCK + LLM_DISEASE_RULES + _SCHEMA_BLOCK + RELEVANCE_EVIDENCE_RULES + _NUMERIC_EVIDENCE_RULES
    dynamic_examples = get_labeled_dataset_few_shot_block()
    exact_examples = _FEW_SHOT_BLOCK + ("\n\n" + dynamic_examples if dynamic_examples else "")
    return (
        hashlib.sha256(template.encode("utf-8")).hexdigest(),
        hashlib.sha256(exact_examples.encode("utf-8")).hexdigest(),
    )


# ===========================================================================
# JSON extraction helper
# ===========================================================================

def extract_json_object(text: str) -> dict | None:
    if not text:
        return None
    text = text.strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None
    try:
        parsed = json.loads(match.group(0))
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def _normalize_llm_location(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned[:255] if cleaned else None
    if isinstance(value, (int, float)):
        return str(value)
    return None


def _normalize_llm_case_count(value) -> int:
    if value in (None, "", False):
        return 0
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(value, 0)
    if isinstance(value, float):
        return max(int(value), 0)
    if isinstance(value, str):
        cleaned = value.strip()
        if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", cleaned):
            return int(re.sub(r"[.,]", "", cleaned))
        if cleaned.isdecimal():
            return int(cleaned)
        match = re.search(r"\d+", cleaned)
        if match:
            return int(match.group(0))
    return 0


def _normalize_llm_severity(value) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    return cleaned if cleaned in {"low", "medium", "high"} else None


def _parse_retry_after_seconds(value: str | None) -> int | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return max(int(value), 0)
    return None


def _get_llm_cooldown_status() -> tuple[bool, str]:
    global _LLM_COOLDOWN_UNTIL, _LLM_COOLDOWN_REASON

    if not _LLM_COOLDOWN_UNTIL:
        return False, ""

    now = datetime.utcnow()
    if now >= _LLM_COOLDOWN_UNTIL:
        _LLM_COOLDOWN_UNTIL = None
        _LLM_COOLDOWN_REASON = ""
        return False, ""

    remaining = int((_LLM_COOLDOWN_UNTIL - now).total_seconds())
    return True, f"{_LLM_COOLDOWN_REASON} ({remaining}s remaining)"


def _activate_llm_cooldown(seconds: int, reason: str) -> None:
    global _LLM_COOLDOWN_UNTIL, _LLM_COOLDOWN_REASON

    seconds = max(seconds, 1)
    until = datetime.utcnow() + timedelta(seconds=seconds)
    if _LLM_COOLDOWN_UNTIL and _LLM_COOLDOWN_UNTIL >= until:
        return

    _LLM_COOLDOWN_UNTIL = until
    _LLM_COOLDOWN_REASON = reason
    logger.warning(
        "LLM cooldown activated | seconds={} reason={}",
        seconds,
        reason,
    )


class LLMError(Exception):
    pass


class LLMRateLimitError(LLMError):
    pass


class LLMTimeoutError(LLMError):
    pass


def _start_llm_session() -> None:
    global _llm_active_model, _llm_session_is_fallback, _llm_session_fallback_count
    global _llm_session_id, _llm_session_fallback_reason

    _llm_active_model = LLM_RECHECK_MODEL
    _llm_session_is_fallback = False
    _llm_session_fallback_count = 0
    _llm_session_fallback_reason = ""
    _llm_session_id = datetime.utcnow().strftime("%Y%m%d%H%M%S")


def _finish_llm_session() -> None:
    global _llm_active_model, _llm_session_is_fallback, _llm_recent_sessions
    if not _llm_session_id:
        return
    _llm_recent_sessions.append({
        "session_id": _llm_session_id,
        "used_fallback": _llm_session_is_fallback,
        "fallback_reason": _llm_session_fallback_reason,
        "fallback_count": _llm_session_fallback_count,
        "timestamp": datetime.utcnow().isoformat(),
    })
    _llm_recent_sessions = _llm_recent_sessions[-3:]
    _llm_active_model = LLM_RECHECK_MODEL
    _llm_session_is_fallback = False


def _activate_llm_fallback(reason: str) -> None:
    global _llm_active_model, _llm_session_is_fallback, _llm_session_fallback_count
    global _llm_session_fallback_reason, _llm_last_fallback_at, _llm_circuit_state

    if not LLM_FALLBACK_MODEL:
        return
    was_fallback = _llm_session_is_fallback
    _llm_active_model = LLM_FALLBACK_MODEL
    _llm_session_is_fallback = True
    if not was_fallback:
        _llm_session_fallback_count += 1
        _llm_session_fallback_reason = reason
        _llm_last_fallback_at = datetime.utcnow()
    _llm_circuit_state = "OPEN"
    logger.warning(
        "LLM fallback activated | from={} to={} reason={} session_fallback_count={}",
        LLM_RECHECK_MODEL,
        LLM_FALLBACK_MODEL,
        reason,
        _llm_session_fallback_count,
    )


def _build_llm_request_payload(model: str, prompt: str) -> dict:
    payload = {
        "model": model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": LLM_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
    }
    # Ling 3.0 Sante rejects OpenAI's response_format parameter. The prompt
    # still requires JSON; schema-capable fallback models keep JSON mode.
    if "ling" not in model.casefold():
        payload["response_format"] = {"type": "json_object"}
    if LLM_REASONING_EFFORT:
        payload["reasoning_effort"] = LLM_REASONING_EFFORT
    return payload

def _call_llm_api(model: str, api_key: str, base_url: str, prompt: str) -> dict:
    global _llm_last_actual_model
    if LLM_MAX_INPUT_BYTES and len((LLM_SYSTEM_PROMPT + prompt).encode("utf-8")) > LLM_MAX_INPUT_BYTES:
        raise LLMError("Nội dung vượt ngân sách ngữ cảnh local; chưa phân tích, cần thẩm định.")
    last_error: Exception | None = None
    for attempt in range(1, LLM_MAX_RETRIES + 1):
        try:
            response = requests.post(
                f"{base_url}/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "HTTP-Referer": "https://epi-scout-ai-main.vercel.app",
                    "X-Title": "EpiScout AI",
                },
                json=_build_llm_request_payload(model, prompt),
                timeout=LLM_RECHECK_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            response_data = response.json()
            choice = response_data["choices"][0]
            if choice.get("finish_reason") == "length":
                raise LLMError("LLM response exceeded output budget; review required")
            content = choice["message"]["content"]
            parsed = extract_json_object(content)
            if not parsed:
                raise LLMError("LLM returned invalid JSON")
            actual_model = response_data.get("model")
            _llm_last_actual_model = actual_model.strip() if isinstance(actual_model, str) and actual_model.strip() else None
            return parsed, model, _llm_last_actual_model
        except requests.exceptions.Timeout as exc:
            last_error = exc
            if attempt >= LLM_MAX_RETRIES:
                raise LLMTimeoutError(str(exc)) from exc
        except requests.exceptions.HTTPError as exc:
            status_code = exc.response.status_code if exc.response is not None else None
            if status_code == 429:
                raise LLMRateLimitError(str(exc)) from exc
            last_error = exc
            if attempt >= LLM_MAX_RETRIES:
                raise LLMError(str(exc)) from exc
        except requests.exceptions.RequestException as exc:
            last_error = exc
            if attempt >= LLM_MAX_RETRIES:
                raise LLMError(str(exc)) from exc
        wait_seconds = min(2 ** attempt, 30)
        logger.warning("LLM retry scheduled | model={} attempt={} wait_seconds={} error={}", model, attempt, wait_seconds, last_error)
        time.sleep(wait_seconds)
    raise LLMError(str(last_error) if last_error else "LLM request failed")


def get_llm_runtime_status() -> dict:
    fallback_count = sum(1 for item in _llm_recent_sessions if item.get("used_fallback"))
    error_rate = (
        _llm_primary_failures_today / _llm_primary_attempts_today
        if _llm_primary_attempts_today
        else 0.0
    )
    return {
        "current_model": _llm_active_model or LLM_RECHECK_MODEL,
        "actual_model": _llm_last_actual_model,
        "primary_model": LLM_RECHECK_MODEL,
        "fallback_model": LLM_FALLBACK_MODEL,
        "circuit_state": _llm_circuit_state,
        "fallback_count_today": fallback_count,
        "primary_error_rate": round(error_rate, 4),
        "last_fallback_at": _llm_last_fallback_at.isoformat() if _llm_last_fallback_at else None,
        "recent_sessions": _llm_recent_sessions,
    }


# ===========================================================================
# LLM re-check
# ===========================================================================

def llm_recheck_article(
    title: str,
    summary: str,
    candidate_keywords: list[str],
    suggestions: list[str] = [],
    is_context: bool = False,
    require_evidence: bool = False,
) -> tuple[str | None, list[str], str, dict]:
    """
    Call the LLM to classify an article and extract structured metadata.

    Returns:
        label            : "relevant" | "irrelevant" | "unsure"
        matched_keywords : subset of candidate_keywords confirmed by LLM
        reason           : short Vietnamese explanation
        meta             : {
                             "location"             : str | None,
                             "estimated_case_count" : int,
                             "severity"             : "low"|"medium"|"high"|None,
                           }

    Provider failures return label=None and an internal inference status in meta.
    This keeps technical failures separate from the business label "unsure".
    """
    EMPTY_META: dict = {"location": None, "cumulative_cases": 0, "new_cases": 0, "severity": None}

    def failure_meta(status: str, model_id: str | None = None) -> dict:
        return {**EMPTY_META, "_inference_status": status, "_model_id": model_id}

    # Apply the same guard on rechecks and Gate B, before any paid LLM call.
    if is_advisory_without_outbreak_evidence(title, summary):
        return "noise", [], "Hỏi đáp/tư vấn cá nhân, không có sự kiện dịch tễ.", {
            **EMPTY_META, "normalized_title": "", "location": "unknown", "diseases": [],
            "event_start_date": None, "event_end_date": None,
            "_inference_status": "success", "_model_id": "rule",
        }

    if not candidate_keywords and not is_context:
        return "irrelevant", [], "No candidate keywords", {**EMPTY_META, "_inference_status": "success", "_model_id": "rule"}

    if not LLM_RECHECK_ENABLED:
        return None, candidate_keywords, "LLM re-check disabled", failure_meta("disabled")

    in_cooldown, cooldown_reason = _get_llm_cooldown_status()
    if in_cooldown:
        if not LLM_FALLBACK_MODEL:
            return None, candidate_keywords, f"LLM cooldown active: {cooldown_reason}", failure_meta("provider_error")
        _activate_llm_fallback(cooldown_reason)

    preflight = get_llm_preflight_status()
    if not preflight.get("ok"):
        logger.warning("LLM re-check skipped | reason={}", preflight.get("message"))
        return None, candidate_keywords, str(preflight.get("message")), failure_meta("model_unavailable")

    prompt = build_llm_recheck_prompt(title, summary, candidate_keywords, suggestions, is_context=is_context)
    fallback_from_status = None

    try:
        global _llm_circuit_failures, _llm_circuit_state
        global _llm_primary_attempts_today, _llm_primary_failures_today

        if LLM_FALLBACK_MODEL and (_llm_session_is_fallback or _llm_circuit_state == "OPEN"):
            _activate_llm_fallback(_llm_session_fallback_reason or "circuit open")
            parsed, used_model, _ = _call_llm_api(LLM_FALLBACK_MODEL, LLM_RECHECK_API_KEY, LLM_RECHECK_BASE_URL, prompt)
        else:
            _llm_circuit_state = "CLOSED"
            _llm_primary_attempts_today += 1
            try:
                parsed, used_model, _ = _call_llm_api(LLM_RECHECK_MODEL, LLM_RECHECK_API_KEY, LLM_RECHECK_BASE_URL, prompt)
                _llm_circuit_failures = 0
            except LLMError as exc:
                if isinstance(exc, LLMRateLimitError):
                    fallback_from_status = "rate_limited"
                elif isinstance(exc, LLMTimeoutError):
                    fallback_from_status = "timeout"
                else:
                    fallback_from_status = "provider_error"
                _llm_primary_failures_today += 1
                _llm_circuit_failures += 1
                if _llm_circuit_failures >= LLM_CIRCUIT_BREAKER_THRESHOLD:
                    _llm_circuit_state = "OPEN"
                if not LLM_FALLBACK_MODEL:
                    raise
                _activate_llm_fallback(str(exc))
                parsed, used_model, _ = _call_llm_api(LLM_FALLBACK_MODEL, LLM_RECHECK_API_KEY, LLM_RECHECK_BASE_URL, prompt)
    except LLMTimeoutError as exc:
        logger.warning("LLM re-check failed | error={}", exc)
        return None, candidate_keywords, f"LLM timeout: {exc}", failure_meta("timeout")
    except LLMRateLimitError as exc:
        logger.warning("LLM re-check failed | error={}", exc)
        return None, candidate_keywords, f"LLM rate limit: {exc}", failure_meta("rate_limited")
    except LLMError as exc:
        logger.warning("LLM re-check failed | error={}", exc)
        return None, candidate_keywords, f"LLM error: {exc}", failure_meta("provider_error")
    except Exception as exc:
        logger.warning("LLM re-check failed | error={}", exc)
        return None, candidate_keywords, f"LLM error: {exc}", failure_meta("provider_error")

    # --- label ---
    label = str(parsed.get("label", "unsure")).strip().lower()
    if label not in {"relevant", "irrelevant", "unsure", "noise"}:
        label = "unsure"

    reason = str(parsed.get("reason", "")).strip()
    evidence = canonical_relevance_evidence(parsed.get("relevance_evidence"), title, summary)
    if label == "relevant" and require_evidence and not valid_relevance_evidence(evidence, title, summary):
        label = "unsure"
        reason = "Chưa có câu bằng chứng hợp lệ từ thân bài; cần thẩm định."

    # --- keywords: only keep items that exist in candidate_keywords ---
    candidate_map = {canonical_disease(kw): kw for kw in candidate_keywords}
    raw_matched = parsed.get("matched_keywords") or []
    normalized_keywords: list[str] = list(dict.fromkeys(
        candidate_map[canonical_disease(kw)]
        for kw in raw_matched
        if isinstance(kw, str) and canonical_disease(kw) in candidate_map
    ))
    # Safety fallback: if LLM says relevant but returned no valid keywords,
    # keep the full candidate list rather than silently losing context.
    if label == "relevant" and not normalized_keywords:
        if require_evidence and not is_context:
            label = "unsure"
            reason = "Chưa xác định được bệnh hợp lệ trong danh mục; cần thẩm định."
        elif not require_evidence:
            normalized_keywords = candidate_keywords

    # --- extra metadata ---
    if label == 'relevant' and require_evidence and not is_context and evidence:
        quote = str(evidence.get('quote') or '')
        if not any(text_contains_term(quote.casefold(), alias.casefold())
                   for keyword in normalized_keywords for alias in keyword_aliases(keyword)):
            label = 'unsure'
            reason = 'Câu bằng chứng chưa gắn với bệnh được chọn; cần thẩm định.'
    grounded_diseases = normalize_disease_entries(parsed.get('diseases'), None if is_context else candidate_keywords)
    extraction_warnings = []
    if require_evidence:
        grounded_diseases, extraction_warnings = ground_disease_entries(grounded_diseases, title, summary, None if is_context else candidate_keywords)
    raw_normalized = parsed.get("normalized_title")
    normalized_title = str(raw_normalized).strip()[:150] if raw_normalized else ""
    if require_evidence and re.search(r'ổ dịch|bùng phát', normalized_title, re.I) and not re.search(r'ổ dịch|bùng phát', title + '\n' + summary, re.I):
        normalized_title = title[:150]
    meta: dict = {
        "normalized_title": normalized_title,
        "location": source_location(parsed.get('location'), title + '\n' + summary) if require_evidence else _normalize_llm_location(parsed.get("location")),
        "cumulative_cases": 0 if require_evidence else _normalize_llm_case_count(parsed.get("cumulative_cases")),
        "new_cases": 0 if require_evidence else _normalize_llm_case_count(parsed.get("new_cases")),
        "diseases": grounded_diseases,
        "event_start_date": source_date(parsed.get('event_start_date'), title + '\n' + summary) if require_evidence else (str(parsed.get('event_start_date'))[:10] if parsed.get('event_start_date') else None),
        "event_end_date": source_date(parsed.get('event_end_date'), title + '\n' + summary) if require_evidence else (str(parsed.get('event_end_date'))[:10] if parsed.get('event_end_date') else None),
        "_extraction_warnings": extraction_warnings,
        "severity": _normalize_llm_severity(parsed.get("severity")),
        "_inference_status": "success",
        "_model_id": used_model,
        "_fallback_from_status": fallback_from_status,
        "relevance_evidence": evidence if valid_relevance_evidence(evidence, title, summary) else None,
    }

    # Discard epidemiological data even if a noise/irrelevant response contains it.
    if label in {"noise", "irrelevant"} or (require_evidence and label == "unsure"):
        normalized_keywords = []
        meta.update(
            normalized_title="", location="unknown", diseases=[],
            cumulative_cases=0, new_cases=0, severity=None,
            event_start_date=None, event_end_date=None,
        )

    # Extract suspected_cases from diseases array for logging
    _suspected_total = sum(
        _normalize_llm_case_count(d.get("suspected_cases"))
        for d in meta.get("diseases", [])
        if isinstance(d, dict)
    )

    logger.info(
        "LLM recheck success | model={} label={} keywords={} location={} cases={} suspected={} severity={} reason={}",
        used_model,
        label,
        normalized_keywords,
        meta["location"],
        f"cum={meta['cumulative_cases']}/new={meta['new_cases']}",
        _suspected_total,
        meta["severity"],
        reason,
    )

    return label, normalized_keywords, reason, meta


# ===========================================================================
# Keyword matching (stage-1 regex filter)
# ===========================================================================

def matches_keywords(title: str, summary: str, keywords: list[str]) -> str | None:
    """
    Stage-1 pre-filter using regex + context scoring.

    Philosophy: cast a WIDE net here (high recall) and let the LLM handle
    precision in stage 2.  We only hard-exclude articles whose TITLE
    clearly marks them as lifestyle / ads — checking the summary would
    risk dropping legitimate outbreak articles that include advisory
    paragraphs at the end.

    Scoring thresholds are intentionally lower than before:
        title_score >= 2  OR  summary_score >= 3  OR  combined >= 4
    """
    if not title and not summary:
        return None

    title_lower = normalize_text(title).lower()
    summary_lower = normalize_text(summary).lower()

    # Advice/FAQ content is not an epidemiological signal unless concrete outbreak evidence exists.
    if is_advisory_without_outbreak_evidence(title_lower, summary_lower):
        return None

    # Hard-exclude on title only
    if any(ex in title_lower for ex in HARD_EXCLUDE_TITLE_TERMS):
        return None
    
    # New: Regex-based hard exclude for lifestyle lists (e.g. "5 mistakes", "10 measures")
    list_advice_pattern = r"\d+\s+(sai lầm|biện pháp|cách|lưu ý|mẹo|bí quyết|sai sot)"
    if re.search(list_advice_pattern, title_lower):
        return None

    # Pre-processing: Xóa nhiễu các từ ghép của "lao" để tránh nhầm bệnh Lao
    # Dùng hằng số LAO_COMPOUND_BLACKLIST đã khai báo ở cấp module
    for term in LAO_COMPOUND_BLACKLIST:
        title_lower = title_lower.replace(term, " ")
        summary_lower = summary_lower.replace(term, " ")

    matched: list[str] = []
    for kw in keywords:
        aliases = [alias.lower() for alias in keyword_aliases(kw)]
        present = [alias for alias in aliases if (
            text_contains_term(title_lower, alias) or text_contains_term(summary_lower, alias)
        )]
        if not present:
            continue
        title_score = max(score_keyword_context(title_lower, alias) for alias in present)
        summary_score = max(score_keyword_context(summary_lower, alias) for alias in present)
        combined_score = title_score + summary_score

        if not LLM_RECHECK_ENABLED:
            if title_score >= 3 or summary_score >= 5 or combined_score >= 6:
                matched.append(kw)
        else:
            if title_score >= 2 or summary_score >= 3 or combined_score >= 4:
                matched.append(kw)

    return ", ".join(matched) if matched else None


# ===========================================================================
# Main scan entry-point
# ===========================================================================

def _parse_report_date(value: object) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d")
    except ValueError:
        return None


def _case_observations(
    disease_entry: dict,
    article_id: int,
    pub_date: datetime,
    location: str,
    title: str,
    summary: str,
) -> list[models.DiseaseCase]:
    """Keep each reported number as a source claim, never allocate it across dates or places."""
    raw_observations = disease_entry.get("observations")
    if not isinstance(raw_observations, list):
        raw_observations = []
    if not raw_observations:
        case_status = disease_entry.get("case_status")
        claimed_type = "confirmed" if case_status in {"confirmed", "confirmed+suspected"} else "total_unspecified"
        raw_observations = [
            {"reported_value": disease_entry.get(field), "case_type": case_type, "count_scope": scope}
            for field, case_type, scope in (
                ("cumulative_cases", claimed_type, "cumulative"),
                ("new_cases", claimed_type, "new"),
                ("suspected_cases", "suspected", "unknown"),
                ("unspecified_cases", "total_unspecified", "unknown"),
                ("deaths", "deaths", "unknown"),
            )
        ]

    article_text = f"{title} {summary}"
    results: list[models.DiseaseCase] = []
    for raw in raw_observations:
        if not isinstance(raw, dict):
            continue
        value = _normalize_llm_case_count(raw.get("reported_value"))
        case_type = raw.get("case_type")
        scope = raw.get("count_scope")
        if value <= 0 or case_type not in {"confirmed", "suspected", "total_unspecified", "deaths"}:
            continue
        if scope not in {"new", "cumulative", "period_total", "unknown"}:
            scope = "unknown"

        quote = raw.get("evidence_quote")
        quote = str(quote).strip()[:300] if quote else None
        if quote and quote not in article_text:
            logger.warning("Case evidence not found in title/summary | article_id={} quote={}", article_id, quote)
            quote = None

        period_start = _parse_report_date(raw.get("report_period_start") or disease_entry.get("event_start_date"))
        period_end = _parse_report_date(raw.get("report_period_end") or disease_entry.get("event_end_date"))
        if period_start and period_end and period_start > period_end:
            period_start = period_end = None
        raw_location = str(raw.get("location") or location).strip()
        is_single_location = len(parse_location_list(raw_location)) == 1 and raw_location.lower() != "unknown"
        results.append(
            models.DiseaseCase(
                article_id=article_id,
                disease_name=disease_entry.get("disease_name") or "unknown",
                case_count=None,
                reported_value=value,
                case_type=case_type,
                count_scope=scope,
                location=raw_location,
                report_date=pub_date,
                report_period_start=period_start,
                report_period_end=period_end,
                evidence_quote=quote,
                time_allocation="source_provided" if quote and raw.get("report_period_start") and raw.get("report_period_end") and period_start == period_end else "unallocated",
                location_allocation="source_provided" if quote and raw.get("location") and is_single_location else "unallocated",
                data_quality=None,
            )
        )
    return results

def _persist_crawl_run(
    feed_url: str,
    source_id: int | None,
    started_at: datetime,
    entries_fetched: int,
    entries_passed_stage1: int,
    entries_saved: int,
    error_count: int,
    error_sample: str | None,
    samples: list[dict],
    scan_run_id: str,
    eligible_entries_total: int,
    gate_b_counts: dict[str, int],
    gate_b_active_total: int,
) -> None:
    """Persist feed health separately from per-article transactions."""
    from ...core.database import SessionLocal

    try:
        with SessionLocal() as run_db:
            now = datetime.utcnow()
            run_db.query(models.RssEntrySample).filter(
                models.RssEntrySample.expires_at < now
            ).delete(synchronize_session=False)
            run_db.add(models.CrawlRun(
                source_id=source_id,
                feed_url=feed_url[:767],
                started_at=started_at,
                finished_at=now,
                entries_fetched=entries_fetched,
                entries_passed_stage1=entries_passed_stage1,
                entries_saved=entries_saved,
                error_count=error_count,
                error_sample=(error_sample or "")[:500] or None,
                scan_run_id=scan_run_id,
                eligible_entries_total=eligible_entries_total,
                gate_b_candidates_total=sum(gate_b_counts.values()),
                gate_b_active_total=gate_b_active_total,
                gate_b_unexplained_cluster=gate_b_counts["unexplained_cluster"],
                gate_b_animal_signal=gate_b_counts["animal_signal"],
                gate_b_environment_signal=gate_b_counts["environment_signal"],
                gate_b_field_response=gate_b_counts["field_response"],
            ))
            for sample in samples:
                existing = run_db.query(models.RssEntrySample).filter(
                    models.RssEntrySample.link == sample["link"],
                    models.RssEntrySample.gate_b_mode == sample["gate_b_mode"],
                    models.RssEntrySample.detector_version == sample["detector_version"],
                    models.RssEntrySample.expires_at >= now,
                ).first()
                if existing is None:
                    run_db.add(models.RssEntrySample(**sample))
                elif sample.get("article_id") and existing.article_id is None:
                    existing.article_id = sample["article_id"]
                    existing.predicted_disease = sample.get("predicted_disease")
                    existing.predicted_location = sample.get("predicted_location")
                    existing.predicted_event_date = sample.get("predicted_event_date")
                    existing.predicted_case_values = sample.get("predicted_case_values")
            run_db.commit()
    except Exception:
        logger.exception("Could not record crawl health | feed_url={}", feed_url)
        raise


def _create_scan_run(scan_run_id: str) -> None:
    from ...core.database import SessionLocal
    with SessionLocal() as run_db:
        run_db.add(models.ScanRun(scan_run_id=scan_run_id, started_at=datetime.utcnow(), status="running"))
        run_db.commit()


def _finalize_scan_run(scan_run_id: str, status: str, feed_count: int | None = None) -> None:
    from ...core.database import SessionLocal
    with SessionLocal() as run_db:
        row = run_db.get(models.ScanRun, scan_run_id)
        if row is None:
            raise RuntimeError(f"ScanRun missing: {scan_run_id}")
        if status == "completed":
            persisted = run_db.query(models.CrawlRun).filter(models.CrawlRun.scan_run_id == scan_run_id).count()
            if persisted != feed_count:
                raise RuntimeError(f"ScanRun feed count mismatch: {persisted}/{feed_count}")
            row.completed_at = datetime.utcnow()
        else:
            row.completed_at = None
        row.status = status
        row.feed_count = feed_count
        row.error_count = sum(value or 0 for (value,) in run_db.query(models.CrawlRun.error_count).filter(models.CrawlRun.scan_run_id == scan_run_id))
        run_db.commit()


def scan_news(
    db: Session,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    keywords_to_scan: list[str] | None = None,
) -> schemas.ScanResult:
    """
    Crawl all RSS feeds, filter articles by keyword + LLM, and persist
    articles from trusted domains.

    Args:
        db               : SQLAlchemy session
        keywords_to_scan : Danh sách keyword được chọn từ UI.
                           None = dùng hết keywords trong DB.
                           ["a","b"] = chỉ quét các keyword này.

    Returns:
        ScanResult with saved_trusted_count, disease_counts.
    """
    global is_scanning_flag
    is_scanning_flag = True
    _start_llm_session()
    scan_run_id = None
    try:
        # ------------------------------------------------------------------
        # 1. Bootstrap: keywords + whitelist
        # ------------------------------------------------------------------
        if LLM_RECHECK_ENABLED:
            log_llm_preflight_status()

        # Convert and ensure all compare dates use Ho Chi Minh timezone
        hcm_tz = pytz.timezone("Asia/Ho_Chi_Minh")
        if start_date:
            start_date = start_date.replace(tzinfo=hcm_tz) if start_date.tzinfo is None else start_date.astimezone(hcm_tz)
        if end_date:
            end_date = end_date.replace(tzinfo=hcm_tz) if end_date.tzinfo is None else end_date.astimezone(hcm_tz)

        # Lấy keywords is_active=True từ DB (cho auto-scan và scan thủ công không lọc)
        keywords_obj = crud.get_active_keywords(db)
        all_db_keywords = [k.text for k in keywords_obj]

        # Lọc từ khóa theo yêu cầu UI nếu có — chỉ quét các từ đang được chọn
        if keywords_to_scan is not None and len(keywords_to_scan) > 0:
            kw_lower_set = {k.lower() for k in keywords_to_scan}
            keywords = [k for k in all_db_keywords if k.lower() in kw_lower_set]
            logger.info("Scan filtered by UI selection | selected={} matched_in_db={}",
                        len(keywords_to_scan), len(keywords))
        else:
            keywords = all_db_keywords

        logger.info(
            "Scan crawl started | keyword_count={}",
            len(keywords),
        )

        if not keywords and not GATE_B_ENABLED:
            logger.warning("Scan crawl skipped | reason=no_keywords")
            return schemas.ScanResult(saved_trusted_count=0, execution_time=0, disease_counts={})

        start_time = datetime.now()

        # Trích xuất danh sách domain uy tín từ bảng rss_sources
        rss_sources = crud.get_active_rss_sources(db)
        whitelist = list(set(
            get_domain(src.url) for src in rss_sources
            if get_domain(src.url)
        ))

        # Fallback mặc định nếu DB chưa có RSS sources
        if not whitelist:
            whitelist = [
                "vnexpress.net", "dantri.com.vn", "tuoitre.vn", "thanhnien.vn",
                "suckhoedoisong.vn", "tienphong.vn", "laodong.vn",
                "vietnamnet.vn", "nhandan.vn", "cand.com.vn",
            ]

        saved_count = 0
        seen_links: set[str] = set()
        disease_counts: dict[str, int] = {}  # {"sốt xuất huyết": 3, ...}
        total_checked = 0
        noise_count = 0
        irrelevant_count = 0
        unsure_count = 0

        # Pattern phát hiện tiêu đề bài video (loại trừ hoàn toàn)
        VIDEO_TITLE_PATTERN = re.compile(
            r"^\s*(\[video\]|\(video\)|video\s*:|video\s*-|\[clip\]|\(clip\))",
            re.IGNORECASE
        )

        # ------------------------------------------------------------------
        # 2. Xây dựng URLs & Nguồn quét
        # ------------------------------------------------------------------
        all_feeds = [src.url for src in rss_sources]
        logger.info("RSS sources loaded from DB | count={} whitelist_domains={}", len(all_feeds), len(whitelist))

        # 2.A Cú pháp ngày tháng để quét lùi về lịch sử (nếu có Start/End Date từ UI)
        date_filter_str = ""
        if start_date:
            date_filter_str += f" after:{start_date.strftime('%Y-%m-%d')}"
        if end_date:
            date_filter_str += f" before:{end_date.strftime('%Y-%m-%d')}"

        # Cú pháp éo Google News tìm riêng ở các trang Báo Uy Tín 
        trusted_sites_query = " OR ".join([f"site:{w}" for w in whitelist])

        for kw in keywords:
            # Nếu người dùng có chọn ngày quét cũ -> BẬT TỰ ĐỘNG THU THẬP GOOGLE NEWS LỊCH SỬ CHO BÁO UY TÍN
            if start_date or end_date:
                trusted_query = f'"{kw}" ({trusted_sites_query}){date_filter_str}'
                encoded_trusted = quote(trusted_query.encode('utf-8'))
                all_feeds.append(f"https://news.google.com/rss/search?q={encoded_trusted}&hl=vi&gl=VN&ceid=VN:vi")

        source_ids = {source.url: source.id for source in rss_sources}
        scan_run_id = str(uuid.uuid4())
        _create_scan_run(scan_run_id)
        for feed_url in all_feeds:
            feed_started_at = datetime.utcnow()
            feed_entries_fetched = 0
            feed_passed_stage1 = 0
            feed_saved = 0
            feed_errors = 0
            feed_error_sample = None
            feed_samples: list[dict] = []
            feed_eligible_entries = 0
            feed_gate_b_active = 0
            gate_b_counts = {key: 0 for key in ("unexplained_cluster", "animal_signal", "environment_signal", "field_response")}
            try:
                logger.info("Parsing feed | feed_url={}", feed_url)
                feed = feedparser.parse(feed_url)
                feed_entries_fetched = len(feed.entries)
                if getattr(feed, "bozo", False):
                    feed_errors += 1
                    feed_error_sample = str(getattr(feed, "bozo_exception", "feed parse error"))

                for entry in feed.entries:
                    raw_link = entry.get("link", "")
                    link = get_source_url(raw_link)
                    if not link or link in seen_links:
                        continue
                    seen_links.add(link)

                    pub_date = parse_date_advanced(entry)
                    if not pub_date:
                        continue
                    if pub_date.tzinfo:
                        pub_date = pub_date.replace(tzinfo=None)
                    
                    if start_date:
                        s_date = start_date.replace(tzinfo=None) if start_date.tzinfo else start_date
                        if pub_date < s_date:
                            continue
                    else:
                        if pub_date < (datetime.now() - timedelta(days=14)):
                            continue

                    if end_date:
                        e_date = end_date.replace(tzinfo=None) if end_date.tzinfo else end_date
                        if pub_date > e_date:
                            continue

                    title = normalize_text(entry.get("title", ""))
                    summary = trim_feed_related_titles(
                        normalize_text(
                            entry.get("summary", "") or entry.get("description", "")
                        ),
                        feed_url,
                    )

                    feed_eligible_entries += 1
                    sample = None
                    # Sample every eligible RSS entry before video and keyword filters.
                    if int(hashlib.sha256(link.encode("utf-8")).hexdigest()[:8], 16) % 10 == 0:
                        sample = {
                            "sample_uuid": str(uuid.uuid4()),
                            "source_id": source_ids.get(feed_url), "link": link[:767],
                            "title": title[:500], "summary": summary[:2000],
                            "published_date": pub_date, "sampled_at": datetime.utcnow(),
                            "expires_at": datetime.utcnow() + timedelta(days=30),
                            "passed_stage1": False, "stage1_route": "none",
                            "gate_b_mode": None, "gate_b_evaluated": False,
                            "detector_matched": False, "detector_version": None,
                        }
                        feed_samples.append(sample)

                    if VIDEO_TITLE_PATTERN.search(title):
                        logger.debug("Skipped video article | title={}", title)
                        continue
                    total_checked += 1
                    # ---- Stage 1: regex keyword filter (wide net) ----
                    matched_kw_str = matches_keywords(title, summary, keywords)
                    stage1_route = "keyword" if matched_kw_str else "none"
                    signal_match = None
                    can_use_gate_b_llm = False
                    if stage1_route == "keyword":
                        if sample is not None:
                            sample["stage1_route"] = "keyword"
                    elif GATE_B_ENABLED:
                        signal_match = detect_context_signal(title, summary)
                        if sample is not None:
                            sample["gate_b_evaluated"] = True
                            sample["detector_version"] = DETECTOR_VERSION
                        if signal_match:
                            stage1_route = "context"
                            gate_b_counts[signal_match.signal_type] += 1
                            can_use_gate_b_llm = (
                                GATE_B_LLM_ENABLED and LLM_RECHECK_ENABLED
                                and ("*" in GATE_B_LLM_FEED_ALLOWLIST or feed_url in GATE_B_LLM_FEED_ALLOWLIST)
                            )
                            if sample is not None:
                                sample["stage1_route"] = "context"
                                sample["gate_b_mode"] = "active" if can_use_gate_b_llm else "shadow"
                                sample["detector_matched"] = True
                                sample["context_signal_type"] = signal_match.signal_type
                    if stage1_route == "none" or (stage1_route == "context" and not can_use_gate_b_llm):
                        continue

                    feed_passed_stage1 += 1
                    if stage1_route == "context":
                        feed_gate_b_active += 1
                    if sample is not None:
                        sample["passed_stage1"] = True
                    candidate_keywords = [
                        kw.strip() for kw in (matched_kw_str or "").split(",") if kw.strip()
                    ]

                    # ---- Read publisher body, never classify a lead as a full article ----
                    target_url = get_domain_and_path(link)
                    article_content = fetch_article_content(target_url)
                    effective_summary = article_content.text or summary
                    if stage1_route == "keyword":
                        # A generic RSS headline may reveal the cause only in the lead.
                        lead_matches = matches_keywords(title, effective_summary, keywords) or ""
                        candidate_keywords = list(dict.fromkeys([
                            *candidate_keywords, *(k.strip() for k in lead_matches.split(",") if k.strip()),
                        ]))

                    # ---- Stage 2: LLM classifier with Regex context ----
                    suggestions = extract_potential_numbers(title + " " + effective_summary)
                    
                    from ..evaluation.writer import EvaluationWriter
                    inference_writer = EvaluationWriter()
                    eval_item_id = None
                    eval_run_id = None
                    inference_started_at = datetime.utcnow()
                    try:
                        prompt_template_hash, few_shot_dataset_hash = get_llm_prompt_tracking(stage1_route == "context")
                        eval_item_id, eval_run_id = inference_writer.start_run(
                            canonical_url=target_url or link,
                            title=title,
                            summary=effective_summary,
                            source_domain=get_domain(target_url or link),
                            published_date=pub_date,
                            keywords=candidate_keywords,
                            stage1_route=stage1_route,
                            signal_type=signal_match.signal_type if signal_match else None,
                            model_id=_llm_active_model or LLM_RECHECK_MODEL or "disabled",
                            provider="openai_compatible",
                            scan_run_id=scan_run_id,
                            rss_sample_uuid=sample.get("sample_uuid") if sample else None,
                            prompt_template_hash=prompt_template_hash,
                            few_shot_dataset_hash=few_shot_dataset_hash,
                        )
                    except Exception:
                        logger.exception("Could not create LLM evaluation run | link={}", link)

                    if article_content.status == "full_text":
                        llm_label, llm_keywords, llm_reason, llm_meta = llm_recheck_article(
                            title, effective_summary, candidate_keywords, suggestions,
                            is_context=stage1_route == "context", require_evidence=True,
                        )
                    else:
                        llm_label, llm_keywords = "unsure", []
                        llm_reason = f"Chưa đọc được đầy đủ thân bài ({article_content.status}); cần thẩm định."
                        llm_meta = {"_inference_status": "success", "_model_id": "content_guard", "diseases": []}
                    if eval_run_id is not None:
                        inference_status = llm_meta.get("_inference_status", "success")
                        completion_run_id = eval_run_id
                        fallback_status = llm_meta.get("_fallback_from_status")
                        if inference_status == "success" and fallback_status:
                            inference_writer.complete(
                                eval_run_id, status=fallback_status, label=None, reason="Primary provider failed before fallback",
                                error_code=fallback_status, error_message="Fallback provider was used",
                            )
                            try:
                                completion_run_id = inference_writer.start_followup_run(
                                    eval_run_id,
                                    model_id=llm_meta.get("_model_id") or LLM_FALLBACK_MODEL,
                                    provider="openai_compatible",
                                )
                            except Exception:
                                completion_run_id = None
                                logger.exception("Could not create fallback inference attempt | link={}", link)
                        if completion_run_id is not None:
                            inference_writer.complete(
                                completion_run_id,
                                status=inference_status,
                                label=llm_label,
                                reason=llm_reason,
                                parsed_response={key: value for key, value in llm_meta.items() if not key.startswith("_")},
                                latency_ms=max(round((datetime.utcnow() - inference_started_at).total_seconds() * 1000), 0),
                                error_code=None if inference_status == "success" else inference_status,
                                error_message=None if inference_status == "success" else llm_reason,
                                actual_model_id=llm_meta.get("_model_id"),
                            )
                    if sample is not None:
                        sample["llm_label"] = llm_label
                        sample["llm_reason"] = llm_reason[:500]

                    # Count LLM labels for scan stats
                    if llm_label == "irrelevant":
                        irrelevant_count += 1
                    elif llm_label == "noise":
                        noise_count += 1
                    elif llm_label == "unsure":
                        unsure_count += 1

                    if llm_label == "irrelevant":
                        logger.info(
                            "LLM classified article as irrelevant; persisting as excluded | title={} reason={}",
                            title,
                            llm_reason,
                        )

                    if llm_label == "relevant" and llm_keywords:
                        matched_kw_str = ", ".join(llm_keywords)

                    # ---- Parse mảng diseases từ LLM ----
                    # Mỗi bệnh là 1 phần tử, cho phép xử lý bài đề cập nhiều bệnh cùng lúc
                    diseases_list = (
                        [
                            item for item in (llm_meta.get("diseases") or [])
                            if isinstance(item, dict)
                        ]
                        if llm_label == "relevant"
                        else []
                    )
                    
                    # Fallback backward compat: nếu LLM cũ trả về field cũ (không phải mảng)
                    if llm_label == "relevant" and not diseases_list and stage1_route == "keyword":
                        llm_cumulative = llm_meta.get("cumulative_cases", 0)
                        llm_new = llm_meta.get("new_cases", 0)
                        
                        if llm_cumulative == 0 and llm_new == 0:
                            regex_cases = extract_case_count(title + " " + summary, keywords)
                            fallback_cum = 0
                            fallback_unspecified = regex_cases
                            fallback_new = 0
                        else:
                            fallback_cum = llm_cumulative
                            fallback_new = llm_new
                            fallback_unspecified = 0
                        
                        # Tạo mảng diseases giả từ field cũ (chỉ 1 bệnh)
                        diseases_list = [{
                            "disease_name": (llm_keywords[0] if llm_keywords else matched_kw_str.split(", ")[0]),
                            "cumulative_cases": fallback_cum,
                            "new_cases": fallback_new,
                            "unspecified_cases": fallback_unspecified,
                            "event_start_date": llm_meta.get("event_start_date"),
                            "event_end_date": llm_meta.get("event_end_date"),
                        }]
                    
                    # Keep legacy fields normalized for resolver matching only.
                    for disease in diseases_list:
                        for field in ("cumulative_cases", "new_cases", "suspected_cases"):
                            disease[field] = _normalize_llm_case_count(disease.get(field))
                    # Cập nhật keywords_matched cho bài nhiều bệnh
                    # Chỉ lấy bệnh có số ca > 0 (confirmed hoặc suspected) để tránh match ngữ cảnh rộng
                    if llm_label == "relevant" and diseases_list and stage1_route == "keyword":
                        disease_names_from_llm = [
                            d.get("disease_name") for d in diseases_list
                            if d.get("disease_name")
                            and (d.get("cumulative_cases", 0) > 0 or d.get("new_cases", 0) > 0 or d.get("suspected_cases", 0) > 0)
                        ]
                        if disease_names_from_llm:
                            matched_kw_str = ", ".join(disease_names_from_llm)
                        elif llm_keywords:
                            matched_kw_str = ", ".join(llm_keywords)

                    # Tổng số ca của bệnh đầu tiên (dùng để resolve_event)
                    # Ưu tiên confirmed, fallback sang suspected nếu không có confirmed
                    primary_disease = diseases_list[0] if diseases_list else {}
                    cumulative_cases = primary_disease.get("cumulative_cases", 0)
                    new_cases = primary_disease.get("new_cases", 0)
                    # ---- Location: LLM first, normalize via province gazetteer ----
                    raw_location = llm_meta.get("location")
                    if not raw_location or str(raw_location).strip().lower() in ["", "null", "none"]:
                        raw_location = "unknown"

                    location_list = parse_location_list(raw_location)

                    # Fallback: scan article body for province names if LLM gave nothing
                    if location_list == ["unknown"]:
                        body_text = f"{title} {effective_summary}"
                        body_matches = extract_locations_from_text(body_text)
                        if body_matches != ["unknown"]:
                            location_list = body_matches

                    location_merged = ", ".join(location_list)

                    source_domain = get_domain(link)

                    is_trusted = source_domain in whitelist
                    if not is_trusted:
                        logger.debug("Article skipped | reason=non_whitelisted_domain domain={}", source_domain)
                        continue

                    llm_normalized_title = llm_meta.get("normalized_title", "") or ""
                    article_dto = schemas.ArticleCreate(
                        title=title,
                        link=link,
                        summary=effective_summary[:500] + "..." if len(effective_summary) > 500 else effective_summary,
                        source=source_domain,
                        published_date=pub_date,
                        keywords_matched=matched_kw_str,
                        llm_normalized_title=llm_normalized_title,
                        is_whitelisted=True,
                        outbreak_relevance_score=calculate_outbreak_relevance_score(
                            title,
                            effective_summary,
                            [kw.strip() for kw in matched_kw_str.split(",") if kw.strip()],
                        ),
                        tags=None,
                    )
                    article_dto.is_suspected_false_positive = article_dto.outbreak_relevance_score < 3

                    # Sync logic: Kiểm tra link trùng lặp cho tất cả các nguồn
                    existing = crud.get_article_by_link(db, link)
                    if existing:
                        if eval_item_id is not None:
                            try:
                                inference_writer.attach_article(eval_item_id, existing.id)
                            except Exception:
                                logger.exception("Could not attach existing article to LLM evaluation item | article_id={}", existing.id)
                        if sample is not None:
                            sample["article_id"] = existing.id
                            sample["predicted_disease"] = (
                                existing.details.keywords_matched[:500]
                                if existing.details and existing.details.keywords_matched else None
                            )
                            sample["predicted_location"] = (
                                existing.details.location[:255]
                                if existing.details and existing.details.location else None
                            )
                            sample["predicted_event_date"] = existing.event.event_date if existing.event else None
                            sample["predicted_case_values"] = json.dumps([
                                case.reported_value for case in existing.cases
                                if case.reported_value is not None
                            ])
                        logger.debug("Article link already exists | link={} article_id={}", link, existing.id)
                        continue

                    try:
                        if stage1_route == "context" or llm_label is None or llm_label in {"noise", "irrelevant", "unsure"}:
                            event = None
                            event_match_score = None
                            dedupe_reason = "gate_b_pending_analyst_review" if stage1_route == "context" else f"Excluded by LLM status/label: {llm_meta.get('_inference_status')}/{llm_label}"
                        else:
                            event, event_match_score, dedupe_reason, _ = event_service.resolve_event_for_article(
                                db=db,
                                title=title,
                                normalized_title=llm_normalized_title,
                                summary=effective_summary,
                                matched_keywords=matched_kw_str,
                                pub_date=pub_date,
                                location=location_merged,
                                cumulative_cases=cumulative_cases,
                                new_cases=new_cases,
                                severity=llm_meta.get("severity"),
                                suspected_cases=primary_disease.get("suspected_cases", 0),
                                event_date=_parse_report_date(primary_disease.get("event_start_date")),
                            )
                        article_dto.event_id = event.id if event else None
                        article_dto.event_match_score = event_match_score
                        article_dto.dedupe_reason = dedupe_reason

                        # A tag is only a source claim for one disease; never add new and cumulative counts.
                        if len(diseases_list) == 1:
                            disease = diseases_list[0]
                            observations = disease.get("observations")
                            if isinstance(observations, list) and observations:
                                confirmed_values = [
                                    _normalize_llm_case_count(item.get("reported_value"))
                                    for item in observations if isinstance(item, dict) and item.get("case_type") == "confirmed"
                                ]
                                suspected_values = [
                                    _normalize_llm_case_count(item.get("reported_value"))
                                    for item in observations if isinstance(item, dict) and item.get("case_type") == "suspected"
                                ]
                                total_confirmed = max(confirmed_values, default=0)
                                total_suspected = max(suspected_values, default=0)
                            else:
                                total_confirmed = max(disease["cumulative_cases"], disease["new_cases"]) if disease.get("case_status") in {"confirmed", "confirmed+suspected"} else 0
                                total_suspected = disease["suspected_cases"]
                            if total_confirmed and total_suspected:
                                article_dto.tags = f"cases:{total_confirmed},suspected:{total_suspected}"
                            elif total_suspected:
                                article_dto.tags = f"suspected:{total_suspected}"
                            elif total_confirmed:
                                article_dto.tags = f"cases:{total_confirmed}"
                        saved_article = crud.create_article(db, article_dto)
                        saved_article.is_excluded = stage1_route == "context" or llm_label is None or llm_label in {"noise", "irrelevant", "unsure"}
                        saved_article.details.stage1_route = stage1_route
                        saved_article.details.llm_reason = llm_reason[:500]
                        if signal_match:
                            saved_article.details.context_signal_type = signal_match.signal_type
                            saved_article.details.context_matched_phrases = json.dumps(signal_match.matched_phrases, ensure_ascii=False)[:1000]
                            saved_article.details.context_evidence_text = signal_match.evidence_text
                        relevance_evidence = llm_meta.get("relevance_evidence")
                        evidence_signal_type = (
                            relevance_evidence.get("signal_type")
                            if isinstance(relevance_evidence, dict) else None
                        )
                        if llm_label == "relevant" and evidence_signal_type in {
                            "case_report", "outbreak", "official_alert", "field_response",
                        }:
                            saved_article.details.context_signal_type = evidence_signal_type

                        from ..evaluation.models import ArticleEvaluation as EvalModel
                        db.add(EvalModel(article_id=saved_article.id, llm_label=llm_label))

                        observed_values = []
                        if event is not None:
                            for disease_entry in diseases_list:
                                for observation in _case_observations(
                                    disease_entry, saved_article.id, pub_date, location_merged,
                                    title, article_dto.summary or "",
                                ):
                                    db.add(observation)
                                    observed_values.append(observation.reported_value)

                        if sample is not None:
                            sample["predicted_disease"] = matched_kw_str[:500]
                            sample["predicted_location"] = location_merged[:255]
                            sample["predicted_event_date"] = event.event_date if event else None
                            sample["predicted_case_values"] = json.dumps(observed_values)
                        db.commit()
                        if eval_item_id is not None:
                            try:
                                inference_writer.attach_article(eval_item_id, saved_article.id)
                            except Exception:
                                logger.exception("Could not attach article to LLM evaluation item | article_id={}", saved_article.id)
                        if sample is not None:
                            sample["article_id"] = saved_article.id
                        saved_count += 1
                        feed_saved += 1
                    except Exception as exc:
                        db.rollback()
                        feed_errors += 1
                        feed_error_sample = str(exc)
                        logger.exception("Article skipped due to error | link={} err={}", link, exc)
                        continue
                    # Theo dõi số bài theo từng bệnh (disease_counts)
                    for d_name_key in disease_names(
                        [d.get("disease_name") for d in diseases_list]
                        if stage1_route == "keyword" and llm_label == "relevant" else []
                    ):
                        disease_counts[d_name_key] = disease_counts.get(d_name_key, 0) + 1

            except Exception as exc:
                db.rollback()
                feed_errors += 1
                feed_error_sample = str(exc)
                logger.exception("Error parsing feed | feed_url={}", feed_url)
            finally:
                _persist_crawl_run(
                    feed_url, source_ids.get(feed_url), feed_started_at,
                    feed_entries_fetched, feed_passed_stage1, feed_saved,
                    feed_errors, feed_error_sample, feed_samples,
                    scan_run_id, feed_eligible_entries, gate_b_counts, feed_gate_b_active,
                )

        _finalize_scan_run(scan_run_id, "completed", len(all_feeds))
        execution_time = (datetime.now() - start_time).total_seconds()
        logger.info(
            "Scan crawl completed | saved_trusted_count={} seen_links={} duration={:.2f}s",
            saved_count,
            len(seen_links),
            execution_time
        )
        
        result = schemas.ScanResult(
            saved_trusted_count=saved_count,
            execution_time=execution_time,
            disease_counts=disease_counts,
            total_checked=total_checked,
            noise_count=noise_count,
            irrelevant_count=irrelevant_count,
            unsure_count=unsure_count,
            started_at=start_time,
        )
        return result
    except Exception:
        if scan_run_id is not None:
            try:
                _finalize_scan_run(scan_run_id, "failed")
            except Exception:
                logger.exception("Could not mark scan failed | scan_run_id={}", scan_run_id)
        raise
    finally:
        _finish_llm_session()
        is_scanning_flag = False

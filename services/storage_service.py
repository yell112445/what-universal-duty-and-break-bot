import os
import io
import json
import asyncio
from typing import Any, Dict, Optional
import re
from datetime import date, datetime, timedelta
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment

BASE_DIR = os.path.dirname(os.path.dirname(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
OPERATIONS_DIR = os.path.join(DATA_DIR, "operations")
AUTHORIZED_USERS_DIR = os.path.join(DATA_DIR, "authorized_users")

# Lock แยกตามหมวดหมู่เพื่อป้องกัน blocking ข้ามกัน
_duties_lock = asyncio.Lock()
_op_status_lock = asyncio.Lock()
_op_data_lock = asyncio.Lock()
_db_lock = asyncio.Lock()

async def read_json_file(file_path: str, default: Any = None) -> Any:
    """อ่านไฟล์ JSON แบบ Asynchronous ไม่บล็อก Event Loop"""
    def _read():
        if not os.path.exists(file_path):
            return default
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, FileNotFoundError):
            return default
        except Exception as e:
            print(f"[StorageService] Error reading {file_path}: {e}")
            return default
    return await asyncio.to_thread(_read)

async def write_json_file(file_path: str, data: Any) -> bool:
    """เขียนไฟล์ JSON แบบ Asynchronous ไม่บล็อก Event Loop"""
    def _write():
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        try:
            with open(file_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            return True
        except Exception as e:
            print(f"[StorageService] Error writing {file_path}: {e}")
            return False
    return await asyncio.to_thread(_write)

# --- 1. Duty Tracker Storage ---
CURRENT_DUTIES_FILE = os.path.join(DATA_DIR, "current_duties.json")
PENDING_ALERTS_FILE = os.path.join(DATA_DIR, "pending_alerts.json")
LAST_MSG_FILE = os.path.join(DATA_DIR, "last_message_id.json")

async def load_current_duties() -> Dict[str, Any]:
    async with _duties_lock:
        return await read_json_file(CURRENT_DUTIES_FILE, {}) or {}

async def save_current_duties(data: Dict[str, Any]) -> bool:
    async with _duties_lock:
        return await write_json_file(CURRENT_DUTIES_FILE, data)

async def load_pending_alerts() -> Dict[str, Any]:
    async with _duties_lock:
        return await read_json_file(PENDING_ALERTS_FILE, {}) or {}

async def save_pending_alerts(data: Dict[str, Any]) -> bool:
    async with _duties_lock:
        return await write_json_file(PENDING_ALERTS_FILE, data)

async def load_last_message_id() -> int:
    async with _duties_lock:
        data = await read_json_file(LAST_MSG_FILE, 0)
        try:
            return int(data)
        except (ValueError, TypeError):
            return 0

async def save_last_message_id(msg_id: int) -> bool:
    async with _duties_lock:
        return await write_json_file(LAST_MSG_FILE, int(msg_id))

# --- 2. Operations Storage ---
OPERATION_STATUS_FILE = os.path.join(DATA_DIR, "operation_status.json")

async def load_operation_status() -> Dict[str, Any]:
    async with _op_status_lock:
        return await read_json_file(OPERATION_STATUS_FILE, {}) or {}

async def save_operation_status(data: Dict[str, Any]) -> bool:
    async with _op_status_lock:
        return await write_json_file(OPERATION_STATUS_FILE, data)

def get_operation_daily_filepath(date_obj) -> str:
    y = date_obj.strftime("%Y")
    m = date_obj.strftime("%m")
    d = date_obj.strftime("%d")
    return os.path.join(OPERATIONS_DIR, y, m, f"{d}.json")

async def load_operation_daily_data(date_obj) -> Dict[str, Any]:
    path = get_operation_daily_filepath(date_obj)
    async with _op_data_lock:
        return await read_json_file(path, {}) or {}

async def load_operation_monthly_data(year: int, month: int) -> Dict[str, Any]:
    """รวมข้อมูลการปฏิบัติงานทั้งเดือนจากไฟล์ YYYY/MM/DD.json ทั้งหมด"""
    month_dir = os.path.join(OPERATIONS_DIR, f"{year:04d}", f"{month:02d}")
    if not os.path.isdir(month_dir):
        return {}

    async with _op_data_lock:
        def _collect():
            aggregated: Dict[str, Any] = {}
            day_files = sorted(f for f in os.listdir(month_dir) if f.endswith(".json"))
            for fname in day_files:
                day_str = fname[:-5]
                date_label = f"{year:04d}-{month:02d}-{day_str}"
                fpath = os.path.join(month_dir, fname)
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        daily_data = json.load(f) or {}
                except Exception:
                    continue

                if not isinstance(daily_data, dict):
                    continue

                for uid, udata in daily_data.items():
                    if not isinstance(udata, dict):
                        continue
                    sessions = udata.get("sessions", [])
                    if not sessions:
                        continue

                    entry = aggregated.setdefault(uid, {
                        "player_name": udata.get("player_name", f"User {uid}"),
                        "days": set(),
                        "total_seconds": 0,
                        "sessions": []
                    })
                    if udata.get("player_name"):
                        entry["player_name"] = udata["player_name"]
                    entry["days"].add(day_str)

                    for s in sessions:
                        dur = int(s.get("duration_seconds", 0))
                        entry["total_seconds"] += dur
                        entry["sessions"].append({
                            "date": date_label,
                            "start": s.get("start", ""),
                            "end": s.get("end", ""),
                            "duration_seconds": dur,
                            "source": s.get("source", "")
                        })

            result: Dict[str, Any] = {}
            for uid, entry in aggregated.items():
                result[uid] = {
                    "player_name": entry["player_name"],
                    "days_worked": len(entry["days"]),
                    "sessions_count": len(entry["sessions"]),
                    "total_seconds": entry["total_seconds"],
                    "sessions": entry["sessions"]
                }
            return result

        return await asyncio.to_thread(_collect)

def _format_duration_text(total_seconds: int) -> str:
    total_seconds = max(0, int(total_seconds))
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    parts = []
    if hours > 0:
        parts.append(f"{hours} ชม.")
    if minutes > 0:
        parts.append(f"{minutes} นาที")
    if seconds > 0 or not parts:
        parts.append(f"{seconds} วินาที")
    return " ".join(parts)

def _style_worksheet(ws, header_fill_hex: str = "1E293B"):
    """จัดรูปแบบหัวตารางและความกว้างคอลัมน์ให้อ่านง่ายใน Excel"""
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color=header_fill_hex, end_color=header_fill_hex, fill_type="solid")
    for cell in ws[1]:
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for col in ws.columns:
        max_len = 0
        col_letter = col[0].column_letter
        for cell in col:
            val = str(cell.value or "")
            if len(val) > max_len:
                max_len = len(val)
        ws.column_dimensions[col_letter].width = min(max(max_len + 4, 12), 45)

def _build_operation_workbook(
    summary_title: str,
    rows: list[dict],
    is_monthly: bool,
    min_hours: float = 0.0
) -> tuple[io.BytesIO, int, int, list[dict]]:
    """สร้าง Workbook สรุปรายคน (Sheet 1) + ประวัติรอบงาน (Sheet 2) สำหรับคิดโบนัส"""
    wb = Workbook()
    ws_summary = wb.active
    ws_summary.title = summary_title

    summary_headers = ["No.", "Discord ID", "Player Name", "Unit"]
    if is_monthly:
        summary_headers.append("Days Worked")
    summary_headers.extend([
        "Total Sessions", "Total Duration (Sec)", "Total Duration (Formatted)", "Total Hours"
    ])
    ws_summary.append(summary_headers)

    ws_logs = wb.create_sheet(title="Session Logs")
    log_headers = ["Date"] if is_monthly else []
    log_headers.extend([
        "Discord ID", "Player Name", "Unit", "Start Time",
        "End Time", "Duration (Sec)", "Duration (Formatted)", "Source"
    ])
    ws_logs.append(log_headers)

    sorted_rows = sorted(rows, key=lambda r: r["total_seconds"], reverse=True)
    filtered_rows: list[dict] = []
    total_time_sec = 0

    for item in sorted_rows:
        user_total_sec = int(item["total_seconds"])
        if (user_total_sec / 3600.0) < min_hours:
            continue

        rank = len(filtered_rows) + 1
        total_time_sec += user_total_sec
        filtered_rows.append(item)

        summary_row = [rank, item["user_id"], item["player_name"], item["unit"]]
        if is_monthly:
            summary_row.append(item["days_worked"])
        summary_row.extend([
            item["sessions_count"],
            user_total_sec,
            _format_duration_text(user_total_sec),
            round(user_total_sec / 3600.0, 2)
        ])
        ws_summary.append(summary_row)

        for s in item["sessions"]:
            dur = int(s.get("duration_seconds", 0))
            log_row = [s.get("date", "")] if is_monthly else []
            log_row.extend([
                item["user_id"],
                item["player_name"],
                item["unit"],
                s.get("start", ""),
                s.get("end", ""),
                dur,
                _format_duration_text(dur),
                s.get("source", "")
            ])
            ws_logs.append(log_row)

    _style_worksheet(ws_summary, "1E293B")
    _style_worksheet(ws_logs, "334155")

    excel_buf = io.BytesIO()
    wb.save(excel_buf)
    excel_buf.seek(0)
    return excel_buf, len(filtered_rows), total_time_sec, filtered_rows

def build_daily_operation_excel(
    daily_data: Dict[str, Any],
    min_hours: float = 0.0,
    unit_map: Optional[Dict[str, str]] = None
) -> tuple[io.BytesIO, int, int, list[dict]]:
    """สร้างไฟล์ Excel สรุปรายวันแบบรายคน (Daily Summary + Session Logs)"""
    rows = []
    for uid, udata in (daily_data or {}).items():
        if not isinstance(udata, dict):
            continue
        sessions = udata.get("sessions", [])
        total_sec = sum(int(s.get("duration_seconds", 0)) for s in sessions)
        rows.append({
            "user_id": str(uid),
            "player_name": udata.get("player_name", f"User {uid}"),
            "unit": (unit_map or {}).get(str(uid), "ไม่ระบุหน่วย"),
            "days_worked": 1,
            "sessions_count": len(sessions),
            "total_seconds": total_sec,
            "sessions": sessions
        })
    return _build_operation_workbook("Daily Summary", rows, is_monthly=False, min_hours=min_hours)

def build_monthly_operation_excel(
    year: int,
    month: int,
    monthly_data: Dict[str, Any],
    min_hours: float = 0.0,
    unit_map: Optional[Dict[str, str]] = None
) -> tuple[io.BytesIO, int, int, list[dict]]:
    """สร้างไฟล์ Excel สรุปรายเดือนแบบรายคน (Monthly Summary + Session Logs)"""
    rows = []
    for uid, udata in (monthly_data or {}).items():
        if not isinstance(udata, dict):
            continue
        rows.append({
            "user_id": str(uid),
            "player_name": udata.get("player_name", f"User {uid}"),
            "unit": (unit_map or {}).get(str(uid), "ไม่ระบุหน่วย"),
            "days_worked": int(udata.get("days_worked", 0)),
            "sessions_count": int(udata.get("sessions_count", 0)),
            "total_seconds": int(udata.get("total_seconds", 0)),
            "sessions": udata.get("sessions", [])
        })
    return _build_operation_workbook("Monthly Summary", rows, is_monthly=True, min_hours=min_hours)

async def save_operation_session_data(user_id: str, player_name: str, start: str, end: str, duration: float, source: str = "manual"):
    try:
        dt = datetime.fromisoformat(start)
    except Exception:
        dt = datetime.now()
    path = get_operation_daily_filepath(dt)

    async with _op_data_lock:
        daily_data = await read_json_file(path, {}) or {}
        if user_id not in daily_data:
            daily_data[user_id] = {
                "player_name": player_name,
                "sessions": []
            }
        daily_data[user_id]["player_name"] = player_name
        daily_data[user_id]["sessions"].append({
            "start": start,
            "end": end,
            "duration_seconds": duration,
            "source": source
        })
        await write_json_file(path, daily_data)

# --- 3. Breaktime Storage ---
DB_FILE = os.path.join(DATA_DIR, "database.json")

async def read_leave_db() -> Dict[str, Any]:
    async with _db_lock:
        data = await read_json_file(DB_FILE, None)
        if data is None or not isinstance(data, dict):
            data = {
                "leave_board_message_id": None,
                "leave_panel_message_id": None,
                "leave_records": [],
                "user_data": {}
            }
        data.setdefault("leave_records", [])
        data.setdefault("user_data", {})
        data.setdefault("leave_board_message_id", None)
        data.setdefault("leave_panel_message_id", None)
        # ซ่อมแซมประวัติเดิมที่บันทึกปี พ.ศ. หรือ ค.ศ. เกินให้อัตโนมัติ
        for r in data.get("leave_records", []):
            if "start_date" in r:
                r["start_date"] = sanitize_iso_date(r["start_date"])
            if "end_date" in r:
                r["end_date"] = sanitize_iso_date(r["end_date"])
        return data

async def write_leave_db(data: Dict[str, Any]) -> bool:
    async with _db_lock:
        return await write_json_file(DB_FILE, data)

# --- 4. Welcome Ticket / Introduction Storage ---
WELCOME_TICKETS_FILE = os.path.join(DATA_DIR, "welcome_tickets.json")
_welcome_lock = asyncio.Lock()

async def load_welcome_tickets() -> Dict[str, Any]:
    async with _welcome_lock:
        data = await read_json_file(WELCOME_TICKETS_FILE, None)
        if data is None or not isinstance(data, dict):
            data = {"_system": {"enabled": True}, "tickets": {}}
        data.setdefault("_system", {"enabled": True})
        data.setdefault("tickets", {})
        return data

async def save_welcome_tickets(data: Dict[str, Any]) -> bool:
    async with _welcome_lock:
        return await write_json_file(WELCOME_TICKETS_FILE, data)



# --- Smart Date Parser & Year Sanitizer (พ.ศ. / ค.ศ. Full Support) ---
THAI_MONTHS = {
    "มกราคม": 1, "ม.ค.": 1, "มค": 1, "มกรา": 1, "jan": 1, "january": 1,
    "กุมภาพันธ์": 2, "ก.พ.": 2, "กพ": 2, "กุมภา": 2, "feb": 2, "february": 2,
    "มีนาคม": 3, "มี.ค.": 3, "มีค": 3, "มีนา": 3, "mar": 3, "march": 3,
    "เมษายน": 4, "เม.ย.": 4, "เมย": 4, "เมษา": 4, "apr": 4, "april": 4,
    "พฤษภาคม": 5, "พ.ค.": 5, "พค": 5, "พฤษภา": 5, "may": 5,
    "มิถุนายน": 6, "มิ.ย.": 6, "มิย": 6, "มิถุนา": 6, "jun": 6, "june": 6,
    "กรกฎาคม": 7, "ก.ค.": 7, "กค": 7, "กรกฎา": 7, "jul": 7, "july": 7,
    "สิงหาคม": 8, "ส.ค.": 8, "สค": 8, "สิงหา": 8, "aug": 8, "august": 8,
    "กันยายน": 9, "ก.ย.": 9, "กย": 9, "กันยา": 9, "sep": 9, "september": 9,
    "ตุลาคม": 10, "ต.ค.": 10, "ตค": 10, "ตุลา": 10, "oct": 10, "october": 10,
    "พฤศจิกายน": 11, "พ.ย.": 11, "พย": 11, "พฤศจิกา": 11, "nov": 11, "november": 11,
    "ธันวาคม": 12, "ธ.ค.": 12, "ธค": 12, "ธันวา": 12, "dec": 12, "december": 12
}

def parse_smart_date(date_str: str, tz=None) -> Optional[date]:
    """แปลงข้อความวันที่เป็น date object (ค.ศ. เสมอ) อย่างชาญฉลาด
    รองรับทั้ง พ.ศ., ค.ศ., ตัวย่อ 2 หลัก, วันนี้, พรุ่งนี้, ชื่อเดือนไทย/อังกฤษ
    """
    if not date_str or not isinstance(date_str, str):
        return None

    raw = date_str.strip().lower()
    from zoneinfo import ZoneInfo
    target_tz = tz or ZoneInfo("Asia/Bangkok")
    now_dt = datetime.now(target_tz)
    today = now_dt.date()

    if raw in ["วันนี้", "today", "now"]:
        return today
    if raw in ["พรุ่งนี้", "tomorrow", "tmr"]:
        return today + timedelta(days=1)
    if raw in ["มะรืน", "มะรืนนี้", "day after tomorrow"]:
        return today + timedelta(days=2)

    # ยุบจุดในตัวย่อเดือนไทย เช่น ต.ค. -> ตค
    raw = re.sub(r'(?<=[ก-ฮ])\.(?=[ก-ฮ]|\s|$)', '', raw)

    # แยกคำหรือตัวเลข
    clean = re.sub(r'[\/\-\.\s,]+', ' ', raw).strip()
    tokens = clean.split()

    day = None
    month = None
    year = None

    if len(tokens) == 3:
        d_part, m_part, y_part = tokens
        try:
            day = int(d_part)
        except ValueError:
            return None

        if m_part in THAI_MONTHS:
            month = THAI_MONTHS[m_part]
        elif m_part.isdigit():
            month = int(m_part)
        else:
            return None

        try:
            year = int(y_part)
        except ValueError:
            return None

    elif len(tokens) == 2:
        d_part, m_part = tokens
        try:
            day = int(d_part)
        except ValueError:
            return None

        if m_part in THAI_MONTHS:
            month = THAI_MONTHS[m_part]
        elif m_part.isdigit():
            month = int(m_part)
        else:
            return None

        year = today.year
    else:
        return None

    # ปรับปี ค.ศ. / พ.ศ. ให้เป็น ค.ศ. ถูกต้องเสมอ
    if year >= 2400:
        # พ.ศ. ชัดเจน เช่น 2569 -> 2026
        year = year - 543
    elif 40 <= year <= 99:
        # พ.ศ. 2 หลัก เช่น 69 -> 2569 -> 2026
        year = (2500 + year) - 543
    elif 0 <= year < 40:
        # ค.ศ. 2 หลัก เช่น 26 -> 2026
        year = 2000 + year

    try:
        parsed_d = date(year, month, day)
        if len(tokens) == 2 and parsed_d < today:
            parsed_d = date(year + 1, month, day)
        return parsed_d
    except ValueError:
        return None

def parse_smart_month(month_str: str, tz=None) -> Optional[tuple[int, int]]:
    """
    แปลงข้อความเดือน/ปี ให้เป็น (year, month) ในระบบ ค.ศ. เสมอ
    รองรับ 'เดือนนี้', 'เดือนที่แล้ว', 'MM/YYYY', 'MM/YY', 'YYYY-MM', 'MM-YYYY' (ทั้ง ค.ศ. และ พ.ศ.)
    """
    today = datetime.now(tz).date() if tz else date.today()
    s = (month_str or "").strip().lower()
    if not s or s in ("วันนี้", "เดือนนี้", "this_month", "current"):
        return today.year, today.month
    if s in ("เดือนที่แล้ว", "เดือนก่อน", "last_month"):
        first_of_this_month = today.replace(day=1)
        prev_month_last_day = first_of_this_month - timedelta(days=1)
        return prev_month_last_day.year, prev_month_last_day.month

    tokens = [int(t) for t in re.findall(r"\d+", s)]
    if len(tokens) == 1:
        month = tokens[0]
        year = today.year
    elif len(tokens) == 2:
        a, b = tokens
        if a > 12 or a >= 1000:
            year, month = a, b
        else:
            month, year = a, b
    else:
        return None

    if year >= 2400:
        year -= 543
    elif 40 <= year <= 99:
        year = (2500 + year) - 543
    elif 0 <= year < 40:
        year = 2000 + year

    if not (1 <= month <= 12) or not (1900 <= year <= 2300):
        return None
    return year, month

def sanitize_iso_date(d_str: str) -> str:
    """ซ่อมแซมและปรับปี ค.ศ. / พ.ศ. ให้ถูกต้องเสมอ เช่น หากถูกบันทึกเป็น 2569 หรือ 3112 ให้ปรับเป็น ค.ศ. 2026"""
    if not d_str or not isinstance(d_str, str):
        return d_str
    try:
        parts = d_str.split("-")
        if len(parts) == 3:
            y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
            if y > 3000:
                y -= 543 * 2
            elif y >= 2400:
                y -= 543
            return f"{y:04d}-{m:02d}-{d:02d}"
    except Exception:
        pass
    return d_str

# --- 6. Discord Embed & Text Limit Protection Helpers ---
def chunk_lines_by_length(lines: list[str], max_len: int = 900) -> list[str]:
    """
    รวมรายการข้อความทีละบรรทัดเป็นกลุ่มๆ โดยแต่ละกลุ่มยาวไม่เกิน max_len ตัวอักษรอย่างปลอดภัย
    (Discord embed field value limit: 1024)
    """
    if not lines:
        return []
    chunks = []
    current_chunk = []
    current_len = 0
    for line in lines:
        line_len = len(line) + 1  # รวม \n
        if current_chunk and (current_len + line_len > max_len):
            chunks.append("\n".join(current_chunk))
            current_chunk = [line]
            current_len = line_len
        else:
            current_chunk.append(line)
            current_len += line_len
    if current_chunk:
        chunks.append("\n".join(current_chunk))
    return chunks

def get_embed_length(embed) -> int:
    """คำนวณความยาวตัวอักษรทั้งหมดใน Discord Embed (Discord max limit: 6000)"""
    total = len(getattr(embed, "title", "") or "") + len(getattr(embed, "description", "") or "")
    footer = getattr(embed, "footer", None)
    if footer and getattr(footer, "text", None):
        total += len(footer.text)
    author = getattr(embed, "author", None)
    if author and getattr(author, "name", None):
        total += len(author.name)
    for f in getattr(embed, "fields", []):
        total += len(getattr(f, "name", "") or "") + len(getattr(f, "value", "") or "")
    return total

def add_chunked_fields(
    embed,
    field_title: str,
    lines: list[str],
    max_len: int = 900,
    max_fields: int = 20,
    empty_text: str = "*— ไม่มีรายชื่อ —*",
    inline: bool = False
):
    """
    เพิ่ม fields ลงใน embed โดยแบ่งตามความยาว max_len และจำกัดไม่ให้เกิน max_fields
    พร้อมป้องกันไม่ให้ field value เกิน 1024 ตัวอักษร และ Embed ทั้งหมดไม่เกิน 5500 ตัวอักษร
    """
    if not lines:
        embed.add_field(name=field_title, value=empty_text, inline=inline)
        return

    chunks = chunk_lines_by_length(lines, max_len=max_len)
    total_chunks = len(chunks)

    current_fields_count = len(getattr(embed, "fields", []))
    allowed_new_fields = min(max_fields, 24 - current_fields_count)

    if allowed_new_fields <= 0:
        return

    if total_chunks == 1:
        if get_embed_length(embed) + len(field_title) + len(chunks[0]) <= 5500:
            embed.add_field(name=field_title, value=chunks[0], inline=inline)
    else:
        for idx in range(min(total_chunks, allowed_new_fields)):
            chunk_val = chunks[idx]
            if idx == allowed_new_fields - 1 and total_chunks > allowed_new_fields:
                suffix = "\n... และอื่น ๆ อีก (ดูรายละเอียดเต็มในรายงาน)"
                if len(chunk_val) + len(suffix) <= 1020:
                    chunk_val += suffix
                title = f"{field_title} ({idx + 1}/{total_chunks})"
                if get_embed_length(embed) + len(title) + len(chunk_val) <= 5500:
                    embed.add_field(name=title, value=chunk_val, inline=inline)
                break
            else:
                title = f"{field_title} ({idx + 1}/{total_chunks})"
                if get_embed_length(embed) + len(title) + len(chunk_val) <= 5500:
                    embed.add_field(name=title, value=chunk_val, inline=inline)

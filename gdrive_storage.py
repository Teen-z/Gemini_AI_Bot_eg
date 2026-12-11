import io
import os
import re
import json
import time
import sqlite3
import threading
from collections import deque
from datetime import datetime
from google import genai
from google.genai import types
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload, MediaIoBaseDownload

from pypdf import PdfReader
import docx
import pandas as pd
from pptx import Presentation
from bs4 import BeautifulSoup

SCOPES = ['https://www.googleapis.com/auth/drive']
FOLDER_ID = os.getenv("GDRIVE_FOLDER_ID")

DB_PATH = "knowledge_index.db"
_last_sync_time = 0
SYNC_INTERVAL = 600
db_lock = threading.Lock()  # ล็อกเพื่อป้องกัน Thread แย่งกันเขียน SQLite

SYSTEM_LOGS = deque(maxlen=150)
SYSTEM_STATE = {
    "status": "idle",
    "current_task": "พร้อมรับคำสั่ง",
    "active_requests": 0,
    "last_sync": "ยังไม่เคยซิงค์",
    "total_docs": 0,
    "total_chunks": 0,
    "model": "gemini-3.5-flash-lite"
}


def add_log(level: str, source: str, message: str):
    ts = datetime.now().strftime("%H:%M:%S")
    entry = {
        "time": ts,
        "level": level,
        "source": source,
        "message": message
    }
    SYSTEM_LOGS.append(entry)
    print(f"[{ts}] [{level}] ({source}) {message}")


def get_db_connection():
    """เชื่อมต่อ SQLite ด้วย WAL mode และ Timeout สูงขึ้น ป้องกัน Database Locked"""
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def update_db_stats():
    try:
        with db_lock:
            conn = get_db_connection()
            c = conn.cursor()
            c.execute("SELECT COUNT(*) FROM documents WHERE active = 1")
            SYSTEM_STATE["total_docs"] = c.fetchone()[0]
            c.execute("SELECT COUNT(*) FROM chunks")
            SYSTEM_STATE["total_chunks"] = c.fetchone()[0]
            conn.close()
    except Exception:
        pass


def get_system_monitor() -> dict:
    update_db_stats()
    return {
        "state": SYSTEM_STATE,
        "logs": list(SYSTEM_LOGS)
    }


def get_drive_service():
    creds_json_str = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
    if creds_json_str:
        info = json.loads(creds_json_str)
        creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    elif os.path.exists("service_account.json"):
        creds = service_account.Credentials.from_service_account_file("service_account.json", scopes=SCOPES)
    else:
        raise RuntimeError("ไม่พบข้อมูลยืนยันตัวตน Google Drive")
    return build('drive', 'v3', credentials=creds, cache_discovery=False)


def init_db():
    with db_lock:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS documents (
                id TEXT PRIMARY KEY,
                drive_file_id TEXT,
                name TEXT,
                category TEXT,
                type TEXT,
                active INTEGER DEFAULT 1,
                confidential INTEGER DEFAULT 0,
                created_at TEXT
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS chunks (
                chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
                doc_id TEXT,
                doc_name TEXT,
                category TEXT,
                content TEXT,
                FOREIGN KEY(doc_id) REFERENCES documents(id) ON DELETE CASCADE
            )
        """)
        conn.commit()
        conn.close()
    update_db_stats()


init_db()


def _ocr_pdf_with_gemini(filename: str, content_bytes: bytes) -> str:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key or len(content_bytes) > 10 * 1024 * 1024:
        return ""
    try:
        SYSTEM_STATE["current_task"] = f"กำลังใช้ Gemini OCR ถอดข้อความ: {filename}"
        add_log("SYNC", "OCR", f"กำลังใช้ Gemini OCR ถอดข้อความจาก: {filename}")
        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=[
                types.Part.from_bytes(data=content_bytes, mime_type="application/pdf"),
                types.Part.from_text(text="ถอดข้อความและข้อมูลในตารางทั้งหมดจากเอกสาร PDF นี้เป็นข้อความล้วนภาษาเดิม โดยไม่ต้องสรุปหรือเพิ่มคำอธิบายใดๆ")
            ]
        )
        return (response.text or "").strip()
    except Exception as e:
        add_log("ERROR", "OCR", f"อ่านไฟล์สแกน '{filename}' ไม่สำเร็จ: {e}")
        return ""


def extract_text_bytes(filename: str, content_bytes: bytes) -> str:
    fname = filename.lower()
    text = ""
    try:
        if fname.endswith((".txt", ".md", ".log", ".json", ".csv")):
            text = content_bytes.decode("utf-8", errors="ignore")
        elif fname.endswith(".pdf"):
            reader = PdfReader(io.BytesIO(content_bytes))
            for page in reader.pages:
                t = page.extract_text()
                if t:
                    text += t + "\n"
            if not text.strip():
                text = _ocr_pdf_with_gemini(filename, content_bytes)
        elif fname.endswith(".docx"):
            doc = docx.Document(io.BytesIO(content_bytes))
            for p in doc.paragraphs:
                if p.text:
                    text += p.text + "\n"
        elif fname.endswith((".xlsx", ".xls")):
            df = pd.read_excel(io.BytesIO(content_bytes))
            text = df.to_string(index=False)
        elif fname.endswith(".pptx"):
            prs = Presentation(io.BytesIO(content_bytes))
            for slide in prs.slides:
                for shape in slide.shapes:
                    if hasattr(shape, "text") and shape.text:
                        text += shape.text + "\n"
        elif fname.endswith((".html", ".htm")):
            soup = BeautifulSoup(content_bytes, "html.parser")
            text = soup.get_text(separator="\n")
    except Exception as e:
        add_log("ERROR", "EXTRACT", f"แปลงไฟล์ '{filename}' ผิดพลาด: {e}")
    return re.sub(r'\n{3,}', '\n\n', text).strip()


def split_into_chunks(content: str, max_chunk_size: int = 1500) -> list[str]:
    paragraphs = re.split(r'\n\s*\n', content)
    chunks = []
    current = ""
    for p in paragraphs:
        p = p.strip()
        if not p:
            continue
        if len(current) + len(p) + 2 <= max_chunk_size:
            current += ("\n\n" + p if current else p)
        else:
            if current:
                chunks.append(current)
            while len(p) > max_chunk_size:
                chunks.append(p[:max_chunk_size])
                p = p[max_chunk_size:]
            current = p
    if current:
        chunks.append(current)
    return chunks


def _list_files_recursive(service, folder_id: str, category_name: str = "ทั่วไป") -> list[dict]:
    found_files = []
    page_token = None
    while True:
        query = f"'{folder_id}' in parents and trashed = false and name != 'sources.json' and name != 'chat_logs.jsonl'"
        res = service.files().list(
            q=query,
            fields="nextPageToken, files(id, name, mimeType, createdTime)",
            pageToken=page_token,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True
        ).execute()

        for f in res.get("files", []):
            if f["mimeType"] == "application/vnd.google-apps.folder":
                found_files.extend(_list_files_recursive(service, f["id"], category_name=f["name"]))
            else:
                f["category"] = category_name
                found_files.append(f)

        page_token = res.get("nextPageToken")
        if not page_token:
            break
    return found_files


def sync_drive_to_sqlite(force_refresh: bool = False):
    global _last_sync_time
    if not FOLDER_ID:
        return

    now = time.time()
    if not force_refresh and _last_sync_time > 0 and (now - _last_sync_time < SYNC_INTERVAL):
        return

    SYSTEM_STATE["status"] = "syncing"
    SYSTEM_STATE["current_task"] = "กำลังสแกนไฟล์ใน Google Drive..."
    add_log("SYNC", "GDRIVE", "เริ่มซิงค์ไฟล์จาก Google Drive...")

    try:
        service = get_drive_service()
        drive_files = _list_files_recursive(service, FOLDER_ID)
        drive_ids = {f["id"] for f in drive_files}

        with db_lock:
            conn = get_db_connection()
            c = conn.cursor()

            c.execute("SELECT id, drive_file_id, name FROM documents WHERE drive_file_id IS NOT NULL")
            for doc_id, d_id, d_name in c.fetchall():
                if d_id not in drive_ids:
                    c.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
                    c.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
                    add_log("SYNC", "GDRIVE", f"ลบเอกสารที่ไม่อยู่ใน Drive: {d_name}")

            c.execute("SELECT drive_file_id FROM documents WHERE drive_file_id IS NOT NULL")
            existing_ids = {row[0] for row in c.fetchall()}

            new_count = 0
            for f in drive_files:
                if f["id"] in existing_ids:
                    c.execute("UPDATE documents SET category = ? WHERE drive_file_id = ?", (f["category"], f["id"]))
                    c.execute("UPDATE chunks SET category = ? WHERE doc_id = ?", (f["category"], f["id"]))
                    continue

                SYSTEM_STATE["current_task"] = f"กำลังประมวลผล: [{f['category']}] {f['name']}"
                add_log("SYNC", "INDEX", f"กำลังทำดัชนี: [{f['category']}] {f['name']}")

                if f["mimeType"] == "application/vnd.google-apps.document":
                    req = service.files().export_media(fileId=f["id"], mimeType="text/plain")
                elif f["mimeType"] == "application/vnd.google-apps.spreadsheet":
                    req = service.files().export_media(fileId=f["id"], mimeType="text/csv")
                else:
                    req = service.files().get_media(fileId=f["id"], supportsAllDrives=True)

                fh = io.BytesIO()
                downloader = MediaIoBaseDownload(fh, req)
                done = False
                while not done:
                    _, done = downloader.next_chunk()

                ext_name = f["name"] + (".txt" if "google-apps" in f["mimeType"] else "")
                extracted = extract_text_bytes(ext_name, fh.getvalue())
                if extracted:
                    created_str = f.get("createdTime", "")[:16].replace("T", " ")
                    chunks = split_into_chunks(extracted)
                    c.execute(
                        "INSERT INTO documents (id, drive_file_id, name, category, type, active, confidential, created_at) VALUES (?, ?, ?, ?, ?, 1, 0, ?)",
                        (f["id"], f["id"], f["name"], f["category"], "gdrive_direct", created_str)
                    )
                    for chunk in chunks:
                        c.execute(
                            "INSERT INTO chunks (doc_id, doc_name, category, content) VALUES (?, ?, ?, ?)",
                            (f["id"], f["name"], f["category"], chunk)
                        )
                    conn.commit()
                    new_count += 1
                    add_log("SYNC", "INDEX", f"บันทึกสำเร็จ: {f['name']} ({len(chunks)} ท่อน)")

            conn.close()

        _last_sync_time = now
        SYSTEM_STATE["last_sync"] = datetime.now().strftime("%H:%M:%S")
        update_db_stats()
        add_log("SYNC", "GDRIVE", f"ซิงค์เสร็จสมบูรณ์ (เพิ่มใหม่ {new_count} ไฟล์ | รวม {SYSTEM_STATE['total_docs']} ไฟล์)")
    except Exception as e:
        add_log("ERROR", "GDRIVE", f"ซิงค์ไฟล์ผิดพลาด: {e}")
    finally:
        if SYSTEM_STATE["active_requests"] == 0:
            SYSTEM_STATE["status"] = "idle"
            SYSTEM_STATE["current_task"] = "พร้อมรับคำสั่ง"


def search_indexed_chunks(keywords: list[str], allow_confidential: bool = False, limit: int = 4) -> tuple[list[dict], int]:
    try:
        with db_lock:
            conn = get_db_connection()
            c = conn.cursor()

            conf_clause = "" if allow_confidential else "AND d.confidential = 0"
            c.execute(f"SELECT COUNT(*) FROM documents d WHERE d.active = 1 {conf_clause}")
            active_doc_count = c.fetchone()[0]

            if not keywords:
                conn.close()
                return [], active_doc_count

            top_kw = sorted(keywords, key=len, reverse=True)[:8]
            like_conditions = " OR ".join(["ch.content LIKE ? OR ch.doc_name LIKE ? OR ch.category LIKE ?" for _ in top_kw])
            params = []
            for kw in top_kw:
                pattern = f"%{kw}%"
                params.extend([pattern, pattern, pattern])

            query_sql = f"""
                SELECT ch.doc_name, ch.category, ch.content
                FROM chunks ch
                JOIN documents d ON ch.doc_id = d.id
                WHERE d.active = 1 {conf_clause} AND ({like_conditions})
                LIMIT 120
            """
            c.execute(query_sql, params)
            rows = c.fetchall()
            conn.close()

            scored = []
            for doc_name, category, content in rows:
                title_lower = f"{category} {doc_name}".lower()
                body_lower = content.lower()
                title_score = sum(title_lower.count(kw) * 4 for kw in keywords)
                body_score = sum(min(body_lower.count(kw), 3) for kw in keywords)
                if body_score > 0:
                    scored.append((title_score + body_score, doc_name, category, content))

            scored.sort(key=lambda x: x[0], reverse=True)
            results = [{"doc_name": r[1], "category": r[2], "content": r[3]} for r in scored[:limit * 2]]
            return results, active_doc_count
    except Exception as e:
        add_log("ERROR", "SQLITE", f"ค้นหาฐานข้อมูลผิดพลาด: {e}")
        return [], 0


def get_all_sources(force_refresh: bool = False) -> list:
    sync_drive_to_sqlite(force_refresh=force_refresh)
    try:
        with db_lock:
            conn = get_db_connection()
            c = conn.cursor()
            c.execute("SELECT id, drive_file_id, name, category, type, active, confidential, created_at FROM documents ORDER BY category, name")
            docs = []
            for row in c.fetchall():
                docs.append({
                    "id": row[0],
                    "drive_file_id": row[1],
                    "name": f"[{row[3]}] {row[2]}",
                    "type": row[4],
                    "active": bool(row[5]),
                    "confidential": bool(row[6]),
                    "created_at": row[7]
                })
            conn.close()
            return docs
    except Exception:
        return []


def save_sources(sources: list):
    try:
        with db_lock:
            conn = get_db_connection()
            c = conn.cursor()
            existing_db_ids = {row[0] for row in c.execute("SELECT id FROM documents").fetchall()}
            incoming_ids = {s["id"] for s in sources}

            for old_id in existing_db_ids - incoming_ids:
                c.execute("DELETE FROM chunks WHERE doc_id = ?", (old_id,))
                c.execute("DELETE FROM documents WHERE id = ?", (old_id,))

            for s in sources:
                if s["id"] in existing_db_ids:
                    c.execute(
                        "UPDATE documents SET active = ?, confidential = ? WHERE id = ?",
                        (1 if s.get("active", True) else 0, 1 if s.get("confidential", False) else 0, s["id"])
                    )
                elif s.get("content"):
                    doc_id = s.get("drive_file_id") or s["id"]
                    c.execute(
                        "INSERT OR REPLACE INTO documents (id, drive_file_id, name, category, type, active, confidential, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            doc_id,
                            s.get("drive_file_id"),
                            s["name"],
                            "อัปโหลด/โน้ต",
                            s.get("type", "text"),
                            1 if s.get("active", True) else 0,
                            1 if s.get("confidential", False) else 0,
                            s.get("created_at", "")
                        )
                    )
                    c.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
                    for chunk in split_into_chunks(s["content"]):
                        c.execute(
                            "INSERT INTO chunks (doc_id, doc_name, category, content) VALUES (?, ?, ?, ?)",
                            (doc_id, s["name"], "อัปโหลด/โน้ต", chunk)
                        )
            conn.commit()
            conn.close()
        update_db_stats()
    except Exception as e:
        add_log("ERROR", "SAVE", f"บันทึกข้อมูล SQLite ล้มเหลว: {e}")


def upload_file_to_drive(filename: str, content_bytes: bytes, mime_type: str = "application/octet-stream") -> str:
    service = get_drive_service()
    metadata = {"name": filename, "parents": [FOLDER_ID]}
    media = MediaIoBaseUpload(io.BytesIO(content_bytes), mimetype=mime_type, resumable=True)
    created = service.files().create(body=metadata, media_body=media, fields="id", supportsAllDrives=True).execute()
    return created.get("id")


def delete_file_from_drive(drive_file_id: str):
    try:
        service = get_drive_service()
        service.files().delete(fileId=drive_file_id, supportsAllDrives=True).execute()
    except Exception as e:
        add_log("ERROR", "GDRIVE", f"ลบไฟล์บน Drive ผิดพลาด: {e}")
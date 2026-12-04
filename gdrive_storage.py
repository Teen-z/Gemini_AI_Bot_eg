import io
import os
import json
import time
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

_cache = {
    "sources": None,
    "last_fetch": 0
}
CACHE_TTL = 600


def get_drive_service():
    """เชื่อมต่อ Google Drive ผ่านไฟล์หรือ Environment Variable (เหมาะสำหรับ Cloud Server)"""
    creds_json_str = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
    if creds_json_str:
        info = json.loads(creds_json_str)
        creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    elif os.path.exists("service_account.json"):
        creds = service_account.Credentials.from_service_account_file("service_account.json", scopes=SCOPES)
    else:
        raise RuntimeError("ไม่พบข้อมูลยืนยันตัวตน Google Drive (service_account.json หรือ GOOGLE_SERVICE_ACCOUNT_JSON)")

    return build('drive', 'v3', credentials=creds, cache_discovery=False)


def _ocr_pdf_with_gemini(filename: str, content_bytes: bytes) -> str:
    """ใช้ Gemini ช่วยอ่านข้อความจากไฟล์ PDF แบบสแกนภาพ (กรณี pypdf อ่านไม่ออก)"""
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key or len(content_bytes) > 10 * 1024 * 1024:  # จำกัดขนาดไม่เกิน 10MB เพื่อป้องกัน Timeout
        return ""
    try:
        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model="gemini-3.1-flash-lite-preview",
            contents=[
                types.Part.from_bytes(data=content_bytes, mime_type="application/pdf"),
                types.Part.from_text(text="ถอดข้อความและข้อมูลในตารางทั้งหมดจากเอกสาร PDF นี้เป็นข้อความล้วนภาษาเดิม โดยไม่ต้องสรุปหรือเพิ่มคำอธิบายใดๆ")
            ]
        )
        return (response.text or "").strip()
    except Exception as e:
        print(f"GEMINI PDF OCR ERROR ({filename}):", e)
        return ""


def extract_text_bytes(filename: str, content_bytes: bytes) -> str:
    """แปลงไฟล์เอกสารต่างๆ เป็นข้อความ"""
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
            # ถ้า pypdf อ่านข้อความไม่ได้เลย (เป็น PDF สแกนภาพ) ให้ส่งให้ Gemini ช่วยอ่านแทน
            if not text.strip():
                print(f"กำลังใช้ Gemini OCR อ่านไฟล์สแกน: {filename}...")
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
        print(f"EXTRACT ERROR ({filename}):", e)
    return text.strip()


def _find_file_in_folder(service, filename: str):
    query = f"name = '{filename}' and '{FOLDER_ID}' in parents and trashed = false"
    results = service.files().list(
        q=query,
        fields="files(id, name)",
        supportsAllDrives=True,
        includeItemsFromAllDrives=True
    ).execute()
    files = results.get('files', [])
    return files[0]['id'] if files else None


def _get_all_folder_ids(service, root_folder_id: str) -> list[str]:
    """ค้นหา ID ของโฟลเดอร์หลักและโฟลเดอร์ย่อยทั้งหมดแบบ Recursive"""
    folder_ids = [root_folder_id]
    queue = [root_folder_id]
    while queue:
        current_id = queue.pop(0)
        q = f"'{current_id}' in parents and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        res = service.files().list(
            q=q,
            fields="files(id)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True
        ).execute()
        for folder in res.get("files", []):
            folder_ids.append(folder["id"])
            queue.append(folder["id"])
    return folder_ids


def get_all_sources(force_refresh: bool = False) -> list:
    """ดึงข้อมูลทั้งหมดจาก sources.json บน Drive และไฟล์เอกสารทั้งในโฟลเดอร์หลักและโฟลเดอร์ย่อย"""
    if not FOLDER_ID:
        return []

    now = time.time()
    if not force_refresh and _cache["sources"] is not None and (now - _cache["last_fetch"] < CACHE_TTL):
        return _cache["sources"]

    try:
        service = get_drive_service()
        sources = []

        # 1. อ่านไฟล์ sources.json (โน้ตและไฟล์ที่เพิ่มผ่านระบบ Admin)
        sources_file_id = _find_file_in_folder(service, "sources.json")
        if sources_file_id:
            request = service.files().get_media(fileId=sources_file_id, supportsAllDrives=True)
            fh = io.BytesIO()
            downloader = MediaIoBaseDownload(fh, request)
            done = False
            while not done:
                _, done = downloader.next_chunk()
            raw_json = fh.getvalue().decode("utf-8").strip()
            if raw_json:
                sources = json.loads(raw_json)

        # 2. อ่านไฟล์เอกสารอื่นๆ ทั้งในโฟลเดอร์หลักและโฟลเดอร์ย่อยทั้งหมด
        tracked_drive_ids = {s.get("drive_file_id") for s in sources if s.get("drive_file_id")}
        all_folders = _get_all_folder_ids(service, FOLDER_ID)
        parents_query = " or ".join([f"'{fid}' in parents" for fid in all_folders])
        query = (
            f"({parents_query}) and mimeType != 'application/vnd.google-apps.folder' "
            f"and trashed = false and name != 'sources.json' and name != 'chat_logs.jsonl'"
        )

        results = service.files().list(
            q=query,
            pageSize=200,
            fields="files(id, name, mimeType, createdTime)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True
        ).execute()

        for f in results.get("files", []):
            if f["id"] in tracked_drive_ids:
                continue

            print(f"กำลังดึงข้อมูลไฟล์ใหม่: {f['name']}...")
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
                sources.append({
                    "id": f["id"],
                    "drive_file_id": f["id"],
                    "name": f["name"],
                    "type": "gdrive_direct",
                    "content": extracted,
                    "active": True,
                    "confidential": False,
                    "created_at": f.get("createdTime", "")[:16].replace("T", " ")
                })
                # บันทึกลง sources.json ทันทีที่อ่านจบแต่ละไฟล์
                if sources_file_id:
                    save_sources(sources)

        _cache["sources"] = sources
        _cache["last_fetch"] = now
        return sources

    except Exception as e:
        print("GDRIVE READ ERROR:", e)
        return _cache["sources"] or []


def save_sources(sources: list):
    """บันทึกข้อมูลกลับไปยัง sources.json บน Google Drive (ต้องมีไฟล์ sources.json อยู่ในโฟลเดอร์ก่อน)"""
    if not FOLDER_ID:
        return
    try:
        service = get_drive_service()
        file_id = _find_file_in_folder(service, "sources.json")
        json_bytes = json.dumps(sources, ensure_ascii=False, indent=2).encode("utf-8")
        media = MediaIoBaseUpload(io.BytesIO(json_bytes), mimetype="application/json", resumable=True)

        if file_id:
            service.files().update(fileId=file_id, media_body=media, supportsAllDrives=True).execute()
        else:
            metadata = {"name": "sources.json", "parents": [FOLDER_ID]}
            service.files().create(body=metadata, media_body=media, supportsAllDrives=True).execute()

        _cache["sources"] = sources
        _cache["last_fetch"] = time.time()
    except Exception as e:
        print("GDRIVE SAVE ERROR:", e)


def upload_file_to_drive(filename: str, content_bytes: bytes, mime_type: str = "application/octet-stream") -> str:
    """อัปโหลดไฟล์จริงขึ้นไปเก็บใน Google Drive"""
    service = get_drive_service()
    metadata = {"name": filename, "parents": [FOLDER_ID]}
    media = MediaIoBaseUpload(io.BytesIO(content_bytes), mimetype=mime_type, resumable=True)
    created = service.files().create(body=metadata, media_body=media, fields="id", supportsAllDrives=True).execute()
    return created.get("id")


def delete_file_from_drive(drive_file_id: str):
    """ลบไฟล์ออกจาก Google Drive"""
    try:
        service = get_drive_service()
        service.files().delete(fileId=drive_file_id, supportsAllDrives=True).execute()
    except Exception as e:
        print("GDRIVE DELETE ERROR:", e)
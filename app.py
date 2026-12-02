from contextlib import asynccontextmanager
from datetime import datetime
import hmac
import os
import re
from typing import Optional
import uuid

import cv2
from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
import uvicorn

import database
from face_engine import FaceEngine

load_dotenv()

CAPTURES_DIR = "captures"
face_engine = None


def _get_app_prefix() -> str:
    raw = os.getenv("APP_PREFIX", "").strip().strip("/")
    return f"/{raw}" if raw else ""


def _env_bool(name: str, default: bool = True) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _verify_admin_pin(x_admin_pin: Optional[str]) -> None:
    admin_pin = os.getenv("ADMIN_PIN", "").strip()
    if admin_pin and not hmac.compare_digest(x_admin_pin or "", admin_pin):
        raise HTTPException(status_code=403, detail="PIN admin salah atau tidak diisi.")


def _save_capture_image(image_data: Optional[str], employee_id: str) -> Optional[str]:
    """Simpan snapshot absensi terkompresi ke folder captures/YYYY-MM-DD/."""
    if not image_data:
        return None

    img_bgr = face_engine.decode_image(image_data)
    h, w = img_bgr.shape[:2]
    if w > 640:
        new_h = max(1, int(h * (640 / w)))
        img_bgr = cv2.resize(img_bgr, (640, new_h), interpolation=cv2.INTER_AREA)

    now = datetime.now()
    date_dir = now.strftime("%Y-%m-%d")
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", employee_id.strip()) or "user"
    filename = f"{safe_id}_{now.strftime('%H%M%S')}_{uuid.uuid4().hex[:6]}.jpg"

    rel_dir = os.path.join(CAPTURES_DIR, date_dir)
    os.makedirs(rel_dir, exist_ok=True)
    disk_path = os.path.join(rel_dir, filename)
    cv2.imwrite(disk_path, img_bgr, [cv2.IMWRITE_JPEG_QUALITY, 75])

    return f"{CAPTURES_DIR}/{date_dir}/{filename}"


@asynccontextmanager
async def lifespan(app: FastAPI):
    global face_engine
    database.init_db()
    face_engine = FaceEngine()
    print(">>> Face Recognition Attendance System Ready <<<")
    yield


APP_PREFIX = _get_app_prefix()
app = FastAPI(title="Face Attendance Prototype", lifespan=lifespan)

os.makedirs("static", exist_ok=True)
os.makedirs("templates", exist_ok=True)
os.makedirs(CAPTURES_DIR, exist_ok=True)

app.mount(f"{APP_PREFIX}/static", StaticFiles(directory="static"), name="static")
app.mount(f"{APP_PREFIX}/captures", StaticFiles(directory=CAPTURES_DIR), name="captures")
templates = Jinja2Templates(directory="templates")

router = APIRouter(prefix=APP_PREFIX)


class RegisterRequest(BaseModel):
    employee_id: str = Field(..., description="ID / NIK Karyawan")
    name: str = Field(..., description="Nama Lengkap Karyawan")
    image: str = Field(..., description="Base64 encoded snapshot wajah")


class RecognizeRequest(BaseModel):
    image: str = Field(..., description="Base64 encoded snapshot wajah")
    attendance_type: str = Field(default="CHECK_IN", description="CHECK_IN atau CHECK_OUT")


class AttendanceConfirmRequest(BaseModel):
    employee_id: str
    name: str
    attendance_type: str
    similarity: float
    image: Optional[str] = Field(default=None, description="Base64 snapshot untuk bukti absen")


if APP_PREFIX:
    @app.get(APP_PREFIX, include_in_schema=False)
    async def redirect_prefix_slash():
        return RedirectResponse(url=f"{APP_PREFIX}/")


@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    js_path = os.path.join("static", "app.js")
    js_version = int(os.path.getmtime(js_path)) if os.path.exists(js_path) else 1
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"js_version": js_version},
    )


@router.get("/api/config")
async def get_config():
    admin_pin = os.getenv("ADMIN_PIN", "").strip()
    pin_required = bool(admin_pin)
    return {
        "allow_registration": _env_bool("ALLOW_REGISTRATION", True),
        "allow_delete": _env_bool("ALLOW_DELETE", True),
        "pin_required_for_delete": pin_required,
        "pin_required_for_logs": pin_required,
    }


@router.post("/api/register")
async def register_user(payload: RegisterRequest):
    if not _env_bool("ALLOW_REGISTRATION", True):
        raise HTTPException(
            status_code=403,
            detail="Registrasi wajah saat ini dinonaktifkan oleh admin.",
        )

    employee_id = payload.employee_id.strip()
    name = payload.name.strip()
    if not employee_id or not name:
        raise HTTPException(status_code=400, detail="ID Karyawan dan Nama tidak boleh kosong.")

    if database.user_exists(employee_id):
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "message": "ID sudah terdaftar. Jika foto salah, minta admin menghapus data terlebih dahulu.",
            },
        )

    try:
        img_bgr = face_engine.decode_image(payload.image)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Gagal memproses gambar: {str(e)}")

    res = face_engine.process_and_extract(img_bgr)
    if not res["success"]:
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "message": res["message"],
                "fallback_used": res["fallback_used"],
            },
        )

    database.save_user(employee_id, name, res["feature"])

    return {
        "success": True,
        "message": f"Wajah {name} ({employee_id}) berhasil didaftarkan!",
        "face_box": res["face_box"],
        "fallback_used": res["fallback_used"],
    }


@router.post("/api/recognize")
async def recognize_face(payload: RecognizeRequest):
    try:
        img_bgr = face_engine.decode_image(payload.image)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Gagal memproses gambar: {str(e)}")

    registered_users = database.get_all_users()
    rec_res = face_engine.recognize_all_candidates(img_bgr, registered_users)

    if not rec_res["detected"] or len(rec_res["candidates"]) == 0:
        return {
            "detected": False,
            "recognized": False,
            "candidates": [],
            "faces_count": 0,
            "message": rec_res["message"],
            "fallback_used": False,
        }

    att_type = payload.attendance_type.upper()
    candidates = rec_res["candidates"]
    for c in candidates:
        if c["recognized"] and c["employee_id"]:
            existing_time = database.get_today_attendance_time(c["employee_id"], att_type)
            c["already_attended_today"] = existing_time is not None
            c["today_attended_time"] = existing_time
        else:
            c["already_attended_today"] = False
            c["today_attended_time"] = None

    recognized_candidates = [c for c in candidates if c["recognized"]]
    default_candidate = recognized_candidates[0] if recognized_candidates else candidates[0]

    return {
        "detected": True,
        "faces_count": len(candidates),
        "candidates": candidates,
        "fallback_used": rec_res["fallback_used"],
        "attendance_type": att_type,
        "recognized": default_candidate["recognized"],
        "employee_id": default_candidate["employee_id"],
        "name": default_candidate["name"],
        "similarity": default_candidate["similarity"],
        "confidence_pct": default_candidate["confidence_pct"],
        "already_attended_today": default_candidate["already_attended_today"],
        "today_attended_time": default_candidate["today_attended_time"],
        "crop_image": default_candidate["crop_image"],
        "message": f"Terdeteksi {len(candidates)} wajah di kamera.",
    }


@router.post("/api/confirm_attendance")
async def confirm_attendance(payload: AttendanceConfirmRequest):
    att_type = payload.attendance_type.upper()
    existing_time = database.get_today_attendance_time(payload.employee_id, att_type)
    if existing_time is not None:
        raise HTTPException(
            status_code=400,
            detail=f"{payload.name} sudah melakukan {att_type} hari ini pada pukul {existing_time}.",
        )

    try:
        capture_path = _save_capture_image(payload.image, payload.employee_id)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Gagal menyimpan foto capture: {str(e)}")

    record = database.save_attendance(
        employee_id=payload.employee_id,
        name=payload.name,
        attendance_type=att_type,
        similarity=payload.similarity,
        capture_path=capture_path,
    )
    return {
        "success": True,
        "message": f"Absensi {att_type} berhasil dicatat untuk {payload.name}.",
        "record": record,
    }


@router.get("/api/attendance_logs")
async def get_logs(x_admin_pin: Optional[str] = Header(default=None)):
    _verify_admin_pin(x_admin_pin)
    logs = database.get_attendance_logs(limit=50)
    return {"logs": logs}


@router.get("/api/users")
async def get_users():
    users = database.get_users_list()
    return {"users": users, "count": len(users)}


@router.delete("/api/users/{employee_id}")
async def delete_user(employee_id: str, x_admin_pin: Optional[str] = Header(default=None)):
    if not _env_bool("ALLOW_DELETE", True):
        raise HTTPException(
            status_code=403,
            detail="Fitur hapus karyawan saat ini dinonaktifkan oleh admin.",
        )

    _verify_admin_pin(x_admin_pin)

    database.delete_user(employee_id)
    return {"success": True, "message": f"User {employee_id} berhasil dihapus."}


app.include_router(router)

if __name__ == "__main__":
    uvicorn.run("app:app", host="0.0.0.0", port=8000, reload=True)

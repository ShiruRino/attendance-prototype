from contextlib import contextmanager
from datetime import datetime
import os
import re
from typing import List, Optional

from dotenv import load_dotenv
import numpy as np
import pymysql
from pymysql.cursors import DictCursor

load_dotenv()


def _get_db_config() -> dict:
    db_name = os.getenv("DB_NAME", "attendance_db").strip()
    if not re.fullmatch(r"[A-Za-z0-9_]+", db_name):
        raise ValueError(f"Nama database tidak valid: {db_name}")

    return {
        "host": os.getenv("DB_HOST", "127.0.0.1"),
        "port": int(os.getenv("DB_PORT", "3306")),
        "user": os.getenv("DB_USER", "root"),
        "password": os.getenv("DB_PASSWORD", ""),
        "database": db_name,
    }


def get_connection(use_db: bool = True):
    cfg = _get_db_config()
    params = {
        "host": cfg["host"],
        "port": cfg["port"],
        "user": cfg["user"],
        "password": cfg["password"],
        "charset": "utf8mb4",
        "cursorclass": DictCursor,
    }
    if use_db:
        params["database"] = cfg["database"]
    return pymysql.connect(**params)


@contextmanager
def _db_cursor(use_db: bool = True):
    conn = get_connection(use_db=use_db)
    try:
        with conn.cursor() as cursor:
            yield conn, cursor
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _format_timestamps(row: dict, *keys: str) -> dict:
    for key in keys:
        val = row.get(key)
        if isinstance(val, datetime):
            row[key] = val.strftime("%Y-%m-%d %H:%M:%S")
    return row


def init_db():
    cfg = _get_db_config()
    with _db_cursor(use_db=False) as (_, cursor):
        cursor.execute(
            f"CREATE DATABASE IF NOT EXISTS `{cfg['database']}` "
            "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
        )

    with _db_cursor() as (_, cursor):
        # Tabel data user & face embedding (128 float32 vector)
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INT AUTO_INCREMENT PRIMARY KEY,
            employee_id VARCHAR(64) NOT NULL UNIQUE,
            name VARCHAR(255) NOT NULL,
            feature BLOB NOT NULL,
            created_at DATETIME NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)

        # Tabel log riwayat absensi
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS attendance_logs (
            id INT AUTO_INCREMENT PRIMARY KEY,
            employee_id VARCHAR(64) NOT NULL,
            name VARCHAR(255) NOT NULL,
            attendance_type VARCHAR(32) NOT NULL,
            similarity FLOAT NOT NULL,
            capture_path VARCHAR(255) NULL,
            timestamp DATETIME NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)

        # Pastikan kolom capture_path ada jika tabel dibuat sebelum update ini
        cursor.execute("SHOW COLUMNS FROM attendance_logs LIKE 'capture_path'")
        if not cursor.fetchone():
            cursor.execute(
                "ALTER TABLE attendance_logs ADD COLUMN capture_path VARCHAR(255) NULL AFTER similarity"
            )


def user_exists(employee_id: str) -> bool:
    """Cek apakah employee_id sudah terdaftar."""
    with _db_cursor() as (_, cursor):
        cursor.execute(
            "SELECT 1 FROM users WHERE employee_id = %s LIMIT 1",
            (employee_id.strip(),),
        )
        return cursor.fetchone() is not None


def save_user(employee_id: str, name: str, feature: np.ndarray) -> bool:
    """Simpan atau update user beserta embedding wajahnya."""
    feature_blob = feature.astype(np.float32).tobytes()
    now = datetime.now().replace(microsecond=0)

    with _db_cursor() as (_, cursor):
        cursor.execute("""
        INSERT INTO users (employee_id, name, feature, created_at)
        VALUES (%s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            name = VALUES(name),
            feature = VALUES(feature),
            created_at = VALUES(created_at)
        """, (employee_id.strip(), name.strip(), feature_blob, now))
    return True


def get_all_users() -> List[dict]:
    """Ambil semua user dan ubah BLOB kembali ke np.ndarray."""
    with _db_cursor() as (_, cursor):
        cursor.execute("SELECT employee_id, name, feature, created_at FROM users")
        rows = cursor.fetchall()

    users = []
    for r in rows:
        _format_timestamps(r, "created_at")
        feat = np.frombuffer(r["feature"], dtype=np.float32).reshape(1, 128)
        users.append({
            "employee_id": r["employee_id"],
            "name": r["name"],
            "feature": feat,
            "created_at": r["created_at"],
        })
    return users


def get_users_list() -> List[dict]:
    """Ambil daftar user tanpa blob feature untuk display table."""
    with _db_cursor() as (_, cursor):
        cursor.execute("SELECT id, employee_id, name, created_at FROM users ORDER BY id DESC")
        rows = cursor.fetchall()
    return [_format_timestamps(r, "created_at") for r in rows]


def delete_user(employee_id: str) -> bool:
    with _db_cursor() as (_, cursor):
        cursor.execute("DELETE FROM users WHERE employee_id = %s", (employee_id.strip(),))
    return True


def save_attendance(
    employee_id: str,
    name: str,
    attendance_type: str,
    similarity: float,
    capture_path: Optional[str] = None,
) -> dict:
    now = datetime.now().replace(microsecond=0)
    with _db_cursor() as (_, cursor):
        cursor.execute("""
        INSERT INTO attendance_logs (employee_id, name, attendance_type, similarity, capture_path, timestamp)
        VALUES (%s, %s, %s, %s, %s, %s)
        """, (employee_id, name, attendance_type, round(similarity, 4), capture_path, now))
        log_id = cursor.lastrowid
        cursor.execute("SELECT * FROM attendance_logs WHERE id = %s", (log_id,))
        row = cursor.fetchone()
    return _format_timestamps(row, "timestamp")


def get_attendance_logs(limit: int = 50) -> List[dict]:
    with _db_cursor() as (_, cursor):
        cursor.execute("""
        SELECT id, employee_id, name, attendance_type, similarity, capture_path, timestamp
        FROM attendance_logs
        ORDER BY id DESC LIMIT %s
        """, (int(limit),))
        rows = cursor.fetchall()
    return [_format_timestamps(r, "timestamp") for r in rows]


def get_today_attendance_time(employee_id: str, attendance_type: str) -> Optional[str]:
    """Kembalikan jam (HH:MM:SS) jika user sudah absen dengan tipe tersebut hari ini."""
    today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    with _db_cursor() as (_, cursor):
        cursor.execute(
            """
            SELECT timestamp FROM attendance_logs
            WHERE employee_id = %s AND attendance_type = %s AND timestamp >= %s
            ORDER BY id DESC LIMIT 1
            """,
            (employee_id.strip(), attendance_type.upper(), today_start),
        )
        row = cursor.fetchone()
    if not row:
        return None
    _format_timestamps(row, "timestamp")
    return str(row["timestamp"]).split(" ")[-1]

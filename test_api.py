import base64
from datetime import datetime
import os
import shutil
from unittest.mock import MagicMock, patch

from starlette.testclient import TestClient

from app import app
import database


def _run_api_test_with_live_or_mock_db():
    # Siapkan env test sementara
    os.environ["ALLOW_REGISTRATION"] = "true"
    os.environ["ALLOW_DELETE"] = "true"
    os.environ["ADMIN_PIN"] = "999999"

    with open("test_face.jpg", "rb") as f:
        b64_img = "data:image/jpeg;base64," + base64.b64encode(f.read()).decode("utf-8")

    # Jika MySQL lokal tidak aktif, gunakan store in-memory lewat mock pymysql
    users_store = {}
    logs_store = []

    def fake_init_db():
        pass

    def fake_user_exists(emp_id):
        return emp_id.strip() in users_store

    def fake_save_user(emp_id, name, feature):
        users_store[emp_id.strip()] = {
            "id": len(users_store) + 1,
            "employee_id": emp_id.strip(),
            "name": name.strip(),
            "feature": feature,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        return True

    def fake_get_all_users():
        return list(users_store.values())

    def fake_get_users_list():
        return [
            {k: v for k, v in u.items() if k != "feature"}
            for u in reversed(list(users_store.values()))
        ]

    def fake_delete_user(emp_id):
        users_store.pop(emp_id.strip(), None)
        return True

    def fake_save_attendance(employee_id, name, attendance_type, similarity, capture_path=None):
        rec = {
            "id": len(logs_store) + 1,
            "employee_id": employee_id,
            "name": name,
            "attendance_type": attendance_type,
            "similarity": round(similarity, 4),
            "capture_path": capture_path,
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        logs_store.insert(0, rec)
        return rec

    def fake_get_logs(limit=50):
        return logs_store[:limit]

    def fake_today_attendance_time(employee_id, attendance_type):
        for r in logs_store:
            if r["employee_id"] == employee_id and r["attendance_type"] == attendance_type.upper():
                return r["timestamp"].split(" ")[-1]
        return None

    with (
        patch("database.init_db", side_effect=fake_init_db),
        patch("database.user_exists", side_effect=fake_user_exists),
        patch("database.save_user", side_effect=fake_save_user),
        patch("database.get_all_users", side_effect=fake_get_all_users),
        patch("database.get_users_list", side_effect=fake_get_users_list),
        patch("database.delete_user", side_effect=fake_delete_user),
        patch("database.save_attendance", side_effect=fake_save_attendance),
        patch("database.get_attendance_logs", side_effect=fake_get_logs),
        patch("database.get_today_attendance_time", side_effect=fake_today_attendance_time),
    ):
        with TestClient(app) as client:
            # 1. Index & relative paths
            res = client.get("/")
            assert res.status_code == 200
            assert "Face Attendance GARISDev" in res.text
            assert "SFace + YuNet" not in res.text
            assert 'id="modal-delete-pin"' in res.text
            assert 'id="delete-pin-input"' in res.text
            assert 'id="logs-lock-box"' in res.text
            assert 'src="static/app.js?v=' in res.text
            print("GET / -> 200 OK (relative paths verified)")

            # 2. Config endpoint
            res = client.get("/api/config")
            assert res.status_code == 200
            cfg = res.json()
            assert cfg == {
                "allow_registration": True,
                "allow_delete": True,
                "pin_required_for_delete": True,
                "pin_required_for_logs": True,
            }
            print("GET /api/config -> 200 OK")

            # 3. Register
            reg_payload = {
                "employee_id": "EMP-8888",
                "name": "Budi Santoso",
                "image": b64_img,
            }
            res = client.post("/api/register", json=reg_payload)
            assert res.status_code == 200
            assert res.json()["success"] is True
            print("POST /api/register -> 200 OK")

            # 4. Duplicate ID must be rejected
            res = client.post("/api/register", json=reg_payload)
            assert res.status_code == 400
            print("POST /api/register (duplicate ID) -> 400 Rejected OK")

            # 5. Recognize
            res = client.post(
                "/api/recognize",
                json={"image": b64_img, "attendance_type": "CHECK_IN"},
            )
            assert res.status_code == 200
            data = res.json()
            assert data["detected"] is True
            assert data["recognized"] is True
            assert data["employee_id"] == "EMP-8888"

            # 6. Confirm Attendance + Capture Photo
            res = client.post(
                "/api/confirm_attendance",
                json={
                    "employee_id": data["employee_id"],
                    "name": data["name"],
                    "attendance_type": data["attendance_type"],
                    "similarity": data["similarity"],
                    "image": b64_img,
                },
            )
            assert res.status_code == 200
            conf_data = res.json()
            cap_path = conf_data["record"]["capture_path"]
            assert cap_path and cap_path.startswith("captures/")
            assert os.path.exists(cap_path)
            cap_res = client.get(f"/{cap_path}")
            assert cap_res.status_code == 200
            print("POST /api/confirm_attendance + capture file -> 200 OK:", cap_path)

            # Cleanup test capture
            os.remove(cap_path)
            date_dir = os.path.dirname(cap_path)
            if os.path.isdir(date_dir) and not os.listdir(date_dir):
                os.rmdir(date_dir)

            # 6.5. Duplicate CHECK_IN on same day must be flagged & rejected
            rec_dup = client.post(
                "/api/recognize",
                json={"image": b64_img, "attendance_type": "CHECK_IN"},
            ).json()
            assert rec_dup["already_attended_today"] is True
            assert rec_dup["today_attended_time"] is not None

            dup_confirm = client.post(
                "/api/confirm_attendance",
                json={
                    "employee_id": data["employee_id"],
                    "name": data["name"],
                    "attendance_type": "CHECK_IN",
                    "similarity": data["similarity"],
                    "image": b64_img,
                },
            )
            assert dup_confirm.status_code == 400
            print("Duplicate CHECK_IN today -> flagged & 400 Rejected OK")

            # CHECK_OUT on same day should still be allowed
            rec_out = client.post(
                "/api/recognize",
                json={"image": b64_img, "attendance_type": "CHECK_OUT"},
            ).json()
            assert rec_out["already_attended_today"] is False

            # 6.6. Attendance logs must require valid Admin PIN
            res_no_pin = client.get("/api/attendance_logs")
            assert res_no_pin.status_code == 403
            res_bad_pin = client.get("/api/attendance_logs", headers={"X-Admin-Pin": "wrong"})
            assert res_bad_pin.status_code == 403
            res_ok_logs = client.get("/api/attendance_logs", headers={"X-Admin-Pin": "999999"})
            assert res_ok_logs.status_code == 200
            assert len(res_ok_logs.json()["logs"]) == 1
            print("GET /api/attendance_logs (PIN protected) -> 403 without PIN, 200 with valid PIN OK")

            # 7. Delete requires valid PIN
            res = client.delete("/api/users/EMP-8888", headers={"X-Admin-Pin": "wrong"})
            assert res.status_code == 403
            print("DELETE /api/users (wrong PIN) -> 403 Rejected OK")

            res = client.delete("/api/users/EMP-8888", headers={"X-Admin-Pin": "999999"})
            assert res.status_code == 200
            print("DELETE /api/users (valid PIN) -> 200 OK")

            # 8. Disabled registration & delete flags
            os.environ["ALLOW_REGISTRATION"] = "false"
            os.environ["ALLOW_DELETE"] = "false"
            res = client.post("/api/register", json=reg_payload)
            assert res.status_code == 403
            res = client.delete("/api/users/EMP-8888", headers={"X-Admin-Pin": "999999"})
            assert res.status_code == 403
            print("Disabled flags (ALLOW_REGISTRATION=false, ALLOW_DELETE=false) -> 403 OK")

            print("\nALL API ENDPOINTS & SECURITY RULES VERIFIED!")


if __name__ == "__main__":
    _run_api_test_with_live_or_mock_db()

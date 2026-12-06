"""Offline regressions; temporary DB/.env only, no running server or hardware.

Run: python -m unittest -v test_regressions
"""
import base64
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, time
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
from flask import Flask

import auth
import database as db
import face_engine
import stream
import developer_client


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="face-review-")
        root = Path(self.tmp.name)
        self.paths = patch.multiple(db, DATA_DIR=root, DB_PATH=root / "test.db",
                                    FACE_DIR=root / "faces")
        self.paths.start()
        db.init_db()
        db.add_class("12A1")
        self.sid = db.create_student("Test", "2010-01-01", "12A1")

    def tearDown(self):
        self.paths.stop()
        self.tmp.cleanup()

    def test_class_size_with_two_sessions(self):
        today = datetime.now().replace(hour=8, minute=0)
        db.add_log(self.sid, "Test", "12A1", .1, when=today)
        db.add_log(self.sid, "Test", "12A1", .1, when=today.replace(hour=14))
        cls = db.list_classes()[0]
        self.assertEqual((cls["total"], cls["present"]), (1, 1))

    def test_schedule_rejects_invalid_and_overlapping_times(self):
        original = db.get_schedule("12A1")
        for value in ("25:00", "07:99", "aa:bb", "7:00", "-1:00", "", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                db.set_schedule("12A1", {"sang_start": value})
            self.assertEqual(db.get_schedule("12A1"), original)
        with self.assertRaises(ValueError):
            db.set_schedule("12A1", {"sang_end": "13:00"})
        with self.assertRaises(ValueError):
            db.set_schedule("12A1", {"sessions": 1.5})
        self.assertEqual(db._parse_time("25:70", time(5)), time(5))

    def test_absence_rejects_invalid_calendar_date(self):
        for value in ("2026-02-30", "abcdefghij", "2026-1-001"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                db.set_absence(self.sid, value, "Test")

    def test_connection_closes_on_success_and_rolls_back_on_error(self):
        with db._conn() as conn:
            conn.execute("SELECT 1")
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
        with self.assertRaises(ValueError):
            with db._conn() as conn:
                conn.execute("UPDATE students SET full_name='incorrect' WHERE id=?", (self.sid,))
                raise ValueError("abort")
        self.assertEqual(db.get_student(self.sid)["full_name"], "Test")

    def test_indexes_survive_legacy_migration(self):
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("ALTER TABLE students ADD COLUMN parent_phone TEXT")
            conn.execute("DROP TABLE attendance")
            conn.execute("CREATE TABLE attendance (student_id INTEGER, day TEXT, "
                         "first_seen TEXT, last_seen TEXT, hits INTEGER, "
                         "PRIMARY KEY(student_id,day))")
        db.init_db()
        with closing(sqlite3.connect(db.DB_PATH)) as conn:
            indexes = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertTrue({"idx_students_class", "idx_attendance_day"} <= indexes)
        self.assertIsNotNone(db.get_student(self.sid))

    def test_deleted_or_role_changed_session_is_revoked(self):
        app = Flask(__name__)
        app.secret_key = "test"
        uid = db.ensure_user("review-admin", "hash", "Test", "admin")
        user = db.get_user("review-admin")
        with app.test_request_context():
            auth.login_user(user)
        client = app.test_client()
        @app.get("/api/admin")
        @auth.require_admin
        def protected():
            return {"ok": True}
        with client.session_transaction() as session:
            session.update(role="admin", user_id=uid, username=user["username"])
        self.assertEqual(client.get("/api/admin").status_code, 200)
        with db._conn() as conn:
            conn.execute("UPDATE users SET role='teacher' WHERE id=?", (uid,))
        self.assertEqual(client.get("/api/admin").status_code, 401)
        with client.session_transaction() as session:
            session.update(role="teacher", user_id=uid, username=user["username"])
        db.delete_user(uid)
        self.assertEqual(client.get("/api/admin").status_code, 401)


class CameraTests(unittest.TestCase):
    def test_blocked_reader_cannot_publish_after_same_url_restart(self):
        entered, release, finished = (threading.Event() for _ in range(3))
        frames = []
        camera = stream.PhoneCamera(on_frame=frames.append)
        jpeg = cv2.imencode(".jpg", np.zeros((32, 32, 3), np.uint8))[1].tobytes()
        calls = []
        def blocked(url):
            calls.append(url)
            if len(calls) == 1:
                entered.set()
                release.wait(5)
                camera._mark(error="stale", connected=True)
                camera._push_jpeg(jpeg)
                finished.set()
            else:
                camera._reader_stop().wait(5)
        with patch.object(camera, "_run_http", side_effect=blocked):
            camera.set_url("http://test/video")
            self.assertTrue(entered.wait(2))
            old_thread, old_stop = camera._thread, camera._stop
            try:
                camera.set_url("http://test/video", restart=True)
                self.assertTrue(old_stop.is_set())
                release.set()
                self.assertTrue(finished.wait(2))
                old_thread.join(2)
                self.assertFalse(old_thread.is_alive())
                self.assertEqual(frames, [])
                self.assertEqual(camera.status()["error"], "")
                self.assertFalse(camera.status()["connected"])
            finally:
                release.set()
                camera.stop()
                camera._thread.join(2)


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="face-server-review-")
        root = Path(cls.tmp.name)
        cls.paths = patch.multiple(db, DATA_DIR=root, DB_PATH=root / "test.db",
                                   FACE_DIR=root / "faces")
        cls.paths.start()
        # Suppress .env loading/writes and expensive recognition initialization.
        cls.engine = unittest.mock.MagicMock()
        cls.engine.matcher.metric = "cosine"
        cls.engine.trained = False
        cls.engine.info.return_value = {"timing_ms": {}}
        cls.engine.configure.return_value = []
        cls.engine.threshold = .42
        with patch("dotenv.load_dotenv"), patch.dict(os.environ, {
            "SECRET_KEY": "test-only-secret", "ADMIN_PASSWORD": "TestAdmin1",
            "DEV_PASSWORD": "TestDeveloper1", "DEV_USERNAME": "review-dev",
            "TRACK_SMOOTH": "0.6", "TRACK_BACKEND": "none",
        }), patch.object(face_engine, "FaceEngine", return_value=cls.engine):
            import server
            cls.server = server
        cls.server.ENV_PATH = root / ".env"

    @classmethod
    def tearDownClass(cls):
        cls.server.camera.stop()
        cls.paths.stop()
        cls.tmp.cleanup()

    def setUp(self):
        self.client = self.server.cam_app.test_client()
        self.settings = dict(self.server.SETTINGS)
        with self.client.session_transaction() as session:
            user = db.get_user("review-dev")
            session.update(role="developer", user_id=user["id"], username=user["username"])

    def tearDown(self):
        self.server.SETTINGS.update(self.settings)

    def test_startup_applies_tracking_settings(self):
        self.assertTrue(any(call.kwargs.get("track_smooth") == .6 and
                            call.kwargs.get("track_backend") == "none"
                            for call in self.engine.configure.call_args_list))

    def test_invalid_config_is_side_effect_free(self):
        for invalid in ({"process_fps": 0}, {"track_confirm": 1.5},
                        {"track_smooth": "NaN"}, {"detect_score": "Infinity"},
                        {"jpeg_quality": 101}, {"track_enabled": "maybe"},
                        {"track_backend": "bogus"}, {"stream_url": 123}):
            payload = {"stream_url": "http://new/video", **invalid}
            with self.subTest(payload=payload), patch.object(self.server.camera, "set_url") as camera, \
                    patch.object(self.server, "save_env") as save:
                self.assertEqual(self.client.post("/api/config", json=payload).status_code, 400)
                self.assertEqual(self.server.SETTINGS, self.settings)
                camera.assert_not_called()
                save.assert_not_called()
        self.assertEqual(self.client.post("/api/config", json=[1]).status_code, 400)

    def test_tracking_disabled_resets_tracker_and_persists_integer(self):
        self.server.SETTINGS["track_enabled"] = True
        with patch.object(self.server, "save_env") as save:
            response = self.client.post("/api/config", json={"track_enabled": "false", "track_confirm": 3})
        self.assertEqual(response.status_code, 200)
        self.assertIs(type(response.json["track_confirm"]), int)
        self.engine.reset_tracker.assert_called()
        self.assertFalse(save.call_args.kwargs["TRACK_ENABLED"])

    def test_persistence_failure_does_not_change_runtime(self):
        with patch.object(self.server, "save_env", side_effect=PermissionError("read only")), \
                patch.object(self.server.camera, "set_url") as camera, \
                patch.object(self.server.cam_app.logger, "exception"):
            response = self.client.post("/api/config", json={"stream_url": "http://new/video"})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.server.SETTINGS, self.settings)
        camera.assert_not_called()

    def test_health_is_public_and_reports_untrained(self):
        client = self.server.cam_app.test_client()
        response = client.get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["engine"], "not_trained")

    def test_teacher_class_api_does_not_leak_other_classes(self):
        db.add_class("VISIBLE")
        db.add_class("PRIVATE")
        uid = db.create_teacher("review-teacher", "hash", "Test", ["VISIBLE"])
        client = self.server.portal.test_client()
        with client.session_transaction() as session:
            session.update(role="teacher", user_id=uid, username="review-teacher", teacher_id=uid)
        response = client.get("/api/classes")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([c["name"] for c in response.json["classes"]], ["VISIBLE"])
        response = client.post("/api/absences", json={"student_id": "bad", "day": "2026-01-01"})
        self.assertEqual(response.status_code, 400)

    @unittest.skipUnless(shutil.which("node"), "Node.js unavailable")
    def test_all_portal_tabs_and_debug_render_valid_javascript(self):
        client = self.server.portal.test_client()
        with client.session_transaction() as session:
            user = db.get_user("admin")
            session.update(role="admin", user_id=user["id"], username=user["username"])
        pages = [(tab, client.get("/quan-ly", query_string={"tab": tab}))
                 for tab, _, _ in self.server.ROLE_TABS["admin"]]
        pages.append(("debug", self.client.get("/")))
        for name, response in pages:
            with self.subTest(page=name):
                self.assertEqual(response.status_code, 200)
                scripts = re.findall(r"<script[^>]*>(.*?)</script>", response.get_data(as_text=True), re.S)
                target = Path(self.tmp.name) / f"{name}.js"
                target.write_text("\n".join(scripts), encoding="utf-8")
                result = subprocess.run(["node", "--check", str(target)], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_marginal_match_needs_second_frame_before_attendance(self):
        sid = db.create_student("Marginal Match", "2010-01-01", "12A1")
        res = {"match": True, "student_id": sid, "full_name": "Marginal Match",
               "class_name": "12A1", "confidence": 0.40}
        session = f"marginal-{sid}"
        first = self.server.record_results([dict(res)], session_id=session)
        self.assertEqual(first["matched"], 0)
        self.assertEqual(first["confirming"]["student_id"], sid)
        self.assertEqual(first["confirming"]["hits"], 1)
        second = self.server.record_results([dict(res)], session_id=session)
        self.assertEqual(second["matched"], 1)
        self.assertFalse(second["already"])
        third = self.server.record_results([dict(res)], session_id=session)
        self.assertEqual(third["matched"], 1)
        self.assertTrue(third["already"])

    def test_confident_match_records_on_first_frame(self):
        sid = db.create_student("Confident Match", "2010-01-01", "12A1")
        res = {"match": True, "student_id": sid, "full_name": "Confident Match",
               "class_name": "12A1", "confidence": 0.20}
        out = self.server.record_results([dict(res)], session_id=f"direct-{sid}")
        self.assertEqual(out["matched"], 1)
        self.assertFalse(out["already"])

    def test_capture_marginal_match_needs_confirmation(self):
        self.server.SETTINGS["push_token"] = ""
        sid = db.create_student("Endpoint Marginal", "2010-01-01", "12A1")
        res = {"match": True, "student_id": sid, "full_name": "Endpoint Marginal",
               "class_name": "12A1", "confidence": 0.40, "score": 0.9,
               "face_size": 120, "blur": 300}
        jpeg = cv2.imencode(".jpg", np.zeros((64, 64, 3), np.uint8))[1].tobytes()
        session = f"endpoint-{sid}"
        with patch.object(self.engine, "process", return_value=([dict(res)], None)):
            first = self.client.post(
                f"/api/esp32/frame?capture=1&brief=1&session_id={session}",
                data=jpeg, content_type="image/jpeg")
            second = self.client.post(
                f"/api/esp32/frame?capture=1&brief=1&session_id={session}",
                data=jpeg, content_type="image/jpeg")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json["matched"], 0)
        self.assertEqual(first.json["confirming"]["hits"], 1)
        self.assertEqual(second.json["matched"], 1)
        self.assertFalse(second.json["already"])

    def test_capture_never_reuses_preview_result(self):
        self.server.SETTINGS["push_token"] = ""
        jpeg = cv2.imencode(".jpg", np.zeros((64, 64, 3), np.uint8))[1].tobytes()
        with patch.dict(self.server.output, {"ts": __import__("time").time(),
                                           "results": [{"match": True, "student_id": 999}]}), \
                patch.object(self.engine, "process", return_value=([], None)) as process:
            response = self.client.post("/api/esp32/frame?capture=1&brief=1&session_id=regression",
                                        data=jpeg, content_type="image/jpeg")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["matched"], 0)
        self.assertEqual(response.json["count"], 0)
        self.assertNotIn("results", response.json)
        process.assert_called_once()

    def test_save_camera_frame_as_sample_bypasses_person_guard(self):
        sid = db.create_student("Camera Sample", "2010-01-01", "12A1")
        jpeg = cv2.imencode(".jpg", np.zeros((64, 64, 3), np.uint8))[1].tobytes()
        payload = {"student_id": sid, "images": [
            "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()]}
        out = {"saved": 1, "faces": 1, "skipped": 0, "unusable": 0,
               "duplicates": 0, "write_failed": 0, "different": 0}
        with patch.object(self.engine, "add_samples", return_value=out) as add:
            response = self.client.post("/api/samples/from-frame", json=payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["saved"], 1)
        self.assertEqual(add.call_args.args[0], sid)
        self.assertTrue(add.call_args.kwargs.get("force"))


class GalleryGuardTests(unittest.TestCase):
    """Chặn thư viện mẫu bị trộn người (nguyên nhân nhận nhầm hàng loạt)."""

    def setUp(self):
        self.matcher = face_engine.FaceMatcher(0.42, False)
        self.matcher.sample_max_dist = 0.42

    @staticmethod
    def _unit(seed):
        rng = np.random.default_rng(seed)
        vector = rng.normal(size=128).astype(np.float32)
        return vector / np.linalg.norm(vector)

    @staticmethod
    def _near(base, seed=0, amount=0.03):
        rng = np.random.default_rng(seed)
        vector = base + amount * rng.normal(size=base.shape).astype(np.float32)
        return vector / np.linalg.norm(vector)

    def _gallery(self, sid, vectors):
        self.matcher.gallery = {sid: np.asarray(vectors, np.float32)}
        self.matcher.sample_counts = {sid: len(vectors)}

    def test_same_person_is_not_conflict(self):
        base = self._unit(1)
        self._gallery(1, [base])
        self.assertFalse(self.matcher.sample_conflict(1, self._near(base)))

    def test_different_person_is_conflict(self):
        self._gallery(1, [self._unit(1)])
        self.assertTrue(self.matcher.sample_conflict(1, self._unit(2)))

    def test_conflict_inside_same_upload_batch(self):
        base = self._unit(3)
        self._gallery(1, [])
        self.assertTrue(self.matcher.sample_conflict(1, self._unit(4), [base]))
        self.assertFalse(self.matcher.sample_conflict(1, self._near(base), [base]))

    def test_zero_disables_check(self):
        self.matcher.sample_max_dist = 0
        self.assertFalse(self.matcher.sample_conflict(1, self._unit(5), [self._unit(6)]))

    def test_gallery_groups_flags_mixed_people(self):
        base = self._unit(7)
        groups = self.matcher._gallery_groups({1: [
            ("000.jpg", base, None),
            ("001.jpg", self._near(base, 1), None),
            ("002.jpg", self._unit(8), None),
        ]})
        self.assertEqual(sorted(sorted(group) for group in groups[1]),
                         [["000.jpg", "001.jpg"], ["002.jpg"]])

    def test_gallery_groups_accepts_180_degree_variant(self):
        base = self._unit(9)
        groups = self.matcher._gallery_groups({1: [
            ("000.jpg", base, None),
            ("001.jpg", self._unit(10), base),   # bản 180° trùng mẫu 000
        ]})
        self.assertEqual(groups, {})

    def test_consistent_gallery_has_no_warning(self):
        base = self._unit(11)
        groups = self.matcher._gallery_groups({1: [
            ("000.jpg", base, None),
            ("001.jpg", self._near(base, 2), None),
            ("002.jpg", self._near(base, 3), None),
        ]})
        self.assertEqual(groups, {})


class DeveloperClientTests(unittest.TestCase):
    def test_login_uses_portal_and_retains_session(self):
        client = unittest.mock.MagicMock()
        client.post.return_value.status_code = 302
        client.post.return_value.headers = {"Location": "/debug"}
        with patch.object(developer_client.requests, "Session", return_value=client), \
                patch.object(developer_client, "dotenv_values", return_value={}), \
                patch.dict(os.environ, {"DEV_USERNAME": "test-dev", "DEV_PASSWORD": "test-password"}):
            result = developer_client.developer_session("http://127.0.0.1:5001", "http://127.0.0.1:5000")
        self.assertIs(result, client)
        self.assertEqual(client.post.call_args.args[0], "http://127.0.0.1:5000/dang-nhap")
        self.assertFalse(client.post.call_args.kwargs["allow_redirects"])

    def test_failed_login_closes_session(self):
        client = unittest.mock.MagicMock()
        client.post.return_value.status_code = 200
        with patch.object(developer_client.requests, "Session", return_value=client), \
                patch.object(developer_client, "dotenv_values", return_value={}), \
                self.assertRaises(RuntimeError):
            developer_client.developer_session("http://127.0.0.1:5001")
        client.close.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import app as app_module
from app import _active_sessions, _readings, _readings_lock, _sessions_lock


class FakePatientCollection:
    def __init__(self):
        self.patients = {}

    def insert_one(self, patient):
        self.patients[patient["patient_id"]] = dict(patient)

    def find_one(self, query, projection=None):
        patient = self.patients.get(query["patient_id"])
        return dict(patient) if patient else None

    def find(self, query, projection=None):
        return [
            dict(patient)
            for patient in self.patients.values()
            if all(patient.get(key) == value for key, value in query.items())
        ]


class FakeSessionCollection:
    def __init__(self):
        self.sessions = {}

    def replace_one(self, query, session, upsert=False):
        self.sessions[query["session_id"]] = dict(session)

    def find_one(self, query, projection=None, sort=None):
        matches = [
            session
            for session in self.sessions.values()
            if all(session.get(key) == value for key, value in query.items())
        ]
        if sort:
            field, direction = sort[0]
            matches.sort(key=lambda session: session[field], reverse=direction < 0)
        return dict(matches[0]) if matches else None

    def find(self, query, projection=None):
        return [
            dict(session)
            for session in self.sessions.values()
            if all(session.get(key) == value for key, value in query.items())
        ]


class PatientMonitoringTests(unittest.TestCase):
    def setUp(self):
        app_module.app.config.update(TESTING=True)
        self.client = app_module.app.test_client()
        self.collection = FakePatientCollection()
        self.database_patch = patch(
            "app.get_patients_collection",
            return_value=self.collection,
        )
        self.database_patch.start()
        self.sessions_collection = FakeSessionCollection()
        self.sessions_patch = patch(
            "app.get_sessions_collection",
            return_value=self.sessions_collection,
        )
        self.sessions_patch.start()
        app_module._set_active_patient(None)
        with _readings_lock:
            _readings.clear()
        with _sessions_lock:
            _active_sessions.clear()

    def tearDown(self):
        self.database_patch.stop()
        self.sessions_patch.stop()
        app_module._set_active_patient(None)
        with _readings_lock:
            _readings.clear()
        with _sessions_lock:
            _active_sessions.clear()

    def register_patient(self, **overrides):
        form = {
            "name": "Alex Morgan",
            "age": "42",
            "blood_group": "O+",
            "phone": "+1 555 010 2048",
            "email": "",
            "unit": "Cardiology",
        }
        form.update(overrides)
        return self.client.post("/onboarding", data=form)

    def test_onboarding_persists_required_details_and_assigns_id(self):
        response = self.register_patient()
        self.assertEqual(response.status_code, 302)
        registered_url = urlparse(response.headers["Location"])
        query = parse_qs(registered_url.query)
        patient_id = query["patient_id"][0]
        self.assertRegex(patient_id, r"^PT-[A-F0-9]{8}$")
        patient = self.collection.patients[patient_id]
        self.assertEqual(patient["name"], "ALEX MORGAN")
        self.assertEqual(patient["blood_group"], "O+")
        self.assertEqual(patient["phone"], "+1 555 010 2048")
        self.assertEqual(patient["email"], "")
        self.assertNotIn("device_id", patient)

        page = self.client.get(response.headers["Location"])
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Patient registered successfully", page.data)
        self.assertIn(b"ALEX MORGAN", page.data)
        self.assertIn(patient_id.encode(), page.data)
        self.assertIn(b'id="heart-rate-path"', page.data)
        self.assertIn(b'id="device-alert"', page.data)
        self.assertIn(b"Monitoring device is not connected", page.data)
        self.assertNotIn(b"DEMO PREVIEW", page.data)

        onboarding_page = self.client.get("/onboarding")
        self.assertEqual(onboarding_page.status_code, 200)
        self.assertIn(b"Patient details", onboarding_page.data)
        self.assertNotIn(b"DEVICE CONNECTION", onboarding_page.data)
        self.assertNotIn(b"Device ID", onboarding_page.data)
        self.assertNotIn(b'name="device_id"', onboarding_page.data)
        self.assertNotIn(b"Everything in", onboarding_page.data)
        self.assertNotIn(b"onboarding-aside", onboarding_page.data)
        for page_content in (page.data, onboarding_page.data):
            self.assertNotIn(b"Care, connected.", page_content)
            self.assertNotIn(b"Care team", page_content)
            self.assertNotIn(b"Secure workspace", page_content)
            self.assertNotIn(b"class=\"topbar-avatar\"", page_content)

    def test_home_opens_search_and_unregistered_id_shows_error(self):
        home = self.client.get("/")
        self.assertTrue(home.headers["Location"].endswith("/monitoring"))
        page = self.client.get("/monitoring?patient_id=PT-MISSING")
        self.assertEqual(page.status_code, 404)
        self.assertIn(b"is not registered", page.data)
        self.assertIn(b"Search registered patients", page.data)

    def test_patient_database_lists_patients_and_opens_their_record(self):
        registered = self.register_patient()
        patient_id = parse_qs(urlparse(registered.headers["Location"]).query)["patient_id"][0]

        database = self.client.get("/patients")
        self.assertEqual(database.status_code, 200)
        self.assertIn(b"Patient database", database.data)
        self.assertIn(b"ALEX MORGAN", database.data)
        self.assertIn(f'href="/patients/{patient_id}"'.encode(), database.data)

        detail = self.client.get(f"/patients/{patient_id.lower()}")
        self.assertEqual(detail.status_code, 200)
        self.assertIn(b"Patient details", detail.data)
        self.assertIn(b"+1 555 010 2048", detail.data)
        self.assertIn(b"No monitoring sessions yet", detail.data)

        missing = self.client.get("/patients/PT-MISSING")
        self.assertEqual(missing.status_code, 404)
        self.assertIn(b"Patient record not found", missing.data)

    def test_registration_requires_age_blood_group_and_phone(self):
        for field in ("age", "blood_group", "phone"):
            form = {
                "name": "Alex Morgan",
                "age": "42",
                "blood_group": "O+",
                "phone": "5550102048",
            }
            form[field] = ""
            with self.subTest(field=field):
                response = self.register_patient(**form)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.collection.patients, {})

    def test_sensor_readings_are_isolated_by_patient_id(self):
        first = self.client.post(
            "/api/readings",
            json={
                "patient_id": "PT-AAAA1111",
                "heartRate": 74,
                "spo2": 98,
                "temperature_c": 36.8,
                "ecg": 123,
                "device_id": "ESP32-001",
            },
        )
        second = self.client.post(
            "/api/readings",
            json={"patient_id": "PT-BBBB2222", "heart_rate": 88},
        )
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(
            self.client.get("/api/readings?patient_id=PT-AAAA1111")
            .get_json()["latest"]["heart_rate"],
            74,
        )
        self.assertEqual(
            self.client.get("/api/readings?patient_id=PT-BBBB2222")
            .get_json()["latest"]["heart_rate"],
            88,
        )
        self.assertEqual(self.client.get("/api/readings").status_code, 400)
        self.assertEqual(
            self.client.post("/api/readings", json={"heart_rate": 70}).status_code,
            400,
        )

    def test_sensor_post_rejects_invalid_values(self):
        for payload in (
            {"spo2": 101},
            {"heart_rate": True},
            {"temperature": 10},
            {"patient_id": "PT-AAAA1111"},
        ):
            payload.setdefault("patient_id", "PT-AAAA1111")
            with self.subTest(payload=payload):
                response = self.client.post("/api/readings", json=payload)
                self.assertEqual(response.status_code, 400)

    def test_nodemcu_post_requires_a_selected_patient(self):
        response = self.client.post(
            "/nodemcu",
            json={"heartRate": 74, "spo2": 98, "temperature": 98.6, "finger": True},
        )
        self.assertEqual(response.status_code, 409)

    def test_nodemcu_post_uses_live_payload_and_converts_fahrenheit(self):
        registered = self.register_patient()
        patient_id = parse_qs(urlparse(registered.headers["Location"]).query)["patient_id"][0]
        dashboard = self.client.get("/monitoring", query_string={"patient_id": patient_id})
        self.assertIn(b'id="session-stage-start"', dashboard.data)
        self.assertIn(b'id="verify-sensors-button"', dashboard.data)
        self.assertIn(b'id="session-stage-recording"', dashboard.data)
        self.assertIn(b'id="trends-toggle"', dashboard.data)
        self.assertIn(b'id="dashboard-view"', dashboard.data)

        response = self.client.post(
            "/nodemcu",
            json={"heartRate": 74, "spo2": 98, "temperature": 98.6, "finger": True},
        )
        self.assertEqual(response.status_code, 200)
        reading = self.client.get(
            "/api/readings",
            query_string={"patient_id": patient_id},
        ).get_json()["latest"]
        self.assertEqual(reading["heart_rate"], 74)
        self.assertEqual(reading["spo2"], 98)
        self.assertEqual(reading["temperature"], 37.0)
        self.assertTrue(reading["finger"])

    def test_nodemcu_post_preserves_zero_values_when_no_finger_is_detected(self):
        registered = self.register_patient()
        patient_id = parse_qs(urlparse(registered.headers["Location"]).query)["patient_id"][0]
        self.client.get("/monitoring", query_string={"patient_id": patient_id})
        response = self.client.post(
            "/nodemcu",
            json={"heartRate": 0, "spo2": 0, "temperature": 98.6, "finger": False},
        )
        self.assertEqual(response.status_code, 200)
        reading = self.client.get(
            "/api/readings",
            query_string={"patient_id": patient_id},
        ).get_json()["latest"]
        self.assertEqual(reading["heart_rate"], 0)
        self.assertEqual(reading["spo2"], 0)

    def test_sensor_check_reports_failed_pulse_sensors_and_temperature_pass(self):
        registered = self.register_patient()
        patient_id = parse_qs(urlparse(registered.headers["Location"]).query)["patient_id"][0]
        self.client.get("/monitoring", query_string={"patient_id": patient_id})
        self.client.post(
            "/nodemcu",
            json={"heartRate": 0, "spo2": 0, "temperature": 98.6, "finger": False},
        )

        response = self.client.post("/api/sessions/check", json={"patient_id": patient_id})
        self.assertEqual(response.status_code, 200)
        checks = response.get_json()["checks"]
        self.assertFalse(checks["heart_rate"]["passed"])
        self.assertFalse(checks["spo2"]["passed"])
        self.assertTrue(checks["temperature"]["passed"])

    def test_monitoring_audio_assets_are_available(self):
        for filename in ("beep-beep.mp3.mpeg", "error.mp3.mpeg", "successful.mp3.mpeg"):
            with self.subTest(filename=filename):
                response = self.client.get(f"/audio/{filename}")
                self.assertEqual(response.status_code, 200)
                response.close()

    def test_completed_session_stores_sample_metrics_and_produces_pdf(self):
        registered = self.register_patient()
        patient_id = parse_qs(urlparse(registered.headers["Location"]).query)["patient_id"][0]
        self.client.get("/monitoring", query_string={"patient_id": patient_id})
        self.client.post(
            "/nodemcu",
            json={"heartRate": 74, "spo2": 98, "temperature": 98.6, "finger": True},
        )

        started = self.client.post("/api/sessions", json={"patient_id": patient_id})
        self.assertEqual(started.status_code, 201)
        session = started.get_json()["session"]
        session_id = session["session_id"]

        for sample in (
            {"heartRate": 55, "spo2": 94, "temperature": 96.8, "finger": True},
            {"heartRate": 115, "spo2": 101, "temperature": 99.5, "finger": True},
            {"heartRate": 0, "spo2": 0, "temperature": 98.6, "finger": False},
        ):
            response = self.client.post("/nodemcu", json=sample)
            self.assertEqual(response.status_code, 200)

        early = self.client.post(f"/api/sessions/{session_id}/complete")
        self.assertEqual(early.status_code, 409)

        end_time = datetime.fromisoformat(session["ends_at"]) + timedelta(seconds=1)
        with patch("app._utc_now", return_value=end_time):
            completed = self.client.post(f"/api/sessions/{session_id}/complete")
        self.assertEqual(completed.status_code, 200)
        summary = completed.get_json()["session"]["summary"]
        self.assertEqual(summary["heart_rate"]["sample_count"], 2)
        self.assertEqual(summary["heart_rate"]["minimum"], 55)
        self.assertEqual(summary["heart_rate"]["maximum"], 115)
        self.assertEqual(summary["heart_rate"]["average"], 85)
        self.assertEqual(summary["heart_rate"]["below_60_count"], 1)
        self.assertEqual(summary["heart_rate"]["above_100_count"], 1)
        self.assertEqual(summary["spo2"]["average"], 94)
        self.assertEqual(summary["spo2"]["sample_count"], 1)
        self.assertEqual(summary["spo2"]["below_95_count"], 1)
        self.assertEqual(summary["spo2"]["above_100_count"], 1)
        self.assertAlmostEqual(summary["temperature"]["average_celsius"], 36.83)
        self.assertAlmostEqual(summary["temperature"]["average_fahrenheit"], 98.3, places=1)
        self.assertEqual(summary["temperature"]["below_97_f_count"], 1)
        self.assertEqual(summary["temperature"]["above_99_f_count"], 1)
        self.assertEqual(summary["missing_finger_sample_count"], 1)
        self.assertIn(session_id, self.sessions_collection.sessions)
        latest = self.client.get(
            "/api/sessions/latest",
            query_string={"patient_id": patient_id},
        ).get_json()["session"]
        self.assertEqual(latest["status"], "completed")

        report = self.client.get(f"/api/sessions/{session_id}/report")
        self.assertEqual(report.status_code, 200)
        self.assertEqual(report.mimetype, "application/pdf")
        self.assertTrue(report.data.startswith(b"%PDF"))

        patient_detail = self.client.get(f"/patients/{patient_id}")
        self.assertEqual(patient_detail.status_code, 200)
        self.assertIn(b"Monitoring sessions", patient_detail.data)
        self.assertIn(b"Low 55", patient_detail.data)
        self.assertIn(b"95", patient_detail.data)
        self.assertIn(b"Download report", patient_detail.data)


if __name__ == "__main__":
    unittest.main()

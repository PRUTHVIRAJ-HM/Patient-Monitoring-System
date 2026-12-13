import math
import os
import re
import secrets
import threading
from io import BytesIO
from collections import deque
from datetime import datetime, timedelta, timezone
from numbers import Real
from typing import Any
from xml.sax.saxutils import escape

from dotenv import load_dotenv
from flask import Flask, jsonify, redirect, render_template, request, send_file, send_from_directory, url_for
from pymongo import MongoClient
from pymongo.collection import Collection
from pymongo.errors import DuplicateKeyError, PyMongoError
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)
app.config["JSON_SORT_KEYS"] = False

_readings: deque[dict[str, Any]] = deque(maxlen=600)
_readings_lock = threading.Lock()
_mongo_lock = threading.Lock()
_active_patient_lock = threading.Lock()
_sessions_lock = threading.Lock()
_mongo_client: MongoClient | None = None
_patients_collection: Collection | None = None
_sessions_collection: Collection | None = None
_active_patient_id: str | None = None
_active_sessions: dict[str, dict[str, Any]] = {}
SESSION_DURATION_SECONDS = 60
SENSOR_READING_MAX_AGE_SECONDS = 5
MAX_REPORTED_SPO2 = 200

_BLOOD_GROUPS = {"A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-"}
_FIELD_ALIASES = {
    "heart_rate": ("heart_rate", "heartRate", "hr", "pulse"),
    "spo2": ("spo2", "SpO2", "oxygen", "oxygen_saturation"),
    "temperature": ("temperature", "temperature_c", "temp"),
    "ecg": ("ecg", "ECG", "ecg_value"),
}
_FIELD_LIMITS = {
    "heart_rate": (0, 300),
    "spo2": (0, 100),
    "temperature": (20, 50),
}


def _database_locked():
    global _mongo_client

    if _mongo_client is None:
        mongo_uri = os.environ.get("MONGODB_URI")
        if not mongo_uri:
            raise RuntimeError("MONGODB_URI is not configured.")
        _mongo_client = MongoClient(mongo_uri, serverSelectionTimeoutMS=5000)
    database_name = os.environ.get("MONGODB_DB_NAME")
    return (
        _mongo_client[database_name]
        if database_name
        else _mongo_client.get_default_database(default="patient_monitoring")
    )


def get_patients_collection() -> Collection:
    global _patients_collection

    if _patients_collection is not None:
        return _patients_collection
    with _mongo_lock:
        if _patients_collection is not None:
            return _patients_collection
        database = _database_locked()
        _patients_collection = database["patient_data"]
        _patients_collection.create_index("patient_id", unique=True)
    return _patients_collection


def get_sessions_collection() -> Collection:
    global _sessions_collection

    if _sessions_collection is not None:
        return _sessions_collection
    with _mongo_lock:
        if _sessions_collection is not None:
            return _sessions_collection
        database = _database_locked()
        _sessions_collection = database["patient_sessions"]
        _sessions_collection.create_index("session_id", unique=True)
        _sessions_collection.create_index([("patient_id", 1), ("started_at", -1)])
    return _sessions_collection


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _validate_patient_form(form: Any) -> tuple[dict[str, Any], str | None]:
    name = form.get("name", "").strip().upper()
    age_value = form.get("age", "").strip()
    blood_group = form.get("blood_group", "").strip().upper()
    phone = form.get("phone", "").strip()
    email = form.get("email", "").strip()

    if not name or len(name) > 100:
        return {}, "Enter a patient name no longer than 100 characters."
    try:
        age = int(age_value)
    except ValueError:
        return {}, "Enter the patient's age."
    if not 1 <= age <= 125:
        return {}, "Enter an age between 1 and 125."
    if blood_group not in _BLOOD_GROUPS:
        return {}, "Select a valid blood group."

    digits = re.sub(r"\D", "", phone)
    if (
        not re.fullmatch(r"[0-9+().\-\s]+", phone)
        or not 7 <= len(digits) <= 15
        or phone.count("+") > 1
        or ("+" in phone and not phone.startswith("+"))
    ):
        return {}, "Enter a valid phone number with 7 to 15 digits."
    if email and (
        len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)
    ):
        return {}, "Enter a valid email address, or leave it blank."

    unit = form.get("unit", "").strip()
    if len(unit) > 100:
        return {}, "Ward or care unit is too long."

    return {
        "patient_id": f"PT-{secrets.token_hex(4).upper()}",
        "name": name,
        "age": age,
        "blood_group": blood_group,
        "phone": phone,
        "email": email,
        "unit": unit,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }, None


def _readings_payload(patient_id: str) -> list[dict[str, Any]]:
    with _readings_lock:
        return [reading for reading in _readings if reading["patient_id"] == patient_id]


def _set_active_patient(patient_id: str | None) -> None:
    global _active_patient_id
    with _active_patient_lock:
        _active_patient_id = patient_id


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, Real)
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _sensor_checks(patient_id: str, now: datetime) -> dict[str, dict[str, Any]]:
    readings = _readings_payload(patient_id)
    latest = readings[-1] if readings else None
    fresh = False
    if latest:
        try:
            timestamp = datetime.fromisoformat(latest["timestamp"])
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            age = (now - timestamp).total_seconds()
            fresh = 0 <= age <= SENSOR_READING_MAX_AGE_SECONDS
        except (KeyError, TypeError, ValueError):
            fresh = False

    finger_detected = latest is not None and latest.get("finger") is True
    heart_rate = latest.get("heart_rate") if latest else None
    spo2 = latest.get("spo2") if latest else None
    temperature = latest.get("temperature") if latest else None

    heart_rate_ok = fresh and finger_detected and _is_finite_number(heart_rate) and heart_rate > 0
    spo2_ok = fresh and finger_detected and _is_finite_number(spo2) and 0 < spo2 <= 100
    temperature_ok = fresh and _is_finite_number(temperature)
    return {
        "heart_rate": {
            "passed": heart_rate_ok,
            "value": heart_rate,
            "message": "Ready" if heart_rate_ok else "No fresh finger-present heart-rate reading.",
        },
        "spo2": {
            "passed": spo2_ok,
            "value": spo2,
            "message": "Ready" if spo2_ok else "No fresh valid finger-present SpO₂ reading.",
        },
        "temperature": {
            "passed": temperature_ok,
            "value": temperature,
            "message": "Ready" if temperature_ok else "No fresh temperature reading.",
        },
    }


def _summarize_session(samples: list[dict[str, Any]]) -> dict[str, Any]:
    pulse_samples = [sample for sample in samples if sample.get("finger") is True]
    heart_rates = [
        float(sample["heart_rate"])
        for sample in pulse_samples
        if _is_finite_number(sample.get("heart_rate"))
    ]
    spo2_values = [
        float(sample["spo2"])
        for sample in pulse_samples
        if _is_finite_number(sample.get("spo2"))
    ]
    valid_spo2 = [value for value in spo2_values if 0 <= value <= 100]
    temperatures_c = [
        float(sample["temperature"])
        for sample in samples
        if _is_finite_number(sample.get("temperature"))
    ]
    temperatures_f = [value * 9 / 5 + 32 for value in temperatures_c]

    def average(values: list[float]) -> float | None:
        return round(sum(values) / len(values), 2) if values else None

    return {
        "heart_rate": {
            "minimum": min(heart_rates) if heart_rates else None,
            "maximum": max(heart_rates) if heart_rates else None,
            "average": average(heart_rates),
            "below_60_count": sum(value < 60 for value in heart_rates),
            "above_100_count": sum(value > 100 for value in heart_rates),
            "sample_count": len(heart_rates),
        },
        "spo2": {
            "average": average(valid_spo2),
            "below_95_count": sum(value < 95 for value in valid_spo2),
            "above_100_count": sum(value > 100 for value in spo2_values),
            "sample_count": len(valid_spo2),
        },
        "temperature": {
            "average_celsius": average(temperatures_c),
            "average_fahrenheit": average(temperatures_f),
            "below_97_f_count": sum(value < 97 for value in temperatures_f),
            "above_99_f_count": sum(value > 99 for value in temperatures_f),
            "sample_count": len(temperatures_c),
        },
        "recorded_sample_count": len(samples),
        "missing_finger_sample_count": sum(
            sample.get("finger") is not True for sample in samples
        ),
        "counting_method": "sensor samples",
    }


def _public_session(session: dict[str, Any]) -> dict[str, Any]:
    return {
        key: session[key]
        for key in (
            "session_id",
            "patient_id",
            "patient",
            "status",
            "started_at",
            "ends_at",
            "completed_at",
            "duration_seconds",
            "sensor_checks",
            "summary",
        )
        if key in session
    }


def _save_completed_session(session: dict[str, Any], completed_at: datetime):
    completed = {
        **session,
        "status": "completed",
        "completed_at": completed_at.isoformat(),
        "summary": _summarize_session(session["samples"]),
    }
    get_sessions_collection().replace_one(
        {"session_id": session["session_id"]},
        completed,
        upsert=True,
    )
    return completed


def _record_session_sample(patient_id: str, reading: dict[str, Any]) -> None:
    now = datetime.fromisoformat(reading["timestamp"])
    with _sessions_lock:
        session = _active_sessions.get(patient_id)
        if not session or session["status"] != "recording":
            return
        if now <= datetime.fromisoformat(session["ends_at"]):
            session["samples"].append(dict(reading))


@app.get("/")
def home():
    return redirect(url_for("monitoring"))


@app.route("/onboarding", methods=["GET", "POST"])
def onboarding():
    if request.method == "POST":
        _set_active_patient(None)
        patient, validation_error = _validate_patient_form(request.form)
        if validation_error:
            return render_template(
                "onboarding.html",
                error=validation_error,
                patient=request.form,
            ), 400

        try:
            get_patients_collection().insert_one(patient)
        except DuplicateKeyError:
            app.logger.warning("Generated a duplicate patient ID during registration.")
            return render_template(
                "onboarding.html",
                error="We couldn't assign a unique patient ID. Please submit again.",
                patient=request.form,
            ), 409
        except (PyMongoError, RuntimeError) as exc:
            app.logger.error("Patient registration failed (%s).", type(exc).__name__)
            return render_template(
                "onboarding.html",
                error="Patient registration could not be saved. Check the MongoDB connection and try again.",
                patient=request.form,
            ), 503

        return redirect(
            url_for("monitoring", patient_id=patient["patient_id"], registered="1")
        )

    _set_active_patient(None)
    return render_template("onboarding.html", error=None, patient={})


@app.get("/patients")
def patient_database():
    try:
        patients = list(get_patients_collection().find({}, {"_id": False}))
    except (PyMongoError, RuntimeError) as error:
        app.logger.error("Could not load patient database (%s).", type(error).__name__)
        return render_template(
            "patient_database.html",
            patients=[],
            error="Patient records are unavailable. Check the MongoDB connection and try again.",
        ), 503

    patients.sort(key=lambda patient: patient.get("name", "").casefold())
    return render_template("patient_database.html", patients=patients, error=None)


@app.get("/patients/<patient_id>")
def patient_database_detail(patient_id: str):
    normalized_id = patient_id.strip().upper()
    patient = None
    try:
        patient = get_patients_collection().find_one(
            {"patient_id": normalized_id},
            {"_id": False},
        )
        if patient is None:
            return render_template(
                "patient_detail.html",
                patient=None,
                sessions=[],
                error=None,
            ), 404
        sessions = list(
            get_sessions_collection().find(
                {"patient_id": normalized_id},
                {"_id": False},
            )
        )
    except (PyMongoError, RuntimeError) as error:
        app.logger.error("Could not load patient record (%s).", type(error).__name__)
        return render_template(
            "patient_detail.html",
            patient=patient,
            sessions=[],
            error="Patient history is unavailable. Check the MongoDB connection and try again.",
        ), 503

    sessions = [_public_session(session) for session in sessions]
    sessions.sort(key=lambda session: session.get("started_at", ""), reverse=True)
    with _sessions_lock:
        active = _active_sessions.get(normalized_id)
        if active:
            sessions.insert(0, _public_session(active))
    return render_template(
        "patient_detail.html",
        patient=patient,
        sessions=sessions,
        error=None,
    )


@app.get("/monitoring")
def monitoring():
    patient_id = request.args.get("patient_id", "").strip().upper()
    patient = None
    error = None
    registered = request.args.get("registered") == "1"

    if patient_id:
        try:
            patient = get_patients_collection().find_one(
                {"patient_id": patient_id},
                {"_id": False},
            )
        except (PyMongoError, RuntimeError) as exc:
            _set_active_patient(None)
            app.logger.error("Patient search failed (%s).", type(exc).__name__)
            error = "Patient records are unavailable. Check the MongoDB connection and try again."
            return render_template(
                "monitoring.html",
                patient=None,
                patient_id=patient_id,
                error=error,
                registered=False,
            ), 503
        if patient is None:
            error = f"Patient ID {patient_id} is not registered. Check the ID or onboard the patient."
            _set_active_patient(None)
        else:
            _set_active_patient(patient["patient_id"])
    else:
        _set_active_patient(None)

    return render_template(
        "monitoring.html",
        patient=patient,
        patient_id=patient_id,
        error=error,
        registered=registered and patient is not None,
    ), 404 if error else 200


@app.post("/esp32")
@app.post("/nodemcu")
def receive_nodemcu_reading():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Expected a JSON object containing sensor readings."), 400

    with _active_patient_lock:
        patient_id = _active_patient_id
    if patient_id is None:
        return jsonify(error="Select a registered patient in monitoring before sending device data."), 409

    heart_rate = payload.get("heartRate")
    spo2 = payload.get("spo2")
    temperature_f = payload.get("temperature")
    finger = payload.get("finger")
    errors = []
    for field, value in (
        ("heartRate", heart_rate),
        ("spo2", spo2),
        ("temperature", temperature_f),
    ):
        if isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value):
            errors.append(f"{field} must be a finite number.")
    if errors:
        return jsonify(error=" ".join(errors)), 400
    if not isinstance(finger, bool):
        return jsonify(error="finger must be a boolean."), 400
    if not 0 <= heart_rate <= 300:
        return jsonify(error="heartRate must be between 0 and 300."), 400
    if not 0 <= spo2 <= MAX_REPORTED_SPO2:
        return jsonify(error=f"spo2 must be between 0 and {MAX_REPORTED_SPO2}."), 400
    if temperature_f != 0 and not 68 <= temperature_f <= 122:
        return jsonify(error="temperature must be 0 (unavailable) or between 68 and 122 °F."), 400

    reading: dict[str, Any] = {
        "timestamp": _utc_now().isoformat(),
        "patient_id": patient_id,
        "device_id": "ESP8266 NodeMCU",
        "finger": finger,
        "heart_rate": heart_rate,
        "spo2": spo2,
        "temperature": round((temperature_f - 32) * 5 / 9, 2) if temperature_f else None,
    }
    with _readings_lock:
        _readings.append(reading)
    _record_session_sample(patient_id, reading)
    return jsonify(status="received", reading=reading), 200


@app.post("/api/readings")
def receive_reading():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Expected a JSON object containing sensor readings."), 400

    patient_id = payload.get("patient_id")
    if not isinstance(patient_id, str) or not patient_id.strip():
        return jsonify(error="patient_id is required to associate readings with a patient."), 400
    patient_id = patient_id.strip().upper()
    if len(patient_id) > 20:
        return jsonify(error="patient_id must be no longer than 20 characters."), 400

    reading: dict[str, Any] = {
        "timestamp": _utc_now().isoformat(),
        "patient_id": patient_id,
        "device_id": str(payload.get("device_id", "")).strip()[:80],
    }
    errors = []
    for field, aliases in _FIELD_ALIASES.items():
        value = next((payload[key] for key in aliases if key in payload), None)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value):
            errors.append(f"{field} must be a finite number.")
            continue
        limits = _FIELD_LIMITS.get(field)
        if limits and not limits[0] <= value <= limits[1]:
            errors.append(f"{field} must be between {limits[0]} and {limits[1]}.")
            continue
        reading[field] = value

    if errors:
        return jsonify(error=" ".join(errors)), 400
    if not any(field in reading for field in _FIELD_ALIASES):
        return jsonify(error="Include at least one of heart_rate, spo2, temperature, or ecg."), 400

    with _readings_lock:
        _readings.append(reading)
    _record_session_sample(patient_id, reading)
    return jsonify(status="received", reading=reading), 201


@app.get("/api/readings")
def get_readings():
    patient_id = request.args.get("patient_id", "").strip().upper()
    if not patient_id:
        return jsonify(error="patient_id is required."), 400
    readings = _readings_payload(patient_id)
    return jsonify(readings=readings[-600:], latest=readings[-1] if readings else None)


@app.post("/api/sessions/check")
def check_session_sensors():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Expected a JSON object containing patient_id."), 400
    patient_id = payload.get("patient_id")
    if not isinstance(patient_id, str) or not patient_id.strip():
        return jsonify(error="patient_id is required."), 400
    patient_id = patient_id.strip().upper()
    with _active_patient_lock:
        selected_patient_id = _active_patient_id
    if patient_id != selected_patient_id:
        return jsonify(error="Select this patient in monitoring before checking sensors."), 409

    checks = _sensor_checks(patient_id, _utc_now())
    return jsonify(checks=checks, passed=all(check["passed"] for check in checks.values()))


@app.post("/api/sessions")
def start_monitoring_session():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Expected a JSON object containing patient_id."), 400
    patient_id = payload.get("patient_id")
    if not isinstance(patient_id, str) or not patient_id.strip():
        return jsonify(error="patient_id is required."), 400
    patient_id = patient_id.strip().upper()
    with _active_patient_lock:
        selected_patient_id = _active_patient_id
    if patient_id != selected_patient_id:
        return jsonify(error="Select this patient in monitoring before starting a session."), 409

    with _sessions_lock:
        existing = next(
            (
                active
                for active in _active_sessions.values()
                if active["status"] in {"recording", "finalizing"}
            ),
            None,
        )
        if existing:
            return jsonify(error="A monitoring session is already active."), 409

    try:
        patient = get_patients_collection().find_one({"patient_id": patient_id})
    except (PyMongoError, RuntimeError) as error:
        app.logger.error("Could not load patient for monitoring session: %s", error)
        return jsonify(error="Patient data is unavailable; the session was not started."), 503
    if patient is None:
        return jsonify(error="Patient is not registered."), 404

    now = _utc_now()
    checks = _sensor_checks(patient_id, now)
    if not all(check["passed"] for check in checks.values()):
        return jsonify(error="Sensor check failed. Resolve the checks before starting.", checks=checks), 409

    session_id = secrets.token_urlsafe(18)
    session = {
        "session_id": session_id,
        "patient_id": patient_id,
        "patient": {
            "patient_id": patient_id,
            "name": patient["name"],
            "age": patient["age"],
            "blood_group": patient.get("blood_group", ""),
        },
        "status": "recording",
        "started_at": now.isoformat(),
        "ends_at": (now + timedelta(seconds=SESSION_DURATION_SECONDS)).isoformat(),
        "duration_seconds": SESSION_DURATION_SECONDS,
        "sensor_checks": checks,
        "samples": [],
    }
    with _sessions_lock:
        _active_sessions[patient_id] = session
    return jsonify(session=_public_session(session)), 201


@app.get("/api/sessions/latest")
def get_latest_session():
    patient_id = request.args.get("patient_id", "").strip().upper()
    if not patient_id:
        return jsonify(error="patient_id is required."), 400
    with _sessions_lock:
        active = _active_sessions.get(patient_id)
        if active:
            return jsonify(session=_public_session(active))
    try:
        completed = get_sessions_collection().find_one(
            {"patient_id": patient_id},
            sort=[("started_at", -1)],
        )
    except (PyMongoError, RuntimeError) as error:
        app.logger.error("Could not load patient session history: %s", error)
        return jsonify(error="Session history is temporarily unavailable."), 503
    return jsonify(session=_public_session(completed) if completed else None)


@app.post("/api/sessions/<session_id>/complete")
def complete_monitoring_session(session_id: str):
    with _sessions_lock:
        session = next(
            (
                active
                for active in _active_sessions.values()
                if active["session_id"] == session_id
            ),
            None,
        )
        if session is None:
            try:
                completed = get_sessions_collection().find_one({"session_id": session_id})
            except (PyMongoError, RuntimeError) as error:
                app.logger.error("Could not load completed monitoring session: %s", error)
                return jsonify(error="Session data is temporarily unavailable."), 503
            if completed is None:
                return jsonify(error="Monitoring session was not found."), 404
            return jsonify(session=_public_session(completed))

        now = _utc_now()
        ends_at = datetime.fromisoformat(session["ends_at"])
        if now < ends_at:
            remaining = max(1, math.ceil((ends_at - now).total_seconds()))
            return jsonify(error="The 60-second session is still in progress.", remaining_seconds=remaining), 409
        session["status"] = "finalizing"
        try:
            completed = _save_completed_session(session, now)
        except (PyMongoError, RuntimeError) as error:
            session["status"] = "recording"
            app.logger.error("Could not save completed monitoring session: %s", error)
            return jsonify(error="Session completed, but its report could not be saved. Retry to save it."), 503
        _active_sessions.pop(session["patient_id"], None)
    return jsonify(session=_public_session(completed))


@app.get("/api/sessions/<session_id>/report")
def download_session_report(session_id: str):
    try:
        session = get_sessions_collection().find_one({"session_id": session_id})
    except (PyMongoError, RuntimeError) as error:
        app.logger.error("Could not load monitoring session report: %s", error)
        return jsonify(error="Session report is temporarily unavailable."), 503
    if session is None or session.get("status") != "completed":
        return jsonify(error="Completed session report was not found."), 404

    patient = session["patient"]
    summary = session["summary"]
    styles = getSampleStyleSheet()
    cell_style = ParagraphStyle(
        "ReportCell",
        parent=styles["BodyText"],
        fontSize=9,
        leading=12,
    )
    header_style = ParagraphStyle(
        "ReportHeaderCell",
        parent=cell_style,
        fontName="Helvetica-Bold",
    )
    buffer = BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        rightMargin=48,
        leftMargin=48,
        topMargin=46,
        bottomMargin=46,
        title=f"Monitoring session report - {patient['patient_id']}",
    )
    story = [
        Paragraph("Patient monitoring session report", styles["Title"]),
        Spacer(1, 8),
        Paragraph(
            "Descriptive recording of device readings; not a diagnosis or prescription.",
            styles["BodyText"],
        ),
        Spacer(1, 16),
    ]
    patient_rows = [
        ["Patient", patient["name"]],
        ["Patient ID", patient["patient_id"]],
        ["Age", f"{patient['age']} years"],
        ["Blood group", patient.get("blood_group") or "Not recorded"],
        ["Session started (UTC)", session["started_at"]],
        ["Session completed (UTC)", session["completed_at"]],
        ["Duration", f"{session['duration_seconds']} seconds"],
    ]
    patient_table = Table(
        [
            [
                Paragraph(escape(str(label)), header_style),
                Paragraph(escape(str(value)), cell_style),
            ]
            for label, value in patient_rows
        ],
        colWidths=[145, 370],
        hAlign="LEFT",
    )
    patient_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#f4f7f8")),
                ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#dce4e8")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 7),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
            ]
        )
    )
    story.append(patient_table)
    story.append(Spacer(1, 18))

    def display(value: Any, unit: str = "") -> str:
        return "Not available" if value is None else f"{value}{unit}"

    heart = summary["heart_rate"]
    oxygen = summary["spo2"]
    temperature = summary["temperature"]
    metric_rows = [
        ["Measure", "Session results"],
        [
            "Heart rate",
            (
                f"Low {display(heart['minimum'], ' bpm')} · "
                f"High {display(heart['maximum'], ' bpm')}\n"
                f"Avg {display(heart['average'], ' bpm')}"
            ),
        ],
        ["Heart-rate samples below 60 bpm", str(heart["below_60_count"])],
        ["Heart-rate samples above 100 bpm", str(heart["above_100_count"])],
        ["Average SpO2", display(oxygen["average"], "%")],
        ["SpO2 samples below 95%", str(oxygen["below_95_count"])],
        ["SpO2 samples above 100% (out of range)", str(oxygen["above_100_count"])],
        [
            "Average temperature",
            (
                f"{display(temperature['average_celsius'], ' °C')} · "
                f"{display(temperature['average_fahrenheit'], ' °F')}"
            ),
        ],
        ["Temperature samples below 97 °F", str(temperature["below_97_f_count"])],
        ["Temperature samples above 99 °F", str(temperature["above_99_f_count"])],
        ["Recorded sensor samples", str(summary["recorded_sample_count"])],
        ["Samples excluded because finger was absent", str(summary["missing_finger_sample_count"])],
    ]
    results_table = Table(
        [
            [
                Paragraph(
                    escape(str(cell)).replace("\n", "<br/>"),
                    header_style if row_index == 0 else cell_style,
                )
                for cell in row
            ]
            for row_index, row in enumerate(metric_rows)
        ],
        colWidths=[250, 265],
        repeatRows=1,
        hAlign="LEFT",
    )
    results_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eaf5f2")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#233345")),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#dce4e8")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafb")]),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                ("TOPPADDING", (0, 0), (-1, -1), 9),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
            ]
        )
    )
    story.extend(
        [
            results_table,
            Spacer(1, 12),
            Paragraph(
                (
                    "Threshold totals count individual sensor samples. Heart-rate and SpO2 "
                    "statistics exclude samples with no finger detected. SpO2 readings above "
                    "100% are counted as out-of-range and excluded from its average. "
                    "This report is for monitoring display only; consult qualified care "
                    "professionals for interpretation."
                ),
                styles["BodyText"],
            ),
        ]
    )
    document.build(story)
    buffer.seek(0)
    session_date = session["started_at"][:10]
    return send_file(
        buffer,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"session-report-{patient['patient_id']}-{session_date}.pdf",
    )


@app.get("/audio/<path:filename>")
def audio_file(filename: str):
    return send_from_directory(os.path.join(app.root_path, "audio"), filename)


if __name__ == "__main__":
    app.run(
        host=os.environ.get("FLASK_HOST", "0.0.0.0"),
        debug=os.environ.get("FLASK_DEBUG") == "1",
    )

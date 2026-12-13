# Pulsepoint patient monitoring

A Flask patient intake and live monitoring starter. Patient records are stored in MongoDB in the `patient_data` collection. If the MongoDB URI does not name a database, the app uses `patient_monitoring`; set `MONGODB_DB_NAME` in `.env` to override it.

## Run locally

The project reads `MONGODB_URI` from the root `.env` file. Install dependencies and start the app from PowerShell:

```powershell
.\vtps\Scripts\Activate.ps1
pip install -r requirements.txt
$env:FLASK_SECRET_KEY = "use-a-long-random-value"
python app.py
```

Open `http://127.0.0.1:5000`. The home page opens patient search; use **Add patient** to register someone who is not in the portal. Registration requires name, age, blood group, and phone number; email is optional. The app creates a unique patient ID and opens that patient's monitoring dashboard.

Use **Patient database** in the sidebar to browse registered patients. Open a patient record to review their contact and registration details, completed monitoring summaries, and available PDF reports.

The development server binds to all network interfaces so a NodeMCU on the same trusted LAN can connect. Set the sketch `SERVER_URL` to `http://<PC-LAN-IP>:5000/nodemcu`; `127.0.0.1` points back to the ESP8266 itself, not the PC. Allow port 5000 through the PC firewall. The development server and unauthenticated sensor endpoint are not suitable for public or production networks.

Run the app checks with `python -m unittest discover -s tests`.

## ESP8266 firmware endpoint

The firmware's existing JSON keys are accepted unchanged at `POST /nodemcu` (the `/esp32` route is also available):

```json
{
  "heartRate": 74,
  "spo2": 98,
  "temperature": 98.6,
  "finger": true
}
```

Temperature arrives in Fahrenheit and is converted to Celsius for the dashboard. Since the sketch does not send a patient ID, its readings are assigned to the patient currently selected in the monitoring page. Select a registered patient before starting the device; `/nodemcu` returns HTTP 409 if no patient is selected. This binding supports one active monitoring device per app process.

The dashboard shows only received readings—there are no simulated vital values or charts. It polls every 500 ms without overlapping requests and marks the device disconnected after five seconds without data. The supplied sketch sends a new sample batch about once per second (25 new samples at 25 Hz), so faster dashboard polling does not increase the sensor's transmission rate. The live chart buffer is held in process memory; patient registration records and completed monitoring sessions persist in MongoDB. This starter is not a medical device and does not provide clinical interpretation.

## One-minute monitoring sessions

On a selected patient's dashboard, choose **Start monitoring**, then **Verify sensors**. The guided carousel checks for a fresh temperature reading and finger-present heart-rate and SpO₂ readings; successful checks advance to the session-start step. Choose **Start 1-minute session** to begin recording. Live KPI cards appear during recording, with trend charts available from **View trends** on narrow screens. The server records incoming sensor samples for 60 seconds, calculates the session averages, heart-rate minimum/maximum, and the requested threshold sample counts, then saves the completed session and its samples in MongoDB's `patient_sessions` collection. The latest completed session remains available after reloading the page.

Threshold totals count individual sensor samples, not separate episodes. Heart-rate and SpO₂ samples received with `finger=false` are excluded from their averages and threshold counts, though zeros remain visible on the live dashboard. Finger-present SpO₂ values over 100 are recorded as out-of-range samples (the NodeMCU endpoint accepts values up to 200); they are counted separately and excluded from the SpO₂ average. Temperature thresholds are evaluated at 97 °F and 99 °F; the report includes average temperature in both °C and °F.

Use **Download report** after completion to get a PDF containing patient/session details and the recorded metrics. The PDF is a descriptive sensor summary, not a diagnosis or prescription. The existing `audio/beep-beep.mp3.mpeg`, `audio/error.mp3.mpeg`, and `audio/successful.mp3.mpeg` assets play during a session, on sensor-check/finger errors, and after successful completion, respectively. During recording, the error sound loops while the finger is off the sensor and stops when the finger is detected again. Browser audio playback may require the user to allow sound.

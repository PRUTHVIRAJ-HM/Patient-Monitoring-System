(() => {
  const $ = (id) => document.getElementById(id);
  const patientId = document.querySelector('meta[name="patient-id"]').content;
  const chartFields = [
    { field: "heart_rate", path: "heart-rate-path", point: "heart-rate-point", min: "heart-rate-min", max: "heart-rate-max", status: "heart-rate-chart-status" },
    { field: "spo2", path: "spo2-path", point: "spo2-point", min: "spo2-min", max: "spo2-max", status: "spo2-chart-status" },
    { field: "temperature", path: "temperature-path", point: "temperature-point", min: "temperature-min", max: "temperature-max", status: "temperature-chart-status" },
  ];
  const startButton = $("session-start");
  const verifyButton = $("verify-sensors-button");
  const beginButton = $("begin-session-button");
  const retrySaveButton = $("retry-session-save");
  const newSessionButton = $("session-new-button");
  const trendsToggle = $("trends-toggle");
  const sessionCountdown = $("session-countdown");
  const stageIds = [
    "session-stage-start",
    "session-stage-check",
    "session-stage-ready",
    "session-stage-recording",
    "session-stage-complete",
  ];
  let currentStageId = stageIds[0];
  const sensorChecks = [
    { field: "heart_rate", label: "Heart rate" },
    { field: "spo2", label: "SpO₂" },
    { field: "temperature", label: "Temperature" },
  ];
  const monitorSound = new Audio("/audio/beep-beep.mp3.mpeg");
  const errorSound = new Audio("/audio/error.mp3.mpeg");
  const successSound = new Audio("/audio/successful.mp3.mpeg");
  monitorSound.loop = true;
  let sessionPhase = "ready";
  let activeSession = null;
  let countdownTimer = null;
  let completionInFlight = false;
  let sensorAudioAlerted = false;
  let fingerAlertActive = false;

  const moveToStage = (stageId) => {
    const stageIndex = stageIds.indexOf(stageId);
    if (stageIndex < 0) throw new Error(`Unknown monitoring stage: ${stageId}`);
    currentStageId = stageId;
    $("session-carousel-track").style.transform = `translateX(-${stageIndex * 20}%)`;
    stageIds.forEach((id, index) => {
      const active = index === stageIndex;
      const slide = $(id);
      slide.setAttribute("aria-hidden", String(!active));
      slide.inert = !active;
    });
    const activeSlide = $(stageId);
    window.requestAnimationFrame(() => {
      $("session-carousel-viewport").style.height = `${activeSlide.scrollHeight}px`;
    });
  };

  const setDashboardVisible = (visible) => {
    $("dashboard-view").hidden = !visible;
  };

  const playSound = (sound) => {
    sound.currentTime = 0;
    sound.play().catch((error) => console.error("Could not play monitoring audio:", error));
  };

  const startMonitorSound = () => {
    if (monitorSound.paused) {
      monitorSound.currentTime = 0;
      monitorSound.play().catch((error) => console.error("Could not play monitoring audio:", error));
    }
  };

  const stopMonitorSound = () => {
    monitorSound.pause();
    monitorSound.currentTime = 0;
  };

  const stopErrorSound = () => {
    if (!errorSound.paused) {
      errorSound.pause();
      errorSound.currentTime = 0;
    }
    errorSound.loop = false;
  };

  const updateSessionAudio = (sensorReady, fingerPresent = null) => {
    if (sessionPhase !== "recording") return;
    if (fingerPresent === false) {
      stopMonitorSound();
      if (!fingerAlertActive) {
        fingerAlertActive = true;
        sensorAudioAlerted = true;
        errorSound.pause();
        errorSound.currentTime = 0;
        errorSound.loop = true;
        errorSound.play().catch((error) => console.error("Could not play monitoring audio:", error));
      }
      return;
    }
    if (fingerAlertActive) {
      stopErrorSound();
      fingerAlertActive = false;
      sensorAudioAlerted = true;
    }
    if (sensorReady) {
      sensorAudioAlerted = false;
      stopErrorSound();
      startMonitorSound();
      return;
    }
    stopMonitorSound();
    if (!sensorAudioAlerted) {
      errorSound.loop = false;
      playSound(errorSound);
      sensorAudioAlerted = true;
    }
  };

  const renderSensorChecks = (checks) => {
    $("session-checks").hidden = false;
    for (const { field, label } of sensorChecks) {
      const result = checks && checks[field];
      const passed = Boolean(result && result.passed);
      const failed = Boolean(result && !result.passed);
      const item = $(`${field.replace("_", "-")}-check`);
      item.classList.toggle("passed", passed);
      item.classList.toggle("failed", failed);
      $(`${field.replace("_", "-")}-check-icon`).textContent = passed ? "✓" : failed ? "×" : "—";
      $(`${field.replace("_", "-")}-check-status`).textContent = passed ? "Passed" : failed ? "Failed" : "Waiting";
      item.setAttribute("aria-label", `${label}: ${passed ? "passed" : failed ? "failed" : "waiting"}`);
    }
  };

  const showSessionSummary = (summary) => {
    const heart = summary.heart_rate;
    const oxygen = summary.spo2;
    const temperature = summary.temperature;
    const value = (number, precision = 0) =>
      number === null || number === undefined ? "--" : Number(number).toFixed(precision);
    $("session-heart-rate-summary").textContent =
      `Low ${value(heart.minimum)} · High ${value(heart.maximum)} · Avg ${value(heart.average, 1)} bpm`;
    $("session-heart-rate-thresholds").textContent =
      `${heart.below_60_count} samples <60 · ${heart.above_100_count} samples >100`;
    $("session-spo2-summary").textContent = `Average ${value(oxygen.average, 1)}%`;
    $("session-spo2-thresholds").textContent =
      `${oxygen.below_95_count} samples <95% · ${oxygen.above_100_count} samples >100%`;
    $("session-temperature-summary").textContent =
      `Average ${value(temperature.average_celsius, 1)} °C / ${value(temperature.average_fahrenheit, 1)} °F`;
    $("session-temperature-thresholds").textContent =
      `${temperature.below_97_f_count} samples <97 °F · ${temperature.above_99_f_count} samples >99 °F`;
    $("session-summary").hidden = false;
  };

  const showCompletedSession = (session) => {
    activeSession = session;
    sessionPhase = "completed";
    $("session-complete-message").textContent =
      "The 60-second session is saved. Review the summary or download the report.";
    $("download-session").href = `/api/sessions/${encodeURIComponent(session.session_id)}/report`;
    $("download-session").hidden = false;
    showSessionSummary(session.summary);
    retrySaveButton.hidden = true;
    setDashboardVisible(false);
    moveToStage("session-stage-complete");
  };

  const completeSession = async () => {
    if (!activeSession || completionInFlight) return;
    completionInFlight = true;
    sessionPhase = "completing";
    retrySaveButton.hidden = true;
    stopMonitorSound();
    stopErrorSound();
    fingerAlertActive = false;
    $("session-recording-message").textContent = "Session complete. Saving readings and preparing the report…";
    try {
      const response = await fetch(
        `/api/sessions/${encodeURIComponent(activeSession.session_id)}/complete`,
        { method: "POST", headers: { Accept: "application/json" } },
      );
      const result = await response.json();
      if (response.status === 409) {
        sessionPhase = "recording";
        $("session-recording-message").textContent = "Finalizing the one-minute recording…";
        completionInFlight = false;
        window.setTimeout(completeSession, 500);
        return;
      }
      if (!response.ok) throw new Error(result.error || `Session save failed (${response.status})`);
      showCompletedSession(result.session);
      playSound(successSound);
    } catch (error) {
      sessionPhase = "save-failed";
      retrySaveButton.hidden = false;
      $("session-recording-message").textContent = error.message || "Could not save this session.";
      console.error("Could not complete monitoring session:", error);
    } finally {
      completionInFlight = false;
    }
  };

  const startCountdown = (session) => {
    activeSession = session;
    sessionPhase = "recording";
    sensorAudioAlerted = false;
    retrySaveButton.hidden = true;
    $("session-recording-message").textContent = "Recording live sensor samples.";
    setDashboardVisible(true);
    moveToStage("session-stage-recording");
    if (countdownTimer) window.clearInterval(countdownTimer);
    const updateCountdown = () => {
      const remaining = Math.max(0, Math.ceil((Date.parse(session.ends_at) - Date.now()) / 1000));
      const minutes = String(Math.floor(remaining / 60)).padStart(2, "0");
      const seconds = String(remaining % 60).padStart(2, "0");
      sessionCountdown.textContent = `${minutes}:${seconds}`;
      const elapsed = Math.max(0, Number(session.duration_seconds || 60) - remaining);
      $("session-progress-fill").style.width = `${Math.min(100, elapsed / Number(session.duration_seconds || 60) * 100)}%`;
      document.querySelector(".session-progress").setAttribute("aria-valuenow", String(elapsed));
      if (remaining === 0) {
        window.clearInterval(countdownTimer);
        countdownTimer = null;
        completeSession();
      }
    };
    countdownTimer = window.setInterval(updateCountdown, 250);
    updateCountdown();
  };

  const checkSensors = async () => {
    verifyButton.disabled = true;
    $("session-checks").hidden = false;
    $("verify-message").textContent = "Checking for fresh readings from all three sensors…";
    try {
      const response = await fetch("/api/sessions/check", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ patient_id: patientId }),
      });
      const result = await response.json();
      renderSensorChecks(result.checks);
      if (!response.ok || !result.passed) {
        sessionPhase = "verify";
        $("verify-message").textContent =
          result.error || "One or more sensors are not ready. Check the failed items and retry.";
        playSound(errorSound);
        return;
      }
      sessionPhase = "start";
      moveToStage("session-stage-ready");
    } catch (error) {
      sessionPhase = "verify";
      $("verify-message").textContent =
        "Could not check the sensors. Confirm the monitoring server is available, then retry.";
      playSound(errorSound);
      console.error("Could not check monitoring sensors:", error);
    } finally {
      verifyButton.disabled = false;
    }
  };

  const beginSession = async () => {
    beginButton.disabled = true;
    startMonitorSound();
    $("session-recording-message").textContent = "Starting the one-minute session…";
    try {
      const response = await fetch("/api/sessions", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ patient_id: patientId }),
      });
      const result = await response.json();
      if (!response.ok) {
        stopMonitorSound();
        sessionPhase = "verify";
        if (result.checks) renderSensorChecks(result.checks);
        $("verify-message").textContent = result.error || `Could not start session (${response.status}).`;
        moveToStage("session-stage-check");
        playSound(errorSound);
        return;
      }
      startCountdown(result.session);
    } catch (error) {
      stopMonitorSound();
      sessionPhase = "verify";
      $("verify-message").textContent = "Could not start the session. Check the server connection.";
      moveToStage("session-stage-check");
      playSound(errorSound);
      console.error("Could not start monitoring session:", error);
    } finally {
      beginButton.disabled = false;
    }
  };

  const showStartStage = () => {
    sessionPhase = "ready";
    activeSession = null;
    retrySaveButton.hidden = true;
    $("session-checks").hidden = true;
    setDashboardVisible(false);
    moveToStage("session-stage-start");
  };

  const loadLatestSession = async () => {
    try {
      const params = new URLSearchParams({ patient_id: patientId });
      const response = await fetch(`/api/sessions/latest?${params}`, {
        headers: { Accept: "application/json" },
      });
      if (!response.ok) throw new Error(`Session history request failed (${response.status})`);
      const result = await response.json();
      if (!result.session) return;
      if (result.session.status === "completed") {
        $("download-last-session").href =
          `/api/sessions/${encodeURIComponent(result.session.session_id)}/report`;
        $("download-last-session").hidden = false;
      } else {
        renderSensorChecks(result.session.sensor_checks);
        startCountdown(result.session);
      }
    } catch (error) {
      console.error("Could not load monitoring session history:", error);
    }
  };

  const pathFor = (values, width, height, min, max) => {
    const span = max - min || 1;
    return values.map((value, index) => {
      const x = (index / Math.max(1, values.length - 1)) * width;
      const y = height - ((value - min) / span) * height;
      return `${index ? "L" : "M"}${x.toFixed(2)},${y.toFixed(2)}`;
    }).join(" ");
  };

  const setMetric = (field, value, status) => {
    const formatted = value === null || value === undefined || !Number.isFinite(Number(value))
      ? "--"
      : field === "temperature" ? Number(value).toFixed(1) : String(Math.round(Number(value)));
    $(`${field.replace("_", "-")}-value`).textContent = formatted;
    const statusElement = $(`${field.replace("_", "-")}-status`);
    statusElement.textContent = status;
    statusElement.className = `status-text ${formatted === "--" ? "" : "live"}`;
  };

  const updateClock = () => {
    const now = new Date();
    $("live-clock").textContent = now.toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
    $("live-date").textContent = now.toLocaleDateString([], {
      weekday: "short",
      month: "short",
      day: "numeric",
    });
  };

  const drawTrend = (readings, chart) => {
    const values = readings
      .map((reading) => reading[chart.field])
      .filter((value) => value !== null && value !== undefined && Number.isFinite(Number(value)))
      .map(Number)
      .slice(-120);
    const path = $(chart.path);
    const point = $(chart.point);
    if (!values.length) {
      path.setAttribute("d", "");
      point.setAttribute("visibility", "hidden");
      $(chart.max).textContent = "--";
      $(chart.min).textContent = "--";
      $(chart.status).textContent = "No live readings";
      return;
    }

    const minimum = Math.min(...values);
    const maximum = Math.max(...values);
    const padding = Math.max((maximum - minimum) * 0.15, 0.5);
    const low = chart.field === "temperature" ? minimum - padding : Math.max(0, minimum - padding);
    const high = maximum + padding;
    path.setAttribute("d", pathFor(values, 400, 125, low, high));
    $(chart.max).textContent = chart.field === "temperature"
      ? high.toFixed(1)
      : String(Math.ceil(high));
    $(chart.min).textContent = chart.field === "temperature"
      ? low.toFixed(1)
      : String(Math.floor(low));
    const latestY = 125 - ((values[values.length - 1] - low) / (high - low)) * 125;
    point.setAttribute("cx", "396");
    point.setAttribute("cy", latestY.toFixed(2));
    point.setAttribute("visibility", "visible");
    $(chart.status).textContent = `${values.length} live sample${values.length === 1 ? "" : "s"}`;
  };

  const renderDisconnected = (message) => {
    updateSessionAudio(false);
    $("data-mode").classList.remove("real-data");
    $("data-mode").innerHTML = "<span></span> DEVICE NOT CONNECTED";
    $("connection-pill").classList.remove("connected");
    $("connection-label").textContent = "Not connected";
    $("device-alert").textContent = message;
    $("device-alert").className = "device-alert is-offline";
    $("device-alert").hidden = false;
    for (const field of ["heart_rate", "spo2", "temperature"]) {
      setMetric(field, null, "No live reading");
    }
    for (const chart of chartFields) {
      $(chart.path).setAttribute("d", "");
      $(chart.point).setAttribute("visibility", "hidden");
      $(chart.max).textContent = "--";
      $(chart.min).textContent = "--";
      $(chart.status).textContent = "No live readings";
    }
  };

  const refresh = async () => {
    const controller = new AbortController();
    const requestTimeout = window.setTimeout(() => controller.abort(), 2000);
    try {
      const params = new URLSearchParams({ patient_id: patientId });
      const response = await fetch(`/api/readings?${params}`, {
        headers: { Accept: "application/json" },
        signal: controller.signal,
      });
      if (!response.ok) throw new Error(`Reading request failed (${response.status})`);
      const result = await response.json();
      const readings = result.readings || [];
      const latest = result.latest;
      const ageMs = latest ? Date.now() - new Date(latest.timestamp).getTime() : Infinity;
      const connected = ageMs >= 0 && ageMs < 5000;
      if (!connected) {
        updateSessionAudio(false);
        renderDisconnected(
          "Monitoring device is not connected. Check its Wi-Fi and server connection.",
        );
        return;
      }

      $("data-mode").classList.add("real-data");
      $("data-mode").innerHTML = "<span></span> LIVE DEVICE DATA";
      $("connection-pill").classList.add("connected");
      $("connection-label").textContent = "Receiving data";
      updateSessionAudio(
        latest.finger === true &&
        Number(latest.heart_rate) > 0 &&
        Number(latest.spo2) > 0 &&
        latest.temperature !== null,
        latest.finger,
      );
      $("device-alert").hidden = latest.finger === true;
      if (latest.finger === true) {
        $("device-alert").textContent = "";
      } else {
        $("device-alert").className = "device-alert is-info";
        $("device-alert").textContent =
          "Monitoring device connected. Place a finger on the sensor for heart-rate and SpO₂ readings.";
      }

      setMetric(
        "heart_rate",
        latest.heart_rate,
        latest.finger === false
          ? "Place finger on sensor"
          : latest.heart_rate === null ? "No live reading" : "Live reading",
      );
      setMetric(
        "spo2",
        latest.spo2,
        latest.finger === false
          ? "Place finger on sensor"
          : latest.spo2 === null ? "No live reading" : "Live reading",
      );
      setMetric(
        "temperature",
        latest.temperature,
        latest.temperature === null ? "No live reading" : "Live reading",
      );
      chartFields.forEach((chart) => drawTrend(readings, chart));
    } catch (error) {
      renderDisconnected(
        "Unable to receive live readings. Check the monitoring server and device connection.",
      );
      console.error("Could not load patient readings:", error);
    } finally {
      window.clearTimeout(requestTimeout);
      window.setTimeout(refresh, 500);
    }
  };

  startButton.addEventListener("click", () => {
    sessionPhase = "verify";
    $("session-checks").hidden = true;
    renderSensorChecks(null);
    $("session-checks").hidden = true;
    $("verify-message").textContent = "Run a quick check before starting the session.";
    moveToStage("session-stage-check");
  });
  verifyButton.addEventListener("click", checkSensors);
  beginButton.addEventListener("click", beginSession);
  retrySaveButton.addEventListener("click", completeSession);
  newSessionButton.addEventListener("click", showStartStage);
  trendsToggle.addEventListener("click", () => {
    const expanded = $("dashboard-view").classList.toggle("show-trends");
    trendsToggle.setAttribute("aria-expanded", String(expanded));
    trendsToggle.textContent = expanded ? "Hide trends" : "View trends";
  });

  updateClock();
  moveToStage(currentStageId);
  loadLatestSession();
  refresh();
  window.addEventListener("resize", () => moveToStage(currentStageId));
  window.setInterval(updateClock, 1000);
})();

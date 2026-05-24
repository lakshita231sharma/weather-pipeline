"""
Weather Data Pipeline
- Fetches temperature data from Open-Meteo API every 10 minutes
- Detects anomalies: temperature > 35°C (heat alert) or < 0°C (freeze alert),
  or a sudden change of >5°C between consecutive readings
- Stores all readings and alerts in SQLite
- Fires webhook when an alert condition is triggered
"""

import os
import time
import logging
import sqlite3
import requests
from datetime import datetime
from apscheduler.schedulers.blocking import BlockingScheduler

# ── Configuration ────────────────────────────────────────────────────────────
LATITUDE        = float(os.getenv("LATITUDE",  "48.8566"))   # Paris by default
LONGITUDE       = float(os.getenv("LONGITUDE", "2.3522"))
HEAT_THRESHOLD  = float(os.getenv("HEAT_THRESHOLD",  "35.0"))  # °C
FREEZE_THRESHOLD= float(os.getenv("FREEZE_THRESHOLD", "0.0"))  # °C
SPIKE_DELTA     = float(os.getenv("SPIKE_DELTA", "5.0"))        # °C change
WEBHOOK_URL     = os.getenv("WEBHOOK_URL", "")
POLL_INTERVAL   = int(os.getenv("POLL_INTERVAL", "600"))        # seconds
DB_PATH         = os.getenv("DB_PATH", "/data/pipeline.db")

API_URL = (
    "https://api.open-meteo.com/v1/forecast"
    f"?latitude={LATITUDE}&longitude={LONGITUDE}"
    "&current_weather=true"
)

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

# ── Database ──────────────────────────────────────────────────────────────────

def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_conn() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS readings (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                fetched_at  TEXT    NOT NULL,
                temperature REAL    NOT NULL,
                windspeed   REAL,
                weathercode INTEGER
            );

            CREATE TABLE IF NOT EXISTS alerts (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                triggered_at TEXT   NOT NULL,
                alert_type   TEXT   NOT NULL,
                temperature  REAL   NOT NULL,
                message      TEXT   NOT NULL,
                webhook_sent INTEGER DEFAULT 0
            );
        """)
    log.info("Database initialised at %s", DB_PATH)


def save_reading(fetched_at: str, temperature: float, windspeed: float, weathercode: int):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO readings (fetched_at, temperature, windspeed, weathercode) VALUES (?,?,?,?)",
            (fetched_at, temperature, windspeed, weathercode),
        )


def save_alert(triggered_at: str, alert_type: str, temperature: float, message: str, sent: bool):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO alerts (triggered_at, alert_type, temperature, message, webhook_sent) VALUES (?,?,?,?,?)",
            (triggered_at, alert_type, temperature, message, int(sent)),
        )


def get_last_temperature() -> float | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT temperature FROM readings ORDER BY id DESC LIMIT 1"
        ).fetchone()
    return row["temperature"] if row else None

# ── Webhook ───────────────────────────────────────────────────────────────────

def send_webhook(payload: dict) -> bool:
    if not WEBHOOK_URL:
        log.warning("WEBHOOK_URL not set — skipping webhook send")
        return False
    try:
        resp = requests.post(WEBHOOK_URL, json=payload, timeout=10)
        resp.raise_for_status()
        log.info("Webhook delivered → HTTP %s", resp.status_code)
        return True
    except Exception as exc:
        log.error("Webhook failed: %s", exc)
        return False

# ── Condition detection ───────────────────────────────────────────────────────

def check_conditions(temperature: float, previous: float | None) -> list[dict]:
    """Return a (possibly empty) list of alert dicts."""
    alerts = []
    now = datetime.utcnow().isoformat()

    if temperature >= HEAT_THRESHOLD:
        alerts.append({
            "triggered_at": now,
            "alert_type":   "HEAT_ALERT",
            "temperature":  temperature,
            "message":      f"Temperature {temperature}°C exceeds heat threshold {HEAT_THRESHOLD}°C",
        })

    if temperature <= FREEZE_THRESHOLD:
        alerts.append({
            "triggered_at": now,
            "alert_type":   "FREEZE_ALERT",
            "temperature":  temperature,
            "message":      f"Temperature {temperature}°C is at or below freeze threshold {FREEZE_THRESHOLD}°C",
        })

    if previous is not None and abs(temperature - previous) >= SPIKE_DELTA:
        delta = temperature - previous
        alerts.append({
            "triggered_at": now,
            "alert_type":   "SPIKE_ALERT",
            "temperature":  temperature,
            "message":      f"Sudden temperature change of {delta:+.1f}°C detected (prev={previous}°C, now={temperature}°C)",
        })

    return alerts

# ── Core pipeline step ────────────────────────────────────────────────────────

def run_pipeline():
    log.info("▶ Pipeline tick started")

    # 1. Fetch
    try:
        resp = requests.get(API_URL, timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        log.error("Failed to fetch weather data: %s", exc)
        return

    cw          = data["current_weather"]
    temperature = cw["temperature"]
    windspeed   = cw.get("windspeed")
    weathercode = cw.get("weathercode")
    fetched_at  = datetime.utcnow().isoformat()

    log.info("Fetched → temp=%.1f°C  wind=%.1f km/h  code=%s",
             temperature, windspeed or 0, weathercode)

    # 2. Store reading
    previous = get_last_temperature()
    save_reading(fetched_at, temperature, windspeed, weathercode)

    # 3. Detect conditions
    triggered = check_conditions(temperature, previous)

    # 4. Alert
    for alert in triggered:
        log.warning("🚨 %s — %s", alert["alert_type"], alert["message"])
        payload = {
            "source":       "weather-pipeline",
            "alert_type":   alert["alert_type"],
            "temperature":  alert["temperature"],
            "message":      alert["message"],
            "triggered_at": alert["triggered_at"],
            "location":     {"latitude": LATITUDE, "longitude": LONGITUDE},
        }
        sent = send_webhook(payload)
        save_alert(
            alert["triggered_at"],
            alert["alert_type"],
            alert["temperature"],
            alert["message"],
            sent,
        )

    if not triggered:
        log.info("✓ No anomalies detected (temp=%.1f°C)", temperature)

    log.info("◀ Pipeline tick complete")

# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    log.info("=== Weather Pipeline starting ===")
    log.info("Location: %.4f, %.4f | Poll interval: %ds", LATITUDE, LONGITUDE, POLL_INTERVAL)
    log.info("Thresholds → heat=%.1f°C  freeze=%.1f°C  spike=±%.1f°C",
             HEAT_THRESHOLD, FREEZE_THRESHOLD, SPIKE_DELTA)

    init_db()

    # Run once immediately on startup
    run_pipeline()

    scheduler = BlockingScheduler(timezone="UTC")
    scheduler.add_job(run_pipeline, "interval", seconds=POLL_INTERVAL, id="weather_poll")
    log.info("Scheduler started — next run in %d seconds", POLL_INTERVAL)

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        log.info("Pipeline stopped.")


if __name__ == "__main__":
    main()

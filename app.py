import os
import sqlite3
from datetime import datetime, timezone, timedelta
from functools import wraps
from flask import (
    Flask, render_template, request, jsonify,
    redirect, url_for, session, flash
)
from werkzeug.security import generate_password_hash, check_password_hash
from google.cloud import bigquery

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-change-this-secret-key")

bq_client = bigquery.Client()

TABLE_ID = os.environ.get(
    "WEATHERNEXT_TABLE",
    "YOUR_PROJECT_ID.YOUR_DATASET_ID.weathernext_3_0_0_0p1deg"
)
DB_PATH = os.environ.get("SQLITE_DB_PATH", "users.db")
# Optional master reset code (set via env var on Cloud Run if you forget your password)
ADMIN_RESET_CODE = os.environ.get("RESET_CODE", "")


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL
            )
        """)
        # Seed default user scott / test123 if not already present
        conn.execute(
            "INSERT OR IGNORE INTO users (username, password_hash) VALUES (?, ?)",
            ("scott", generate_password_hash("test123")),
        )
        conn.commit()


init_db()


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user" not in session:
            if request.path.startswith("/api/"):
                return jsonify({"error": "Authentication required"}), 401
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        with get_db() as conn:
            user = conn.execute(
                "SELECT * FROM users WHERE username = ?", (username,)
            ).fetchone()

        if user and check_password_hash(user["password_hash"], password):
            session["user"] = user["username"]
            return redirect(url_for("index"))

        flash("Invalid username or password.", "error")

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("login"))


@app.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        current_or_code = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        if len(new_password) < 6:
            flash("New password must be at least 6 characters.", "error")
            return render_template("reset_password.html")

        if new_password != confirm_password:
            flash("New passwords do not match.", "error")
            return render_template("reset_password.html")

        with get_db() as conn:
            user = conn.execute(
                "SELECT * FROM users WHERE username = ?", (username,)
            ).fetchone()

            if not user:
                flash("User not found.", "error")
                return render_template("reset_password.html")

            valid_current = check_password_hash(user["password_hash"], current_or_code)
            valid_code = bool(ADMIN_RESET_CODE) and current_or_code == ADMIN_RESET_CODE

            if not (valid_current or valid_code):
                flash("Current password (or reset code) is incorrect.", "error")
                return render_template("reset_password.html")

            conn.execute(
                "UPDATE users SET password_hash = ? WHERE username = ?",
                (generate_password_hash(new_password), username),
            )
            conn.commit()

        flash("Password updated. Please sign in with your new password.", "success")
        session.clear()
        return redirect(url_for("login"))

    return render_template("reset_password.html")


@app.route("/")
@login_required
def index():
    return render_template("index.html", username=session["user"])


@app.route("/api/weather-stats")
@login_required
def weather_stats():
    lat = float(request.args.get("lat", 34.9854))   # Default: Monroe, NC
    lon = float(request.args.get("lon", -80.5495))
    hours = int(request.args.get("hours", 120))

    cutoff_time = (datetime.now(timezone.utc) - timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )

    query = f"""
        WITH latest_init AS (
            SELECT MAX(init_time) AS max_init
            FROM `{TABLE_ID}`
            WHERE init_time >= @cutoff_time
        ),
        nearest_grid AS (
            SELECT t.geography, t.forecast
            FROM `{TABLE_ID}` AS t
            JOIN latest_init ON t.init_time = latest_init.max_init
            WHERE t.init_time >= @cutoff_time
              AND ST_DWITHIN(t.geography, ST_GEOGPOINT(@lon, @lat), 50000)
            ORDER BY ST_DISTANCE(t.geography, ST_GEOGPOINT(@lon, @lat)) ASC
            LIMIT 1
        )
        SELECT
            FORMAT_TIMESTAMP('%Y-%m-%d %H:%M UTC', f.time) AS forecast_time,
            f.hours AS forecast_hour,
            ROUND(f.temperature_2m_mean - 273.15, 2) AS temp_mean_c,
            ROUND(f.temperature_2m_p10 - 273.15, 2) AS temp_p10_c,
            ROUND(f.temperature_2m_p90 - 273.15, 2) AS temp_p90_c,
            ROUND(f.wind_speed_10m_mean, 2) AS wind_speed_mps,
            ROUND(f.total_precipitation_1hr_mean * 1000, 2) AS precip_1hr_mm
        FROM nearest_grid, UNNEST(forecast) AS f
        WHERE f.hours <= @hours
        ORDER BY f.time ASC
    """

    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("lat", "FLOAT64", lat),
            bigquery.ScalarQueryParameter("lon", "FLOAT64", lon),
            bigquery.ScalarQueryParameter("hours", "INT64", hours),
            bigquery.ScalarQueryParameter("cutoff_time", "TIMESTAMP", cutoff_time),
        ]
    )

    try:
        query_job = bq_client.query(query, job_config=job_config)
        rows = list(query_job.result())
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    data = [dict(row) for row in rows]
    if not data:
        return jsonify({"error": "Query succeeded but returned 0 rows."}), 404

    temps = [r["temp_mean_c"] for r in data]
    summary = {
        "max_temp_c": max(temps),
        "min_temp_c": min(temps),
        "total_precip_mm": round(sum(r["precip_1hr_mm"] for r in data), 2),
        "peak_wind_mps": max(r["wind_speed_mps"] for r in data),
    }

    return jsonify({"summary": summary, "series": data})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), debug=True)
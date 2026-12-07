import os
from datetime import datetime, timezone, timedelta
from functools import wraps
from flask import (
    Flask, render_template, request, jsonify,
    redirect, url_for, session, flash
)
from werkzeug.security import generate_password_hash, check_password_hash
from google.cloud import bigquery, firestore
import math

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-change-this-secret-key")

bq_client = bigquery.Client()
from timezonefinder import TimezoneFinder

tf = TimezoneFinder()
db = firestore.Client()
users_ref = db.collection("users")

TABLE_ID = os.environ.get(
    "WEATHERNEXT_TABLE",
    "YOUR_PROJECT_ID.YOUR_DATASET_ID.weathernext_3_0_0_0p1deg"
)
ADMIN_RESET_CODE = os.environ.get("RESET_CODE", "")


def seed_default_user():
    """Create scott / test123 in Firestore if not already present."""
    scott_doc = users_ref.document("scott")
    if not scott_doc.get().exists:
        scott_doc.set({
            "username": "scott",
            "password_hash": generate_password_hash("test123"),
        })


seed_default_user()


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user" not in session:
            if request.path.startswith("/api/"):
                return jsonify({"error": "Authentication required"}), 401
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated

def wind_uv_to_dir(u, v):
    """Convert u/v wind components (m/s) to meteorological direction (from which wind blows)."""
    if u is None or v is None:
        return 0, "N"
    deg = (math.degrees(math.atan2(-u, -v)) + 360) % 360
    dirs = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    cardinal = dirs[int((deg + 22.5) // 45) % 8]
    return round(deg), cardinal


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        doc = users_ref.document(username).get()
        if doc.exists:
            user = doc.to_dict()
            if check_password_hash(user["password_hash"], password):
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

        doc_ref = users_ref.document(username)
        doc = doc_ref.get()

        if not doc.exists:
            flash("User not found.", "error")
            return render_template("reset_password.html")

        user = doc.to_dict()
        valid_current = check_password_hash(user["password_hash"], current_or_code)
        valid_code = bool(ADMIN_RESET_CODE) and current_or_code == ADMIN_RESET_CODE

        if not (valid_current or valid_code):
            flash("Current password (or reset code) is incorrect.", "error")
            return render_template("reset_password.html")

        doc_ref.update({"password_hash": generate_password_hash(new_password)})

        flash("Password updated. Please sign in with your new password.", "success")
        session.clear()
        return redirect(url_for("login"))

    return render_template("reset_password.html")

MAX_FAVORITES = 10


@app.route("/api/favorites", methods=["GET", "POST", "DELETE"])
@login_required
def manage_favorites():
    doc_ref = users_ref.document(session["user"])
    doc = doc_ref.get()
    favorites = doc.to_dict().get("favorites", []) if doc.exists else []

    if request.method == "GET":
        return jsonify({"favorites": favorites})

    body = request.get_json(silent=True) or {}

    if request.method == "POST":
        name = (body.get("name") or "").strip()
        try:
            lat = round(float(body.get("lat")), 4)
            lon = round(float(body.get("lon")), 4)
        except (TypeError, ValueError):
            return jsonify({"error": "Valid latitude and longitude are required."}), 400

        if not name:
            return jsonify({"error": "City name is required."}), 400

        if any(f["name"].lower() == name.lower() for f in favorites):
            return jsonify({"error": f"{name} is already in your favorites."}), 400

        if len(favorites) >= MAX_FAVORITES:
            return jsonify({"error": f"Maximum of {MAX_FAVORITES} favorite cities reached."}), 400

        favorites.append({"name": name, "lat": lat, "lon": lon})
        doc_ref.set({"favorites": favorites}, merge=True)
        return jsonify({"favorites": favorites})

    if request.method == "DELETE":
        name = (body.get("name") or "").strip()
        favorites = [f for f in favorites if f["name"].lower() != name.lower()]
        doc_ref.set({"favorites": favorites}, merge=True)
        return jsonify({"favorites": favorites})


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
                AND MOD(EXTRACT(HOUR FROM init_time AT TIME ZONE 'UTC'), 6) = 0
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
            FORMAT_TIMESTAMP('%Y-%m-%dT%H:%M:%SZ', f.time) AS forecast_time,
            f.hours AS forecast_hour,
            ROUND((f.temperature_2m_mean - 273.15) * 9 / 5 + 32, 2) AS temp_mean_f,
            ROUND((f.temperature_2m_p10 - 273.15) * 9 / 5 + 32, 2) AS temp_p10_f,
            ROUND((f.temperature_2m_p25 - 273.15) * 9 / 5 + 32, 2) AS temp_p25_f,
            ROUND((f.temperature_2m_p75 - 273.15) * 9 / 5 + 32, 2) AS temp_p75_f,
            ROUND((f.temperature_2m_p90 - 273.15) * 9 / 5 + 32, 2) AS temp_p90_f,
            ROUND(f.wind_speed_10m_mean * 2.23694, 2) AS wind_speed_mph,
            ROUND(f.wind_speed_10m_p90 * 2.23694, 2) AS wind_p90_mph,
            f.u_component_of_wind_10m_mean AS wind_u,
            f.v_component_of_wind_10m_mean AS wind_v,
            ROUND(f.total_precipitation_1hr_mean * 39.3701, 3) AS precip_1hr_in,
            ROUND(f.total_precipitation_1hr_p90 * 39.3701, 3) AS precip_p90_in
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
    for r in data:
        deg, cardinal = wind_uv_to_dir(r.pop("wind_u", None), r.pop("wind_v", None))
        r["wind_dir_deg"] = deg
        r["wind_dir_cardinal"] = cardinal
        # Estimate precip % from 1-hr mean accumulation (0.10 in/hr -> 100%)
        precip = r.get("precip_1hr_in") or 0
        r["precip_prob_pct"] = 0 if precip < 0.002 else min(100, round((precip / 0.10) * 100))

    temps = [r["temp_mean_f"] for r in data]
    summary = {
        "max_temp_f": max(temps),
        "min_temp_f": min(temps),
        "total_precip_in": round(sum(r["precip_1hr_in"] for r in data), 2),
        "peak_wind_mph": max(r["wind_speed_mph"] for r in data),
    }

    tz_name = tf.timezone_at(lng=lon, lat=lat) or "UTC"

    return jsonify({
        "summary": summary,
        "series": data,
        "timezone": tz_name
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), debug=True)
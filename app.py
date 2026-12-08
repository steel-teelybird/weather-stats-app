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

    @app.route("/api/historical-weather")
    @login_required
    def historical_weather():
        lat = float(request.args.get("lat", 34.9854))
        lon = float(request.args.get("lon", -80.5495))

        today_utc = datetime.now(timezone.utc).date()
        end_year = str(today_utc.year)
        recent_start_year = str((today_utc - timedelta(days=40)).year)
        baseline_start_year = str(today_utc.year - 10)
        baseline_end_year = str(today_utc.year - 1)

        query = """
            WITH recent_station_activity AS (
                SELECT
                    stn,
                    wban,
                    COUNT(*) AS recent_days
                FROM `bigquery-public-data.noaa_gsod.gsod*`
                WHERE _TABLE_SUFFIX BETWEEN @recent_start_year AND @end_year
                AND date >= DATE_SUB(@as_of_date, INTERVAL 35 DAY)
                AND temp != 9999.9
                GROUP BY stn, wban
                HAVING recent_days >= 15
            ),
            nearest_station AS (
                SELECT
                    s.usaf,
                    s.wban,
                    s.name AS station_name,
                    s.state,
                    s.country,
                    ROUND(
                        ST_DISTANCE(ST_GEOGPOINT(s.lon, s.lat), ST_GEOGPOINT(@lon, @lat)) * 0.000621371,
                        1
                    ) AS distance_miles
                FROM `bigquery-public-data.noaa_gsod.stations` AS s
                JOIN recent_station_activity AS r
                ON s.usaf = r.stn AND s.wban = r.wban
                WHERE s.lat IS NOT NULL AND s.lon IS NOT NULL
                AND s.lat != 0 AND s.lon != 0
                AND ST_DWITHIN(ST_GEOGPOINT(s.lon, s.lat), ST_GEOGPOINT(@lon, @lat), 100000)
                ORDER BY ST_DISTANCE(ST_GEOGPOINT(s.lon, s.lat), ST_GEOGPOINT(@lon, @lat)) ASC
                LIMIT 1
            ),
            actual_30d AS (
                SELECT
                    g.date,
                    FORMAT_DATE('%m-%d', g.date) AS mm_dd,
                    ROUND(NULLIF(g.temp, 9999.9), 1) AS actual_temp_f,
                    ROUND(NULLIF(g.max, 9999.9), 1) AS actual_max_f,
                    ROUND(NULLIF(g.min, 9999.9), 1) AS actual_min_f,
                    ROUND(IF(g.prcp = 99.99, 0.0, g.prcp), 2) AS actual_precip_in,
                    ROUND(
                        IF(SAFE_CAST(g.wdsp AS FLOAT64) >= 999.0, NULL, SAFE_CAST(g.wdsp AS FLOAT64) * 1.15078),
                        1
                    ) AS actual_wind_mph,
                    ROUND(
                        IF(SAFE_CAST(g.mxpsd AS FLOAT64) >= 999.0, NULL, SAFE_CAST(g.mxpsd AS FLOAT64) * 1.15078),
                        1
                    ) AS actual_max_wind_mph
                FROM `bigquery-public-data.noaa_gsod.gsod*` AS g
                JOIN nearest_station AS ns
                ON g.stn = ns.usaf AND g.wban = ns.wban
                WHERE g._TABLE_SUFFIX BETWEEN @recent_start_year AND @end_year
                AND g.date <= @as_of_date
                AND g.date >= DATE_SUB(@as_of_date, INTERVAL 35 DAY)
                ORDER BY g.date DESC
                LIMIT 30
            ),
            expected_normals AS (
                SELECT
                    FORMAT_DATE('%m-%d', g.date) AS mm_dd,
                    ROUND(AVG(NULLIF(g.temp, 9999.9)), 1) AS expected_temp_f,
                    ROUND(AVG(NULLIF(g.max, 9999.9)), 1) AS expected_max_f,
                    ROUND(AVG(NULLIF(g.min, 9999.9)), 1) AS expected_min_f,
                    ROUND(AVG(IF(g.prcp = 99.99, NULL, g.prcp)), 2) AS expected_precip_in,
                    ROUND(
                        AVG(IF(SAFE_CAST(g.wdsp AS FLOAT64) >= 999.0, NULL, SAFE_CAST(g.wdsp AS FLOAT64) * 1.15078)),
                        1
                    ) AS expected_wind_mph
                FROM `bigquery-public-data.noaa_gsod.gsod*` AS g
                JOIN nearest_station AS ns
                ON g.stn = ns.usaf AND g.wban = ns.wban
                WHERE g._TABLE_SUFFIX BETWEEN @baseline_start_year AND @baseline_end_year
                AND FORMAT_DATE('%m-%d', g.date) IN (SELECT mm_dd FROM actual_30d)
                GROUP BY mm_dd
            )
            SELECT
                FORMAT_DATE('%Y-%m-%d', a.date) AS obs_date,
                a.actual_temp_f,
                a.actual_max_f,
                a.actual_min_f,
                a.actual_precip_in,
                a.actual_wind_mph,
                a.actual_max_wind_mph,
                e.expected_temp_f,
                e.expected_max_f,
                e.expected_min_f,
                e.expected_precip_in,
                e.expected_wind_mph,
                ns.station_name,
                ns.state,
                ns.country,
                ns.distance_miles
            FROM actual_30d AS a
            LEFT JOIN expected_normals AS e USING (mm_dd)
            CROSS JOIN nearest_station AS ns
            ORDER BY a.date ASC
        """

        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("lat", "FLOAT64", lat),
                bigquery.ScalarQueryParameter("lon", "FLOAT64", lon),
                bigquery.ScalarQueryParameter("as_of_date", "DATE", today_utc),
                bigquery.ScalarQueryParameter("recent_start_year", "STRING", recent_start_year),
                bigquery.ScalarQueryParameter("end_year", "STRING", end_year),
                bigquery.ScalarQueryParameter("baseline_start_year", "STRING", baseline_start_year),
                bigquery.ScalarQueryParameter("baseline_end_year", "STRING", baseline_end_year),
            ]
        )

        try:
            rows = list(bq_client.query(query, job_config=job_config, location="US").result())
        except Exception as e:
            return jsonify({"error": str(e)}), 500

        data = [dict(row) for row in rows]
        if not data:
            return jsonify({"error": "No active NOAA GSOD station found within 100 km."}), 404

        def safe_avg(vals):
            clean = [v for v in vals if v is not None]
            return round(sum(clean) / len(clean), 1) if clean else None

        actual_avg_temp = safe_avg([r["actual_temp_f"] for r in data])
        expected_avg_temp = safe_avg([r["expected_temp_f"] for r in data])

        actual_total_precip = round(sum((r["actual_precip_in"] or 0.0) for r in data), 2)
        expected_total_precip = round(sum((r["expected_precip_in"] or 0.0) for r in data), 2)

        actual_avg_wind = safe_avg([r["actual_wind_mph"] for r in data])
        expected_avg_wind = safe_avg([r["expected_wind_mph"] for r in data])

        station = {
            "name": data[0]["station_name"],
            "state": data[0]["state"],
            "country": data[0]["country"],
            "distance_miles": data[0]["distance_miles"],
            "days_count": len(data),
        }

        comparison = {
            "actual_avg_temp_f": actual_avg_temp,
            "expected_avg_temp_f": expected_avg_temp,
            "temp_diff_f": round(actual_avg_temp - expected_avg_temp, 1)
                if actual_avg_temp is not None and expected_avg_temp is not None else None,
            "actual_total_precip_in": actual_total_precip,
            "expected_total_precip_in": expected_total_precip,
            "precip_diff_in": round(actual_total_precip - expected_total_precip, 2),
            "actual_avg_wind_mph": actual_avg_wind,
            "expected_avg_wind_mph": expected_avg_wind,
            "wind_diff_mph": round(actual_avg_wind - expected_avg_wind, 1)
                if actual_avg_wind is not None and expected_avg_wind is not None else None,
        }

        return jsonify({
            "station": station,
            "comparison": comparison,
            "series": data,
        })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), debug=True)
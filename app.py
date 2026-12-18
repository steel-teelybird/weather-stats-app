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
import json
import urllib.parse
import urllib.request
from google import genai
from google.genai import types
import re
import urllib.error



app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-change-this-secret-key")

bq_client = bigquery.Client()
genai_client = genai.Client()
from timezonefinder import TimezoneFinder

tf = TimezoneFinder()
db = firestore.Client()
users_ref = db.collection("users")

TABLE_ID = os.environ.get(
    "WEATHERNEXT_TABLE",
    "YOUR_PROJECT_ID.YOUR_DATASET_ID.weathernext_3_0_0_0p1deg"
)
ADMIN_RESET_CODE = os.environ.get("RESET_CODE", "")

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")




DEFAULT_ROLES = ["user", "admin"]


def normalize_role(role_str):
    """Sanitize role names (e.g. 'Power User' -> 'power_user')."""
    cleaned = re.sub(r"[^a-z0-9_-]", "_", (role_str or "").strip().lower())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned


def seed_default_user():
    """Ensure scott exists and has the admin role without overwriting his password/favorites."""
    scott_ref = users_ref.document("scott")
    scott_doc = scott_ref.get()
    if not scott_doc.exists:
        scott_ref.set({
            "username": "scott",
            "password_hash": generate_password_hash("test123"),
            "role": "admin",
        })
    else:
        data = scott_doc.to_dict() or {}
        if data.get("role") != "admin":
            scott_ref.set({"role": "admin"}, merge=True)


seed_default_user()


def get_current_user_doc():
    """Fetch the logged-in user's Firestore record so role changes apply immediately."""
    username = session.get("user")
    if not username:
        return None
    doc = users_ref.document(username).get()
    if not doc.exists:
        return None
    data = doc.to_dict() or {}
    data.setdefault("username", username)
    data.setdefault("role", "admin" if username == "scott" else "user")
    return data


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user" not in session:
            if request.path.startswith("/api/"):
                return jsonify({"error": "Authentication required"}), 401
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        user_data = get_current_user_doc()
        if not user_data:
            session.clear()
            return redirect(url_for("login"))
        if user_data.get("role") != "admin":
            if request.path.startswith("/api/"):
                return jsonify({"error": "Admin privileges required"}), 403
            flash("Admin privileges are required to access that page.", "error")
            return redirect(url_for("index"))
        return f(*args, **kwargs)
    return decorated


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

def calc_rh_pct(temp_f, dewpoint_f):
    """Calculate relative humidity (0-100%) from temp and dew point in °F."""
    if temp_f is None or dewpoint_f is None:
        return None
    t_c = (temp_f - 32.0) * 5.0 / 9.0
    td_c = (dewpoint_f - 32.0) * 5.0 / 9.0
    rh = 100.0 * math.exp((17.625 * td_c) / (243.04 + td_c)) / math.exp((17.625 * t_c) / (243.04 + t_c))
    return min(100, max(0, round(rh)))

def estimate_severe_prob_pct(wind_mean, wind_p90, precip_mean, precip_p90, temp_f):
    """Estimate hourly severe weather risk (0-100%) from WeatherNext 3 ensemble stats."""
    w_mean = wind_mean or 0.0
    w_p90 = wind_p90 or w_mean
    p_mean = precip_mean or 0.0
    p_p90 = precip_p90 or p_mean

    # Wind risk: ramps from 25 mph (p90) toward NWS severe threshold (58 mph)
    wind_risk = 0.0
    if w_p90 >= 25.0:
        wind_risk = min(1.0, (w_p90 - 25.0) / 33.0)
    if w_mean >= 35.0:
        wind_risk = max(wind_risk, min(1.0, (w_mean - 20.0) / 25.0))

    # Heavy rain / flash-flood rate risk: ramps from 0.20 in/hr (p90) to 1.00 in/hr
    rain_risk = 0.0
    if p_p90 >= 0.20:
        rain_risk = min(1.0, (p_p90 - 0.20) / 0.80)
    if p_mean >= 0.35:
        rain_risk = max(rain_risk, min(1.0, p_mean / 0.85))

    # Combine wind and heavy-rain probabilities
    combined = 1.0 - (1.0 - wind_risk * 0.85) * (1.0 - rain_risk * 0.80)

    # Storm-combo boost: gusty heavy rain, or wintry wind + freezing precip
    if w_p90 >= 25.0 and p_p90 >= 0.25:
        combined += 0.15
    elif temp_f is not None and temp_f <= 32.0 and w_p90 >= 25.0 and p_p90 >= 0.15:
        combined += 0.15

    return min(100, max(0, round(combined * 100)))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        doc = users_ref.document(username).get()
        if doc.exists:
            user = doc.to_dict() or {}
            if check_password_hash(user["password_hash"], password):
                role = user.get("role", "admin" if username == "scott" else "user")
                session["user"] = user["username"]
                session["role"] = role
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
    user_data = get_current_user_doc()
    is_admin = bool(user_data and user_data.get("role") == "admin")
    return render_template(
        "index.html",
        username=session["user"],
        is_admin=is_admin,
        user_role=user_data.get("role", "user") if user_data else "user",
    )

def _active_location_context():
    """Pass optional city/lat/lon query params cleanly to sub-pages."""
    return {
        "username": session.get("username"),
        "role": session.get("role"),
        "initial_city": request.args.get("city", ""),
        "initial_lat": request.args.get("lat", ""),
        "initial_lon": request.args.get("lon", ""),
    }

@app.route("/forecast/6-hour")
@login_required
def forecast_6hr_page():
    return render_template("forecast_6hr.html", **_active_location_context())

@app.route("/forecast/5-day")
@login_required
def forecast_5day_page():
    return render_template("forecast_5day.html", **_active_location_context())

@app.route("/history/30-day")
@login_required
def history_30day_page():
    return render_template("history_30day.html", **_active_location_context())

@app.route("/notebook")
@login_required
def notebook_page():
    return render_template("notebook.html", **_active_location_context())

@app.route("/observations")
@login_required
def observations_page():
    return render_template("observations.html", **_active_location_context())

@app.route("/admin", methods=["GET", "POST"])
@login_required
@admin_required
def admin_panel():
    if request.method == "POST":
        new_username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")
        selected_role = request.form.get("role", "user")
        custom_role = request.form.get("custom_role", "")

        role = normalize_role(custom_role if selected_role == "__custom__" else selected_role)

        if not re.match(r"^[A-Za-z0-9_.-]{2,32}$", new_username):
            flash("Username must be 2–32 characters (letters, numbers, ., _, -).", "error")
            return redirect(url_for("admin_panel"))

        if len(password) < 6:
            flash("Password must be at least 6 characters.", "error")
            return redirect(url_for("admin_panel"))

        if password != confirm_password:
            flash("Passwords do not match.", "error")
            return redirect(url_for("admin_panel"))

        if not role:
            flash("Please choose a valid user role.", "error")
            return redirect(url_for("admin_panel"))

        doc_ref = users_ref.document(new_username)
        if doc_ref.get().exists:
            flash(f"User '{new_username}' already exists.", "error")
            return redirect(url_for("admin_panel"))

        doc_ref.set({
            "username": new_username,
            "password_hash": generate_password_hash(password),
            "role": role,
            "favorites": [],
            "created_at": datetime.now(timezone.utc).isoformat(),
            "created_by": session["user"],
        })

        flash(f"Created {role} account '{new_username}'.", "success")
        return redirect(url_for("admin_panel"))

    # Load all users and collect all known roles (default + any custom roles in use)
    users = []
    discovered_roles = set(DEFAULT_ROLES)

    for doc in users_ref.stream():
        data = doc.to_dict() or {}
        uname = data.get("username", doc.id)
        urole = data.get("role", "admin" if uname == "scott" else "user")
        discovered_roles.add(urole)
        users.append({
            "username": uname,
            "role": urole,
            "favorites_count": len(data.get("favorites", [])),
            "created_at": (data.get("created_at") or "")[:10],
        })

    users.sort(key=lambda u: (0 if u["role"] == "admin" else 1, u["username"].lower()))
    available_roles = DEFAULT_ROLES + sorted(r for r in discovered_roles if r not in DEFAULT_ROLES)

    return render_template(
        "admin.html",
        username=session["user"],
        users=users,
        available_roles=available_roles,
    )


@app.route("/admin/update-role", methods=["POST"])
@login_required
@admin_required
def admin_update_role():
    target_user = request.form.get("username", "").strip()
    new_role = normalize_role(request.form.get("role", ""))

    if target_user == "scott" and new_role != "admin":
        flash("Primary admin 'scott' cannot be demoted.", "error")
        return redirect(url_for("admin_panel"))

    if not target_user or not new_role:
        flash("Invalid user or role.", "error")
        return redirect(url_for("admin_panel"))

    doc_ref = users_ref.document(target_user)
    if not doc_ref.get().exists:
        flash("User not found.", "error")
        return redirect(url_for("admin_panel"))

    doc_ref.set({"role": new_role}, merge=True)
    flash(f"Updated '{target_user}' role to '{new_role}'.", "success")
    return redirect(url_for("admin_panel"))


def _delete_user_notebook(username):
    for doc in _notebook_ref(username).stream():
        doc.reference.delete()


@app.route("/admin/delete-user", methods=["POST"])
@login_required
@admin_required
def admin_delete_user():
    target_user = request.form.get("username", "").strip()

    if target_user in ("scott", session.get("user")):
        flash("You cannot delete 'scott' or your own active account.", "error")
        return redirect(url_for("admin_panel"))

    for col_ref in (_notebook_ref(target_user), _observations_ref(target_user)):
        for doc in col_ref.stream():
            doc.reference.delete()

    users_ref.document(target_user).delete()
    flash(f"Deleted user '{target_user}' and their saved data.", "success")
    return redirect(url_for("admin_panel"))

@app.route("/admin/users/<target_user>", methods=["GET"])
@login_required
@admin_required
def admin_edit_user(target_user):
    doc = users_ref.document(target_user).get()
    if not doc.exists:
        flash(f"User '{target_user}' not found.", "error")
        return redirect(url_for("admin_panel"))

    user_data = doc.to_dict() or {}
    user_data.setdefault("username", target_user)
    user_data.setdefault("role", "admin" if target_user == "scott" else "user")
    favorites = user_data.get("favorites", [])

    # Collect available roles
    discovered_roles = set(DEFAULT_ROLES)
    for udoc in users_ref.stream():
        ud = udoc.to_dict() or {}
        if ud.get("role"):
            discovered_roles.add(ud["role"])
    available_roles = DEFAULT_ROLES + sorted(r for r in discovered_roles if r not in DEFAULT_ROLES)

    # Load user's notebook entries
    notebook_entries = []
    query = (
        _notebook_ref(target_user)
        .order_by("created_at", direction=firestore.Query.DESCENDING)
        .limit(100)
    )
    for ndoc in query.stream():
        item = ndoc.to_dict() or {}
        item["id"] = ndoc.id
        notebook_entries.append(item)

    return render_template(
        "admin_edit_user.html",
        username=session["user"],
        target=user_data,
        favorites=favorites,
        notebook_entries=notebook_entries,
        available_roles=available_roles,
    )


@app.route("/admin/users/<target_user>/password", methods=["POST"])
@login_required
@admin_required
def admin_reset_user_password(target_user):
    new_password = request.form.get("new_password", "")
    confirm_password = request.form.get("confirm_password", "")

    if len(new_password) < 6:
        flash("New password must be at least 6 characters.", "error")
        return redirect(url_for("admin_edit_user", target_user=target_user))

    if new_password != confirm_password:
        flash("Passwords do not match.", "error")
        return redirect(url_for("admin_edit_user", target_user=target_user))

    doc_ref = users_ref.document(target_user)
    if not doc_ref.get().exists:
        flash("User not found.", "error")
        return redirect(url_for("admin_panel"))

    doc_ref.update({"password_hash": generate_password_hash(new_password)})
    flash(f"Updated password for '{target_user}'.", "success")
    return redirect(url_for("admin_edit_user", target_user=target_user))


@app.route("/admin/users/<target_user>/favorites/delete", methods=["POST"])
@login_required
@admin_required
def admin_delete_user_favorite(target_user):
    city_name = request.form.get("name", "").strip()
    clear_all = request.form.get("clear_all") == "1"

    doc_ref = users_ref.document(target_user)
    doc = doc_ref.get()
    if not doc.exists:
        flash("User not found.", "error")
        return redirect(url_for("admin_panel"))

    if clear_all:
        doc_ref.set({"favorites": []}, merge=True)
        flash(f"Cleared all favorites for '{target_user}'.", "success")
    else:
        favorites = (doc.to_dict() or {}).get("favorites", [])
        updated = [f for f in favorites if f.get("name", "").lower() != city_name.lower()]
        doc_ref.set({"favorites": updated}, merge=True)
        flash(f"Removed '{city_name}' from {target_user}'s favorites.", "success")

    return redirect(url_for("admin_edit_user", target_user=target_user))


@app.route("/admin/users/<target_user>/notebook/<entry_id>/update", methods=["POST"])
@login_required
@admin_required
def admin_update_user_notebook(target_user, entry_id):
    title = (request.form.get("title") or "").strip()[:140]
    notes = (request.form.get("notes") or "").strip()[:2000]

    ref = _notebook_ref(target_user).document(entry_id)
    if not ref.get().exists:
        flash("Notebook entry not found.", "error")
        return redirect(url_for("admin_edit_user", target_user=target_user))

    ref.update({
        "title": title or "Untitled Weather Entry",
        "notes": notes,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })
    flash("Notebook entry updated.", "success")
    return redirect(url_for("admin_edit_user", target_user=target_user))


@app.route("/admin/users/<target_user>/notebook/<entry_id>/delete", methods=["POST"])
@login_required
@admin_required
def admin_delete_user_notebook(target_user, entry_id):
    _notebook_ref(target_user).document(entry_id).delete()
    flash("Notebook entry deleted.", "success")
    return redirect(url_for("admin_edit_user", target_user=target_user))


@app.route("/api/weather-stats")
@login_required
def weather_stats():
    lat = float(request.args.get("lat", 34.9854))   # Default: Monroe, NC
    lon = float(request.args.get("lon", -80.5495))
    hours = max(1, min(int(request.args.get("hours", 120)), 360))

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
            ROUND((f.dewpoint_temperature_2m_mean - 273.15) * 9 / 5 + 32, 2) AS dewpoint_f,
            ROUND(f.mean_sea_level_pressure_mean / 100.0, 1) AS pressure_mb,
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
        precip_p90 = r.get("precip_p90_in") or 0
        if precip >= 0.002:
            r["precip_prob_pct"] = min(100, round((precip / 0.10) * 100))
        elif precip_p90 >= 0.005:
            # At least 10% of ensemble members predict measurable rain
            r["precip_prob_pct"] = 10
        else:
            r["precip_prob_pct"] = 0

        r["severe_prob_pct"] = estimate_severe_prob_pct(
            r.get("wind_speed_mph"),
            r.get("wind_p90_mph"),
            precip,
            precip_p90,
            r.get("temp_mean_f"),
        )

        r["rh_pct"] = calc_rh_pct(r.get("temp_mean_f"), r.get("dewpoint_f"))

    rh_vals = [r["rh_pct"] for r in data if r.get("rh_pct") is not None]
    press_vals = [r["pressure_mb"] for r in data if r.get("pressure_mb") is not None]

    temps = [r["temp_mean_f"] for r in data]
    summary = {
        "max_temp_f": max(temps),
        "min_temp_f": min(temps),
        "total_precip_in": round(sum(r["precip_1hr_in"] for r in data), 2),
        "max_precip_prob_pct": max((r["precip_prob_pct"] for r in data), default=0),
        "peak_wind_mph": max(r["wind_speed_mph"] for r in data),
        "severe_weather_pct": max((r["severe_prob_pct"] for r in data), default=0),
        "avg_rh_pct": round(sum(rh_vals) / len(rh_vals)) if rh_vals else None,
        "avg_pressure_mb": round(sum(press_vals) / len(press_vals), 1) if press_vals else None,
    }
    tz_name = tf.timezone_at(lng=lon, lat=lat) or "UTC"

    return jsonify({
        "summary": summary,
        "series": data,
        "timezone": tz_name
    })

NWS_USER_AGENT = os.environ.get(
    "NWS_USER_AGENT",
    "StratusWeatherDashboard/1.0 (personal-use)"
)

SEVERITY_RANK = {
    "Extreme": 0,
    "Severe": 1,
    "Moderate": 2,
    "Minor": 3,
    "Unknown": 4,
}

PIN_STATUS_RANK = {
    "direct_hit": 0,
    "county_wide": 1,
    "nearby_county": 2,
}


def _point_in_ring(lon, lat, ring):
    inside = False
    n = len(ring)
    if n < 3:
        return False
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > lat) != (yj > lat)) and (
            lon < (xj - xi) * (lat - yi) / (yj - yi) + xi
        ):
            inside = not inside
        j = i
    return inside


def _point_in_geojson(lon, lat, geometry):
    if not geometry or not isinstance(geometry, dict):
        return None
    gtype = geometry.get("type")
    coords = geometry.get("coordinates") or []

    def _in_polygon(poly_coords):
        if not poly_coords or not _point_in_ring(lon, lat, poly_coords[0]):
            return False
        for hole in poly_coords[1:]:
            if _point_in_ring(lon, lat, hole):
                return False
        return True

    if gtype == "Polygon":
        return _in_polygon(coords)
    if gtype == "MultiPolygon":
        return any(_in_polygon(poly) for poly in coords)
    return None

def fetch_nws_alerts(lat=None, lon=None, state_code="", include_geometry=True):
    """Fetch active NWS alerts by U.S. county (from lat/lon) OR 2-letter state code."""
    state = (state_code or "").strip().upper()
    if state:
        url = f"https://api.weather.gov/alerts/active?area={urllib.parse.quote(state)}&status=actual"
    else:
        county_id = get_nws_county_zone(lat, lon)
        if county_id:
            url = f"https://api.weather.gov/alerts/active?zone={urllib.parse.quote(county_id)}&status=actual"
        else:
            url = (
                f"https://api.weather.gov/alerts/active"
                f"?point={float(lat):.4f},{float(lon):.4f}&status=actual"
            )

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": NWS_USER_AGENT,
            "Accept": "application/geo+json",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (400, 404):
            return {"alerts": [], "coverage": "outside_us", "status_code": 200}
        return {"error": f"NWS API error ({e.code})", "alerts": [], "status_code": 502}
    except Exception as e:
        return {"error": str(e), "alerts": [], "status_code": 502}

    alerts = []
    for feat in payload.get("features") or []:
        props = feat.get("properties") or {}
        if props.get("messageType") == "Cancel":
            continue        

        geom = feat.get("geometry")
        pin_status = None
        if not state and lat is not None and lon is not None:
            inside = _point_in_geojson(float(lon), float(lat), geom)
            if inside is True:
                pin_status = "direct_hit"
            elif inside is False:
                pin_status = "nearby_county"
            else:
                # No storm polygon (e.g., whole-county Watch or Advisory)
                pin_status = "county_wide"

        item = {
            "id": feat.get("id") or props.get("id"),
            "event": props.get("event") or "Weather Alert",
            "severity": props.get("severity") or "Unknown",
            "urgency": props.get("urgency") or "Unknown",
            "certainty": props.get("certainty") or "Unknown",
            "pin_status": pin_status,
            "headline": props.get("headline") or "",
            "description": props.get("description") or "",
            "instruction": props.get("instruction") or "",
            "area_desc": props.get("areaDesc") or "",
            "sender_name": props.get("senderName") or "National Weather Service",
            "effective": props.get("effective"),
            "onset": props.get("onset"),
            "expires": props.get("expires"),
            "ends": props.get("ends"),
        }
        if include_geometry:
            item["geometry"] = geom
        alerts.append(item)

    alerts.sort(key=lambda a: (
        SEVERITY_RANK.get(a["severity"], 99),
        PIN_STATUS_RANK.get(a.get("pin_status"), 99),
    ))

    return {
        "alerts": alerts,
        "coverage": "us",
        "updated": payload.get("updated"),
        "status_code": 200,
    }

_COUNTY_ZONE_CACHE = {}


def get_nws_county_zone(lat, lon):
    """Resolve a U.S. lat/lon to its NWS County UGC (e.g., 'NCC179')."""
    key = (round(float(lat), 3), round(float(lon), 3))
    if key in _COUNTY_ZONE_CACHE:
        return _COUNTY_ZONE_CACHE[key]

    url = f"https://api.weather.gov/points/{float(lat):.4f},{float(lon):.4f}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": NWS_USER_AGENT,
            "Accept": "application/geo+json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        county_url = (data.get("properties") or {}).get("county") or ""
        county_id = county_url.rstrip("/").split("/")[-1] if county_url else None
        _COUNTY_ZONE_CACHE[key] = county_id
        return county_id
    except Exception:
        return None


@app.route("/api/alerts")
@login_required
def live_alerts():
    lat = float(request.args.get("lat", 34.9854))
    lon = float(request.args.get("lon", -80.5495))
    result = fetch_nws_alerts(lat=lat, lon=lon, include_geometry=True)
    status = result.pop("status_code", 200)
    return jsonify(result), status

@app.route("/api/historical-weather")
@login_required
def historical_weather():
    lat = float(request.args.get("lat", 34.9854))
    lon = float(request.args.get("lon", -80.5495))

    # Open-Meteo archive finalizes ~2 days behind real time; pull 30 complete days
    today_utc = datetime.now(timezone.utc).date()
    end_date = today_utc - timedelta(days=2)
    start_date = end_date - timedelta(days=29)

    om_url = (
        f"https://archive-api.open-meteo.com/v1/archive"
        f"?latitude={lat}&longitude={lon}"
        f"&start_date={start_date.isoformat()}&end_date={end_date.isoformat()}"
        f"&daily=temperature_2m_mean,temperature_2m_max,temperature_2m_min,"
        f"precipitation_sum,wind_speed_10m_mean,wind_speed_10m_max,"
        f"relative_humidity_2m_mean,pressure_msl_mean"
        f"&temperature_unit=fahrenheit&wind_speed_unit=mph&precipitation_unit=inch"
        f"&timezone=auto"
    )

    try:
        with urllib.request.urlopen(om_url, timeout=15) as resp:
            om_payload = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        return jsonify({"error": f"Failed to fetch 2026 actuals from Open-Meteo: {e}"}), 502

    daily = om_payload.get("daily") or {}
    dates = daily.get("time") or []
    if not dates:
        return jsonify({"error": "No 2026 historical data returned for this location."}), 404

    actual_by_date = []
    mm_dd_list = []
    for i, d_str in enumerate(dates):
        mm_dd = d_str[5:]  # "MM-DD"
        mm_dd_list.append(mm_dd)
        t_mean = daily.get("temperature_2m_mean", [None] * len(dates))[i]
        t_max = daily.get("temperature_2m_max", [None] * len(dates))[i]
        t_min = daily.get("temperature_2m_min", [None] * len(dates))[i]
        prcp = daily.get("precipitation_sum", [None] * len(dates))[i]
        w_mean = daily.get("wind_speed_10m_mean", [None] * len(dates))[i]
        w_max = daily.get("wind_speed_10m_max", [None] * len(dates))[i]
        rh_mean = daily.get("relative_humidity_2m_mean", [None] * len(dates))[i]
        press_mean = daily.get("pressure_msl_mean", [None] * len(dates))[i]

        actual_by_date.append({
            "obs_date": d_str,
            "mm_dd": mm_dd,
            "actual_temp_f": round(t_mean, 1) if t_mean is not None else None,
            "actual_max_f": round(t_max, 1) if t_max is not None else None,
            "actual_min_f": round(t_min, 1) if t_min is not None else None,
            "actual_precip_in": round(prcp, 2) if prcp is not None else 0.0,
            "actual_wind_mph": round(w_mean, 1) if w_mean is not None else None,
            "actual_max_wind_mph": round(w_max, 1) if w_max is not None else None,
            "actual_rh_pct": round(rh_mean) if rh_mean is not None else None,
            "actual_pressure_mb": round(press_mean, 1) if press_mean is not None else None,
        })

    # 10-year expected normals (2015–2024) from BigQuery NOAA GSOD
    query = """
        WITH candidate_stations AS (
            SELECT
                usaf,
                name AS station_name,
                state,
                country,
                ROUND(
                    ST_DISTANCE(ST_GEOGPOINT(lon, lat), ST_GEOGPOINT(@lon, @lat)) * 0.000621371,
                    1
                ) AS distance_miles,
                ST_DISTANCE(ST_GEOGPOINT(lon, lat), ST_GEOGPOINT(@lon, @lat)) AS distance_m
            FROM `bigquery-public-data.noaa_gsod.stations`
            WHERE lat IS NOT NULL AND lon IS NOT NULL
              AND lat != 0 AND lon != 0
              AND usaf != '999999'
              AND ST_DWITHIN(ST_GEOGPOINT(lon, lat), ST_GEOGPOINT(@lon, @lat), 100000)
        ),
        station_coverage AS (
            SELECT
                c.usaf,
                ANY_VALUE(c.station_name) AS station_name,
                ANY_VALUE(c.state) AS state,
                ANY_VALUE(c.country) AS country,
                MIN(c.distance_miles) AS distance_miles,
                MIN(c.distance_m) AS distance_m,
                COUNT(DISTINCT g.date) AS obs_days
            FROM candidate_stations AS c
            JOIN `bigquery-public-data.noaa_gsod.gsod*` AS g
              ON c.usaf = g.stn
            WHERE g._TABLE_SUFFIX BETWEEN '2015' AND '2024'
              AND g.temp != 9999.9
            GROUP BY c.usaf
            HAVING obs_days >= 1000
        ),
        nearest_station AS (
            SELECT *
            FROM station_coverage
            ORDER BY distance_m ASC
            LIMIT 1
        )
        SELECT
            FORMAT_DATE('%m-%d', g.date) AS mm_dd,
            ROUND(AVG(NULLIF(g.temp, 9999.9)), 1) AS expected_temp_f,
            ROUND(AVG(NULLIF(g.max, 9999.9)), 1) AS expected_max_f,
            ROUND(AVG(NULLIF(g.min, 9999.9)), 1) AS expected_min_f,
            ROUND(AVG(IF(g.prcp = 99.99, NULL, g.prcp)), 2) AS expected_precip_in,
            ROUND(
                AVG(IF(SAFE_CAST(g.wdsp AS FLOAT64) >= 999.0, NULL, SAFE_CAST(g.wdsp AS FLOAT64) * 1.15078)),
                1
            ) AS expected_wind_mph,
            ROUND(
                AVG(
                    IF(
                        g.temp < 9999.0 AND g.dewp < 9999.0,
                        LEAST(
                            100.0,
                            GREATEST(
                                0.0,
                                100.0
                                * EXP((17.625 * ((g.dewp - 32.0) * 5.0 / 9.0)) / (243.04 + ((g.dewp - 32.0) * 5.0 / 9.0)))
                                / EXP((17.625 * ((g.temp - 32.0) * 5.0 / 9.0)) / (243.04 + ((g.temp - 32.0) * 5.0 / 9.0)))
                            )
                        ),
                        NULL
                    )
                ),
                0
            ) AS expected_rh_pct,
            ROUND(
                AVG(IF(g.slp >= 9999.0 OR g.slp < 800.0, NULL, g.slp)),
                1
            ) AS expected_pressure_mb,
            ANY_VALUE(ns.station_name) AS station_name,
            ANY_VALUE(ns.state) AS state,
            ANY_VALUE(ns.country) AS country,
            ANY_VALUE(ns.distance_miles) AS distance_miles
        FROM `bigquery-public-data.noaa_gsod.gsod*` AS g
        JOIN nearest_station AS ns
          ON g.stn = ns.usaf
        WHERE g._TABLE_SUFFIX BETWEEN '2015' AND '2024'
          AND FORMAT_DATE('%m-%d', g.date) IN UNNEST(@mm_dd_list)
        GROUP BY mm_dd
    """

    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("lat", "FLOAT64", lat),
            bigquery.ScalarQueryParameter("lon", "FLOAT64", lon),
            bigquery.ArrayQueryParameter("mm_dd_list", "STRING", mm_dd_list),
        ]
    )

    normals_by_mmdd = {}
    station = {
        "name": "Open-Meteo (No NOAA baseline nearby)",
        "state": "",
        "country": "",
        "distance_miles": 0.0,
        "days_count": len(actual_by_date),
    }

    try:
        rows = list(bq_client.query(query, job_config=job_config, location="US").result())
        if rows:
            first = dict(rows[0])
            station = {
                "name": first["station_name"],
                "state": first["state"],
                "country": first["country"],
                "distance_miles": first["distance_miles"],
                "days_count": len(actual_by_date),
            }
            for r in rows:
                rd = dict(r)
                normals_by_mmdd[rd["mm_dd"]] = rd
    except Exception as e:
        return jsonify({"error": f"BigQuery baseline query failed: {e}"}), 500

    series = []
    for row in actual_by_date:
        exp = normals_by_mmdd.get(row["mm_dd"], {})
        series.append({
            "obs_date": row["obs_date"],
            "actual_temp_f": row["actual_temp_f"],
            "actual_max_f": row["actual_max_f"],
            "actual_min_f": row["actual_min_f"],
            "actual_precip_in": row["actual_precip_in"],
            "actual_wind_mph": row["actual_wind_mph"],
            "actual_max_wind_mph": row["actual_max_wind_mph"],
            "actual_rh_pct": row.get("actual_rh_pct"),
            "actual_pressure_mb": row.get("actual_pressure_mb"),
            "expected_temp_f": exp.get("expected_temp_f"),
            "expected_max_f": exp.get("expected_max_f"),
            "expected_min_f": exp.get("expected_min_f"),
            "expected_precip_in": exp.get("expected_precip_in"),
            "expected_wind_mph": exp.get("expected_wind_mph"),
            "expected_rh_pct": int(exp["expected_rh_pct"]) if exp.get("expected_rh_pct") is not None else None,
            "expected_pressure_mb": exp.get("expected_pressure_mb"),
        })
    def safe_avg(vals):
        clean = [v for v in vals if v is not None]
        return round(sum(clean) / len(clean), 1) if clean else None

    actual_avg_temp = safe_avg([r["actual_temp_f"] for r in series])
    expected_avg_temp = safe_avg([r["expected_temp_f"] for r in series])

    actual_total_precip = round(sum((r["actual_precip_in"] or 0.0) for r in series), 2)
    expected_total_precip = round(sum((r["expected_precip_in"] or 0.0) for r in series), 2)

    actual_avg_wind = safe_avg([r["actual_wind_mph"] for r in series])
    expected_avg_wind = safe_avg([r["expected_wind_mph"] for r in series])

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

    actual_avg_rh = safe_avg([r["actual_rh_pct"] for r in series])
    expected_avg_rh = safe_avg([r["expected_rh_pct"] for r in series])
    actual_avg_press = safe_avg([r["actual_pressure_mb"] for r in series])
    expected_avg_press = safe_avg([r["expected_pressure_mb"] for r in series])

    comparison.update({
        "actual_avg_rh_pct": round(actual_avg_rh) if actual_avg_rh is not None else None,
        "expected_avg_rh_pct": round(expected_avg_rh) if expected_avg_rh is not None else None,
        "rh_diff_pct": round(actual_avg_rh - expected_avg_rh)
            if actual_avg_rh is not None and expected_avg_rh is not None else None,
        "actual_avg_pressure_mb": actual_avg_press,
        "expected_avg_pressure_mb": expected_avg_press,
        "pressure_diff_mb": round(actual_avg_press - expected_avg_press, 1)
            if actual_avg_press is not None and expected_avg_press is not None else None,
    })

    return jsonify({
        "station": station,
        "comparison": comparison,
        "series": series,
    })

@app.route("/api/nl-search", methods=["POST"])
@login_required
def nl_search():
    body = request.get_json(silent=True) or {}
    user_query = (body.get("query") or "").strip()
    if not user_query:
        return jsonify({"error": "Please enter a question."}), 400

    current_city = body.get("current_city", "Monroe, NC")
    current_lat = body.get("current_lat", 34.9854)
    current_lon = body.get("current_lon", -80.5495)
    favorites = body.get("favorites") or []

    today_utc = datetime.now(timezone.utc).date()
    tool_trace = []

    # --- Tool 1: Geocode any city name ---
    def geocode_location(location_name: str) -> dict:
        """Resolve a city or place name into latitude, longitude, and display name."""
        encoded = urllib.parse.quote(location_name)
        url = f"https://geocoding-api.open-meteo.com/v1/search?name={encoded}&count=1&language=en&format=json"
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            results = data.get("results") or []
            if not results:
                return {"error": f"Could not find location '{location_name}'."}
            p = results[0]
            label = ", ".join(filter(None, [p.get("name"), p.get("admin1"), p.get("country")]))
            result = {
                "name": label,
                "lat": round(p["latitude"], 4),
                "lon": round(p["longitude"], 4),
            }
            tool_trace.append({"tool": "geocode", "label": f"Geocoded: {label}"})
            return result
        except Exception as e:
            return {"error": f"Geocoding failed: {e}"}

    # --- Tool 2: Query WeatherNext 3 Forecast (BigQuery, up to 15 days) ---
    def query_forecast_data(lat: float, lon: float, days: int = 5, location_label: str = "") -> dict:
        """
        Fetch WeatherNext 3 probabilistic forecast from BigQuery for a lat/lon.
        days: number of forecast days from now (1 to 15).
        Returns daily summaries (mean high/low, p10/p90 uncertainty range, total precip,
        p90 worst-case precip, peak wind) plus next-24h hourly highlights.
        """
        days = max(1, min(int(days), 15))
        hours = days * 24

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
                FORMAT_TIMESTAMP('%Y-%m-%d', f.time) AS forecast_date,
                ROUND(MAX((f.temperature_2m_mean - 273.15) * 9 / 5 + 32), 1) AS high_f,
                ROUND(MIN((f.temperature_2m_mean - 273.15) * 9 / 5 + 32), 1) AS low_f,
                ROUND(MIN((f.temperature_2m_p10 - 273.15) * 9 / 5 + 32), 1) AS low_p10_f,
                ROUND(MAX((f.temperature_2m_p90 - 273.15) * 9 / 5 + 32), 1) AS high_p90_f,
                ROUND(SUM(f.total_precipitation_1hr_mean * 39.3701), 2) AS total_precip_in,
                ROUND(SUM(f.total_precipitation_1hr_p90 * 39.3701), 2) AS worst_case_precip_p90_in,
                ROUND(MAX(f.wind_speed_10m_mean * 2.23694), 1) AS peak_wind_mph,
                ROUND(MAX(f.wind_speed_10m_p90 * 2.23694), 1) AS worst_case_wind_p90_mph
            FROM nearest_grid, UNNEST(forecast) AS f
            WHERE f.hours <= @hours
            GROUP BY forecast_date
            ORDER BY forecast_date ASC
        """

        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("lat", "FLOAT64", float(lat)),
                bigquery.ScalarQueryParameter("lon", "FLOAT64", float(lon)),
                bigquery.ScalarQueryParameter("hours", "INT64", hours),
                bigquery.ScalarQueryParameter("cutoff_time", "TIMESTAMP", cutoff_time),
            ]
        )

        try:
            rows = [dict(r) for r in bq_client.query(query, job_config=job_config).result()]
        except Exception as e:
            return {"error": f"Forecast BigQuery error: {e}"}

        if not rows:
            return {"error": "No WeatherNext 3 forecast data found for these coordinates."}

        label = location_label or f"{lat}, {lon}"
        tool_trace.append({
            "tool": "forecast",
            "label": f"WeatherNext 3 Forecast ({label}, {days}d)",
            "rows": rows,
        })
        return {
            "dataset": "WeatherNext 3 (BigQuery)",
            "location": label,
            "daily_forecast": rows,
        }

    # --- Tool 3: Query Historical Actuals (Open-Meteo) + 10-Yr Normals (BigQuery NOAA GSOD) ---
    def query_historical_data(
        lat: float,
        lon: float,
        start_date: str,
        end_date: str,
        include_normals: bool = True,
        location_label: str = "",
    ) -> dict:
        """
        Fetch daily historical weather actuals (temp, precip, wind) for any date range
        (YYYY-MM-DD) up to 2 days ago, optionally compared against 10-year (2015-2024)
        NOAA GSOD normals from BigQuery. Max range: 366 days per call.
        """
        try:
            d_start = datetime.strptime(start_date, "%Y-%m-%d").date()
            d_end = datetime.strptime(end_date, "%Y-%m-%d").date()
        except ValueError:
            return {"error": "Dates must be in YYYY-MM-DD format."}

        max_end = today_utc - timedelta(days=2)
        if d_end > max_end:
            d_end = max_end
        if d_start > d_end:
            d_start = d_end - timedelta(days=29)
        if (d_end - d_start).days > 366:
            return {"error": "Please query 366 days or fewer per call."}

        om_url = (
            f"https://archive-api.open-meteo.com/v1/archive"
            f"?latitude={lat}&longitude={lon}"
            f"&start_date={d_start.isoformat()}&end_date={d_end.isoformat()}"
            f"&daily=temperature_2m_mean,temperature_2m_max,temperature_2m_min,"
            f"precipitation_sum,wind_speed_10m_mean,wind_speed_10m_max"
            f"&temperature_unit=fahrenheit&wind_speed_unit=mph&precipitation_unit=inch"
            f"&timezone=auto"
        )

        try:
            with urllib.request.urlopen(om_url, timeout=15) as resp:
                om_payload = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            return {"error": f"Open-Meteo archive error: {e}"}

        daily = om_payload.get("daily") or {}
        dates = daily.get("time") or []
        if not dates:
            return {"error": "No historical data returned for that range."}

        records = []
        mm_dd_set = set()
        for i, d_str in enumerate(dates):
            mm_dd = d_str[5:]
            mm_dd_set.add(mm_dd)
            records.append({
                "date": d_str,
                "mm_dd": mm_dd,
                "mean_f": daily.get("temperature_2m_mean", [None] * len(dates))[i],
                "max_f": daily.get("temperature_2m_max", [None] * len(dates))[i],
                "min_f": daily.get("temperature_2m_min", [None] * len(dates))[i],
                "precip_in": daily.get("precipitation_sum", [0.0] * len(dates))[i] or 0.0,
                "wind_mph": daily.get("wind_speed_10m_mean", [None] * len(dates))[i],
                "max_wind_mph": daily.get("wind_speed_10m_max", [None] * len(dates))[i],
            })

        def safe_avg(vals):
            clean = [v for v in vals if v is not None]
            return round(sum(clean) / len(clean), 1) if clean else None

        hottest = max((r for r in records if r["max_f"] is not None), key=lambda r: r["max_f"], default=None)
        coldest = min((r for r in records if r["min_f"] is not None), key=lambda r: r["min_f"], default=None)
        wettest = max(records, key=lambda r: r["precip_in"], default=None)
        windiest = max((r for r in records if r["max_wind_mph"] is not None), key=lambda r: r["max_wind_mph"], default=None)

        summary = {
            "start_date": d_start.isoformat(),
            "end_date": d_end.isoformat(),
            "days": len(records),
            "actual_avg_temp_f": safe_avg([r["mean_f"] for r in records]),
            "actual_total_precip_in": round(sum(r["precip_in"] for r in records), 2),
            "actual_avg_wind_mph": safe_avg([r["wind_mph"] for r in records]),
            "rainy_days_ge_0p05in": sum(1 for r in records if r["precip_in"] >= 0.05),
            "hottest_day": {"date": hottest["date"], "max_f": round(hottest["max_f"], 1)} if hottest else None,
            "coldest_day": {"date": coldest["date"], "min_f": round(coldest["min_f"], 1)} if coldest else None,
            "wettest_day": {"date": wettest["date"], "precip_in": round(wettest["precip_in"], 2)} if wettest else None,
            "windiest_day": {"date": windiest["date"], "max_wind_mph": round(windiest["max_wind_mph"], 1)} if windiest else None,
        }

        # Optional 10-year NOAA GSOD normals comparison from BigQuery
        normals_info = None
        if include_normals:
            bq_query = """
                WITH candidate_stations AS (
                    SELECT usaf, name AS station_name,
                           ST_DISTANCE(ST_GEOGPOINT(lon, lat), ST_GEOGPOINT(@lon, @lat)) AS dist_m
                    FROM `bigquery-public-data.noaa_gsod.stations`
                    WHERE lat IS NOT NULL AND lon IS NOT NULL
                      AND lat != 0 AND lon != 0 AND usaf != '999999'
                      AND ST_DWITHIN(ST_GEOGPOINT(lon, lat), ST_GEOGPOINT(@lon, @lat), 100000)
                ),
                nearest_station AS (
                    SELECT c.usaf, ANY_VALUE(c.station_name) AS station_name, MIN(c.dist_m) AS dist_m
                    FROM candidate_stations AS c
                    JOIN `bigquery-public-data.noaa_gsod.gsod*` AS g ON c.usaf = g.stn
                    WHERE g._TABLE_SUFFIX BETWEEN '2015' AND '2024' AND g.temp != 9999.9
                    GROUP BY c.usaf
                    HAVING COUNT(DISTINCT g.date) >= 1000
                    ORDER BY dist_m ASC
                    LIMIT 1
                )
                SELECT
                    FORMAT_DATE('%m-%d', g.date) AS mm_dd,
                    ROUND(AVG(NULLIF(g.temp, 9999.9)), 1) AS exp_temp_f,
                    ROUND(AVG(IF(g.prcp = 99.99, NULL, g.prcp)), 2) AS exp_precip_in,
                    ROUND(AVG(IF(SAFE_CAST(g.wdsp AS FLOAT64) >= 999.0, NULL, SAFE_CAST(g.wdsp AS FLOAT64) * 1.15078)), 1) AS exp_wind_mph,
                    ANY_VALUE(ns.station_name) AS station_name
                FROM `bigquery-public-data.noaa_gsod.gsod*` AS g
                JOIN nearest_station AS ns ON g.stn = ns.usaf
                WHERE g._TABLE_SUFFIX BETWEEN '2015' AND '2024'
                  AND FORMAT_DATE('%m-%d', g.date) IN UNNEST(@mm_dd_list)
                GROUP BY mm_dd
            """
            job_config = bigquery.QueryJobConfig(
                query_parameters=[
                    bigquery.ScalarQueryParameter("lat", "FLOAT64", float(lat)),
                    bigquery.ScalarQueryParameter("lon", "FLOAT64", float(lon)),
                    bigquery.ArrayQueryParameter("mm_dd_list", "STRING", list(mm_dd_set)),
                ]
            )
            try:
                norm_rows = [dict(r) for r in bq_client.query(bq_query, job_config=job_config, location="US").result()]
                if norm_rows:
                    by_mmdd = {r["mm_dd"]: r for r in norm_rows}
                    exp_temps = [by_mmdd[r["mm_dd"]]["exp_temp_f"] for r in records if r["mm_dd"] in by_mmdd]
                    exp_prcps = [by_mmdd[r["mm_dd"]]["exp_precip_in"] or 0.0 for r in records if r["mm_dd"] in by_mmdd]
                    exp_winds = [by_mmdd[r["mm_dd"]]["exp_wind_mph"] for r in records if r["mm_dd"] in by_mmdd]
                    exp_avg_t = safe_avg(exp_temps)
                    exp_tot_p = round(sum(exp_prcps), 2)
                    exp_avg_w = safe_avg(exp_winds)
                    normals_info = {
                        "noaa_station": norm_rows[0]["station_name"],
                        "expected_avg_temp_f": exp_avg_t,
                        "temp_diff_f": round(summary["actual_avg_temp_f"] - exp_avg_t, 1)
                            if summary["actual_avg_temp_f"] is not None and exp_avg_t is not None else None,
                        "expected_total_precip_in": exp_tot_p,
                        "precip_diff_in": round(summary["actual_total_precip_in"] - exp_tot_p, 2),
                        "expected_avg_wind_mph": exp_avg_w,
                        "wind_diff_mph": round(summary["actual_avg_wind_mph"] - exp_avg_w, 1)
                            if summary["actual_avg_wind_mph"] is not None and exp_avg_w is not None else None,
                    }
            except Exception:
                normals_info = None

        label = location_label or f"{lat}, {lon}"
        # Return daily rows only when range <= 45 days to keep LLM context fast
        daily_out = [
            {
                "date": r["date"],
                "mean_f": round(r["mean_f"], 1) if r["mean_f"] is not None else None,
                "max_f": round(r["max_f"], 1) if r["max_f"] is not None else None,
                "min_f": round(r["min_f"], 1) if r["min_f"] is not None else None,
                "precip_in": round(r["precip_in"], 2),
                "wind_mph": round(r["wind_mph"], 1) if r["wind_mph"] is not None else None,
            }
            for r in records
        ] if len(records) <= 45 else []

        tool_trace.append({
            "tool": "historical",
            "label": f"Historical ({label}, {d_start} to {d_end})",
            "rows": daily_out[:31],
        })

        return {
            "dataset": "Open-Meteo Archive + BigQuery NOAA GSOD (2015-2024 Normals)",
            "location": label,
            "summary": summary,
            "normals_comparison": normals_info,
            "daily_series": daily_out,
        }

    # --- Tool 4: Query Active Live NWS Weather Alerts (U.S. points or states) ---
    def query_active_alerts(
        lat: float = 0.0,
        lon: float = 0.0,
        state_code: str = "",
        location_label: str = "",
    ) -> dict:
        """
        Fetch live, active National Weather Service (NWS) watches, warnings, and advisories.
        Provide EITHER a 2-letter U.S. state_code (e.g., 'NC', 'FL', 'TX') for statewide alerts,
        OR lat and lon coordinates for a specific U.S. city/location.
        Note: NWS coverage applies to U.S. states and territories only.
        """
        state = (state_code or "").strip().upper()
        if state:
            result = fetch_nws_alerts(state_code=state, include_geometry=False)
            label = location_label or f"State: {state}"
        else:
            result = fetch_nws_alerts(lat=lat, lon=lon, include_geometry=False)
            label = location_label or f"{lat}, {lon}"

        if result.get("error"):
            return {"error": result["error"], "location": label}

        alerts = result.get("alerts") or []
        # Cap statewide responses at 20 highest-severity alerts to keep LLM context fast
        capped_alerts = alerts[:20]

        table_rows = [
            {
                "event": a["event"],
                "severity": a["severity"],
                "urgency": a["urgency"],
                "expires": a["ends"] or a["expires"] or "--",
                "areas": (a["area_desc"][:120] + "...") if len(a["area_desc"]) > 120 else a["area_desc"],
            }
            for a in capped_alerts
        ]

        tool_trace.append({
            "tool": "alerts",
            "label": f"NWS Live Alerts ({label}: {len(alerts)} active)",
            "rows": table_rows,
        })

        if result.get("coverage") == "outside_us":
            return {
                "dataset": "National Weather Service (api.weather.gov)",
                "location": label,
                "coverage": "outside_us",
                "active_alert_count": 0,
                "note": "NWS live alerts only cover U.S. states and territories.",
            }

        # Keep concise fields for the model
        model_alerts = [
            {
                "event": a["event"],
                "severity": a["severity"],
                "urgency": a["urgency"],
                "headline": a["headline"],
                "instruction": a["instruction"],
                "description": a["description"][:800],
                "area_desc": a["area_desc"],
                "sender_name": a["sender_name"],
                "onset": a["onset"],
                "ends": a["ends"] or a["expires"],
            }
            for a in capped_alerts
        ]

        return {
            "dataset": "National Weather Service (api.weather.gov)",
            "location": label,
            "active_alert_count": len(alerts),
            "returned_count": len(model_alerts),
            "alerts": model_alerts,
        }

    # --- Tool 5: Batch-query all saved favorite cities in ONE BigQuery scan ---
    def query_favorites_forecast(days: int = 5) -> dict:
        """
        Fetch WeatherNext 3 daily forecasts for ALL saved favorite cities in a single
        fast BigQuery query. Always use this when comparing favorite cities.
        """
        if not favorites:
            return {"error": "No favorite cities are saved."}

        days = max(1, min(int(days), 15))
        hours = days * 24
        cutoff_time = (datetime.now(timezone.utc) - timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )

        # Build a small inline table of favorite cities
        city_structs = [
            f"STRUCT('{str(f.get('name', '')).replace(chr(39), '')}' AS city, "
            f"{float(f['lat'])} AS lat, {float(f['lon'])} AS lon)"
            for f in favorites
            if f.get("lat") is not None and f.get("lon") is not None
        ]
        if not city_structs:
            return {"error": "No valid coordinates found in favorites."}

        cities_sql = ",\n                ".join(city_structs)

        query = f"""
            WITH cities AS (
                SELECT * FROM UNNEST([
                    {cities_sql}
                ])
            ),
            latest_init AS (
                SELECT MAX(init_time) AS max_init
                FROM `{TABLE_ID}`
                WHERE init_time >= @cutoff_time
                  AND MOD(EXTRACT(HOUR FROM init_time AT TIME ZONE 'UTC'), 6) = 0
            ),
            nearest_grids AS (
                SELECT
                    c.city,
                    t.forecast,
                    ROW_NUMBER() OVER (
                        PARTITION BY c.city
                        ORDER BY ST_DISTANCE(t.geography, ST_GEOGPOINT(c.lon, c.lat)) ASC
                    ) AS rn
                FROM cities AS c
                JOIN `{TABLE_ID}` AS t
                  ON ST_DWITHIN(t.geography, ST_GEOGPOINT(c.lon, c.lat), 50000)
                JOIN latest_init ON t.init_time = latest_init.max_init
                WHERE t.init_time >= @cutoff_time
            )
            SELECT
                ng.city,
                FORMAT_TIMESTAMP('%Y-%m-%d', f.time) AS forecast_date,
                ROUND(MAX((f.temperature_2m_mean - 273.15) * 9 / 5 + 32), 1) AS high_f,
                ROUND(MIN((f.temperature_2m_mean - 273.15) * 9 / 5 + 32), 1) AS low_f,
                ROUND(SUM(f.total_precipitation_1hr_mean * 39.3701), 2) AS total_precip_in,
                ROUND(MAX(f.wind_speed_10m_mean * 2.23694), 1) AS peak_wind_mph
            FROM nearest_grids AS ng, UNNEST(ng.forecast) AS f
            WHERE ng.rn = 1 AND f.hours <= @hours
            GROUP BY ng.city, forecast_date
            ORDER BY ng.city ASC, forecast_date ASC
        """

        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("hours", "INT64", hours),
                bigquery.ScalarQueryParameter("cutoff_time", "TIMESTAMP", cutoff_time),
            ]
        )

        try:
            rows = [dict(r) for r in bq_client.query(query, job_config=job_config).result()]
        except Exception as e:
            return {"error": f"Batch forecast BigQuery error: {e}"}

        tool_trace.append({
            "tool": "forecast",
            "label": f"WeatherNext 3 Batch Forecast ({len(city_structs)} favorites, {days}d)",
            "rows": rows,
        })
        return {"dataset": "WeatherNext 3 (BigQuery Batch)", "daily_forecast": rows}

    # --- Build System Context & Invoke Gemini ---
    fav_text = ", ".join(
        f"{f.get('name')} ({f.get('lat')}, {f.get('lon')})" for f in favorites
    ) or "None saved"

    system_instruction = f"""
You are Stratus AI, a concise, accurate weather data analyst for a WeatherNext 3, NOAA historical, and live NWS weather alert dashboard.
Today's UTC date is {today_utc.isoformat()}.
The user's currently selected city is {current_city} (lat={current_lat}, lon={current_lon}).
The user's saved favorite cities are: {fav_text}.

Rules:
- Always call the provided tools to answer weather questions; never invent numbers or alerts.
- If the user doesn't name a city (e.g., "here", "this weekend", "last month", "any alerts?"), use the currently selected city ({current_city}).
- If the user asks about "my favorite cities", query each saved favorite city and compare or summarize them.
- For questions about active watches, warnings, advisories, storms, severe weather, or travel safety right now, call query_active_alerts (using lat/lon for cities or a 2-letter state_code like 'NC' for statewide checks).
- When active alerts exist, highlight the event name, severity, expiration time, affected area, and key safety instructions. Note clearly if a location is outside U.S. NWS coverage.
- Use Fahrenheit (°F), inches (in), and mph.
- When citing forecast uncertainty, mention the 10th–90th percentile (p10/p90) spread when relevant.
- Present clear, scannable answers with exact dates and numbers.
""".strip()

    try:
        response = genai_client.models.generate_content(
            model=GEMINI_MODEL,
            contents=user_query,
            config=types.GenerateContentConfig(
                system_instruction=system_instruction,
                tools=[
                    geocode_location,
                    query_forecast_data,
                    query_historical_data,
                    query_active_alerts,
                    query_favorites_forecast
                ],
                automatic_function_calling=types.AutomaticFunctionCallingConfig(
                    maximum_remote_calls=15
                ),
                temperature=0.2,
            ),
        )
        answer_text = response.text or "No response generated."

        um = getattr(response, "usage_metadata", None)
        usage = {
            "model": GEMINI_MODEL,
            "prompt_tokens": (getattr(um, "prompt_token_count", None) or 0) if um else 0,
            "output_tokens": (getattr(um, "candidates_token_count", None) or 0) if um else 0,
            "thoughts_tokens": (getattr(um, "thoughts_token_count", None) or 0) if um else 0,
            "cached_tokens": (getattr(um, "cached_content_token_count", None) or 0) if um else 0,
            "total_tokens": (getattr(um, "total_token_count", None) or 0) if um else 0,
        }
    except Exception as e:
        return jsonify({"error": f"Natural language search failed: {e}"}), 500

    return jsonify({
        "answer": answer_text,
        "usage": usage,
        "sources": [{"tool": t["tool"], "label": t["label"]} for t in tool_trace],
        "tables": [
            {"title": t["label"], "rows": t["rows"]}
            for t in tool_trace
            if t.get("rows")
        ],
    })

from datetime import datetime, timezone

NOTEBOOK_MAX_BYTES = 900_000  # Keep safely under Firestore's 1 MiB doc limit


def _notebook_ref(username):
    return db.collection("users").document(username).collection("notebook_entries")

def _entry_date_key(item):
    """Return YYYY-MM-DD for grouping; falls back to created_at for older entries."""
    if item.get("entry_date"):
        return str(item["entry_date"])[:10]
    created = str(item.get("created_at") or "")
    return created[:10] if len(created) >= 10 else "Unknown"


@app.route("/api/notebook/index", methods=["GET"])
@login_required
def notebook_date_index():
    """Lightweight date summary (omits radar_image & full answers) for the day sidebar."""
    username = session["user"]
    month_filter = request.args.get("month", "").strip()  # optional YYYY-MM

    docs = _notebook_ref(username).select(
        ["entry_date", "created_at", "entry_type", "city", "title"]
    ).stream()

    days = {}
    months = set()

    for doc in docs:
        item = doc.to_dict() or {}
        d_key = _entry_date_key(item)
        if len(d_key) == 10:
            months.add(d_key[:7])
        if month_filter and not d_key.startswith(month_filter):
            continue

        bucket = days.setdefault(d_key, {
            "date": d_key,
            "journal": 0,
            "day_snapshot": 0,
            "ai_prompt": 0,
            "total": 0,
            "cities": [],
        })
        etype = item.get("entry_type", "day_snapshot")
        if etype in ("journal", "day_snapshot", "ai_prompt"):
            bucket[etype] += 1
        bucket["total"] += 1

        city = (item.get("city") or "").strip()
        if city and city not in bucket["cities"]:
            bucket["cities"].append(city)

    sorted_days = sorted(days.values(), key=lambda x: x["date"], reverse=True)
    sorted_months = sorted(months, reverse=True)
    return jsonify({"days": sorted_days, "months": sorted_months})


@app.route("/api/notebook", methods=["GET"])
@login_required
def list_notebook_entries():
    username = session["user"]
    date_filter = request.args.get("date", "").strip()        # YYYY-MM-DD
    entry_type = request.args.get("type", "").strip()
    search_q = request.args.get("q", "").strip().lower()

    query = (
        _notebook_ref(username)
        .order_by("created_at", direction=firestore.Query.DESCENDING)
        .limit(200)
    )

    entries = []
    for doc in query.stream():
        item = doc.to_dict() or {}
        item["id"] = doc.id
        item["entry_date"] = _entry_date_key(item)

        if date_filter and item["entry_date"] != date_filter:
            continue
        if entry_type and item.get("entry_type") != entry_type:
            continue
        if search_q:
            haystack = " ".join([
                item.get("title", ""),
                item.get("city", ""),
                item.get("body", ""),
                item.get("notes", ""),
                item.get("prompt", ""),
                item.get("answer", ""),
                " ".join(item.get("tags") or []),
            ]).lower()
            if search_q not in haystack:
                continue

        entries.append(item)

    return jsonify({"entries": entries})


@app.route("/api/notebook", methods=["POST"])
@login_required
def create_notebook_entry():
    username = session["user"]
    body = request.get_json(silent=True) or {}

    entry_type = body.get("entry_type", "day_snapshot")
    if entry_type not in ("ai_prompt", "day_snapshot", "journal"):
        return jsonify({"error": "Invalid entry_type"}), 400

    tables = body.get("tables") or []
    compact_tables = [
        {"title": t.get("title", "Data"), "rows": (t.get("rows") or [])[:40]}
        for t in tables[:4]
    ]

    now_iso = datetime.now(timezone.utc).isoformat()
    entry_date = (body.get("entry_date") or "").strip()[:10] or now_iso[:10]

    doc_data = {
        "entry_type": entry_type,
        "entry_date": entry_date,
        "title": (body.get("title") or "Untitled Weather Entry").strip()[:140],
        "city": (body.get("city") or "").strip()[:80],
        "lat": body.get("lat"),
        "lon": body.get("lon"),
        "body": (body.get("body") or "").strip()[:10000],  # Journal narrative
        "notes": (body.get("notes") or "").strip()[:2000],
        "tags": [str(t).strip()[:30] for t in (body.get("tags") or [])[:8] if str(t).strip()],
        "created_at": now_iso,
        "updated_at": now_iso,
        # AI Prompt fields
        "prompt": (body.get("prompt") or "").strip(),
        "answer": (body.get("answer") or "").strip(),
        "sources": body.get("sources") or [],
        "tables": compact_tables,
        "usage": body.get("usage") or {},
        # Weather Day + Radar Snapshot fields
        "weather_snapshot": body.get("weather_snapshot") or {},
        "radar_image": body.get("radar_image") or "",
        "radar_meta": body.get("radar_meta") or {},
    }

    encoded_size = len(json.dumps(doc_data).encode("utf-8"))
    if encoded_size > NOTEBOOK_MAX_BYTES:
        return jsonify({"error": "Entry too large (try saving without full tables)."}), 413

    _, doc_ref = _notebook_ref(username).add(doc_data)
    doc_data["id"] = doc_ref.id
    return jsonify({"entry": doc_data}), 201


@app.route("/api/notebook/<entry_id>", methods=["PATCH"])
@login_required
def update_notebook_entry(entry_id):
    username = session["user"]
    body = request.get_json(silent=True) or {}
    updates = {"updated_at": datetime.now(timezone.utc).isoformat()}

    if "title" in body:
        updates["title"] = (body["title"] or "").strip()[:140]
    if "body" in body:
        updates["body"] = (body["body"] or "").strip()[:10000]
    if "notes" in body:
        updates["notes"] = (body["notes"] or "").strip()[:2000]
    if "city" in body:
        updates["city"] = (body["city"] or "").strip()[:80]
    if "entry_date" in body and body["entry_date"]:
        updates["entry_date"] = str(body["entry_date"]).strip()[:10]
    if "tags" in body:
        updates["tags"] = [str(t).strip()[:30] for t in (body["tags"] or [])[:8] if str(t).strip()]

    ref = _notebook_ref(username).document(entry_id)
    if not ref.get().exists:
        return jsonify({"error": "Entry not found"}), 404

    ref.update(updates)
    return jsonify({"ok": True, "id": entry_id, "updates": updates})


@app.route("/api/notebook/<entry_id>", methods=["DELETE"])
@login_required
def delete_notebook_entry(entry_id):
    username = session["user"]
    _notebook_ref(username).document(entry_id).delete()
    return jsonify({"ok": True, "id": entry_id})

SKY_COVER_MAP = {
    "SKC": {"label": "SKC (Clear, 0/8)", "pct": 0},
    "FEW": {"label": "FEW (1-2/8)", "pct": 20},
    "SCT": {"label": "SCT (3-4/8)", "pct": 45},
    "BKN": {"label": "BKN (5-7/8)", "pct": 75},
    "OVC": {"label": "OVC (8/8)", "pct": 100},
}


def _observations_ref(username):
    return db.collection("users").document(username).collection("observations")


def _to_float(val):
    try:
        return float(val) if val not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _deg_to_cardinal(deg):
    if deg is None:
        return None
    dirs = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
            "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return dirs[int((deg + 11.25) // 22.5) % 16]


@app.route("/api/observations", methods=["GET"])
@login_required
def list_observations():
    username = session["user"]
    limit = min(int(request.args.get("limit", 50)), 200)

    query = (
        _observations_ref(username)
        .order_by("observed_at", direction=firestore.Query.DESCENDING)
        .limit(limit)
    )
    items = []
    for doc in query.stream():
        row = doc.to_dict() or {}
        row["id"] = doc.id
        items.append(row)

    return jsonify({"observations": items})


@app.route("/api/observations", methods=["POST"])
@login_required
def create_manual_observation():
    username = session["user"]
    body = request.get_json(silent=True) or {}

    temp_f = _to_float(body.get("temp_f"))
    dew_point_f = _to_float(body.get("dew_point_f"))
    pressure_mb = _to_float(body.get("pressure_mb"))
    wind_speed = _to_float(body.get("wind_speed_mph"))
    wind_gust = _to_float(body.get("wind_gust_mph"))
    wind_dir = _to_float(body.get("wind_dir_deg"))
    precip_in = _to_float(body.get("precip_in"))
    sky_code = (body.get("sky_code") or "").strip().upper()
    sky_info = SKY_COVER_MAP.get(sky_code)

    if all(v is None for v in (temp_f, dew_point_f, pressure_mb, wind_speed, precip_in)) and not sky_info:
        return jsonify({"error": "Enter at least one weather measurement."}), 400

    wind_deg_int = round(wind_dir) % 360 if wind_dir is not None else None

    obs = {
        "observed_at": body.get("observed_at") or datetime.now(timezone.utc).isoformat(),
        "source": "manual",
        "device_name": "Manual Observer",
        "city": (body.get("city") or "").strip()[:80],
        "lat": _to_float(body.get("lat")),
        "lon": _to_float(body.get("lon")),
        "temp_f": temp_f,
        "dew_point_f": dew_point_f,
        "pressure_mb": pressure_mb,
        "wind_speed_mph": wind_speed,
        "wind_gust_mph": wind_gust,
        "wind_dir_deg": wind_deg_int,
        "wind_dir_cardinal": _deg_to_cardinal(wind_deg_int),
        "precip_in": precip_in,
        "sky_code": sky_code if sky_info else None,
        "cloud_cover_pct": sky_info["pct"] if sky_info else None,
        "cloud_cover_label": sky_info["label"] if sky_info else None,
        "present_wx": (body.get("present_wx") or "").strip()[:40],
        "notes": (body.get("notes") or "").strip()[:500],
    }

    _, doc_ref = _observations_ref(username).add(obs)
    obs["id"] = doc_ref.id
    return jsonify({"observation": obs}), 201


@app.route("/api/observations/<obs_id>", methods=["DELETE"])
@login_required
def delete_observation(obs_id):
    _observations_ref(session["user"]).document(obs_id).delete()
    return jsonify({"ok": True, "id": obs_id})

@app.route("/api/observations/<obs_id>", methods=["PATCH"])
@login_required
def update_observation(obs_id):
    username = session["user"]
    ref = _observations_ref(username).document(obs_id)
    if not ref.get().exists:
        return jsonify({"error": "Observation not found."}), 404

    body = request.get_json(silent=True) or {}

    temp_f = _to_float(body.get("temp_f"))
    dew_point_f = _to_float(body.get("dew_point_f"))
    pressure_mb = _to_float(body.get("pressure_mb"))
    wind_speed = _to_float(body.get("wind_speed_mph"))
    wind_gust = _to_float(body.get("wind_gust_mph"))
    wind_dir = _to_float(body.get("wind_dir_deg"))
    precip_in = _to_float(body.get("precip_in"))
    sky_code = (body.get("sky_code") or "").strip().upper()
    sky_info = SKY_COVER_MAP.get(sky_code)

    if all(v is None for v in (temp_f, dew_point_f, pressure_mb, wind_speed, precip_in)) and not sky_info:
        return jsonify({"error": "Enter at least one weather measurement."}), 400

    wind_deg_int = round(wind_dir) % 360 if wind_dir is not None else None

    updates = {
        "temp_f": temp_f,
        "dew_point_f": dew_point_f,
        "pressure_mb": pressure_mb,
        "wind_speed_mph": wind_speed,
        "wind_gust_mph": wind_gust,
        "wind_dir_deg": wind_deg_int,
        "wind_dir_cardinal": _deg_to_cardinal(wind_deg_int),
        "precip_in": precip_in,
        "sky_code": sky_code if sky_info else None,
        "cloud_cover_pct": sky_info["pct"] if sky_info else None,
        "cloud_cover_label": sky_info["label"] if sky_info else None,
        "present_wx": (body.get("present_wx") or "").strip()[:40],
        "notes": (body.get("notes") or "").strip()[:500],
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }

    ref.update(updates)
    return jsonify({"ok": True, "id": obs_id, "updates": updates})

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), debug=True)
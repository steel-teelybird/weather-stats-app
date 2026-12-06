import os
from flask import Flask, render_template, request, jsonify
from google.cloud import bigquery
from datetime import datetime, timedelta, timezone

app = Flask(__name__)
bq_client = bigquery.Client()

# Replace with your linked Analytics Hub dataset path
TABLE_ID = os.environ.get(
    "WEATHERNEXT_TABLE",
    "YOUR_PROJECT_ID.YOUR_DATASET_ID.weathernext_3_0_0_0p1deg"
)

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/api/weather-stats")
def weather_stats():
    lat = float(request.args.get("lat", 34.9854))   # Default: Monroe, NC
    lon = float(request.args.get("lon", -80.5495))
    hours = int(request.args.get("hours", 120))     # Default: 5-day horizon    # Default: 5-day horizon


# Inside @app.route("/api/weather-stats"):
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

    rows = list(bq_client.query(query, job_config=job_config).result())
    data = [dict(row) for row in rows]

    # Compute high-level summary stats for the dashboard cards
    summary = {}
    if data:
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
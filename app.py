"""
Steam Game Recommender — Flask Web App
"""

import re
from flask import Flask, render_template, request, jsonify

from steam_recommender import (
    get_recommendations,
    get_recommendations_by_tag,
    PrivateProfileError,
    ProfileNotFoundError,
    RateLimitError,
    InsufficientDataError,
    SteamRecommenderError,
)

app = Flask(__name__)


# ---------------------------------------------------------------------------
# Input Normalization
# ---------------------------------------------------------------------------

def extract_vanity_id(raw_input: str):
    """
    Extract a Steam profile identifier from a URL or plain string.
    Returns the identifier (vanity name or SteamID64), or None if invalid/empty.

    Handles:
        gabelogannewell
        76561198051818910
        https://steamcommunity.com/id/gabelogannewell
        https://steamcommunity.com/id/gabelogannewell/
        steamcommunity.com/id/gabelogannewell
        https://steamcommunity.com/profiles/76561198051818910
        https://steamcommunity.com/profiles/76561198051818910/
    """
    if not raw_input:
        return None

    raw = raw_input.strip().rstrip("/")

    if "steamcommunity.com/profiles/" in raw:
        # Numeric SteamID64 profile URL
        part = raw.split("steamcommunity.com/profiles/")[-1]
        steam_id = part.split("/")[0]
        if re.fullmatch(r"\d{17}", steam_id):
            return steam_id
        return None

    if "steamcommunity.com/id/" in raw:
        part = raw.split("steamcommunity.com/id/")[-1]
        vanity = part.split("/")[0]
    else:
        vanity = raw

    # Plain 17-digit SteamID64
    if re.fullmatch(r"\d{17}", vanity):
        return vanity

    # Steam vanity IDs: 2–32 chars, alphanumeric + underscore + hyphen
    if re.fullmatch(r"[a-zA-Z0-9_\-]{2,32}", vanity):
        return vanity

    return None


def map_error(exc: Exception) -> str:
    """Map exceptions to user-friendly messages."""
    if isinstance(exc, PrivateProfileError):
        return (
            "This Steam profile is private. "
            "Go to Steam > Privacy Settings and set your Game Details to Public, then try again."
        )
    if isinstance(exc, ProfileNotFoundError):
        return "Steam profile not found. Double-check the vanity ID or URL and try again."
    if isinstance(exc, RateLimitError):
        return "The service is temporarily rate-limited. Please wait about 60 seconds and try again."
    if isinstance(exc, InsufficientDataError):
        return str(exc)
    if isinstance(exc, SteamRecommenderError):
        return f"An error occurred: {exc}"
    return "An unexpected error occurred. Please try again."


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/recommend")
def recommend():
    raw = request.args.get("profile", "").strip()

    if not raw:
        return render_template("index.html", error="Please enter a Steam profile URL or vanity ID.")

    vanity_id = extract_vanity_id(raw)
    if not vanity_id:
        return render_template(
            "index.html",
            error="Invalid Steam profile. Enter your vanity ID (e.g. gabelogannewell) or full profile URL.",
        )

    try:
        results = get_recommendations(vanity_id)
        return render_template("index.html", results=results, query=raw)
    except Exception as exc:
        return render_template("index.html", error=map_error(exc), query=raw)


@app.route("/tag")
def recommend_by_tag():
    raw = request.args.get("profile", "").strip()
    tag = request.args.get("tag", "").strip()

    if not raw or not tag:
        return render_template("index.html", error="Missing profile or tag parameter.")

    vanity_id = extract_vanity_id(raw)
    if not vanity_id:
        return render_template(
            "index.html",
            error="Invalid Steam profile. Enter your vanity ID (e.g. gabelogannewell) or full profile URL.",
        )

    try:
        results = get_recommendations_by_tag(vanity_id, tag)
        return render_template("index.html", results=results, query=raw, active_tag=tag)
    except Exception as exc:
        return render_template("index.html", error=map_error(exc), query=raw)


@app.route("/api/recommend")
def api_recommend():
    """JSON API endpoint — useful for future AJAX or integration."""
    raw = request.args.get("profile", "").strip()

    if not raw:
        return jsonify({"status": "error", "message": "Missing 'profile' parameter."}), 400

    vanity_id = extract_vanity_id(raw)
    if not vanity_id:
        return jsonify({"status": "error", "message": "Invalid Steam profile URL or vanity ID."}), 400

    try:
        results = get_recommendations(vanity_id)
        return jsonify(results)
    except Exception as exc:
        return jsonify({"status": "error", "message": map_error(exc)}), 400


@app.errorhandler(404)
def not_found(e):
    return render_template("index.html", error="Page not found."), 404


@app.errorhandler(500)
def server_error(e):
    return render_template("index.html", error="An unexpected server error occurred."), 500


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    app.run(debug=True)

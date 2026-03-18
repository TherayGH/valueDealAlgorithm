"""
Steam Game Recommender — Core Algorithm
Uses the official Steam Web API + SteamSpy.
"""

import math
import time
import re
from collections import defaultdict
from urllib.parse import quote_plus

import requests
from dotenv import load_dotenv
import os
from pathlib import Path

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

load_dotenv(Path(__file__).parent / "API" / "APIs.env")
STEAM_API_KEY = os.getenv("STEAM_API_KEY")


# ---------------------------------------------------------------------------
# Custom Exceptions
# ---------------------------------------------------------------------------

class SteamRecommenderError(Exception):
    pass

class PrivateProfileError(SteamRecommenderError):
    pass

class ProfileNotFoundError(SteamRecommenderError):
    pass

class RateLimitError(SteamRecommenderError):
    pass

class InsufficientDataError(SteamRecommenderError):
    pass


# ---------------------------------------------------------------------------
# HTTP Layer
# ---------------------------------------------------------------------------

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}


def fetch_with_retry(url: str, retries: int = 3, backoff: float = 2.0) -> requests.Response:
    """Fetch a URL with exponential backoff on 429/5xx responses."""
    last_exc = None
    for attempt in range(retries):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=10)
            if resp.status_code == 429:
                if attempt < retries - 1:
                    time.sleep(backoff ** attempt)
                    continue
                raise RateLimitError(f"Rate limited by {url}. Try again in 60 seconds.")
            if resp.status_code >= 500:
                if attempt < retries - 1:
                    time.sleep(backoff ** attempt)
                    continue
                resp.raise_for_status()
            return resp
        except RateLimitError:
            raise
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < retries - 1:
                time.sleep(backoff ** attempt)
    raise SteamRecommenderError(f"Failed to fetch {url}: {last_exc}")


def resolve_vanity_url(vanity: str) -> str:
    """
    Convert a Steam vanity name to a SteamID64.
    Returns the SteamID64 string. Raises ProfileNotFoundError if not found.
    """
    url = (
        f"https://api.steampowered.com/ISteamUser/ResolveVanityURL/v1/"
        f"?key={STEAM_API_KEY}&vanityurl={vanity}"
    )
    resp = fetch_with_retry(url)
    data = resp.json().get("response", {})
    if data.get("success") != 1:
        raise ProfileNotFoundError(f"Steam profile '{vanity}' not found.")
    return data["steamid"]


def fetch_owned_games(steam_id: str) -> list:
    """
    Fetch a user's owned games via the Steam Web API.
    Returns list of dicts: {appid, name, playtime_forever}, sorted by playtime desc.
    Raises PrivateProfileError if the library is not visible.
    """
    url = (
        f"https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/"
        f"?key={STEAM_API_KEY}&steamid={steam_id}&include_appinfo=true&format=json"
    )
    resp = fetch_with_retry(url)
    data = resp.json().get("response", {})

    if "games" not in data:
        raise PrivateProfileError(
            "Game library is not visible. "
            "In Steam go to Privacy Settings and set Game Details to Public."
        )

    games = [
        {
            "appid": g["appid"],
            "name": g.get("name", "Unknown"),
            "playtime_forever": g.get("playtime_forever", 0),  # already in minutes
        }
        for g in data["games"]
    ]
    games.sort(key=lambda g: g["playtime_forever"], reverse=True)
    return games


def fetch_steamspy_app(appid: int) -> dict:
    """Fetch game details (including tags) from SteamSpy. Returns {} on failure."""
    url = f"https://steamspy.com/api.php?request=appdetails&appid={appid}"
    try:
        resp = fetch_with_retry(url)
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def fetch_steamspy_tag(tag: str) -> dict:
    """Fetch games with a given tag from SteamSpy. Returns {} on failure."""
    url = f"https://steamspy.com/api.php?request=tag&tag={quote_plus(tag)}"
    try:
        resp = fetch_with_retry(url)
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def fetch_steam_store_details(appids: list) -> dict:
    """
    Fetch store details (header image, description) from Steam Store API.
    Fetches one appid at a time — the batch endpoint is unreliable.
    Returns dict keyed by int appid.
    """
    result = {}
    for appid in appids:
        url = f"https://store.steampowered.com/api/appdetails?appids={appid}&l=english"
        try:
            resp = fetch_with_retry(url)
            data = resp.json()
            entry = data.get(str(appid), {})
            if entry.get("success") and isinstance(entry.get("data"), dict):
                result[appid] = entry["data"]
        except Exception:
            pass
        time.sleep(0.5)
    return result


# ---------------------------------------------------------------------------
# Parsing Layer
# ---------------------------------------------------------------------------



def extract_tags(steamspy_data: dict) -> dict:
    """Extract {tag_name: vote_count} from a SteamSpy app response."""
    tags = steamspy_data.get("tags")
    if not tags or not isinstance(tags, dict):
        return {}
    return {k: int(v) for k, v in tags.items() if isinstance(v, (int, float, str))}


# ---------------------------------------------------------------------------
# Algorithm Layer
# ---------------------------------------------------------------------------

def select_seed_games(library: list, top_n: int = 5) -> list:
    """
    Return top N games by playtime. If fewer than top_n have playtime > 0,
    fill remaining slots from unplayed games (alphabetically).
    """
    played = [g for g in library if g["playtime_forever"] > 0]
    unplayed = sorted(
        [g for g in library if g["playtime_forever"] == 0],
        key=lambda g: g["name"]
    )
    seeds = played[:top_n]
    if len(seeds) < top_n:
        seeds += unplayed[: top_n - len(seeds)]
    return seeds


def build_tag_profile(seed_games: list, tag_data: dict) -> dict:
    """
    Build a weighted tag preference vector from seed games.

    Weight formula:
        playtime_weight(g) = log(1 + playtime_minutes)
        raw_score(tag) = SUM over games: playtime_weight * steamspy_votes(tag)
        normalized_score = raw_score / max(raw_scores)

    Returns dict {tag: 0.0-1.0} sorted descending.
    """
    raw_scores = defaultdict(float)

    for game in seed_games:
        appid = game["appid"]
        playtime = game["playtime_forever"]
        weight = math.log(1 + playtime) if playtime > 0 else 0.1  # small weight for unplayed
        tags = tag_data.get(appid, {})
        for tag, votes in tags.items():
            raw_scores[tag] += weight * votes

    if not raw_scores:
        raise InsufficientDataError(
            "No tag data available for your top games. SteamSpy may be unavailable."
        )

    max_score = max(raw_scores.values())
    if max_score == 0:
        raise InsufficientDataError("Could not build a taste profile — no playtime data found.")

    normalized = {tag: score / max_score for tag, score in raw_scores.items()}
    return dict(sorted(normalized.items(), key=lambda x: x[1], reverse=True))


def fetch_candidate_games(tag_profile: dict, top_tags: int = 5) -> dict:
    """
    For each of the top N tags, fetch candidate games from SteamSpy.
    Returns merged dict of {appid_int: game_dict}.
    """
    top = list(tag_profile.keys())[:top_tags]
    candidates = {}
    for tag in top:
        games = fetch_steamspy_tag(tag)
        for appid_str, game in games.items():
            try:
                appid = int(appid_str)
            except (ValueError, TypeError):
                continue
            if appid not in candidates:
                candidates[appid] = game
    return candidates


def score_candidates(candidates: dict, tag_profile: dict, owned_appids: set) -> tuple:
    """
    Score and rank candidate games into two lists:
      - popular: top 10 by tag overlap + popularity (log positive review count)
      - hidden_gems: top 10 by tag overlap + review ratio, capped at 10,000 total reviews

    Returns (popular_list, hidden_gems_list).
    """
    scored = []

    for appid, game in candidates.items():
        if appid in owned_appids:
            continue

        positive = game.get("positive", 0) or 0
        negative = game.get("negative", 0) or 0
        total_reviews = positive + negative

        if total_reviews < 50:
            continue

        review_ratio = positive / total_reviews

        game_tags = game.get("tags", {})
        if isinstance(game_tags, dict):
            tag_keys = set(game_tags.keys())
        elif isinstance(game_tags, list):
            tag_keys = set(game_tags)
        else:
            tag_keys = set()

        tag_overlap_raw = sum(tag_profile.get(t, 0) for t in tag_keys)

        # Store top 4 tags (sorted by SteamSpy vote count) for fallback description
        if isinstance(game_tags, dict):
            top_tags = sorted(game_tags, key=lambda t: game_tags[t], reverse=True)[:4]
        else:
            top_tags = list(tag_keys)[:4]

        scored.append({
            "appid": appid,
            "name": game.get("name", "Unknown"),
            "positive": positive,
            "negative": negative,
            "total_reviews": total_reviews,
            "review_ratio": review_ratio,
            "tag_overlap_raw": tag_overlap_raw,
            "top_tags": top_tags,
            "store_url": f"https://store.steampowered.com/app/{appid}",
            "header_image": f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/header.jpg",
            "short_description": "",
        })

    if not scored:
        raise InsufficientDataError(
            "No candidate games found — either all similar games are owned "
            "or not enough review data is available."
        )

    # Shared normalization across all candidates
    max_overlap = max(g["tag_overlap_raw"] for g in scored) or 1
    max_popularity = max(math.log(1 + g["positive"]) for g in scored) or 1

    for game in scored:
        tag_overlap = game["tag_overlap_raw"] / max_overlap
        popularity = math.log(1 + game["positive"]) / max_popularity
        game["tag_overlap"] = round(tag_overlap, 4)
        game["review_score"] = round(game["review_ratio"], 4)
        # Popular score: weighted toward popularity
        game["popular_score"] = round(0.70 * tag_overlap + 0.30 * popularity, 4)
        # Gem score: weighted toward tag relevance + review ratio, ignores popularity
        game["gem_score"] = round(0.70 * tag_overlap + 0.30 * game["review_ratio"], 4)

    # Popular: all candidates sorted by popular_score
    popular = sorted(scored, key=lambda g: g["popular_score"], reverse=True)[:10]
    for g in popular:
        g["score"] = g["popular_score"]

    # Hidden gems: cap at 10,000 total reviews, require 70%+ positive, sort by gem_score
    popular_appids = {g["appid"] for g in popular}
    gems = [
        g for g in scored
        if 750 <= g["total_reviews"] <= 10_000
        and g["review_ratio"] >= 0.70
        and g["appid"] not in popular_appids
    ]
    gems = sorted(gems, key=lambda g: g["gem_score"], reverse=True)[:10]
    for g in gems:
        g["score"] = g["gem_score"]

    return popular, gems


def enrich_with_store_data(recommendations: list) -> list:
    """
    Fetch Steam Store details for the top recommendations.
    Augments each entry with short_description (falls back gracefully).
    Header images are already set via CDN URL; this adds descriptions.
    """
    appids = [g["appid"] for g in recommendations]
    store_data = fetch_steam_store_details(appids)

    for game in recommendations:
        data = store_data.get(game["appid"], {})
        if data and data.get("header_image"):
            game["header_image"] = data["header_image"]

        # Try Steam's description first
        desc = (data.get("short_description") or "") if data else ""
        # Extract first sentence only
        for sep in (". ", "! ", "? "):
            idx = desc.find(sep)
            if idx != -1:
                desc = desc[: idx + 1]
                break
        desc = desc.strip()

        # Fallback: build from tags
        if not desc:
            tags = game.get("top_tags", [])
            if tags:
                if len(tags) == 1:
                    desc = f"A {tags[0]} game."
                elif len(tags) == 2:
                    desc = f"A {tags[0]} and {tags[1]} game."
                else:
                    desc = f"A {', '.join(tags[:-1])}, and {tags[-1]} game."
            else:
                desc = "No description available."

        game["short_description"] = desc

    return recommendations


# ---------------------------------------------------------------------------
# Public Entry Points
# ---------------------------------------------------------------------------

def _resolve_and_build_profile(vanity_id: str):
    """Shared setup: resolve ID, fetch library, build tag profile. Returns (vanity_id, library, seed_games, tag_profile)."""
    if re.fullmatch(r"\d{17}", vanity_id):
        steam_id = vanity_id
    else:
        steam_id = resolve_vanity_url(vanity_id)

    library = fetch_owned_games(steam_id)
    if not library:
        raise InsufficientDataError("Library is empty or has no visible games.")

    seed_games = select_seed_games(library, top_n=5)

    tag_data = {}
    for game in seed_games:
        spy_data = fetch_steamspy_app(game["appid"])
        tag_data[game["appid"]] = extract_tags(spy_data)

    tag_profile = build_tag_profile(seed_games, tag_data)
    return library, seed_games, tag_profile


def _build_result(vanity_id, library, seed_games, tag_profile, popular, hidden_gems, active_tag=None):
    """Assemble the standard results dict."""
    seed_summary = [
        {
            "name": g["name"],
            "appid": g["appid"],
            "playtime_hours": round(g["playtime_forever"] / 60, 1),
        }
        for g in seed_games
    ]
    top_tags = [
        {"tag": tag, "score": round(score, 4)}
        for tag, score in list(tag_profile.items())[:10]
    ]
    result = {
        "status": "ok",
        "user": {
            "vanity_id": vanity_id,
            "total_games": len(library),
            "seed_games": seed_summary,
        },
        "top_tags": top_tags,
        "recommendations": popular,
        "hidden_gems": hidden_gems,
    }
    if active_tag:
        result["active_tag"] = active_tag
    return result


def get_recommendations(vanity_id: str) -> dict:
    """Full pipeline: fetch profile → build tag profile → score candidates → return results."""
    library, seed_games, tag_profile = _resolve_and_build_profile(vanity_id)
    owned_appids = {g["appid"] for g in library}
    candidates = fetch_candidate_games(tag_profile, top_tags=5)
    popular, hidden_gems = score_candidates(candidates, tag_profile, owned_appids)
    popular = enrich_with_store_data(popular)
    hidden_gems = enrich_with_store_data(hidden_gems)
    return _build_result(vanity_id, library, seed_games, tag_profile, popular, hidden_gems)


def get_recommendations_by_tag(vanity_id: str, tag: str) -> dict:
    """Like get_recommendations but fetches candidates only for the given tag."""
    library, seed_games, tag_profile = _resolve_and_build_profile(vanity_id)
    owned_appids = {g["appid"] for g in library}

    raw = fetch_steamspy_tag(tag)
    candidates = {}
    for appid_str, game in raw.items():
        try:
            candidates[int(appid_str)] = game
        except (ValueError, TypeError):
            continue

    if not candidates:
        raise InsufficientDataError(f"No games found for tag '{tag}' on SteamSpy.")

    popular, hidden_gems = score_candidates(candidates, tag_profile, owned_appids)
    popular = enrich_with_store_data(popular)
    hidden_gems = enrich_with_store_data(hidden_gems)
    return _build_result(vanity_id, library, seed_games, tag_profile, popular, hidden_gems, active_tag=tag)

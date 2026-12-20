"""External catalog lookups and retryable enrichment."""
import logging
import os
import re
import unicodedata
from difflib import SequenceMatcher

import requests

from persistence import Movie, get_db_session

logger = logging.getLogger(__name__)


def normalized(value):
    return re.sub(r"[^a-z0-9]+", "", unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode().lower())


def similar(left, right):
    return SequenceMatcher(None, normalized(left), normalized(right)).ratio()


def lookup_movie(title, year):
    token = os.getenv("TMBD_READ_ACCESS_TOKEN") or os.getenv("TMDB_READ_ACCESS_TOKEN")
    key = os.getenv("TMDB_API_KEY")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    params = {} if token else {"api_key": key}
    if not token and not key:
        raise RuntimeError("TMDB credentials are missing")
    response = requests.get("https://api.themoviedb.org/3/search/movie", headers=headers,
                            params={**params, "query": title, "year": year}, timeout=15)
    response.raise_for_status()
    results = response.json().get("results", [])
    candidates = [m for m in results if (m.get("release_date") or "")[:4] == str(year)]
    candidates = [m for m in candidates if max(similar(title, m.get("title", "")), similar(title, m.get("original_title", ""))) >= 0.8]
    if not candidates:
        response = requests.get("https://api.themoviedb.org/3/search/movie", headers=headers,
                                params={**params, "query": title}, timeout=15)
        response.raise_for_status()
        candidates = [
            m for m in response.json().get("results", [])
            if (m.get("release_date") or "")[:4].isdigit()
            and abs(int(m["release_date"][:4]) - year) <= 1
            and normalized(title) in (normalized(m.get("title", "")), normalized(m.get("original_title", "")))
        ]
    if not candidates:
        return None
    movie = max(candidates, key=lambda m: max(similar(title, m.get("title", "")), similar(title, m.get("original_title", ""))))
    response = requests.get(f"https://api.themoviedb.org/3/movie/{movie['id']}", headers=headers,
                            params={**params, "append_to_response": "credits"}, timeout=15)
    response.raise_for_status()
    data = response.json()
    credits = data.get("credits", {})
    return movie["id"], {
        "description": data.get("overview"), "genres": [g["name"] for g in data.get("genres", [])],
        "directors": [p["name"] for p in credits.get("crew", []) if p.get("job") == "Director"],
        "cast": [p["name"] for p in credits.get("cast", [])[:10]], "runtime": data.get("runtime"),
        "language": data.get("original_language"), "poster_path": data.get("poster_path"),
        "backdrop_path": data.get("backdrop_path"), "rating": data.get("vote_average"),
    }


def lookup_episode(metadata):
    token = os.getenv("TMBD_READ_ACCESS_TOKEN") or os.getenv("TMDB_READ_ACCESS_TOKEN")
    key = os.getenv("TMDB_API_KEY")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    params = {"append_to_response": "credits"}
    if not token:
        params["api_key"] = key
    path = f"tv/{metadata['show_tmdb_id']}/season/{metadata['season']}/episode/{metadata['episode']}"
    response = requests.get(f"https://api.themoviedb.org/3/{path}", headers=headers, params=params, timeout=15)
    response.raise_for_status()
    data = response.json()
    credits = data.get("credits", {})
    return data["id"], {
        **metadata,
        "description": data.get("overview"),
        "directors": [p["name"] for p in credits.get("crew", []) if p.get("job") == "Director"],
        "cast": [p["name"] for p in credits.get("cast", [])[:10]],
        "runtime": data.get("runtime"),
        "poster_path": data.get("still_path"),
        "rating": data.get("vote_average"),
    }


def enrich(kind, record_id):
    if kind != "movie":
        raise ValueError("Unsupported catalog type")
    db = get_db_session()
    try:
        record = db.get(Movie, record_id)
        if not record:
            return
        identity = (record.title, record.year)
        try:
            if (record.metadata_json or {}).get("media_type") == "tv_episode":
                result = lookup_episode(record.metadata_json)
            else:
                result = lookup_movie(*identity)
            status = "complete" if result else "unmatched"
        except Exception as exc:
            logger.warning("Metadata lookup failed for %s id=%s (%s)", kind, record_id, type(exc).__name__)
            result, status = None, "failed"
        db.refresh(record)
        current = (record.title, record.year)
        if current != identity:
            return
        if result:
            record.tmdb_id = result[0]
            record.metadata_json = result[1]
        record.enrichment_status = status
        db.commit()
    finally:
        db.close()

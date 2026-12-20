import logging
import random
from typing import Annotated, Any, Literal

from langchain.tools import tool
from pydantic import Field

from persistence import Movie, get_db_session

logger = logging.getLogger(__name__)


@tool
def retrieve_movie_context(
    mode: Literal["recent", "genre", "personal_picks", "year", "director"] = "personal_picks",
    limit: Annotated[int, Field(ge=1, le=50)] = 10,
    genre: str | None = None,
    year: Annotated[int | None, Field(ge=1888, le=2100)] = None,
    director: str | None = None,
) -> dict[str, Any]:
    """Retrieve films in Nenad's collection, filtered by genre, year, or director.

    The collection has entry dates and TMDB ratings, not personal ratings.
    """
    if (mode == "genre" and not genre) or (mode == "year" and year is None) or (mode == "director" and not director):
        return {"status": "error", "mode": mode, "items": [], "message": "Provide the requested filter."}
    try:
        db = get_db_session()
        try:
            movies = db.query(Movie).all()
            items = [{"title": m.title, "year": m.year, "added_date": m.added_date,
                      **(m.metadata_json or {})} for m in movies]
        finally:
            db.close()
        if mode == "year":
            items = [item for item in items if item["year"] == year]
        if mode == "genre":
            items = [item for item in items if any(genre.lower() in value.lower() for value in item.get("genres", []))]
        if mode == "director":
            items = [item for item in items if any(director.lower() in value.lower() for value in item.get("directors", []))]
        if mode == "recent":
            items.sort(key=lambda item: item.get("added_date") or "", reverse=True)
        else:
            random.shuffle(items)
        items = items[:limit]
        return {"status": "success" if items else "empty", "mode": mode, "items": items}
    except Exception:
        logger.exception("Movie retrieval failed")
        return {"status": "error", "mode": mode, "items": [], "message": "Movie information is temporarily unavailable."}

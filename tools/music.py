import logging
import random
from typing import Annotated, Any, Literal

from langchain.tools import tool
from pydantic import Field

from services.cd_service import get_cd_records

logger = logging.getLogger(__name__)


@tool
def retrieve_music_context(
    mode: Literal["albums", "cd_collection"] = "albums",
    limit: Annotated[int, Field(ge=1, le=50)] = 5,
) -> dict[str, Any]:
    """Get album and artist names from Nenad's CD collection.

    Use albums for recommendations and cd_collection for collection questions.
    Album recommendations contain five randomly selected albums from the full collection.
    The collection does not provide song-level information.
    """
    try:
        items = get_cd_records()
        random.shuffle(items)
        items = items[:5] if mode == "albums" else items[:limit]
        items = [{"album": item["album"], "artist": item["artist"]} for item in items]
        return {"status": "success" if items else "empty", "mode": mode, "items": items}
    except Exception:
        logger.exception("Music retrieval failed")
        return {"status": "error", "mode": mode, "items": [], "message": "Music information is temporarily unavailable."}

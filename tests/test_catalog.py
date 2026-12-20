import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from persistence import Base, CD, Movie
from tools.music import retrieve_music_context
from tools.movies import retrieve_movie_context
from services.catalog_metadata import lookup_movie


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine, expire_on_commit=False)
        db = self.sessions()
        db.add_all([CD(name=f"Album {n}", artist="Artist", have=bool(n % 2)) for n in range(8)])
        db.add(Movie(title="Film", year=2020, metadata_json={"genres": ["Drama"], "directors": ["Director"]}))
        db.commit()
        db.close()

    def tearDown(self):
        self.engine.dispose()

    def test_five_random_albums(self):
        with patch("services.cd_service.get_db_session", self.sessions):
            albums = retrieve_music_context.invoke({"mode": "albums"})
        self.assertEqual(len(albums["items"]), 5)
        self.assertEqual(len({x["album"] for x in albums["items"]}), 5)
        self.assertTrue(all(set(item) == {"album", "artist"} for item in albums["items"]))
        with patch("services.cd_service.get_db_session", self.sessions):
            collection = retrieve_music_context.invoke({"mode": "cd_collection", "limit": 50})
        self.assertEqual(len(collection["items"]), 8)
        self.assertTrue(all(set(item) == {"album", "artist"} for item in collection["items"]))

    def test_movie_genre_and_director(self):
        with patch("tools.movies.get_db_session", self.sessions):
            self.assertEqual(retrieve_movie_context.invoke({"mode": "genre", "genre": "drama"})["items"][0]["title"], "Film")
            self.assertEqual(retrieve_movie_context.invoke({"mode": "director", "director": "director"})["items"][0]["title"], "Film")

    @patch("services.catalog_metadata.requests.get")
    @patch.dict("os.environ", {"TMBD_READ_ACCESS_TOKEN": "test"})
    def test_movie_does_not_match_wrong_year(self, get):
        get.return_value.json.return_value = {"results": [{"id": 1, "title": "Film", "release_date": "2018-01-01"}]}
        self.assertIsNone(lookup_movie("Film", 2020))
        self.assertEqual(get.call_count, 2)


class CatalogRouteTests(unittest.TestCase):
    def setUp(self):
        from sqlalchemy.pool import StaticPool
        from fastapi.testclient import TestClient
        import app
        import cd_routes

        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        sessions = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.db_patch = patch.object(cd_routes, "_db", sessions)
        self.enrich_patch = patch.object(cd_routes, "enrich")
        self.db_patch.start()
        self.enrich_patch.start()
        app.app.dependency_overrides[cd_routes.require_cd_auth] = lambda: {}
        self.app = app.app
        self.client = TestClient(self.app)

    def tearDown(self):
        self.app.dependency_overrides.clear()
        self.db_patch.stop()
        self.enrich_patch.stop()
        self.engine.dispose()

    def test_film_crud_and_duplicate(self):
        payload = {"title": "A Film", "year": 2020, "added_date": "2026-01-02"}
        created = self.client.post("/cd-api/movies", json=payload)
        self.assertEqual(created.status_code, 201)
        movie_id = created.json()["id"]
        self.assertEqual(self.client.post("/cd-api/movies", json=payload).status_code, 409)
        self.assertEqual(len(self.client.get("/cd-api/movies").json()), 1)
        payload["title"] = "Another Film"
        self.assertEqual(self.client.put(f"/cd-api/movies/{movie_id}", json=payload).json()["title"], "Another Film")
        self.assertEqual(self.client.delete(f"/cd-api/movies/{movie_id}").status_code, 204)
        self.assertEqual(self.client.get("/cd-api/movies").json(), [])

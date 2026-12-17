"""Run in the CMS environment: it has PostgreSQL for tests. See README.md."""
import os
import pathlib
import shutil
import tempfile
import unittest

import pgserver
import psycopg

SQL = sorted((pathlib.Path(__file__).parent.parent / "CMS/core/schemas").glob("website_v*.sql"))
folder = tempfile.mkdtemp()
server = pgserver.get_server(folder)
url = psycopg.conninfo.make_conninfo(server.get_uri(), options="-csearch_path=site")
with psycopg.connect(url) as conn:
    conn.execute("CREATE SCHEMA site")
    for file in SQL:
        conn.execute(file.read_text(encoding="utf-8"))
    conn.execute("INSERT INTO websites (domain, name) VALUES ('a.com', 'A'), ('b.com', 'B')")
os.environ.update(DATABASE_URL=url, SECRET_KEY="s", SERVICE_KEY="k")

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402


def tearDownModule():
    server.cleanup()
    shutil.rmtree(folder, True)


class WebsiteBackend(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = cls.enterClassContext(TestClient(main.app)) if hasattr(cls, "enterClassContext") else None
        if cls.client is None:  # Python 3.10
            cls.client = TestClient(main.app)
            cls.client.__enter__()
            cls.addClassCleanup(cls.client.__exit__, None, None, None)

    def setUp(self):
        main.attempts.clear()

    def ask(self, method, path, site=1, token="", key="k", **data):
        headers = {"Authorization": f"Bearer {key}", "X-Website-Id": str(site), "X-User-Token": token}
        return self.client.request(method, path, headers=headers, json=data or None)

    def user(self, name, site=1):
        return self.ask("POST", "/register", site, username=name, password="password-1").json()["token"]

    def test_accounts(self):
        self.assertEqual(self.client.get("/health").status_code, 200)
        self.assertEqual(self.ask("POST", "/login", key="bad", username="abc", password="password-1").status_code, 401)
        self.user("Nidhal")
        again = self.ask("POST", "/register", username="nidhal", password="password-1")
        self.assertEqual(again.status_code, 409)
        self.assertEqual(self.ask("POST", "/login", username="NIDHAL", password="password-1").status_code, 200)
        self.assertEqual(self.ask("POST", "/login", username="nidhal", password="password-2").status_code, 401)
        self.assertEqual(self.ask("POST", "/login", 2, username="nidhal", password="password-1").status_code, 401)
        self.assertEqual(self.ask("POST", "/register", 99, username="abc", password="password-1").status_code, 404)
        self.assertEqual(self.ask("POST", "/register", username="a b", password="password-1").status_code, 422)

    def test_token_is_for_one_website(self):
        token = self.user("one")
        self.assertEqual(self.ask("GET", "/me", token=token).json(), {"username": "one"})
        self.assertEqual(self.ask("GET", "/me", 2, token).status_code, 401)
        self.assertEqual(self.ask("GET", "/me", token=token + "x").status_code, 401)

    def test_login_limit(self):
        codes = [self.ask("POST", "/login", username="zzz", password="password-1").status_code for _ in range(11)]
        self.assertEqual(codes[-2:], [401, 429])

    def test_saved_things(self):
        token, other = self.user("two"), self.user("three")
        for path, data in (("/history/7", {"episode": 2, "position": 30}), ("/favorites/7", {}), ("/ratings/7", {"score": 8})):
            self.assertEqual(self.ask("PUT", path, token=token, **data).status_code, 204, path)
        self.ask("PUT", "/history/7", token=token, episode=3, position=5)
        self.ask("PUT", "/ratings/7", token=other, score=5)
        self.assertEqual(self.ask("GET", "/history", token=token).json()[0]["episode"], 3)
        mine = {"favorite": True, "score": 8, "episode": 3, "position": 5}
        self.assertEqual(self.ask("GET", "/titles/7/mine", token=token).json(), mine)
        self.assertEqual(self.ask("GET", "/titles/7/rating").json(), {"score": 6.5, "votes": 2})
        self.assertEqual(self.ask("GET", "/titles/7/rating", 2).json(), {"score": None, "votes": 0})
        self.ask("DELETE", "/favorites/7", token=token)
        self.assertEqual(self.ask("GET", "/favorites", token=token).json(), [])
        self.assertEqual(self.ask("PUT", "/ratings/7", token=token, score=11).status_code, 422)
        self.assertEqual(self.ask("POST", "/reports", kind="broken", title=7, message="x").status_code, 204)
        self.assertEqual(self.ask("POST", "/reports", kind="complaint", message="x").status_code, 422)
        self.assertEqual(self.ask("POST", "/reports", kind="complaint", message="x", contact="a@b.co").status_code, 204)


if __name__ == "__main__":
    unittest.main()

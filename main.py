"""Website backend. One program supplies many websites.

Only the template server uses it: Authorization: Bearer SERVICE_KEY + X-Website-Id.
A visitor who is logged in also has X-User-Token.
"""
import hmac
import os
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import Depends, FastAPI, Header, HTTPException, Path
from itsdangerous import BadData, URLSafeTimedSerializer
from psycopg.errors import ForeignKeyViolation, UniqueViolation
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field, StringConstraints

SERVICE_KEY = os.environ["SERVICE_KEY"]
TOKEN_AGE = 30 * 24 * 60 * 60
tokens = URLSafeTimedSerializer(os.environ["SECRET_KEY"], salt="visitor")
hasher = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)  # 19 MB for each login
NO_USER = hasher.hash("no user")  # the same work when the user does not exist
pool = ConnectionPool(
    os.environ["DATABASE_URL"], min_size=0, max_size=5, open=False,
    kwargs={"row_factory": dict_row, "prepare_threshold": None},
)


@asynccontextmanager
async def lifespan(app):
    pool.open()
    yield
    pool.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def run(query, *values):
    with pool.connection() as conn:
        cursor = conn.execute(query, values)
        return cursor.fetchall() if cursor.description else []


# Who asks


def website(
    authorization: Annotated[str, Header()] = "", x_website_id: Annotated[int, Header(ge=1)] = ...
):
    if not hmac.compare_digest(authorization.encode(), f"Bearer {SERVICE_KEY}".encode()):
        raise HTTPException(401, "wrong_key")
    return x_website_id


Website = Annotated[int, Depends(website)]


def visitor(site: Website, x_user_token: Annotated[str, Header()] = ""):
    try:
        user_id, token_site = tokens.loads(x_user_token, max_age=TOKEN_AGE)
    except (BadData, ValueError, TypeError):
        raise HTTPException(401, "login_necessary") from None
    rows = run("SELECT id, username FROM users WHERE id = %s AND website_id = %s AND is_active", user_id, site)
    if token_site != site or not rows:
        raise HTTPException(401, "login_necessary")
    return rows[0]


Visitor = Annotated[dict, Depends(visitor)]
Id = Annotated[int, Path(ge=1, le=2**62)]

attempts = defaultdict(deque)


def limit(key, maximum, seconds):
    now = time.monotonic()
    if len(attempts) > 10_000:
        attempts.clear()
    times = attempts[key]
    while times and now - times[0] > seconds:
        times.popleft()
    if len(times) >= maximum:
        raise HTTPException(429, "too_many_attempts")
    times.append(now)


# Accounts


class Account(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[\w.-]{3,30}$")]
    password: Annotated[str, Field(min_length=8, max_length=200)]


def session(user_id, username, site):
    return {"username": username, "token": tokens.dumps([user_id, site])}


@app.post("/register")
def register(data: Account, site: Website, x_visitor_ip: Annotated[str, Header()] = ""):
    limit(("register", site, x_visitor_ip), 10, 3600)
    try:
        row = run(
            "INSERT INTO users (website_id, username, password_hash) VALUES (%s, %s, %s) RETURNING id",
            site, data.username, hasher.hash(data.password),
        )[0]
    except UniqueViolation:
        raise HTTPException(409, "username_exists") from None
    except ForeignKeyViolation:
        raise HTTPException(404, "website_unknown") from None
    return session(row["id"], data.username, site)


@app.post("/login")
def login(data: Account, site: Website, x_visitor_ip: Annotated[str, Header()] = ""):
    limit(("login", site, data.username.lower()), 10, 900)
    limit(("login-ip", site, x_visitor_ip), 50, 900)
    rows = run(
        "SELECT id, username, password_hash, is_active FROM users WHERE website_id = %s AND lower(username) = lower(%s)",
        site, data.username,
    )
    try:
        hasher.verify(rows[0]["password_hash"] if rows else NO_USER, data.password)
    except VerificationError:
        rows = []
    if not rows or not rows[0]["is_active"]:
        raise HTTPException(401, "wrong_login")
    return session(rows[0]["id"], rows[0]["username"], site)


@app.get("/me")
def me(user: Visitor):
    return {"username": user["username"]}


# What the visitor saves


class Progress(BaseModel):
    episode: Annotated[int, Field(ge=1, le=100_000)]
    position: Annotated[int, Field(ge=0, le=1_000_000)] = 0


class Rating(BaseModel):
    score: Annotated[int, Field(ge=1, le=10)]


@app.get("/history")
def history(user: Visitor):
    return run(
        "SELECT title_id, episode_id AS episode, position, updated_at FROM history"
        " WHERE user_id = %s ORDER BY updated_at DESC LIMIT 50", user["id"],
    )


@app.put("/history/{title}", status_code=204)
def save_history(title: Id, data: Progress, user: Visitor, site: Website):
    run(
        "INSERT INTO history (website_id, user_id, title_id, episode_id, position) VALUES (%s, %s, %s, %s, %s)"
        " ON CONFLICT (user_id, title_id) DO UPDATE"
        " SET episode_id = excluded.episode_id, position = excluded.position, updated_at = now()",
        site, user["id"], title, data.episode, data.position,
    )


@app.get("/favorites")
def favorites(user: Visitor):
    return run(
        "SELECT title_id, created_at FROM favorites WHERE user_id = %s ORDER BY created_at DESC LIMIT 200", user["id"]
    )


@app.put("/favorites/{title}", status_code=204)
def add_favorite(title: Id, user: Visitor, site: Website):
    run(
        "INSERT INTO favorites (website_id, user_id, title_id) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
        site, user["id"], title,
    )


@app.delete("/favorites/{title}", status_code=204)
def remove_favorite(title: Id, user: Visitor):
    run("DELETE FROM favorites WHERE user_id = %s AND title_id = %s", user["id"], title)


@app.put("/ratings/{title}", status_code=204)
def rate(title: Id, data: Rating, user: Visitor, site: Website):
    run(
        "INSERT INTO ratings (website_id, user_id, title_id, score) VALUES (%s, %s, %s, %s)"
        " ON CONFLICT (user_id, title_id) DO UPDATE SET score = excluded.score, updated_at = now()",
        site, user["id"], title, data.score,
    )


@app.get("/titles/{title}/rating")
def title_rating(title: Id, site: Website):
    return run(
        "SELECT round(avg(score), 1)::float AS score, count(*) AS votes FROM ratings"
        " WHERE website_id = %s AND title_id = %s", site, title,
    )[0]


@app.get("/titles/{title}/mine")
def my_title(title: Id, user: Visitor):
    mine = (user["id"], title)
    return run(
        "SELECT EXISTS (SELECT 1 FROM favorites WHERE user_id = %s AND title_id = %s) AS favorite,"
        " (SELECT score FROM ratings WHERE user_id = %s AND title_id = %s) AS score,"
        " (SELECT episode_id FROM history WHERE user_id = %s AND title_id = %s) AS episode,"
        " (SELECT position FROM history WHERE user_id = %s AND title_id = %s) AS position",
        *mine, *mine, *mine, *mine,
    )[0]


class Report(BaseModel):
    title: Annotated[int, Field(ge=1, le=2**62)] | None = None
    kind: Literal["broken", "complaint", "other"]
    message: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] = ""
    contact: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ""


@app.post("/reports", status_code=204)
def report(data: Report, site: Website, x_visitor_ip: Annotated[str, Header()] = ""):
    if data.kind == "complaint" and not data.contact:
        raise HTTPException(422, "contact_necessary")
    limit(("report", site, x_visitor_ip), 10, 3600)
    run(
        "INSERT INTO reports (website_id, title_id, kind, message, contact) VALUES (%s, %s, %s, %s, %s)",
        site, data.title, data.kind, data.message, data.contact,
    )


@app.get("/health")
def health():
    run("SELECT 1 FROM websites LIMIT 1")
    return {"status": "ok"}


if __name__ == "__main__":  # Railway: python main.py
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), proxy_headers=True)

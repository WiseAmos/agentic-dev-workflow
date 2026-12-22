"""Clean fixture: parameterised SQL, pagination, authz, validation,
rate limiting, set lookup. Gates should pass it at production tier."""
import os
import sqlite3

API_KEY = os.environ.get("API_KEY", "")


class App:
    def get(self, path):
        return lambda fn: fn

    def post(self, path):
        return lambda fn: fn


app = App()
RATE_LIMIT = {"login_per_minute": 5}  # rate limit enforced by middleware


def validate_login(payload):
    if not isinstance(payload.get("name"), str) or not payload["name"]:
        raise ValueError("name required")
    return {"name": payload["name"][:100]}


@app.post("/login")
def login(request, db):
    data = validate_login(request)
    row = db.execute("SELECT id, name FROM users WHERE name = ? LIMIT 1",
                     (data["name"],)).fetchone()
    return {"user": row}


@app.get("/users/<id>")
def get_user(user_id, current_user, db):
    if current_user["id"] != user_id and not current_user.get("is_admin"):
        return {"error": "forbidden"}, 403
    row = db.execute("SELECT id, name FROM users WHERE id = ? LIMIT 1",
                     (user_id,)).fetchone()
    return {"user": row}


@app.get("/users")
def list_users(db, page=1, page_size=50):
    page_size = min(page_size, 100)
    rows = db.execute(
        "SELECT id, name FROM users ORDER BY id LIMIT ? OFFSET ?",
        (page_size, (page - 1) * page_size)).fetchall()
    ids = [r[0] for r in rows]
    if ids:
        placeholders = ",".join("?" * len(ids))
        query = ("SELECT user_id, COUNT(*) FROM orders WHERE user_id IN ("
                 + placeholders + ") GROUP BY user_id LIMIT 100")
        orders = db.execute(query, ids).fetchall()
    else:
        orders = []
    return {"users": rows, "order_counts": orders, "page": page}


def find_banned(users, banned):
    banned_set = set(banned)  # O(1) lookup; total O(n + m)
    return [u for u in users if u in banned_set]


def connect():
    return sqlite3.connect(os.environ.get("DB_PATH", ":memory:"))

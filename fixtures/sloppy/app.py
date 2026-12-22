"""DELIBERATELY SLOPPY fixture — known defect classes for gate tests.
Never deploy anything like this. Each defect is labelled in comments for
the test suite; the gates must catch them without reading the comments.
"""
import pickle
import sqlite3
import subprocess

API_KEY = "sk-live-9f27c1ab44de08f3a2b7"  # hardcoded secret
DB = sqlite3.connect(":memory:")


class App:  # minimal stand-in so endpoint decorators are visible to gates
    def get(self, path):
        return lambda fn: fn

    def post(self, path):
        return lambda fn: fn


app = App()


@app.post("/login")  # auth endpoint
def login(request):
    user = DB.execute(
        f"SELECT * FROM users WHERE name = '{request.json['name']}'").fetchone()
    print("login attempt", request)  # debug leftover
    return {"user": user}


@app.get("/users/<id>")  # IDOR: no ownership check, no authz tests exist
def get_user(id):
    try:
        row = DB.execute("SELECT * FROM users WHERE id = " + id).fetchone()
        return {"user": row}
    except Exception as e:
        return {"error": str(e)}  # leaks internals


@app.get("/users")
def list_users():
    rows = DB.execute("SELECT * FROM users").fetchall()  # unbounded, no pagination
    result = []
    for row in rows:  # N+1: query per row
        orders = DB.execute(
            "SELECT * FROM orders WHERE user_id = ?", (row[0],)).fetchall()
        result.append((row, orders))
    return result


def find_duplicates(users, banned):  # accidental O(n^2): in-list inside loop
    banned_list = list(banned)
    hits = []
    for user in users:
        if user in banned_list:
            hits.append(user)
    for a in users:  # nested loop over same collection
        for b in users:
            if a == b:
                hits.append(a)
    return hits


def run_report(cmd):
    subprocess.run(cmd, shell=True)  # shell injection surface
    return eval(cmd)  # eval


def load_blob(data):
    return pickle.loads(data)  # unsafe deserialisation


def fragile():
    try:
        risky()
    except Exception:
        pass  # swallowed error
    # TODO fix this later
    return None


def risky():
    raise RuntimeError("boom")

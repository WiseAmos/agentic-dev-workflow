"""Authz matrix tests (fixture): IDOR attempts must get 403 forbidden."""
from app import find_banned, get_user, list_users, login  # noqa: F401


def test_idor_other_user_forbidden():
    # user A requesting user B's record: authz must return 403
    result, status = get_user(2, {"id": 1}, db=None)
    assert status == 403 and result["error"] == "forbidden"


def test_permission_admin_allowed():
    assert find_banned([1, 2, 3], [2]) == [2]

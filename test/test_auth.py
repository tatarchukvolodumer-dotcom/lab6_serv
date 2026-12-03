from models import User


def test_health_endpoints(client):
    live_res = client.get("/healthz/live")
    assert live_res.status_code == 200
    assert live_res.json["status"] == "alive"

    ready_res = client.get("/healthz/ready")
    assert ready_res.status_code == 200
    assert ready_res.json["status"] == "ready"


def test_register_and_login_with_argon2(client, app):
    reg_res = client.post(
        "/register",
        json={
            "name": "Volodymyr",
            "username": "volodymyr",
            "password": "StrongPassword123",
        },
    )
    assert reg_res.status_code == 201
    assert reg_res.json["role"] == "user"
    assert reg_res.json["balance"] == 0.0

    with app.app_context():
        db_user = User.query.filter_by(username="volodymyr").first()
        assert db_user is not None
        assert db_user.password_hash != "StrongPassword123"
        assert db_user.password_hash.startswith("$argon2")

    login_res = client.post(
        "/login",
        json={"username": "volodymyr", "password": "StrongPassword123"},
    )
    assert login_res.status_code == 200
    assert "access_token" in login_res.json

    bad_login_res = client.post(
        "/login",
        json={"username": "volodymyr", "password": "WrongPassword"},
    )
    assert bad_login_res.status_code == 401


def test_protected_routes_require_valid_jwt(client):
    res_no_token = client.get("/users")
    assert res_no_token.status_code == 401

    res_bad_token = client.get(
        "/users",
        headers={"Authorization": "Bearer invalid.jwt.token"},
    )
    assert res_bad_token.status_code == 401


def test_rbac_user_permissions_and_isolation(client, regular_user, second_user):
    # Не має доступу до списку всіх користувачів
    assert client.get("/users", headers=regular_user["headers"]).status_code == 403

    # Не може створити глобальну категорію
    global_cat_res = client.post(
        "/category/global",
        headers=regular_user["headers"],
        json={"name": "Global Food"},
    )
    assert global_cat_res.status_code == 403

    # Доступ до чужого профілю та рахунку повертає 404
    assert (
        client.get(
            f"/user/{second_user['id']}", headers=regular_user["headers"]
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/account/{second_user['id']}", headers=regular_user["headers"]
        ).status_code
        == 404
    )

    # Створює свою категорію і витрату зі списанням балансу (100.0 - 40.0 = 60.0)
    cat_res = client.post(
        "/category",
        headers=regular_user["headers"],
        json={"name": "Coffee"},
    )
    assert cat_res.status_code == 201
    cat_id = cat_res.json["id"]

    rec_res = client.post(
        "/record",
        headers=regular_user["headers"],
        json={"user_id": regular_user["id"], "category_id": cat_id, "amount": 40.0},
    )
    assert rec_res.status_code == 201
    assert rec_res.json["remaining_balance"] == 60.0

    # Нестача коштів повертає 400 insufficient_funds
    fail_res = client.post(
        "/record",
        headers=regular_user["headers"],
        json={"user_id": regular_user["id"], "category_id": cat_id, "amount": 500.0},
    )
    assert fail_res.status_code == 400
    assert fail_res.json["error"] == "insufficient_funds"

    # Фільтрація записів повертає лише власні записи користувача
    list_res = client.get(
        f"/record?user_id={second_user['id']}",
        headers=regular_user["headers"],
    )
    assert list_res.status_code == 200
    assert all(item["user_id"] == regular_user["id"] for item in list_res.json)


def test_rbac_auditor_read_only(client, auditor_user, regular_user):
    assert client.get("/users", headers=auditor_user["headers"]).status_code == 200
    assert (
        client.get(
            f"/user/{regular_user['id']}", headers=auditor_user["headers"]
        ).status_code
        == 200
    )

    # На будь-які спроби запису / модифікації отримує 403
    write_cat = client.post(
        "/category",
        headers=auditor_user["headers"],
        json={"name": "Audit Write"},
    )
    assert write_cat.status_code == 403

    write_rec = client.post(
        "/record",
        headers=auditor_user["headers"],
        json={"user_id": regular_user["id"], "category_id": 1, "amount": 10.0},
    )
    assert write_rec.status_code == 403


def test_rbac_admin_full_access(client, admin_user, regular_user):
    cat_res = client.post(
        "/category/global",
        headers=admin_user["headers"],
        json={"name": "Utilities"},
    )
    assert cat_res.status_code == 201
    assert cat_res.json["is_global"] is True

    role_res = client.patch(
        f"/user/{regular_user['id']}/role",
        headers=admin_user["headers"],
        json={"role": "auditor"},
    )
    assert role_res.status_code == 200
    assert role_res.json["role"] == "auditor"

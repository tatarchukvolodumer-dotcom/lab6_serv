import os

import pytest
from auth import hash_password
from flask_jwt_extended import create_access_token
from main import create_app
from models import Account, User, db


@pytest.fixture()
def app():
    test_db_url = os.getenv(
        "TEST_DATABASE_URL",
        os.getenv(
            "DATABASE_URL",
            "postgresql+psycopg://lab3_user:lab3_pass@localhost:5432/lab3_db",
        ),
    )
    flask_app = create_app()
    flask_app.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI=test_db_url,
        JWT_SECRET_KEY=os.getenv("JWT_SECRET_KEY", "test-jwt-secret-key"),
    )

    with flask_app.app_context():
        db.create_all()
        yield flask_app
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def client(app):
    return app.test_client()


def _make_user(
    name: str, username: str, password: str, role: str, balance: float = 0.0
) -> User:
    user = User(
        name=name,
        username=username,
        password_hash=hash_password(password),
        role=role,
    )
    user.account = Account(balance=balance)
    db.session.add(user)
    db.session.commit()
    return user


def _auth_header(user: User) -> dict[str, str]:
    token = create_access_token(
        identity=str(user.id),
        additional_claims={
            "roles": [user.role],
            "role": user.role,
            "username": user.username,
        },
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def regular_user(app):
    with app.app_context():
        user = _make_user("Regular User", "user1", "Pass123!", "user", balance=100.0)
        return {
            "id": user.id,
            "username": "user1",
            "password": "Pass123!",
            "headers": _auth_header(user),
        }


@pytest.fixture()
def second_user(app):
    with app.app_context():
        user = _make_user("Second User", "user2", "Pass123!", "user", balance=200.0)
        return {
            "id": user.id,
            "username": "user2",
            "password": "Pass123!",
            "headers": _auth_header(user),
        }


@pytest.fixture()
def auditor_user(app):
    with app.app_context():
        user = _make_user(
            "Auditor User", "auditor1", "Pass123!", "auditor", balance=0.0
        )
        return {
            "id": user.id,
            "username": "auditor1",
            "password": "Pass123!",
            "headers": _auth_header(user),
        }


@pytest.fixture()
def admin_user(app):
    with app.app_context():
        user = _make_user("Admin User", "admin1", "Pass123!", "admin", balance=500.0)
        return {
            "id": user.id,
            "username": "admin1",
            "password": "Pass123!",
            "headers": _auth_header(user),
        }

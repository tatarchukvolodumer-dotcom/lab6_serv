import os
import time
from datetime import UTC, datetime, timedelta

from auth import hash_password, roles_required, verify_password
from flask import Flask, g, jsonify, request
from flask_jwt_extended import (
    JWTManager,
    create_access_token,
    get_jwt,
    get_jwt_identity,
    jwt_required,
)
from flask_migrate import Migrate
from marshmallow import ValidationError
from models import User, db
from opentelemetry import trace
from schemas import (
    CreateUserDTO,
    LoginDTO,
    LoginSchema,
    RegisterDTO,
    RegisterSchema,
    RoleUpdateDTO,
    RoleUpdateSchema,
    UserCreateSchema,
)
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from telemetry import init_telemetry

DEFAULT_USER_DB_URL = (
    "postgresql+psycopg://user_svc_user:user_svc_pass@localhost:5433/user_db"
)


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv(
        "DATABASE_URL", DEFAULT_USER_DB_URL
    )
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["JWT_SECRET_KEY"] = os.getenv(
        "JWT_SECRET_KEY", "dev-jwt-secret-change-me-32chars"
    )
    app.config["JWT_ACCESS_TOKEN_EXPIRES"] = timedelta(hours=2)

    db.init_app(app)
    Migrate(app, db)
    jwt = JWTManager(app)

    tracer, meter, logger = init_telemetry("user_service", flask_app=app)

    http_requests_counter = meter.create_counter(
        name="user_service_http_requests_total",
        description="Total HTTP requests handled by user_service",
    )
    http_request_duration = meter.create_histogram(
        name="user_service_http_request_duration_seconds",
        description="HTTP request latency in seconds for user_service",
        unit="s",
    )
    auth_events_counter = meter.create_counter(
        name="user_service_auth_events_total",
        description="Authentication and user lifecycle events",
    )

    @app.before_request
    def start_timer():
        g.start_time = time.perf_counter()

    @app.after_request
    def record_metrics_and_log(response):
        duration = time.perf_counter() - getattr(g, "start_time", time.perf_counter())
        route = request.url_rule.rule if request.url_rule else request.path
        attrs = {
            "method": request.method,
            "route": route,
            "status_code": str(response.status_code),
        }
        http_requests_counter.add(1, attrs)
        http_request_duration.record(duration, attrs)
        logger.info(
            "HTTP %s %s -> %s (%.4fs)",
            request.method,
            request.path,
            response.status_code,
            duration,
        )
        return response

    register_schema = RegisterSchema()
    login_schema = LoginSchema()
    role_update_schema = RoleUpdateSchema()
    user_create_schema = UserCreateSchema()

    def error_response(
        error_code: str,
        message: str,
        status_code: int,
        details: dict | None = None,
    ):
        payload = {"error": error_code, "message": message}
        if details is not None:
            payload["details"] = details
        return jsonify(payload), status_code

    @jwt.unauthorized_loader
    def handle_missing_token(reason: str):
        return error_response("unauthorized", reason, 401)

    @jwt.invalid_token_loader
    def handle_invalid_token(reason: str):
        return error_response("unauthorized", reason, 401)

    @jwt.expired_token_loader
    def handle_expired_token(jwt_header: dict, jwt_payload: dict):
        return error_response("unauthorized", "Token has expired", 401)

    def current_user_id() -> int:
        return int(get_jwt_identity())

    def current_roles() -> list[str]:
        claims = get_jwt()
        roles = claims.get("roles", [])
        return roles if isinstance(roles, list) else []

    def is_admin() -> bool:
        return "admin" in current_roles()

    def is_auditor() -> bool:
        return "auditor" in current_roles()

    def parse_json_body():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return None, error_response(
                "invalid_request", "Request body must be a JSON object", 400
            )
        return data, None

    @app.route("/healthz/live", methods=["GET"])
    def liveness_check():
        return jsonify(
            {
                "service": "user_service",
                "status": "alive",
                "timestamp": datetime.now(UTC).isoformat(),
            }
        ), 200

    @app.route("/healthz/ready", methods=["GET"])
    def readiness_check():
        try:
            db.session.execute(text("SELECT 1"))
        except SQLAlchemyError as exc:
            return jsonify(
                {
                    "service": "user_service",
                    "status": "not_ready",
                    "database": "postgres",
                    "error": str(exc),
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            ), 503

        return jsonify(
            {
                "service": "user_service",
                "status": "ready",
                "database": "postgres",
                "timestamp": datetime.now(UTC).isoformat(),
            }
        ), 200

    @app.route("/register", methods=["POST"])
    def register():
        raw_data, body_err = parse_json_body()
        if body_err:
            return body_err

        try:
            dto: RegisterDTO = register_schema.load(raw_data)
        except ValidationError as err:
            return error_response(
                "validation_error",
                "Invalid registration payload",
                400,
                err.messages,
            )

        normalized_username = dto.username.strip().lower()
        if User.query.filter_by(username=normalized_username).first():
            auth_events_counter.add(1, {"event": "register", "outcome": "conflict"})
            return error_response("conflict", "Username already exists", 409)

        with tracer.start_as_current_span("user.create_record") as span:
            span.set_attribute("user.username", normalized_username)
            user = User(
                name=dto.name.strip(),
                username=normalized_username,
                password_hash=hash_password(dto.password),
                role="user",
            )
            db.session.add(user)
            db.session.commit()
            span.set_attribute("user.id", user.id)

        auth_events_counter.add(1, {"event": "register", "outcome": "success"})
        logger.info("Registered user id=%s username=%s", user.id, user.username)
        return jsonify(user.to_dict()), 201

    @app.route("/login", methods=["POST"])
    def login():
        raw_data, body_err = parse_json_body()
        if body_err:
            return body_err

        try:
            dto: LoginDTO = login_schema.load(raw_data)
        except ValidationError as err:
            return error_response(
                "validation_error", "Invalid login payload", 400, err.messages
            )

        normalized_username = dto.username.strip().lower()
        user = User.query.filter_by(username=normalized_username).first()

        if user is None or not verify_password(dto.password, user.password_hash):
            auth_events_counter.add(1, {"event": "login", "outcome": "failed"})
            logger.warning("Failed login attempt for username=%s", normalized_username)
            return error_response("unauthorized", "Invalid username or password", 401)

        access_token = create_access_token(
            identity=str(user.id),
            additional_claims={
                "roles": [user.role],
                "role": user.role,
                "username": user.username,
            },
        )
        auth_events_counter.add(1, {"event": "login", "outcome": "success"})
        current_span = trace.get_current_span()
        current_span.set_attribute("user.id", user.id)
        logger.info("User logged in id=%s username=%s", user.id, user.username)
        return jsonify(
            {
                "access_token": access_token,
                "user": user.to_dict(),
            }
        ), 200

    @app.route("/users", methods=["GET"])
    @roles_required("auditor", "admin")
    def get_users():
        all_users = User.query.order_by(User.id).all()
        return jsonify([u.to_dict() for u in all_users]), 200

    @app.route("/user/<int:user_id>", methods=["GET"])
    @jwt_required()
    def get_user(user_id: int):
        uid = current_user_id()
        if not (is_admin() or is_auditor() or uid == user_id):
            return error_response("not_found", f"User with id {user_id} not found", 404)

        user = db.session.get(User, user_id)
        if not user:
            return error_response("not_found", f"User with id {user_id} not found", 404)
        return jsonify(user.to_dict()), 200

    @app.route("/user", methods=["POST"])
    @roles_required("admin")
    def create_user():
        raw_data, body_err = parse_json_body()
        if body_err:
            return body_err

        try:
            dto: CreateUserDTO = user_create_schema.load(raw_data)
        except ValidationError as err:
            return error_response(
                "validation_error", "Invalid user payload", 400, err.messages
            )

        raw_username = (
            raw_data.get("username")
            if isinstance(raw_data.get("username"), str)
            and raw_data.get("username").strip()
            else f"{dto.name.strip().lower().replace(' ', '_')}_{int(datetime.now(UTC).timestamp())}"
        )
        raw_password = (
            raw_data.get("password")
            if isinstance(raw_data.get("password"), str)
            and len(raw_data.get("password")) >= 6
            else "changeme123"
        )
        raw_role = (
            raw_data.get("role")
            if raw_data.get("role") in ("user", "auditor", "admin")
            else "user"
        )

        normalized_username = raw_username.strip().lower()
        if User.query.filter_by(username=normalized_username).first():
            return error_response("conflict", "Username already exists", 409)

        user = User(
            name=dto.name,
            username=normalized_username,
            password_hash=hash_password(raw_password),
            role=raw_role,
        )
        db.session.add(user)
        db.session.commit()
        return jsonify(user.to_dict()), 201

    @app.route("/user/<int:user_id>/role", methods=["PUT", "PATCH"])
    @roles_required("admin")
    def update_user_role(user_id: int):
        raw_data, body_err = parse_json_body()
        if body_err:
            return body_err

        try:
            dto: RoleUpdateDTO = role_update_schema.load(raw_data)
        except ValidationError as err:
            return error_response(
                "validation_error", "Invalid role payload", 400, err.messages
            )

        user = db.session.get(User, user_id)
        if not user:
            return error_response("not_found", f"User with id {user_id} not found", 404)

        user.role = dto.role
        db.session.commit()
        logger.info("Updated role for user_id=%s to %s", user_id, dto.role)
        return jsonify(user.to_dict()), 200

    @app.route("/user/<int:user_id>", methods=["DELETE"])
    @roles_required("admin")
    def delete_user(user_id: int):
        user = db.session.get(User, user_id)
        if not user:
            return error_response("not_found", f"User with id {user_id} not found", 404)
        db.session.delete(user)
        db.session.commit()
        logger.info("Deleted user_id=%s", user_id)
        return "", 204

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8081)

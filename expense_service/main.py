import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import grpc
from flask import Flask, g, jsonify, request
from flask_jwt_extended import (
    JWTManager,
    get_jwt,
    get_jwt_identity,
    jwt_required,
)
from flask_migrate import Migrate
from marshmallow import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

SERVICE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SERVICE_DIR.parent
for p in (str(SERVICE_DIR), str(PROJECT_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from grpc_client import UserAuthGrpcClient
from models import Account, Category, Record, db
from schemas import (
    CategoryCreateSchema,
    CreateCategoryDTO,
    CreateRecordDTO,
    DepositAccountDTO,
    DepositSchema,
    RecordCreateSchema,
    RecordFilterDTO,
    RecordFilterSchema,
)
from telemetry import init_telemetry

DEFAULT_EXPENSE_DB_URL = (
    "postgresql+psycopg://expense_svc_user:expense_svc_pass@localhost:5434/expense_db"
)


def _extract_bearer_token() -> str | None:
    auth_header = request.headers.get("Authorization", "").strip()
    if not auth_header:
        return None
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return auth_header


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv(
        "DATABASE_URL", DEFAULT_EXPENSE_DB_URL
    )
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["JWT_SECRET_KEY"] = os.getenv(
        "JWT_SECRET_KEY", "dev-jwt-secret-change-me-32chars"
    )

    db.init_app(app)
    Migrate(app, db)
    jwt = JWTManager(app)

    tracer, meter, logger = init_telemetry(
        "expense_service", flask_app=app, instrument_grpc_client=True
    )
    auth_grpc = UserAuthGrpcClient()

    http_requests_counter = meter.create_counter(
        name="expense_service_http_requests_total",
        description="Total HTTP requests handled by expense_service",
    )
    http_request_duration = meter.create_histogram(
        name="expense_service_http_request_duration_seconds",
        description="HTTP request latency in seconds for expense_service",
        unit="s",
    )
    records_created_counter = meter.create_counter(
        name="expense_service_records_created_total",
        description="Total expense records created",
    )
    expense_amount_histogram = meter.create_histogram(
        name="expense_service_expense_amount",
        description="Distribution of created expense record amounts",
    )
    deposits_counter = meter.create_counter(
        name="expense_service_deposits_total",
        description="Total account deposit operations",
    )
    rpc_calls_counter = meter.create_counter(
        name="expense_service_rpc_calls_total",
        description="Total JSON-RPC method invocations",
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

    category_create_schema = CategoryCreateSchema()
    deposit_schema = DepositSchema()
    record_create_schema = RecordCreateSchema()
    record_filter_schema = RecordFilterSchema()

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

    def verify_via_grpc():
        token = _extract_bearer_token()
        if not token:
            return error_response("unauthorized", "Missing bearer token", 401)
        try:
            resp = auth_grpc.verify_token(token)
        except grpc.RpcError as exc:
            logger.error("gRPC VerifyToken error: %s", exc.details() or exc)
            return error_response(
                "service_unavailable",
                f"Auth gRPC check failed: {exc.details() or exc}",
                503,
            )
        if not resp.valid:
            return error_response(
                "unauthorized",
                resp.error or "Invalid token",
                401,
            )
        return None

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
                "service": "expense_service",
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
                    "service": "expense_service",
                    "status": "not_ready",
                    "database": "postgres",
                    "error": str(exc),
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            ), 503

        return jsonify(
            {
                "service": "expense_service",
                "status": "ready",
                "database": "postgres",
                "timestamp": datetime.now(UTC).isoformat(),
            }
        ), 200

    @app.route("/account/<int:user_id>", methods=["GET"])
    @jwt_required()
    def get_account(user_id: int):
        grpc_err = verify_via_grpc()
        if grpc_err:
            return grpc_err

        uid = current_user_id()
        if not (is_admin() or is_auditor() or uid == user_id):
            return error_response(
                "not_found", f"Account for user {user_id} not found", 404
            )

        account = Account.query.filter_by(user_id=user_id).first()
        if not account:
            account = Account(user_id=user_id, balance=0.0)
            db.session.add(account)
            db.session.commit()
        return jsonify(account.to_dict()), 200

    @app.route("/account/deposit", methods=["POST"])
    @app.route("/user/<int:user_id>/deposit", methods=["POST"])
    @jwt_required()
    def deposit_account(user_id: int | None = None):
        grpc_err = verify_via_grpc()
        if grpc_err:
            return grpc_err

        if is_auditor() and not is_admin():
            return error_response("forbidden", "Auditor role is read-only", 403)

        raw_data, body_err = parse_json_body()
        if body_err:
            return body_err

        payload = dict(raw_data)
        if user_id is not None:
            payload["user_id"] = user_id

        try:
            dto: DepositAccountDTO = deposit_schema.load(payload)
        except ValidationError as err:
            return error_response(
                "validation_error", "Invalid deposit payload", 400, err.messages
            )

        uid = current_user_id()
        if not is_admin() and dto.user_id != uid:
            return error_response(
                "not_found", f"Account for user {dto.user_id} not found", 404
            )

        with tracer.start_as_current_span("expense.deposit_account") as span:
            span.set_attribute("account.user_id", dto.user_id)
            span.set_attribute("deposit.amount", dto.amount)
            account = (
                Account.query.filter_by(user_id=dto.user_id).with_for_update().first()
            )
            if not account:
                account = Account(user_id=dto.user_id, balance=0.0)
                db.session.add(account)
                db.session.flush()

            account.balance = round(account.balance + dto.amount, 2)
            db.session.commit()

        deposits_counter.add(1, {"outcome": "success"})
        logger.info(
            "Deposited %.2f to user_id=%s (new balance=%.2f)",
            dto.amount,
            dto.user_id,
            account.balance,
        )
        return jsonify(account.to_dict()), 200

    @app.route("/category", methods=["GET"])
    @jwt_required()
    def get_categories():
        grpc_err = verify_via_grpc()
        if grpc_err:
            return grpc_err

        uid = current_user_id()
        if is_admin() or is_auditor():
            all_categories = Category.query.order_by(Category.id).all()
        else:
            all_categories = (
                Category.query.filter(
                    db.or_(
                        Category.is_global.is_(True),
                        Category.owner_id == uid,
                    )
                )
                .order_by(Category.id)
                .all()
            )
        return jsonify([c.to_dict() for c in all_categories]), 200

    @app.route("/category", methods=["POST"])
    @jwt_required()
    def create_category():
        grpc_err = verify_via_grpc()
        if grpc_err:
            return grpc_err

        if is_auditor() and not is_admin():
            return error_response("forbidden", "Auditor role is read-only", 403)

        raw_data, body_err = parse_json_body()
        if body_err:
            return body_err

        try:
            dto: CreateCategoryDTO = category_create_schema.load(raw_data)
        except ValidationError as err:
            return error_response(
                "validation_error", "Invalid category payload", 400, err.messages
            )

        uid = current_user_id()
        category = Category(
            name=dto.name,
            is_global=False,
            owner_id=uid,
        )
        db.session.add(category)
        db.session.commit()
        logger.info(
            "Created category id=%s name=%s for user_id=%s",
            category.id,
            category.name,
            uid,
        )
        return jsonify(category.to_dict()), 201

    @app.route("/category/global", methods=["POST"])
    @jwt_required()
    def create_global_category():
        grpc_err = verify_via_grpc()
        if grpc_err:
            return grpc_err

        if not is_admin():
            return error_response(
                "forbidden", "Access denied: insufficient privileges", 403
            )

        raw_data, body_err = parse_json_body()
        if body_err:
            return body_err

        try:
            dto: CreateCategoryDTO = category_create_schema.load(raw_data)
        except ValidationError as err:
            return error_response(
                "validation_error", "Invalid category payload", 400, err.messages
            )

        category = Category(
            name=dto.name,
            is_global=True,
            owner_id=None,
        )
        db.session.add(category)
        db.session.commit()
        return jsonify(category.to_dict()), 201

    @app.route("/category/<int:category_id>", methods=["DELETE"])
    @jwt_required()
    def delete_category(category_id: int):
        grpc_err = verify_via_grpc()
        if grpc_err:
            return grpc_err

        if not is_admin():
            return error_response(
                "forbidden", "Access denied: insufficient privileges", 403
            )

        category = db.session.get(Category, category_id)
        if not category:
            return error_response(
                "not_found", f"Category with id {category_id} not found", 404
            )
        db.session.delete(category)
        db.session.commit()
        return "", 204

    @app.route("/record", methods=["POST"])
    @jwt_required()
    def create_record():
        grpc_err = verify_via_grpc()
        if grpc_err:
            return grpc_err

        if is_auditor() and not is_admin():
            return error_response("forbidden", "Auditor role is read-only", 403)

        raw_data, body_err = parse_json_body()
        if body_err:
            return body_err

        try:
            dto: CreateRecordDTO = record_create_schema.load(raw_data)
        except ValidationError as err:
            return error_response(
                "validation_error", "Invalid record payload", 400, err.messages
            )

        uid = current_user_id()
        target_user_id = dto.user_id if is_admin() else uid
        if not is_admin() and dto.user_id != uid:
            return error_response(
                "not_found", f"User with id {dto.user_id} not found", 404
            )

        category = db.session.get(Category, dto.category_id)
        if not category:
            return error_response(
                "not_found", f"Category with id {dto.category_id} not found", 404
            )
        if not is_admin() and not category.is_global and category.owner_id != uid:
            return error_response(
                "not_found", f"Category with id {dto.category_id} not found", 404
            )

        with tracer.start_as_current_span("expense.create_record") as span:
            span.set_attribute("expense.user_id", target_user_id)
            span.set_attribute("expense.category_id", dto.category_id)
            span.set_attribute("expense.amount", dto.amount)

            account = (
                Account.query.filter_by(user_id=target_user_id)
                .with_for_update()
                .first()
            )
            if not account or round(account.balance, 2) < dto.amount:
                db.session.rollback()
                records_created_counter.add(
                    1, {"source": "rest", "outcome": "insufficient_funds"}
                )
                logger.warning(
                    "Insufficient funds for user_id=%s amount=%.2f",
                    target_user_id,
                    dto.amount,
                )
                return error_response(
                    "insufficient_funds",
                    "Insufficient account balance to create record",
                    400,
                )

            account.balance = round(account.balance - dto.amount, 2)
            record = Record(
                user_id=target_user_id,
                category_id=dto.category_id,
                amount=dto.amount,
            )
            db.session.add(record)
            db.session.commit()

        records_created_counter.add(1, {"source": "rest", "outcome": "success"})
        expense_amount_histogram.record(dto.amount, {"source": "rest"})
        logger.info(
            "Created expense record id=%s user_id=%s amount=%.2f",
            record.id,
            target_user_id,
            dto.amount,
        )

        response_payload = record.to_dict()
        response_payload["remaining_balance"] = account.balance
        return jsonify(response_payload), 201

    @app.route("/record/<int:record_id>", methods=["GET"])
    @jwt_required()
    def get_record(record_id: int):
        grpc_err = verify_via_grpc()
        if grpc_err:
            return grpc_err

        record = db.session.get(Record, record_id)
        if not record:
            return error_response(
                "not_found", f"Record with id {record_id} not found", 404
            )

        uid = current_user_id()
        if not (is_admin() or is_auditor() or record.user_id == uid):
            return error_response(
                "not_found", f"Record with id {record_id} not found", 404
            )

        return jsonify(record.to_dict()), 200

    @app.route("/record/<int:record_id>", methods=["DELETE"])
    @jwt_required()
    def delete_record(record_id: int):
        grpc_err = verify_via_grpc()
        if grpc_err:
            return grpc_err

        if is_auditor() and not is_admin():
            return error_response("forbidden", "Auditor role is read-only", 403)

        record = db.session.get(Record, record_id)
        if not record:
            return error_response(
                "not_found", f"Record with id {record_id} not found", 404
            )

        uid = current_user_id()
        if not is_admin() and record.user_id != uid:
            return error_response(
                "not_found", f"Record with id {record_id} not found", 404
            )

        db.session.delete(record)
        db.session.commit()
        return "", 204

    @app.route("/record", methods=["GET"])
    @jwt_required()
    def get_records():
        grpc_err = verify_via_grpc()
        if grpc_err:
            return grpc_err

        raw_params = {}
        if "user_id" in request.args:
            raw_params["user_id"] = request.args.get("user_id")
        if "category_id" in request.args:
            raw_params["category_id"] = request.args.get("category_id")

        try:
            dto: RecordFilterDTO = record_filter_schema.load(raw_params)
        except ValidationError as err:
            return error_response(
                "validation_error", "Invalid query parameters", 400, err.messages
            )

        uid = current_user_id()
        query = Record.query

        if is_admin() or is_auditor():
            if dto.user_id is not None:
                query = query.filter(Record.user_id == dto.user_id)
        else:
            query = query.filter(Record.user_id == uid)

        if dto.category_id is not None:
            query = query.filter(Record.category_id == dto.category_id)

        filtered = query.order_by(Record.id).all()
        return jsonify([r.to_dict() for r in filtered]), 200

    def _rpc_error(req_id, code: int, message: str, data=None):
        err = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        return {"jsonrpc": "2.0", "id": req_id, "error": err}

    def _rpc_result(req_id, result):
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _execute_single_rpc(call: dict, bearer_token: str | None) -> dict:
        if not isinstance(call, dict):
            rpc_calls_counter.add(1, {"method": "invalid", "outcome": "error"})
            return _rpc_error(None, -32600, "Invalid Request: item must be an object")

        req_id = call.get("id")
        method = call.get("method")
        params = call.get("params") or {}

        if not isinstance(method, str) or not method.strip():
            rpc_calls_counter.add(1, {"method": "missing", "outcome": "error"})
            return _rpc_error(req_id, -32600, "Invalid Request: missing method")

        with tracer.start_as_current_span(f"rpc.{method}") as span:
            span.set_attribute("rpc.system", "jsonrpc")
            span.set_attribute("rpc.method", method)

            if not isinstance(params, dict):
                rpc_calls_counter.add(1, {"method": method, "outcome": "error"})
                return _rpc_error(
                    req_id, -32602, "Invalid params: params must be an object"
                )

            if not bearer_token:
                rpc_calls_counter.add(1, {"method": method, "outcome": "unauthorized"})
                return _rpc_error(req_id, -32001, "Unauthorized: missing bearer token")

            try:
                verify_resp = auth_grpc.verify_token(bearer_token)
            except grpc.RpcError as exc:
                rpc_calls_counter.add(1, {"method": method, "outcome": "grpc_error"})
                return _rpc_error(
                    req_id, -32000, f"Auth gRPC unavailable: {exc.details() or exc}"
                )

            if not verify_resp.valid:
                rpc_calls_counter.add(1, {"method": method, "outcome": "unauthorized"})
                return _rpc_error(
                    req_id,
                    -32001,
                    f"Unauthorized: {verify_resp.error or 'invalid token'}",
                )

            caller_id = int(verify_resp.user_id)
            caller_roles = list(verify_resp.roles)
            caller_is_admin = "admin" in caller_roles
            caller_is_auditor = "auditor" in caller_roles

            if method == "auth.verify_token":
                rpc_calls_counter.add(1, {"method": method, "outcome": "success"})
                return _rpc_result(
                    req_id,
                    {
                        "valid": True,
                        "user_id": caller_id,
                        "username": verify_resp.username,
                        "roles": caller_roles,
                    },
                )

            if method == "auth.get_user":
                target_uid = params.get("user_id", caller_id)
                if not isinstance(target_uid, int):
                    rpc_calls_counter.add(1, {"method": method, "outcome": "error"})
                    return _rpc_error(
                        req_id, -32602, "Invalid params: user_id must be int"
                    )
                try:
                    user_resp = auth_grpc.get_user(target_uid, bearer_token)
                except grpc.RpcError as rpc_exc:
                    rpc_calls_counter.add(
                        1, {"method": method, "outcome": "grpc_error"}
                    )
                    return _rpc_error(
                        req_id, -32000, f"gRPC GetUser failed: {rpc_exc.details()}"
                    )
                rpc_calls_counter.add(1, {"method": method, "outcome": "success"})
                return _rpc_result(
                    req_id,
                    {
                        "exists": user_resp.exists,
                        "user_id": user_resp.user_id,
                        "name": user_resp.name,
                        "username": user_resp.username,
                        "role": user_resp.role,
                    },
                )

            if method == "expense.get_account":
                target_uid = params.get("user_id", caller_id)
                if not isinstance(target_uid, int):
                    rpc_calls_counter.add(1, {"method": method, "outcome": "error"})
                    return _rpc_error(
                        req_id, -32602, "Invalid params: user_id must be int"
                    )
                if not (
                    caller_is_admin or caller_is_auditor or caller_id == target_uid
                ):
                    rpc_calls_counter.add(1, {"method": method, "outcome": "forbidden"})
                    return _rpc_error(
                        req_id, -32003, "Forbidden: insufficient privileges"
                    )
                account = Account.query.filter_by(user_id=target_uid).first()
                if not account:
                    account = Account(user_id=target_uid, balance=0.0)
                    db.session.add(account)
                    db.session.commit()
                rpc_calls_counter.add(1, {"method": method, "outcome": "success"})
                return _rpc_result(req_id, account.to_dict())

            if method == "expense.list_records":
                target_uid = params.get("user_id")
                category_id = params.get("category_id")
                query = Record.query
                if caller_is_admin or caller_is_auditor:
                    if target_uid is not None:
                        if not isinstance(target_uid, int):
                            rpc_calls_counter.add(
                                1, {"method": method, "outcome": "error"}
                            )
                            return _rpc_error(
                                req_id, -32602, "Invalid params: user_id must be int"
                            )
                        query = query.filter(Record.user_id == target_uid)
                else:
                    query = query.filter(Record.user_id == caller_id)
                if category_id is not None:
                    if not isinstance(category_id, int):
                        rpc_calls_counter.add(1, {"method": method, "outcome": "error"})
                        return _rpc_error(
                            req_id, -32602, "Invalid params: category_id must be int"
                        )
                    query = query.filter(Record.category_id == category_id)
                rows = query.order_by(Record.id).all()
                rpc_calls_counter.add(1, {"method": method, "outcome": "success"})
                return _rpc_result(req_id, [r.to_dict() for r in rows])

            if method == "expense.create_record":
                if caller_is_auditor and not caller_is_admin:
                    rpc_calls_counter.add(1, {"method": method, "outcome": "forbidden"})
                    return _rpc_error(req_id, -32003, "Forbidden: auditor is read-only")
                try:
                    dto: CreateRecordDTO = record_create_schema.load(params)
                except ValidationError as err:
                    rpc_calls_counter.add(1, {"method": method, "outcome": "error"})
                    return _rpc_error(
                        req_id, -32602, "Invalid record params", err.messages
                    )
                target_uid = dto.user_id if caller_is_admin else caller_id
                if not caller_is_admin and dto.user_id != caller_id:
                    rpc_calls_counter.add(1, {"method": method, "outcome": "forbidden"})
                    return _rpc_error(
                        req_id,
                        -32003,
                        "Forbidden: cannot create record for another user",
                    )

                category = db.session.get(Category, dto.category_id)
                if not category or (
                    not caller_is_admin
                    and not category.is_global
                    and category.owner_id != caller_id
                ):
                    rpc_calls_counter.add(1, {"method": method, "outcome": "not_found"})
                    return _rpc_error(req_id, -32004, "Category not found")

                account = (
                    Account.query.filter_by(user_id=target_uid)
                    .with_for_update()
                    .first()
                )
                if not account or round(account.balance, 2) < dto.amount:
                    db.session.rollback()
                    records_created_counter.add(
                        1, {"source": "rpc", "outcome": "insufficient_funds"}
                    )
                    rpc_calls_counter.add(
                        1, {"method": method, "outcome": "insufficient_funds"}
                    )
                    return _rpc_error(req_id, -32005, "Insufficient account balance")

                account.balance = round(account.balance - dto.amount, 2)
                rec = Record(
                    user_id=target_uid, category_id=dto.category_id, amount=dto.amount
                )
                db.session.add(rec)
                db.session.commit()
                records_created_counter.add(1, {"source": "rpc", "outcome": "success"})
                expense_amount_histogram.record(dto.amount, {"source": "rpc"})
                rpc_calls_counter.add(1, {"method": method, "outcome": "success"})
                out = rec.to_dict()
                out["remaining_balance"] = account.balance
                return _rpc_result(req_id, out)

            rpc_calls_counter.add(1, {"method": method, "outcome": "method_not_found"})
            return _rpc_error(req_id, -32601, f"Method not found: {method}")

    @app.route("/rpc", methods=["POST"])
    def rpc_endpoint():
        data = request.get_json(silent=True)
        if data is None or not isinstance(data, (dict, list)):
            return error_response(
                "invalid_request", "Request body must be a JSON object or array", 400
            )
        if isinstance(data, list) and len(data) == 0:
            return error_response(
                "invalid_request", "Batch RPC array must not be empty", 400
            )

        bearer_token = _extract_bearer_token()
        if isinstance(data, list):
            logger.info("Executing JSON-RPC batch of %d calls", len(data))
            results = [_execute_single_rpc(item, bearer_token) for item in data]
            return jsonify(results), 200

        logger.info("Executing single JSON-RPC call method=%s", data.get("method"))
        single_result = _execute_single_rpc(data, bearer_token)
        return jsonify(single_result), 200

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)

import os
import sys
from concurrent import futures
from pathlib import Path

import grpc
import jwt

SERVICE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SERVICE_DIR.parent
for p in (str(SERVICE_DIR), str(PROJECT_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from interceptors import AuthContext, AuthMetadataInterceptor
from main import create_app
from models import User
from telemetry import init_telemetry

from proto import auth_pb2, auth_pb2_grpc


class AuthServicer(auth_pb2_grpc.AuthServiceServicer):
    def __init__(self, flask_app, jwt_secret_key: str, tracer, meter, logger):
        self._app = flask_app
        self._jwt_secret_key = jwt_secret_key
        self._tracer = tracer
        self._logger = logger
        self._grpc_calls_counter = meter.create_counter(
            name="user_service_grpc_requests_total",
            description="Total gRPC calls handled by AuthServicer",
        )

    def VerifyToken(self, request, context):
        with self._tracer.start_as_current_span(
            "AuthService.VerifyToken.business"
        ) as span:
            token = request.token.strip()
            if not token:
                for key, value in context.invocation_metadata():
                    if key.lower() == "authorization" and value:
                        raw = value.strip()
                        token = (
                            raw[7:].strip()
                            if raw.lower().startswith("bearer ")
                            else raw
                        )
                        break

            if not token:
                self._grpc_calls_counter.add(
                    1, {"method": "VerifyToken", "outcome": "missing_token"}
                )
                self._logger.warning("gRPC VerifyToken failed: missing token")
                return auth_pb2.VerifyTokenResponse(
                    valid=False, error="Token is required"
                )

            try:
                payload = jwt.decode(token, self._jwt_secret_key, algorithms=["HS256"])
            except jwt.PyJWTError as exc:
                self._grpc_calls_counter.add(
                    1, {"method": "VerifyToken", "outcome": "invalid_token"}
                )
                self._logger.warning("gRPC VerifyToken failed: %s", exc)
                return auth_pb2.VerifyTokenResponse(valid=False, error=str(exc))

            sub = payload.get("sub")
            roles = payload.get("roles", [])
            if not isinstance(roles, list):
                roles = []

            user_id = int(sub) if sub is not None else 0
            span.set_attribute("auth.user_id", user_id)
            self._grpc_calls_counter.add(
                1, {"method": "VerifyToken", "outcome": "valid"}
            )
            self._logger.info("gRPC VerifyToken succeeded for user_id=%s", user_id)

            return auth_pb2.VerifyTokenResponse(
                valid=True,
                user_id=user_id,
                username=str(payload.get("username", "")),
                roles=[str(r) for r in roles],
                error="",
            )

    def GetUser(self, request, context):
        with self._tracer.start_as_current_span("AuthService.GetUser.business") as span:
            span.set_attribute("target.user_id", request.user_id)
            auth_ctx: AuthContext | None = getattr(context, "auth_ctx", None)
            if auth_ctx is None:
                self._grpc_calls_counter.add(
                    1, {"method": "GetUser", "outcome": "unauthenticated"}
                )
                context.abort(grpc.StatusCode.UNAUTHENTICATED, "Missing auth context")

            is_privileged = "admin" in auth_ctx.roles or "auditor" in auth_ctx.roles
            if not is_privileged and auth_ctx.user_id != request.user_id:
                self._grpc_calls_counter.add(
                    1, {"method": "GetUser", "outcome": "permission_denied"}
                )
                context.abort(
                    grpc.StatusCode.PERMISSION_DENIED,
                    "Insufficient role privileges to read target user",
                )

            with self._app.app_context():
                user = User.query.filter_by(id=request.user_id).first()
                if not user:
                    self._grpc_calls_counter.add(
                        1, {"method": "GetUser", "outcome": "not_found"}
                    )
                    self._logger.info(
                        "gRPC GetUser user_id=%s not found", request.user_id
                    )
                    return auth_pb2.GetUserResponse(
                        exists=False, user_id=request.user_id
                    )

                self._grpc_calls_counter.add(
                    1, {"method": "GetUser", "outcome": "success"}
                )
                self._logger.info("gRPC GetUser user_id=%s found", user.id)
                return auth_pb2.GetUserResponse(
                    exists=True,
                    user_id=user.id,
                    name=user.name,
                    username=user.username,
                    role=user.role,
                )


def serve():
    tracer, meter, logger = init_telemetry("user_service", instrument_grpc_server=True)
    app = create_app()
    jwt_secret = app.config["JWT_SECRET_KEY"]
    grpc_port = os.getenv("GRPC_PORT", "50051")

    interceptor = AuthMetadataInterceptor(jwt_secret_key=jwt_secret)
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=10),
        interceptors=[interceptor],
    )
    auth_pb2_grpc.add_AuthServiceServicer_to_server(
        AuthServicer(app, jwt_secret, tracer, meter, logger), server
    )
    server.add_insecure_port(f"[::]:{grpc_port}")
    logger.info("Starting user_service gRPC server on port %s", grpc_port)
    server.start()
    server.wait_for_termination()


if __name__ == "__main__":
    serve()

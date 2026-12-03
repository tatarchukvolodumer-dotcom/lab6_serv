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

from proto import auth_pb2, auth_pb2_grpc


class AuthServicer(auth_pb2_grpc.AuthServiceServicer):
    def __init__(self, flask_app, jwt_secret_key: str):
        self._app = flask_app
        self._jwt_secret_key = jwt_secret_key

    def VerifyToken(self, request, context):
        token = request.token.strip()
        if not token:
            for key, value in context.invocation_metadata():
                if key.lower() == "authorization" and value:
                    raw = value.strip()
                    token = (
                        raw[7:].strip() if raw.lower().startswith("bearer ") else raw
                    )
                    break

        if not token:
            return auth_pb2.VerifyTokenResponse(valid=False, error="Token is required")

        try:
            payload = jwt.decode(token, self._jwt_secret_key, algorithms=["HS256"])
        except jwt.PyJWTError as exc:
            return auth_pb2.VerifyTokenResponse(valid=False, error=str(exc))

        sub = payload.get("sub")
        roles = payload.get("roles", [])
        if not isinstance(roles, list):
            roles = []

        return auth_pb2.VerifyTokenResponse(
            valid=True,
            user_id=int(sub) if sub is not None else 0,
            username=str(payload.get("username", "")),
            roles=[str(r) for r in roles],
            error="",
        )

    def GetUser(self, request, context):
        auth_ctx: AuthContext | None = getattr(context, "auth_ctx", None)
        if auth_ctx is None:
            context.abort(grpc.StatusCode.UNAUTHENTICATED, "Missing auth context")

        is_privileged = "admin" in auth_ctx.roles or "auditor" in auth_ctx.roles
        if not is_privileged and auth_ctx.user_id != request.user_id:
            context.abort(
                grpc.StatusCode.PERMISSION_DENIED,
                "Insufficient role privileges to read target user",
            )

        with self._app.app_context():
            user = User.query.filter_by(id=request.user_id).first()
            if not user:
                return auth_pb2.GetUserResponse(exists=False, user_id=request.user_id)
            return auth_pb2.GetUserResponse(
                exists=True,
                user_id=user.id,
                name=user.name,
                username=user.username,
                role=user.role,
            )


def serve():
    app = create_app()
    jwt_secret = app.config["JWT_SECRET_KEY"]
    grpc_port = os.getenv("GRPC_PORT", "50051")

    interceptor = AuthMetadataInterceptor(jwt_secret_key=jwt_secret)
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=10),
        interceptors=[interceptor],
    )
    auth_pb2_grpc.add_AuthServiceServicer_to_server(
        AuthServicer(app, jwt_secret), server
    )
    server.add_insecure_port(f"[::]:{grpc_port}")
    server.start()
    server.wait_for_termination()


if __name__ == "__main__":
    serve()

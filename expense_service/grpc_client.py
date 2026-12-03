import os
import sys
from pathlib import Path

import grpc

SERVICE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SERVICE_DIR.parent
for p in (str(SERVICE_DIR), str(PROJECT_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from proto import auth_pb2, auth_pb2_grpc

DEFAULT_GRPC_TARGET = "localhost:50051"


class UserAuthGrpcClient:
    def __init__(self, target: str | None = None):
        self._target = target or os.getenv(
            "USER_SERVICE_GRPC_TARGET", DEFAULT_GRPC_TARGET
        )

    def _metadata(self, bearer_token: str | None) -> list[tuple[str, str]]:
        if not bearer_token:
            return []
        normalized = bearer_token.strip()
        if not normalized.lower().startswith("bearer "):
            normalized = f"Bearer {normalized}"
        return [("authorization", normalized)]

    def verify_token(
        self, token: str, timeout: float = 3.0
    ) -> auth_pb2.VerifyTokenResponse:
        with grpc.insecure_channel(self._target) as channel:
            stub = auth_pb2_grpc.AuthServiceStub(channel)
            return stub.VerifyToken(
                auth_pb2.VerifyTokenRequest(token=token),
                metadata=self._metadata(token),
                timeout=timeout,
            )

    def get_user(
        self, user_id: int, bearer_token: str, timeout: float = 3.0
    ) -> auth_pb2.GetUserResponse:
        with grpc.insecure_channel(self._target) as channel:
            stub = auth_pb2_grpc.AuthServiceStub(channel)
            return stub.GetUser(
                auth_pb2.GetUserRequest(user_id=user_id),
                metadata=self._metadata(bearer_token),
                timeout=timeout,
            )

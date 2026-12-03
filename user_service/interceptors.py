import grpc
import jwt


class AuthContext:
    def __init__(self, user_id: int | None, roles: list[str]):
        self.user_id = user_id
        self.roles = roles


class AuthMetadataInterceptor(grpc.ServerInterceptor):
    def __init__(self, jwt_secret_key: str, public_methods: set[str] | None = None):
        self._jwt_secret_key = jwt_secret_key
        self._public_methods = public_methods or {"/auth.v1.AuthService/VerifyToken"}

    def _extract_token(self, metadata) -> str | None:
        if not metadata:
            return None
        for key, value in metadata:
            if key.lower() == "authorization" and value:
                raw = value.strip()
                if raw.lower().startswith("bearer "):
                    return raw[7:].strip()
                return raw
        return None

    def intercept_service(self, continuation, handler_call_details):
        method = handler_call_details.method
        if method in self._public_methods:
            return continuation(handler_call_details)

        token = self._extract_token(handler_call_details.invocation_metadata)
        if not token:

            def unauthenticated(request, context):
                context.abort(
                    grpc.StatusCode.UNAUTHENTICATED, "Missing authorization metadata"
                )

            return grpc.unary_unary_rpc_method_handler(unauthenticated)

        try:
            payload = jwt.decode(token, self._jwt_secret_key, algorithms=["HS256"])
        except jwt.PyJWTError as exc:
            reason = str(exc)

            def invalid_token(request, context):
                context.abort(
                    grpc.StatusCode.UNAUTHENTICATED, f"Invalid token: {reason}"
                )

            return grpc.unary_unary_rpc_method_handler(invalid_token)

        sub = payload.get("sub")
        roles = payload.get("roles", [])
        if not isinstance(roles, list):
            roles = []

        auth_ctx = AuthContext(
            user_id=int(sub) if sub is not None else None,
            roles=[str(r) for r in roles],
        )

        handler = continuation(handler_call_details)
        if handler is None or handler.unary_unary is None:
            return handler

        def wrapped_unary_unary(request, context):
            context.auth_ctx = auth_ctx
            return handler.unary_unary(request, context)

        return grpc.unary_unary_rpc_method_handler(
            wrapped_unary_unary,
            request_deserializer=handler.request_deserializer,
            response_serializer=handler.response_serializer,
        )

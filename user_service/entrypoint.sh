#!/bin/sh
set -e

PYTHONPATH=/app:/app/user_service python /app/user_service/grpc_server.py &
exec gunicorn --chdir /app/user_service --bind 0.0.0.0:8081 main:app
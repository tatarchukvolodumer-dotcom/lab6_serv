FROM python:3.11-slim

WORKDIR /app/user_service

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FLASK_APP=main:app \
    PYTHONPATH=/app:/app/user_service

COPY user_service/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY user_service/ ./
COPY proto/ /app/proto/
RUN sed -i 's/\r$//' ./entrypoint.sh && chmod +x ./entrypoint.sh

EXPOSE 8081 50051

CMD ["./entrypoint.sh"]
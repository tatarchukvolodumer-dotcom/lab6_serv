FROM python:3.11-slim

WORKDIR /app/expense_service

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FLASK_APP=main:app \
    PYTHONPATH=/app:/app/expense_service

COPY expense_service/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY expense_service/ ./
COPY proto/ /app/proto/

EXPOSE 8080

CMD ["gunicorn", "--bind", "0.0.0.0:8080", "main:app"]
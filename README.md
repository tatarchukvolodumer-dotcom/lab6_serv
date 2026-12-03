# Lab 6 — Observability: OpenTelemetry, Distributed Tracing, Metrics & Correlation Logs

Мікросервісна система обліку витрат на базі **Flask**, **SQLAlchemy**, **PostgreSQL** та **gRPC** (`protobuf`) з повноцінною спостережуваністю (**Observability**) через **OpenTelemetry**, **Jaeger**, **Prometheus** та **Grafana** (з автоматичним профілюванням джерел даних і дашбордів), перевіркою коду через **Ruff** та колекцією запитів у **Bruno**.

## Архітектура та компоненти

### Мікросервіси та бази даних
- **`user_service`** — сервіс користувачів та аутентифікації (HTTP порт `8081`, gRPC порт `50051`):
  - реєструє та автентифікує користувачів, хешує паролі за допомогою **Argon2** та видає JWT-токени з ролями (`user`, `auditor`, `admin`);
  - надає gRPC-сервер (`AuthService`) з методами `VerifyToken` та `GetUser` і перехоплювачем метаданих `AuthMetadataInterceptor` (`authorization: Bearer <token>`);
  - експортує OTLP-трейси та метрики (`user_service_http_requests_total`, `user_service_http_request_duration_seconds`, `user_service_auth_events_total`, `user_service_grpc_requests_total`), підтримує вхідний W3C Trace Context у gRPC (`GrpcInstrumentorServer`) та формує кореляційні JSON-логи з `trace_id` і `span_id`.
- **`expense_service`** — сервіс рахунків, категорій та витрат (порт `8080`):
  - підтримує операції з рахунками (`Account`), категоріями (`Category`) та записами витрат (`Record`) з урахуванням ролей `user`, `auditor` і `admin`;
  - виконує перевірку токена та отримання даних користувача через `UserAuthGrpcClient` (gRPC до `user_service:50051`) з передачею W3C Trace Context (`GrpcInstrumentorClient`);
  - надає шлюз **`POST /rpc`** для виконання одиночних (`single`) та пакетних (`batch`) запитів JSON-RPC 2.0 (`auth.verify_token`, `auth.get_user`, `expense.get_account`, `expense.list_records`, `expense.create_record`);
  - експортує бізнес- і технічні метрики (`expense_service_http_requests_total`, `expense_service_http_request_duration_seconds`, `expense_service_records_created_total`, `expense_service_expense_amount`, `expense_service_deposits_total`, `expense_service_rpc_calls_total`) та JSON-логи з прив'язкою до `trace_id` і `span_id`.
- **`user_db` / `expense_db`** — ізольовані екземпляри **PostgreSQL 16** (порти `5433` та `5434`).

### Стек спостережуваності (`monitoring/`)
- **`otel-collector`** (`otel/opentelemetry-collector-contrib`, порти `4317` gRPC, `4318` HTTP, `8889` Prometheus exporter) — приймає телеметрію OTLP від обох мікросервісів, передає розподілені трейси в Jaeger та публікує метрики для скрейпінгу Prometheus.
- **`jaeger`** (`jaegertracing/all-in-one`, UI порт `16686`, OTLP `4317`, gRPC `14250`) — візуалізація наскрізних трейсів між `expense_service` та `user_service`.
- **`prometheus`** (`prom/prometheus`, порт `9090`) — збір та зберігання часових рядів метрик з `otel-collector:8889`.
- **`grafana`** (`grafana/grafana`, порт `3000`, облікові дані за замовчуванням `admin` / `admin`) — візуалізація метрик із автоматичним підключенням джерела даних Prometheus та попередньо налаштованим дашбордом **`Microservices Observability Dashboard`**.
- **`bruno_collection/`** — колекція запитів у **Bruno** (оточення `Local` із запитами до `user_service`, `expense_service` та `POST /rpc`).

## Запуск через Docker Compose

1. Зберіть і запустіть мікросервіси, бази даних та стек моніторингу:

```powershell
docker compose up -d --build
```

2. Перевірте стан усіх 8 контейнерів:

```powershell
docker compose ps
```

## Веб-інтерфейси моніторингу

| Сервіс | URL | Призначення |
| :--- | :--- | :--- |
| **Jaeger UI** | `http://localhost:16686` | Наскрізні розподілені трейси (`expense_service` → `user_service` gRPC) |
| **Prometheus** | `http://localhost:9090` | Перевірка таргетів (`Status -> Target health`) та запити PromQL |
| **Grafana** | `http://localhost:3000` | Дашборд `Microservices Observability Dashboard` (`admin` / `admin`) |

## Перевірка телеметрії, gRPC, REST та JSON-RPC

### 1. Генерація тестового трафіку (REST + gRPC + JSON-RPC)

```powershell
# Реєстрація та вхід
Invoke-RestMethod -Method Post -Uri "http://localhost:8081/register" -ContentType "application/json" -Body '{"name":"Test User","username":"otel_tester","password":"password123"}'
$login = Invoke-RestMethod -Method Post -Uri "http://localhost:8081/login" -ContentType "application/json" -Body '{"username":"otel_tester","password":"password123"}'
$TOKEN =$login.access_token
$UID_VAL =$login.user.id
$headers = @{ Authorization = "Bearer $TOKEN" }

# Депозит, категорія та витрата (REST -> gRPC VerifyToken)
Invoke-RestMethod -Method Post -Uri "http://localhost:8080/account/deposit" -Headers $headers -ContentType "application/json" -Body (@{ user_id = $UID_VAL; amount = 500 } \vert{} ConvertTo-Json)$cat = Invoke-RestMethod -Method Post -Uri "http://localhost:8080/category" -Headers $headers -ContentType "application/json" -Body '{"name":"Coffee"}'
Invoke-RestMethod -Method Post -Uri "http://localhost:8080/record" -Headers $headers -ContentType "application/json" -Body (@{ user_id = $UID_VAL; category_id =$cat.id; amount = 75.5 } | ConvertTo-Json)

# JSON-RPC запит (expense_service -> gRPC GetUser)
$rpcBody = @{ jsonrpc = "2.0"; id = 1; method = "auth.get_user"; params = @{ user_id = $UID_VAL } } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "http://localhost:8080/rpc" -Headers $headers -ContentType "application/json" -Body $rpcBody | ConvertTo-Json -Depth 5
```

### 2. Перевірка кореляційних JSON-логів

```powershell
docker compose logs --tail=25 expense_service user_service
```

Кожен запис виводиться у форматі JSON і містить поля `trace_id` та `span_id`, за якими конкретний лог знаходиться у **Jaeger UI**.

## Тестування у Bruno та лінтер Ruff

1. Відкрийте папку `bruno_collection` у **Bruno**, оберіть оточення **`Local`** та виконайте запити для `user_service`, `expense_service` і `POST /rpc`.
2. Перевірте код лінтером і форматувальником перед комітом:

```powershell
ruff check .
ruff format --check .
```

*ІО-42 Татарчук Володимир*
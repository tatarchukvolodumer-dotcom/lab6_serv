# Lab 5 — Microservices, gRPC Authentication & JSON-RPC Gateway

Мікросервісна система обліку витрат на базі **Flask**, **SQLAlchemy**, **PostgreSQL** та **gRPC** (`protobuf`) з міжсервісною перевіркою JWT-токенів, рольовим доступом (**RBAC**), єдиним шлюзом **JSON-RPC 2.0** (`POST /rpc` з підтримкою single та batch запитів), оркестрацією через **Docker Compose**, перевіркою коду через **Ruff** та колекцією запитів у **Bruno**.

## Архітектура та компоненти

- **`user_service`** — сервіс користувачів та аутентифікації (HTTP порт `8081`, gRPC порт `50051`):
  - реєструє та автентифікує користувачів, хешує паролі за допомогою **Argon2** та видає JWT-токени з ролями (`user`, `auditor`, `admin`);
  - надає gRPC-сервер (`AuthService`) з методами `VerifyToken` та `GetUser` і перехоплювачем метаданих `AuthMetadataInterceptor` (`authorization: Bearer <token>`).
- **`expense_service`** — сервіс рахунків, категорій та витрат (порт `8080`):
  - підтримує операції з рахунками (`Account`), категоріями (`Category`) та записами витрат (`Record`) з урахуванням ролей `user`, `auditor` і `admin`;
  - виконує перевірку токена та отримання даних користувача через `UserAuthGrpcClient` (gRPC до `user_service:50051`);
  - надає шлюз **`POST /rpc`** для виконання як **одиночних (`single`)**, так і **пакетних (`batch`)** запитів JSON-RPC 2.0 (`auth.verify_token`, `auth.get_user`, `expense.get_account`, `expense.list_records`, `expense.create_record`).
- **`bruno_collection/`** — колекція запитів у **Bruno** (оточення `Local` із запитами до `user_service`, `expense_service` та `POST /rpc`).

## Запуск через Docker Compose

1. Зберіть і запустіть сервіси та бази даних:

```powershell
docker compose up -d --build
```

2. Перевірте стан контейнерів:

```powershell
docker compose ps
```

## Перевірка gRPC, REST та JSON-RPC (`POST /rpc`)

### 1. Пряма перевірка gRPC (`VerifyToken` та `GetUser`)

```powershell
$env:TOKEN = $TOKEN
python -c "import os, grpc; from proto import auth_pb2, auth_pb2_grpc; tok = os.environ['TOKEN']; ch = grpc.insecure_channel('localhost:50051'); stub = auth_pb2_grpc.AuthServiceStub(ch); print('VerifyToken:', stub.VerifyToken(auth_pb2.VerifyTokenRequest(token=tok), metadata=[('authorization', f'Bearer {tok}')])); print('GetUser:', stub.GetUser(auth_pb2.GetUserRequest(user_id=1), metadata=[('authorization', f'Bearer {tok}')]))"
```

### 2. Перевірка `POST /rpc` (Single та Batch)

```powershell
$headers = @{ Authorization = "Bearer $TOKEN" }

# Single RPC
$singleBody = @{
    jsonrpc = "2.0"
    id      = 1
    method  = "expense.get_account"
    params  = @{ user_id = 1 }
} | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "http://localhost:8080/rpc" -Headers $headers -ContentType "application/json" -Body $singleBody | ConvertTo-Json -Depth 5

# Batch RPC
$batchBody = @(
    @{ jsonrpc = "2.0"; id = 1; method = "auth.verify_token"; params = @{} },
    @{ jsonrpc = "2.0"; id = 2; method = "expense.get_account"; params = @{ user_id = 1 } },
    @{ jsonrpc = "2.0"; id = 3; method = "expense.list_records"; params = @{} }
) | ConvertTo-Json -Depth 5
Invoke-RestMethod -Method Post -Uri "http://localhost:8080/rpc" -Headers $headers -ContentType "application/json" -Body $batchBody | ConvertTo-Json -Depth 5
```

## Тестування у Bruno та лінтер Ruff

1. Відкрийте папку `bruno_collection` у **Bruno**, оберіть оточення **`Local`** та виконайте запити для `user_service`, `expense_service` і `POST /rpc`.
2. Перевірте код лінтером і форматувальником перед комітом:

```powershell
ruff check .
ruff format --check .
```

*ІО-42 Татарчук Володимир*
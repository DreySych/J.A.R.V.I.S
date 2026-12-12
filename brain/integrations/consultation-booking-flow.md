# Последовательность вызовов API для бронирования консультации

## Обзор

Для бронирования слота консультации необходимо выполнить следующую последовательность вызовов:

1. **Авторизация** — получить JWT access token
2. **Получение активного расписания** — узнать дату активного расписания
3. **Получение расписания на дату** — получить список учителей, слотов и бронирований
4. **Бронирование слота** — забронировать свободный слот

## Предварительные требования

- Base URL сервера (например, `https://api.schoolspace.ru`)
- Учетные данные пользователя (login и password)

## Шаг 1: Авторизация

Получить JWT access token для последующих запросов.

**Запрос:**
```http
POST /api/auth/login
Content-Type: application/json

{
  "login": "student_login",
  "password": "password123"
}
```

**Успешный ответ (200 OK):**
```json
{
  "accessToken": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "refreshToken": "dGhpcyBpcyBhIHJlZnJlc2ggdG9rZW4...",
  "role": "STUDENT"
}
```

**Важно:** Сохраните `accessToken` — он потребуется для всех последующих запросов.

## Шаг 2: Получение активного расписания

Узнать, на какую дату существует активное расписание консультаций.

**Запрос:**
```http
GET /api/consultations/schedules/active
Authorization: Bearer {accessToken}
```

**Успешный ответ (200 OK):**
```json
{
  "id": 1,
  "date": "2026-12-15",
  "status": "ACTIVE",
  "teachers": [
    {
      "login": "ivanov",
      "firstName": "Иван",
      "lastName": "Иванов",
      "patronymic": "Иванович"
    }
  ],
  "slots": [
    {
      "id": 101,
      "teacherLogin": "ivanov",
      "startTime": "14:00",
      "booking": null
    },
    {
      "id": 102,
      "teacherLogin": "ivanov",
      "startTime": "15:00",
      "booking": null
    }
  ]
}
```

**Важно:** 
- Сохраните `id` расписания — он потребуется для бронирования
- Если ответ `404 Not Found`, значит активного расписания нет

**Ошибка (404 Not Found):**
```json
{
  "message": "No active schedule found",
  "status": 404
}
```

## Шаг 3: Получение расписания на конкретную дату (опционально)

Если нужно получить расписание на конкретную дату (например, для проверки альтернативных дат):

**Запрос:**
```http
GET /api/consultations/schedule?date=2026-12-15
Authorization: Bearer {accessToken}
```

**Успешный ответ (200 OK):**
```json
{
  "id": 1,
  "date": "2026-12-15",
  "status": "ACTIVE",
  "teachers": [
    {
      "login": "ivanov",
      "firstName": "Иван",
      "lastName": "Иванов",
      "patronymic": "Иванович"
    },
    {
      "login": "petrov",
      "firstName": "Пётр",
      "lastName": "Петров",
      "patronymic": "Петрович"
    }
  ],
  "slots": [
    {
      "id": 101,
      "teacherLogin": "ivanov",
      "startTime": "14:00",
      "booking": null
    },
    {
      "id": 102,
      "teacherLogin": "ivanov",
      "startTime": "15:00",
      "booking": {
        "id": 501,
        "userLogin": "sidorov",
        "shortTitle": "Математика",
        "bookedByFullName": "Сидоров Алексей Михайлович",
        "isMine": false
      }
    },
    {
      "id": 103,
      "teacherLogin": "petrov",
      "startTime": "14:00",
      "booking": null
    }
  ]
}
```

**Интерпретация:**
- `booking: null` — слот свободен, доступен для бронирования
- `booking: {...}` — слот уже занят
- `isMine: true` — бронирование принадлежит текущему пользователю

## Шаг 4: Бронирование слота

Забронировать свободный слот консультации.

**Запрос:**
```http
POST /api/consultations/{scheduleId}/book
Authorization: Bearer {accessToken}
Content-Type: application/json

{
  "slotId": 101,
  "shortTitle": "Консультация по математике"
}
```

**Параметры пути:**
- `scheduleId` — ID активного расписания (из шага 2)

**Параметры тела запроса:**
- `slotId` — ID свободного слота (из шага 2 или 3)
- `shortTitle` — краткое название/тема консультации

**Успешный ответ (200 OK):**
```json
{
  "id": 1,
  "date": "2026-12-15",
  "status": "ACTIVE",
  "teachers": [
    {
      "login": "ivanov",
      "firstName": "Иван",
      "lastName": "Иванов",
      "patronymic": "Иванович"
    }
  ],
  "slots": [
    {
      "id": 101,
      "teacherLogin": "ivanov",
      "startTime": "14:00",
      "booking": {
        "id": 502,
        "userLogin": "student_login",
        "shortTitle": "Консультация по математике",
        "bookedByFullName": "Студентов Студент Студентович",
        "isMine": true
      }
    },
    {
      "id": 102,
      "teacherLogin": "ivanov",
      "startTime": "15:00",
      "booking": null
    }
  ]
}
```

**Возможные ошибки:**

**400 Bad Request:**
```json
{
  "message": "Validation error",
  "status": 400
}
```
Причины: невалидные данные, пустой slotId или shortTitle

**404 Not Found:**
```json
{
  "message": "Schedule or slot not found",
  "status": 404
}
```
Причины: несуществующий scheduleId или slotId

**409 Conflict:**
```json
{
  "message": "Slot already booked",
  "status": 409
}
```
Причины: слот уже занят другим пользователем

**409 Conflict (архивное расписание):**
```json
{
  "message": "Booking in archived schedule is not allowed",
  "status": 409
}
```
Причины: попытка бронирования в архивном (неактивном) расписании

## Полный пример (cURL)

```bash
# 1. Авторизация
ACCESS_TOKEN=$(curl -s -X POST https://api.schoolspace.ru/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"login":"student_login","password":"password123"}' \
  | jq -r '.accessToken')

# 2. Получение активного расписания
SCHEDULE_ID=$(curl -s -X GET https://api.schoolspace.ru/api/consultations/schedules/active \
  -H "Authorization: Bearer $ACCESS_TOKEN" \
  | jq -r '.id')

# 3. Получение списка свободных слотов
curl -s -X GET "https://api.schoolspace.ru/api/consultations/schedule?date=2026-12-15" \
  -H "Authorization: Bearer $ACCESS_TOKEN" \
  | jq '.slots[] | select(.booking == null)'

# 4. Бронирование слота (например, slotId = 101)
curl -s -X POST "https://api.schoolspace.ru/api/consultations/$SCHEDULE_ID/book" \
  -H "Authorization: Bearer $ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"slotId":101,"shortTitle":"Консультация по математике"}'
```

## Дополнительные операции

### Отмена собственного бронирования

```http
DELETE /api/consultations/bookings/{bookingId}
Authorization: Bearer {accessToken}
```

### Просмотр всех расписаний (активные и архивные)

```http
GET /api/consultations/schedules
Authorization: Bearer {accessToken}
```

## Примечания

- Все timestamps в формате ISO 8601
- Время слотов в формате `HH:MM` (24-часовой формат)
- Дата в формате `YYYY-MM-DD`
- JWT access token имеет ограниченное время жизни, при истечении используйте `/api/auth/refresh`
- Один пользователь может забронировать только один слот на одно расписание
- Бронирование в архивном расписании запрещено

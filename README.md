# e-zapis («МедЗапись») — Система онлайн-записи и электронной очереди

Веб-сервис автоматизации записи пациентов на приём и управления электронной очередью в поликлинике на базе **Python 3.13**, **Django 5.2 LTS**, **Django REST Framework**, **Django Channels** и **Bootstrap 5** (Bento Pro UI + PWA).

## Основные возможности

- **Пациент:** каталог услуг и врачей с поиском и фильтрацией, просмотр расписания и запись на свободные слоты, перенос записи (reschedule), электронный талон с суточным номером очереди и QR-кодом, генерация PDF-талона и медицинской справки (`ReportLab`), личный кабинет («Мои записи», избранные врачи, анализы и файлы, отзывы), вход через Google (OAuth 2.0) и подтверждение email 6-значным кодом.
- **Врач:** дашборд с аналитикой дня, журнал приёма с конечным автоматом статусов (`ALLOWED_TRANSITIONS`), ведение медицинских записей и вложений, пакетный генератор расписания с учётом обеденного перерыва и 1-клик закрытием слотов, раздел «Мои пациенты», WebSocket-уведомления в реальном времени.
- **Администратор:** аналитический дашборд, управление врачами, услугами, слотами, периодами отсутствия, листом ожидания, чёрным списком (автоблокировка после 3 неявок на 30 дней), журналом аудита (`AuditLog` с фиксацией IP-адреса), промокодами и шаблонами WhatsApp.
- **Интеграции и надёжность:** REST API v1 (токен-аутентификация), трёхуровневая защита от овербукинга (`transaction.atomic` + `SELECT ... FOR UPDATE` + `UNIQUE`), Progressive Web App (PWA: `/manifest.webmanifest`, `/sw.js`, `/offline/`), хранение медиа в Cloudinary, поддержка SQLite и PostgreSQL.

## Быстрый старт

```bash
python -m venv venv
venv\Scripts\activate          # Linux/macOS: source venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py seed_data     # тестовые услуги, врачи и слоты
python manage.py runserver     # или: daphne clinic_queue.asgi:application
```

Для запуска в Docker:
```bash
docker-compose up --build
```

## Тестирование и диагностика

```bash
python manage.py test -v 2
python manage.py test_email your@email.com   # проверка отправки почты (Apps Script / SMTP)
```

Набор включает 113 автоматизированных тестов. На SQLite выполняются 108 из них. Для 5 тестов параллельного бронирования и переноса нужен PostgreSQL (задайте `DATABASE_URL` для тестовой базы).

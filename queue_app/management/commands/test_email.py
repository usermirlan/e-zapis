"""
Диагностика отправки почты (Apps Script / SMTP).
Запуск: python manage.py test_email target@example.com
"""
from django.conf import settings
from django.core.mail import send_mail
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = 'Проверяет настройки почты и отправляет тестовое письмо.'

    def add_arguments(self, parser):
        parser.add_argument('recipient', type=str, help='Email получателя для теста')

    def handle(self, *args, **options):
        recipient = options['recipient']
        backend = settings.EMAIL_BACKEND
        self.stdout.write(f'EMAIL_BACKEND: {backend}')
        self.stdout.write(f'DEFAULT_FROM_EMAIL: {settings.DEFAULT_FROM_EMAIL}')
        if getattr(settings, 'APPS_SCRIPT_URL', ''):
            url = settings.APPS_SCRIPT_URL
            masked = url[:35] + '...' + url[-10:] if len(url) > 50 else url
            self.stdout.write(f'APPS_SCRIPT_URL: {masked}')
            self.stdout.write(
                f'APPS_SCRIPT_SECRET: {"установлен" if getattr(settings, "APPS_SCRIPT_SECRET", "") else "НЕ задан"}'
            )
        else:
            self.stdout.write(
                f'SMTP: {settings.EMAIL_HOST}:{settings.EMAIL_PORT} '
                f'(SSL={settings.EMAIL_USE_SSL}, TLS={settings.EMAIL_USE_TLS}, '
                f'USER={"установлен" if settings.EMAIL_HOST_USER else "НЕ задан"})'
            )

        try:
            sent = send_mail(
                subject='Тест почты — МедЗапись',
                message='Это тестовое письмо от сервиса МедЗапись (e-zapis). Почта работает корректно.',
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[recipient],
                fail_silently=False,
            )
            if sent:
                self.stdout.write(self.style.SUCCESS(f'Письмо успешно отправлено на {recipient}!'))
            else:
                self.stdout.write(self.style.ERROR('send_mail вернул 0 — письмо не отправлено.'))
        except Exception as exc:
            self.stdout.write(self.style.ERROR(f'Ошибка отправки: {exc}'))
            raise

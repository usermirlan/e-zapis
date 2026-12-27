import json
import logging
import os

import requests
from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend

logger = logging.getLogger(__name__)


class AppsScriptEmailBackend(BaseEmailBackend):
    """Отправка писем через Google Apps Script Web App (HTTPS вместо SMTP)."""

    def _get_config(self):
        url = (getattr(settings, 'APPS_SCRIPT_URL', '') or os.environ.get('APPS_SCRIPT_URL', '')).strip()
        secret = (getattr(settings, 'APPS_SCRIPT_SECRET', '') or os.environ.get('APPS_SCRIPT_SECRET', '')).strip()
        return url, secret

    def _validate_response(self, resp):
        if resp.status_code != 200:
            raise RuntimeError(
                f'Apps Script HTTP {resp.status_code}: {resp.text[:250]}'
            )

        final_url = getattr(resp, 'url', '') or ''
        body = (resp.text or '').strip()
        lower_head = body[:250].lower()

        if 'accounts.google.com' in final_url or '<html' in lower_head or '<!doctype html' in lower_head:
            raise RuntimeError(
                'Apps Script вернул HTML/страницу входа вместо ответа API. '
                'Проверьте деплой Web App (Выполнять как: Я, Доступ: Все / Anyone) и URL.'
            )

        if body.startswith('{'):
            try:
                data = json.loads(body)
            except json.JSONDecodeError:
                data = None
            if isinstance(data, dict):
                if (
                    data.get('ok') is False
                    or data.get('success') is False
                    or str(data.get('status', '')).lower() in ('error', 'fail', 'failed')
                    or data.get('error')
                ):
                    raise RuntimeError(f'Apps Script error: {data.get("error") or data}')

    def send_messages(self, email_messages):
        url, secret = self._get_config()
        if not url:
            msg = 'APPS_SCRIPT_URL не задан — письмо не отправлено.'
            logger.error(msg)
            if not self.fail_silently:
                raise RuntimeError(msg)
            return 0

        sent_count = 0
        for message in email_messages:
            if not message.to:
                continue

            html_body = None
            for content, mimetype in getattr(message, 'alternatives', []):
                if mimetype == 'text/html':
                    html_body = content
                    break

            payload = {
                'secret': secret,
                'to': ','.join(message.to),
                'subject': message.subject,
                'body': message.body,
            }
            if html_body:
                payload['html'] = html_body

            try:
                resp = requests.post(
                    url,
                    json=payload,
                    headers={'Content-Type': 'application/json'},
                    timeout=20,
                    allow_redirects=True,
                )
                self._validate_response(resp)
                sent_count += 1
                logger.info('Apps Script email sent to %s (subject=%r)', payload['to'], message.subject)
            except Exception as exc:
                logger.error(
                    'Apps Script email failed for %s (subject=%r): %s',
                    payload['to'], message.subject, exc,
                )
                if not self.fail_silently:
                    raise

        return sent_count

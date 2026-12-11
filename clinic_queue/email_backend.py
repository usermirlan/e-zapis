import os
import requests
from django.core.mail.backends.base import BaseEmailBackend


class AppsScriptEmailBackend(BaseEmailBackend):
    def send_messages(self, email_messages):
        url = os.environ.get('APPS_SCRIPT_URL')
        secret = os.environ.get('APPS_SCRIPT_SECRET', '')
        if not url:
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
                'html': html_body,
            }
            try:
                resp = requests.post(url, json=payload, timeout=15)
                if resp.status_code == 200:
                    sent_count += 1
                elif not self.fail_silently:
                    raise RuntimeError(f'Apps Script error: {resp.status_code}')
            except Exception:
                if not self.fail_silently:
                    raise
        return sent_count
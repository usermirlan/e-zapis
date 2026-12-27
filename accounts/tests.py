from django.test import TestCase, Client
from django.contrib.auth import get_user_model

User = get_user_model()


class RegistrationTest(TestCase):
    def setUp(self):
        self.client = Client()

    def test_register_new_user(self):
        response = self.client.post('/accounts/register/', {
            'username': 'newuser',
            'first_name': 'Новый',
            'last_name': 'Пользователь',
            'email': 'new@test.com',
            'phone': '+77001234567',
            'password1': 'SecurePass123!',
            'password2': 'SecurePass123!',
        })
        self.assertEqual(User.objects.filter(username='newuser').count(), 1)
        # После регистрации — редирект на verify-email
        new_user = User.objects.get(username='newuser')
        self.assertRedirects(response, f'/accounts/verify-email/{new_user.pk}/')

    def test_register_duplicate_email(self):
        User.objects.create_user(
            username='existing',
            email='dupe@test.com',
            password='pass123',
            phone='+77007654321'
        )
        response = self.client.post('/accounts/register/', {
            'username': 'newuser2',
            'first_name': 'Иван',
            'last_name': 'Иванов',
            'email': 'dupe@test.com',
            'phone': '+77001111111',
            'password1': 'SecurePass123!',
            'password2': 'SecurePass123!',
        })
        # Должна остаться страница регистрации с ошибкой
        self.assertEqual(response.status_code, 200)
        self.assertEqual(User.objects.count(), 1)


class LoginTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user(
            username='logintest',
            email='login@test.com',
            password='testpass123',
            phone='+77009999999'
        )

    def test_login_success(self):
        response = self.client.post('/accounts/login/', {
            'username': 'logintest',
            'password': 'testpass123',
        })
        self.assertRedirects(response, '/')

    def test_login_wrong_password(self):
        response = self.client.post('/accounts/login/', {
            'username': 'logintest',
            'password': 'wrongpass',
        })
        self.assertEqual(response.status_code, 200)

    def test_profile_requires_login(self):
        response = self.client.get('/accounts/profile/')
        self.assertRedirects(response, '/accounts/login/?next=/accounts/profile/')

    def test_profile_accessible_when_logged_in(self):
        self.client.login(username='logintest', password='testpass123')
        response = self.client.get('/accounts/profile/')
        self.assertEqual(response.status_code, 200)

    def test_profile_edit_get(self):
        self.client.login(username='logintest', password='testpass123')
        response = self.client.get('/accounts/profile/')
        self.assertEqual(response.status_code, 200)

    def test_profile_edit_post(self):
        self.client.login(username='logintest', password='testpass123')
        response = self.client.post('/accounts/profile/', {
            'first_name': 'Обновлён',
            'last_name': 'Профиль',
            'email': 'updated@test.com',
            'phone': '+77008888888',
        })
        self.assertRedirects(response, '/accounts/profile/')
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, 'Обновлён')
        self.assertEqual(self.user.email, 'updated@test.com')


class EmailVerificationLimitsTest(TestCase):
    """Защита подтверждения email: лимит неверных попыток и частоты повторной отправки."""

    def setUp(self):
        from django.core.cache import cache
        from .models import EmailVerificationCode
        cache.clear()
        self.user = User.objects.create_user(
            username='unverified', email='u@test.com', password='SecurePass123!',
            phone='+77000000001', is_active=False)
        self.code = EmailVerificationCode.objects.create(user=self.user, code='123456')
        self.url = f'/accounts/verify-email/{self.user.pk}/'

    def test_code_invalidated_after_max_attempts(self):
        from .models import EmailVerificationCode
        for _ in range(EmailVerificationCode.MAX_ATTEMPTS):
            self.client.post(self.url, {'code': '000000'})
        self.assertFalse(EmailVerificationCode.objects.filter(user=self.user).exists())
        # Даже правильный код после этого не активирует аккаунт
        self.client.post(self.url, {'code': '123456'})
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

    def test_correct_code_activates_after_few_mistakes(self):
        self.client.post(self.url, {'code': '000000'})
        self.client.post(self.url, {'code': '123456'})
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    def test_verify_page_masks_email(self):
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, 'u@test.com')
        self.assertContains(r, 'u***@test.com')

    def test_resend_rejects_get_and_throttles_post(self):
        r_get = self.client.get(f'/accounts/resend-code/{self.user.pk}/')
        self.assertEqual(r_get.status_code, 405)
        self.client.post(f'/accounts/resend-code/{self.user.pk}/')
        self.code.refresh_from_db()
        self.assertEqual(self.code.code, '123456')  # код не перевыпущен

    def test_logout_requires_post(self):
        self.user.is_active = True
        self.user.save()
        self.client.force_login(self.user)
        self.assertEqual(self.client.get('/accounts/logout/').status_code, 405)
        r = self.client.post('/accounts/logout/')
        self.assertEqual(r.status_code, 302)


class StrictPasswordResetTest(TestCase):
    """Сброс пароля работает только для существующих активных аккаунтов с паролем."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.active_user = User.objects.create_user(
            username='realuser', email='real@test.kg', password='SecurePass123!', phone='+996700000010'
        )
        self.inactive_user = User.objects.create_user(
            username='pendinguser', email='pending@test.kg', password='SecurePass123!',
            phone='+996700000011', is_active=False
        )
        self.google_user = User.objects.create_user(
            username='googleuser', email='google@test.kg', password=None, phone='+996700000012'
        )
        self.google_user.set_unusable_password()
        self.google_user.save()

    def tearDown(self):
        from django.core.cache import cache
        cache.clear()

    def test_nonexistent_email_shows_error_and_sends_nothing(self):
        from django.core import mail
        r = self.client.post('/accounts/password_reset/', {'email': 'doesnotexist@test.kg'})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'не найден в системе')
        self.assertEqual(len(mail.outbox), 0)

    def test_inactive_email_shows_error(self):
        from django.core import mail
        r = self.client.post('/accounts/password_reset/', {'email': 'pending@test.kg'})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'ещё не активирован')
        self.assertEqual(len(mail.outbox), 0)

    def test_google_only_account_can_reset_and_set_password(self):
        import re
        from django.core import mail
        r = self.client.post('/accounts/password_reset/', {'email': 'google@test.kg'})
        self.assertRedirects(r, '/accounts/password_reset/done/')
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['google@test.kg'])

        # Проверяем полный цикл: переход по ссылке из письма и установка нового пароля
        match = re.search(r'/accounts/reset/([^/\s]+)/([^/\s]+)/', mail.outbox[0].body)
        self.assertIsNotNone(match)
        confirm_url = match.group(0)
        r_get = self.client.get(confirm_url, follow=True)
        self.assertEqual(r_get.status_code, 200)
        post_url = r_get.redirect_chain[-1][0]
        r_post = self.client.post(post_url, {
            'new_password1': 'NewGooglePass123!',
            'new_password2': 'NewGooglePass123!',
        })
        self.assertRedirects(r_post, '/accounts/reset/done/')
        self.google_user.refresh_from_db()
        self.assertTrue(self.google_user.check_password('NewGooglePass123!'))

    def test_existing_active_account_receives_email(self):
        from django.core import mail
        r = self.client.post('/accounts/password_reset/', {'email': 'REAL@test.kg'})
        self.assertRedirects(r, '/accounts/password_reset/done/')
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['real@test.kg'])


class AppsScriptEmailBackendTest(TestCase):
    """Проверка валидации ответов AppsScriptEmailBackend."""

    def test_rejects_html_login_redirect_page(self):
        from unittest.mock import MagicMock, patch
        from django.core.mail import EmailMessage
        from django.test import override_settings
        from clinic_queue.email_backend import AppsScriptEmailBackend

        fake_resp = MagicMock(status_code=200, url='https://accounts.google.com/ServiceLogin', text='<!DOCTYPE html><html>Sign in</html>')
        with override_settings(APPS_SCRIPT_URL='https://script.google.com/macros/s/test/exec', APPS_SCRIPT_SECRET='sec'):
            with patch('clinic_queue.email_backend.requests.post', return_value=fake_resp):
                backend = AppsScriptEmailBackend(fail_silently=False)
                msg = EmailMessage('Subj', 'Body', 'from@test.kg', ['to@test.kg'])
                with self.assertRaises(RuntimeError):
                    backend.send_messages([msg])

    def test_rejects_json_error_payload(self):
        from unittest.mock import MagicMock, patch
        from django.core.mail import EmailMessage
        from django.test import override_settings
        from clinic_queue.email_backend import AppsScriptEmailBackend

        fake_resp = MagicMock(status_code=200, url='https://script.googleusercontent.com/echo', text='{"ok": false, "error": "Invalid secret"}')
        with override_settings(APPS_SCRIPT_URL='https://script.google.com/macros/s/test/exec', APPS_SCRIPT_SECRET='bad'):
            with patch('clinic_queue.email_backend.requests.post', return_value=fake_resp):
                backend = AppsScriptEmailBackend(fail_silently=False)
                msg = EmailMessage('Subj', 'Body', 'from@test.kg', ['to@test.kg'])
                with self.assertRaises(RuntimeError):
                    backend.send_messages([msg])

    def test_accepts_json_ok_payload(self):
        from unittest.mock import MagicMock, patch
        from django.core.mail import EmailMessage
        from django.test import override_settings
        from clinic_queue.email_backend import AppsScriptEmailBackend

        fake_resp = MagicMock(status_code=200, url='https://script.googleusercontent.com/echo', text='{"ok": true}')
        with override_settings(APPS_SCRIPT_URL='https://script.google.com/macros/s/test/exec', APPS_SCRIPT_SECRET='good'):
            with patch('clinic_queue.email_backend.requests.post', return_value=fake_resp) as mock_post:
                backend = AppsScriptEmailBackend(fail_silently=False)
                msg = EmailMessage('Subj', 'Body', 'from@test.kg', ['to@test.kg'])
                self.assertEqual(backend.send_messages([msg]), 1)
                sent_json = mock_post.call_args.kwargs['json']
                self.assertNotIn('html', sent_json)

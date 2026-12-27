import logging
import secrets

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import PasswordChangeView, PasswordResetView
from django.core.mail import send_mail
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse_lazy
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from queue_app.services import get_client_ip
from .forms import LoginForm, ProfileEditForm, RegisterForm, StrictPasswordResetForm
from .models import CustomUser, EmailVerificationCode

logger = logging.getLogger(__name__)


def _ratelimit_ip(group, request):
    """Определяет IP клиента с учётом TRUSTED_PROXY_COUNT."""
    return get_client_ip(request) or 'unknown'


def _mask_email(email):
    """Маскирует email (user@example.com -> us***@example.com) для страниц без авторизации."""
    if not email or '@' not in email:
        return ''
    local, domain = email.split('@', 1)
    visible = local[:2] if len(local) > 2 else local[:1]
    return f'{visible}***@{domain}'


# Rate limiting (django-ratelimit) — с безопасным fallback на django.core.cache
try:
    from django_ratelimit.decorators import ratelimit
    _RATELIMIT_AVAILABLE = True
except ImportError:
    _RATELIMIT_AVAILABLE = False
    from functools import wraps
    from django.core.cache import cache

    def ratelimit(key='ip', rate='5/m', method='POST', block=False, **_kwargs):
        """Fallback-ограничитель частоты на django.core.cache, если django-ratelimit не установлен."""
        count_str, period = rate.split('/')
        limit = int(count_str)
        window = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}[period]
        methods = {method.upper()} if isinstance(method, str) else {m.upper() for m in method}

        def decorator(func):
            @wraps(func)
            def wrapped(request, *args, **kwargs):
                if request.method in methods:
                    ip = key(None, request) if callable(key) else (get_client_ip(request) or 'unknown')
                    cache_key = f'rl:{func.__name__}:{ip}'
                    hits = cache.get(cache_key, 0) + 1
                    cache.set(cache_key, hits, timeout=window)
                    request.limited = hits > limit
                else:
                    request.limited = False
                return func(request, *args, **kwargs)
            return wrapped
        return decorator


def _has_doctor_profile(user):
    return user.is_doctor and hasattr(user, 'specialist_profile')


@ratelimit(key=_ratelimit_ip, rate='3/m', method='POST', block=False)
def register_view(request):
    if request.user.is_authenticated:
        if request.user.is_superuser or request.user.is_staff:
            return redirect('admin_dashboard')
        if _has_doctor_profile(request.user):
            return redirect('doctor_dashboard')
        return redirect('home')

    if getattr(request, 'limited', False):
        messages.error(request, 'Слишком много попыток регистрации. Повторите через 1 минуту.')
        return render(request, 'accounts/register.html', {'form': RegisterForm()}, status=429)

    if request.method == 'POST':
        form = RegisterForm(request.POST)
        if form.is_valid():
            user = form.save()
            user.is_active = False
            user.save(update_fields=['is_active'])

            code_str = EmailVerificationCode.generate_code()
            EmailVerificationCode.objects.filter(user=user).delete()
            EmailVerificationCode.objects.create(user=user, code=code_str)
            request.session['pending_verify_user_id'] = user.id

            try:
                subject = 'Подтверждение регистрации — МедЗапись'
                message = (
                    f'Здравствуйте, {user.get_full_name()}!\n\n'
                    f'Ваш код для подтверждения регистрации: {code_str}\n\n'
                    f'Код действует 10 минут. Введите его на странице подтверждения, чтобы активировать аккаунт.'
                )
                sent = send_mail(
                    subject,
                    message,
                    settings.DEFAULT_FROM_EMAIL,
                    [user.email],
                    fail_silently=False,
                )
                if sent:
                    messages.success(request, 'Код подтверждения отправлен на ваш email.')
                else:
                    logger.error('Verification email returned 0 sent for user=%s (%s)', user.id, user.email)
                    messages.warning(
                        request,
                        'Аккаунт создан, но почтовый сервис не подтвердил отправку письма. '
                        'Попробуйте запросить код повторно через минуту или войдите через Google.'
                    )
            except Exception:
                logger.exception('Failed to send verification email to %s', user.email)
                messages.warning(
                    request,
                    'Не удалось отправить письмо с кодом. Попробуйте запросить код повторно через минуту '
                    'или обратитесь в поддержку.'
                )

            return redirect('verify_email', user_id=user.id)
        else:
            messages.error(request, 'Пожалуйста, исправьте ошибки в форме.')
    else:
        form = RegisterForm()

    return render(request, 'accounts/register.html', {'form': form})


@ratelimit(key=_ratelimit_ip, rate='10/m', method='POST', block=False)
def verify_email_view(request, user_id):
    user = get_object_or_404(CustomUser, id=user_id)

    if user.is_active:
        messages.info(request, 'Ваш email уже подтвержден.')
        return redirect('login')

    if request.method == 'POST':
        if getattr(request, 'limited', False):
            messages.error(request, 'Слишком много попыток. Повторите через 1 минуту.')
            return render(request, 'accounts/verify_email.html', {
                'target_user': user,
                'masked_email': _mask_email(user.email),
            }, status=429)

        code_input = (request.POST.get('code') or '').strip()
        with transaction.atomic():
            verification = (
                EmailVerificationCode.objects.select_for_update()
                .filter(user=user)
                .first()
            )
            if verification is None:
                messages.error(request, 'Код не найден. Пожалуйста, запросите новый код.')
            elif secrets.compare_digest(verification.code, code_input):
                if verification.is_expired():
                    messages.error(request, 'Код истек. Пожалуйста, запросите новый код.')
                else:
                    user.is_active = True
                    user.save(update_fields=['is_active'])
                    verification.delete()
                    request.session.pop('pending_verify_user_id', None)
                    login(request, user, backend='django.contrib.auth.backends.ModelBackend')
                    messages.success(
                        request,
                        f'Добро пожаловать, {user.get_full_name()}! Ваш email успешно подтвержден.'
                    )
                    return redirect('home')
            else:
                verification.attempts += 1
                if verification.attempts >= EmailVerificationCode.MAX_ATTEMPTS:
                    verification.delete()
                    messages.error(request, 'Слишком много неверных попыток. Запросите новый код.')
                else:
                    verification.save(update_fields=['attempts'])
                    left = EmailVerificationCode.MAX_ATTEMPTS - verification.attempts
                    messages.error(request, f'Неверный код. Осталось попыток: {left}.')

    return render(request, 'accounts/verify_email.html', {
        'target_user': user,
        'masked_email': _mask_email(user.email),
    })


@require_POST
@ratelimit(key=_ratelimit_ip, rate='5/m', method='POST', block=False)
def resend_code_view(request, user_id):
    user = get_object_or_404(CustomUser, id=user_id)

    if user.is_active:
        return redirect('login')

    previous = EmailVerificationCode.objects.filter(user=user).first()
    if getattr(request, 'limited', False) or (previous and not previous.can_resend()):
        messages.error(request, 'Новый код можно запросить не чаще одного раза в минуту.')
        return redirect('verify_email', user_id=user.id)

    code_str = EmailVerificationCode.generate_code()
    EmailVerificationCode.objects.filter(user=user).delete()
    EmailVerificationCode.objects.create(user=user, code=code_str)

    try:
        subject = 'Новый код подтверждения — МедЗапись'
        message = (
            f'Здравствуйте, {user.get_full_name()}!\n\n'
            f'Ваш новый код для подтверждения регистрации: {code_str}\n\n'
            f'Код действует 10 минут.'
        )
        sent = send_mail(
            subject,
            message,
            settings.DEFAULT_FROM_EMAIL,
            [user.email],
            fail_silently=False,
        )
        if sent:
            messages.success(request, 'Новый код успешно отправлен на вашу почту.')
        else:
            logger.error('Resend verification email returned 0 for user=%s (%s)', user.id, user.email)
            messages.error(request, 'Почтовый сервис не подтвердил отправку. Попробуйте позже.')
    except Exception:
        logger.exception('Failed to resend verification email to %s', user.email)
        messages.error(request, 'Ошибка при отправке почты. Попробуйте позже.')

    return redirect('verify_email', user_id=user.id)


@ratelimit(key=_ratelimit_ip, rate='5/m', method='POST', block=False)
def login_view(request):
    was_limited = getattr(request, 'limited', False)
    if was_limited:
        return render(request, 'accounts/login.html', {
            'form': LoginForm(),
            'rate_limit_error': 'Слишком много попыток входа. Повторите через 1 минуту.',
        }, status=429)

    if request.user.is_authenticated:
        if request.user.is_superuser or request.user.is_staff:
            return redirect('admin_dashboard')
        if _has_doctor_profile(request.user):
            return redirect('doctor_dashboard')
        return redirect('home')

    if request.method == 'POST':
        form = LoginForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            login(request, user)
            messages.success(request, f'Добро пожаловать, {user.get_full_name()}!')
            if user.is_superuser or user.is_staff:
                return redirect('admin_dashboard')
            if _has_doctor_profile(user):
                return redirect('doctor_dashboard')
            next_url = request.POST.get('next') or request.GET.get('next') or 'home'
            if next_url != 'home' and not url_has_allowed_host_and_scheme(
                    next_url, allowed_hosts={request.get_host()},
                    require_https=request.is_secure()):
                next_url = 'home'
            return redirect(next_url)
        else:
            messages.error(request, 'Неверный логин или пароль.')
    else:
        form = LoginForm()

    return render(request, 'accounts/login.html', {'form': form})


@require_POST
def logout_view(request):
    logout(request)
    messages.info(request, 'Вы успешно вышли из системы.')
    return redirect('login')


@login_required
def profile_view(request):
    """Единый профиль пользователя (с редактированием)."""
    if _has_doctor_profile(request.user):
        return redirect('doctor_dashboard')

    appointments = request.user.appointments.select_related(
        'specialist', 'service', 'time_slot'
    ).order_by('-created_at')

    if request.method == 'POST':
        form = ProfileEditForm(request.POST, request.FILES, instance=request.user)
        if form.is_valid():
            form.save()
            messages.success(request, 'Профиль успешно обновлён!')
            return redirect('profile')
        else:
            messages.error(request, 'Пожалуйста, исправьте ошибки в форме.')
    else:
        form = ProfileEditForm(instance=request.user)

    return render(request, 'accounts/profile.html', {
        'user': request.user,
        'appointments': appointments,
        'form': form,
    })


class CustomPasswordChangeView(PasswordChangeView):
    template_name = 'accounts/password_change.html'
    success_url = reverse_lazy('profile')

    def form_valid(self, form):
        messages.success(self.request, 'Ваш пароль успешно изменен!')
        return super().form_valid(form)


@method_decorator(ratelimit(key=_ratelimit_ip, rate='5/m', method='POST', block=False), name='dispatch')
class StrictPasswordResetView(PasswordResetView):
    """Сброс пароля только для существующих аккаунтов + rate limiting + обработка сбоев почты."""

    form_class = StrictPasswordResetForm
    html_email_template_name = 'registration/password_reset_email_html.html'

    def post(self, request, *args, **kwargs):
        if getattr(request, 'limited', False):
            form = self.get_form()
            return self.render_to_response(
                self.get_context_data(
                    form=form,
                    rate_limit_error='Слишком много запросов на сброс пароля. Повторите через 1 минуту.',
                ),
                status=429,
            )
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        try:
            return super().form_valid(form)
        except Exception:
            logger.exception('Password reset email failed for %s', form.cleaned_data.get('email'))
            form.add_error(
                None,
                'Не удалось отправить письмо для сброса пароля. '
                'Попробуйте позже или обратитесь в поддержку.',
            )
            return self.form_invalid(form)

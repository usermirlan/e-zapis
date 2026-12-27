from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from django.contrib.auth import get_user_model
import logging

logger = logging.getLogger(__name__)
User = get_user_model()


class RobustSocialAccountAdapter(DefaultSocialAccountAdapter):
    """
    Совместимый адаптер для allauth 65+.
    - Читает APP из settings
    - Автоматически связывает Google аккаунт с существующим пользователем по email
    - Предотвращает дублирование и ошибки входа
    """

    def get_app(self, request, provider, **kwargs):
        from allauth.socialaccount.models import SocialApp
        try:
            return super().get_app(request, provider, **kwargs)
        except SocialApp.MultipleObjectsReturned:
            return SocialApp.objects.filter(provider=provider).first()
        except Exception:
            return super().get_app(request, provider, **kwargs)

    def pre_social_login(self, request, sociallogin):
        """
        Если пользователь с таким email уже зарегистрирован (например, через форму),
        автоматически привязываем социальный аккаунт Google к существующему пользователю.
        """
        if sociallogin.is_existing:
            return

        # Извлекаем email из Google профиля
        email = None
        if sociallogin.account.extra_data:
            email = sociallogin.account.extra_data.get('email')
        
        if not email and sociallogin.email_addresses:
            for email_addr in sociallogin.email_addresses:
                if email_addr.email:
                    email = email_addr.email
                    break

        if not email:
            return

        # Проверяем, что провайдер подтвердил владение email (защита от захвата аккаунта)
        extra = sociallogin.account.extra_data or {}
        email_verified = extra.get('email_verified')
        if email_verified is None and sociallogin.email_addresses:
            email_verified = any(
                ea.email and ea.email.lower() == email.lower() and ea.verified
                for ea in sociallogin.email_addresses
            )
        if not email_verified:
            logger.warning("Skipping auto-connect for unverified social email: %s", email)
            return

        # Поиск существующего активного пользователя
        try:
            user = User.objects.filter(email__iexact=email, is_active=True).first()
            if user:
                sociallogin.connect(request, user)
                logger.info("Successfully connected Google account to existing user: %s", user.email)
        except Exception as e:
            logger.warning("Failed to auto-connect social account: %s", e)

    def populate_user(self, request, sociallogin, data):
        """
        Заполняем имя, фамилию и username для нового пользователя.
        """
        user = super().populate_user(request, sociallogin, data)
        extra = sociallogin.account.extra_data or {}

        if not user.first_name and extra.get('given_name'):
            user.first_name = extra.get('given_name')
        if not user.last_name and extra.get('family_name'):
            user.last_name = extra.get('family_name')

        return user

    def on_authentication_error(self, request, provider, error=None, exception=None, extra_context=None):
        """Логируем причину ошибки аутентификации"""
        logger.error(
            "Google auth error: provider=%s error=%s exception=%s extra=%s",
            provider.id if provider else None, error, exception, extra_context,
        )
        super().on_authentication_error(request, provider, error=error, exception=exception, extra_context=extra_context)

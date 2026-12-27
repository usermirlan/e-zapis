from pathlib import Path
import os
import re
import sys

try:
    from decouple import config, Config, RepositoryEnv
    _USE_DECOUPLE = True
except ImportError:
    _USE_DECOUPLE = False

BASE_DIR = Path(__file__).resolve().parent.parent
_ENV_PATH = BASE_DIR / '.env'
_ENV_CONFIG = Config(RepositoryEnv(str(_ENV_PATH))) if (_USE_DECOUPLE and _ENV_PATH.exists()) else None


def _cfg(key, default=None, cast=None):
    """Читает из os.environ / .env через decouple, иначе из default."""
    if _USE_DECOUPLE:
        reader = _ENV_CONFIG if _ENV_CONFIG is not None else config
        if cast is not None:
            return reader(key, default=default, cast=cast)
        return reader(key, default=default)
    val = os.environ.get(key, default)
    if cast and val is not None:
        return cast(val)
    return val


SECRET_KEY = _cfg(
    'SECRET_KEY',
    default='django-insecure-CHANGE-ME-in-production!'
)

DEBUG = _cfg('DEBUG', default=True, cast=bool)

if not DEBUG and SECRET_KEY.startswith('django-insecure'):
    from django.core.exceptions import ImproperlyConfigured
    raise ImproperlyConfigured('Задайте SECRET_KEY в .env для DEBUG=False')

_allowed = _cfg('ALLOWED_HOSTS', default='localhost,127.0.0.1')
ALLOWED_HOSTS = [h.strip() for h in _allowed.split(',') if h.strip()]
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
# Сколько доверенных обратных прокси стоит перед Django (Nginx, балансировщик хостинга).
# 0 — X-Forwarded-For игнорируется, IP для журнала аудита берётся из REMOTE_ADDR.
TRUSTED_PROXY_COUNT = _cfg('TRUSTED_PROXY_COUNT', default=0, cast=int)

# CSRF & Session Security for Production
_csrf_origins = _cfg('CSRF_TRUSTED_ORIGINS', default='https://*.onrender.com,https://ezapis.pythonanywhere.com')
CSRF_TRUSTED_ORIGINS = [o.strip() for o in _csrf_origins.split(',') if o.strip()]
_TESTING = len(sys.argv) > 1 and sys.argv[1] == 'test'
SESSION_COOKIE_SECURE = (not DEBUG) and (not _TESTING)
CSRF_COOKIE_SECURE = (not DEBUG) and (not _TESTING)
CSRF_COOKIE_HTTPONLY = False
SESSION_COOKIE_SAMESITE = 'Lax'
CSRF_COOKIE_SAMESITE = 'Lax'
SECURE_REFERRER_POLICY = 'same-origin'
if not DEBUG and not _TESTING:
    # На Render/Nginx редирект HTTP -> HTTPS обычно делает сам обратный прокси;
    # при необходимости включите SECURE_SSL_REDIRECT=True в переменных окружения.
    SECURE_SSL_REDIRECT = _cfg('SECURE_SSL_REDIRECT', default=False, cast=bool)
    SECURE_HSTS_SECONDS = _cfg('SECURE_HSTS_SECONDS', default=31536000, cast=int)
    SECURE_HSTS_INCLUDE_SUBDOMAINS = _cfg('SECURE_HSTS_INCLUDE_SUBDOMAINS', default=True, cast=bool)
    SECURE_HSTS_PRELOAD = _cfg('SECURE_HSTS_PRELOAD', default=False, cast=bool)

# ─── Приложения ───────────────────────────────────────────────────────────────
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.sites',

    # Наши приложения
    'accounts',
    'queue_app',

    # API и интеграции
    'rest_framework',
    'rest_framework.authtoken',
    'corsheaders',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.locale.LocaleMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

if DEBUG and os.environ.get('ENABLE_SCREENSHOT_AUTOLOGIN') == '1':
    MIDDLEWARE.append('clinic_queue.middleware.ScreenshotAutoLoginMiddleware')

_static_backend = (
    'whitenoise.storage.CompressedStaticFilesStorage'
    if DEBUG
    else 'whitenoise.storage.CompressedManifestStaticFilesStorage'
)
_cloud_name = _cfg('CLOUDINARY_CLOUD_NAME', default='')

if _cloud_name:
    CLOUDINARY_STORAGE = {
        'CLOUD_NAME': _cloud_name,
        'API_KEY': _cfg('CLOUDINARY_API_KEY', default=''),
        'API_SECRET': _cfg('CLOUDINARY_API_SECRET', default=''),
    }
    STORAGES = {
        'default': {
            'BACKEND': 'cloudinary_storage.storage.MediaCloudinaryStorage',
        },
        'staticfiles': {
            'BACKEND': _static_backend,
        },
    }
else:
    STORAGES = {
        'default': {
            'BACKEND': 'django.core.files.storage.FileSystemStorage',
        },
        'staticfiles': {
            'BACKEND': _static_backend,
        },
    }

# Тесты не должны зависеть от того, выполнялась ли команда collectstatic
if _TESTING:
    STORAGES['staticfiles']['BACKEND'] = 'django.contrib.staticfiles.storage.StaticFilesStorage'

ROOT_URLCONF = 'clinic_queue.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'queue_app.context_processors.notification_processor',
            ],
        },
    },
]

WSGI_APPLICATION = 'clinic_queue.wsgi.application'

# ─── База данных (PostgreSQL / SQLite fallback) ───────────────────────────────
_db_url = _cfg('DATABASE_URL', default='')
if _db_url:
    try:
        import dj_database_url
        DATABASES = {'default': dj_database_url.parse(_db_url, conn_max_age=600)}
    except ImportError:
        import warnings
        warnings.warn('dj-database-url not installed, falling back to SQLite')
        DATABASES = {
            'default': {
                'ENGINE': 'django.db.backends.sqlite3',
                'NAME': BASE_DIR / 'db.sqlite3',
            }
        }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }

# ─── Кастомная модель пользователя ────────────────────────────────────────────
AUTH_USER_MODEL = 'accounts.CustomUser'

AUTHENTICATION_BACKENDS = [
    'django.contrib.auth.backends.ModelBackend',
]

# ─── Django Sites Framework ───────────────────────────────────────────────────
SITE_ID = 1

# ─── Allauth Configuration ────────────────────────────────────────────────────
# Совместимо с django-allauth 64.x (в requirements.txt)
ACCOUNT_AUTHENTICATION_METHOD = 'email'
ACCOUNT_EMAIL_REQUIRED = True
ACCOUNT_USERNAME_REQUIRED = False
ACCOUNT_UNIQUE_EMAIL = True
ACCOUNT_EMAIL_VERIFICATION = 'none'
ACCOUNT_DEFAULT_HTTP_PROTOCOL = 'http' if DEBUG else 'https'
ACCOUNT_EMAIL_SUBJECT_PREFIX = '[MedZapis] '
SOCIALACCOUNT_AUTO_SIGNUP = True
SOCIALACCOUNT_LOGIN_ON_GET = True
SOCIALACCOUNT_EMAIL_AUTHENTICATION = True
SOCIALACCOUNT_EMAIL_AUTHENTICATION_AUTO_CONNECT = True
SOCIALACCOUNT_ADAPTER = 'accounts.adapter.RobustSocialAccountAdapter'
SOCIALACCOUNT_PROVIDERS = {
    'google': {
        'SCOPE': ['profile', 'email'],
        'AUTH_PARAMS': {'access_type': 'online'},
        'OAUTH_PKCE_ENABLED': True,
        'APP': {
            'client_id': _cfg('GOOGLE_CLIENT_ID', default=''),
            'secret': _cfg('GOOGLE_CLIENT_SECRET', default=''),
        }
    }
}

# ─── Channels (WebSockets Real-Time) ─────────────────────────────────────────
ASGI_APPLICATION = 'clinic_queue.asgi.application'
CHANNEL_LAYERS = {
    'default': {
        'BACKEND': 'channels.layers.InMemoryChannelLayer'
    }
}

# ─── Пароли ───────────────────────────────────────────────────────────────────
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# ─── Локализация ──────────────────────────────────────────────────────────────
LANGUAGE_CODE = 'ru'
TIME_ZONE = 'Asia/Bishkek'
USE_I18N = True
USE_TZ = True
LANGUAGES = [
    ('ru', 'Русский'),
    ('ky', 'Кыргызча'),
]
LOCALE_PATHS = [BASE_DIR / 'locale']

# ─── Статические файлы ────────────────────────────────────────────────────────
STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static'] if (BASE_DIR / 'static').exists() else []
STATIC_ROOT = BASE_DIR / 'staticfiles'

# ─── Медиафайлы (фото специалистов) ──────────────────────────────────────────
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# ─── Редиректы после входа/выхода ─────────────────────────────────────────────
LOGIN_URL = '/accounts/login/'
LOGIN_REDIRECT_URL = '/'
LOGOUT_REDIRECT_URL = '/accounts/login/'

# ─── Email (Apps Script HTTPS / SMTP fallback) ───────────────────────────────
APPS_SCRIPT_URL = _cfg('APPS_SCRIPT_URL', default='').strip()
APPS_SCRIPT_SECRET = _cfg('APPS_SCRIPT_SECRET', default='').strip()
if APPS_SCRIPT_URL:
    EMAIL_BACKEND = 'clinic_queue.email_backend.AppsScriptEmailBackend'
else:
    EMAIL_BACKEND = _cfg('EMAIL_BACKEND', default='django.core.mail.backends.smtp.EmailBackend')
EMAIL_HOST = _cfg('EMAIL_HOST', default='smtp.gmail.com')
EMAIL_PORT = _cfg('EMAIL_PORT', default=465, cast=int)
EMAIL_USE_TLS = _cfg('EMAIL_USE_TLS', default=False, cast=bool)
EMAIL_USE_SSL = _cfg('EMAIL_USE_SSL', default=True, cast=bool)
EMAIL_HOST_USER = _cfg('EMAIL_HOST_USER', default='')
EMAIL_HOST_PASSWORD = _cfg('EMAIL_HOST_PASSWORD', default='')
DEFAULT_FROM_EMAIL = _cfg('DEFAULT_FROM_EMAIL', default='mirlanakunaliev@gmail.com')

# ─── Сообщения — маппинг тегов ────────────────────────────────────────────────
from django.contrib.messages import constants as message_constants
MESSAGE_TAGS = {
    message_constants.ERROR: 'danger',
}
DATA_UPLOAD_MAX_NUMBER_FIELDS = 2000

# ─── Динамическое подключение (Survival Mode) ──────────────────────────────────
try:
    import daphne
    if 'daphne' not in INSTALLED_APPS:
        INSTALLED_APPS.insert(0, 'daphne')
except ImportError:
    pass

try:
    import allauth
    if 'allauth' not in INSTALLED_APPS:
        INSTALLED_APPS += [
            'allauth',
            'allauth.account',
            'allauth.socialaccount',
            'allauth.socialaccount.providers.google',
        ]
    if 'allauth.account.middleware.AccountMiddleware' not in MIDDLEWARE:
        MIDDLEWARE.append('allauth.account.middleware.AccountMiddleware')
    if 'allauth.account.auth_backends.AuthenticationBackend' not in AUTHENTICATION_BACKENDS:
        AUTHENTICATION_BACKENDS.append('allauth.account.auth_backends.AuthenticationBackend')
    SOCIALACCOUNT_ADAPTER = 'accounts.adapter.RobustSocialAccountAdapter'
except ImportError:
    pass

try:
    import channels
    if 'channels' not in INSTALLED_APPS:
        INSTALLED_APPS.append('channels')
except ImportError:
    pass

try:
    import cloudinary_storage
    import cloudinary
    if 'cloudinary_storage' not in INSTALLED_APPS:
        INSTALLED_APPS += ['cloudinary_storage', 'cloudinary']
except ImportError:
    pass

# ─── Django REST Framework & CORS ──────────────────────────────────────────────
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework.authentication.TokenAuthentication',
        'rest_framework.authentication.SessionAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticatedOrReadOnly',
    ],
}

if DEBUG:
    CORS_ALLOW_ALL_ORIGINS = True
else:
    CORS_ALLOW_ALL_ORIGINS = False
    CORS_ALLOWED_ORIGINS = [
        f'https://{host}' for host in ALLOWED_HOSTS
        if host not in ('localhost', '127.0.0.1', '*') and not host.startswith('.')
    ]
    CORS_ALLOWED_ORIGIN_REGEXES = [
        rf'^https://[^/]+{re.escape(host)}$' for host in ALLOWED_HOSTS
        if host.startswith('.') and len(host) > 1
    ]

# ─── Logging ──────────────────────────────────────────────────────────────────
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '[{levelname}] {asctime} {module}: {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': 'WARNING',
    },
    'loggers': {
        'django': {
            'handlers': ['console'],
            'level': 'INFO' if DEBUG else 'WARNING',
            'propagate': False,
        },
        'queue_app': {
            'handlers': ['console'],
            'level': 'DEBUG' if DEBUG else 'INFO',
            'propagate': False,
        },
        'accounts': {
            'handlers': ['console'],
            'level': 'DEBUG' if DEBUG else 'INFO',
            'propagate': False,
        },
        'clinic_queue': {
            'handlers': ['console'],
            'level': 'DEBUG' if DEBUG else 'INFO',
            'propagate': False,
        },
    },
}
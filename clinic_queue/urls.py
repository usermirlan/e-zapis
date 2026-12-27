from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path, re_path
from django.views import defaults as default_views
from django.views.generic import RedirectView
from django.views.static import serve

from accounts.views import StrictPasswordResetView
from clinic_queue import pwa
from queue_app import views as app_views

# Отключаем ссылку "ОТКРЫТЬ САЙТ" в Django Admin
admin.site.site_url = None

handler404 = 'queue_app.views.custom_404_view'

urlpatterns = [
    # Favicon Redirect to solve 404s
    path('favicon.ico', RedirectView.as_view(url='/static/pwa/favicon-32.png')),
    path('admin/', admin.site.urls),
    path('accounts/', include('accounts.urls')),
    path(
        'accounts/password_reset/',
        StrictPasswordResetView.as_view(),
        name='password_reset',
    ),
    path('accounts/', include('django.contrib.auth.urls')),
    path('i18n/', include('django.conf.urls.i18n')),
]

# Dynamic Allauth URLs inclusion (Survival Mode)
try:
    import allauth  # noqa: F401
    urlpatterns.append(path('accounts/', include('allauth.urls')))
except ImportError:
    pass

urlpatterns += [
    # PWA: манифест и service worker отдаются из корня, чтобы охватить весь сайт
    path('manifest.webmanifest', pwa.manifest, name='pwa_manifest'),
    path('sw.js', pwa.service_worker, name='pwa_service_worker'),
    path('offline/', pwa.offline, name='pwa_offline'),
    path('', include('queue_app.urls')),
]

if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
    # Тестовые маршруты для просмотра страниц ошибок при разработке
    urlpatterns += [
        path('test-404/', default_views.page_not_found, {'exception': Exception('Test 404')}),
        path('test-403/', default_views.permission_denied, {'exception': Exception('Test 403')}),
        path('test-500/', default_views.server_error),
    ]

# Публичные медиафайлы (фото врачей/профилей).
# Медицинские вложения (medical_attachments/) НИКОГДА не отдаются напрямую —
# только через авторизованные представления download_attachment / admin_attachment_file.
urlpatterns += [
    re_path(
        r'^media/(?!medical_attachments/)(?P<path>.*)$',
        serve,
        {'document_root': settings.MEDIA_ROOT},
    ),
]

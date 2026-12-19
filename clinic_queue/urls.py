from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import path, include, re_path
from django.conf import settings
from django.conf.urls.static import static
from django.views import defaults as default_views
from django.views.generic import RedirectView
from django.views.static import serve
from queue_app import views as app_views
from clinic_queue import pwa

# Отключаем ссылку "ОТКРЫТЬ САЙТ" в Django Admin
admin.site.site_url = None

urlpatterns = [
    # Favicon Redirect to solve 404s
    path('favicon.ico', RedirectView.as_view(url='/static/pwa/favicon-32.png')),
    path('admin/', admin.site.urls),
    path('accounts/', include('accounts.urls')),
    path(
        'accounts/password_reset/',
        auth_views.PasswordResetView.as_view(
            html_email_template_name='registration/password_reset_email_html.html',
        ),
        name='password_reset',
    ),
    path('accounts/', include('django.contrib.auth.urls')),
    path('i18n/', include('django.conf.urls.i18n')),
]

# Dynamic Allauth URLs inclusion (Survival Mode)
try:
    import allauth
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
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
    # Тестовые маршруты для аутентичного просмотра страниц ошибок
    urlpatterns += [
        path('test-404/', default_views.page_not_found, {'exception': Exception("Test 404")}),
        path('test-403/', default_views.permission_denied, {'exception': Exception("Test 403")}),
        path('test-500/', default_views.server_error),
    ]

# Медиа-файлы (обязательно ДО ловушки 404!)
urlpatterns += [
    re_path(r'^media/(?P<path>.*)$', serve, {'document_root': settings.MEDIA_ROOT}),
]

# Ловушка 404 для DEBUG=True (ставим в самый конец!)
urlpatterns += [
    re_path(r'^.*$', app_views.custom_404_view),
]
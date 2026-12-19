"""
PWA (Progressive Web App): манифест, service worker и офлайн-страница.

Service worker отдаётся из корня сайта (/sw.js), чтобы его область действия
(scope) охватывала весь сайт. Личные страницы пациента и врача в кэш не
попадают: кэшируются только статические файлы и офлайн-страница.
"""
import json

from django.http import HttpResponse
from django.shortcuts import render
from django.templatetags.static import static
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_GET

# Меняйте при изменении sw.js или списка предзагружаемых файлов,
# чтобы браузеры удалили старый кэш.
PWA_VERSION = 'v1'
THEME_COLOR = '#0e7490'
BACKGROUND_COLOR = '#f4f7fa'


@require_GET
@cache_control(max_age=86400, public=True)
def manifest(request):
    data = {
        'id': '/',
        'name': 'МедЗапись — онлайн-запись к врачу',
        'short_name': 'МедЗапись',
        'description': 'Онлайн-запись в поликлинику и электронная очередь',
        'lang': 'ru',
        'start_url': '/?source=pwa',
        'scope': '/',
        'display': 'standalone',
        'orientation': 'portrait-primary',
        'theme_color': THEME_COLOR,
        'background_color': BACKGROUND_COLOR,
        'categories': ['medical', 'health'],
        'icons': [
            {'src': static('pwa/icon-192.png'), 'sizes': '192x192', 'type': 'image/png', 'purpose': 'any'},
            {'src': static('pwa/icon-512.png'), 'sizes': '512x512', 'type': 'image/png', 'purpose': 'any'},
            {'src': static('pwa/icon-maskable-512.png'), 'sizes': '512x512', 'type': 'image/png', 'purpose': 'maskable'},
        ],
        'shortcuts': [
            {'name': 'Записаться к врачу', 'url': '/specialists/', 'icons': [{'src': static('pwa/icon-192.png'), 'sizes': '192x192'}]},
            {'name': 'Мои записи', 'url': '/my-appointments/', 'icons': [{'src': static('pwa/icon-192.png'), 'sizes': '192x192'}]},
        ],
    }
    return HttpResponse(
        json.dumps(data, ensure_ascii=False, indent=2),
        content_type='application/manifest+json; charset=utf-8',
    )


@require_GET
@cache_control(no_cache=True)
def service_worker(request):
    response = render(request, 'pwa/sw.js', {
        'version': PWA_VERSION,
        'precache_json': json.dumps([
            '/offline/',
            static('pwa/icon-192.png'),
            static('pwa/icon-512.png'),
        ]),
    }, content_type='application/javascript; charset=utf-8')
    response['Service-Worker-Allowed'] = '/'
    return response


@require_GET
def offline(request):
    return render(request, 'pwa/offline.html', {'theme_color': THEME_COLOR})

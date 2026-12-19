import json

from django.test import TestCase


class PWATests(TestCase):
    def test_manifest(self):
        r = self.client.get('/manifest.webmanifest')
        self.assertEqual(r.status_code, 200)
        self.assertIn('application/manifest+json', r['Content-Type'])
        data = json.loads(r.content.decode('utf-8'))
        self.assertEqual(data['display'], 'standalone')
        self.assertEqual(data['start_url'].split('?')[0], '/')
        sizes = {i['sizes'] for i in data['icons']}
        self.assertIn('192x192', sizes)
        self.assertIn('512x512', sizes)
        self.assertTrue(any(i.get('purpose') == 'maskable' for i in data['icons']))

    def test_service_worker_served_from_root(self):
        r = self.client.get('/sw.js')
        self.assertEqual(r.status_code, 200)
        self.assertIn('javascript', r['Content-Type'])
        self.assertEqual(r['Service-Worker-Allowed'], '/')
        body = r.content.decode('utf-8')
        self.assertIn("'/offline/'", body.replace('"', "'"))
        self.assertNotIn('{%', body)
        self.assertNotIn('&quot;', body)

    def test_offline_page(self):
        r = self.client.get('/offline/')
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Нет подключения')

    def test_pages_link_manifest(self):
        r = self.client.get('/')
        self.assertContains(r, 'rel="manifest"')
        self.assertContains(r, "serviceWorker.register('/sw.js'")

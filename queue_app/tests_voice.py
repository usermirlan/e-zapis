"""Автоматизированные тесты голосового помощника (/api/voice-assist/)."""
from datetime import time, timedelta

from django.test import Client, TestCase
from django.utils import timezone

from .models import Service, Specialist, SpecialistAbsence, TimeSlot


class VoiceAssistantTest(TestCase):
    def setUp(self):
        self.client = Client()
        self.tomorrow = timezone.localdate() + timedelta(days=1)
        self.yesterday = timezone.localdate() - timedelta(days=1)

        self.svc_dent = Service.objects.create(name='Стоматология', duration_minutes=45)
        self.svc_eye = Service.objects.create(name='Офтальмология', duration_minutes=30)
        self.svc_cardio = Service.objects.create(name='Кардиология', duration_minutes=40)

        self.doc_dent = Specialist.objects.create(
            service=self.svc_dent, first_name='Исхак', last_name='Алишер уулу',
            cabinet='203', experience_years=5, is_active=True,
        )
        self.doc_eye = Specialist.objects.create(
            service=self.svc_eye, first_name='Байыш', last_name='Батыров',
            cabinet='201', experience_years=4, is_active=True,
        )

        self.slot_dent = TimeSlot.objects.create(
            specialist=self.doc_dent, date=self.tomorrow, time=time(10, 0), is_available=True,
        )
        self.slot_past = TimeSlot.objects.create(
            specialist=self.doc_dent, date=self.yesterday, time=time(10, 0), is_available=True,
        )
        self.slot_eye = TimeSlot.objects.create(
            specialist=self.doc_eye, date=self.tomorrow, time=time(11, 30), is_available=True,
        )

    def test_russian_symptom_matches_dentist_and_future_slot(self):
        r = self.client.get('/api/voice-assist/', {'q': 'У меня сильно болит зуб'})
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data['status'], 'matched')
        self.assertEqual(data['matched_service'], 'Стоматология')
        self.assertEqual(len(data['specialists']), 1)
        slots = data['specialists'][0]['slots']
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0]['id'], self.slot_dent.pk)
        self.assertEqual(slots[0]['booking_url'], f'/booking/{self.slot_dent.pk}/')

    def test_kyrgyz_symptom_matches_eye_doctor_in_kyrgyz(self):
        r = self.client.get('/api/voice-assist/', {'q': 'Көзүм ооруп жатат'})
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data['status'], 'matched')
        self.assertEqual(data['lang'], 'ky')
        self.assertEqual(data['matched_service'], 'Офтальмология')
        self.assertEqual(data['specialists'][0]['id'], self.doc_eye.pk)

    def test_doctor_name_lookup(self):
        r = self.client.get('/api/voice-assist/', {'q': 'Запишите к Батырову'})
        data = r.json()
        self.assertEqual(data['status'], 'matched')
        self.assertEqual(data['specialists'][0]['id'], self.doc_eye.pk)

    def test_navigation_command_my_appointments(self):
        r = self.client.get('/api/voice-assist/', {'q': 'Покажи мои записи'})
        data = r.json()
        self.assertEqual(data['status'], 'navigate')
        self.assertEqual(data['navigate_url'], '/my-appointments/')

    def test_empty_specialty_returns_honest_fallback(self):
        r = self.client.get('/api/voice-assist/', {'q': 'Жүрөгүм ооруп жатат'})
        data = r.json()
        self.assertEqual(data['status'], 'no_doctors_in_specialty')
        self.assertEqual(data['matched_service'], 'Кардиология')
        self.assertGreaterEqual(len(data['specialists']), 1)

    def test_absent_dates_excluded_from_slots(self):
        SpecialistAbsence.objects.create(
            specialist=self.doc_dent, start_date=self.tomorrow, end_date=self.tomorrow, reason='Отпуск',
        )
        r = self.client.get('/api/voice-assist/', {'q': 'Болит зуб'})
        data = r.json()
        self.assertEqual(data['specialists'][0]['slots'], [])

    def test_home_page_renders_voice_widget(self):
        r = self.client.get('/')
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'vaOpenBtn')
        self.assertContains(r, '/api/voice-assist/')

"""Тесты исправлений безопасности, админ-панели, вложений и бизнес-логики."""
from datetime import time, timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.utils import timezone

from .models import (
    Appointment, MedicalAttachment, Notification, PatientPenalty, TimeSlot,
)
from .services import book_slot, change_appointment_status, register_no_show
from .tests_booking import BaseBookingData, TOMORROW, make_user

User = get_user_model()


class SecurityHardeningTest(BaseBookingData, TestCase):
    def setUp(self):
        cache.clear()
        self.make_data()
        self.staff = make_user(20, is_staff=True)
        self.superuser = User.objects.create_superuser(
            username='superadmin', email='super@test.kg', password='SuperPassword123!',
            first_name='Super', last_name='Admin', phone='+996700000099'
        )
        self.doctor_user = make_user(21, is_doctor=True)
        self.specialist.user = self.doctor_user
        self.specialist.save()

    def tearDown(self):
        cache.clear()

    def test_media_medical_attachments_blocked_publicly(self):
        r = self.client.get('/media/medical_attachments/2026/08/secret.pdf')
        self.assertEqual(r.status_code, 404)

    def test_staff_cannot_escalate_or_modify_superuser(self):
        c = Client()
        c.force_login(self.staff)

        r_add = c.post('/dashboard/users/add/', {
            'username': 'evilsuper', 'email': 'evil@test.kg',
            'password': 'StrongPassword123!', 'role': 'admin',
        })
        self.assertEqual(r_add.status_code, 403)
        self.assertFalse(User.objects.filter(username='evilsuper').exists())

        self.assertEqual(c.post(f'/dashboard/users/{self.superuser.pk}/toggle/').status_code, 403)
        self.assertEqual(c.post(f'/dashboard/users/{self.superuser.pk}/delete/').status_code, 403)
        self.assertEqual(c.get(f'/dashboard/users/{self.superuser.pk}/password/').status_code, 403)
        self.assertEqual(c.post(f'/dashboard/users/{self.p1.pk}/role/?role=staff').status_code, 403)

    def test_admin_users_shows_all_roles_and_filters(self):
        c = Client()
        c.force_login(self.superuser)

        r_all = c.get('/dashboard/users/')
        self.assertEqual(r_all.status_code, 200)
        usernames = {u.username for u in r_all.context['users']}
        self.assertIn('superadmin', usernames)
        self.assertIn(self.doctor_user.username, usernames)
        self.assertIn(self.p1.username, usernames)

        r_doc = c.get('/dashboard/users/?role=doctor')
        self.assertEqual({u.username for u in r_doc.context['users']}, {self.doctor_user.username})

        r_admin = c.get('/dashboard/users/?role=admin')
        self.assertEqual({u.username for u in r_admin.context['users']}, {'superadmin', self.staff.username})

    def test_admin_attachment_rejects_html_upload(self):
        c = Client()
        c.force_login(self.superuser)
        bad_file = SimpleUploadedFile('xss.html', b'<script>alert(1)</script>', content_type='text/html')
        c.post('/dashboard/attachments/upload/', {
            'patient': self.p1.pk,
            'title': 'Bad file',
            'file_type': 'other',
            'file': bad_file,
        })
        self.assertEqual(MedicalAttachment.objects.count(), 0)

    def test_attachment_response_forces_download_for_non_safe_content(self):
        from .views import _build_attachment_response
        att = MedicalAttachment.objects.create(
            patient=self.p1,
            title='Fake html',
            file_type='other',
            file=SimpleUploadedFile('test.html', b'<html><script>alert(1)</script></html>'),
        )
        try:
            resp = _build_attachment_response(att, as_attachment=False)
            self.assertEqual(resp['Content-Type'], 'application/octet-stream')
            self.assertIn('attachment;', resp['Content-Disposition'])
            self.assertEqual(resp['X-Content-Type-Options'], 'nosniff')
        finally:
            att.file.delete(save=False)
            att.delete()

    def test_csv_export_escapes_formula_injection(self):
        self.p1.first_name = '=CMD|calc'
        self.p1.save()
        c = Client()
        c.force_login(self.superuser)
        r = c.get('/dashboard/users/export/')
        self.assertEqual(r.status_code, 200)
        body = r.content.decode('utf-8-sig')
        self.assertIn("'=CMD|calc", body)

    def test_absence_preserves_completed_appointments_and_cancels_active(self):
        completed_appt = book_slot(self.p1, self.slot.pk)
        change_appointment_status(completed_appt, 'completed')
        active_appt = book_slot(self.p2, self.slot2.pk)

        c = Client()
        c.force_login(self.superuser)
        c.post(f'/dashboard/specialists/{self.specialist.pk}/absence/', {
            'start_date': TOMORROW.isoformat(),
            'end_date': TOMORROW.isoformat(),
            'reason': 'Отпуск',
        })
        completed_appt.refresh_from_db()
        active_appt.refresh_from_db()
        self.assertEqual(completed_appt.status, 'completed')
        self.assertEqual(active_appt.status, 'cancelled')
        self.assertTrue(Notification.objects.filter(user=self.p2, appointment=active_appt).exists())

    def test_admin_generate_slots_rejects_zero_duration_and_huge_range(self):
        c = Client()
        c.force_login(self.superuser)
        r1 = c.post('/dashboard/generate-slots/', {
            'specialist_id': self.specialist.pk,
            'start_date': TOMORROW.isoformat(),
            'end_date': TOMORROW.isoformat(),
            'duration': '0',
            'work_start': '09:00',
            'work_end': '12:00',
        })
        self.assertEqual(r1.status_code, 302)
        r2 = c.post('/dashboard/generate-slots/', {
            'specialist_id': self.specialist.pk,
            'start_date': TOMORROW.isoformat(),
            'end_date': (TOMORROW + timedelta(days=365)).isoformat(),
            'duration': '30',
            'work_start': '09:00',
            'work_end': '12:00',
        })
        self.assertEqual(r2.status_code, 302)

    def test_admin_mark_all_read_does_not_clear_other_users_notifications(self):
        doc_notif = Notification.objects.create(user=self.doctor_user, message='Для врача')
        admin_notif = Notification.objects.create(user=self.superuser, message='Для админа')

        c = Client()
        c.force_login(self.superuser)
        c.post('/dashboard/notifications/read-all/')

        doc_notif.refresh_from_db()
        admin_notif.refresh_from_db()
        self.assertFalse(doc_notif.is_read)
        self.assertTrue(admin_notif.is_read)

    def test_expired_block_reset_before_new_no_show(self):
        PatientPenalty.objects.create(
            patient=self.p1,
            missed_count=3,
            is_blocked=True,
            blocked_until=timezone.now() - timedelta(days=1),
        )
        appt = book_slot(self.p1, self.slot.pk)
        # Восстанавливаем просроченную блокировку (имитируем, что get_active_block не вызывался до no_show)
        PatientPenalty.objects.filter(patient=self.p1).update(
            missed_count=3, is_blocked=True, blocked_until=timezone.now() - timedelta(days=1),
        )
        penalty = register_no_show(appt)
        self.assertFalse(penalty.is_blocked)
        self.assertEqual(penalty.missed_count, 1)

    def test_cancel_appointment_notifies_doctor(self):
        appt = book_slot(self.p1, self.slot.pk)
        c = Client()
        c.force_login(self.p1)
        c.post(f'/my-appointments/cancel/{appt.pk}/')
        self.assertTrue(
            Notification.objects.filter(
                user=self.doctor_user, appointment=appt, notification_type='cancelled'
            ).exists()
        )

    def test_api_token_login_is_rate_limited(self):
        c = Client()
        for _ in range(5):
            r = c.post('/api/v1/auth/login/', {'username': 'patient1', 'password': 'wrong'})
            self.assertNotEqual(r.status_code, 429)
        r6 = c.post('/api/v1/auth/login/', {'username': 'patient1', 'password': 'testpass123'})
        self.assertEqual(r6.status_code, 429)

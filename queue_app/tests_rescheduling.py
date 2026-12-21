"""Перенос записи и обновление электронного талона пациента."""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import time, timedelta
from unittest import skipUnless

from django.core import mail
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from .models import Appointment, AuditLog, MedicalRecord, SpecialistAbsence, TimeSlot
from .services import (
    BookingError, book_slot, cancel_appointment, change_appointment_status, reschedule_appointment,
)
from .tests_booking import BaseBookingData


class RescheduleTest(BaseBookingData, TestCase):
    def setUp(self):
        self.make_data()
        self.appointment = book_slot(self.p1, self.slot.pk)
        self.target = TimeSlot.objects.create(
            specialist=self.specialist, date=self.slot.date + timedelta(days=1), time=time(10))
        self.client.force_login(self.p1)
        self.url = reverse('reschedule_appointment', args=[self.appointment.pk])

    def move(self, target_id):
        return self.client.post(self.url, {
            'new_slot_id': target_id, 'current_slot_id': self.slot.pk,
        })

    def test_move_to_another_day_uses_next_daily_number(self):
        first = TimeSlot.objects.create(
            specialist=self.specialist, date=self.target.date, time=time(9))
        book_slot(self.p2, first.pk)
        response = self.move(self.target.pk)
        self.assertRedirects(response, reverse('my_appointments'), fetch_redirect_response=False)
        self.appointment.refresh_from_db()
        self.assertEqual(self.appointment.queue_number, 2)
        self.assertEqual(self.appointment.time_slot_id, self.target.pk)
        self.assertTrue(TimeSlot.objects.get(pk=self.slot.pk).is_available)
        self.assertFalse(TimeSlot.objects.get(pk=self.target.pk).is_available)
        self.assertTrue(AuditLog.objects.filter(action='RESCHEDULE_APPOINTMENT').exists())
        self.assertIn('перенесена', mail.outbox[0].subject)
        self.assertIn('№2', mail.outbox[0].subject)

    def test_same_day_preserves_number_and_confirmation(self):
        change_appointment_status(self.appointment, 'confirmed')
        self.move(self.slot2.pk)
        self.appointment.refresh_from_db()
        self.assertEqual(self.appointment.time_slot_id, self.slot2.pk)
        self.assertEqual(self.appointment.queue_number, 1)
        self.assertEqual(self.appointment.status, 'confirmed')

    def test_move_to_cancelled_slot(self):
        cancelled = book_slot(self.p2, self.target.pk)
        cancel_appointment(cancelled)
        self.assertContains(self.client.get(self.url), f'id="slot-{self.target.pk}"')
        self.move(self.target.pk)
        self.assertEqual(Appointment.objects.get(time_slot=self.target), self.appointment)
        self.assertTrue(AuditLog.objects.filter(action='ARCHIVE_CANCELLED').exists())

    def test_existing_medical_record_is_preserved(self):
        old = book_slot(self.p2, self.target.pk)
        MedicalRecord.objects.create(appointment=old, diagnosis='Тест')
        cancel_appointment(old)
        self.assertNotContains(self.client.get(self.url), f'id="slot-{self.target.pk}"')
        page = self.client.get(reverse('specialist_detail', args=[self.specialist.pk]))
        self.assertEqual(page.context['slots_by_date'][self.target.date]['free_count'], 0)
        self.move(self.target.pk)
        self.assertTrue(MedicalRecord.objects.filter(appointment=old).exists())
        self.appointment.refresh_from_db()
        self.assertEqual(self.appointment.time_slot_id, self.slot.pk)

    def test_status_is_checked_again_before_move(self):
        Appointment.objects.filter(pk=self.appointment.pk).update(status='arrived')
        with self.assertRaises(BookingError) as error:
            reschedule_appointment(self.p1, self.appointment, self.target.pk)
        self.assertEqual(error.exception.code, 'changed')
        self.assertTrue(TimeSlot.objects.get(pk=self.target.pk).is_available)
        self.assertFalse(TimeSlot.objects.get(pk=self.slot.pk).is_available)

    def test_old_form_cannot_move_same_ticket_twice(self):
        self.move(self.target.pk)
        self.move(self.slot2.pk)
        self.appointment.refresh_from_db()
        self.assertEqual(self.appointment.time_slot_id, self.target.pk)
        self.assertTrue(TimeSlot.objects.get(pk=self.slot2.pk).is_available)
        self.assertEqual(len(mail.outbox), 1)

    def test_invalid_target_leaves_booking_intact(self):
        book_slot(self.p2, self.target.pk)
        for bad_id in ('bad', '', 10**30, self.slot.pk, self.target.pk):
            with self.subTest(target=bad_id):
                self.assertEqual(self.move(bad_id).status_code, 302)
        self.appointment.refresh_from_db()
        self.assertEqual(self.appointment.time_slot_id, self.slot.pk)
        self.assertFalse(TimeSlot.objects.get(pk=self.slot.pk).is_available)
        self.assertFalse(mail.outbox)

    def test_cannot_move_to_day_already_booked(self):
        other = TimeSlot.objects.create(
            specialist=self.specialist, date=self.target.date, time=time(9))
        book_slot(self.p1, other.pk)
        self.assertNotContains(self.client.get(self.url), f'id="slot-{self.target.pk}"')
        self.move(self.target.pk)
        self.appointment.refresh_from_db()
        self.assertEqual(self.appointment.time_slot_id, self.slot.pk)
        self.assertTrue(TimeSlot.objects.get(pk=self.target.pk).is_available)

    def test_absent_doctor_not_bookable_via_web_or_api(self):
        SpecialistAbsence.objects.create(
            specialist=self.specialist, start_date=self.target.date, end_date=self.target.date)
        self.move(self.target.pk)
        self.appointment.refresh_from_db()
        self.assertEqual(self.appointment.time_slot_id, self.slot.pk)
        for prefix in ('/api', '/api/v1'):
            data = self.client.get(f'{prefix}/specialists/{self.specialist.pk}/slots/').json()
            slots = data['slots'] if isinstance(data, dict) else data
            self.assertNotIn(self.target.pk, [slot['id'] for slot in slots])
        with self.assertRaises(BookingError):
            book_slot(self.p2, self.target.pk)


class TicketStatusTest(BaseBookingData, TestCase):
    def setUp(self):
        self.make_data()
        self.appt = book_slot(self.p1, self.slot.pk, 'Личные данные')
        self.url = f'/api/appointments/{self.appt.pk}/status/'

    def test_ticket_uses_own_status_and_stops_when_cancelled(self):
        self.client.force_login(self.p1)
        ticket = self.client.get(reverse('appointment_success', args=[self.appt.pk]))
        self.assertContains(ticket, self.url)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(response.json(), {
            'status': 'pending', 'status_display': self.appt.get_status_display(),
            'active': True, 'time_slot_id': self.slot.pk,
        })
        cancel_appointment(self.appt)
        data = self.client.get(self.url).json()
        self.assertEqual(data['status'], 'cancelled')
        self.assertFalse(data['active'])

    def test_status_is_private_and_read_only(self):
        self.assertEqual(self.client.get(self.url).status_code, 401)
        self.client.force_login(self.p2)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.client.force_login(self.p1)
        self.assertEqual(self.client.post(self.url).status_code, 405)


@skipUnless(connection.vendor == 'postgresql', 'Требуется SELECT FOR UPDATE')
class ConcurrentRescheduleTest(BaseBookingData, TransactionTestCase):
    def setUp(self):
        self.make_data()
        self.appointment = book_slot(self.p1, self.slot.pk)
        self.target = TimeSlot.objects.create(
            specialist=self.specialist, date=self.slot.date + timedelta(days=1), time=time(10))

    def race(self, *operations):
        barrier = threading.Barrier(len(operations), timeout=10)

        def run(operation):
            try:
                barrier.wait()
                operation()
                return 'ok'
            except BookingError as exc:
                return exc.code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(operations)) as pool:
            return list(pool.map(run, operations))

    def test_move_and_book_same_slot_have_one_winner(self):
        results = self.race(
            lambda: reschedule_appointment(self.p1, self.appointment, self.target.pk),
            lambda: book_slot(self.p2, self.target.pk),
        )
        self.assertCountEqual(results, ['ok', 'taken'])
        self.assertEqual(Appointment.objects.filter(time_slot=self.target).count(), 1)
        self.assertFalse(TimeSlot.objects.get(pk=self.target.pk).is_available)
        self.assertEqual(TimeSlot.objects.get(pk=self.slot.pk).is_available, results[0] == 'ok')

    def test_concurrent_move_and_new_booking_have_distinct_numbers(self):
        other = TimeSlot.objects.create(
            specialist=self.specialist, date=self.target.date, time=time(11))
        results = self.race(
            lambda: reschedule_appointment(self.p1, self.appointment, self.target.pk),
            lambda: book_slot(self.p2, other.pk),
        )
        self.assertEqual(results, ['ok', 'ok'])
        numbers = Appointment.objects.filter(time_slot__date=self.target.date).values_list(
            'queue_number', flat=True)
        self.assertCountEqual(numbers, [1, 2])

    def test_two_moves_of_one_ticket_do_not_leave_a_closed_empty_slot(self):
        results = self.race(
            lambda: reschedule_appointment(self.p1, self.appointment, self.target.pk),
            lambda: reschedule_appointment(self.p1, self.appointment, self.slot2.pk),
        )
        self.assertCountEqual(results, ['ok', 'changed'])
        self.appointment.refresh_from_db()
        self.assertEqual(TimeSlot.objects.get(is_available=False).pk, self.appointment.time_slot_id)

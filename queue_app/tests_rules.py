"""
Тесты правил предметной области, добавленных после рецензии:
запись на прошедшее время текущего дня, допустимые переходы статусов,
освобождение слота при каскадном удалении, значение счётчика неявок
по умолчанию и определение IP-адреса клиента за обратным прокси.
"""
import unittest
from datetime import datetime, time, timedelta

from django.test import Client, RequestFactory, TestCase, override_settings
from django.utils import timezone

from .models import Appointment, PatientPenalty, TimeSlot
from .services import (
    BookingError, book_slot, cancel_appointment, change_appointment_status, get_client_ip,
)
from .tests_booking import BaseBookingData, make_user


def _local_now():
    return timezone.localtime()


class PastTimeTodayTest(BaseBookingData, TestCase):
    """Запись на сегодняшний слот, время которого уже наступило, запрещена."""

    def setUp(self):
        self.make_data()

    def _today_slot(self, delta_minutes):
        moment = _local_now() + timedelta(minutes=delta_minutes)
        if moment.date() != _local_now().date():
            self.skipTest('Тест не выполняется в первые/последние минуты суток')
        return TimeSlot.objects.create(specialist=self.specialist, date=moment.date(),
                                       time=moment.time().replace(second=0, microsecond=0))

    def test_today_slot_in_the_past_rejected(self):
        slot = self._today_slot(-30)
        with self.assertRaises(BookingError) as ctx:
            book_slot(self.p1, slot.pk)
        self.assertEqual(ctx.exception.code, 'past')
        self.assertEqual(Appointment.objects.count(), 0)

    def test_today_slot_in_the_future_accepted(self):
        slot = self._today_slot(+30)
        appt = book_slot(self.p1, slot.pk)
        self.assertEqual(appt.time_slot, slot)

    def test_past_slot_hidden_in_api(self):
        past = self._today_slot(-30)
        future = self._today_slot(+30)
        data = Client().get(f'/api/specialists/{self.specialist.pk}/slots/').json()
        items = data['slots'] if isinstance(data, dict) and 'slots' in data else data
        ids = {item['id'] for item in items}
        self.assertNotIn(past.pk, ids)
        self.assertIn(future.pk, ids)

    def test_cancelling_started_appointment_keeps_slot_closed(self):
        slot = self._today_slot(+30)
        appt = book_slot(self.p1, slot.pk)
        # Время приёма наступило — слот не должен вернуться в расписание
        TimeSlot.objects.filter(pk=slot.pk).update(
            time=(_local_now() - timedelta(minutes=5)).time())
        self.assertTrue(cancel_appointment(appt))
        slot.refresh_from_db()
        self.assertFalse(slot.is_available)


class StatusTransitionTest(BaseBookingData, TestCase):
    """Смена статуса проходит через таблицу Appointment.ALLOWED_TRANSITIONS."""

    def setUp(self):
        self.make_data()
        self.appt = book_slot(self.p1, self.slot.pk)

    def test_normal_lifecycle(self):
        for st in ('confirmed', 'arrived', 'in_progress', 'completed'):
            change_appointment_status(self.appt, st)
            self.assertEqual(self.appt.status, st)

    def test_final_statuses_cannot_change(self):
        change_appointment_status(self.appt, 'completed')
        for st in ('pending', 'confirmed', 'in_progress', 'cancelled', 'no_show'):
            with self.assertRaises(BookingError) as ctx:
                change_appointment_status(self.appt, st)
            self.assertEqual(ctx.exception.code, 'transition')
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.status, 'completed')

    def test_cancelled_cannot_be_reopened(self):
        change_appointment_status(self.appt, 'cancelled')
        self.slot.refresh_from_db()
        self.assertTrue(self.slot.is_available)
        with self.assertRaises(BookingError):
            change_appointment_status(self.appt, 'confirmed')

    def test_in_progress_cannot_go_back(self):
        for st in ('arrived', 'in_progress'):
            change_appointment_status(self.appt, st)
        for st in ('pending', 'confirmed', 'arrived', 'no_show'):
            with self.assertRaises(BookingError):
                change_appointment_status(self.appt, st)

    def test_unknown_status_rejected(self):
        with self.assertRaises(BookingError) as ctx:
            change_appointment_status(self.appt, 'hacked')
        self.assertEqual(ctx.exception.code, 'invalid_status')

    def test_transition_table_covers_all_statuses(self):
        codes = {code for code, _ in Appointment.STATUS_CHOICES}
        self.assertEqual(set(Appointment.ALLOWED_TRANSITIONS), codes)
        for targets in Appointment.ALLOWED_TRANSITIONS.values():
            self.assertTrue(targets <= codes)

    def test_doctor_ui_rejects_forbidden_transition(self):
        doctor_user = make_user(9, is_doctor=True)
        self.specialist.user = doctor_user
        self.specialist.save()
        change_appointment_status(self.appt, 'completed')
        c = Client()
        c.login(username='patient9', password='testpass123')
        response = c.post(f'/doctor/appointments/{self.appt.pk}/status/',
                          {'status': 'pending'}, follow=True)
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.status, 'completed')
        self.assertContains(response, 'Нельзя изменить статус')


class SlotReleaseOnDeleteTest(BaseBookingData, TestCase):
    """При удалении записи (в т. ч. каскадом) слот возвращается в расписание."""

    def setUp(self):
        self.make_data()

    def test_deleting_patient_frees_slot(self):
        book_slot(self.p1, self.slot.pk)
        self.slot.refresh_from_db()
        self.assertFalse(self.slot.is_available)
        self.p1.delete()  # каскадное удаление записей пациента
        self.slot.refresh_from_db()
        self.assertTrue(self.slot.is_available)
        self.assertEqual(Appointment.objects.count(), 0)

    def test_freed_slot_can_be_booked_again(self):
        book_slot(self.p1, self.slot.pk)
        self.p1.delete()
        appt = book_slot(self.p2, self.slot.pk)
        self.assertEqual(appt.patient, self.p2)


class PenaltyDefaultTest(BaseBookingData, TestCase):
    def setUp(self):
        self.make_data()

    def test_new_penalty_starts_from_zero(self):
        penalty = PatientPenalty.objects.create(patient=self.p1)
        self.assertEqual(penalty.missed_count, 0)
        self.assertFalse(penalty.is_blocked)


class ClientIpTest(TestCase):
    """X-Forwarded-For учитывается только при настроенном числе доверенных прокси."""

    def setUp(self):
        self.factory = RequestFactory()

    def _request(self, forwarded):
        return self.factory.get('/', REMOTE_ADDR='10.0.0.1', HTTP_X_FORWARDED_FOR=forwarded)

    @override_settings(TRUSTED_PROXY_COUNT=0)
    def test_spoofed_header_ignored_without_proxy(self):
        self.assertEqual(get_client_ip(self._request('6.6.6.6')), '10.0.0.1')

    @override_settings(TRUSTED_PROXY_COUNT=1)
    def test_client_ip_from_trusted_proxy(self):
        # Клиент подставил поддельный адрес, прокси дописал настоящий в конец
        self.assertEqual(get_client_ip(self._request('6.6.6.6, 203.0.113.5')), '203.0.113.5')

    @override_settings(TRUSTED_PROXY_COUNT=1)
    def test_missing_header_falls_back_to_remote_addr(self):
        request = self.factory.get('/', REMOTE_ADDR='10.0.0.1')
        self.assertEqual(get_client_ip(request), '10.0.0.1')

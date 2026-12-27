"""
Сервисный слой бизнес-логики записи на приём.

Здесь собраны операции, которые должны выполняться атомарно и одинаково
для веб-интерфейса и REST API:

* book_slot()          — бронирование слота с защитой от овербукинга;
* reschedule_appointment() — перенос записи с сохранением или заменой номера;
* cancel_appointment() — отмена записи с освобождением слота;
* register_no_show()   — учёт неявки и автоматическая блокировка (чёрный список);
* change_appointment_status() — единая точка смены статуса с проверкой
                         допустимых переходов (Appointment.ALLOWED_TRANSITIONS);
* get_active_block()   — проверка, заблокирован ли пациент.
"""
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from .models import (
    Appointment, AuditLog, PatientPenalty, Specialist, SpecialistAbsence, TimeSlot,
    future_slots_q,
)

# Сколько неявок подряд приводит к блокировке и на какой срок
NO_SHOW_LIMIT = 3
BLOCK_DAYS = 30

ACTIVE_STATUSES = ('pending', 'confirmed', 'arrived', 'in_progress')


class BookingError(Exception):
    """Ошибка бизнес-логики бронирования (сообщение показывается пользователю)."""

    def __init__(self, message, code='error'):
        super().__init__(message)
        self.message = message
        self.code = code


def get_active_block(user):
    """Возвращает запись PatientPenalty, если пациент сейчас заблокирован, иначе None.

    Если срок блокировки (blocked_until) истёк, блокировка снимается автоматически.
    """
    penalty = PatientPenalty.objects.filter(patient=user).first()
    if penalty is None or not penalty.is_blocked:
        return None
    if penalty.blocked_until and penalty.blocked_until <= timezone.now():
        penalty.is_blocked = False
        penalty.missed_count = 0
        penalty.save(update_fields=['is_blocked', 'missed_count', 'updated_at'])
        return None
    return penalty


def available_slots(specialist):
    """Доступные окна с учётом выходных, отпусков и больничных врача."""
    absences = SpecialistAbsence.objects.filter(
        specialist=specialist, start_date__lte=OuterRef('date'), end_date__gte=OuterRef('date'))
    # Отменённый талон с историей лечения нельзя заменить новой записью.
    reusable = Q(appointment__isnull=True) | Q(
        appointment__status__in=('cancelled', 'no_show'),
        appointment__medical_record__isnull=True, appointment__review__isnull=True,
        appointment__attachments__isnull=True,
    )
    return TimeSlot.objects.filter(
        future_slots_q(), ~Exists(absences), reusable, specialist=specialist, is_available=True,
        specialist__is_active=True, specialist__service__is_active=True,
    ).order_by('date', 'time')


def _check_patient(user):
    if get_active_block(user):
        raise BookingError(
            'Онлайн-запись для вашей учётной записи временно заблокирована из-за неявок. '
            'Обратитесь в регистратуру.', code='blocked')


def _prepare_slot(user, slot, *, moving=None):
    """Проверки под блокировками врача и слота, общие для записи и переноса."""
    if not slot.is_available:
        raise BookingError('Этот слот уже занят. Выберите другое время.', code='taken')
    if slot.is_past:
        raise BookingError('Время этого приёма уже прошло. Выберите другое время.', code='past')
    if (not slot.specialist.is_active or not slot.specialist.service.is_active
            or SpecialistAbsence.objects.filter(
                specialist_id=slot.specialist_id, start_date__lte=slot.date,
                end_date__gte=slot.date).exists()):
        raise BookingError('Врач недоступен в выбранный день.', code='unavailable')

    conflicts = Appointment.objects.filter(
        patient=user, specialist_id=slot.specialist_id,
        time_slot__date=slot.date, status__in=ACTIVE_STATUSES,
    )
    if moving is not None:
        conflicts = conflicts.exclude(pk=moving.pk)
    if conflicts.exists():
        raise BookingError(
            f'Вы уже записаны к {slot.specialist.get_full_name()} на '
            f'{slot.date:%d.%m.%Y}. Выберите другой день.', code='duplicate')

    # После отмены OneToOne всё ещё занят. Не удаляем медицинские данные каскадом.
    old = Appointment.objects.filter(time_slot=slot).first()
    if old is not None:
        if (old.status not in ('cancelled', 'no_show') or hasattr(old, 'medical_record')
                or hasattr(old, 'review') or old.attachments.exists()):
            raise BookingError('Этот слот уже занят. Выберите другое время.', code='taken')
        AuditLog.objects.create(
            user=user, action='ARCHIVE_CANCELLED',
            details=(f'Слот #{slot.pk} ({slot.date} {slot.time}) повторно забронирован; '
                     f'удалена запись #{old.pk}, талон №{old.queue_number} ({old.status})'),
        )
        old.delete()


def book_slot(user, slot_id, complaint=''):
    """Блокируем врача до слота, как и при переносе. OneToOne страхует от двойной брони."""
    _check_patient(user)
    try:
        with transaction.atomic():
            specialist = (Specialist.objects.select_for_update(of=('self',))
                          .select_related('service').filter(time_slots__pk=slot_id).first())
            if specialist is None:
                raise BookingError('Слот не найден.', code='not_found')
            slot = (TimeSlot.objects.select_for_update()
                    .filter(pk=slot_id, specialist=specialist).first())
            if slot is None:
                raise BookingError('Слот не найден.', code='not_found')
            slot.specialist = specialist
            _prepare_slot(user, slot)
            return Appointment.objects.create(
                patient=user, service=specialist.service, specialist=specialist,
                time_slot=slot, complaint=complaint or '',
            )
    except IntegrityError as exc:
        raise BookingError('Этот слот уже занят. Выберите другое время.', code='taken') from exc


def reschedule_appointment(user, appointment, new_slot_id):
    """Переносит запись того же пациента к тому же врачу без потери исходного слота."""
    _check_patient(user)
    try:
        with transaction.atomic():
            specialist = (Specialist.objects.select_for_update(of=('self',))
                          .select_related('service').filter(pk=appointment.specialist_id).first())
            if specialist is None:
                raise BookingError('Запись уже изменилась. Обновите страницу.', code='changed')
            # Статус и время могли измениться после открытия формы или пока ждали блокировку.
            current = Appointment.objects.select_for_update().filter(
                pk=appointment.pk, patient=user, specialist=specialist,
                time_slot_id=appointment.time_slot_id, status__in=('pending', 'confirmed'),
            ).first()
            if current is None:
                raise BookingError('Запись уже изменилась. Обновите страницу.', code='changed')

            slots = (TimeSlot.objects.select_for_update().filter(
                specialist=specialist, pk__in=[current.time_slot_id, new_slot_id],
            ).order_by('pk').in_bulk())
            old_slot = slots.get(current.time_slot_id)
            new_slot = slots.get(new_slot_id)
            if old_slot is None or old_slot.is_past:
                raise BookingError('Время приёма уже прошло.', code='past')
            if new_slot is None or new_slot.pk == old_slot.pk:
                raise BookingError('Выберите другое время у этого врача.', code='not_found')
            new_slot.specialist = specialist
            _prepare_slot(user, new_slot, moving=current)

            if old_slot.date != new_slot.date:
                current.queue_number = Appointment.next_queue_number(specialist.pk, new_slot.date)
            current.time_slot = new_slot
            current.save(update_fields=['time_slot', 'queue_number', 'updated_at'])
            old_slot.is_available = True
            old_slot.save(update_fields=['is_available'])
            new_slot.is_available = False
            new_slot.save(update_fields=['is_available'])
            return current
    except IntegrityError as exc:
        raise BookingError('Этот слот уже занят. Выберите другое время.', code='taken') from exc


def cancel_appointment(appointment, by_user=None, new_status='cancelled'):
    """Отменяет запись (или отмечает неявку) и освобождает слот. Возвращает True при успехе."""
    with transaction.atomic():
        appt = Appointment.objects.select_for_update().select_related('time_slot').get(pk=appointment.pk)
        if appt.status not in ACTIVE_STATUSES:
            return False
        appt.status = new_status
        appt.save(update_fields=['status', 'updated_at'])
        if new_status == 'cancelled':
            slot = TimeSlot.objects.select_for_update().get(pk=appt.time_slot_id)
            # Освобождаем слот, только если время приёма ещё не наступило
            if not slot.is_past:
                slot.is_available = True
                slot.save(update_fields=['is_available'])
    appointment.refresh_from_db()
    return True


def register_no_show(appointment, by_user=None, ip=None):
    """Отмечает неявку пациента и обновляет счётчик в чёрном списке.

    При достижении NO_SHOW_LIMIT неявок пациент автоматически блокируется
    на BLOCK_DAYS дней (онлайн-запись недоступна).
    """
    with transaction.atomic():
        appt = Appointment.objects.select_for_update().get(pk=appointment.pk)
        if appt.status not in ACTIVE_STATUSES:
            return None
        appt.status = 'no_show'
        appt.save(update_fields=['status', 'updated_at'])

        penalty, created = PatientPenalty.objects.select_for_update().get_or_create(
            patient=appt.patient, defaults={'missed_count': 0})
        # Если предыдущий срок блокировки уже истёк, сбрасываем его до учёта новой неявки
        if penalty.is_blocked and penalty.blocked_until and penalty.blocked_until <= timezone.now():
            penalty.is_blocked = False
            penalty.missed_count = 0
            penalty.blocked_until = None
        penalty.missed_count += 1
        penalty.reason = f'Неявка на приём №{appt.queue_number} ({appt.time_slot.date})'
        if penalty.missed_count >= NO_SHOW_LIMIT and not penalty.is_blocked:
            penalty.is_blocked = True
            penalty.blocked_until = timezone.now() + timedelta(days=BLOCK_DAYS)
        penalty.save()

        AuditLog.objects.create(
            user=by_user, action='NO_SHOW', ip_address=ip,
            details=(f'Неявка: {appt.patient.get_full_name()}, запись №{appt.queue_number}; '
                     f'всего неявок {penalty.missed_count}'
                     + ('; пациент заблокирован' if penalty.is_blocked else '')),
        )
    appointment.refresh_from_db()
    return penalty


def change_appointment_status(appointment, new_status, by_user=None, ip=None):
    """Единая точка смены статуса записи сотрудником или врачом.

    Проверяет, что переход разрешён таблицей Appointment.ALLOWED_TRANSITIONS
    (например, нельзя вернуть завершённую или отменённую запись в работу).
    Отмена и неявка выполняются через cancel_appointment() и register_no_show(),
    чтобы слот освобождался, а счётчик неявок обновлялся атомарно.

    Возвращает объект PatientPenalty для неявки, иначе None.
    Бросает BookingError, если статус неизвестен или переход запрещён.
    """
    labels = dict(Appointment.STATUS_CHOICES)
    if new_status not in labels:
        raise BookingError('Неизвестный статус записи.', code='invalid_status')

    with transaction.atomic():
        appt = Appointment.objects.select_for_update().get(pk=appointment.pk)
        if not appt.can_change_status(new_status):
            raise BookingError(
                f'Нельзя изменить статус «{labels[appt.status]}» на «{labels[new_status]}».',
                code='transition')

        penalty = None
        if new_status == 'cancelled':
            cancel_appointment(appt, by_user=by_user)
        elif new_status == 'no_show':
            penalty = register_no_show(appt, by_user=by_user, ip=ip)
        else:
            appt.status = new_status
            appt.save(update_fields=['status', 'updated_at'])

    appointment.refresh_from_db()
    return penalty


def get_client_ip(request):
    """IP-адрес клиента для журнала аудита.

    Заголовок X-Forwarded-For может подделать любой клиент, поэтому ему доверяем
    только если сайт работает за известным числом обратных прокси
    (settings.TRUSTED_PROXY_COUNT, например 1 для Nginx). Каждый прокси дописывает
    адрес в конец списка, поэтому адрес клиента — N-й элемент с конца.
    Без настроенных прокси используется REMOTE_ADDR (адрес TCP-соединения).
    """
    remote_addr = request.META.get('REMOTE_ADDR')
    proxies = getattr(settings, 'TRUSTED_PROXY_COUNT', 0)
    if proxies > 0:
        forwarded = request.META.get('HTTP_X_FORWARDED_FOR', '')
        chain = [part.strip() for part in forwarded.split(',') if part.strip()]
        if len(chain) >= proxies:
            return chain[-proxies]
    return remote_addr


def log_action(request, action, details):
    """Запись критического действия в журнал аудита (AuditLog)."""
    user = request.user if getattr(request, 'user', None) and request.user.is_authenticated else None
    return AuditLog.objects.create(user=user, action=action, details=details,
                                   ip_address=get_client_ip(request))

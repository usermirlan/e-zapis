import io
import logging
import mimetypes
import os
from datetime import date as dt_date, datetime, time as dt_time, timedelta

from django import forms as django_forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import send_mail
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Avg, Count, Exists, OuterRef, Prefetch, Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from accounts.forms import DoctorRegisterForm
from accounts.models import CustomUser
from .forms import (
    BookingForm, ManualSlotForm, MedicalRecordForm, RescheduleForm,
    ReviewForm, ServiceForm, SlotGenerationForm, SpecialistForm,
)
from .models import (
    Appointment, AuditLog, ClinicSetting, FavoriteSpecialist, MedicalAttachment,
    MedicalRecord, Notification, PatientPenalty, PromoCode, Review, Service,
    Specialist, SpecialistAbsence, TimeSlot, WaitingList, WhatsAppTemplate,
)
from .services import (
    ACTIVE_STATUSES, BookingError, available_slots, book_slot,
    cancel_appointment, change_appointment_status, get_active_block,
    get_client_ip, log_action, reschedule_appointment,
)

logger = logging.getLogger(__name__)

ALLOWED_ATTACHMENT_EXT = ('.pdf', '.jpg', '.jpeg', '.png', '.webp', '.doc', '.docx')
MAX_ATTACHMENT_SIZE = 10 * 1024 * 1024  # 10 МБ
SAFE_INLINE_MIMES = {'application/pdf', 'image/png', 'image/jpeg', 'image/webp', 'image/gif'}

# ─── Вспомогательные функции ──────────────────────────────────────────────────

def is_staff_user(user):
    return user.is_authenticated and user.is_active and (user.is_staff or user.is_superuser)


def _safe_redirect(request, url, default):
    """Редирект на url (из next / Referer), только если он ведёт на наш сайт — защита от open redirect."""
    if url and url_has_allowed_host_and_scheme(url, allowed_hosts={request.get_host()},
                                               require_https=request.is_secure()):
        return redirect(url)
    return redirect(default)


def _parse_positive_int(value):
    try:
        num = int(str(value).strip())
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def _parse_iso_date(value):
    if not value:
        return None
    try:
        return dt_date.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        return None


def _csv_safe(value):
    """Защита от CSV/Excel Formula Injection."""
    text = '' if value is None else str(value)
    if text and text[0] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + text
    return text


def _validate_attachment_file(uploaded_file, file_type='analysis'):
    """Единая проверка загружаемого медфайла (расширение, размер, тип документа)."""
    ext = os.path.splitext(uploaded_file.name or '')[1].lower()
    if ext not in ALLOWED_ATTACHMENT_EXT:
        return None, 'Недопустимый формат файла. Разрешены: PDF, JPG, PNG, WEBP, DOC, DOCX.'
    if uploaded_file.size > MAX_ATTACHMENT_SIZE:
        return None, 'Размер файла не должен превышать 10 МБ.'
    valid_types = dict(MedicalAttachment.FILE_TYPE_CHOICES)
    clean_type = file_type if file_type in valid_types else 'other'
    return clean_type, None


def _delete_attachment_and_file(attachment):
    """Удаляет запись MedicalAttachment и связанный файл из хранилища."""
    try:
        if attachment.file:
            attachment.file.delete(save=False)
    except Exception:
        logger.warning('Failed to remove attachment file from storage (id=%s)', attachment.pk)
    attachment.delete()


def _broadcast_queue_update(appointment):
    """Отправляет обновление статуса записи в WebSocket-группу врача."""
    try:
        from channels.layers import get_channel_layer
        from asgiref.sync import async_to_sync
        channel_layer = get_channel_layer()
        if channel_layer:
            async_to_sync(channel_layer.group_send)(
                f'queue_{appointment.specialist_id}',
                {
                    'type': 'queue_update',
                    'appointment_id': appointment.id,
                    'status': appointment.status,
                    'status_display': appointment.get_status_display(),
                    'queue_number': appointment.queue_number,
                },
            )
    except ImportError:
        pass
    except Exception:
        logger.warning('Failed to broadcast queue_update for appointment=%s', appointment.pk)


# ─── Главная ──────────────────────────────────────────────────────────────────
def home_view(request):
    if is_doctor(request.user):
        return redirect('doctor_dashboard')

    services = Service.objects.filter(is_active=True)
    specialists_count = Specialist.objects.filter(is_active=True).count()
    appointments_count = Appointment.objects.count()

    # Средняя оценка показывается только если есть реальные отзывы
    rating = Review.objects.aggregate(avg=Avg('rating'), n=Count('id'))

    # Кирген бейтаптын эң жакынкы активдүү талону (жергиликтүү убакыт боюнча)
    next_appointment = None
    if request.user.is_authenticated:
        now_local = timezone.localtime()
        next_appointment = Appointment.objects.filter(
            patient=request.user,
            status__in=ACTIVE_STATUSES,
        ).filter(
            Q(time_slot__date__gt=now_local.date()) |
            Q(time_slot__date=now_local.date(), time_slot__time__gte=now_local.time())
        ).select_related('specialist', 'time_slot').order_by(
            'time_slot__date', 'time_slot__time'
        ).first()

    return render(request, 'queue_app/home.html', {
        'services': services,
        'specialists': Specialist.objects.filter(is_active=True).select_related('service').annotate(avg_rating=Avg('reviews__rating'))[:6],
        'specialists_count': specialists_count,
        'appointments_count': appointments_count,
        'services_count': services.count(),
        'avg_rating': rating['avg'],
        'reviews_count': rating['n'],
        'next_appointment': next_appointment,
    })


# ─── Услуги ───────────────────────────────────────────────────────────────────

def services_view(request):
    if is_doctor(request.user):
        return redirect('doctor_dashboard')

    services = Service.objects.filter(is_active=True).prefetch_related('specialists')
    return render(request, 'queue_app/services.html', {'services': services})


# ─── Специалисты ──────────────────────────────────────────────────────────────

def specialists_view(request, service_id=None):
    if is_doctor(request.user):
        return redirect('doctor_dashboard')

    services = Service.objects.filter(is_active=True)
    search_query = request.GET.get('q', '').strip()
    order_by = request.GET.get('order', 'name')

    if service_id:
        service = get_object_or_404(Service, pk=service_id, is_active=True)
        specialists = Specialist.objects.filter(service=service, is_active=True)
    else:
        service = None
        specialists = Specialist.objects.filter(is_active=True).select_related('service')

    # ── Аннотация средним рейтингом для сортировки ──
    specialists = specialists.annotate(avg_rating=Avg('reviews__rating'))

    # ── Поиск по имени / фамилии ──
    if search_query:
        specialists = specialists.filter(
            Q(first_name__icontains=search_query) |
            Q(last_name__icontains=search_query) |
            Q(middle_name__icontains=search_query) |
            Q(service__name__icontains=search_query)
        )

    # ── Сортировка ──
    if order_by == 'rating':
        specialists = specialists.order_by('-avg_rating', 'last_name')
    elif order_by == 'experience':
        specialists = specialists.order_by('-experience_years', 'last_name')
    else:  # по умолчанию (name)
        specialists = specialists.order_by('last_name', 'first_name')

    return render(request, 'queue_app/specialists.html', {
        'specialists': specialists,
        'services': services,
        'selected_service': service,
        'search_query': search_query,
        'order_by': order_by,
    })


def specialist_detail_view(request, specialist_id):
    if is_doctor(request.user):
        return redirect('doctor_dashboard')

    specialist = get_object_or_404(
        Specialist.objects.annotate(avg_rating=Avg('reviews__rating')).prefetch_related('reviews'),
        pk=specialist_id,
        is_active=True
    )

    today = timezone.localdate()

    # ── Отсутствия (отпуск, больничный) специалиста ──
    absences = SpecialistAbsence.objects.filter(
        specialist=specialist,
        end_date__gte=today
    )

    absent_dates = set()
    for absence in absences:
        current = absence.start_date
        while current <= absence.end_date:
            if current >= today:
                absent_dates.add(current)
            current += timedelta(days=1)

    all_slots = TimeSlot.objects.filter(
        specialist=specialist,
        date__gte=today
    ).exclude(
        date__in=absent_dates
    ).annotate(
        can_book=Exists(available_slots(specialist).filter(pk=OuterRef('pk')))
    ).order_by('date', 'time')

    slots_by_date = {}
    for slot in all_slots:
        date_key = slot.date
        if date_key not in slots_by_date:
            slots_by_date[date_key] = {'slots': [], 'free_count': 0}

        slots_by_date[date_key]['slots'].append(slot)
        if slot.can_book:
            slots_by_date[date_key]['free_count'] += 1

    is_favorite = False
    if request.user.is_authenticated and not request.user.is_doctor:
        is_favorite = FavoriteSpecialist.objects.filter(user=request.user, specialist=specialist).exists()

    return render(request, 'queue_app/specialist_detail.html', {
        'specialist': specialist,
        'slots_by_date': slots_by_date,
        'today': today,
        'absent_dates': sorted(absent_dates),
        'is_favorite': is_favorite,
    })


# ─── Запись на приём ──────────────────────────────────────────────────────────

@login_required
def booking_view(request, slot_id):
    if is_doctor(request.user):
        return redirect('doctor_dashboard')

    slot = get_object_or_404(
        TimeSlot.objects.select_related('specialist', 'specialist__service'),
        pk=slot_id,
        is_available=True,
    )
    specialist = slot.specialist
    now_local = timezone.localtime()

    if not specialist.is_active or not specialist.service.is_active:
        messages.error(request, 'Врач или услуга временно недоступны.')
        return redirect('specialists')
    if SpecialistAbsence.objects.filter(
        specialist=specialist, start_date__lte=slot.date, end_date__gte=slot.date
    ).exists():
        messages.error(request, 'Врач недоступен в выбранный день.')
        return redirect('specialist_detail', specialist_id=specialist.pk)
    if slot.date < now_local.date() or (slot.date == now_local.date() and slot.time <= now_local.time()):
        messages.error(request, 'Время этого слота уже прошло, выберите другое время.')
        return redirect('specialist_detail', specialist_id=specialist.pk)
    if get_active_block(request.user):
        messages.error(
            request,
            'Онлайн-запись для вашей учётной записи временно заблокирована из-за неявок. '
            'Обратитесь в регистратуру.'
        )
        return redirect('specialist_detail', specialist_id=specialist.pk)

    # ── Защита от двойной записи к одному врачу в один день ──
    already_booked = Appointment.objects.filter(
        patient=request.user,
        specialist=specialist,
        time_slot__date=slot.date,
        status__in=ACTIVE_STATUSES,
    ).exists()

    if already_booked:
        messages.warning(
            request,
            f'Вы уже записаны к {specialist.get_full_name()} на {slot.date.strftime("%d.%m.%Y")}. '
            f'Чтобы изменить запись, сначала отмените предыдущую.'
        )
        return redirect('specialist_detail', specialist_id=specialist.pk)

    if request.method == 'POST':
        form = BookingForm(request.POST)
        if form.is_valid():
            # Атомарное бронирование (transaction.atomic + select_for_update)
            try:
                appointment = book_slot(request.user, slot.pk, form.cleaned_data['complaint'])
            except BookingError as exc:
                messages.error(request, exc.message)
                return redirect('specialist_detail', specialist_id=specialist.pk)

            # ── Уведомление врачу ──
            if specialist.user:
                Notification.objects.create(
                    user=specialist.user,
                    appointment=appointment,
                    notification_type='new_appointment',
                    message=f'Новая запись: {request.user.get_full_name()} на {slot.date.strftime("%d.%m.%Y")} в {slot.time.strftime("%H:%M")}',
                )

            # ── Email-уведомление ──
            _send_appointment_email(appointment, action='created')

            messages.success(
                request,
                f'Вы успешно встали в очередь! Номер талона: #{appointment.queue_number}. '
                f'Ожидайте подтверждения.'
            )
            return redirect('appointment_success', appointment_id=appointment.pk)
    else:
        form = BookingForm()

    return render(request, 'queue_app/booking.html', {
        'slot': slot,
        'specialist': specialist,
        'form': form,
    })


@login_required
@never_cache
def appointment_success_view(request, appointment_id):
    appointment = get_object_or_404(Appointment, pk=appointment_id, patient=request.user)
    return render(request, 'queue_app/appointment_success.html', {
        'appointment': appointment,
        'is_active': appointment.status in ACTIVE_STATUSES,
    })


@require_GET
@never_cache
def api_appointment_status(request, appointment_id):
    """Минимальные данные для открытого талона, только для его владельца."""
    if not request.user.is_authenticated:
        return JsonResponse({'detail': 'Необходим вход.'}, status=401)
    appointment = Appointment.objects.only('status', 'time_slot_id').filter(
        pk=appointment_id, patient=request.user,
    ).first()
    if appointment is None:
        return JsonResponse({'detail': 'Запись не найдена.'}, status=404)
    return JsonResponse({
        'status': appointment.status,
        'status_display': appointment.get_status_display(),
        'active': appointment.status in ACTIVE_STATUSES,
        'time_slot_id': appointment.time_slot_id,
    })


# ─── Личный кабинет ───────────────────────────────────────────────────────────

@login_required
def my_appointments_view(request):
    if is_doctor(request.user):
        return redirect('doctor_dashboard')

    appointments_qs = Appointment.objects.filter(
        patient=request.user
    ).select_related('specialist', 'service', 'time_slot').order_by('-created_at')

    paginator = Paginator(appointments_qs, 10)
    page = request.GET.get('page', 1)
    appointments = paginator.get_page(page)

    return render(request, 'queue_app/my_appointments.html', {
        'appointments': appointments,
    })


@login_required
def patient_notifications_view(request):
    """Страница уведомлений для пациента."""
    notifications = Notification.objects.filter(
        user=request.user
    ).select_related('appointment').order_by('-created_at')[:50]

    return render(request, 'queue_app/notifications.html', {
        'notifications': notifications,
    })


@login_required
@require_POST
def patient_mark_all_read_view(request):
    """Отметить все уведомления пациента как прочитанные."""
    Notification.objects.filter(user=request.user, is_read=False).update(is_read=True)
    return redirect('patient_notifications')


@login_required
@require_POST
def cancel_appointment_view(request, appointment_id):
    appointment = get_object_or_404(
        Appointment.objects.select_related('specialist', 'specialist__user', 'time_slot'),
        pk=appointment_id,
        patient=request.user,
    )

    if appointment.status in ('pending', 'confirmed'):
        # Отмена и освобождение слота в одной транзакции
        cancel_appointment(appointment, by_user=request.user)

        if appointment.specialist.user:
            Notification.objects.create(
                user=appointment.specialist.user,
                appointment=appointment,
                notification_type='cancelled',
                message=(
                    f'Отмена записи #{appointment.queue_number}: {request.user.get_full_name()} '
                    f'({appointment.time_slot.date.strftime("%d.%m.%Y")} в {appointment.time_slot.time.strftime("%H:%M")})'
                ),
            )
        _broadcast_queue_update(appointment)

        # ── Email-уведомление об отмене ──
        _send_appointment_email(appointment, action='cancelled')

        messages.success(request, 'Запись успешно отменена.')
    else:
        messages.error(request, 'Невозможно отменить эту запись.')

    return redirect('my_appointments')


@login_required
def reschedule_appointment_view(request, appointment_id):
    """Перенос активной записи пациента на другое свободное время того же врача."""
    appointment = get_object_or_404(
        Appointment.objects.select_related('specialist', 'service', 'time_slot'),
        pk=appointment_id,
        patient=request.user
    )

    if appointment.status not in ('pending', 'confirmed'):
        messages.error(request, 'Перенести можно только активную запись.')
        return redirect('my_appointments')

    old_slot = appointment.time_slot
    specialist = appointment.specialist
    if old_slot.is_past:
        messages.error(request, 'Время этого приёма уже прошло, перенос невозможен.')
        return redirect('my_appointments')

    if request.method == 'POST':
        form = RescheduleForm(request.POST)
        if not form.is_valid():
            messages.error(request, 'Пожалуйста, выберите новое время.')
            return redirect('reschedule_appointment', appointment_id=appointment.id)
        original_id = form.cleaned_data['current_slot_id']
        if original_id is not None and original_id != old_slot.pk:
            messages.error(request, 'Запись уже изменилась. Проверьте актуальное время.')
            return redirect('my_appointments')

        old_number = appointment.queue_number
        try:
            appointment = reschedule_appointment(
                request.user, appointment, form.cleaned_data['new_slot_id'])
        except BookingError as exc:
            messages.error(request, exc.message)
            if exc.code in ('blocked', 'past', 'changed'):
                return redirect('my_appointments')
            return redirect('reschedule_appointment', appointment_id=appointment.id)

        new_slot = appointment.time_slot
        old_dt_str = f'{old_slot.date:%d.%m.%Y} в {old_slot.time:%H:%M}'
        # Врачка билдирүү жөнөтөбүз
        if specialist.user:
            Notification.objects.create(
                user=specialist.user,
                appointment=appointment,
                notification_type='status_update',
                message=(
                    f'Перенос записи #{appointment.queue_number}: {request.user.get_full_name()} '
                    f'перенёс приём с {old_dt_str} на {new_slot.date.strftime("%d.%m.%Y")} в {new_slot.time.strftime("%H:%M")}'
                ),
            )

        log_action(
            request,
            'RESCHEDULE_APPOINTMENT',
            f'Талон №{old_number}: {old_dt_str} → №{appointment.queue_number}: {new_slot.date} {new_slot.time}'
        )
        _send_appointment_email(appointment, action='rescheduled')

        messages.success(
            request,
            f'Запись #{appointment.queue_number} успешно перенесена на '
            f'{new_slot.date.strftime("%d.%m.%Y")} в {new_slot.time.strftime("%H:%M")}!'
        )
        return redirect('my_appointments')

    if get_active_block(request.user):
        messages.error(request, 'Онлайн-запись для вашей учётной записи временно ограничена.')
        return redirect('my_appointments')

    booked_days = Appointment.objects.filter(
        patient=request.user, specialist=specialist, status__in=ACTIVE_STATUSES,
    ).exclude(pk=appointment.pk).values('time_slot__date')
    slots_by_date = {}
    for slot in available_slots(specialist).exclude(pk=old_slot.pk).exclude(date__in=booked_days):
        slots_by_date.setdefault(slot.date, []).append(slot)

    return render(request, 'queue_app/reschedule_appointment.html', {
        'appointment': appointment,
        'specialist': specialist,
        'slots_by_date': slots_by_date,
        'today': timezone.localdate(),
    })


@login_required
def add_review_view(request, appointment_id):
    appointment = get_object_or_404(Appointment, id=appointment_id, patient=request.user)

    # Можно оставлять отзыв только для завершенных приемов
    if appointment.status != 'completed':
        messages.error(request, 'Вы можете оставить отзыв только после завершения приема.')
        return redirect('my_appointments')

    # Проверка, не оставлен ли отзыв ранее
    if hasattr(appointment, 'review'):
        messages.warning(request, 'Вы уже оставили отзыв для этого приема.')
        return redirect('my_appointments')

    if request.method == 'POST':
        form = ReviewForm(request.POST)
        if form.is_valid():
            review = form.save(commit=False)
            review.patient = request.user
            review.specialist = appointment.specialist
            review.appointment = appointment
            review.save()
            messages.success(request, 'Спасибо за ваш отзыв!')
            return redirect('my_appointments')
    else:
        form = ReviewForm()

    return render(request, 'queue_app/add_review.html', {
        'form': form,
        'appointment': appointment
    })


@login_required
def certificate_view(request, appointment_id):
    """Страница для просмотра и печати медицинской справки (протокола)."""
    appointment = get_object_or_404(Appointment, id=appointment_id, patient=request.user)

    if not hasattr(appointment, 'medical_record'):
        messages.error(request, 'Для этого приема еще нет медицинской справки.')
        return redirect('my_appointments')

    return render(request, 'queue_app/certificate.html', {
        'appointment': appointment,
        'record': appointment.medical_record
    })


@login_required
def ticket_pdf_view(request, appointment_id):
    """Скачивание официального PDF-талона с QR-кодом, штрих-кодом и печатью."""
    from django.urls import reverse

    appointment = get_object_or_404(
        Appointment.objects.select_related('patient', 'specialist', 'service', 'time_slot'),
        pk=appointment_id,
        patient=request.user
    )
    try:
        from .pdf_utils import generate_ticket_pdf
        verify_url = request.build_absolute_uri(reverse('appointment_success', args=[appointment.id]))
        pdf_bytes = generate_ticket_pdf(appointment, verify_url)
    except Exception as exc:
        messages.error(request, f'Ошибка формирования PDF: {exc}')
        return redirect('appointment_success', appointment_id=appointment.id)

    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="talon_{appointment.queue_number}.pdf"'
    return response


@login_required
def certificate_pdf_view(request, appointment_id):
    """Скачивание официальной медицинской справки в формате PDF."""
    from .pdf_utils import generate_certificate_pdf
    from django.urls import reverse

    appointment = get_object_or_404(
        Appointment.objects.select_related('patient', 'specialist', 'service', 'time_slot', 'medical_record'),
        pk=appointment_id,
        patient=request.user
    )
    if not hasattr(appointment, 'medical_record'):
        messages.error(request, 'Для этого приема еще нет медицинской справки.')
        return redirect('my_appointments')

    try:
        verify_url = request.build_absolute_uri(reverse('certificate', args=[appointment.id]))
        pdf_bytes = generate_certificate_pdf(appointment, appointment.medical_record, verify_url)
    except Exception as exc:
        logger.exception('Certificate PDF generation failed for appointment=%s', appointment.id)
        messages.error(request, f'Ошибка формирования PDF: {exc}')
        return redirect('certificate', appointment_id=appointment.id)

    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="spravka_{appointment.queue_number}.pdf"'
    return response


@login_required
def patient_attachments_view(request):
    """Личный архив анализов, УЗИ и снимков пациента (просмотр и загрузка)."""
    if is_doctor(request.user):
        return redirect('doctor_dashboard')

    if request.method == 'POST':
        title = request.POST.get('title', '').strip()
        file_type = request.POST.get('file_type', 'analysis')
        comment = request.POST.get('comment', '').strip()
        appt_id = _parse_positive_int(request.POST.get('appointment_id'))
        uploaded_file = request.FILES.get('file')

        if not title or not uploaded_file:
            messages.error(request, 'Укажите название документа и выберите файл.')
            return redirect('patient_attachments')

        clean_type, err = _validate_attachment_file(uploaded_file, file_type)
        if err:
            messages.error(request, err)
            return redirect('patient_attachments')

        linked_appt = None
        if appt_id:
            linked_appt = Appointment.objects.filter(pk=appt_id, patient=request.user).first()

        MedicalAttachment.objects.create(
            patient=request.user,
            appointment=linked_appt,
            title=title[:150],
            file_type=clean_type,
            file=uploaded_file,
            comment=comment,
        )
        messages.success(request, f'Файл «{title}» успешно добавлен в вашу медкарту!')
        return redirect('patient_attachments')

    attachments = MedicalAttachment.objects.filter(
        patient=request.user
    ).select_related('appointment', 'appointment__specialist').order_by('-created_at')

    my_appointments = Appointment.objects.filter(
        patient=request.user
    ).select_related('specialist', 'time_slot').order_by('-time_slot__date')[:20]

    return render(request, 'queue_app/patient_attachments.html', {
        'attachments': attachments,
        'my_appointments': my_appointments,
    })


@login_required
@require_POST
def patient_delete_attachment_view(request, attachment_id):
    """Удаление пациентом своего загруженного файла."""
    attachment = get_object_or_404(MedicalAttachment, pk=attachment_id, patient=request.user)
    _delete_attachment_and_file(attachment)
    messages.success(request, 'Файл удалён.')
    return redirect('patient_attachments')


@login_required
def download_attachment_view(request, attachment_id):
    """Защищённое открытие/скачивание мед. файла (владельцем, лечащим врачом или админом)."""
    attachment = get_object_or_404(MedicalAttachment, pk=attachment_id)
    user = request.user

    has_access = (
        attachment.patient_id == user.id
        or is_staff_user(user)
        or (
            is_doctor(user)
            and Appointment.objects.filter(specialist=user.specialist_profile, patient=attachment.patient).exists()
        )
    )
    if not has_access:
        raise PermissionDenied

    return _build_attachment_response(
        attachment,
        as_attachment=(request.GET.get('download') == '1'),
    )


# ─── Панель сотрудника ────────────────────────────────────────────────────────

@login_required
@user_passes_test(is_staff_user, login_url='home')
def staff_panel_view(request):
    """Перенаправление со старой панели на современную админку."""
    return redirect('admin_dashboard')


@login_required
@user_passes_test(is_staff_user, login_url='home')
def staff_add_doctor_view(request):
    """Добавление нового врача через форму в новой админке."""
    if request.method == 'POST':
        form = DoctorRegisterForm(request.POST, request.FILES)
        if form.is_valid():
            user = form.save()
            messages.success(request, f'Врач {user.get_full_name()} успешно добавлен в систему! Расписание на 14 дней создано автоматически.')
            return redirect('admin_specialists')
        else:
            messages.error(request, 'Ошибка при добавлении врача. Пожалуйста, проверьте поля формы.')
    else:
        form = DoctorRegisterForm()

    return render(request, 'admin_panel/specialist_add.html', {'form': form})


@login_required
@user_passes_test(is_staff_user, login_url='home')
@require_POST
def update_appointment_status_view(request, appointment_id):
    """AJAX/POST: смена статуса записи сотрудником."""
    appointment = get_object_or_404(Appointment, pk=appointment_id)
    new_status = request.POST.get('status')
    old_status = appointment.status

    try:
        change_appointment_status(appointment, new_status, by_user=request.user,
                                  ip=get_client_ip(request))
    except BookingError as exc:
        messages.error(request, exc.message)
        return _safe_redirect(request, request.POST.get('next'), 'admin_dashboard')

    if new_status == 'cancelled':
        _send_appointment_email(appointment, action='cancelled')

    Notification.objects.create(
        user=appointment.patient,
        appointment=appointment,
        notification_type='status_update',
        message=f'Статус вашей записи #{appointment.queue_number} изменён на «{appointment.get_status_display()}».',
    )
    _broadcast_queue_update(appointment)

    log_action(request, 'CHANGE_STATUS',
               f'Запись №{appointment.queue_number}: {old_status} → {new_status}')
    status_labels = dict(Appointment.STATUS_CHOICES)
    messages.success(
        request,
        f'Статус записи #{appointment.queue_number} изменён на «{status_labels.get(new_status, new_status)}».'
    )
    return _safe_redirect(request, request.POST.get('next'), 'admin_dashboard')


# ─── Email-уведомления ────────────────────────────────────────────────────────

def _send_appointment_email(appointment, action='created'):
    """Отправляет email пациенту при создании, переносе или отмене записи."""
    patient = appointment.patient
    if not patient.email:
        return

    specialist_name = appointment.specialist.get_full_name()
    slot_date = appointment.time_slot.date.strftime('%d.%m.%Y')
    slot_time = appointment.time_slot.time.strftime('%H:%M')

    if action in ('created', 'rescheduled'):
        event = 'перенесена' if action == 'rescheduled' else 'создана'
        subject = f'МедЗапись — Запись №{appointment.queue_number} {event}'
        body = (
            f'Здравствуйте, {patient.get_full_name()}!\n\n'
            f'Ваша запись {event}. Статус: {appointment.get_status_display()}.\n'
            f'  Врач:     {specialist_name}\n'
            f'  Услуга:   {appointment.service.name}\n'
            f'  Дата:     {slot_date}\n'
            f'  Время:    {slot_time}\n'
            f'  Кабинет:  {appointment.specialist.cabinet or "уточняйте на месте"}\n'
            f'  Талон №:  {appointment.queue_number}\n\n'
            f'Пожалуйста, приходите за 10 минут до приёма.\n\n'
            f'С уважением, МедЗапись'
        )
    elif action == 'cancelled':
        subject = f'МедЗапись — Запись №{appointment.queue_number} отменена'
        body = (
            f'Здравствуйте, {patient.get_full_name()}!\n\n'
            f'Ваша запись была отменена:\n'
            f'  Врач:   {specialist_name}\n'
            f'  Дата:   {slot_date}\n'
            f'  Время:  {slot_time}\n\n'
            f'Вы можете записаться снова на нашем сайте.\n\n'
            f'С уважением, МедЗапись'
        )
    else:
        return

    try:
        send_mail(
            subject=subject,
            message=body,
            from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@medzapis.kg'),
            recipient_list=[patient.email],
            fail_silently=False,
        )
    except Exception:
        logger.exception('Failed to send appointment email (action=%s, appt=%s)', action, appointment.pk)


# ─── API-эндпоинты (JSON) ─────────────────────────────────────────────────────

def api_services(request):
    services = Service.objects.filter(is_active=True).values(
        'id', 'name', 'description', 'icon', 'duration_minutes'
    )
    return JsonResponse({'services': list(services)})


def api_specialists(request):
    service_id_raw = request.GET.get('service_id')
    search_query = request.GET.get('q', '').strip()

    qs = Specialist.objects.filter(is_active=True).select_related('service')

    if service_id_raw:
        service_id = _parse_positive_int(service_id_raw)
        if service_id is None:
            return JsonResponse({'error': 'Некорректный service_id.'}, status=400)
        qs = qs.filter(service_id=service_id)

    if search_query:
        qs = qs.filter(
            Q(first_name__icontains=search_query) |
            Q(last_name__icontains=search_query) |
            Q(middle_name__icontains=search_query) |
            Q(service__name__icontains=search_query)
        )

    data = []
    for s in qs:
        data.append({
            'id': s.id,
            'full_name': s.get_full_name(),
            'service': s.service.name,
            'experience_years': s.experience_years,
            'cabinet': s.cabinet,
            'bio': s.bio,
            'photo_url': s.photo.url if s.photo else None,
        })

    return JsonResponse({'specialists': data})


def api_time_slots(request, specialist_id):
    specialist = get_object_or_404(Specialist, pk=specialist_id, is_active=True)

    slots = available_slots(specialist)

    data = [
        {
            'id': slot.id,
            'date': str(slot.date),
            'time': str(slot.time)[:5],
        }
        for slot in slots
    ]

    return JsonResponse({'slots': data, 'specialist_id': specialist_id})


@login_required
@require_POST
def api_toggle_favorite(request):
    if is_doctor(request.user):
        return JsonResponse({'error': 'Врачи не могут добавлять в избранное'}, status=403)

    specialist_id = _parse_positive_int(request.POST.get('specialist_id'))
    if specialist_id is None:
        return JsonResponse({'error': 'Некорректный specialist_id'}, status=400)
    specialist = get_object_or_404(Specialist, id=specialist_id)

    fav, created = FavoriteSpecialist.objects.get_or_create(user=request.user, specialist=specialist)
    if not created:
        fav.delete()
        is_favorite = False
    else:
        is_favorite = True

    return JsonResponse({'is_favorite': is_favorite})


# ─── Утилита: проверка "является ли врачом" ───────────────────────────────────

def is_doctor(user):
    return user.is_authenticated and user.is_active and user.is_doctor and hasattr(user, 'specialist_profile')


def doctor_required(view_func):
    """Декоратор: доступ только для врачей."""
    from functools import wraps
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        if not is_doctor(request.user):
            raise PermissionDenied
        return view_func(request, *args, **kwargs)
    return wrapper


# ─── Кабинет врача: Главная панель ────────────────────────────────────────────

@doctor_required
def doctor_dashboard_view(request):
    specialist = request.user.specialist_profile
    today = timezone.localdate()
    week_ago = today - timezone.timedelta(days=7)
    month_ago = today - timezone.timedelta(days=30)

    all_appointments = Appointment.objects.filter(specialist=specialist)

    # Статистика
    today_count = all_appointments.filter(time_slot__date=today).count()
    week_count = all_appointments.filter(time_slot__date__gte=week_ago).count()
    month_count = all_appointments.filter(time_slot__date__gte=month_ago).count()
    total_count = all_appointments.count()

    # Записи на сегодня
    today_appointments = all_appointments.filter(
        time_slot__date=today
    ).select_related('patient', 'service', 'time_slot').order_by('time_slot__time')

    # Статистика по статусам (для графика)
    status_stats = list(all_appointments.values('status').annotate(count=Count('status')))

    # Подготовка данных для Chart.js
    status_data = {item['status']: item['count'] for item in status_stats}

    # Динамика посещений (последние 7 дней — одним SQL-запросом)
    start_7d = today - timedelta(days=6)
    daily_rows = (
        all_appointments.filter(time_slot__date__gte=start_7d, time_slot__date__lte=today)
        .values('time_slot__date')
        .annotate(c=Count('id'))
    )
    daily_map = {row['time_slot__date']: row['c'] for row in daily_rows}
    days_list = []
    counts_list = []
    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        days_list.append(d.strftime('%d.%m'))
        counts_list.append(daily_map.get(d, 0))

    # Непрочитанные уведомления
    unread_count = Notification.objects.filter(user=request.user, is_read=False).count()

    return render(request, 'doctor/doctor_dashboard.html', {
        'specialist': specialist,
        'today_count': today_count,
        'week_count': week_count,
        'month_count': month_count,
        'total_count': total_count,
        'today_appointments': today_appointments,
        'unread_count': unread_count,
        'status_data': status_data,
        'days_list': days_list,
        'counts_list': counts_list,
    })


# ─── Кабинет врача: Все записи ───────────────────────────────────────────────

@doctor_required
def doctor_appointments_view(request):
    specialist = request.user.specialist_profile
    today = timezone.localdate()
    filter_type = request.GET.get('filter', 'all')

    appointments = Appointment.objects.filter(
        specialist=specialist
    ).select_related('patient', 'service', 'time_slot')

    if filter_type == 'today':
        appointments = appointments.filter(time_slot__date=today)
    elif filter_type == 'week':
        week_ago = today - timezone.timedelta(days=7)
        appointments = appointments.filter(time_slot__date__gte=week_ago)
    elif filter_type == 'month':
        month_ago = today - timezone.timedelta(days=30)
        appointments = appointments.filter(time_slot__date__gte=month_ago)
    elif filter_type == 'upcoming':
        appointments = appointments.filter(
            time_slot__date__gte=today,
            status__in=['pending', 'confirmed']
        )

    appointments = appointments.order_by('-time_slot__date', '-time_slot__time')

    return render(request, 'doctor/doctor_appointments.html', {
        'appointments': appointments,
        'filter_type': filter_type,
    })


# ─── Кабинет врача: Обновить статус записи ───────────────────────────────────

@doctor_required
@require_POST
def doctor_update_status_view(request, appointment_id):
    specialist = request.user.specialist_profile
    appointment = get_object_or_404(Appointment, pk=appointment_id, specialist=specialist)
    new_status = request.POST.get('status')

    if new_status in dict(Appointment.STATUS_CHOICES):
        old_status = appointment.get_status_display()
        # Проверка допустимости перехода, отмена с освобождением слота
        # и учёт неявок (автоблокировка после 3 неявок) — в сервисном слое
        try:
            penalty = change_appointment_status(appointment, new_status, by_user=request.user,
                                                ip=get_client_ip(request))
        except BookingError as exc:
            messages.error(request, exc.message)
            return _safe_redirect(request, request.META.get('HTTP_REFERER'), 'doctor_appointments')
        if penalty and penalty.is_blocked:
            messages.warning(
                request,
                f'Пациент {appointment.patient.get_full_name()} автоматически '
                f'заблокирован ({penalty.missed_count} неявки).'
            )
        log_action(request, 'CHANGE_STATUS',
                   f'Запись №{appointment.queue_number}: {old_status} → {appointment.get_status_display()}')

        messages.success(
            request,
            f'Статус записи #{appointment.queue_number} изменён: {old_status} → {appointment.get_status_display()}'
        )

        # ── Уведомление пациенту ──
        status_msg = f'Статус вашего приема у врача {specialist.get_full_name()} изменен на "{appointment.get_status_display()}".'
        Notification.objects.create(
            user=appointment.patient,
            appointment=appointment,
            notification_type='status_update',
            message=status_msg
        )

        # ── Real-Time WebSocket broadcast ──
        _broadcast_queue_update(appointment)
    else:
        messages.error(request, 'Неверный статус.')

    return redirect('doctor_appointments')


@doctor_required
def doctor_add_medical_record_view(request, appointment_id):
    """Страница добавления мед. записи (диагноз, рекомендации) + просмотр/прикрепление анализов."""
    specialist = request.user.specialist_profile
    appointment = get_object_or_404(Appointment, pk=appointment_id, specialist=specialist)

    if appointment.status in ('cancelled', 'no_show'):
        messages.error(request, "Нельзя добавить мед. запись к отменённому приёму или неявке.")
        return redirect('doctor_appointments')

    if hasattr(appointment, 'medical_record'):
        messages.info(request, "У этой записи уже есть медицинский протокол.")
        return redirect('doctor_appointments')

    patient_attachments = MedicalAttachment.objects.filter(
        patient=appointment.patient
    ).order_by('-created_at')

    if request.method == 'POST':
        form = MedicalRecordForm(request.POST)
        if form.is_valid():
            record = form.save(commit=False)
            record.appointment = appointment
            record.save()

            # Эгер врач кошумча анализ же корутунду файл тиркесе, валидациялап сактайбыз
            extra_file = request.FILES.get('attachment_file')
            if extra_file:
                clean_type, err = _validate_attachment_file(
                    extra_file, request.POST.get('attachment_type', 'analysis')
                )
                if err:
                    messages.warning(request, f'Медзапись сохранена, но файл не загружен: {err}')
                else:
                    extra_title = (
                        request.POST.get('attachment_title', '').strip()
                        or f'Заключение от {appointment.time_slot.date.strftime("%d.%m.%Y")}'
                    )
                    MedicalAttachment.objects.create(
                        patient=appointment.patient,
                        appointment=appointment,
                        title=extra_title[:150],
                        file_type=clean_type,
                        file=extra_file,
                        comment=f'Загружено врачом: {specialist.get_full_name()}',
                    )

            if appointment.can_change_status('completed'):
                change_appointment_status(appointment, 'completed', by_user=request.user,
                                          ip=get_client_ip(request))

            messages.success(request, f"Медицинская запись для {appointment.patient.get_full_name()} успешно сохранена.")
            return redirect('doctor_appointments')
    else:
        form = MedicalRecordForm()

    return render(request, 'doctor/add_medical_record.html', {
        'form': form,
        'appointment': appointment,
        'patient_attachments': patient_attachments,
    })


# ─── Кабинет врача: Список пациентов ─────────────────────────────────────────
@doctor_required
def doctor_patients_view(request):
    specialist = request.user.specialist_profile
    search_query = request.GET.get('q', '').strip()

    all_appts = (
        Appointment.objects.filter(specialist=specialist)
        .select_related('patient', 'service', 'time_slot', 'medical_record')
        .order_by('-time_slot__date', '-time_slot__time')
    )
    if search_query:
        all_appts = all_appts.filter(
            Q(patient__first_name__icontains=search_query) |
            Q(patient__last_name__icontains=search_query) |
            Q(patient__phone__icontains=search_query) |
            Q(patient__email__icontains=search_query)
        )

    appts_by_patient = {}
    for appt in all_appts:
        appts_by_patient.setdefault(appt.patient_id, []).append(appt)

    patient_data = []
    repeat_count = 0
    total_visits = 0

    for appts in appts_by_patient.values():
        patient = appts[0].patient
        v_count = len(appts)
        if v_count > 1:
            repeat_count += 1
        total_visits += v_count

        # WhatsApp шилтемеси үчүн номерди форматтоо
        raw_phone = patient.phone or ''
        digits = ''.join(ch for ch in raw_phone if ch.isdigit())
        if digits.startswith('0') and len(digits) == 10:
            digits = '996' + digits[1:]

        patient_data.append({
            'patient': patient,
            'visit_count': v_count,
            'last_visit': appts[0],
            'history': appts,
            'wa_phone': digits,
        })

    # Эң акыркы келген бейтаптарды жогору жагына чыгарабыз
    patient_data.sort(key=lambda x: x['last_visit'].time_slot.date, reverse=True)

    return render(request, 'doctor/doctor_patients.html', {
        'patient_data': patient_data,
        'search_query': search_query,
        'total_patients': len(patient_data),
        'repeat_patients': repeat_count,
        'total_visits': total_visits,
    })


# ─── Кабинет врача: Уведомления ──────────────────────────────────────────────

@doctor_required
def doctor_notifications_view(request):
    specialist = request.user.specialist_profile
    today = timezone.localdate()
    yesterday = today - timedelta(days=1)

    base_qs = Notification.objects.filter(user=request.user)
    notifications = list(
        base_qs.select_related(
            'appointment', 'appointment__patient', 'appointment__time_slot', 'appointment__service'
        ).order_by('-created_at')[:60]
    )

    total_count = len(notifications)
    unread_count = sum(1 for n in notifications if not n.is_read)
    new_appt_count = sum(1 for n in notifications if n.notification_type == 'new_appointment')
    status_count = sum(1 for n in notifications if n.notification_type == 'status_update')
    cancelled_count = sum(1 for n in notifications if n.notification_type == 'cancelled')

    # Группировка по дате: Сегодня / Вчера / Ранее
    grouped_notifications = []
    buckets = {'today': [], 'yesterday': [], 'earlier': []}
    for n in notifications:
        local_date = timezone.localtime(n.created_at).date()
        if local_date == today:
            buckets['today'].append(n)
        elif local_date == yesterday:
            buckets['yesterday'].append(n)
        else:
            buckets['earlier'].append(n)

    if buckets['today']:
        grouped_notifications.append(('Сегодня', buckets['today']))
    if buckets['yesterday']:
        grouped_notifications.append(('Вчера', buckets['yesterday']))
    if buckets['earlier']:
        grouped_notifications.append(('Ранее', buckets['earlier']))

    return render(request, 'doctor/doctor_notifications.html', {
        'specialist': specialist,
        'notifications': notifications,
        'grouped_notifications': grouped_notifications,
        'total_count': total_count,
        'unread_count': unread_count,
        'new_appt_count': new_appt_count,
        'status_count': status_count,
        'cancelled_count': cancelled_count,
    })


@doctor_required
@require_POST
def doctor_mark_read_view(request, notification_id):
    notification = get_object_or_404(Notification, pk=notification_id, user=request.user)
    notification.is_read = True
    notification.save()
    return redirect('doctor_notifications')


@doctor_required
@require_POST
def doctor_mark_all_read_view(request):
    Notification.objects.filter(user=request.user, is_read=False).update(is_read=True)
    messages.success(request, 'Все уведомления отмечены как прочитанные.')
    return redirect('doctor_notifications')


# ─── Кабинет врача: Профиль ──────────────────────────────────────────────────

@doctor_required
def doctor_profile_view(request):
    specialist = request.user.specialist_profile
    user = request.user

    if request.method == 'POST':
        new_email = (request.POST.get('email') or user.email).strip().lower()
        try:
            validate_email(new_email)
        except ValidationError:
            messages.error(request, 'Укажите корректный email.')
            return redirect('doctor_profile')

        if CustomUser.objects.filter(email__iexact=new_email).exclude(pk=user.pk).exists():
            messages.error(request, 'Этот email уже используется другим пользователем.')
            return redirect('doctor_profile')

        work_start_val = specialist.work_start
        work_end_val = specialist.work_end
        work_start_raw = (request.POST.get('work_start') or '').strip()
        work_end_raw = (request.POST.get('work_end') or '').strip()
        try:
            if work_start_raw:
                work_start_val = dt_time.fromisoformat(work_start_raw)
            if work_end_raw:
                work_end_val = dt_time.fromisoformat(work_end_raw)
        except ValueError:
            messages.error(request, 'Неверный формат рабочего времени.')
            return redirect('doctor_profile')

        if work_start_val >= work_end_val:
            messages.error(request, 'Конец рабочего дня должен быть позже начала.')
            return redirect('doctor_profile')

        exp_raw = (request.POST.get('experience_years') or '').strip()
        try:
            experience_years = int(exp_raw) if exp_raw else 0
            if experience_years < 0 or experience_years > 80:
                raise ValueError
        except ValueError:
            messages.error(request, 'Укажите корректный стаж (от 0 до 80 лет).')
            return redirect('doctor_profile')

        photo_file = request.FILES.get('photo')
        if photo_file:
            try:
                django_forms.ImageField().clean(photo_file)
            except ValidationError:
                messages.error(request, 'Загрузите корректное изображение для фото профиля.')
                return redirect('doctor_profile')

        user.first_name = (request.POST.get('first_name') or user.first_name).strip()[:50]
        user.last_name = (request.POST.get('last_name') or user.last_name).strip()[:50]
        user.email = new_email
        user.phone = (request.POST.get('phone') or user.phone or '').strip()[:20]
        user.save()

        specialist.first_name = user.first_name
        specialist.last_name = user.last_name
        specialist.middle_name = (request.POST.get('middle_name', specialist.middle_name) or '').strip()[:50]
        specialist.bio = request.POST.get('bio', specialist.bio) or ''
        specialist.cabinet = (request.POST.get('cabinet', specialist.cabinet) or '').strip()[:20]
        specialist.work_start = work_start_val
        specialist.work_end = work_end_val
        specialist.experience_years = experience_years
        if photo_file:
            specialist.photo = photo_file
        specialist.save()

        messages.success(request, 'Профиль успешно обновлён!')
        return redirect('doctor_profile')

    return render(request, 'doctor/doctor_profile.html', {
        'specialist': specialist,
        'user': user,
    })


@doctor_required
def doctor_generate_slots_view(request):
    """Страница автоматической генерации слотов врачом с учётом обеденного перерыва."""
    specialist = request.user.specialist_profile

    if request.method == 'POST':
        form = SlotGenerationForm(request.POST)
        if form.is_valid():
            days = form.cleaned_data['days']
            working_days = form.cleaned_data['working_days']
            duration = specialist.service.duration_minutes or 30
            if duration < 5:
                messages.error(request, 'Длительность приёма должна быть не менее 5 минут.')
                return redirect('doctor_generate_slots')
            work_start = specialist.work_start
            work_end = specialist.work_end

            # Обед убактысын окуйбуз
            has_lunch = request.POST.get('has_lunch') == 'on'
            lunch_start_str = request.POST.get('lunch_start', '').strip()
            lunch_end_str = request.POST.get('lunch_end', '').strip()
            lunch_start = None
            lunch_end = None
            if has_lunch and lunch_start_str and lunch_end_str:
                try:
                    lunch_start = datetime.strptime(lunch_start_str, '%H:%M').time()
                    lunch_end = datetime.strptime(lunch_end_str, '%H:%M').time()
                except ValueError:
                    pass

            today = timezone.localdate()
            created_count = 0

            for day_offset in range(days):
                current_date = today + timedelta(days=day_offset)

                # Проверяем, является ли день рабочим (0-Пн, 6-Вс)
                if str(current_date.weekday()) not in working_days:
                    continue

                # Пропускаем дни отсутствия (отпуск/больничный)
                if SpecialistAbsence.objects.filter(
                    specialist=specialist, start_date__lte=current_date, end_date__gte=current_date
                ).exists():
                    continue

                current_time_dt = datetime.combine(current_date, work_start)
                end_time_dt = datetime.combine(current_date, work_end)

                while current_time_dt + timedelta(minutes=duration) <= end_time_dt:
                    slot_time = current_time_dt.time()

                    # Обед убактысына туура келсе, слот түзбөй өткөрөбүз
                    if lunch_start and lunch_end and (lunch_start <= slot_time < lunch_end):
                        current_time_dt += timedelta(minutes=duration)
                        continue

                    _, created = TimeSlot.objects.get_or_create(
                        specialist=specialist,
                        date=current_date,
                        time=slot_time,
                        defaults={'is_available': True}
                    )
                    if created:
                        created_count += 1

                    current_time_dt += timedelta(minutes=duration)

            messages.success(request, f'Успешно создано {created_count} новых временных слотов на ближайшие {days} дн.')
            return redirect('doctor_manage_slots')
    else:
        form = SlotGenerationForm()

    return render(request, 'doctor/generate_slots.html', {
        'form': form,
        'specialist': specialist,
    })


@doctor_required
def doctor_manage_slots_view(request):
    """Страница управления слотами врача (сводка, группировка по дням, быстрый обед)."""
    specialist = request.user.specialist_profile
    now_local = timezone.localtime()
    today = now_local.date()
    current_time = now_local.time()

    slots = TimeSlot.objects.filter(
        specialist=specialist,
        date__gte=today
    ).select_related('appointment', 'appointment__patient').order_by('date', 'time')

    total_slots = 0
    free_slots = 0
    booked_slots = 0
    closed_slots = 0

    days_map = {}
    for s in slots:
        appt = getattr(s, 'appointment', None)
        s.has_active_patient = bool(appt and appt.status in ACTIVE_STATUSES)
        # s.is_past вычисляется свойством модели TimeSlot.is_past
        s.is_lunch_window = (
            s.is_available
            and not s.has_active_patient
            and not s.is_past
            and (s.time.hour == 12)
        )

        if s.date not in days_map:
            days_map[s.date] = {
                'date': s.date,
                'slots': [],
                'total': 0,
                'free': 0,
                'booked': 0,
                'closed': 0,
                'lunch_free_count': 0,
            }

        day_entry = days_map[s.date]
        day_entry['slots'].append(s)
        day_entry['total'] += 1
        total_slots += 1

        if s.has_active_patient:
            day_entry['booked'] += 1
            booked_slots += 1
        elif not s.is_available:
            day_entry['closed'] += 1
            closed_slots += 1
        elif not s.is_past:
            day_entry['free'] += 1
            free_slots += 1

        if s.is_lunch_window:
            day_entry['lunch_free_count'] += 1

    days_list = list(days_map.values())

    return render(request, 'doctor/doctor_manage_slots.html', {
        'days_list': days_list,
        'today': today,
        'total_slots': total_slots,
        'free_slots': free_slots,
        'booked_slots': booked_slots,
        'closed_slots': closed_slots,
    })


@doctor_required
@require_POST
def doctor_delete_slot_view(request, slot_id):
    """Удаление конкретного свободного слота врачом (без истории приёмов)."""
    specialist = request.user.specialist_profile
    slot = get_object_or_404(TimeSlot, pk=slot_id, specialist=specialist, is_available=True)
    if Appointment.objects.filter(time_slot=slot).exists():
        messages.error(request, 'Нельзя удалить слот, связанный с историей записи. Вы можете закрыть его.')
        return redirect('doctor_manage_slots')

    slot.delete()
    messages.success(request, 'Временной слот успешно удален.')
    return redirect('doctor_manage_slots')


@doctor_required
@require_POST
def doctor_bulk_actions_view(request):
    """Групповые и одиночные действия над слотами (закрытие, открытие, удаление, перенос)."""
    action = request.POST.get('action')
    slot_ids = [sid for sid in (_parse_positive_int(x) for x in request.POST.getlist('slot_ids')) if sid]
    specialist = request.user.specialist_profile

    if not slot_ids:
        messages.warning(request, 'Ни один слот не выбран.')
        return redirect('doctor_manage_slots')

    slots = TimeSlot.objects.filter(pk__in=slot_ids, specialist=specialist).select_related('appointment')

    if action == 'close':
        closed_count = 0
        for s in slots.filter(is_available=True):
            appt = getattr(s, 'appointment', None)
            if not (appt and appt.status in ACTIVE_STATUSES):
                s.is_available = False
                s.save(update_fields=['is_available'])
                closed_count += 1
        messages.success(request, f'Закрыто слотов (обед / перерыв): {closed_count}.')

    elif action == 'open':
        opened_count = 0
        for s in slots.filter(is_available=False):
            appt = getattr(s, 'appointment', None)
            if not (appt and appt.status in ACTIVE_STATUSES) and not s.is_past:
                s.is_available = True
                s.save(update_fields=['is_available'])
                opened_count += 1
        messages.success(request, f'Открыто для записи слотов: {opened_count}.')

    elif action == 'delete':
        free_slots = slots.filter(is_available=True, appointment__isnull=True)
        count = free_slots.count()
        free_slots.delete()
        messages.success(request, f'Успешно удалено {count} свободных слотов.')

    elif action == 'change_date':
        new_date = _parse_iso_date(request.POST.get('new_date'))
        if not new_date:
            messages.error(request, 'Укажите корректную дату для переноса.')
            return redirect('doctor_manage_slots')

        updated_count = 0
        skipped_count = 0
        for slot in slots.filter(is_available=True, appointment__isnull=True):
            if TimeSlot.objects.filter(specialist=specialist, date=new_date, time=slot.time).exclude(pk=slot.id).exists():
                skipped_count += 1
            else:
                slot.date = new_date
                slot.save(update_fields=['date'])
                updated_count += 1

        msg = f'Перенесено {updated_count} слотов на {new_date.strftime("%d.%m.%Y")}.'
        if skipped_count:
            msg += f' Пропущено {skipped_count} из-за конфликтов времени.'
        messages.success(request, msg)

    return redirect('doctor_manage_slots')


@doctor_required
def doctor_edit_slot_view(request, slot_id):
    """Редактирование существующего свободного слота (изменение даты или времени)."""
    specialist = request.user.specialist_profile
    slot = get_object_or_404(TimeSlot, pk=slot_id, specialist=specialist, is_available=True)

    if request.method == 'POST':
        form = ManualSlotForm(request.POST)
        if form.is_valid():
            new_date = form.cleaned_data['date']
            new_time = form.cleaned_data['time']

            # Проверяем на конфликт (чтобы не было двух одинаковых слотов)
            if TimeSlot.objects.filter(specialist=specialist, date=new_date, time=new_time).exclude(pk=slot.id).exists():
                messages.error(request, f'Слот на {new_date} {new_time} уже существует!')
            else:
                slot.date = new_date
                slot.time = new_time
                slot.save()
                messages.success(request, 'Время слота успешно изменено!')
                return redirect('doctor_manage_slots')
    else:
        form = ManualSlotForm(initial={'date': slot.date, 'time': slot.time})

    return render(request, 'doctor/doctor_edit_slot.html', {'form': form, 'slot': slot})


@doctor_required
def doctor_add_manual_slot_view(request):
    """Страница для ручного добавления единичного свободного слота врачом."""
    specialist = request.user.specialist_profile

    if request.method == 'POST':
        form = ManualSlotForm(request.POST)
        if form.is_valid():
            slot_date = form.cleaned_data['date']
            slot_time = form.cleaned_data['time']

            slot, created = TimeSlot.objects.get_or_create(
                specialist=specialist,
                date=slot_date,
                time=slot_time,
                defaults={'is_available': True}
            )

            if created:
                messages.success(request, f'Свободное время на {slot_date} {slot_time} успешно добавлено!')
            else:
                messages.warning(request, f'Слот на {slot_date} {slot_time} уже существует.')

            return redirect('doctor_dashboard')
    else:
        form = ManualSlotForm(initial={'date': timezone.localdate(), 'time': '12:00'})

    return render(request, 'doctor/doctor_add_manual_slot.html', {'form': form})


# ═══════════════════════════════════════════════════════════════════════════════
# ─── ADMIN PANEL VIEWS ───────────────────────────────────────────────────────
# ═══════════════════════════════════════════════════════════════════════════════

def is_admin_user(user):
    return user.is_authenticated and user.is_active and (user.is_staff or user.is_superuser)


def admin_required(view_func):
    """Декоратор: доступ только для is_staff / superuser."""
    from functools import wraps
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        if not is_admin_user(request.user):
            raise PermissionDenied
        return view_func(request, *args, **kwargs)
    return wrapper


@admin_required
def admin_dashboard_view(request):
    """Главный дашборд администратора."""
    from accounts.models import CustomUser
    today = timezone.localdate()
    week_ago = today - timezone.timedelta(days=7)

    # ── Stats ──
    today_count = Appointment.objects.filter(time_slot__date=today).count()
    total_patients = CustomUser.objects.filter(is_doctor=False, is_staff=False, is_superuser=False).count()
    total_specialists = Specialist.objects.count()
    active_specialists = Specialist.objects.filter(is_active=True).count()
    total_appointments = Appointment.objects.count()
    week_total = Appointment.objects.filter(time_slot__date__gte=week_ago).count()

    # ── Status breakdown ──
    status_stats = list(Appointment.objects.values('status').annotate(count=Count('status')))
    status_data = {item['status']: item['count'] for item in status_stats}

    # ── Recent appointments (загружаем один раз и используем в ленте событий) ──
    recent_appointments = list(Appointment.objects.select_related(
        'patient', 'specialist', 'service', 'time_slot'
    ).order_by('-created_at')[:10])

    # ── Recent user registrations ──
    recent_users = list(CustomUser.objects.filter(
        is_doctor=False, is_staff=False, is_superuser=False
    ).order_by('-date_joined')[:5])

    # ── Line chart: last 7 days (одним SQL-запросом) ──
    start_7d = today - timedelta(days=6)
    daily_rows = (
        Appointment.objects.filter(time_slot__date__gte=start_7d, time_slot__date__lte=today)
        .values('time_slot__date')
        .annotate(c=Count('id'))
    )
    daily_map = {row['time_slot__date']: row['c'] for row in daily_rows}
    days_list = []
    counts_list = []
    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        days_list.append(f'"{d.strftime("%d.%m")}"')
        counts_list.append(daily_map.get(d, 0))

    # ── Top specialists by appointment count ──
    top_raw = (
        Specialist.objects.filter(is_active=True)
        .annotate(appt_count=Count('appointments'))
        .order_by('-appt_count')[:5]
    )
    max_count = top_raw[0].appt_count if top_raw else 1
    top_specialists = [
        {
            'specialist': s,
            'count': s.appt_count,
            'pct': int(s.appt_count / max_count * 100) if max_count else 0,
        }
        for s in top_raw
    ]

    # ── ЛЕНТА СОБЫТИЙ (Notification Center) ──
    activities = []

    # 1. Последние записи
    for app in recent_appointments:
        activities.append({
            'type': 'appointment',
            'icon': 'bi-calendar-plus',
            'color': 'primary',
            'title': 'Новая запись',
            'text': f'Пациент {app.patient.get_full_name()} записался к врачу {app.specialist.last_name} ({app.service.name})',
            'time': app.created_at,
            'status': app.get_status_display()
        })

    # 2. Последние отзывы
    recent_reviews = Review.objects.select_related('patient', 'specialist').order_by('-created_at')[:5]
    for rev in recent_reviews:
        activities.append({
            'type': 'review',
            'icon': 'bi-star-fill',
            'color': 'warning',
            'title': 'Новый отзыв',
            'text': f'Пациент {rev.patient.get_full_name()} оставил отзыв врачу {rev.specialist.last_name}: "{rev.comment[:50]}..." ({rev.rating}★)',
            'time': rev.created_at
        })

    # 3. Последние отпуска/отсутствия
    recent_absences = SpecialistAbsence.objects.select_related('specialist').order_by('-created_at')[:5]
    for abs_obj in recent_absences:
        activities.append({
            'type': 'absence',
            'icon': 'bi-calendar-x',
            'color': 'danger',
            'title': 'Отсутствие врача',
            'text': f'Врач {abs_obj.specialist.get_full_name()} будет отсутствовать с {abs_obj.start_date.strftime("%d.%m")} по {abs_obj.end_date.strftime("%d.%m")} (Причина: {abs_obj.reason or "Не указана"})',
            'time': abs_obj.created_at
        })

    # 4. Последние регистрации пользователей
    for u in recent_users:
        activities.append({
            'type': 'registration',
            'icon': 'bi-person-plus-fill',
            'color': 'success',
            'title': 'Новый пациент',
            'text': f'Пользователь {u.get_full_name()} (Логин: {u.username}) зарегистрировался в системе',
            'time': u.date_joined,
            'status': 'Активен' if u.is_active else 'Ожидает подтв.'
        })

    # Сортируем всё по времени (от новых к старым)
    activities.sort(key=lambda x: x['time'], reverse=True)
    activities = activities[:15]

    return render(request, 'admin_panel/dashboard.html', {
        'today_count': today_count,
        'total_patients': total_patients,
        'total_specialists': total_specialists,
        'active_specialists': active_specialists,
        'total_appointments': total_appointments,
        'week_total': week_total,
        'status_data': status_data,
        'recent_appointments': recent_appointments,
        'recent_users': recent_users,
        'days_list': '[' + ','.join(days_list) + ']',
        'counts_list': counts_list,
        'top_specialists': top_specialists,
        'activities': activities,
    })


@admin_required
def admin_appointments_view(request):
    """Все записи с фильтрацией."""
    today = timezone.localdate()
    selected_date = request.GET.get('date', '')
    specialist_id = request.GET.get('specialist', '')
    status_filter = request.GET.get('status', '')

    qs = Appointment.objects.select_related('patient', 'specialist', 'service', 'time_slot')

    if selected_date:
        filter_date = _parse_iso_date(selected_date)
        if filter_date:
            qs = qs.filter(time_slot__date=filter_date)
        else:
            selected_date = ''
    if specialist_id:
        spec_pk = _parse_positive_int(specialist_id)
        if spec_pk:
            qs = qs.filter(specialist_id=spec_pk)
        else:
            specialist_id = ''
    if status_filter:
        qs = qs.filter(status=status_filter)

    qs = qs.order_by('-time_slot__date', 'time_slot__time')
    paginator = Paginator(qs, 25)
    appointments = paginator.get_page(request.GET.get('page', 1))

    return render(request, 'admin_panel/appointments.html', {
        'appointments': appointments,
        'specialists': Specialist.objects.filter(is_active=True),
        'selected_date': selected_date,
        'selected_specialist': specialist_id,
        'selected_status': status_filter,
        'status_choices': Appointment.STATUS_CHOICES,
    })


@admin_required
@require_POST
def admin_delete_appointment_view(request, appointment_id):
    """Физическое удаление записи из базы данных."""
    appointment = get_object_or_404(Appointment.objects.select_related('time_slot'), pk=appointment_id)

    # Освобождаем только будущий слот активной записи (сигнал также подстрахует)
    if appointment.status in ACTIVE_STATUSES and not appointment.time_slot.is_past:
        appointment.time_slot.is_available = True
        appointment.time_slot.save(update_fields=['is_available'])

    num = appointment.queue_number
    log_action(request, 'DELETE_APPOINTMENT',
               f'Удалена запись №{num}: {appointment.patient.get_full_name()} → '
               f'{appointment.specialist.get_full_name()}, {appointment.time_slot.date}')
    appointment.delete()

    messages.success(request, f'Запись #{num} была полностью удалена из базы.')
    return _safe_redirect(request, request.POST.get('next'), 'admin_appointments')


@admin_required
def admin_specialists_view(request):
    """Управление врачами."""
    specialists = (
        Specialist.objects.select_related('service', 'user')
        .prefetch_related('reviews')
        .annotate(appointments_count=Count('appointments', distinct=True))
    )
    return render(request, 'admin_panel/specialists.html', {'specialists': specialists})


@admin_required
@require_POST
def admin_toggle_specialist_view(request, specialist_id):
    """Активировать / деактивировать врача."""
    specialist = get_object_or_404(Specialist, pk=specialist_id)
    specialist.is_active = not specialist.is_active
    specialist.save()
    state = 'активирован' if specialist.is_active else 'деактивирован'
    messages.success(request, f'Врач {specialist.get_full_name()} {state}.')
    return redirect('admin_specialists')


@admin_required
def admin_edit_specialist_view(request, specialist_id):
    """Редактирование профиля врача."""
    specialist = get_object_or_404(Specialist, pk=specialist_id)
    if request.method == 'POST':
        form = SpecialistForm(request.POST, request.FILES, instance=specialist)
        if form.is_valid():
            form.save()
            # Обновляем CustomUser если он есть
            if specialist.user:
                specialist.user.first_name = specialist.first_name
                specialist.user.last_name = specialist.last_name
                specialist.user.save()
            messages.success(request, f'Данные врача «{specialist.get_full_name()}» успешно обновлены!')
            return redirect('admin_specialists')
    else:
        form = SpecialistForm(instance=specialist)

    return render(request, 'admin_panel/specialist_edit.html', {'form': form, 'specialist': specialist})


@admin_required
@require_POST
def admin_delete_specialist_view(request, specialist_id):
    """Удаление врача и его аккаунта."""
    specialist = get_object_or_404(Specialist.objects.select_related('user'), pk=specialist_id)
    user = specialist.user
    if user and user.is_superuser and not request.user.is_superuser:
        raise PermissionDenied
    name = specialist.get_full_name()
    with transaction.atomic():
        log_action(request, 'DELETE_SPECIALIST', f'Удалён врач {name}')
        specialist.delete()
        if user:
            user.delete()
    messages.success(request, f'Врач «{name}» и его аккаунт пользователя удалены.')
    return redirect('admin_specialists')


@admin_required
def admin_services_view(request):
    """Управление услугами."""
    services = (
        Service.objects.annotate(
            specialists_count=Count('specialists', distinct=True),
            appointments_count=Count('appointments', distinct=True),
        )
        .order_by('name')
    )
    return render(request, 'admin_panel/services.html', {'services': services})


@admin_required
def admin_add_service_view(request):
    """Добавление новой услуги."""
    if request.method == 'POST':
        form = ServiceForm(request.POST)
        if form.is_valid():
            service = form.save()
            messages.success(request, f'Услуга «{service.name}» успешно добавлена!')
            return redirect('admin_services')
    else:
        form = ServiceForm(initial={'icon': 'bi-asterisk', 'duration_minutes': 30})

    return render(request, 'admin_panel/service_add.html', {'form': form, 'edit_mode': False})


@admin_required
def admin_edit_service_view(request, service_id):
    """Редактирование услуги."""
    service = get_object_or_404(Service, pk=service_id)
    if request.method == 'POST':
        form = ServiceForm(request.POST, instance=service)
        if form.is_valid():
            form.save()
            messages.success(request, f'Услуга «{service.name}» успешно обновлена!')
            return redirect('admin_services')
    else:
        form = ServiceForm(instance=service)

    return render(request, 'admin_panel/service_add.html', {'form': form, 'edit_mode': True})


@admin_required
@require_POST
def admin_delete_service_view(request, service_id):
    """Удаление услуги."""
    service = get_object_or_404(Service, pk=service_id)
    name = service.name
    service.delete()
    messages.success(request, f'Услуга «{name}» удалена.')
    return redirect('admin_services')


@admin_required
@require_POST
def admin_toggle_service_view(request, service_id):
    """Показать / скрыть услугу."""
    service = get_object_or_404(Service, pk=service_id)
    service.is_active = not service.is_active
    service.save()
    state = 'активирована' if service.is_active else 'скрыта'
    messages.success(request, f'Услуга «{service.name}» {state}.')
    return redirect('admin_services')


@admin_required
def admin_users_view(request):
    """Список всех пользователей базы с фильтрацией по роли и статусу."""
    search_query = request.GET.get('q', '').strip()
    role_filter = request.GET.get('role', 'all').strip()

    base_qs = CustomUser.objects.all()
    counts = {
        'all': base_qs.count(),
        'patient': base_qs.filter(is_doctor=False, is_staff=False, is_superuser=False).count(),
        'doctor': base_qs.filter(is_doctor=True).count(),
        'admin': base_qs.filter(Q(is_staff=True) | Q(is_superuser=True)).count(),
        'inactive': base_qs.filter(is_active=False).count(),
    }

    qs = (
        base_qs.select_related('verification_code', 'specialist_profile')
        .annotate(appointments_count=Count('appointments', distinct=True))
        .order_by('-date_joined')
    )

    if role_filter == 'patient':
        qs = qs.filter(is_doctor=False, is_staff=False, is_superuser=False)
    elif role_filter == 'doctor':
        qs = qs.filter(is_doctor=True)
    elif role_filter == 'admin':
        qs = qs.filter(Q(is_staff=True) | Q(is_superuser=True))
    elif role_filter == 'inactive':
        qs = qs.filter(is_active=False)
    else:
        role_filter = 'all'

    if search_query:
        qs = qs.filter(
            Q(username__icontains=search_query) |
            Q(first_name__icontains=search_query) |
            Q(last_name__icontains=search_query) |
            Q(email__icontains=search_query) |
            Q(phone__icontains=search_query)
        )

    paginator = Paginator(qs, 20)
    users = paginator.get_page(request.GET.get('page', 1))

    return render(request, 'admin_panel/users.html', {
        'users': users,
        'search_query': search_query,
        'role_filter': role_filter,
        'counts': counts,
    })


@admin_required
@require_POST
def admin_toggle_user_view(request, user_id):
    """Блокировка / разблокировка пользователя."""
    user = get_object_or_404(CustomUser, pk=user_id)

    if user == request.user:
        messages.error(request, 'Вы не можете заблокировать самого себя!')
        return redirect('admin_users')
    if user.is_superuser and not request.user.is_superuser:
        raise PermissionDenied

    user.is_active = not user.is_active
    user.save(update_fields=['is_active'])
    log_action(request, 'TOGGLE_USER', f'{user.get_full_name()}: is_active={user.is_active}')

    status = 'активирован / разблокирован' if user.is_active else 'заблокирован'
    messages.success(request, f'Пользователь {user.get_full_name()} успешно {status}.')
    return _safe_redirect(request, request.META.get('HTTP_REFERER'), 'admin_users')


@admin_required
@require_POST
def admin_delete_user_view(request, user_id):
    """Полное удаление пользователя из базы."""
    user = get_object_or_404(CustomUser, pk=user_id)

    if user == request.user:
        messages.error(request, 'Вы не можете удалить самого себя!')
        return redirect('admin_users')
    if user.is_superuser and not request.user.is_superuser:
        raise PermissionDenied

    name = user.get_full_name()
    log_action(request, 'DELETE_USER', f'Удалён пользователь {name} ({user.email})')
    user.delete()

    messages.success(request, f'Пользователь {name} удален из системы.')
    return redirect('admin_users')


@admin_required
def admin_user_change_password_view(request, user_id):
    """Смена пароля пользователя администратором."""
    from django.contrib.auth.forms import SetPasswordForm

    user = get_object_or_404(CustomUser, pk=user_id)
    if user.is_superuser and not request.user.is_superuser:
        raise PermissionDenied

    if request.method == 'POST':
        form = SetPasswordForm(user, request.POST)
        if form.is_valid():
            form.save()
            log_action(request, 'CHANGE_PASSWORD', f'Изменён пароль пользователя {user.username}')
            messages.success(request, f'Пароль для пользователя {user.get_full_name()} (ЛОГИН: {user.username}) успешно изменен!')
            return redirect('admin_users')
        else:
            messages.error(request, 'Пожалуйста, исправьте ошибки в форме.')
    else:
        form = SetPasswordForm(user)

    return render(request, 'admin_panel/user_password_change.html', {
        'form': form,
        'target_user': user
    })


@admin_required
def admin_specialist_absence_view(request, specialist_id):
    """Управление отсутствием специалиста (отпуск, больничный)."""
    specialist = get_object_or_404(Specialist, pk=specialist_id)
    absences = SpecialistAbsence.objects.filter(specialist=specialist).order_by('-start_date')

    if request.method == 'POST':
        start_date = _parse_iso_date(request.POST.get('start_date'))
        end_date = _parse_iso_date(request.POST.get('end_date'))
        reason = (request.POST.get('reason') or '').strip()[:255]

        if not start_date or not end_date:
            messages.error(request, 'Укажите корректные даты начала и окончания.')
            return redirect('admin_specialist_absence', specialist_id=specialist_id)
        if start_date > end_date:
            messages.error(request, 'Дата начала не может быть позже даты окончания.')
            return redirect('admin_specialist_absence', specialist_id=specialist_id)

        SpecialistAbsence.objects.create(
            specialist=specialist,
            start_date=start_date,
            end_date=end_date,
            reason=reason,
        )

        # Блокируем слоты и отменяем ТОЛЬКО активные записи (историю completed/no_show не трогаем)
        slots = list(
            TimeSlot.objects.filter(
                specialist=specialist,
                date__range=[start_date, end_date],
            ).select_related('appointment', 'appointment__patient')
        )

        affected_appointments = 0
        for slot in slots:
            app = getattr(slot, 'appointment', None)
            if app and app.status in ACTIVE_STATUSES:
                try:
                    change_appointment_status(
                        app, 'cancelled', by_user=request.user, ip=get_client_ip(request)
                    )
                    Notification.objects.create(
                        user=app.patient,
                        appointment=app,
                        notification_type='cancelled',
                        message=(
                            f'Приём у врача {specialist.get_full_name()} ({slot.date:%d.%m.%Y} {slot.time:%H:%M}) '
                            f'отменён в связи с отсутствием врача ({reason or "отпуск/больничный"}).'
                        ),
                    )
                    _send_appointment_email(app, action='cancelled')
                    _broadcast_queue_update(app)
                    affected_appointments += 1
                except BookingError:
                    pass

            if slot.is_available:
                slot.is_available = False
                slot.save(update_fields=['is_available'])

        msg = f'Отсутствие врача успешно добавлено. Заблокировано слотов: {len(slots)}.'
        if affected_appointments > 0:
            msg += f' Автоматически отменено активных записей: {affected_appointments}.'

        messages.success(request, msg)
        return redirect('admin_specialist_absence', specialist_id=specialist_id)

    return render(request, 'admin_panel/specialist_absence.html', {
        'specialist': specialist,
        'absences': absences
    })


@admin_required
@require_POST
def admin_delete_absence_view(request, absence_id):
    """Удаление записи об отсутствии и восстановление будущих свободных слотов."""
    absence = get_object_or_404(SpecialistAbsence, pk=absence_id)
    specialist = absence.specialist

    slots = TimeSlot.objects.filter(
        specialist=specialist,
        date__range=[absence.start_date, absence.end_date],
    ).select_related('appointment')

    for slot in slots:
        appt = getattr(slot, 'appointment', None)
        if not slot.is_past and (appt is None or appt.status == 'cancelled'):
            slot.is_available = True
            slot.save(update_fields=['is_available'])

    absence.delete()
    messages.success(request, 'Запись об отсутствии удалена. Будущие свободные слоты восстановлены.')
    return redirect('admin_specialist_absence', specialist_id=specialist.id)


@admin_required
def admin_reviews_view(request):
    """Все отзывы."""
    reviews = Review.objects.select_related('patient', 'specialist').order_by('-created_at')
    total_reviews = reviews.count()
    avg_rating = reviews.aggregate(avg=Avg('rating'))['avg'] or 0
    five_star_count = reviews.filter(rating=5).count()

    return render(request, 'admin_panel/reviews.html', {
        'reviews': reviews,
        'total_reviews': total_reviews,
        'avg_rating': avg_rating,
        'five_star_count': five_star_count,
    })


@admin_required
@require_POST
def admin_delete_review_view(request, review_id):
    """Удалить отзыв."""
    review = get_object_or_404(Review, pk=review_id)
    review.delete()
    messages.success(request, 'Отзыв удалён.')
    return redirect('admin_reviews')


def custom_404_view(request, exception=None):
    """Принудительный показ премиальной страницы 404 (даже при DEBUG=True)."""
    return render(request, '404.html', status=404)


@login_required
def favorites_view(request):
    if is_doctor(request.user):
        return redirect('doctor_dashboard')

    favorites = FavoriteSpecialist.objects.filter(user=request.user).select_related('specialist__service')
    specialists = [f.specialist for f in favorites]

    return render(request, 'queue_app/favorites.html', {
        'specialists': specialists,
    })


# ─── НОВЫЕ АДМИН-ФУНКЦИИ ───────────────────────────────────────────────────

@admin_required
def admin_settings_view(request):
    """Управление настройками клиники."""
    settings_obj = ClinicSetting.get_settings()
    if request.method == 'POST':
        settings_obj.clinic_name = request.POST.get('clinic_name', settings_obj.clinic_name)
        settings_obj.phone = request.POST.get('phone', settings_obj.phone)
        settings_obj.email = request.POST.get('email', settings_obj.email)
        settings_obj.address = request.POST.get('address', settings_obj.address)
        settings_obj.work_hours = request.POST.get('work_hours', settings_obj.work_hours)
        settings_obj.whatsapp_number = request.POST.get('whatsapp_number', settings_obj.whatsapp_number)
        settings_obj.instagram_url = request.POST.get('instagram_url', '')
        settings_obj.telegram_url = request.POST.get('telegram_url', '')
        settings_obj.save()
        messages.success(request, 'Настройки клиники успешно сохранены!')
        return redirect('admin_settings')

    return render(request, 'admin_panel/settings.html', {'settings': settings_obj})


@admin_required
def admin_generate_slots_view(request):
    """Массовая генерация слотов врачей."""
    specialists = Specialist.objects.filter(is_active=True)
    if request.method == 'POST':
        spec_id = request.POST.get('specialist_id')
        start_date_str = request.POST.get('start_date')
        end_date_str = request.POST.get('end_date')
        duration = _parse_positive_int(request.POST.get('duration', 30))
        work_start = request.POST.get('work_start', '09:00')
        work_end = request.POST.get('work_end', '18:00')
        skip_weekends = request.POST.get('skip_weekends') == 'on'

        if not start_date_str or not end_date_str:
            messages.error(request, 'Укажите начальную и конечную дату.')
            return redirect('admin_generate_slots')

        if duration is None or duration < 5 or duration > 240:
            messages.error(request, 'Длительность слота должна быть от 5 до 240 минут.')
            return redirect('admin_generate_slots')

        try:
            start_d = datetime.strptime(start_date_str, '%Y-%m-%d').date()
            end_d = datetime.strptime(end_date_str, '%Y-%m-%d').date()
            start_t = datetime.strptime(work_start, '%H:%M').time()
            end_t = datetime.strptime(work_end, '%H:%M').time()
        except ValueError:
            messages.error(request, 'Неверный формат даты или времени.')
            return redirect('admin_generate_slots')

        if start_d > end_d:
            messages.error(request, 'Дата начала не может быть позже даты окончания.')
            return redirect('admin_generate_slots')
        if (end_d - start_d).days > 90:
            messages.error(request, 'За один раз можно сгенерировать слоты не более чем на 90 дней.')
            return redirect('admin_generate_slots')
        if start_t >= end_t:
            messages.error(request, 'Время окончания работы должно быть позже времени начала.')
            return redirect('admin_generate_slots')

        if spec_id == 'all':
            target_specs = list(specialists)
        else:
            spec_pk = _parse_positive_int(spec_id)
            target_specs = list(specialists.filter(id=spec_pk)) if spec_pk else []
        created_count = 0

        current_d = start_d
        while current_d <= end_d:
            if skip_weekends and current_d.weekday() >= 5:
                current_d += timedelta(days=1)
                continue

            for spec in target_specs:
                if SpecialistAbsence.objects.filter(
                    specialist=spec, start_date__lte=current_d, end_date__gte=current_d
                ).exists():
                    continue
                curr_dt = datetime.combine(current_d, start_t)
                end_dt = datetime.combine(current_d, end_t)

                while curr_dt + timedelta(minutes=duration) <= end_dt:
                    slot_time = curr_dt.time()
                    _, created = TimeSlot.objects.get_or_create(
                        specialist=spec,
                        date=current_d,
                        time=slot_time,
                        defaults={'is_available': True}
                    )
                    if created:
                        created_count += 1
                    curr_dt += timedelta(minutes=duration)

            current_d += timedelta(days=1)

        messages.success(request, f'Успешно создано временных слотов: {created_count}')
        return redirect('admin_generate_slots')

    return render(request, 'admin_panel/generate_slots.html', {'specialists': specialists})


@admin_required
def admin_export_appointments_csv(request):
    """Экспорт записей в Excel/CSV с кодировкой UTF-8 BOM и защитой от Formula Injection."""
    import csv

    response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
    response['Content-Disposition'] = 'attachment; filename="appointments_export.csv"'
    response.write('\ufeff')

    writer = csv.writer(response, delimiter=';')
    writer.writerow(['Талон №', 'Пациент', 'Телефон', 'Врач', 'Услуга', 'Дата', 'Время', 'Кабинет', 'Статус'])

    qs = Appointment.objects.select_related('patient', 'specialist', 'service', 'time_slot').order_by('-created_at')
    for app in qs:
        writer.writerow([
            app.queue_number,
            _csv_safe(app.patient.get_full_name()),
            _csv_safe(app.patient.phone or app.patient.email),
            _csv_safe(app.specialist.get_full_name()),
            _csv_safe(app.service.name),
            app.time_slot.date.strftime('%d.%m.%Y'),
            app.time_slot.time.strftime('%H:%M'),
            _csv_safe(app.specialist.cabinet or '—'),
            _csv_safe(app.get_status_display()),
        ])

    return response


@admin_required
def admin_export_users_csv(request):
    """Экспорт пациентов в Excel/CSV с защитой от Formula Injection."""
    import csv

    response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
    response['Content-Disposition'] = 'attachment; filename="patients_export.csv"'
    response.write('\ufeff')

    writer = csv.writer(response, delimiter=';')
    writer.writerow(['ID', 'ФИО', 'Логин', 'Телефон', 'Email', 'Дата рождения', 'Дата регистрации', 'Статус'])

    users = CustomUser.objects.filter(is_doctor=False, is_staff=False, is_superuser=False).order_by('-date_joined')
    for u in users:
        writer.writerow([
            u.id,
            _csv_safe(u.get_full_name()),
            _csv_safe(u.username),
            _csv_safe(u.phone or '—'),
            _csv_safe(u.email or '—'),
            u.date_of_birth.strftime('%d.%m.%Y') if u.date_of_birth else '—',
            timezone.localtime(u.date_joined).strftime('%d.%m.%Y %H:%M'),
            'Активен' if u.is_active else 'Заблокирован',
        ])

    return response


@admin_required
def admin_calendar_view(request):
    """Интерактивный календарь приёмов клиники."""
    today_local = timezone.localdate()
    selected_date_str = request.GET.get('date', today_local.strftime('%Y-%m-%d'))
    selected_date = _parse_iso_date(selected_date_str) or today_local

    specialists = Specialist.objects.filter(is_active=True).prefetch_related(
        Prefetch(
            'time_slots',
            queryset=TimeSlot.objects.filter(date=selected_date).select_related('appointment__patient', 'appointment__service').order_by('time'),
            to_attr='day_slots'
        )
    )

    return render(request, 'admin_panel/calendar.html', {
        'specialists': specialists,
        'selected_date': selected_date,
        'prev_date': (selected_date - timedelta(days=1)).strftime('%Y-%m-%d'),
        'next_date': (selected_date + timedelta(days=1)).strftime('%Y-%m-%d'),
        'today_date': today_local.strftime('%Y-%m-%d'),
    })


@admin_required
def admin_user_detail_view(request, user_id):
    """Электронная мед-карта и история пациента."""
    from accounts.models import CustomUser
    patient = get_object_or_404(CustomUser, pk=user_id)
    appointments = Appointment.objects.filter(patient=patient).select_related(
        'specialist', 'service', 'time_slot', 'medical_record'
    ).order_by('-created_at')

    return render(request, 'admin_panel/user_detail.html', {
        'patient': patient,
        'appointments': appointments
    })


@admin_required
def admin_global_search_api(request):
    """Быстрый глобальный поиск (AJAX) — возвращает patients/appointments/specialists."""
    from accounts.models import CustomUser
    from django.urls import reverse

    q = request.GET.get('q', '').strip()
    if not q or len(q) < 2:
        return JsonResponse({'patients': [], 'appointments': [], 'specialists': []})

    # Пациенты
    patients_qs = CustomUser.objects.filter(
        Q(first_name__icontains=q) | Q(last_name__icontains=q) |
        Q(phone__icontains=q) | Q(email__icontains=q),
        is_staff=False, is_superuser=False
    )[:6]
    patients = [
        {
            'name': p.get_full_name() or p.username,
            'phone': getattr(p, 'phone', '') or p.email or '',
            'url': reverse('admin_user_detail', args=[p.id])
        }
        for p in patients_qs
    ]

    # Записи
    apps_qs = Appointment.objects.filter(
        Q(patient__first_name__icontains=q) | Q(patient__last_name__icontains=q) |
        Q(patient__phone__icontains=q)
    ).select_related('patient', 'specialist', 'time_slot')[:6]
    appointments = [
        {
            'patient': a.patient.get_full_name() or a.patient.username,
            'date': a.time_slot.date.strftime('%d.%m.%Y') if a.time_slot else '—',
            'specialist': a.specialist.get_full_name() if a.specialist else '—',
            'url': reverse('admin_appointments')
        }
        for a in apps_qs
    ]

    # Врачи
    specs_qs = Specialist.objects.filter(
        Q(first_name__icontains=q) | Q(last_name__icontains=q) |
        Q(service__name__icontains=q)
    ).select_related('service')[:6]
    specialists = [
        {
            'name': s.get_full_name(),
            'specialty': s.service.name if s.service else '—',
            'url': reverse('admin_edit_specialist', args=[s.id])
        }
        for s in specs_qs
    ]

    return JsonResponse({'patients': patients, 'appointments': appointments, 'specialists': specialists})


# ─────────────────────────────────────────────────────────────────────────────
#  ADMIN PANEL: СЛОТТОРДУ БАШКАРУУ (TIME SLOTS MANAGEMENT)
# ─────────────────────────────────────────────────────────────────────────────

@admin_required
def admin_slots_view(request):
    """Просмотр, фильтрация и управление всеми временными слотами."""
    specialist_id = request.GET.get('specialist')
    date_filter = request.GET.get('date')
    status_filter = request.GET.get('status')

    slots_qs = TimeSlot.objects.select_related('specialist', 'specialist__service', 'appointment', 'appointment__patient').all()

    if specialist_id:
        spec_pk = _parse_positive_int(specialist_id)
        if spec_pk:
            slots_qs = slots_qs.filter(specialist_id=spec_pk)
        else:
            specialist_id = ''
    if date_filter:
        parsed_date = _parse_iso_date(date_filter)
        if parsed_date:
            slots_qs = slots_qs.filter(date=parsed_date)
        else:
            date_filter = ''
    if status_filter == 'available':
        slots_qs = slots_qs.filter(is_available=True)
    elif status_filter == 'booked':
        slots_qs = slots_qs.filter(is_available=False)

    slots_qs = slots_qs.order_by('-date', 'time')

    total_slots = TimeSlot.objects.count()
    available_slots_cnt = TimeSlot.objects.filter(is_available=True).count()
    booked_slots = total_slots - available_slots_cnt

    specialists = Specialist.objects.filter(is_active=True).order_by('last_name')

    paginator = Paginator(slots_qs, 30)
    page_number = request.GET.get('page')
    slots = paginator.get_page(page_number)

    context = {
        'slots': slots,
        'specialists': specialists,
        'selected_specialist': specialist_id,
        'selected_date': date_filter,
        'selected_status': status_filter,
        'total_slots': total_slots,
        'available_slots': available_slots_cnt,
        'booked_slots': booked_slots,
    }
    return render(request, 'admin_panel/slots.html', context)


@admin_required
@require_POST
def admin_add_slot_view(request):
    """Ручное добавление слота админом."""
    specialist_id = _parse_positive_int(request.POST.get('specialist'))
    date_val = _parse_iso_date(request.POST.get('date'))
    time_raw = (request.POST.get('time') or '').strip()
    try:
        time_val = dt_time.fromisoformat(time_raw) if time_raw else None
    except ValueError:
        time_val = None

    if not specialist_id or not date_val or not time_val:
        messages.error(request, 'Пожалуйста, заполните корректно все обязательные поля.')
        return redirect('admin_slots')

    specialist = get_object_or_404(Specialist, id=specialist_id)

    if TimeSlot.objects.filter(specialist=specialist, date=date_val, time=time_val).exists():
        messages.warning(request, f'Слот на {date_val:%d.%m.%Y} {time_val:%H:%M} для врача {specialist.get_full_name()} уже существует!')
    else:
        TimeSlot.objects.create(
            specialist=specialist,
            date=date_val,
            time=time_val,
            is_available=True
        )
        messages.success(request, f'Слот на {date_val:%d.%m.%Y} {time_val:%H:%M} для врача {specialist.get_full_name()} успешно добавлен!')

    return redirect('admin_slots')


@admin_required
@require_POST
def admin_toggle_slot_view(request, slot_id):
    """Переключение доступности слота."""
    slot = get_object_or_404(TimeSlot.objects.select_related('appointment'), id=slot_id)
    appt = getattr(slot, 'appointment', None)
    if not slot.is_available and appt and appt.status in ACTIVE_STATUSES:
        messages.error(request, 'Нельзя открыть слот с активной записью. Сначала отмените запись.')
        return _safe_redirect(request, request.META.get('HTTP_REFERER'), 'admin_slots')
    slot.is_available = not slot.is_available
    slot.save(update_fields=['is_available'])
    status_text = 'доступен для записи' if slot.is_available else 'заблокирован'
    messages.success(request, f'Слот {slot.date} {slot.time} теперь {status_text}.')
    return _safe_redirect(request, request.META.get('HTTP_REFERER'), 'admin_slots')


@admin_required
@require_POST
def admin_delete_slot_view(request, slot_id):
    """Удаление слота."""
    slot = get_object_or_404(TimeSlot.objects.select_related('appointment'), id=slot_id)
    if getattr(slot, 'appointment', None):
        messages.error(request, 'Нельзя удалить слот, к которому привязана существующая запись! Сначала отмените/удалите запись.')
    else:
        slot.delete()
        messages.success(request, f'Слот {slot.date} {slot.time} удалён.')
    return _safe_redirect(request, request.META.get('HTTP_REFERER'), 'admin_slots')


@admin_required
@require_POST
def admin_bulk_slots_view(request):
    """Массовые действия со слотами (удаление, смена статуса)."""
    action = request.POST.get('action')
    slot_ids = [sid for sid in (_parse_positive_int(x) for x in request.POST.getlist('selected_slots')) if sid]

    if not slot_ids:
        messages.warning(request, 'Вы не выбрали ни одного слота.')
        return redirect('admin_slots')

    slots_qs = TimeSlot.objects.filter(id__in=slot_ids).select_related('appointment')
    count = slots_qs.count()

    if action == 'delete':
        deleted_count = 0
        for s in slots_qs:
            if not getattr(s, 'appointment', None):
                s.delete()
                deleted_count += 1
        messages.success(request, f'Удалено {deleted_count} из {count} выбранных слотов (слоты с записями пропущены).')
    elif action == 'make_available':
        opened = 0
        for s in slots_qs:
            appt = getattr(s, 'appointment', None)
            if not (appt and appt.status in ACTIVE_STATUSES):
                if not s.is_available:
                    s.is_available = True
                    s.save(update_fields=['is_available'])
                opened += 1
        messages.success(request, f'Открыто {opened} из {count} слотов (слоты с активными записями пропущены).')
    elif action == 'make_unavailable':
        slots_qs.update(is_available=False)
        messages.success(request, f'{count} слотов заблокированы.')

    return redirect('admin_slots')


# ─────────────────────────────────────────────────────────────────────────────
#  ADMIN PANEL: МЕДИЦИНАЛЫК КАРТАЛАР ЖАНА ДИАГНОЗДОР (MEDICAL RECORDS)
# ─────────────────────────────────────────────────────────────────────────────

@admin_required
def admin_medical_records_view(request):
    """Просмотр и поиск всех медицинских записей и диагнозов."""
    q = request.GET.get('q', '').strip()
    records_qs = MedicalRecord.objects.select_related(
        'appointment', 'appointment__patient', 'appointment__specialist', 'appointment__time_slot', 'appointment__service'
    ).all()

    if q:
        records_qs = records_qs.filter(
            Q(diagnosis__icontains=q) |
            Q(recommendations__icontains=q) |
            Q(appointment__patient__first_name__icontains=q) |
            Q(appointment__patient__last_name__icontains=q) |
            Q(appointment__patient__phone__icontains=q) |
            Q(appointment__specialist__last_name__icontains=q)
        )

    paginator = Paginator(records_qs, 20)
    page_number = request.GET.get('page')
    records = paginator.get_page(page_number)

    return render(request, 'admin_panel/medical_records.html', {
        'records': records,
        'search_query': q,
        'total_count': MedicalRecord.objects.count()
    })


@admin_required
@require_POST
def admin_delete_medical_record_view(request, record_id):
    """Удаление медицинской записи."""
    record = get_object_or_404(MedicalRecord, id=record_id)
    log_action(request, 'DELETE_MEDICAL_RECORD', f'Удалена медкарта приёма #{record.appointment_id}')
    record.delete()
    messages.success(request, 'Медицинская запись удалена.')
    return redirect('admin_medical_records')


# ─────────────────────────────────────────────────────────────────────────────
#  ADMIN PANEL: УВЕДОМЛЕНИЯ (NOTIFICATIONS)
# ─────────────────────────────────────────────────────────────────────────────

@admin_required
def admin_notifications_view(request):
    """Просмотр всех уведомлений системы."""
    notifs_qs = Notification.objects.select_related('user', 'appointment').order_by('-created_at')

    type_filter = request.GET.get('type')
    if type_filter:
        notifs_qs = notifs_qs.filter(notification_type=type_filter)

    paginator = Paginator(notifs_qs, 25)
    page_number = request.GET.get('page')
    notifications = paginator.get_page(page_number)

    total_count = Notification.objects.count()
    unread_count = Notification.objects.filter(is_read=False).count()

    return render(request, 'admin_panel/notifications.html', {
        'notifications': notifications,
        'total_count': total_count,
        'unread_count': unread_count,
        'type_filter': type_filter
    })


@admin_required
@require_POST
def admin_delete_notification_view(request, notif_id):
    """Удаление уведомления."""
    notif = get_object_or_404(Notification, id=notif_id)
    notif.delete()
    messages.success(request, 'Уведомление удалено.')
    return redirect('admin_notifications')


@admin_required
@require_POST
def admin_mark_all_notifications_read_view(request):
    """Отметить все уведомления текущего администратора как прочитанные."""
    Notification.objects.filter(user=request.user, is_read=False).update(is_read=True)
    messages.success(request, 'Ваши уведомления отмечены как прочитанные.')
    return redirect('admin_notifications')


# ─────────────────────────────────────────────────────────────────────────────
#  ADMIN PANEL: КОЛДОНУУЧУЛАРДЫ БАШКАРУУ (USER MANAGEMENT & ROLES)
# ─────────────────────────────────────────────────────────────────────────────

@admin_required
def admin_add_user_view(request):
    """Создание нового пользователя с выбором роли."""
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        email = request.POST.get('email', '').strip().lower()
        phone = request.POST.get('phone', '').strip()
        dob_raw = (request.POST.get('date_of_birth') or '').strip()
        date_of_birth = _parse_iso_date(dob_raw) if dob_raw else None
        password = request.POST.get('password', '').strip()
        role = request.POST.get('role', 'patient')

        if role in ('admin', 'staff') and not request.user.is_superuser:
            raise PermissionDenied

        if role == 'doctor':
            messages.info(
                request,
                'Для создания врача используйте раздел «Врачи → Добавить врача», '
                'чтобы сразу указать специализацию и сгенерировать расписание.'
            )
            return redirect('admin_add_specialist')

        if not username or not email or not password:
            messages.error(request, 'Логин, Email и Пароль обязательны для заполнения.')
            return render(request, 'admin_panel/user_add.html', {'data': request.POST})

        try:
            validate_email(email)
        except ValidationError:
            messages.error(request, 'Укажите корректный Email.')
            return render(request, 'admin_panel/user_add.html', {'data': request.POST})

        if dob_raw and not date_of_birth:
            messages.error(request, 'Неверный формат даты рождения.')
            return render(request, 'admin_panel/user_add.html', {'data': request.POST})

        if len(password) < 8:
            messages.error(request, 'Пароль должен содержать минимум 8 символов.')
            return render(request, 'admin_panel/user_add.html', {'data': request.POST})

        if CustomUser.objects.filter(username=username).exists():
            messages.error(request, f'Пользователь с логином «{username}» уже существует.')
            return render(request, 'admin_panel/user_add.html', {'data': request.POST})

        if CustomUser.objects.filter(email__iexact=email).exists():
            messages.error(request, f'Пользователь с email «{email}» уже существует.')
            return render(request, 'admin_panel/user_add.html', {'data': request.POST})

        user = CustomUser.objects.create_user(
            username=username,
            email=email,
            password=password,
            first_name=first_name,
            last_name=last_name,
            phone=phone,
            date_of_birth=date_of_birth,
        )

        if role == 'admin' and request.user.is_superuser:
            user.is_staff = True
            user.is_superuser = True
            user.save(update_fields=['is_staff', 'is_superuser'])
        elif role == 'staff' and request.user.is_superuser:
            user.is_staff = True
            user.save(update_fields=['is_staff'])

        log_action(request, 'CREATE_USER', f'Создан пользователь {user.username} ({role})')
        messages.success(request, f'Пользователь {user.get_full_name() or user.username} успешно создан!')
        return redirect('admin_users')

    return render(request, 'admin_panel/user_add.html')


@admin_required
@require_POST
def admin_toggle_user_role_view(request, user_id):
    """Быстрая смена роли пользователя (Врач, Администратор)."""
    user = get_object_or_404(CustomUser, id=user_id)
    if user.is_superuser and not request.user.is_superuser:
        raise PermissionDenied

    role_type = request.POST.get('role') or request.GET.get('role')

    if role_type == 'doctor':
        if not user.is_doctor and not hasattr(user, 'specialist_profile'):
            messages.error(
                request,
                'Чтобы назначить пользователя врачом, сначала создайте его карточку специалиста '
                'в разделе «Врачи → Добавить врача».'
            )
            return _safe_redirect(request, request.META.get('HTTP_REFERER'), 'admin_users')
        user.is_doctor = not user.is_doctor
        user.save(update_fields=['is_doctor'])
        log_action(request, 'TOGGLE_ROLE', f'{user.username}: is_doctor={user.is_doctor}')
        status = 'врачом' if user.is_doctor else 'пациентом'
        messages.success(request, f'Пользователь {user.get_full_name()} теперь назначен {status}.')
    elif role_type == 'staff':
        if not request.user.is_superuser:
            raise PermissionDenied
        if user == request.user:
            messages.error(request, 'Вы не можете снять права администратора с себя.')
        else:
            user.is_staff = not user.is_staff
            user.save(update_fields=['is_staff'])
            log_action(request, 'TOGGLE_ROLE', f'{user.username}: is_staff={user.is_staff}')
            status = 'администратором' if user.is_staff else 'обычным пользователем'
            messages.success(request, f'Статус администратора для {user.get_full_name()} изменён ({status}).')

    return _safe_redirect(request, request.META.get('HTTP_REFERER'), 'admin_users')


# ─────────────────────────────────────────────────────────────────────────────
#  ADMIN PANEL: ПРОМОКОДДОР ЖАНА АРЗАНДАТУУЛАР (PROMO CODES)
# ─────────────────────────────────────────────────────────────────────────────

@admin_required
def admin_promocodes_view(request):
    """Просмотр и создание промокодов."""
    promos = PromoCode.objects.all().order_by('-created_at')
    return render(request, 'admin_panel/promocodes.html', {'promocodes': promos})


@admin_required
@require_POST
def admin_add_promocode_view(request):
    """Создание нового промокода."""
    code = request.POST.get('code', '').strip().upper()
    description = request.POST.get('description', '').strip()[:200]
    try:
        discount_percent = int(request.POST.get('discount_percent') or 0)
        discount_amount = int(request.POST.get('discount_amount') or 0)
        max_uses = int(request.POST.get('max_uses') or 100)
    except ValueError:
        messages.error(request, 'Скидка и лимит использований должны быть целыми числами.')
        return redirect('admin_promocodes')

    if not (0 <= discount_percent <= 100) or discount_amount < 0 or max_uses < 1:
        messages.error(request, 'Укажите корректные значения скидки (0–100%) и лимита использований.')
        return redirect('admin_promocodes')

    valid_from = _parse_iso_date(request.POST.get('valid_from')) or timezone.localdate()
    valid_until = _parse_iso_date(request.POST.get('valid_until'))

    if not code or not valid_until:
        messages.error(request, 'Код промокода и корректный срок действия обязательны.')
        return redirect('admin_promocodes')

    if valid_from > valid_until:
        messages.error(request, 'Дата начала действия промокода не может быть позже даты окончания.')
        return redirect('admin_promocodes')

    if PromoCode.objects.filter(code=code).exists():
        messages.error(request, f'Промокод «{code}» уже существует!')
        return redirect('admin_promocodes')

    PromoCode.objects.create(
        code=code[:50],
        description=description,
        discount_percent=discount_percent,
        discount_amount=discount_amount,
        valid_from=valid_from,
        valid_until=valid_until,
        max_uses=max_uses,
        is_active=True
    )
    messages.success(request, f'Промокод «{code}» успешно создан!')
    return redirect('admin_promocodes')


@admin_required
@require_POST
def admin_toggle_promocode_view(request, promo_id):
    """Включение/выключение промокода."""
    promo = get_object_or_404(PromoCode, id=promo_id)
    promo.is_active = not promo.is_active
    promo.save(update_fields=['is_active'])
    status = 'активен' if promo.is_active else 'деактивирован'
    messages.success(request, f'Промокод {promo.code} теперь {status}.')
    return redirect('admin_promocodes')


@admin_required
@require_POST
def admin_delete_promocode_view(request, promo_id):
    """Удаление промокода."""
    promo = get_object_or_404(PromoCode, id=promo_id)
    promo.delete()
    messages.success(request, f'Промокод {promo.code} удалён.')
    return redirect('admin_promocodes')


# ─────────────────────────────────────────────────────────────────────────────
#  ADMIN PANEL: КЕЗЕК КҮТҮҮ БАРАГЫ (WAITING LIST)
# ─────────────────────────────────────────────────────────────────────────────

@admin_required
def admin_waiting_list_view(request):
    """Просмотр листа ожидания пациентов."""
    status_filter = request.GET.get('status')
    specialist_id = request.GET.get('specialist')

    waiting_qs = WaitingList.objects.select_related('patient', 'specialist', 'specialist__service').all()

    if status_filter:
        waiting_qs = waiting_qs.filter(status=status_filter)
    if specialist_id:
        spec_pk = _parse_positive_int(specialist_id)
        if spec_pk:
            waiting_qs = waiting_qs.filter(specialist_id=spec_pk)
        else:
            specialist_id = ''

    specialists = Specialist.objects.filter(is_active=True).order_by('last_name')

    return render(request, 'admin_panel/waiting_list.html', {
        'waiting_list': waiting_qs,
        'specialists': specialists,
        'selected_status': status_filter,
        'selected_specialist': specialist_id,
        'total_waiting': WaitingList.objects.filter(status='waiting').count()
    })


@admin_required
@require_POST
def admin_update_waiting_status_view(request, waiting_id):
    """Смена статуса в листе ожидания."""
    item = get_object_or_404(WaitingList, id=waiting_id)
    new_status = request.POST.get('status') or request.GET.get('status')
    if new_status in ['waiting', 'notified', 'booked', 'expired']:
        item.status = new_status
        item.save(update_fields=['status'])
        messages.success(request, f'Статус для {item.patient.get_full_name()} обновлён.')
    return redirect('admin_waiting_list')


@admin_required
@require_POST
def admin_delete_waiting_view(request, waiting_id):
    """Удаление из листа ожидания."""
    item = get_object_or_404(WaitingList, id=waiting_id)
    item.delete()
    messages.success(request, 'Запись удалена из листа ожидания.')
    return redirect('admin_waiting_list')


# ─────────────────────────────────────────────────────────────────────────────
#  ADMIN PANEL: КАРА ТИЗМЕ ЖАНА NO-SHOW (BLACKLIST / PENALTIES)
# ─────────────────────────────────────────────────────────────────────────────

@admin_required
def admin_blacklist_view(request):
    """Список нарушителей и заблокированных пациентов."""
    penalties = PatientPenalty.objects.select_related('patient').all().order_by('-is_blocked', '-missed_count')
    all_users = CustomUser.objects.filter(is_staff=False, is_superuser=False).order_by('first_name')
    return render(request, 'admin_panel/blacklist.html', {
        'penalties': penalties,
        'users': all_users,
        'blocked_count': PatientPenalty.objects.filter(is_blocked=True).count()
    })


@admin_required
@require_POST
def admin_toggle_block_patient_view(request, penalty_id):
    """Блокировка / разблокировка пациента."""
    penalty = get_object_or_404(PatientPenalty, id=penalty_id)
    penalty.is_blocked = not penalty.is_blocked
    if not penalty.is_blocked:
        penalty.blocked_until = None
    penalty.save()
    log_action(request, 'TOGGLE_BLOCK',
               f'{penalty.patient.get_full_name()}: is_blocked={penalty.is_blocked}')
    status = 'заблокирован и добавлен в чёрный список' if penalty.is_blocked else 'разблокирован'
    messages.success(request, f'Пациент {penalty.patient.get_full_name()} теперь {status}.')
    return redirect('admin_blacklist')


@admin_required
@require_POST
def admin_reset_missed_count_view(request, penalty_id):
    """Сброс счётчика неявок пациента."""
    penalty = get_object_or_404(PatientPenalty, id=penalty_id)
    penalty.missed_count = 0
    penalty.is_blocked = False
    penalty.blocked_until = None
    penalty.save()
    messages.success(request, f'Счётчик нарушений для {penalty.patient.get_full_name()} сброшен.')
    return redirect('admin_blacklist')


@admin_required
@require_POST
def admin_add_penalty_view(request):
    """Ручное добавление пациента в список нарушителей."""
    patient_id = _parse_positive_int(request.POST.get('patient'))
    if not patient_id:
        messages.error(request, 'Выберите пациента.')
        return redirect('admin_blacklist')
    reason = request.POST.get('reason', '').strip() or 'Нарушение правил клиники / неявка'
    is_blocked = request.POST.get('is_blocked') == 'on'

    patient = get_object_or_404(CustomUser, id=patient_id)
    penalty, _ = PatientPenalty.objects.get_or_create(patient=patient)
    penalty.reason = reason
    penalty.is_blocked = is_blocked
    penalty.missed_count += 1
    penalty.save()
    log_action(request, 'ADD_PENALTY', f'{patient.get_full_name()}: is_blocked={is_blocked}, missed={penalty.missed_count}')
    messages.success(request, f'Пациент {patient.get_full_name()} добавлен в список контроля.')
    return redirect('admin_blacklist')


# ─────────────────────────────────────────────────────────────────────────────
#  ADMIN PANEL: ЖУРНАЛ ДЕЙСТВИЙ (AUDIT LOGS)
# ─────────────────────────────────────────────────────────────────────────────

@admin_required
def admin_audit_logs_view(request):
    """Журнал безопасности и действий администраторов."""
    logs_qs = AuditLog.objects.select_related('user').all().order_by('-created_at')

    q = request.GET.get('q', '').strip()
    if q:
        logs_qs = logs_qs.filter(
            Q(action__icontains=q) |
            Q(details__icontains=q) |
            Q(user__username__icontains=q) |
            Q(user__first_name__icontains=q) |
            Q(user__last_name__icontains=q)
        )

    paginator = Paginator(logs_qs, 30)
    page_number = request.GET.get('page')
    logs = paginator.get_page(page_number)

    return render(request, 'admin_panel/audit_logs.html', {
        'logs': logs,
        'search_query': q,
        'total_logs': AuditLog.objects.count()
    })


# ─────────────────────────────────────────────────────────────────────────────
#  ADMIN PANEL: WHATSAPP ШАБЛОНДОР (WHATSAPP TEMPLATES)
# ─────────────────────────────────────────────────────────────────────────────

@admin_required
def admin_whatsapp_templates_view(request):
    """Управление шаблонами WhatsApp сообщений."""
    templates = WhatsAppTemplate.objects.all().order_by('-is_active', 'title')
    return render(request, 'admin_panel/whatsapp_templates.html', {'templates': templates})


@admin_required
@require_POST
def admin_add_whatsapp_template_view(request):
    """Создание нового шаблона WhatsApp."""
    title = request.POST.get('title', '').strip()
    template_type = request.POST.get('template_type', 'reminder_1d')
    message = request.POST.get('message', '').strip()

    if not title or not message:
        messages.error(request, 'Название и текст сообщения обязательны.')
        return redirect('admin_whatsapp_templates')

    valid_types = dict(WhatsAppTemplate.TEMPLATE_CHOICES)
    if template_type not in valid_types:
        template_type = 'custom'

    WhatsAppTemplate.objects.create(
        title=title[:100],
        template_type=template_type,
        message=message,
        is_active=True
    )
    messages.success(request, f'Шаблон «{title}» успешно сохранён!')
    return redirect('admin_whatsapp_templates')


@admin_required
@require_POST
def admin_toggle_whatsapp_template_view(request, template_id):
    """Включение/выключение шаблона."""
    tpl = get_object_or_404(WhatsAppTemplate, id=template_id)
    tpl.is_active = not tpl.is_active
    tpl.save(update_fields=['is_active'])
    status = 'активен' if tpl.is_active else 'выключен'
    messages.success(request, f'Шаблон {tpl.title} теперь {status}.')
    return redirect('admin_whatsapp_templates')


@admin_required
@require_POST
def admin_delete_whatsapp_template_view(request, template_id):
    """Удаление шаблона."""
    tpl = get_object_or_404(WhatsAppTemplate, id=template_id)
    tpl.delete()
    messages.success(request, f'Шаблон {tpl.title} удалён.')
    return redirect('admin_whatsapp_templates')


# ─────────────────────────────────────────────────────────────────────────────
#  ADMIN PANEL: МЕДИЦИНАЛЫК ФАЙЛДАР ЖАНА АНАЛИЗДЕР (MEDICAL ATTACHMENTS)
# ─────────────────────────────────────────────────────────────────────────────

def _detect_file_type_from_bytes(data, filename):
    """Файлдын баштапкы байттарынан форматын (PDF, JPG, PNG, WEBP, GIF) аныктайт."""
    head = data[:16]
    if head.startswith(b'%PDF'):
        return 'application/pdf', '.pdf'
    if head.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png', '.png'
    if head.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg', '.jpg'
    if head.startswith(b'RIFF') and head[8:12] == b'WEBP':
        return 'image/webp', '.webp'
    if head.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif', '.gif'

    mime, _ = mimetypes.guess_type(filename)
    return mime or 'application/octet-stream', ''


def _build_attachment_response(attachment, as_attachment=False):
    """Файлды коопсуз окуп, коопсуз Content-Type менен кайтарат (HTML/SVG inline XSS'тен корголгон)."""
    try:
        with attachment.file.open('rb') as f:
            data = f.read()
    except FileNotFoundError:
        raise Http404('Файл не найден на сервере.')

    filename = os.path.basename(attachment.file.name or 'attachment')
    content_type, ext = _detect_file_type_from_bytes(data, filename)

    if ext and not filename.lower().endswith(ext):
        filename += ext

    # Inline просмотр разрешён ТОЛЬКО для безопасных форматов, подтверждённых magic bytes
    if content_type not in SAFE_INLINE_MIMES:
        as_attachment = True
        content_type = 'application/octet-stream'

    response = FileResponse(
        io.BytesIO(data),
        as_attachment=as_attachment,
        filename=filename,
        content_type=content_type,
    )
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@admin_required
def admin_medical_attachments_view(request):
    """Список всех загруженных медицинских анализов и файлов."""
    type_filter = request.GET.get('type', '').strip()
    q = request.GET.get('q', '').strip()

    attachments_qs = MedicalAttachment.objects.select_related('patient', 'appointment').all().order_by('-created_at')

    if type_filter:
        attachments_qs = attachments_qs.filter(file_type=type_filter)
    if q:
        attachments_qs = attachments_qs.filter(
            Q(title__icontains=q) |
            Q(comment__icontains=q) |
            Q(patient__first_name__icontains=q) |
            Q(patient__last_name__icontains=q)
        )

    paginator = Paginator(attachments_qs, 25)
    page_number = request.GET.get('page')
    attachments = paginator.get_page(page_number)

    patients = CustomUser.objects.filter(is_staff=False, is_superuser=False).order_by('first_name')

    return render(request, 'admin_panel/medical_attachments.html', {
        'attachments': attachments,
        'patients': patients,
        'selected_type': type_filter,
        'search_query': q,
        'total_count': MedicalAttachment.objects.count()
    })


@admin_required
@require_POST
def admin_upload_attachment_view(request):
    """Загрузка нового анализа / файла администратором."""
    patient_id = _parse_positive_int(request.POST.get('patient'))
    title = request.POST.get('title', '').strip()
    file_type = request.POST.get('file_type', 'analysis')
    comment = request.POST.get('comment', '').strip()
    uploaded_file = request.FILES.get('file')

    if not patient_id or not title or not uploaded_file:
        messages.error(request, 'Пациент, название и файл обязательны для заполнения.')
        return redirect('admin_medical_attachments')

    clean_type, err = _validate_attachment_file(uploaded_file, file_type)
    if err:
        messages.error(request, err)
        return redirect('admin_medical_attachments')

    patient = get_object_or_404(CustomUser, id=patient_id)
    MedicalAttachment.objects.create(
        patient=patient,
        title=title[:150],
        file_type=clean_type,
        file=uploaded_file,
        comment=comment,
    )
    messages.success(request, f'Файл «{title}» для пациента {patient.get_full_name()} успешно загружен!')
    return redirect('admin_medical_attachments')


@admin_required
@require_POST
def admin_delete_attachment_view(request, attachment_id):
    """Удаление файла анализа."""
    attachment = get_object_or_404(MedicalAttachment, id=attachment_id)
    _delete_attachment_and_file(attachment)
    messages.success(request, 'Медицинский файл удалён.')
    return redirect('admin_medical_attachments')


@admin_required
def admin_attachment_file_view(request, attachment_id):
    """Медициналык файлды браузерде ачуу (же ?download=1 болсо көчүрүү)."""
    attachment = get_object_or_404(MedicalAttachment, id=attachment_id)
    return _build_attachment_response(
        attachment,
        as_attachment=(request.GET.get('download') == '1'),
    )
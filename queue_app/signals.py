import logging

from asgiref.sync import async_to_sync
from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.utils import timezone

try:
    from channels.layers import get_channel_layer
    CHANNELS_AVAILABLE = True
except ImportError:
    CHANNELS_AVAILABLE = False

from .models import Appointment, Notification, TimeSlot

logger = logging.getLogger(__name__)


@receiver(post_delete, sender=Appointment)
def release_slot_on_delete(sender, instance, **kwargs):
    """Освобождает слот при удалении записи любым способом.

    Запись удаляется не только через сервисный слой: например, при удалении
    учётной записи пациента срабатывает каскад (on_delete=CASCADE). Без этого
    обработчика слот остался бы с is_available=False и пропал бы из расписания.
    Прошедшие слоты не освобождаются.
    """
    slot = TimeSlot.objects.filter(pk=instance.time_slot_id).first()
    if slot is not None and not slot.is_available and not slot.is_past:
        slot.is_available = True
        slot.save(update_fields=['is_available'])


@receiver(post_save, sender=Notification)
def broadcast_notification(sender, instance, created, **kwargs):
    """Отправка уведомления Real-time через WebSocket после фиксации транзакции в БД."""
    if not (created and CHANNELS_AVAILABLE):
        return

    payload = {
        'type': 'notification_message',
        'id': instance.id,
        'notification_type': instance.notification_type,
        'notification_type_display': instance.get_notification_type_display(),
        'message': instance.message,
        'created_at': timezone.localtime(instance.created_at).strftime('%H:%M'),
        'is_read': instance.is_read,
    }
    group_name = f'user_notifications_{instance.user_id}'

    def _send():
        try:
            channel_layer = get_channel_layer()
            if channel_layer:
                async_to_sync(channel_layer.group_send)(group_name, payload)
        except Exception:
            logger.exception('Failed to broadcast WebSocket notification to %s', group_name)

    transaction.on_commit(_send)

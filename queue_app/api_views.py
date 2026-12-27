from django.utils.decorators import method_decorator
from rest_framework import permissions, status, viewsets
from rest_framework.authtoken.views import ObtainAuthToken
from rest_framework.decorators import action
from rest_framework.response import Response

from accounts.views import _ratelimit_ip, ratelimit
from .models import Appointment, Service, Specialist
from .serializers import (
    AppointmentSerializer,
    ServiceSerializer,
    SpecialistSerializer,
    TimeSlotSerializer,
)
from .services import available_slots, cancel_appointment


@method_decorator(ratelimit(key=_ratelimit_ip, rate='5/m', method='POST', block=False), name='dispatch')
class ThrottledObtainAuthToken(ObtainAuthToken):
    """Выдача API-токена с защитой от перебора паролей (не более 5 попыток/мин)."""

    def post(self, request, *args, **kwargs):
        if getattr(request, 'limited', False):
            return Response(
                {'detail': 'Слишком много попыток входа. Повторите через 1 минуту.'},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        return super().post(request, *args, **kwargs)


class ServiceViewSet(viewsets.ReadOnlyModelViewSet):
    """API для получения списка услуг"""
    queryset = Service.objects.filter(is_active=True)
    serializer_class = ServiceSerializer
    permission_classes = [permissions.AllowAny]


class SpecialistViewSet(viewsets.ReadOnlyModelViewSet):
    """API для получения списка врачей/специалистов"""
    queryset = (
        Specialist.objects.filter(is_active=True)
        .select_related('service')
        .prefetch_related('reviews')
    )
    serializer_class = SpecialistSerializer
    permission_classes = [permissions.AllowAny]

    @action(detail=True, methods=['get'])
    def slots(self, request, pk=None):
        """Получить доступные слоты для конкретного врача"""
        specialist = self.get_object()
        slots = available_slots(specialist)
        serializer = TimeSlotSerializer(slots, many=True)
        return Response(serializer.data)


class AppointmentViewSet(viewsets.ModelViewSet):
    """API для управления записями пациента (просмотр, создание, отмена)"""
    http_method_names = ["get", "post", "delete", "head", "options"]
    serializer_class = AppointmentSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return (
            Appointment.objects.filter(patient=self.request.user)
            .select_related('patient', 'specialist', 'specialist__service', 'service', 'time_slot')
            .prefetch_related('specialist__reviews')
            .order_by('-created_at')
        )

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)

    def destroy(self, request, *args, **kwargs):
        """DELETE /api/v1/appointments/{id}/ — отмена записи пациентом (слот освобождается)."""
        appointment = self.get_object()
        if appointment.status not in ('pending', 'confirmed'):
            return Response(
                {'detail': 'Эту запись нельзя отменить.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not cancel_appointment(appointment, by_user=request.user):
            return Response(
                {'detail': 'Эту запись нельзя отменить.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)

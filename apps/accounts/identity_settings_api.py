from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import IsAdminOrSuperAdmin
from .models import IdentitySettings


class IdentitySettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = IdentitySettings
        fields = [
            'student_prefix',
            'staff_prefix',
            'admin_prefix',
            'super_admin_prefix',
            'updated_at',
        ]
        read_only_fields = ['updated_at']

    def validate(self, attrs):
        instance = self.instance or IdentitySettings.load()
        for key, value in attrs.items():
            if key.endswith('_prefix'):
                setattr(instance, key, value.upper().strip())
        try:
            instance.full_clean()
        except DjangoValidationError as exc:
            detail = getattr(exc, 'message_dict', None) or exc.messages
            raise serializers.ValidationError(detail) from exc
        return attrs


class IdentitySettingsView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]

    def get(self, request):
        instance = IdentitySettings.load()
        return Response({
            'success': True,
            'data': IdentitySettingsSerializer(instance).data,
        })

    def patch(self, request):
        instance = IdentitySettings.load()
        serializer = IdentitySettingsSerializer(
            instance,
            data=request.data,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response({
            'success': True,
            'message': 'Identity settings updated. Existing login IDs were not changed.',
            'data': serializer.data,
        }, status=status.HTTP_200_OK)

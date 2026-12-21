from django.conf import settings
from django.db import transaction
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, permissions, status, viewsets
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.accounts.permissions import IsAdminOrSuperAdmin

from .models import ContactEnquiry
from .serializers import (
    AdminContactEnquirySerializer,
    ContactReceiptSerializer,
    ContactSubmissionSerializer,
)
from .services import notify_office


class NoStoreMixin:
    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'no-store, private'
        return response


class ContactSubmissionView(NoStoreMixin, APIView):
    """Accept an enquiry from an unauthenticated visitor; never expose the inbox."""
    authentication_classes = ()
    permission_classes = (permissions.AllowAny,)
    parser_classes = (JSONParser,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = 'public_contact'

    @extend_schema(request=ContactSubmissionSerializer, responses={201: ContactReceiptSerializer, 200: ContactReceiptSerializer})
    def post(self, request):
        try:
            content_length = int(request.META.get('CONTENT_LENGTH') or 0)
        except (TypeError, ValueError):
            content_length = 0
        if content_length > 32_768:
            return Response({'detail': 'The enquiry is too large.'}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)

        serializer = ContactSubmissionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = dict(serializer.validated_data)
        request_id = values.pop('request_id')
        values.pop('privacy_accepted')
        values.pop('website')
        configured = bool(getattr(settings, 'CONTACT_NOTIFICATION_EMAIL', '').strip())
        notification_status = (
            ContactEnquiry.NotificationStatus.PENDING if configured
            else ContactEnquiry.NotificationStatus.NOT_CONFIGURED
        )

        with transaction.atomic():
            enquiry, created = ContactEnquiry.objects.get_or_create(
                request_id=request_id,
                defaults={**values, 'notification_status': notification_status},
            )
            if not created and any(getattr(enquiry, key) != value for key, value in values.items()):
                return Response(
                    {'detail': 'This submission reference was already used for a different message.'},
                    status=status.HTTP_409_CONFLICT,
                )
            if created and configured:
                transaction.on_commit(lambda pk=enquiry.pk: notify_office(pk))

        receipt = ContactReceiptSerializer({
            'success': True, 'reference': enquiry.reference, 'received_at': enquiry.created_at,
        })
        return Response(receipt.data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class AdminContactEnquiryViewSet(NoStoreMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin,
                                mixins.UpdateModelMixin, viewsets.GenericViewSet):
    """Role-protected inbox API for the future portal administration frontend."""
    permission_classes = (IsAdminOrSuperAdmin,)
    serializer_class = AdminContactEnquirySerializer
    queryset = ContactEnquiry.objects.select_related('updated_by').all()
    http_method_names = ('get', 'patch', 'head', 'options')
    filterset_fields = ('status', 'topic', 'notification_status')
    search_fields = ('reference', 'full_name', 'email', 'phone', 'subject')
    ordering_fields = ('created_at', 'updated_at', 'status')
    ordering = ('-created_at', '-id')

    def perform_update(self, serializer):
        serializer.save(updated_by=self.request.user)

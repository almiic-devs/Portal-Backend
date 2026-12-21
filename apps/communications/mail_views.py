from uuid import UUID

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from apps.audit.models import AuditAction, AuditCategory
from apps.audit.services import log_audit_event
from .mail_connections import check_connection, protocol_configured
from .mail_permissions import IsMailAdmin, IsMailManager, can_manage_mail
from .mail_serializers import MailboxSerializer, MailboxToggleSerializer, MailboxTestSerializer, MailboxGrantSerializer
from .models import SchoolMailbox, SchoolMailboxGrant


class MailTestThrottle(UserRateThrottle):
    scope = 'school_mail_connection'
    rate = '12/min'


def eligible_users():
    return get_user_model().objects.filter(
        is_active=True, is_superuser=False, roles__name='ADMIN',
    ).exclude(roles__name='SUPER_ADMIN').distinct()


def person(user):
    return {'id': str(user.pk), 'name': user.get_full_name() or str(user), 'email': user.email or '',
            'login_id': user.login_id or '', 'active': user.is_active}


def grant_data(grant):
    return {'user': person(grant.user), 'can_read': grant.can_read, 'can_send': grant.can_send}


def audit(request, mailbox, action, description, **metadata):
    log_audit_event(action=action, category=AuditCategory.SYSTEM, description=description,
                    actor=request.user, affected_object=mailbox, metadata=metadata)


class SchoolMailboxViewSet(viewsets.GenericViewSet):
    serializer_class = MailboxSerializer
    permission_classes = [IsMailAdmin]
    lookup_field = 'key'
    lookup_value_regex = '[a-z]+'
    filter_backends = []
    pagination_class = None

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'private, no-store'
        return response

    def get_queryset(self):
        if can_manage_mail(self.request.user):
            return SchoolMailbox.objects.all()
        return SchoolMailbox.objects.filter(
            enabled=True, grants__user=self.request.user,
        ).filter(Q(grants__can_read=True) | Q(grants__can_send=True)).distinct()

    def list(self, request):
        return Response({'can_manage': can_manage_mail(request.user),
                         'mailboxes': self.get_serializer(self.get_queryset(), many=True).data})

    def retrieve(self, request, **kwargs):
        return Response(self.get_serializer(self.get_object()).data)

    @action(detail=True, methods=['patch'], permission_classes=[IsMailManager])
    @transaction.atomic
    def configure(self, request, **kwargs):
        serializer = MailboxToggleSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        mailbox = get_object_or_404(SchoolMailbox.objects.select_for_update(), key=self.kwargs['key'])
        enabled = serializer.validated_data['enabled']
        if enabled and not mailbox.enabled:
            if not all(protocol_configured(mailbox, p) for p in ('imap', 'smtp')):
                raise ValidationError({'detail': 'Configure both mailbox connections on the backend first.'})
            if mailbox.imap_state != SchoolMailbox.ConnectionState.OK or mailbox.smtp_state != SchoolMailbox.ConnectionState.OK:
                raise ValidationError({'detail': 'Both connection tests must succeed before enabling the mailbox.'})
        if enabled != mailbox.enabled:
            previous = mailbox.enabled
            mailbox.enabled = enabled
            mailbox.save(update_fields=['enabled', 'updated_at'])
            audit(request, mailbox, AuditAction.UPDATE, 'School mailbox availability changed.',
                  previous_enabled=previous, enabled=enabled)
        return Response(self.get_serializer(mailbox).data)

    @action(detail=True, methods=['post'], permission_classes=[IsMailManager], throttle_classes=[MailTestThrottle])
    def test(self, request, **kwargs):
        serializer = MailboxTestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        mailbox = self.get_object()
        protocol = serializer.validated_data['protocol']
        result = check_connection(mailbox, protocol)
        with transaction.atomic():
            mailbox = SchoolMailbox.objects.select_for_update().get(pk=mailbox.pk)
            now = timezone.now()
            setattr(mailbox, f'{protocol}_state', result.state)
            setattr(mailbox, f'{protocol}_checked_at', now)
            fields = [f'{protocol}_state', f'{protocol}_checked_at', 'updated_at']
            if protocol == 'imap' and result.state == SchoolMailbox.ConnectionState.OK:
                for name in ('messages', 'unseen', 'uidvalidity', 'uidnext'):
                    field = f'inbox_{name}'
                    setattr(mailbox, field, result.inbox[name])
                    fields.append(field)
                mailbox.inbox_observed_at = now
                fields.append('inbox_observed_at')
            mailbox.save(update_fields=fields)
            audit(request, mailbox, AuditAction.OTHER, 'School mailbox connection checked.',
                  protocol=protocol, outcome=result.state)
        return Response(self.get_serializer(mailbox).data)

    @action(detail=False, methods=['get'], permission_classes=[IsMailManager], url_path='eligible-users')
    def eligible(self, request):
        search = request.query_params.get('search', '').strip()[:120]
        users = eligible_users()
        if search:
            users = users.filter(Q(first_name__icontains=search) | Q(last_name__icontains=search) |
                                 Q(email__icontains=search) | Q(login_id__icontains=search))
        return Response([person(user) for user in users.order_by('first_name', 'last_name', 'pk')[:20]])

    @action(detail=True, methods=['get'], permission_classes=[IsMailManager])
    def grants(self, request, **kwargs):
        mailbox = self.get_object()
        return Response([grant_data(grant) for grant in mailbox.grants.select_related('user')])

    @action(detail=True, methods=['put', 'delete'], permission_classes=[IsMailManager],
            url_path=r'grants/(?P<user_id>[0-9a-fA-F-]{36})')
    @transaction.atomic
    def grant(self, request, user_id=None, **kwargs):
        try:
            uid = UUID(user_id)
        except (TypeError, ValueError):
            raise ValidationError({'detail': 'Invalid user ID.'})
        mailbox = get_object_or_404(SchoolMailbox.objects.select_for_update(), key=self.kwargs['key'])
        if request.method == 'DELETE':
            grant = get_object_or_404(SchoolMailboxGrant, mailbox=mailbox, user_id=uid)
            grant.delete()
            audit(request, mailbox, AuditAction.DELETE, 'School mailbox access revoked.', user_id=str(uid))
            return Response(status=status.HTTP_204_NO_CONTENT)

        serializer = MailboxGrantSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = get_object_or_404(eligible_users(), pk=uid)
        existing = SchoolMailboxGrant.objects.filter(mailbox=mailbox, user=user).first()
        previous = {'can_read': existing.can_read, 'can_send': existing.can_send} if existing else {}
        grant, created = SchoolMailboxGrant.objects.update_or_create(
            mailbox=mailbox, user=user, defaults=serializer.validated_data,
        )
        if created or previous != serializer.validated_data:
            audit(request, mailbox, AuditAction.CREATE if created else AuditAction.UPDATE,
                  'School mailbox permissions changed.', user_id=str(uid),
                  previous=previous, permissions=dict(serializer.validated_data))
        return Response(grant_data(grant))

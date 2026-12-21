import logging
from pathlib import PurePosixPath
from uuid import UUID

from django.db import transaction
from django.db.models import Count, Prefetch, Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.http import content_disposition_header
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from apps.audit.models import AuditAction, AuditCategory
from apps.audit.services import log_audit_event
from apps.core.pagination import StandardResultsSetPagination
from .email_serializers import (
    ATTACHMENT_TYPES, MAX_ATTACHMENTS, MAX_ATTACHMENT_SIZE, MAX_TOTAL_SIZE,
    DraftCreate, DraftUpdate, RevisionInput, SchoolEmailSummary, SchoolEmailDetail,
    validate_addresses,
)
from .email_transport import Submission, submit_email
from .mail_connections import protocol_configured
from .mail_permissions import IsMailAdmin, can_manage_mail, mailbox_capabilities
from .models import SchoolMailbox, SchoolMailboxGrant, SchoolEmail, SchoolEmailAttachment

logger = logging.getLogger(__name__)
Status = SchoolEmail.Status


class Conflict(APIException):
    status_code = 409
    default_detail = 'This draft changed. Reload it before continuing.'


class MailSendThrottle(UserRateThrottle):
    scope = 'school_email_send'
    rate = '10/min'


class EmailPagination(StandardResultsSetPagination):
    page_size = 20
    max_page_size = 50


def audit(request, message, action, description, **metadata):
    log_audit_event(action=action, category=AuditCategory.SYSTEM, description=description,
                    actor=request.user, affected_object=message, metadata={'mailbox': message.mailbox.key, **metadata})


def sender_mailbox(user, key):
    mailbox = get_object_or_404(SchoolMailbox, key=key)
    if not mailbox_capabilities(user, mailbox)[1]:
        raise PermissionDenied('You do not have send access to this enabled mailbox.')
    return mailbox


def check_revision(message, revision):
    if message.revision != revision:
        raise Conflict()


class SchoolEmailViewSet(viewsets.GenericViewSet):
    serializer_class = SchoolEmailDetail
    permission_classes = [IsMailAdmin]
    pagination_class = EmailPagination
    filter_backends = []
    lookup_value_regex = r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'private, no-store'
        return response

    def get_queryset(self):
        user = self.request.user
        enabled = SchoolMailbox.objects.filter(enabled=True)
        if can_manage_mail(user):
            read = send = enabled.values('pk')
        else:
            grants = SchoolMailboxGrant.objects.filter(user=user, mailbox__enabled=True)
            read = grants.filter(can_read=True).values('mailbox_id')
            send = grants.filter(can_send=True).values('mailbox_id')
        own = Q(author=user, mailbox_id__in=send)
        history = ~Q(status=Status.DRAFT) & (Q(mailbox_id__in=read) | own)
        return (SchoolEmail.objects.filter((Q(status=Status.DRAFT) & own) | history)
                .select_related('mailbox', 'author')
                .annotate(attachment_count=Count('attachments')).order_by('-updated_at', '-pk'))

    def _detail_response(self, pk):
        records = self.get_queryset().prefetch_related(Prefetch(
            'attachments', queryset=SchoolEmailAttachment.objects.only('id', 'email_id', 'filename', 'size', 'content_type'))
        )
        return Response(self.get_serializer(get_object_or_404(records, pk=pk)).data)

    def list(self, request):
        folder = request.query_params.get('folder', 'history')
        if folder not in ('drafts', 'history'):
            raise ValidationError({'folder': 'Choose drafts or history.'})
        records = self.get_queryset()
        records = records.filter(status=Status.DRAFT) if folder == 'drafts' else records.exclude(status=Status.DRAFT)
        if mailbox := request.query_params.get('mailbox'):
            if mailbox not in SchoolMailbox.Kind.values:
                raise ValidationError({'mailbox': 'Invalid mailbox.'})
            records = records.filter(mailbox__key=mailbox)
        if search := request.query_params.get('search', '').strip()[:120]:
            records = records.filter(subject__icontains=search)
        records = records.defer('body_html', 'body_text')
        page = self.paginate_queryset(records)
        return self.get_paginated_response(SchoolEmailSummary(page, many=True).data)

    def retrieve(self, request, **kwargs):
        return self._detail_response(self.get_object().pk)

    def _owned_locked(self, request, allow_submitted=False):
        # Do not SELECT FOR UPDATE across nullable author outer joins.
        message = get_object_or_404(SchoolEmail.objects.select_for_update(), pk=self.kwargs['pk'], author=request.user)
        if not mailbox_capabilities(request.user, message.mailbox)[1]:
            raise NotFound()
        if not allow_submitted and message.status != Status.DRAFT:
            raise Conflict('Only drafts can be changed.')
        return message

    @transaction.atomic
    def create(self, request):
        serializer = DraftCreate(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = dict(serializer.validated_data)
        pk = values.pop('draft_id')
        mailbox = sender_mailbox(request.user, values.pop('mailbox'))
        message, created = SchoolEmail.objects.get_or_create(
            pk=pk, defaults={'mailbox': mailbox, 'author': request.user, **values})
        if not created:
            if message.author_id != request.user.pk or not mailbox_capabilities(request.user, message.mailbox)[1]:
                raise NotFound()
            return self._detail_response(pk)
        audit(request, message, AuditAction.CREATE, 'School email draft created.')
        response = self._detail_response(pk)
        response.status_code = 201
        return response

    @transaction.atomic
    def partial_update(self, request, **kwargs):
        message = self._owned_locked(request)
        serializer = DraftUpdate(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = dict(serializer.validated_data)
        check_revision(message, values.pop('revision'))
        message.mailbox = sender_mailbox(request.user, values.pop('mailbox'))
        for field, value in values.items():
            setattr(message, field, value)
        message.revision += 1
        message.save()
        audit(request, message, AuditAction.UPDATE, 'School email draft updated.')
        return self._detail_response(message.pk)

    @transaction.atomic
    def destroy(self, request, **kwargs):
        message = self._owned_locked(request)
        serializer = RevisionInput(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        check_revision(message, serializer.validated_data['revision'])
        audit(request, message, AuditAction.DELETE, 'School email draft deleted.')
        message.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['post'], url_path='attachments', parser_classes=[MultiPartParser])
    @transaction.atomic
    def attach(self, request, **kwargs):
        message = self._owned_locked(request)
        try:
            attachment_id = UUID(str(request.data.get('attachment_id', '')))
        except ValueError:
            raise ValidationError({'attachment_id': 'A valid attachment ID is required.'})
        existing = SchoolEmailAttachment.objects.filter(pk=attachment_id).first()
        if existing:
            if existing.email_id != message.pk:
                raise NotFound()
            return self._detail_response(message.pk)
        serializer = RevisionInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        check_revision(message, serializer.validated_data['revision'])
        files = request.FILES.getlist('file')
        if len(files) != 1:
            raise ValidationError({'file': 'Upload one attachment per request.'})
        upload = files[0]
        filename = PurePosixPath(upload.name.replace('\\', '/')).name
        content_type = ATTACHMENT_TYPES.get(PurePosixPath(filename).suffix.lower())
        if not content_type or len(filename) > 180 or any(ord(char) < 32 or ord(char) == 127 for char in filename):
            raise ValidationError({'file': 'Use PDF, DOCX, XLSX, PPTX, TXT, CSV, JPG or PNG with a valid filename.'})
        if not 0 < upload.size <= MAX_ATTACHMENT_SIZE:
            raise ValidationError({'file': 'Each attachment must be between 1 byte and 5 MB.'})
        totals = message.attachments.aggregate(total=Sum('size'), count=Count('id'))
        if totals['count'] >= MAX_ATTACHMENTS or (totals['total'] or 0) + upload.size > MAX_TOTAL_SIZE:
            raise ValidationError({'file': 'Use at most 5 attachments totaling 10 MB.'})
        data = upload.read(MAX_ATTACHMENT_SIZE + 1)
        if len(data) != upload.size or len(data) > MAX_ATTACHMENT_SIZE:
            raise ValidationError({'file': 'Invalid attachment size.'})
        SchoolEmailAttachment.objects.create(pk=attachment_id, email=message, filename=filename,
                                             content_type=content_type, size=len(data), content=data)
        message.revision += 1
        message.save(update_fields=['revision', 'updated_at'])
        audit(request, message, AuditAction.UPDATE, 'School email attachment added.')
        return self._detail_response(message.pk)

    @action(detail=True, methods=['get', 'delete'], url_path=r'attachments/(?P<attachment_id>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})')
    def attachment(self, request, attachment_id=None, **kwargs):
        if request.method == 'DELETE':
            with transaction.atomic():
                message = self._owned_locked(request)
                serializer = RevisionInput(data=request.query_params)
                serializer.is_valid(raise_exception=True)
                check_revision(message, serializer.validated_data['revision'])
                attachment = get_object_or_404(message.attachments.only('id'), pk=attachment_id)
                attachment.delete()
                message.revision += 1
                message.save(update_fields=['revision', 'updated_at'])
                audit(request, message, AuditAction.UPDATE, 'School email attachment removed.')
                return self._detail_response(message.pk)
        message = self.get_object()
        attachment = get_object_or_404(message.attachments, pk=attachment_id)
        response = HttpResponse(bytes(attachment.content), content_type='application/octet-stream')
        response['Content-Disposition'] = content_disposition_header(True, attachment.filename)
        response['X-Content-Type-Options'] = 'nosniff'
        response['Content-Security-Policy'] = 'default-src \'none\'; sandbox'
        return response

    @action(detail=True, methods=['post'], throttle_classes=[MailSendThrottle])
    def send(self, request, **kwargs):
        serializer = RevisionInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            message = self._owned_locked(request, allow_submitted=True)
            # A repeat click, lost HTTP response or concurrent call never resubmits.
            if message.status != Status.DRAFT:
                return self._detail_response(message.pk)
            check_revision(message, serializer.validated_data['revision'])
            if not protocol_configured(message.mailbox, 'smtp'):
                raise ValidationError({'detail': 'The SMTP connection is not configured for this mailbox.'})
            if not message.to or not message.subject.strip() or not message.body_text.strip():
                raise ValidationError({'detail': 'A To recipient, subject and message body are required.'})
            recipients = validate_addresses(message.to, message.cc, message.bcc)
            message.status = Status.SENDING
            message.started_at = timezone.now()
            message.revision += 1
            message.save(update_fields=['status', 'started_at', 'revision', 'updated_at'])
            audit(request, message, AuditAction.UPDATE, 'School email submission started.', recipient_count=len(recipients))

        # No transaction/row lock while SMTP is running. An interrupted worker
        # leaves SENDING, which is treated as unconfirmed and never resent.
        try:
            result = submit_email(message, list(message.attachments.all()))
        except Exception as exc:
            logger.warning('School mail submission interrupted (%s)', type(exc).__name__)
            result = Submission(Status.UNKNOWN, 'OUTCOME_UNCONFIRMED')
        with transaction.atomic():
            saved = SchoolEmail.objects.select_for_update().get(pk=message.pk)
            saved.status = result.status
            saved.result_code = result.code
            saved.accepted_count = result.accepted_count
            saved.refused_recipients = result.refused
            saved.completed_at = timezone.now()
            saved.revision += 1
            saved.save(update_fields=['status', 'result_code', 'accepted_count', 'refused_recipients',
                                      'completed_at', 'revision', 'updated_at'])
            audit(request, saved, AuditAction.UPDATE, 'School email submission completed.',
                  outcome=result.status, accepted_count=result.accepted_count, refused_count=len(result.refused))
        return self._detail_response(message.pk)

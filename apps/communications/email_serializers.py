from django.core.validators import validate_email
from rest_framework import serializers
from django.core.exceptions import ValidationError as DjangoValidationError

from .email_content import clean_email_html
from .models import SchoolEmail, SchoolEmailAttachment, SchoolMailbox

MAX_RECIPIENTS = 20
MAX_ATTACHMENT_SIZE = 5 * 1024 * 1024
MAX_TOTAL_SIZE = 10 * 1024 * 1024
MAX_ATTACHMENTS = 5

ATTACHMENT_TYPES = {
    '.pdf': 'application/pdf',
    '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    '.pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    '.txt': 'text/plain',
    '.csv': 'text/csv',
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
}


def validate_addresses(to, cc, bcc):
    recipients = to + cc + bcc
    if len(recipients) > MAX_RECIPIENTS:
        raise serializers.ValidationError(f'Use at most {MAX_RECIPIENTS} recipients per email.')
    if len(set(address.casefold() for address in recipients)) != len(recipients):
        raise serializers.ValidationError('Remove duplicate addresses across To, Cc and Bcc.')
    return recipients


class RecipientField(serializers.CharField):
    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        try:
            validate_email(value)
            # No display names, control characters or SMTPUTF8 addresses.
            if not value.isascii() or any(ord(char) < 33 or ord(char) == 127 for char in value):
                raise DjangoValidationError('Invalid email address.')
        except DjangoValidationError:
            raise serializers.ValidationError('Enter valid email addresses without display names.')
        return value


class DraftFields(serializers.Serializer):
    mailbox = serializers.ChoiceField(choices=SchoolMailbox.Kind.values)
    to = serializers.ListField(child=RecipientField(max_length=254), max_length=MAX_RECIPIENTS, required=False, default=list)
    cc = serializers.ListField(child=RecipientField(max_length=254), max_length=MAX_RECIPIENTS, required=False, default=list)
    bcc = serializers.ListField(child=RecipientField(max_length=254), max_length=MAX_RECIPIENTS, required=False, default=list)
    subject = serializers.CharField(max_length=250, allow_blank=True, required=False, default='')
    body_html = serializers.CharField(max_length=100000, allow_blank=True, trim_whitespace=False, required=False, default='')

    def validate_subject(self, value):
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise serializers.ValidationError('Subject must be a single line.')
        return value

    def validate(self, attrs):
        validate_addresses(attrs['to'], attrs['cc'], attrs['bcc'])
        try:
            attrs['body_html'], attrs['body_text'] = clean_email_html(attrs['body_html'])
        except (AssertionError, ValueError):
            raise serializers.ValidationError({'body_html': 'Invalid formatted message.'})
        return attrs


class DraftCreate(DraftFields):
    draft_id = serializers.UUIDField()


class DraftUpdate(DraftFields):
    revision = serializers.IntegerField(min_value=1)


class RevisionInput(serializers.Serializer):
    revision = serializers.IntegerField(min_value=1)


class MailAttachmentSerializer(serializers.ModelSerializer):
    class Meta:
        model = SchoolEmailAttachment
        fields = ['id', 'filename', 'size', 'content_type']


class SchoolEmailSummary(serializers.ModelSerializer):
    mailbox = serializers.CharField(source='mailbox.key')
    sender = serializers.CharField(source='mailbox.address')
    author_name = serializers.SerializerMethodField()
    attachment_count = serializers.IntegerField()

    def get_author_name(self, obj):
        return (obj.author.get_full_name() or obj.author.login_id or 'Administrator') if obj.author else 'Former administrator'

    class Meta:
        model = SchoolEmail
        fields = ['id', 'mailbox', 'sender', 'author_name', 'to', 'subject', 'status', 'revision',
                  'created_at', 'updated_at', 'started_at', 'completed_at', 'accepted_count',
                  'result_code', 'attachment_count']


class SchoolEmailDetail(SchoolEmailSummary):
    attachments = MailAttachmentSerializer(many=True, read_only=True)

    class Meta(SchoolEmailSummary.Meta):
        fields = SchoolEmailSummary.Meta.fields + ['cc', 'bcc', 'body_html', 'body_text', 'refused_recipients', 'attachments']

from rest_framework import serializers

from .mail_connections import protocol_configured
from .mail_permissions import mailbox_capabilities, can_manage_mail
from .models import SchoolMailbox


class MailboxSerializer(serializers.ModelSerializer):
    address = serializers.CharField(read_only=True)
    label = serializers.CharField(source='get_key_display', read_only=True)
    can_read = serializers.SerializerMethodField()
    can_send = serializers.SerializerMethodField()
    imap_configured = serializers.SerializerMethodField()
    smtp_configured = serializers.SerializerMethodField()

    class Meta:
        model = SchoolMailbox
        fields = ('key', 'address', 'label', 'enabled', 'can_read', 'can_send', 'imap_configured',
                  'smtp_configured', 'imap_state', 'smtp_state', 'imap_checked_at', 'smtp_checked_at',
                  'inbox_messages', 'inbox_unseen', 'inbox_uidvalidity', 'inbox_uidnext', 'inbox_observed_at')
        read_only_fields = fields

    def get_can_read(self, obj):
        return mailbox_capabilities(self.context['request'].user, obj)[0]

    def get_can_send(self, obj):
        return mailbox_capabilities(self.context['request'].user, obj)[1]

    def get_imap_configured(self, obj):
        return protocol_configured(obj, 'imap')

    def get_smtp_configured(self, obj):
        return protocol_configured(obj, 'smtp')

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not can_manage_mail(self.context['request'].user):
            if not data['can_read']:
                for key in ('imap_configured', 'imap_state', 'imap_checked_at', 'inbox_messages', 'inbox_unseen',
                            'inbox_uidvalidity', 'inbox_uidnext', 'inbox_observed_at'):
                    data[key] = None
            if not data['can_send']:
                for key in ('smtp_configured', 'smtp_state', 'smtp_checked_at'):
                    data[key] = None
        return data


class MailboxToggleSerializer(serializers.Serializer):
    enabled = serializers.BooleanField()


class MailboxTestSerializer(serializers.Serializer):
    protocol = serializers.ChoiceField(choices=('imap', 'smtp'))


class MailboxGrantSerializer(serializers.Serializer):
    can_read = serializers.BooleanField()
    can_send = serializers.BooleanField()

    def validate(self, attrs):
        if not (attrs['can_read'] or attrs['can_send']):
            raise serializers.ValidationError('Choose at least one permission, or revoke access.')
        return attrs

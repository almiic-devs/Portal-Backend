from rest_framework import serializers
from django.utils import timezone
from .models import Notification, PushSubscription, NotificationPreference, NotificationCategory


class NotificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Notification
        fields = ['id', 'event_type', 'category', 'title', 'message', 'target_url', 'payload', 'read_at', 'created_at']
        read_only_fields = fields


class PushSubscriptionSerializer(serializers.ModelSerializer):
    class Meta:
        model = PushSubscription
        fields = ['id', 'endpoint', 'p256dh', 'auth', 'user_agent', 'is_active', 'created_at', 'updated_at']
        read_only_fields = ['id', 'is_active', 'created_at', 'updated_at']

    def validate_endpoint(self, value):
        if not value.startswith('https://'):
            raise serializers.ValidationError('A secure HTTPS push endpoint is required.')
        return value


class NotificationPreferenceSerializer(serializers.ModelSerializer):
    class Meta:
        model = NotificationPreference
        fields = ['category', 'in_app_enabled', 'push_enabled']


class PreferenceUpdateSerializer(serializers.Serializer):
    preferences = serializers.ListField(child=serializers.DictField(), allow_empty=True)

    def validate_preferences(self, rows):
        allowed = {choice for choice, _ in NotificationCategory.choices}
        seen = set()
        for row in rows:
            category = row.get('category')
            if (category not in allowed or category in seen
                    or not isinstance(row.get('in_app_enabled'), bool)
                    or not isinstance(row.get('push_enabled'), bool)):
                raise serializers.ValidationError('Each category must be unique and contain a boolean enabled value.')
            seen.add(category)
        return rows


class NotificationBroadcastChannelsSerializer(serializers.Serializer):
    in_app = serializers.BooleanField(default=True)
    web_push = serializers.BooleanField(default=True)

    def validate(self, attrs):
        if not attrs.get('in_app') and not attrs.get('web_push'):
            raise serializers.ValidationError('Select at least one delivery channel.')
        return attrs


class StudentNotificationSelectionSerializer(serializers.Serializer):
    session_id = serializers.UUIDField()
    student_ids = serializers.ListField(child=serializers.UUIDField(), min_length=1, max_length=1000)

    def validate_student_ids(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError('A student may only be selected once in a notification campaign.')
        return value


class NotificationBroadcastCreateSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=160, trim_whitespace=True)
    message = serializers.CharField(max_length=600, trim_whitespace=True)
    category = serializers.ChoiceField(choices=NotificationCategory.choices)
    target_url = serializers.CharField(max_length=500, required=False, allow_blank=True, default='')
    audience_mode = serializers.ChoiceField(choices=['GROUPS', 'STUDENT_SELECTION'], default='GROUPS')
    audience = serializers.ListField(
        child=serializers.ChoiceField(choices=['ALL', 'STUDENT', 'PARENT', 'STAFF', 'ADMIN']),
        allow_empty=False,
    )
    student_selection = StudentNotificationSelectionSerializer(required=False)
    channels = NotificationBroadcastChannelsSerializer()

    def validate_title(self, value):
        if not value.strip():
            raise serializers.ValidationError('Enter a notification title.')
        return value.strip()

    def validate_message(self, value):
        if not value.strip():
            raise serializers.ValidationError('Enter a notification message.')
        return value.strip()

    def validate_target_url(self, value):
        value = (value or '').strip()
        if value and (not value.startswith('/') or value.startswith('//') or '\\' in value or '\n' in value):
            raise serializers.ValidationError('Use an internal portal path beginning with /, not an external URL.')
        return value

    def validate_audience(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError('Choose each audience group only once.')
        if 'ALL' in value and len(value) > 1:
            raise serializers.ValidationError('Choose Everyone or individual audience groups, not both.')
        return value

    def validate(self, attrs):
        mode = attrs.get('audience_mode', 'GROUPS')
        selection = attrs.get('student_selection')
        audience = attrs.get('audience') or []
        if mode == 'STUDENT_SELECTION':
            if not selection:
                raise serializers.ValidationError({'student_selection': 'Select an academic session and at least one student.'})
            if audience != ['STUDENT']:
                raise serializers.ValidationError({'audience': 'Selected-student campaigns must use the STUDENT audience marker.'})
        elif selection is not None:
            raise serializers.ValidationError({'student_selection': 'Student selection is only allowed in STUDENT_SELECTION mode.'})
        return attrs


class PortalAnnouncementCreateSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=160)
    message = serializers.CharField(max_length=3000)
    subtitle = serializers.CharField(max_length=240, required=False, allow_blank=True, default='')
    banner_type = serializers.ChoiceField(choices=['INFO', 'IMPORTANT', 'URGENT', 'CELEBRATION'], default='INFO')
    template_style = serializers.ChoiceField(choices=['ILLUSTRATED', 'PHOTO', 'CLASSIC', 'MINIMAL'], default='ILLUSTRATED')
    background_color = serializers.RegexField(r'^#[0-9A-Fa-f]{6}$', required=False, default='#123C68')
    foreground_color = serializers.RegexField(r'^#[0-9A-Fa-f]{6}$', required=False, default='#FFFFFF')
    cover_image = serializers.ImageField(required=False, allow_null=True)
    attachment = serializers.FileField(required=False, allow_null=True)
    audience_mode = serializers.ChoiceField(choices=['GROUPS', 'STUDENT_SELECTION'], default='GROUPS')
    audience = serializers.ListField(child=serializers.ChoiceField(choices=['ALL', 'STUDENT', 'PARENT', 'STAFF', 'ADMIN']), required=False, default=list)
    student_selection = StudentNotificationSelectionSerializer(required=False)
    include_linked_parents = serializers.BooleanField(default=True)
    target_url = serializers.CharField(max_length=500, required=False, allow_blank=True, default='')
    action_label = serializers.CharField(max_length=40, required=False, allow_blank=True, default='')
    dismissal_policy = serializers.ChoiceField(choices=['DISMISS_ONCE', 'REMIND_LATER', 'ACKNOWLEDGEMENT'], default='DISMISS_ONCE')
    remind_after_hours = serializers.IntegerField(min_value=1, max_value=168, required=False, default=24)
    notification_channels = serializers.DictField(child=serializers.BooleanField(), required=False, default=dict)
    starts_at = serializers.DateTimeField(required=False, default=timezone.now)
    expires_at = serializers.DateTimeField(required=False, allow_null=True, default=None)
    status = serializers.ChoiceField(choices=['DRAFT', 'PUBLISHED'], default='PUBLISHED')

    def validate_cover_image(self, value):
        if value and value.size > 8 * 1024 * 1024:
            raise serializers.ValidationError('Cover images must be 8 MB or smaller.')
        return value

    def validate_attachment(self, value):
        if value:
            if value.size > 25 * 1024 * 1024:
                raise serializers.ValidationError('Attachments must be 25 MB or smaller.')
            content_type = getattr(value, 'content_type', '') or ''
            extension = (value.name.rsplit('.', 1)[-1] if '.' in value.name else '').lower()
            allowed_extensions = {'pdf', 'mp4', 'webm'}
            allowed_types = {'application/pdf', 'video/mp4', 'video/webm', 'application/octet-stream'}
            if extension not in allowed_extensions or (content_type and content_type not in allowed_types):
                raise serializers.ValidationError('Only PDF, MP4 and WebM attachments are supported.')
        return value

    def to_internal_value(self, data):
        # Multipart form submissions encode nested values as JSON strings.
        # IMPORTANT: QueryDict.copy() remains a QueryDict; assigning a Python
        # list to it coerces the list to its repr (e.g. "['STUDENT']"). DRF
        # then treats that entire repr as one ChoiceField value. Convert to a
        # normal dict before assigning decoded JSON so arrays remain arrays.
        import json

        if hasattr(data, 'keys') and hasattr(data, 'get'):
            mutable = {key: data.get(key) for key in data.keys()}
        else:
            mutable = dict(data)

        try:
            audience_value = mutable.get('audience')
            if isinstance(audience_value, str):
                mutable['audience'] = json.loads(audience_value)
            elif audience_value is None:
                mutable['audience'] = []

            selection_value = mutable.get('student_selection')
            if isinstance(selection_value, str):
                mutable['student_selection'] = json.loads(selection_value)

            channels_value = mutable.get('notification_channels')
            if isinstance(channels_value, str):
                mutable['notification_channels'] = json.loads(channels_value)
        except (TypeError, ValueError):
            raise serializers.ValidationError({'detail': 'Invalid audience selection data.'})

        return super().to_internal_value(mutable)

    def validate(self, attrs):
        if not attrs['title'].strip() or not attrs['message'].strip():
            raise serializers.ValidationError('A title and message are required.')
        url = attrs.get('target_url', '').strip()
        if url and (not url.startswith('/') or url.startswith('//') or '\\' in url or '\n' in url):
            raise serializers.ValidationError({'target_url': 'Use an internal portal path beginning with /. External URLs are not accepted.'})
        if attrs.get('expires_at') and attrs['expires_at'] <= attrs['starts_at']:
            raise serializers.ValidationError({'expires_at': 'Expiry must be later than the publication start.'})
        if attrs['audience_mode'] == 'STUDENT_SELECTION' and not attrs.get('student_selection'):
            raise serializers.ValidationError({'student_selection': 'Select an academic session and at least one student.'})
        if attrs['audience_mode'] == 'GROUPS':
            audience = attrs.get('audience') or []
            if not audience or len(audience) != len(set(audience)) or ('ALL' in audience and len(audience) > 1):
                raise serializers.ValidationError({'audience': 'Choose Everyone or one or more unique audience groups.'})
        channels = attrs.get('notification_channels') or {}
        if set(channels) - {'in_app', 'web_push'}:
            raise serializers.ValidationError({'notification_channels': 'Only in_app and web_push channels are supported.'})
        attrs['notification_channels'] = {
            'in_app': bool(channels.get('in_app', False)),
            'web_push': bool(channels.get('web_push', False)),
        }
        return attrs

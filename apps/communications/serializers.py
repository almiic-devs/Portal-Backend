from rest_framework import serializers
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

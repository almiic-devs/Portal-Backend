import re

from rest_framework import serializers

from .models import ContactEnquiry


class ContactSubmissionSerializer(serializers.Serializer):
    request_id = serializers.UUIDField()
    full_name = serializers.CharField(min_length=2, max_length=120)
    email = serializers.EmailField(max_length=254)
    phone = serializers.CharField(max_length=30, required=False, allow_blank=True, default='')
    topic = serializers.ChoiceField(choices=ContactEnquiry.Topic.choices)
    subject = serializers.CharField(min_length=2, max_length=160)
    message = serializers.CharField(min_length=10, max_length=4000)
    privacy_accepted = serializers.BooleanField()
    website = serializers.CharField(max_length=200, required=False, allow_blank=True, default='', write_only=True)

    def validate_phone(self, value):
        if value and (
            not re.fullmatch(r'\+?[0-9][0-9().\s-]*', value)
            or not 7 <= len(re.sub(r'\D', '', value)) <= 15
        ):
            raise serializers.ValidationError('Enter a valid phone number or leave this field blank.')
        return value

    def validate_privacy_accepted(self, value):
        if not value:
            raise serializers.ValidationError('Please accept the enquiry privacy notice.')
        return value

    def validate_website(self, value):
        if value:
            raise serializers.ValidationError('This submission could not be accepted.')
        return value


class ContactReceiptSerializer(serializers.Serializer):
    success = serializers.BooleanField()
    reference = serializers.CharField()
    received_at = serializers.DateTimeField()


class AdminContactEnquirySerializer(serializers.ModelSerializer):
    class Meta:
        model = ContactEnquiry
        fields = (
            'id', 'reference', 'full_name', 'email', 'phone', 'topic', 'subject',
            'message', 'consent_at', 'status', 'internal_notes', 'updated_by',
            'notification_status', 'notified_at', 'created_at', 'updated_at',
        )
        read_only_fields = tuple(field for field in fields if field not in ('status', 'internal_notes'))

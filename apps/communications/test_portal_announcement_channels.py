from django.http import QueryDict
from django.test import SimpleTestCase
from .serializers import PortalAnnouncementCreateSerializer


class PortalAnnouncementChannelSerializerTests(SimpleTestCase):
    def test_multipart_audience_and_notification_channels_are_decoded_as_json(self):
        data = QueryDict('', mutable=True)
        data['title'] = 'JSS2 Parents Meeting'
        data['message'] = 'Please attend the school meeting.'
        data['banner_type'] = 'IMPORTANT'
        data['audience_mode'] = 'GROUPS'
        data['audience'] = '["STUDENT"]'
        data['notification_channels'] = '{"in_app": true, "web_push": false}'

        serializer = PortalAnnouncementCreateSerializer(data=data)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data['audience'], ['STUDENT'])
        self.assertEqual(
            serializer.validated_data['notification_channels'],
            {'in_app': True, 'web_push': False},
        )

    def test_portal_only_announcement_can_disable_secondary_channels(self):
        data = {
            'title': 'Portal-only notice',
            'message': 'This appears in the portal only.',
            'banner_type': 'INFO',
            'audience_mode': 'GROUPS',
            'audience': ['ALL'],
            'notification_channels': {'in_app': False, 'web_push': False},
        }
        serializer = PortalAnnouncementCreateSerializer(data=data)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(
            serializer.validated_data['notification_channels'],
            {'in_app': False, 'web_push': False},
        )

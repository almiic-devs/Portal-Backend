import uuid
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase

from apps.accounts.models import Role, UserRole

from .models import ContactEnquiry

SUBMIT = '/api/v1/website/contact/'
INBOX = '/api/v1/website/admin/enquiries/'


def payload(**changes):
    return {
        'request_id': str(uuid.uuid4()),
        'full_name': 'Example Visitor',
        'email': 'visitor@example.test',
        'phone': '+234 800 000 0000',
        'topic': 'ADMISSIONS',
        'subject': 'Admission enquiry',
        'message': 'I would like to learn about the admission process.',
        'privacy_accepted': True,
        'website': '',
        **changes,
    }


@override_settings(CONTACT_NOTIFICATION_EMAIL='')
class ContactEnquiryTests(APITestCase):
    def setUp(self):
        cache.clear()

    def test_public_submission_stores_message_without_exposing_private_details(self):
        data = payload(phone='')
        response = self.client.post(SUBMIT, data, format='json')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(set(response.data), {'success', 'reference', 'received_at'})
        self.assertTrue(response.data['reference'].startswith('ENQ-'))
        self.assertIn('no-store', response['Cache-Control'])
        enquiry = ContactEnquiry.objects.get()
        self.assertEqual(enquiry.email, data['email'])
        self.assertEqual(enquiry.message, data['message'])
        self.assertEqual(enquiry.reference, response.data['reference'])
        self.assertEqual(enquiry.status, 'NEW')
        self.assertEqual(enquiry.notification_status, 'NOT_CONFIGURED')
        self.assertIsNotNone(enquiry.consent_at)
        self.assertEqual(self.client.get(SUBMIT).status_code, 405)

    def test_retry_same_payload_returns_original_receipt_and_no_duplicate(self):
        data = payload()
        first = self.client.post(SUBMIT, data, format='json')
        second = self.client.post(SUBMIT, data, format='json')
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.data, second.data)
        self.assertEqual(ContactEnquiry.objects.count(), 1)
        changed = self.client.post(SUBMIT, {**data, 'message': 'Different message here'}, format='json')
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(ContactEnquiry.objects.count(), 1)

    def test_validation_rejects_invalid_and_honeypot_submissions(self):
        for changes in [
            {'email': 'invalid'}, {'full_name': ' '}, {'phone': 'invalid'},
            {'message': 'tiny'}, {'topic': 'not-a-topic'}, {'privacy_accepted': False},
            {'website': 'https://spam.example'}, {'message': 'a' * 4001},
        ]:
            with self.subTest(changes=changes):
                self.assertEqual(self.client.post(SUBMIT, payload(**changes), format='json').status_code, 400)
        self.assertEqual(ContactEnquiry.objects.count(), 0)

    def test_throttle_rejects_excessive_requests(self):
        for _ in range(10):
            self.assertEqual(self.client.post(SUBMIT, payload(), format='json').status_code, 201)
        response = self.client.post(SUBMIT, payload(), format='json')
        self.assertEqual(response.status_code, 429)
        self.assertEqual(ContactEnquiry.objects.count(), 10)

    @override_settings(CONTACT_NOTIFICATION_EMAIL='school@example.test', DEFAULT_FROM_EMAIL='website@example.test')
    def test_configured_office_email_is_sent_after_commit_only_once(self):
        data = payload()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(SUBMIT, data, format='json')
        self.assertEqual(response.status_code, 201)
        enquiry = ContactEnquiry.objects.get()
        self.assertEqual(enquiry.notification_status, 'SENT')
        self.assertIsNotNone(enquiry.notified_at)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['school@example.test'])
        self.assertIn(enquiry.reference, mail.outbox[0].body)
        self.assertNotIn(enquiry.message, mail.outbox[0].body)
        self.assertNotIn(enquiry.email, mail.outbox[0].body)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(SUBMIT, data, format='json').status_code, 200)
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(CONTACT_NOTIFICATION_EMAIL='school@example.test')
    def test_mail_failure_does_not_lose_or_duplicate_enquiry(self):
        with patch('apps.public_website.services.send_mail', side_effect=OSError('SMTP unavailable')), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(SUBMIT, payload(), format='json')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(ContactEnquiry.objects.get().notification_status, 'FAILED')

    def test_admin_inbox_authorization_and_limited_updates(self):
        self.assertEqual(self.client.post(SUBMIT, payload(), format='json').status_code, 201)
        enquiry = ContactEnquiry.objects.get()
        detail = f'{INBOX}{enquiry.pk}/'
        self.assertIn(self.client.get(INBOX).status_code, (401, 403))
        self.assertIn(self.client.get(detail).status_code, (401, 403))

        user_model = get_user_model()
        student = user_model.objects.create_user(login_id='CONTACT-TEST-STUDENT', password='test-password')
        role, _ = Role.objects.get_or_create(name='STUDENT')
        UserRole.objects.create(user=student, role=role)
        self.client.force_authenticate(student)
        self.assertEqual(self.client.get(INBOX).status_code, 403)
        self.assertEqual(self.client.patch(detail, {'status': 'RESOLVED'}, format='json').status_code, 403)

        manager = user_model.objects.create_user(login_id='CONTACT-TEST-ADMIN', password='test-password')
        role, _ = Role.objects.get_or_create(name='ADMIN')
        UserRole.objects.create(user=manager, role=role)
        self.client.force_authenticate(manager)
        response = self.client.get(INBOX, {'status': 'NEW', 'search': enquiry.reference})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(self.client.get(detail).data['message'], enquiry.message)
        patch_response = self.client.patch(detail, {'status': 'RESOLVED', 'internal_notes': 'Replied manually.', 'message': 'Tampered'}, format='json')
        self.assertEqual(patch_response.status_code, 200)
        enquiry.refresh_from_db()
        self.assertEqual(enquiry.status, 'RESOLVED')
        self.assertNotEqual(enquiry.message, 'Tampered')
        self.assertEqual(enquiry.updated_by, manager)
        self.assertEqual(self.client.delete(detail).status_code, 405)
        self.assertEqual(self.client.post(INBOX, payload(), format='json').status_code, 405)
        self.assertIn(ContactEnquiry, admin.site._registry)

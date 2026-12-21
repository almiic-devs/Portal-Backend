from email import policy
from email.parser import BytesParser
import smtplib
import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts.models import Role
from apps.audit.models import AuditLog
from .email_content import clean_email_html
from .email_transport import build_message, submit_email, Submission
from .models import SchoolMailbox, SchoolMailboxGrant, SchoolEmail, SchoolEmailAttachment

User = get_user_model()
BASE = '/api/v1/communications/email-messages/'
Status = SchoolEmail.Status
CONFIG = dict(SCHOOL_MAIL_SMTP_HOST='mail.example.invalid', SCHOOL_MAIL_SMTP_PORT=465,
              SCHOOL_MAIL_PASSWORDS={'info': 'fake-not-real-password', 'admission': 'another-fake'})


@override_settings(**CONFIG)
class EmailAPITests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.manager = User.objects.create_user(login_id='MAIL2/SUPER', password='test-pass', is_superuser=True)
        cls.writer = User.objects.create_user(login_id='MAIL2/WRITER', password='test-pass')
        cls.reader = User.objects.create_user(login_id='MAIL2/READER', password='test-pass')
        cls.other = User.objects.create_user(login_id='MAIL2/OTHER', password='test-pass')
        cls.student = User.objects.create_user(login_id='MAIL2/STUDENT', password='test-pass')
        admin = Role.objects.get_or_create(name='ADMIN')[0]
        for user in (cls.writer, cls.reader, cls.other):
            user.roles.add(admin)
        cls.student.roles.add(Role.objects.get_or_create(name='STUDENT')[0])
        cls.info = SchoolMailbox.objects.get(key='info')
        cls.info.enabled = True
        cls.info.save()
        SchoolMailboxGrant.objects.create(mailbox=cls.info, user=cls.writer, can_send=True)
        SchoolMailboxGrant.objects.create(mailbox=cls.info, user=cls.reader, can_read=True)

    def setUp(self):
        cache.clear()
        self.client.force_authenticate(self.writer)

    def payload(self, **extra):
        value = dict(draft_id=str(uuid.uuid4()), mailbox='info', to=['parent@example.invalid'],
                     cc=[], bcc=['hidden@example.invalid'], subject='School letter', body_html='<p>Hello <b>parent</b>.</p>')
        value.update(extra)
        return value

    def draft(self, **extra):
        response = self.client.post(BASE, self.payload(**extra), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def send(self, draft):
        return self.client.post(f'{BASE}{draft["id"]}/send/', {'revision': draft['revision']}, format='json')

    def attachment(self, draft, filename='letter.pdf', data=b'%PDF-test', attachment_id=None):
        return self.client.post(f'{BASE}{draft["id"]}/attachments/', {
            'revision': draft['revision'], 'attachment_id': str(attachment_id or uuid.uuid4()),
            'file': SimpleUploadedFile(filename, data),
        }, format='multipart')

    def test_authorization(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(BASE).status_code, 401)
        self.client.force_authenticate(self.student)
        self.assertEqual(self.client.get(BASE).status_code, 403)
        for user in (self.reader, self.other):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.post(BASE, self.payload(), format='json').status_code, 403)
        self.client.force_authenticate(self.writer)
        self.assertEqual(self.client.post(BASE, self.payload(mailbox='admission'), format='json').status_code, 403)

    def test_jwt_and_draft_idempotent(self):
        self.client.force_authenticate(None)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.writer).access_token}')
        payload = self.payload()
        r = self.client.post(BASE, payload, format='json')
        self.assertEqual(r.status_code, 201)
        self.assertEqual(self.client.post(BASE, payload, format='json').data['id'], r.data['id'])
        self.assertEqual(SchoolEmail.objects.count(), 1)
        self.assertIn('no-store', r.headers['Cache-Control'])

    def test_private_drafts_and_isolated_history(self):
        draft = self.draft()
        self.client.force_authenticate(self.reader)
        self.assertEqual(self.client.get(f'{BASE}{draft["id"]}/').status_code, 404)
        self.assertEqual(self.client.get(BASE+'?folder=drafts').data['count'], 0)
        self.client.force_authenticate(self.writer)
        with patch('apps.communications.email_views.submit_email', return_value=Submission(Status.ACCEPTED, 'ACCEPTED', 2)):
            self.assertEqual(self.send(draft).data['status'], Status.ACCEPTED)
        self.client.force_authenticate(self.reader)
        self.assertEqual(self.client.get(f'{BASE}{draft["id"]}/').status_code, 200)
        self.assertEqual(self.client.get(BASE+'?folder=history').data['count'], 1)
        self.assertEqual(self.send(draft).status_code, 404)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(f'{BASE}{draft["id"]}/').status_code, 404)

    def test_disable_and_revocation(self):
        draft = self.draft()
        SchoolMailbox.objects.filter(pk=self.info.pk).update(enabled=False)
        self.assertEqual(self.send(draft).status_code, 404)
        SchoolMailbox.objects.filter(pk=self.info.pk).update(enabled=True)
        SchoolMailboxGrant.objects.filter(user=self.writer, mailbox=self.info).delete()
        self.assertEqual(self.client.get(f'{BASE}{draft["id"]}/').status_code, 404)
        self.assertEqual(self.send(draft).status_code, 404)

    def test_optimistic_revision_and_delete(self):
        draft = self.draft()
        data = self.payload(subject='Edited')
        data.pop('draft_id')
        data['revision'] = draft['revision']
        url = f'{BASE}{draft["id"]}/'
        updated = self.client.patch(url, data, format='json')
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertEqual(updated.data['subject'], 'Edited')
        self.assertEqual(self.client.patch(url, data, format='json').status_code, 409)
        self.assertEqual(self.client.delete(url+f'?revision={draft["revision"]}').status_code, 409)
        self.assertEqual(self.client.delete(url+f'?revision={updated.data["revision"]}').status_code, 204)

    def test_invalid_recipients_and_empty_draft_send(self):
        for change in ({'to':['bad-address']}, {'to':['a@example.com'], 'bcc':['A@example.com']},
                       {'subject':'test\r\nBcc:a@example.com'}, {'to':[f'x{i}@example.com' for i in range(21)]}):
            self.assertEqual(self.client.post(BASE, self.payload(**change), format='json').status_code, 400)
        draft = self.draft(to=[], subject='', body_html='<p><br></p>')
        self.assertEqual(self.send(draft).status_code, 400)

    def test_html_sanitized_and_no_audit_body(self):
        draft = self.draft(body_html='<p onclick="alert(1)">Secret body <b>bold</b><img src=x onerror=alert(1)><script>alert(1)</script></p>')
        self.assertEqual(draft['body_html'], '<p>Secret body <b>bold</b></p>')
        self.assertNotIn('Secret body', str(list(AuditLog.objects.values('description','metadata','new_values'))))

    def test_attachment_upload_download_remove(self):
        draft = self.draft()
        upload_id = uuid.uuid4()
        resp = self.attachment(draft, attachment_id=upload_id)
        self.assertEqual(resp.status_code, 200, resp.data)
        updated = resp.data
        self.assertEqual(updated['attachment_count'], 1)
        self.assertEqual(self.attachment(draft, attachment_id=upload_id).data['attachment_count'], 1)
        attachment_url = f'{BASE}{draft["id"]}/attachments/{updated["attachments"][0]["id"]}/'
        download = self.client.get(attachment_url)
        self.assertEqual(download.content, b'%PDF-test')
        self.assertIn('attachment', download.headers['Content-Disposition'])
        self.assertEqual(download.headers['Content-Type'], 'application/octet-stream')
        self.client.force_authenticate(self.reader)
        self.assertEqual(self.client.get(attachment_url).status_code, 404)
        self.client.force_authenticate(self.writer)
        response = self.client.delete(attachment_url+f'?revision={updated["revision"]}')
        self.assertEqual(response.data['attachment_count'], 0)
        self.assertEqual(self.client.get(attachment_url).status_code, 404)

    def test_attachment_limits(self):
        draft = self.draft()
        self.assertEqual(self.attachment(draft, 'malicious.html').status_code, 400)
        self.assertEqual(self.attachment(draft, 'large.pdf', b'x'*(5*1024*1024+1)).status_code, 400)
        for index in range(5):
            draft = self.attachment(draft, f'file{index}.pdf').data
        self.assertEqual(self.attachment(draft).status_code, 400)

    def test_send_is_single_submission_and_immutable(self):
        draft = self.draft()
        with patch('apps.communications.email_views.submit_email', return_value=Submission(Status.ACCEPTED, 'ACCEPTED', 2)) as send:
            first = self.send(draft)
            self.assertEqual(first.status_code, 200, first.data)
            self.assertEqual(first.data['accepted_count'], 2)
            self.assertEqual(self.send(draft).data['status'], Status.ACCEPTED)
            send.assert_called_once()
        self.assertEqual(self.client.delete(f'{BASE}{draft["id"]}/?revision={first.data["revision"]}').status_code, 409)
        self.assertEqual(self.attachment(first.data).status_code, 409)
        self.assertEqual(AuditLog.objects.filter(description='School email submission completed.').count(), 1)

    def test_pending_and_unknown_not_retried(self):
        draft = self.draft()
        SchoolEmail.objects.filter(pk=draft['id']).update(status=Status.SENDING)
        with patch('apps.communications.email_views.submit_email') as send:
            self.assertEqual(self.send(draft).data['status'], Status.SENDING)
            send.assert_not_called()
        second = self.draft()
        with patch('apps.communications.email_views.submit_email', side_effect=RuntimeError('private')) as send:
            self.assertEqual(self.send(second).data['status'], Status.UNKNOWN)
            self.assertEqual(self.send(second).data['status'], Status.UNKNOWN)
            send.assert_called_once()

    def test_partial_outcome_and_history_summary(self):
        draft = self.draft()
        with patch('apps.communications.email_views.submit_email', return_value=Submission(Status.PARTIAL, 'RECIPIENTS_REFUSED', 1, ['hidden@example.invalid'])):
            response = self.send(draft)
            self.assertEqual(response.data['refused_recipients'], ['hidden@example.invalid'])
        listed = self.client.get(BASE+'?folder=history').data['results'][0]
        self.assertEqual(listed['status'], Status.PARTIAL)
        self.assertNotIn('body_html', listed)
        self.assertNotIn('bcc', listed)


@override_settings(**CONFIG)
class TransportTests(TestCase):
    def setUp(self):
        self.message = SchoolEmail.objects.create(mailbox=SchoolMailbox.objects.get(key='info'),
            to=['to@example.invalid'], cc=['cc@example.invalid'], bcc=['bcc@example.invalid'],
            subject='School letter', body_text='Hello', body_html='<b>Hello</b>')
        self.file = SchoolEmailAttachment.objects.create(email=self.message, filename='letter.pdf',
            size=9, content=b'%PDF-test', content_type='application/pdf')

    def test_mime_bcc_and_attachment(self):
        message = BytesParser(policy=policy.default).parsebytes(build_message(self.message, [self.file]).as_bytes())
        self.assertIsNone(message['Bcc'])
        self.assertEqual(message['From'], 'info@almawrid.com.ng')
        self.assertEqual(message['Cc'], 'cc@example.invalid')
        self.assertEqual(list(message.iter_attachments())[0].get_payload(decode=True), b'%PDF-test')

    @patch('apps.communications.email_transport.smtplib.SMTP_SSL')
    def test_ssl_submit_envelope_and_no_bcc(self, factory):
        factory.return_value.send_message.return_value = {}
        result = submit_email(self.message, [self.file])
        self.assertEqual(result.status, Status.ACCEPTED)
        self.assertEqual(result.accepted_count, 3)
        call = factory.return_value.send_message.call_args
        self.assertEqual(call.kwargs['to_addrs'], self.message.to+self.message.cc+self.message.bcc)
        self.assertNotIn('Bcc', call.args[0])
        self.assertTrue(factory.call_args.kwargs['context'].check_hostname)
        factory.return_value.login.assert_called_once_with('info@almawrid.com.ng', 'fake-not-real-password')

    @override_settings(SCHOOL_MAIL_SMTP_PORT=587)
    @patch('apps.communications.email_transport.smtplib.SMTP')
    def test_starttls_and_partial(self, factory):
        connection = factory.return_value
        connection.send_message.return_value = {'bcc@example.invalid': (550, b'private')}
        result = submit_email(self.message, [])
        self.assertEqual(result.status, Status.PARTIAL)
        self.assertEqual(result.accepted_count, 2)
        methods = [call[0] for call in connection.method_calls]
        self.assertLess(methods.index('starttls'), methods.index('login'))

    @patch('apps.communications.email_transport.smtplib.SMTP_SSL')
    def test_disconnect_after_submit_is_unknown(self, factory):
        factory.return_value.send_message.side_effect = smtplib.SMTPServerDisconnected('private')
        self.assertEqual(submit_email(self.message, []).status, Status.UNKNOWN)

    @patch('apps.communications.email_transport.smtplib.SMTP_SSL')
    def test_auth_failure_does_not_submit(self, factory):
        factory.return_value.login.side_effect = smtplib.SMTPAuthenticationError(535, b'private')
        self.assertEqual(submit_email(self.message, []).code, 'AUTH_FAILED')
        factory.return_value.send_message.assert_not_called()

    @patch('apps.communications.email_transport.smtplib.SMTP_SSL')
    def test_explicit_rejection(self, factory):
        factory.return_value.send_message.side_effect = smtplib.SMTPDataError(550, b'private')
        self.assertEqual(submit_email(self.message, []).status, Status.FAILED)

    def test_sanitizer_handles_unclosed_blocked_tag(self):
        html, text = clean_email_html('<div><b>Hi</b><script>evil')
        self.assertEqual(html, '<div><b>Hi</b></div>')
        self.assertEqual(text, 'Hi')

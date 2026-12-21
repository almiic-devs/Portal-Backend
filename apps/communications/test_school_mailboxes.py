import imaplib
import smtplib
import ssl
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts.models import Role
from apps.audit.models import AuditLog
from .mail_connections import ConnectionResult, check_connection
from .mail_permissions import mailbox_capabilities
from .models import SchoolMailbox, SchoolMailboxGrant

User = get_user_model()
BASE = '/api/v1/communications/mailboxes/'
STATE = SchoolMailbox.ConnectionState
CONFIG = dict(
    SCHOOL_MAIL_IMAP_HOST='mail.example.invalid',
    SCHOOL_MAIL_SMTP_HOST='mail.example.invalid',
    SCHOOL_MAIL_SMTP_PORT=465,
    SCHOOL_MAIL_PASSWORDS={'info': 'fake-test-password', 'admission': 'another-fake'},
)
SNAPSHOT = {'messages': 7, 'unseen': 2, 'uidvalidity': 101, 'uidnext': 8}


@override_settings(**CONFIG)
class MailboxAPITests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superadmin = User.objects.create_user(login_id='MAIL/SUPER', password='test-pass', is_superuser=True)
        cls.admin = User.objects.create_user(login_id='MAIL/ADMIN', password='test-pass', first_name='Office')
        cls.other = User.objects.create_user(login_id='MAIL/OTHER', password='test-pass')
        cls.student = User.objects.create_user(login_id='MAIL/STUDENT', password='test-pass')
        cls.role_super = User.objects.create_user(login_id='MAIL/ROLE-SUPER', password='test-pass')
        for account, role in [(cls.admin, 'ADMIN'), (cls.other, 'ADMIN'), (cls.student, 'STUDENT'), (cls.role_super, 'SUPER_ADMIN')]:
            account.roles.add(Role.objects.get_or_create(name=role)[0])

    def setUp(self):
        cache.clear()
        self.info = SchoolMailbox.objects.get(key='info')
        self.client.force_authenticate(self.superadmin)

    def _grant(self, user=None, key='info', read=True, send=False):
        user = user or self.admin
        return self.client.put(f'{BASE}{key}/grants/{user.pk}/', {'can_read': read, 'can_send': send}, format='json')

    def _enable(self, key='info'):
        SchoolMailbox.objects.filter(key=key).update(enabled=True)

    def test_seeded_mailboxes_and_no_secrets(self):
        result = self.client.get(BASE)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.data['can_manage'], True)
        self.assertEqual({m['key'] for m in result.data['mailboxes']}, {'info', 'admission', 'careers', 'noreply'})
        self.assertTrue(all(not m['enabled'] for m in result.data['mailboxes']))
        self.assertNotIn('fake-test-password', result.content.decode())
        self.assertNotIn('mail.example.invalid', result.content.decode())
        self.assertIn('no-store', result.headers['Cache-Control'])

    def test_role_super_admin_can_manage(self):
        self.client.force_authenticate(self.role_super)
        self.assertTrue(self.client.get(BASE).data['can_manage'])

    def test_anonymous_and_student_denied(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(BASE).status_code, 401)
        self.client.force_authenticate(self.student)
        self.assertEqual(self.client.get(BASE).status_code, 403)
        self.assertEqual(self.client.post(f'{BASE}info/test/', {'protocol': 'imap'}).status_code, 403)

    def test_jwt_auth_and_password_change_guard(self):
        self.client.force_authenticate(None)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.superadmin).access_token}')
        self.assertEqual(self.client.get(BASE).status_code, 200)
        self.superadmin.must_change_password = True
        self.superadmin.save(update_fields=['must_change_password'])
        self.assertEqual(self.client.get(BASE).status_code, 403)

    def test_admin_no_grant_cannot_read_or_manage(self):
        self._enable()
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(BASE).data, {'can_manage': False, 'mailboxes': []})
        self.assertEqual(self.client.get(f'{BASE}info/').status_code, 404)
        self.assertEqual(self.client.post(f'{BASE}info/test/', {'protocol': 'imap'}).status_code, 403)
        self.assertEqual(self.client.patch(f'{BASE}info/configure/', {'enabled': False}).status_code, 403)
        self.assertEqual(self.client.get(f'{BASE}eligible-users/').status_code, 403)
        self.assertEqual(self._grant().status_code, 403)

    def test_grant_read_is_scoped_and_disabled_mailbox_hidden(self):
        self.assertEqual(self._grant().status_code, 200)
        self.client.force_authenticate(self.admin)
        self.assertFalse(self.client.get(BASE).data['mailboxes'])
        self._enable()
        self._enable('admission')
        result = self.client.get(BASE).data['mailboxes']
        self.assertEqual([m['key'] for m in result], ['info'])
        self.assertTrue(result[0]['can_read'])
        self.assertFalse(result[0]['can_send'])
        self.assertIsNone(result[0]['smtp_state'])
        self.assertEqual(self.client.get(f'{BASE}admission/').status_code, 404)

    def test_send_only_hides_imap_snapshot_and_revoke(self):
        self._enable()
        self.assertEqual(self._grant(read=False, send=True).status_code, 200)
        self.client.force_authenticate(self.admin)
        result = self.client.get(f'{BASE}info/').data
        self.assertIsNone(result['inbox_messages'])
        self.assertIsNone(result['imap_configured'])
        self.assertTrue(result['can_send'])
        self.assertEqual(mailbox_capabilities(self.admin, SchoolMailbox.objects.get(key='info')), (False, True))
        self.client.force_authenticate(self.superadmin)
        self.assertEqual(self.client.delete(f'{BASE}info/grants/{self.admin.pk}/').status_code, 204)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(f'{BASE}info/').status_code, 404)

    def test_demoted_admin_loses_access(self):
        self._enable()
        self._grant()
        self.admin.roles.clear()
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(BASE).status_code, 403)
        self.assertEqual(mailbox_capabilities(self.admin, SchoolMailbox.objects.get(key='info')), (False, False))

    def test_reject_non_admin_and_empty_permissions(self):
        self.assertEqual(self._grant(user=self.student).status_code, 404)
        self.assertEqual(self._grant(read=False, send=False).status_code, 400)
        self.assertEqual(self._grant(user=self.role_super).status_code, 404)
        self.assertFalse(SchoolMailboxGrant.objects.exists())
        options = self.client.get(f'{BASE}eligible-users/?search=Office').data
        self.assertEqual([item['id'] for item in options], [str(self.admin.pk)])

    def test_check_and_enable_audited_and_no_email_sent(self):
        self.assertEqual(self.client.patch(f'{BASE}info/configure/', {'enabled': True}).status_code, 400)
        with patch('apps.communications.mail_views.check_connection', side_effect=[ConnectionResult(STATE.OK, SNAPSHOT), ConnectionResult(STATE.OK)]) as check:
            imap = self.client.post(f'{BASE}info/test/', {'protocol': 'imap'}, format='json')
            self.assertEqual(imap.status_code, 200)
            self.assertEqual(imap.data['inbox_unseen'], 2)
            smtp = self.client.post(f'{BASE}info/test/', {'protocol': 'smtp'}, format='json')
            self.assertEqual(smtp.data['smtp_state'], 'OK')
            self.assertEqual(check.call_count, 2)
        response = self.client.patch(f'{BASE}info/configure/', {'enabled': True}, format='json')
        self.assertTrue(response.data['enabled'])
        self.assertTrue(AuditLog.objects.filter(description='School mailbox availability changed.').exists())
        self.assertEqual(AuditLog.objects.filter(description='School mailbox connection checked.').count(), 2)

    def test_failure_preserves_last_snapshot(self):
        with patch('apps.communications.mail_views.check_connection', side_effect=[ConnectionResult(STATE.OK, SNAPSHOT), ConnectionResult(STATE.CONNECTION_FAILED)]):
            first = self.client.post(f'{BASE}info/test/', {'protocol': 'imap'}).data
            second = self.client.post(f'{BASE}info/test/', {'protocol': 'imap'}).data
        self.assertEqual(second['imap_state'], 'CONNECTION_FAILED')
        self.assertEqual(first['inbox_observed_at'], second['inbox_observed_at'])
        self.assertEqual(second['inbox_messages'], 7)

    def test_unconfigured_and_invalid_protocol_do_not_connect(self):
        with patch('apps.communications.mail_connections.smtplib.SMTP_SSL') as smtp:
            result = self.client.post(f'{BASE}careers/test/', {'protocol': 'smtp'})
            self.assertEqual(result.data['smtp_state'], 'NOT_CONFIGURED')
            invalid = self.client.post(f'{BASE}info/test/', {'protocol': 'http', 'host': 'not-used'})
            self.assertEqual(invalid.status_code, 400)
            smtp.assert_not_called()

    def test_grant_events_audited_without_duplicate(self):
        self._grant()
        self._grant()
        self._grant(read=True, send=True)
        self.assertEqual(SchoolMailboxGrant.objects.count(), 1)
        events = AuditLog.objects.filter(description='School mailbox permissions changed.')
        self.assertEqual(events.count(), 2)
        self.client.delete(f'{BASE}info/grants/{self.admin.pk}/')
        self.assertTrue(AuditLog.objects.filter(description='School mailbox access revoked.').exists())


@override_settings(**CONFIG)
class MailTransportTests(TestCase):
    def setUp(self):
        self.info = SchoolMailbox.objects.get(key='info')

    @patch('apps.communications.mail_connections.imaplib.IMAP4_SSL')
    def test_imap_status_without_fetch_or_select(self, factory):
        connection = factory.return_value
        connection.status.return_value = ('OK', [b'INBOX (MESSAGES 7 UNSEEN 2 UIDVALIDITY 101 UIDNEXT 8)'])
        result = check_connection(self.info, 'imap')
        self.assertEqual(result.state, STATE.OK)
        self.assertEqual(result.inbox, SNAPSHOT)
        connection.login.assert_called_once_with('info@almawrid.com.ng', 'fake-test-password')
        connection.select.assert_not_called()
        connection.fetch.assert_not_called()
        connection.shutdown.assert_called_once()
        self.assertEqual(factory.call_args.kwargs['ssl_context'].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(factory.call_args.kwargs['ssl_context'].check_hostname)

    @patch('apps.communications.mail_connections.smtplib.SMTP_SSL')
    def test_smtp_auth_only(self, factory):
        result = check_connection(self.info, 'smtp')
        self.assertEqual(result.state, STATE.OK)
        factory.return_value.login.assert_called_once_with('info@almawrid.com.ng', 'fake-test-password')
        factory.return_value.sendmail.assert_not_called()
        factory.return_value.send_message.assert_not_called()
        factory.return_value.close.assert_called_once()

    @override_settings(SCHOOL_MAIL_SMTP_PORT=587)
    @patch('apps.communications.mail_connections.smtplib.SMTP')
    def test_starttls_before_login_and_failed_tls_never_logs_in(self, factory):
        connection = factory.return_value
        self.assertEqual(check_connection(self.info, 'smtp').state, STATE.OK)
        self.assertLess([call[0] for call in connection.method_calls].index('starttls'),
                        [call[0] for call in connection.method_calls].index('login'))
        connection.reset_mock()
        connection.starttls.side_effect = ssl.SSLError('private details')
        self.assertEqual(check_connection(self.info, 'smtp').state, STATE.TLS_FAILED)
        connection.login.assert_not_called()

    @patch('apps.communications.mail_connections.smtplib.SMTP_SSL')
    def test_auth_error_sanitized(self, factory):
        factory.return_value.login.side_effect = smtplib.SMTPAuthenticationError(535, b'fake-test-password')
        self.assertEqual(check_connection(self.info, 'smtp'), ConnectionResult(STATE.AUTH_FAILED))

    @patch('apps.communications.mail_connections.imaplib.IMAP4_SSL')
    def test_imap_login_rejected(self, factory):
        factory.return_value.login.side_effect = imaplib.IMAP4.error('fake-test-password')
        self.assertEqual(check_connection(self.info, 'imap'), ConnectionResult(STATE.AUTH_FAILED))

    @patch('apps.communications.mail_connections.imaplib.IMAP4_SSL')
    def test_incomplete_status_is_failure(self, factory):
        factory.return_value.status.return_value = ('OK', [b'INBOX (MESSAGES 7)'])
        self.assertEqual(check_connection(self.info, 'imap'), ConnectionResult(STATE.CONNECTION_FAILED))

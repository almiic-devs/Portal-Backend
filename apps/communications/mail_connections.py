"""TLS-verified mailbox connections, no message reads or delivery in Phase 1."""
import imaplib
import re
import smtplib
import ssl
from dataclasses import dataclass, field

from django.conf import settings

from .models import SchoolMailbox

State = SchoolMailbox.ConnectionState
TIMEOUT = 5


@dataclass(frozen=True)
class ConnectionResult:
    state: str
    inbox: dict = field(default_factory=dict)


def protocol_configured(mailbox, protocol):
    if mailbox.key not in SchoolMailbox.Kind.values:
        return False
    password = getattr(settings, 'SCHOOL_MAIL_PASSWORDS', {}).get(mailbox.key)
    if protocol == 'imap':
        return bool(password and settings.SCHOOL_MAIL_IMAP_HOST)
    if protocol == 'smtp':
        return bool(password and settings.SCHOOL_MAIL_SMTP_HOST and settings.SCHOOL_MAIL_SMTP_PORT in (465, 587))
    return False


def _inbox_snapshot(connection):
    # STATUS is non-destructive: does not select a mailbox or mark messages read.
    status, data = connection.status('INBOX', '(MESSAGES UNSEEN UIDVALIDITY UIDNEXT)')
    if status != 'OK':
        raise imaplib.IMAP4.error('INBOX status failed')
    raw = b' '.join(part for part in data if isinstance(part, bytes))
    values = {k.decode().lower(): int(v) for k, v in re.findall(rb'\b(MESSAGES|UNSEEN|UIDVALIDITY|UIDNEXT)\s+(\d+)\b', raw.upper())}
    if set(values) != {'messages', 'unseen', 'uidvalidity', 'uidnext'} or any(v > 2**63 - 1 for v in values.values()):
        raise imaplib.IMAP4.error('Incomplete INBOX status')
    return values


def check_connection(mailbox, protocol):
    """Authenticate only. Never expose raw exceptions (which may include secrets)."""
    if not protocol_configured(mailbox, protocol):
        return ConnectionResult(State.NOT_CONFIGURED)
    password = settings.SCHOOL_MAIL_PASSWORDS[mailbox.key]
    context = ssl.create_default_context()
    connection = None
    try:
        if protocol == 'imap':
            connection = imaplib.IMAP4_SSL(settings.SCHOOL_MAIL_IMAP_HOST, 993, ssl_context=context, timeout=TIMEOUT)
            try:
                connection.login(mailbox.address, password)
            except imaplib.IMAP4.abort:
                raise
            except imaplib.IMAP4.error:
                return ConnectionResult(State.AUTH_FAILED)
            return ConnectionResult(State.OK, _inbox_snapshot(connection))
        port = settings.SCHOOL_MAIL_SMTP_PORT
        if port == 465:
            connection = smtplib.SMTP_SSL(settings.SCHOOL_MAIL_SMTP_HOST, port, timeout=TIMEOUT, context=context)
        else:
            connection = smtplib.SMTP(settings.SCHOOL_MAIL_SMTP_HOST, port, timeout=TIMEOUT)
            connection.ehlo()
            # Never authenticate unless STARTTLS succeeds and verifies the server.
            connection.starttls(context=context)
            connection.ehlo()
        connection.login(mailbox.address, password)
        return ConnectionResult(State.OK)
    except smtplib.SMTPAuthenticationError:
        return ConnectionResult(State.AUTH_FAILED)
    except (ssl.SSLError, smtplib.SMTPNotSupportedError):
        return ConnectionResult(State.TLS_FAILED)
    except (OSError, imaplib.IMAP4.error, smtplib.SMTPException, ValueError, OverflowError):
        return ConnectionResult(State.CONNECTION_FAILED)
    finally:
        if connection is not None:
            # Close underlying sockets without waiting on a second protocol round trip.
            try:
                if protocol == 'imap':
                    connection.shutdown()
                else:
                    connection.close()
            except (OSError, imaplib.IMAP4.error, smtplib.SMTPException):
                pass

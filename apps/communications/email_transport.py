"""Send a single immutable draft via verified mailbox SMTP.

Only explicit server acceptance is recorded as accepted. A disconnect after
submission begins can mean that the server accepted the message; never retry it
automatically. Raw mail-server responses are not returned or persisted.
"""
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import format_datetime
import smtplib
import ssl

from django.conf import settings
from django.utils import timezone

from .mail_connections import protocol_configured
from .models import SchoolEmail

Status = SchoolEmail.Status
SMTP_TIMEOUT = 15


@dataclass(frozen=True)
class Submission:
    status: str
    code: str
    accepted_count: int = 0
    refused: list = field(default_factory=list)


def build_message(draft, attachments):
    message = EmailMessage()
    message['From'] = draft.mailbox.address
    message['To'] = ', '.join(draft.to)
    if draft.cc:
        message['Cc'] = ', '.join(draft.cc)
    # Bcc exists in the SMTP envelope only; never in MIME headers.
    message['Subject'] = draft.subject
    message['Date'] = format_datetime(draft.started_at or timezone.now())
    message['Message-ID'] = f'<{draft.pk}@almawrid.com.ng>'
    message.set_content(draft.body_text)
    message.add_alternative(draft.body_html, subtype='html')
    for attachment in attachments:
        maintype, subtype = attachment.content_type.split('/', 1)
        message.add_attachment(bytes(attachment.content), maintype=maintype, subtype=subtype,
                               filename=attachment.filename)
    return message


def submit_email(draft, attachments):
    recipients = draft.to + draft.cc + draft.bcc
    if not protocol_configured(draft.mailbox, 'smtp'):
        return Submission(Status.FAILED, 'NOT_CONFIGURED')
    connection = None
    submitting = False
    try:
        message = build_message(draft, attachments)
        context = ssl.create_default_context()
        port = settings.SCHOOL_MAIL_SMTP_PORT
        if port == 465:
            connection = smtplib.SMTP_SSL(settings.SCHOOL_MAIL_SMTP_HOST, port, timeout=SMTP_TIMEOUT, context=context)
        else:
            connection = smtplib.SMTP(settings.SCHOOL_MAIL_SMTP_HOST, port, timeout=SMTP_TIMEOUT)
            connection.ehlo()
            connection.starttls(context=context)
            connection.ehlo()
        connection.login(draft.mailbox.address, settings.SCHOOL_MAIL_PASSWORDS[draft.mailbox.key])
        submitting = True
        refusals = connection.send_message(message, from_addr=draft.mailbox.address, to_addrs=recipients)
        refused = {str(address).casefold() for address in refusals}
        matched = [address for address in recipients if address.casefold() in refused]
        if len(matched) != len(refused):
            return Submission(Status.UNKNOWN, 'OUTCOME_UNCONFIRMED')
        accepted = len(recipients) - len(matched)
        if matched:
            return Submission(Status.PARTIAL if accepted else Status.FAILED, 'RECIPIENTS_REFUSED', accepted, matched)
        return Submission(Status.ACCEPTED, 'ACCEPTED', accepted)
    except smtplib.SMTPRecipientsRefused:
        return Submission(Status.FAILED, 'RECIPIENTS_REFUSED', 0, recipients)
    except smtplib.SMTPSenderRefused:
        return Submission(Status.FAILED, 'SENDER_REFUSED')
    except smtplib.SMTPDataError:
        return Submission(Status.FAILED, 'MESSAGE_REJECTED')
    except smtplib.SMTPAuthenticationError:
        return Submission(Status.FAILED, 'AUTH_FAILED')
    except (ssl.SSLError, smtplib.SMTPNotSupportedError):
        return Submission(Status.UNKNOWN, 'OUTCOME_UNCONFIRMED') if submitting else Submission(Status.FAILED, 'TLS_OR_SMTP_UNAVAILABLE')
    except (OSError, smtplib.SMTPException, ValueError, TypeError, UnicodeError):
        return Submission(Status.UNKNOWN, 'OUTCOME_UNCONFIRMED') if submitting else Submission(Status.FAILED, 'CONNECTION_FAILED')
    finally:
        if connection is not None:
            # Do not let a disconnect after a successful DATA response change the result.
            try:
                connection.close()
            except (OSError, smtplib.SMTPException):
                pass

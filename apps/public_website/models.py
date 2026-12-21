import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.core.models import TimeStampedUUIDModel


def generate_enquiry_reference():
    return f'ENQ-{uuid.uuid4().hex[:16].upper()}'


class ContactEnquiry(TimeStampedUUIDModel):
    """A private school-office inbox record created by a public contact form."""

    class Topic(models.TextChoices):
        GENERAL = 'GENERAL', 'General enquiry'
        ADMISSIONS = 'ADMISSIONS', 'Admissions and transfers'
        CAMPUS_TOUR = 'CAMPUS_TOUR', 'Campus visit'
        ACADEMICS = 'ACADEMICS', 'Academics and Islamic studies'
        PARENTS_ALUMNI = 'PARENTS_ALUMNI', 'Parents and alumni'
        PORTAL_SUPPORT = 'PORTAL_SUPPORT', 'Portal support'
        OTHER = 'OTHER', 'Other'

    class Status(models.TextChoices):
        NEW = 'NEW', 'New'
        IN_PROGRESS = 'IN_PROGRESS', 'In progress'
        RESOLVED = 'RESOLVED', 'Resolved'
        SPAM = 'SPAM', 'Spam'

    class NotificationStatus(models.TextChoices):
        NOT_CONFIGURED = 'NOT_CONFIGURED', 'Email not configured'
        PENDING = 'PENDING', 'Pending'
        SENT = 'SENT', 'Sent'
        FAILED = 'FAILED', 'Failed'

    reference = models.CharField(max_length=20, unique=True, default=generate_enquiry_reference, editable=False)
    request_id = models.UUIDField(unique=True, editable=False)
    full_name = models.CharField(max_length=120)
    email = models.EmailField(max_length=254)
    phone = models.CharField(max_length=30, blank=True)
    topic = models.CharField(max_length=24, choices=Topic.choices)
    subject = models.CharField(max_length=160)
    message = models.TextField(max_length=4000)
    consent_at = models.DateTimeField(default=timezone.now, editable=False)

    status = models.CharField(max_length=16, choices=Status.choices, default=Status.NEW, db_index=True)
    internal_notes = models.TextField(max_length=5000, blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='updated_website_enquiries',
    )
    notification_status = models.CharField(
        max_length=16, choices=NotificationStatus.choices, default=NotificationStatus.NOT_CONFIGURED,
    )
    notified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ('-created_at', '-id')
        verbose_name = 'Website enquiry'
        verbose_name_plural = 'Website enquiries'
        indexes = (models.Index(fields=['status', '-created_at'], name='website_enquiry_status_idx'),)

    def __str__(self):
        return self.reference


def generate_application_reference():
    return f'APP-{uuid.uuid4().hex[:16].upper()}'


class EmploymentApplication(TimeStampedUUIDModel):
    """Recruitment record, intentionally independent of authentication and staff."""
    class Status(models.TextChoices):
        RECEIVED = 'RECEIVED', 'Received'
        UNDER_REVIEW = 'UNDER_REVIEW', 'Under review'
        SHORTLISTED = 'SHORTLISTED', 'Shortlisted'
        INTERVIEW = 'INTERVIEW', 'Interview'
        ACCEPTED = 'ACCEPTED', 'Accepted'
        REJECTED = 'REJECTED', 'Rejected'
        WITHDRAWN = 'WITHDRAWN', 'Withdrawn'

    class Area(models.TextChoices):
        ACADEMIC = 'ACADEMIC', 'Teaching and academics'
        ADMINISTRATIVE = 'ADMINISTRATIVE', 'Administration'
        TECHNICAL = 'TECHNICAL', 'Technology and technical'
        SUPPORT = 'SUPPORT', 'School support'

    reference = models.CharField(max_length=20, unique=True, default=generate_application_reference, editable=False)
    request_id = models.UUIDField(unique=True, editable=False)
    submission_digest = models.CharField(max_length=64, editable=False)
    first_name = models.CharField(max_length=150)
    middle_name = models.CharField(max_length=150, blank=True)
    last_name = models.CharField(max_length=150)
    email = models.EmailField()
    phone_number = models.CharField(max_length=20)
    residential_address = models.CharField(max_length=500, blank=True)
    area = models.CharField(max_length=20, choices=Area.choices)
    position = models.CharField(max_length=150)
    subject_area = models.CharField(max_length=150, blank=True)
    years_experience = models.PositiveSmallIntegerField()
    available_from = models.DateField(null=True, blank=True)
    bio = models.TextField(max_length=4000)
    consent_at = models.DateTimeField(default=timezone.now, editable=False)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.RECEIVED, db_index=True)
    internal_notes = models.TextField(max_length=5000, blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name='reviewed_employment_applications')
    # Reserved for the future explicitly authorized hiring transaction, not set by submission or acceptance.
    hired_staff = models.OneToOneField('staff.Staff', null=True, blank=True, on_delete=models.PROTECT,
                                       related_name='recruitment_application', editable=False)

    class Meta:
        ordering = ('-created_at', '-id')
        indexes = [models.Index(fields=['status', '-created_at'], name='website_career_status_idx')]

    def __str__(self):
        return self.reference


class ApplicationQualification(TimeStampedUUIDModel):
    application = models.ForeignKey(EmploymentApplication, on_delete=models.CASCADE, related_name='qualifications')
    qualification_name = models.CharField(max_length=255)
    institution = models.CharField(max_length=255)
    field_of_study = models.CharField(max_length=255, blank=True)
    qualification_level = models.CharField(max_length=100)
    completion_year = models.PositiveIntegerField()

    class Meta:
        ordering = ('-completion_year', 'id')


class ApplicationDocument(TimeStampedUUIDModel):
    """Small bounded private PDFs; deliberately no default media URL."""
    class Kind(models.TextChoices):
        CV = 'CV', 'Curriculum vitae'
        CERTIFICATE = 'CERTIFICATE', 'Supporting certificates'

    application = models.ForeignKey(EmploymentApplication, on_delete=models.CASCADE, related_name='documents')
    document_type = models.CharField(max_length=15, choices=Kind.choices)
    original_name = models.CharField(max_length=255)
    size = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    content = models.BinaryField(editable=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['application', 'document_type'], name='unique_application_document_type')]


class ApplicationReviewEvent(TimeStampedUUIDModel):
    application = models.ForeignKey(EmploymentApplication, on_delete=models.CASCADE, related_name='review_history')
    from_status = models.CharField(max_length=16, choices=EmploymentApplication.Status.choices)
    to_status = models.CharField(max_length=16, choices=EmploymentApplication.Status.choices)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    class Meta:
        ordering = ('-created_at', '-id')

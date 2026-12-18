from django.db import models, transaction
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone
from apps.core.models import TimeStampedUUIDModel
from apps.academics.models import AcademicSession, AcademicTerm, Class, ClassArm

class Student(TimeStampedUUIDModel):
    """
    Student profile model maintaining 1:1 relationship with accounts.User.
    Note: The admission number is stored in user.login_id and is NOT duplicated here.
    """
    class GenderChoices(models.TextChoices):
        MALE = 'MALE', 'Male'
        FEMALE = 'FEMALE', 'Female'

    class StatusChoices(models.TextChoices):
        ACTIVE = 'ACTIVE', 'Active'
        INACTIVE = 'INACTIVE', 'Inactive'
        GRADUATED = 'GRADUATED', 'Graduated'
        WITHDRAWN = 'WITHDRAWN', 'Withdrawn'
        TRANSFERRED = 'TRANSFERRED', 'Transferred'
        SUSPENDED = 'SUSPENDED', 'Suspended'

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='student_profile',
        help_text="Linked authentication user account"
    )
    first_name = models.CharField(max_length=150)
    middle_name = models.CharField(max_length=150, blank=True, null=True)
    last_name = models.CharField(max_length=150)
    date_of_birth = models.DateField(blank=True, null=True)
    gender = models.CharField(max_length=10, choices=GenderChoices.choices, blank=True, null=True)
    passport_photograph = models.ImageField(upload_to='students/passports/', blank=True, null=True)

    nationality = models.CharField(max_length=100, default='Nigerian')
    state_of_origin = models.CharField(max_length=100, blank=True, null=True)
    lga = models.CharField(max_length=100, blank=True, null=True, verbose_name="Local Government Area")
    residential_address = models.TextField(blank=True, null=True)

    admission_date = models.DateField(blank=True, null=True)
    status = models.CharField(max_length=20, choices=StatusChoices.choices, default=StatusChoices.ACTIVE)

    medical_info = models.TextField(blank=True, null=True, help_text="Allergies, chronic conditions, or special medical needs")
    administrative_notes = models.TextField(blank=True, null=True)

    class Meta:
        verbose_name = 'Student'
        verbose_name_plural = 'Students'
        ordering = ['last_name', 'first_name']

    def clean(self):
        super().clean()
        if self.date_of_birth and self.date_of_birth > timezone.localdate():
            raise ValidationError({'date_of_birth': 'Date of birth cannot be in the future.'})
        if self.date_of_birth and self.admission_date and self.admission_date < self.date_of_birth:
            raise ValidationError({'admission_date': 'Admission date cannot be earlier than the date of birth.'})

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        admission_no = self.user.login_id if self.user else "No ID"
        return f"{self.last_name}, {self.first_name} ({admission_no})"


class StudentGuardian(TimeStampedUUIDModel):
    """
    Through model connecting Students to Parent/Guardian User accounts,
    supporting multiple children per guardian and multiple guardians per student.
    """
    class RelationshipChoices(models.TextChoices):
        FATHER = 'FATHER', 'Father'
        MOTHER = 'MOTHER', 'Mother'
        GUARDIAN = 'GUARDIAN', 'Guardian'
        SPONSOR = 'SPONSOR', 'Sponsor'
        OTHER = 'OTHER', 'Other'

    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name='guardians')
    guardian = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='wards',
        help_text="User account possessing the PARENT role"
    )
    relationship_type = models.CharField(max_length=20, choices=RelationshipChoices.choices, default=RelationshipChoices.PARENT if hasattr(RelationshipChoices, 'PARENT') else RelationshipChoices.FATHER)
    is_primary = models.BooleanField(default=False, help_text="Designates the primary contact guardian")
    is_emergency_contact = models.BooleanField(default=False)
    can_collect_student = models.BooleanField(default=True)
    receives_notifications = models.BooleanField(default=True)

    class Meta:
        verbose_name = 'Student Guardian'
        verbose_name_plural = 'Student Guardians'
        unique_together = ('student', 'guardian')

    def clean(self):
        super().clean()
        if self.guardian_id:
            guardian = self.guardian
            if not guardian.is_active:
                raise ValidationError({'guardian': 'The selected guardian account is inactive.'})
            if not guardian.roles.filter(name='PARENT').exists():
                raise ValidationError({'guardian': 'The selected account must have the PARENT role.'})

    def __str__(self) -> str:
        return f"{self.guardian} -> {self.student} ({self.get_relationship_type_display()})"


class StudentEnrollment(TimeStampedUUIDModel):
    """
    Session-bound enrollment history. Stores which class and arm a student belongs to
    for a given academic session, preserving historical records across promotions.
    """
    class EnrollmentStatus(models.TextChoices):
        ENROLLED = 'ENROLLED', 'Enrolled'
        COMPLETED = 'COMPLETED', 'Completed'
        REPEATING = 'REPEATING', 'Repeating'
        TRANSFERRED = 'TRANSFERRED', 'Transferred'

    class EnrollmentType(models.TextChoices):
        NEW_ADMISSION = 'NEW_ADMISSION', 'New Admission'
        PROMOTION = 'PROMOTION', 'Promotion'
        TRANSFER = 'TRANSFER', 'Transfer'

    class AcademicTrack(models.TextChoices):
        SCIENCE = 'SCIENCE', 'Science'
        ARTS = 'ARTS', 'Arts'
        COMMERCIAL = 'COMMERCIAL', 'Commercial'
        GENERAL = 'GENERAL', 'General / Not specified'

    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name='enrollments')
    academic_session = models.ForeignKey(AcademicSession, on_delete=models.CASCADE, related_name='session_enrollments')
    academic_term = models.ForeignKey(AcademicTerm, on_delete=models.SET_NULL, null=True, blank=True, related_name='term_enrollments')
    class_obj = models.ForeignKey(Class, on_delete=models.CASCADE, related_name='class_enrollments')
    class_arm = models.ForeignKey(ClassArm, on_delete=models.SET_NULL, null=True, blank=True, related_name='arm_enrollments')

    enrollment_date = models.DateField()
    status = models.CharField(max_length=20, choices=EnrollmentStatus.choices, default=EnrollmentStatus.ENROLLED)
    enrollment_type = models.CharField(max_length=30, choices=EnrollmentType.choices, default=EnrollmentType.NEW_ADMISSION)
    academic_track = models.CharField(
        max_length=20, choices=AcademicTrack.choices, default=AcademicTrack.GENERAL,
        help_text='Student academic track for track-specific subject availability and requirements.'
    )
    remarks = models.TextField(blank=True, null=True)
    subjects_submitted = models.BooleanField(
        default=False,
        help_text='Whether the student or linked parent has submitted the subject registration for administrator review.'
    )
    subjects_submitted_at = models.DateTimeField(null=True, blank=True)
    subjects_confirmed = models.BooleanField(
        default=False,
        help_text='Whether an administrator has confirmed this enrollment’s subject combination for the academic session.'
    )

    class Meta:
        verbose_name = 'Student Enrollment'
        verbose_name_plural = 'Student Enrollments'
        unique_together = ('student', 'academic_session')
        ordering = ['-academic_session__start_date', 'class_obj__display_order']
        indexes = [
            models.Index(
                fields=['academic_session', 'class_obj', 'status', 'class_arm'],
                name='enr_sess_class_status_arm',
            ),
        ]

    def clean(self):
        super().clean()
        if self.status in [self.EnrollmentStatus.ENROLLED, self.EnrollmentStatus.REPEATING]:
            if self.class_obj_id and not self.class_obj.is_active:
                raise ValidationError({'class_obj': 'An active enrollment must belong to an active class.'})
            if self.class_arm_id and not self.class_arm.is_active:
                raise ValidationError({'class_arm': 'An active enrollment must belong to an active class arm.'})
        if self.class_arm_id and self.class_obj_id and self.class_arm.class_obj_id != self.class_obj_id:
            raise ValidationError({'class_arm': 'The selected class arm does not belong to the selected class.'})
        if self.academic_term_id and self.academic_session_id:
            if self.academic_term.session_id != self.academic_session_id:
                raise ValidationError({'academic_term': 'The selected term does not belong to the selected academic session.'})
        if self.class_arm_id and self.status in [
            self.EnrollmentStatus.ENROLLED,
            self.EnrollmentStatus.REPEATING,
        ]:
            active_count = StudentEnrollment.objects.filter(
                academic_session_id=self.academic_session_id,
                class_arm_id=self.class_arm_id,
                status__in=[
                    self.EnrollmentStatus.ENROLLED,
                    self.EnrollmentStatus.REPEATING,
                ],
            ).exclude(pk=self.pk).count()
            if active_count >= self.class_arm.capacity:
                raise ValidationError({
                    'class_arm': 'The selected class arm has reached its enrolment capacity.'
                })

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if (
                self.class_arm_id
                and self.status in [self.EnrollmentStatus.ENROLLED, self.EnrollmentStatus.REPEATING]
            ):
                ClassArm.objects.select_for_update().get(pk=self.class_arm_id)
            created = self._state.adding
            self.full_clean()
            super().save(*args, **kwargs)
            if created:
                # Initialise the class rules for this session from legacy class
                # defaults only when this session has no curriculum record yet.
                self.class_obj.get_or_create_session_curriculum(self.academic_session)
                # Automatically register only subjects offered to this class
                # in this exact academic session.
                class_subjects = list(self.class_obj.class_subjects.filter(
                    academic_session=self.academic_session,
                    is_active=True,
                    subject__is_active=True,
                ).select_related('subject'))
                applicable_links = [
                    link for link in class_subjects
                    if link.is_available_for_track(self.academic_track)
                ]
                required_links = [
                    link for link in applicable_links
                    if link.is_required_for_track(self.academic_track)
                ]
                StudentEnrollmentSubject.objects.bulk_create(
                    [
                        StudentEnrollmentSubject(
                            student_enrollment=self,
                            class_subject=link,
                        )
                        for link in required_links
                    ],
                    ignore_conflicts=True,
                )
                minimum_count = self.class_obj.get_minimum_subject_count(self.academic_track, self.academic_session)
                optional_count = len([link for link in applicable_links if not link.is_required_for_track(self.academic_track)])
                has_required_choice = any(
                    link.choice_group and link.choice_group_min_select > 0
                    for link in applicable_links
                )
                needs_student_selection = optional_count > 0 or has_required_choice or len(required_links) < minimum_count
                if not needs_student_selection:
                    submitted_at = timezone.now()
                    type(self).objects.filter(pk=self.pk).update(
                        subjects_confirmed=True,
                        subjects_submitted=True,
                        subjects_submitted_at=submitted_at,
                    )
                    self.subjects_confirmed = True
                    self.subjects_submitted = True
                    self.subjects_submitted_at = submitted_at

    def __str__(self) -> str:
        arm_name = f" - {self.class_arm.name}" if self.class_arm else ""
        return f"{self.student} | {self.class_obj.name}{arm_name} ({self.academic_session.name})"


class StudentEnrollmentSubject(TimeStampedUUIDModel):
    """A subject selected by a student for one academic-session enrollment."""
    student_enrollment = models.ForeignKey(
        StudentEnrollment, on_delete=models.CASCADE, related_name='subject_registrations'
    )
    class_subject = models.ForeignKey(
        'academics.ClassSubject', on_delete=models.PROTECT, related_name='student_registrations'
    )

    class Meta:
        verbose_name = 'Student Enrollment Subject'
        verbose_name_plural = 'Student Enrollment Subjects'
        constraints = [
            models.UniqueConstraint(
                fields=['student_enrollment', 'class_subject'],
                name='unique_enrollment_class_subject',
            )
        ]
        ordering = ['class_subject__display_order', 'class_subject__subject__name']

    def clean(self):
        super().clean()
        if self.student_enrollment_id and self.class_subject_id:
            if self.class_subject.class_obj_id != self.student_enrollment.class_obj_id:
                raise ValidationError({
                    'class_subject': 'The selected subject is not assigned to the student’s enrolled class.'
                })
            if self.class_subject.academic_session_id != self.student_enrollment.academic_session_id:
                raise ValidationError({
                    'class_subject': 'The selected subject does not belong to the student’s academic session.'
                })
            if not self.class_subject.is_active or not self.class_subject.subject.is_active:
                raise ValidationError({'class_subject': 'Only active class subjects can be registered.'})

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.student_enrollment} -> {self.class_subject.subject.name}"


class StudentDocument(TimeStampedUUIDModel):
    """
    Stores official documentation associated with a student record.
    """
    class DocumentType(models.TextChoices):
        BIRTH_CERTIFICATE = 'BIRTH_CERTIFICATE', 'Birth Certificate'
        PREVIOUS_REPORT = 'PREVIOUS_REPORT', 'Previous Report Card'
        TRANSFER_CERTIFICATE = 'TRANSFER_CERTIFICATE', 'Transfer Certificate'
        MEDICAL_REPORT = 'MEDICAL_REPORT', 'Medical Report'
        OTHER = 'OTHER', 'Other Document'

    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name='documents')
    document_type = models.CharField(max_length=30, choices=DocumentType.choices)
    file = models.FileField(upload_to='students/documents/')
    description = models.CharField(max_length=255, blank=True, null=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        verbose_name = 'Student Document'
        verbose_name_plural = 'Student Documents'
        ordering = ['-created_at']

    def __str__(self) -> str:
        return f"{self.get_document_type_display()} - {self.student}"



class StudentPromotionLog(TimeStampedUUIDModel):
    """
    Audit log tracking bulk or individual student promotions between academic sessions.
    """
    source_session = models.ForeignKey(AcademicSession, on_delete=models.CASCADE, related_name='promotions_from')
    destination_session = models.ForeignKey(AcademicSession, on_delete=models.CASCADE, related_name='promotions_to')
    destination_class = models.ForeignKey(Class, on_delete=models.CASCADE, related_name='+')
    destination_class_arm = models.ForeignKey(ClassArm, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    promoted_students_count = models.PositiveIntegerField(default=0)
    promoted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    remarks = models.TextField(blank=True, null=True)

    class Meta:
        verbose_name = 'Student Promotion Log'
        verbose_name_plural = 'Student Promotion Logs'
        ordering = ['-created_at']

    def __str__(self) -> str:
        return f"Promotion: {self.source_session.name} -> {self.destination_session.name} ({self.promoted_students_count} students)"

class StudentPromotionJob(TimeStampedUUIDModel):
    """Database-backed, resumable job for large student promotion operations."""

    class Status(models.TextChoices):
        QUEUED = 'QUEUED', 'Queued'
        PROCESSING = 'PROCESSING', 'Processing'
        COMPLETED = 'COMPLETED', 'Completed'
        FAILED = 'FAILED', 'Failed'

    source_session = models.ForeignKey(
        AcademicSession, on_delete=models.PROTECT, related_name='student_promotion_jobs_from'
    )
    source_class = models.ForeignKey(
        Class, on_delete=models.PROTECT, null=True, blank=True, related_name='student_promotion_jobs_from'
    )
    source_class_arm = models.ForeignKey(
        ClassArm, on_delete=models.PROTECT, null=True, blank=True, related_name='student_promotion_jobs_from'
    )
    destination_session = models.ForeignKey(
        AcademicSession, on_delete=models.PROTECT, related_name='student_promotion_jobs_to'
    )
    destination_class = models.ForeignKey(
        Class, on_delete=models.PROTECT, related_name='student_promotion_jobs_to'
    )
    destination_class_arm = models.ForeignKey(
        ClassArm, on_delete=models.PROTECT, null=True, blank=True, related_name='student_promotion_jobs_to'
    )
    destination_arm_mapping = models.JSONField(default=dict, blank=True)
    # Student UUID -> destination academic track. Persisted with the job so
    # every resumed batch applies the exact original track assignments.
    destination_track_mapping = models.JSONField(default=dict, blank=True)
    remarks = models.TextField(blank=True, null=True)
    # The full selection is persisted once; processed_students is the durable
    # offset, so a repeated request never replays already committed students.
    student_ids = models.JSONField(default=list)
    total_students = models.PositiveIntegerField(default=0)
    processed_students = models.PositiveIntegerField(default=0)
    chunk_size = models.PositiveSmallIntegerField(default=10)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.QUEUED)
    failure_message = models.TextField(blank=True, default='')
    failure_offset = models.PositiveIntegerField(default=0)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='student_promotion_jobs'
    )
    promotion_log = models.OneToOneField(
        StudentPromotionLog, on_delete=models.CASCADE, related_name='promotion_job'
    )

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['status', 'created_at'], name='promo_job_status_created'),
        ]
        verbose_name = 'Student promotion job'
        verbose_name_plural = 'Student promotion jobs'

    def __str__(self):
        return f'Student promotion {self.pk} ({self.processed_students}/{self.total_students})'


class StudentImportBatch(TimeStampedUUIDModel):
    class ImportType(models.TextChoices):
        STUDENT_MASTER = 'STUDENT_MASTER', 'Student master import'
        ENROLMENT = 'ENROLMENT', 'Annual enrolment import'

    class Status(models.TextChoices):
        VALIDATED = 'VALIDATED', 'Validated'
        QUEUED = 'QUEUED', 'Ready to process'
        PROCESSING = 'PROCESSING', 'Processing'
        COMPLETED = 'COMPLETED', 'Completed'
        FAILED = 'FAILED', 'Failed'

    import_type = models.CharField(max_length=20, choices=ImportType.choices)
    filename = models.CharField(max_length=255)
    fingerprint = models.CharField(max_length=64)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.COMPLETED)
    total_rows = models.PositiveIntegerField(default=0)
    created_count = models.PositiveIntegerField(default=0)
    processed_rows = models.PositiveIntegerField(default=0)
    error_count = models.PositiveIntegerField(default=0)
    # Validated student rows are retained server-side so the workbook is uploaded once.
    payload = models.JSONField(default=list, blank=True)
    summary = models.JSONField(default=dict, blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='student_import_batches'
    )

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Student import batch'
        verbose_name_plural = 'Student import batches'

    def __str__(self):
        return f'{self.get_import_type_display()} — {self.filename} ({self.created_count})'


class StudentEnrollmentErasureJob(TimeStampedUUIDModel):
    """Persistent, resumable SUPER_ADMIN job for erasing selected session enrollments."""

    class Status(models.TextChoices):
        QUEUED = 'QUEUED', 'Queued'
        PROCESSING = 'PROCESSING', 'Processing'
        FAILED = 'FAILED', 'Failed'
        COMPLETED = 'COMPLETED', 'Completed'

    student = models.ForeignKey(
        Student, on_delete=models.PROTECT, related_name='enrollment_erasure_jobs'
    )
    # Immutable snapshot of the selected enrollments and their session labels.
    enrollment_snapshot = models.JSONField(default=list, blank=True)
    enrollment_ids = models.JSONField(default=list, blank=True)
    total_enrollments = models.PositiveIntegerField(default=0)
    processed_enrollments = models.PositiveIntegerField(default=0)
    chunk_size = models.PositiveSmallIntegerField(default=3)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.QUEUED)
    reason = models.TextField()
    failure_message = models.TextField(blank=True, default='')
    failure_offset = models.PositiveIntegerField(default=0)
    removed_record_counts = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='student_enrollment_erasure_jobs_created',
    )
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['student', 'status', '-created_at'], name='enr_erase_stu_status_idx'),
        ]
        verbose_name = 'Student enrollment erasure job'
        verbose_name_plural = 'Student enrollment erasure jobs'

    def __str__(self):
        return f'Enrollment erasure {self.pk} ({self.processed_enrollments}/{self.total_enrollments})'

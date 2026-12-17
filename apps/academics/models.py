from django.db import models, transaction
from django.conf import settings
from django.core.exceptions import ValidationError
from apps.core.models import TimeStampedUUIDModel

class AcademicSession(TimeStampedUUIDModel):
    """
    Represents an academic year, e.g., '2026/2027'.
    """
    name = models.CharField(max_length=20, unique=True, help_text="e.g. 2026/2027")
    start_date = models.DateField()
    end_date = models.DateField()
    is_current = models.BooleanField(default=False, help_text="Designates whether this is the active school session.")


    class Meta:
        verbose_name = 'Academic Session'
        verbose_name_plural = 'Academic Sessions'
        ordering = ['-start_date']


    def __str__(self) -> str:
        status = " (Current)" if self.is_current else ""
        return f"{self.name}{status}"


    def clean(self):
        super().clean()
        if self.start_date and self.end_date and self.start_date >= self.end_date:
            raise ValidationError("Session start date must be earlier than the end date.")
        if self.pk and self.start_date and self.end_date:
            if self.terms.filter(start_date__lt=self.start_date).exists() or self.terms.filter(end_date__gt=self.end_date).exists():
                raise ValidationError({
                    'start_date': 'Session dates cannot exclude dates already assigned to one of its academic terms.'
                })


    def save(self, *args, **kwargs):
        self.full_clean()
        with transaction.atomic():
            # Ensure only one session is marked as current.
            if self.is_current:
                AcademicSession.objects.filter(is_current=True).exclude(pk=self.pk).update(is_current=False)
            super().save(*args, **kwargs)

            settings_obj = SchoolSettings.objects.first()
            if settings_obj:
                if self.is_current:
                    settings_obj.current_session = self
                    if settings_obj.current_term_id and settings_obj.current_term.session_id != self.pk:
                        settings_obj.current_term = None
                    settings_obj.save()
                elif settings_obj.current_session_id == self.pk:
                    settings_obj.current_session = None
                    settings_obj.current_term = None
                    settings_obj.save()



class AcademicTerm(TimeStampedUUIDModel):
    """
    Represents an academic term belonging to an academic session (First, Second, Third Term).
    """
    class TermChoices(models.TextChoices):
        FIRST = 'FIRST', 'First Term'
        SECOND = 'SECOND', 'Second Term'
        THIRD = 'THIRD', 'Third Term'

    session = models.ForeignKey(AcademicSession, on_delete=models.CASCADE, related_name='terms')
    name = models.CharField(max_length=20, choices=TermChoices.choices)
    start_date = models.DateField()
    end_date = models.DateField()
    is_current = models.BooleanField(default=False, help_text="Designates whether this is the active term.")

    class Meta:
        verbose_name = 'Academic Term'
        verbose_name_plural = 'Academic Terms'
        unique_together = ('session', 'name')
        ordering = ['session', 'name']


    def __str__(self) -> str:
        status = " (Current)" if self.is_current else ""
        return f"{self.get_name_display()} - {self.session.name}{status}"


    def clean(self):
        super().clean()
        if self.start_date and self.end_date:
            if self.start_date >= self.end_date:
                raise ValidationError("Term start date must be earlier than the end date.")
            if self.session:
                if self.start_date < self.session.start_date or self.end_date > self.session.end_date:
                    raise ValidationError("Term dates must fall strictly within the parent session's start and end dates.")


    def save(self, *args, **kwargs):
        self.full_clean()
        with transaction.atomic():
            # Ensure only one term is marked as current across the entire school.
            if self.is_current:
                AcademicTerm.objects.filter(is_current=True).exclude(pk=self.pk).update(is_current=False)
            super().save(*args, **kwargs)

            settings_obj = SchoolSettings.objects.first()
            if settings_obj:
                if self.is_current:
                    settings_obj.current_session = self.session
                    settings_obj.current_term = self
                    settings_obj.save()
                elif settings_obj.current_term_id == self.pk:
                    settings_obj.current_term = None
                    settings_obj.save()



class SchoolSettings(TimeStampedUUIDModel):
    """
    Singleton model storing institutional metadata and current active academic context.
    """
    school_name = models.CharField(max_length=255, default="ByteNol Demo International College")
    school_code = models.CharField(max_length=50, unique=True, default="BDIC")
    logo = models.ImageField(upload_to='school/logo/', blank=True, null=True)
    address = models.TextField(blank=True, null=True)
    contact_email = models.EmailField(blank=True, null=True)
    phone_number = models.CharField(max_length=20, blank=True, null=True)
    website = models.URLField(blank=True, null=True)
    description = models.TextField(blank=True, null=True)
    principal_name = models.CharField(max_length=255, blank=True, default='')
    principal_signature = models.ImageField(upload_to='school/signatures/', blank=True, null=True)
    examination_committee_chairman_name = models.CharField(max_length=255, blank=True, default='')
    examination_committee_chairman_signature = models.ImageField(upload_to='school/signatures/', blank=True, null=True)

    current_session = models.ForeignKey(AcademicSession, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    current_term = models.ForeignKey(AcademicTerm, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    class Meta:
        verbose_name = 'School Settings'
        verbose_name_plural = 'School Settings'

    def __str__(self) -> str:
        return self.school_name

    def clean(self):
        super().clean()
        if self.current_term_id and not self.current_session_id:
            raise ValidationError({'current_session': 'A current academic session is required when a current term is selected.'})
        if self.current_term_id and self.current_session_id:
            if self.current_term.session_id != self.current_session_id:
                raise ValidationError({'current_term': 'The current term must belong to the current academic session.'})

    def save(self, *args, **kwargs):
        # Enforce Singleton pattern: ensure only one record ever exists
        if self._state.adding and SchoolSettings.objects.exclude(pk=self.pk).exists():
            raise ValidationError("There can only be one SchoolSettings instance. Edit the existing record.")
        self.full_clean()
        with transaction.atomic():
            super().save(*args, **kwargs)

            if self.current_session_id:
                AcademicSession.objects.exclude(pk=self.current_session_id).update(is_current=False)
                AcademicSession.objects.filter(pk=self.current_session_id).update(is_current=True)
            else:
                AcademicSession.objects.filter(is_current=True).update(is_current=False)

            if self.current_term_id:
                AcademicTerm.objects.exclude(pk=self.current_term_id).update(is_current=False)
                AcademicTerm.objects.filter(pk=self.current_term_id).update(is_current=True)
            else:
                AcademicTerm.objects.filter(is_current=True).update(is_current=False)

    @classmethod
    def load(cls):
        obj = cls.objects.first()
        if obj:
            return obj

        current_session = AcademicSession.objects.filter(is_current=True).first()
        current_term = AcademicTerm.objects.filter(is_current=True).first()
        if current_term and (not current_session or current_term.session_id != current_session.id):
            current_term = None
        return cls.objects.create(current_session=current_session, current_term=current_term)



class Class(TimeStampedUUIDModel):
    """
    Represents grade levels (e.g. Nursery 1, Primary 1, JSS 1, SSS 1).
    """
    class EducationLevel(models.TextChoices):
        NURSERY = 'NURSERY', 'Nursery'
        PRIMARY = 'PRIMARY', 'Primary'
        JUNIOR_SECONDARY = 'JUNIOR_SECONDARY', 'Junior Secondary'
        SENIOR_SECONDARY = 'SENIOR_SECONDARY', 'Senior Secondary'

    name = models.CharField(max_length=50, unique=True, help_text="e.g. Primary 1, JSS 1")
    code = models.CharField(max_length=20, unique=True, help_text="e.g. PRI-1, JSS-1")
    education_level = models.CharField(max_length=30, choices=EducationLevel.choices)
    description = models.TextField(blank=True, null=True)
    display_order = models.PositiveIntegerField(default=0, help_text="Order in which classes appear in lists.")
    minimum_subject_count = models.PositiveSmallIntegerField(
        default=1,
        help_text='Minimum number of subjects every student must register for this class unless a track-specific minimum overrides it.'
    )
    minimum_subjects_by_track = models.JSONField(
        default=dict, blank=True,
        help_text='Optional minimum subject counts by academic track: SCIENCE, ARTS, COMMERCIAL or GENERAL.'
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        verbose_name = 'Class'
        verbose_name_plural = 'Classes'
        ordering = ['display_order', 'name']

    def clean(self):
        super().clean()
        if self.minimum_subject_count < 1:
            raise ValidationError({'minimum_subject_count': 'The minimum subject count must be at least one.'})
        allowed_tracks = {'SCIENCE', 'ARTS', 'COMMERCIAL', 'GENERAL'}
        if not isinstance(self.minimum_subjects_by_track, dict):
            raise ValidationError({'minimum_subjects_by_track': 'Track minimums must be a JSON object.'})
        invalid_tracks = set(self.minimum_subjects_by_track) - allowed_tracks
        if invalid_tracks:
            raise ValidationError({'minimum_subjects_by_track': f'Unknown academic track(s): {", ".join(sorted(invalid_tracks))}.'})
        for track, count in self.minimum_subjects_by_track.items():
            if not isinstance(count, int) or isinstance(count, bool) or count < 1:
                raise ValidationError({'minimum_subjects_by_track': f'The minimum for {track} must be a whole number of at least one.'})

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def get_or_create_session_curriculum(self, academic_session):
        """Return the class curriculum settings for one academic session.

        Legacy class-level minimums are used only as defaults when a session
        curriculum is first created. Existing session settings are never
        overwritten when the class defaults change.
        """
        session_id = getattr(academic_session, 'pk', academic_session)
        if not session_id:
            raise ValidationError('An academic session is required for session curriculum settings.')
        curriculum, _created = ClassSessionCurriculum.objects.get_or_create(
            class_obj=self,
            academic_session_id=session_id,
            defaults={
                'minimum_subject_count': self.minimum_subject_count,
                'minimum_subjects_by_track': self.minimum_subjects_by_track or {},
            },
        )
        cache = getattr(self, '_session_curriculum_cache', None)
        if cache is not None:
            cache[session_id] = curriculum
        return curriculum

    def get_minimum_subject_count(self, track, academic_session=None):
        if academic_session is not None:
            session_id = getattr(academic_session, 'pk', academic_session)
            cache = getattr(self, '_session_curriculum_cache', None)
            if cache is None:
                cache = {}
                self._session_curriculum_cache = cache
            if session_id not in cache:
                cache[session_id] = self.session_curricula.filter(
                    academic_session_id=session_id
                ).only('minimum_subject_count', 'minimum_subjects_by_track').first()
            curriculum = cache[session_id]
            if curriculum:
                return curriculum.get_minimum_subject_count(track)
        return (self.minimum_subjects_by_track or {}).get(track, self.minimum_subject_count)

    def __str__(self) -> str:
        return self.name


class ClassSessionCurriculum(TimeStampedUUIDModel):
    """Session-specific class-level subject registration requirements."""

    academic_session = models.ForeignKey(
        AcademicSession,
        on_delete=models.PROTECT,
        related_name='class_curricula',
    )
    class_obj = models.ForeignKey(
        Class,
        on_delete=models.CASCADE,
        related_name='session_curricula',
    )
    minimum_subject_count = models.PositiveSmallIntegerField(default=1)
    minimum_subjects_by_track = models.JSONField(
        default=dict,
        blank=True,
        help_text='Session-specific minimum subject counts by academic track.',
    )

    class Meta:
        verbose_name = 'Class Session Curriculum'
        verbose_name_plural = 'Class Session Curricula'
        constraints = [
            models.UniqueConstraint(
                fields=['academic_session', 'class_obj'],
                name='uniq_sess_class_curric',
            )
        ]
        ordering = ['academic_session__start_date', 'class_obj__display_order']

    def clean(self):
        super().clean()
        if self.minimum_subject_count < 1:
            raise ValidationError({
                'minimum_subject_count': 'The minimum subject count must be at least one.'
            })
        allowed_tracks = {'SCIENCE', 'ARTS', 'COMMERCIAL', 'GENERAL'}
        if not isinstance(self.minimum_subjects_by_track, dict):
            raise ValidationError({
                'minimum_subjects_by_track': 'Track minimums must be a JSON object.'
            })
        invalid_tracks = set(self.minimum_subjects_by_track) - allowed_tracks
        if invalid_tracks:
            raise ValidationError({
                'minimum_subjects_by_track': f'Unknown academic track(s): {", ".join(sorted(invalid_tracks))}.'
            })
        for track, count in self.minimum_subjects_by_track.items():
            if not isinstance(count, int) or isinstance(count, bool) or count < 1:
                raise ValidationError({
                    'minimum_subjects_by_track': f'The minimum for {track} must be a whole number of at least one.'
                })

    def get_minimum_subject_count(self, track):
        return (self.minimum_subjects_by_track or {}).get(track, self.minimum_subject_count)

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.class_obj.name} curriculum ({self.academic_session.name})'


class ClassArm(TimeStampedUUIDModel):
    """
    Represents sub-divisions or streams of a class (e.g. Primary 1 Gold, Primary 1 Silver).
    """
    class_obj = models.ForeignKey(Class, on_delete=models.CASCADE, related_name='arms')
    name = models.CharField(max_length=50, help_text="e.g. Gold, Arm A, Ruby")
    code = models.CharField(max_length=20, blank=True, null=True)
    capacity = models.PositiveIntegerField(default=35, help_text="Maximum student capacity for this arm.")
    is_active = models.BooleanField(default=True)

    class Meta:
        verbose_name = 'Class Arm'
        verbose_name_plural = 'Class Arms'
        unique_together = ('class_obj', 'name')
        ordering = ['class_obj', 'name']

    def clean(self):
        super().clean()
        if self.capacity < 1:
            raise ValidationError({'capacity': 'Class arm capacity must be at least one student.'})
        if self.class_obj_id and self.is_active and not self.class_obj.is_active:
            raise ValidationError({'class_obj': 'An active class arm must belong to an active class.'})
        if self.pk and self.capacity is not None:
            settings_obj = SchoolSettings.objects.first()
            if settings_obj and settings_obj.current_session_id:
                active_count = self.arm_enrollments.filter(
                    academic_session_id=settings_obj.current_session_id,
                    status__in=['ENROLLED', 'REPEATING'],
                ).count()
                if self.capacity < active_count:
                    raise ValidationError({
                        'capacity': f'Capacity cannot be lower than the {active_count} active students already enrolled in this arm.'
                    })

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if self.pk and not self._state.adding:
                ClassArm.objects.select_for_update().filter(pk=self.pk).exists()
            self.full_clean()
            super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.class_obj.name} - {self.name}"


class Subject(TimeStampedUUIDModel):
    """
    Master repository of all subjects taught in the school.
    """
    class Category(models.TextChoices):
        SCIENCES = 'SCIENCES', 'Sciences'
        ARTS = 'ARTS', 'Arts & Humanities'
        COMMERCIAL = 'COMMERCIAL', 'Commercial'
        GENERAL = 'GENERAL', 'General / Compulsory'

    name = models.CharField(max_length=100, unique=True, help_text="e.g. Mathematics, Islamic Studies")
    code = models.CharField(max_length=20, unique=True, help_text="e.g. MTH-101")
    description = models.TextField(blank=True, null=True)
    category = models.CharField(max_length=30, choices=Category.choices, default=Category.GENERAL)
    is_active = models.BooleanField(default=True)

    class Meta:
        verbose_name = 'Subject'
        verbose_name_plural = 'Subjects'
        ordering = ['name']

    def __str__(self) -> str:
        return f"{self.name} ({self.code})"



def get_default_academic_session_id():
    """Resolve the configured current session for legacy ClassSubject creates."""
    settings_obj = SchoolSettings.objects.only('current_session_id').first()
    if settings_obj and settings_obj.current_session_id:
        return settings_obj.current_session_id
    current_id = AcademicSession.objects.filter(is_current=True).order_by(
        '-start_date'
    ).values_list('pk', flat=True).first()
    if current_id:
        return current_id
    return AcademicSession.objects.order_by('-start_date').values_list(
        'pk', flat=True
    ).first()


class ClassSubject(TimeStampedUUIDModel):
    """
    Through model defining which subjects are offered by which classes.
    """
    academic_session = models.ForeignKey(
        AcademicSession,
        on_delete=models.PROTECT,
        related_name='session_class_subjects',
        default=get_default_academic_session_id,
    )
    class_obj = models.ForeignKey(Class, on_delete=models.CASCADE, related_name='class_subjects')
    subject = models.ForeignKey(Subject, on_delete=models.CASCADE, related_name='subject_classes')
    is_compulsory = models.BooleanField(default=True)
    choice_group = models.CharField(
        max_length=80, blank=True, default='',
        help_text='Optional named group of alternative subjects. Leave blank for an independently selectable elective.'
    )
    choice_group_min_select = models.PositiveSmallIntegerField(
        default=0,
        help_text='Minimum number of subjects a student must select from this choice group.'
    )
    choice_group_max_select = models.PositiveSmallIntegerField(
        default=1,
        help_text='Maximum number of subjects a student may select from this choice group.'
    )
    available_tracks = models.JSONField(
        default=list, blank=True,
        help_text='Academic tracks allowed to select this subject. An empty list means all tracks.'
    )
    required_for_tracks = models.JSONField(
        default=list, blank=True,
        help_text='Academic tracks for which this subject is compulsory. is_compulsory applies to every track.'
    )
    display_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        verbose_name = 'Class Subject'
        verbose_name_plural = 'Class Subjects'
        constraints = [
            models.UniqueConstraint(
                fields=['academic_session', 'class_obj', 'subject'],
                name='unique_session_class_subject',
            )
        ]
        indexes = [
            models.Index(
                fields=['academic_session', 'class_obj', 'is_active'],
                name='class_subj_sess_cls_idx',
            )
        ]
        ordering = ['academic_session', 'class_obj', 'display_order']

    def clean(self):
        super().clean()
        if not self.academic_session_id:
            raise ValidationError({'academic_session': 'An academic session is required for a class subject.'})
        if self.choice_group and self.is_compulsory:
            raise ValidationError({
                'is_compulsory': 'A subject in an elective choice group cannot be compulsory for every track.'
            })
        if self.choice_group_min_select > self.choice_group_max_select:
            raise ValidationError({'choice_group_min_select': 'The minimum group selection cannot exceed the maximum.'})
        if not self.choice_group and (self.choice_group_min_select != 0 or self.choice_group_max_select != 1):
            raise ValidationError({'choice_group': 'Selection limits can only be set when a choice group is provided.'})
        if self.choice_group and self.choice_group_max_select < 1:
            raise ValidationError({'choice_group_max_select': 'A choice group must allow at least one selection.'})
        allowed_tracks = {'SCIENCE', 'ARTS', 'COMMERCIAL', 'GENERAL'}
        for field_name in ('available_tracks', 'required_for_tracks'):
            value = getattr(self, field_name) or []
            if not isinstance(value, list):
                raise ValidationError({field_name: 'Track selections must be a list.'})
            invalid_tracks = set(value) - allowed_tracks
            if invalid_tracks:
                raise ValidationError({field_name: f'Unknown academic track(s): {", ".join(sorted(invalid_tracks))}.'})
        if self.choice_group and self.required_for_tracks:
            raise ValidationError({'required_for_tracks': 'Use the choice-group minimum to require an alternative; individual subjects in a choice group cannot be compulsory.'})
        available_tracks = self.available_tracks or []
        required_tracks = self.required_for_tracks or []
        if available_tracks and not set(required_tracks).issubset(set(available_tracks)):
            raise ValidationError({'required_for_tracks': 'A subject cannot be compulsory for a track where it is unavailable.'})

    def is_available_for_track(self, track):
        # Junior Secondary has one common curriculum across all class arms.
        # Track metadata may remain on legacy JSS rows, but it must never
        # prevent a JSS student from receiving or viewing a class subject.
        if self.class_obj.education_level == Class.EducationLevel.JUNIOR_SECONDARY:
            return True
        return not self.available_tracks or track in self.available_tracks

    def is_required_for_track(self, track):
        # JSS compulsory status is class-wide, not dependent on the student's
        # stored academic_track. Senior Secondary keeps track-specific rules.
        if self.class_obj.education_level == Class.EducationLevel.JUNIOR_SECONDARY:
            return self.is_compulsory or 'GENERAL' in (self.required_for_tracks or [])
        return self.is_compulsory or track in (self.required_for_tracks or [])

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        compulsory_str = "Compulsory" if self.is_compulsory else "Elective"
        return f"{self.class_obj.name} -> {self.subject.name} ({compulsory_str})"

class TermCurriculumDraft(TimeStampedUUIDModel):
    """Versioned planning snapshot, deliberately not used by live registrations.

    A separate activation/release model will be introduced with term-level
    registration and assessment integration. Drafts never override a session.
    """
    academic_term = models.ForeignKey(
        AcademicTerm, on_delete=models.CASCADE, related_name='curriculum_drafts',
    )
    class_obj = models.ForeignKey(
        Class, on_delete=models.CASCADE, related_name='term_curriculum_drafts',
    )
    revision = models.PositiveIntegerField(default=1)
    minimum_subject_count = models.PositiveSmallIntegerField(default=1)
    minimum_subjects_by_track = models.JSONField(default=dict, blank=True)
    # Versioned, validated snapshot of subject UUIDs, labels, and proposed rules.
    # No foreign key to ClassSubject: removing a session offering must not
    # silently change historical plans or block existing session operations.
    subject_rules = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['academic_term', 'class_obj'],
                name='uniq_term_curriculum_draft',
            ),
        ]


class TermRegistrationPreparation(TimeStampedUUIDModel):
    """Isolated preparation for one saved curriculum revision; never live."""
    draft = models.ForeignKey(
        TermCurriculumDraft, on_delete=models.CASCADE, related_name='registration_preparations',
    )
    draft_revision = models.PositiveIntegerField()
    minimum_subject_count = models.PositiveSmallIntegerField()
    minimum_subjects_by_track = models.JSONField(default=dict, blank=True)
    subject_rules = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['draft', 'draft_revision'], name='uniq_term_prep_draft_revision',
            ),
        ]


class StagedTermRegistration(TimeStampedUUIDModel):
    """Proposed subject selection, scoped by a preparation and enrollment.

    No FK to ClassSubject and no change to the session registration flags.
    Cascade cleanup deliberately does not add a new enrollment deletion blocker.
    """
    preparation = models.ForeignKey(
        TermRegistrationPreparation, on_delete=models.CASCADE, related_name='registrations',
    )
    student_enrollment = models.ForeignKey(
        'students.StudentEnrollment', on_delete=models.CASCADE, related_name='staged_term_registrations',
    )
    academic_track = models.CharField(max_length=20)
    selected_subjects = models.JSONField(default=list, blank=True)
    confirmed = models.BooleanField(default=False)
    revision = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['preparation', 'student_enrollment'], name='uniq_term_prep_enrollment',
            ),
        ]


class TermSubjectOffering(TimeStampedUUIDModel):
    """Live subject offering for one class in one academic term.

    This is intentionally separate from ClassSubject, which remains the
    legacy session-level offering during the controlled migration.
    """
    academic_term = models.ForeignKey(
        AcademicTerm, on_delete=models.PROTECT, related_name='subject_offerings',
    )
    class_obj = models.ForeignKey(
        Class, on_delete=models.PROTECT, related_name='term_subject_offerings',
    )
    subject = models.ForeignKey(
        Subject, on_delete=models.PROTECT, related_name='term_subject_offerings',
    )
    is_assessed = models.BooleanField(default=True)
    is_compulsory = models.BooleanField(default=False)
    available_tracks = models.JSONField(default=list, blank=True)
    required_for_tracks = models.JSONField(default=list, blank=True)
    choice_group = models.CharField(max_length=80, blank=True, default='')
    choice_group_min_select = models.PositiveSmallIntegerField(default=0)
    choice_group_max_select = models.PositiveSmallIntegerField(default=1)
    display_order = models.PositiveIntegerField(default=0)
    curriculum_revision = models.PositiveIntegerField(default=1)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['academic_term', 'class_obj', 'display_order', 'subject__name']
        constraints = [
            models.UniqueConstraint(
                fields=['academic_term', 'class_obj', 'subject'],
                name='uniq_term_class_subject_offer',
            ),
        ]
        indexes = [
            models.Index(fields=['academic_term', 'class_obj', 'is_active'], name='term_offer_scope_idx'),
            models.Index(fields=['subject', 'academic_term', 'is_active'], name='term_offer_subject_idx'),
        ]

    def clean(self):
        super().clean()
        if self.academic_term_id and self.class_obj_id and self.academic_term.session_id is None:
            raise ValidationError({'academic_term': 'The academic term must belong to an academic session.'})
        if self.choice_group and self.is_compulsory:
            raise ValidationError({'is_compulsory': 'A subject in an elective choice group cannot be compulsory for every student.'})
        if self.choice_group_min_select > self.choice_group_max_select:
            raise ValidationError({'choice_group_min_select': 'The minimum cannot exceed the maximum.'})
        if not self.choice_group and self.choice_group_min_select != 0:
            raise ValidationError({'choice_group_min_select': 'A minimum selection only applies to a choice group.'})
        allowed = {'GENERAL', 'SCIENCE', 'ARTS', 'COMMERCIAL'}
        for field_name in ('available_tracks', 'required_for_tracks'):
            value = getattr(self, field_name) or []
            if not isinstance(value, list) or set(value) - allowed:
                raise ValidationError({field_name: 'Track selections contain invalid values.'})
        if self.available_tracks and not set(self.required_for_tracks or []).issubset(set(self.available_tracks)):
            raise ValidationError({'required_for_tracks': 'A subject cannot be compulsory where it is unavailable.'})

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)


class TermStudentRegistration(TimeStampedUUIDModel):
    """A student's independent registration container for one academic term."""
    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Draft'
        SUBMITTED = 'SUBMITTED', 'Submitted'
        CONFIRMED = 'CONFIRMED', 'Confirmed'

    academic_term = models.ForeignKey(
        AcademicTerm, on_delete=models.PROTECT, related_name='student_registrations',
    )
    student_enrollment = models.ForeignKey(
        'students.StudentEnrollment', on_delete=models.PROTECT, related_name='term_subject_registrations',
    )
    academic_track = models.CharField(max_length=20, default='GENERAL')
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT)
    submitted_at = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    source = models.CharField(max_length=20, default='CURRICULUM', choices=[
        ('CURRICULUM', 'Curriculum'), ('MIGRATION', 'Migration'), ('ADMIN', 'Administrator'),
    ])

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['academic_term', 'student_enrollment'],
                name='uniq_term_student_registration',
            ),
        ]
        indexes = [
            models.Index(fields=['academic_term', 'status'], name='term_reg_status_idx'),
            models.Index(fields=['student_enrollment', 'academic_term'], name='term_reg_enr_term_idx'),
        ]

    def clean(self):
        super().clean()
        if self.academic_term_id and self.student_enrollment_id:
            enrollment = self.student_enrollment
            if enrollment.academic_session_id != self.academic_term.session_id:
                raise ValidationError({'academic_term': 'The term must belong to the student enrollment session.'})

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)


class TermStudentSubject(TimeStampedUUIDModel):
    """A selected subject within a student's registration for one term."""
    registration = models.ForeignKey(
        TermStudentRegistration, on_delete=models.CASCADE, related_name='subjects',
    )
    offering = models.ForeignKey(
        TermSubjectOffering, on_delete=models.PROTECT, related_name='student_selections',
    )
    is_compulsory_snapshot = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['registration', 'offering'], name='uniq_term_registration_subject',
            ),
        ]
        indexes = [
            models.Index(fields=['offering', 'registration'], name='term_subj_selection_idx'),
        ]

    def clean(self):
        super().clean()
        if self.registration_id and self.offering_id:
            if self.registration.academic_term_id != self.offering.academic_term_id:
                raise ValidationError({'offering': 'The subject offering must belong to the same academic term.'})
            if self.registration.student_enrollment.class_obj_id != self.offering.class_obj_id:
                raise ValidationError({"offering": "The subject offering must belong to the student's enrolled class."})

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)


class TermCurriculumRelease(TimeStampedUUIDModel):
    """Durable, one-way curriculum switch for exactly one class and term.

    Created only by the controlled release command; not exposed for editing
    in the portal. The existence of this row selects the term pathway even
    with DEBUG disabled, including when that term later becomes historical.
    """
    academic_term = models.ForeignKey(
        AcademicTerm, on_delete=models.PROTECT, related_name='curriculum_releases',
    )
    class_obj = models.ForeignKey(
        Class, on_delete=models.PROTECT, related_name='term_curriculum_releases',
    )
    preparation = models.ForeignKey(
        TermRegistrationPreparation, on_delete=models.PROTECT, related_name='curriculum_releases',
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='+',
    )
    approved_by_identifier = models.CharField(max_length=254)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['academic_term', 'class_obj'], name='uniq_term_curriculum_release',
            ),
        ]

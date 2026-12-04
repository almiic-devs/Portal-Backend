from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from apps.core.models import TimeStampedUUIDModel
from apps.academics.models import AcademicSession, AcademicTerm
from apps.staff.models import TeacherAssignment


class Timetable(TimeStampedUUIDModel):
    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Draft'
        PUBLISHED = 'PUBLISHED', 'Published'
        ARCHIVED = 'ARCHIVED', 'Archived'

    session = models.ForeignKey(AcademicSession, on_delete=models.PROTECT, related_name='timetables')
    term = models.ForeignKey(AcademicTerm, on_delete=models.PROTECT, related_name='timetables')
    name = models.CharField(max_length=120, default='School Timetable')
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT, db_index=True)
    version = models.PositiveSmallIntegerField(default=1)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['session', 'term', 'version'], name='uniq_timetable_session_term_version')]
        indexes = [models.Index(fields=['session', 'term', 'status'], name='tt_session_term_status_idx')]

    def clean(self):
        super().clean()
        if self.session_id and self.term_id and self.term.session_id != self.session_id:
            raise ValidationError({'term': 'The selected term must belong to the selected academic session.'})
        if self.status == self.Status.PUBLISHED and self.pk and not self.periods.exists():
            raise ValidationError({'status': 'Configure at least one timetable period before publishing.'})

    def __str__(self):
        return f'{self.name} - {self.session.name} / {self.term.get_name_display()} (v{self.version})'


class TimetablePeriod(TimeStampedUUIDModel):
    class Day(models.IntegerChoices):
        MONDAY = 1, 'Monday'
        TUESDAY = 2, 'Tuesday'
        WEDNESDAY = 3, 'Wednesday'
        THURSDAY = 4, 'Thursday'
        FRIDAY = 5, 'Friday'
        SATURDAY = 6, 'Saturday'
        SUNDAY = 7, 'Sunday'

    class Kind(models.TextChoices):
        LESSON = 'LESSON', 'Lesson'
        BREAK = 'BREAK', 'Break'
        ASSEMBLY = 'ASSEMBLY', 'Assembly'
        OTHER = 'OTHER', 'Other activity'

    timetable = models.ForeignKey(Timetable, on_delete=models.CASCADE, related_name='periods')
    day_of_week = models.PositiveSmallIntegerField(choices=Day.choices)
    period_number = models.PositiveSmallIntegerField()
    label = models.CharField(max_length=80, blank=True)
    start_time = models.TimeField()
    end_time = models.TimeField()
    kind = models.CharField(max_length=12, choices=Kind.choices, default=Kind.LESSON)

    class Meta:
        ordering = ['day_of_week', 'period_number']
        constraints = [
            models.UniqueConstraint(fields=['timetable', 'day_of_week', 'period_number'], name='uniq_tt_day_period'),
            models.CheckConstraint(condition=Q(period_number__gte=1), name='tt_period_number_positive'),
            models.CheckConstraint(condition=Q(end_time__gt=models.F('start_time')), name='tt_period_end_after_start'),
        ]
        indexes = [models.Index(fields=['timetable', 'day_of_week', 'period_number'], name='tt_period_lookup_idx')]

    def clean(self):
        super().clean()
        if self.period_number is not None and self.period_number < 1:
            raise ValidationError({'period_number': 'Period number must be at least one.'})
        if self.start_time and self.end_time and self.end_time <= self.start_time:
            raise ValidationError({'end_time': 'Period end time must be later than its start time.'})
        if self.timetable_id and self.day_of_week and self.start_time and self.end_time:
            overlaps = TimetablePeriod.objects.filter(
                timetable_id=self.timetable_id,
                day_of_week=self.day_of_week,
                start_time__lt=self.end_time,
                end_time__gt=self.start_time,
            ).exclude(pk=self.pk)
            if overlaps.exists():
                raise ValidationError('This period overlaps another period on the same day.')

    def __str__(self):
        return f'{self.get_day_of_week_display()} P{self.period_number} ({self.start_time}-{self.end_time})'


class LessonRequirement(TimeStampedUUIDModel):
    timetable = models.ForeignKey(Timetable, on_delete=models.CASCADE, related_name='lesson_requirements')
    teacher_assignment = models.ForeignKey(TeacherAssignment, on_delete=models.PROTECT, related_name='timetable_requirements')
    lessons_per_week = models.PositiveSmallIntegerField(default=1)
    consecutive_periods = models.PositiveSmallIntegerField(default=1)
    is_active = models.BooleanField(default=True)
    notes = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['teacher_assignment__class_obj__display_order', 'teacher_assignment__subject__name']
        constraints = [
            models.UniqueConstraint(fields=['timetable', 'teacher_assignment'], name='uniq_tt_assignment_requirement'),
            models.CheckConstraint(condition=Q(lessons_per_week__gte=1), name='tt_lessons_per_week_positive'),
            models.CheckConstraint(condition=Q(consecutive_periods__gte=1), name='tt_consecutive_periods_positive'),
        ]

    def clean(self):
        super().clean()
        assignment = self.teacher_assignment if self.teacher_assignment_id else None
        if self.timetable_id and assignment:
            if assignment.academic_session_id != self.timetable.session_id:
                raise ValidationError({'teacher_assignment': 'The teaching assignment must belong to the timetable academic session.'})
            if not assignment.is_active:
                raise ValidationError({'teacher_assignment': 'Only active teaching assignments can be scheduled.'})
        if assignment and (assignment.assignment_type != TeacherAssignment.AssignmentType.SUBJECT_TEACHER or not assignment.subject_id):
            raise ValidationError({'teacher_assignment': 'Only active subject-teacher assignments can be scheduled as lessons.'})
        if self.lessons_per_week < 1 or self.consecutive_periods < 1:
            raise ValidationError('Lesson frequency and consecutive period count must be at least one.')

    def __str__(self):
        return f'{self.teacher_assignment} - {self.lessons_per_week} lesson(s)/week'


class TimetableEntry(TimeStampedUUIDModel):
    requirement = models.ForeignKey(LessonRequirement, on_delete=models.CASCADE, related_name='entries')
    period = models.ForeignKey(TimetablePeriod, on_delete=models.PROTECT, related_name='entries')

    class Meta:
        ordering = ['period__day_of_week', 'period__period_number']
        constraints = [models.UniqueConstraint(fields=['requirement', 'period'], name='uniq_tt_requirement_period')]
        indexes = [models.Index(fields=['period'], name='tt_entry_period_idx')]

    def clean(self):
        super().clean()
        if self.requirement_id and self.period_id and self.requirement.timetable_id != self.period.timetable_id:
            raise ValidationError('The lesson requirement and period must belong to the same timetable.')
        if self.period_id and self.period.kind != TimetablePeriod.Kind.LESSON:
            raise ValidationError({'period': 'Lessons can only be placed in lesson periods.'})

    def __str__(self):
        return f'{self.requirement} @ {self.period}'


class TeacherAvailability(TimeStampedUUIDModel):
    """A teacher-specific scheduling window for a timetable.

    Records with is_available=False block the interval. Records with
    is_available=True explicitly mark an allowed interval; the scheduling
    engine can interpret these as preferred/allowed windows in the next phase.
    Overlapping records for the same teacher, timetable and weekday are
    rejected so the configuration remains unambiguous.
    """
    timetable = models.ForeignKey(Timetable, on_delete=models.CASCADE, related_name='teacher_availability')
    staff = models.ForeignKey('staff.Staff', on_delete=models.CASCADE, related_name='timetable_availability')
    day_of_week = models.PositiveSmallIntegerField(choices=TimetablePeriod.Day.choices)
    start_time = models.TimeField()
    end_time = models.TimeField()
    is_available = models.BooleanField(default=False, help_text='When true, this is an explicitly allowed time window; when false, it is blocked.')
    notes = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['day_of_week', 'start_time']
        constraints = [models.CheckConstraint(condition=Q(end_time__gt=models.F('start_time')), name='tt_avail_end_after_start')]
        indexes = [models.Index(fields=['timetable', 'staff', 'day_of_week'], name='tt_avail_lookup_idx')]

    def clean(self):
        super().clean()
        if self.start_time and self.end_time and self.end_time <= self.start_time:
            raise ValidationError({'end_time': 'End time must be later than start time.'})
        if self.timetable_id and self.staff_id and self.day_of_week and self.start_time and self.end_time:
            overlaps = TeacherAvailability.objects.filter(
                timetable_id=self.timetable_id, staff_id=self.staff_id,
                day_of_week=self.day_of_week, start_time__lt=self.end_time,
                end_time__gt=self.start_time,
            ).exclude(pk=self.pk)
            if overlaps.exists():
                raise ValidationError('This availability window overlaps another window for this teacher on the same day.')
        if self.timetable_id and self.staff_id:
            if not TeacherAssignment.objects.filter(
                staff_id=self.staff_id, academic_session_id=self.timetable.session_id, is_active=True
            ).exists():
                raise ValidationError({'staff': 'The teacher has no active teaching assignment in this timetable session.'})

    def __str__(self):
        state = 'Available' if self.is_available else 'Unavailable'
        return f'{self.staff} - {state} ({self.get_day_of_week_display()} {self.start_time}-{self.end_time})'


class TimetableNotification(TimeStampedUUIDModel):
    """In-app notice that a published timetable version is available."""
    recipient = models.ForeignKey(
        'accounts.User', on_delete=models.CASCADE, related_name='timetable_notifications'
    )
    timetable = models.ForeignKey(
        Timetable, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='publication_notifications'
    )
    title = models.CharField(max_length=160)
    message = models.CharField(max_length=500)
    is_read = models.BooleanField(default=False, db_index=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['recipient', 'timetable'],
                condition=Q(timetable__isnull=False),
                name='uniq_tt_notice_recipient_version',
            )
        ]
        indexes = [models.Index(fields=['recipient', 'is_read', '-created_at'], name='tt_notice_user_read_idx')]

    def __str__(self):
        return f'{self.title} - {self.recipient}'

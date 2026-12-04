from rest_framework import serializers
from .models import Timetable, TimetablePeriod, LessonRequirement, TimetableEntry, TeacherAvailability, TimetableNotification


class TimetableSerializer(serializers.ModelSerializer):
    session_name = serializers.CharField(source='session.name', read_only=True)
    term_name = serializers.CharField(source='term.get_name_display', read_only=True)
    period_count = serializers.IntegerField(source='_period_count', read_only=True)
    requirement_count = serializers.IntegerField(source='_requirement_count', read_only=True)

    class Meta:
        model = Timetable
        fields = ['id', 'session', 'session_name', 'term', 'term_name', 'name', 'status', 'version', 'notes', 'period_count', 'requirement_count', 'created_at', 'updated_at']
        read_only_fields = ['id', 'status', 'version', 'created_at', 'updated_at']

    def validate(self, attrs):
        session = attrs.get('session', getattr(self.instance, 'session', None))
        term = attrs.get('term', getattr(self.instance, 'term', None))
        if session and term and term.session_id != session.id:
            raise serializers.ValidationError({'term': 'The selected term must belong to the selected academic session.'})
        return attrs


class TimetablePeriodSerializer(serializers.ModelSerializer):
    day_name = serializers.CharField(source='get_day_of_week_display', read_only=True)

    class Meta:
        model = TimetablePeriod
        fields = ['id', 'timetable', 'day_of_week', 'day_name', 'period_number', 'label', 'start_time', 'end_time', 'kind', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate(self, attrs):
        start = attrs.get('start_time', getattr(self.instance, 'start_time', None))
        end = attrs.get('end_time', getattr(self.instance, 'end_time', None))
        number = attrs.get('period_number', getattr(self.instance, 'period_number', None))
        if number is not None and number < 1:
            raise serializers.ValidationError({'period_number': 'Period number must be at least one.'})
        if start and end and end <= start:
            raise serializers.ValidationError({'end_time': 'End time must be later than start time.'})
        timetable = attrs.get('timetable', getattr(self.instance, 'timetable', None))
        day = attrs.get('day_of_week', getattr(self.instance, 'day_of_week', None))
        if timetable and day and start and end:
            overlaps = TimetablePeriod.objects.filter(
                timetable=timetable, day_of_week=day, start_time__lt=end, end_time__gt=start
            )
            if self.instance:
                overlaps = overlaps.exclude(pk=self.instance.pk)
            if overlaps.exists():
                raise serializers.ValidationError('This period overlaps another period on the same day.')
        return attrs


class LessonRequirementSerializer(serializers.ModelSerializer):
    class_label = serializers.CharField(source='teacher_assignment.class_obj.name', read_only=True)
    arm_label = serializers.CharField(source='teacher_assignment.class_arm.name', read_only=True, allow_null=True)
    subject_label = serializers.CharField(source='teacher_assignment.subject.name', read_only=True, allow_null=True)
    teacher_label = serializers.CharField(source='teacher_assignment.staff.user.get_full_name', read_only=True)
    teacher_id = serializers.CharField(source='teacher_assignment.staff_id', read_only=True)
    teacher_login_id = serializers.CharField(source='teacher_assignment.staff.user.login_id', read_only=True)

    class Meta:
        model = LessonRequirement
        fields = ['id', 'timetable', 'teacher_assignment', 'class_label', 'arm_label', 'subject_label', 'teacher_label', 'teacher_id', 'teacher_login_id', 'lessons_per_week', 'consecutive_periods', 'is_active', 'notes', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate(self, attrs):
        timetable = attrs.get('timetable', getattr(self.instance, 'timetable', None))
        assignment = attrs.get('teacher_assignment', getattr(self.instance, 'teacher_assignment', None))
        if timetable and assignment:
            if assignment.academic_session_id != timetable.session_id:
                raise serializers.ValidationError({'teacher_assignment': 'Teaching assignment belongs to a different academic session.'})
            if not assignment.is_active:
                raise serializers.ValidationError({'teacher_assignment': 'Only active teaching assignments can be scheduled.'})
            if assignment.assignment_type != 'SUBJECT_TEACHER' or not assignment.subject_id:
                raise serializers.ValidationError({'teacher_assignment': 'Only subject-teacher assignments can be added as lesson requirements.'})
        if attrs.get('lessons_per_week', getattr(self.instance, 'lessons_per_week', 1)) < 1:
            raise serializers.ValidationError({'lessons_per_week': 'Must be at least one.'})
        if attrs.get('consecutive_periods', getattr(self.instance, 'consecutive_periods', 1)) < 1:
            raise serializers.ValidationError({'consecutive_periods': 'Must be at least one.'})
        return attrs


class TimetableEntrySerializer(serializers.ModelSerializer):
    class Meta:
        model = TimetableEntry
        fields = ['id', 'requirement', 'period', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate(self, attrs):
        requirement = attrs.get('requirement', getattr(self.instance, 'requirement', None))
        period = attrs.get('period', getattr(self.instance, 'period', None))
        if requirement and period and requirement.timetable_id != period.timetable_id:
            raise serializers.ValidationError('The requirement and period must belong to the same timetable.')
        if period and period.kind != TimetablePeriod.Kind.LESSON:
            raise serializers.ValidationError({'period': 'Lessons can only be assigned to lesson periods.'})
        return attrs


class TeacherAvailabilitySerializer(serializers.ModelSerializer):
    staff_name = serializers.CharField(source='staff.__str__', read_only=True)
    staff_login_id = serializers.CharField(source='staff.user.login_id', read_only=True)
    day_name = serializers.CharField(source='get_day_of_week_display', read_only=True)

    class Meta:
        model = TeacherAvailability
        fields = ['id', 'timetable', 'staff', 'staff_name', 'staff_login_id', 'day_of_week', 'day_name', 'start_time', 'end_time', 'is_available', 'notes', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate(self, attrs):
        timetable = attrs.get('timetable', getattr(self.instance, 'timetable', None))
        staff = attrs.get('staff', getattr(self.instance, 'staff', None))
        day = attrs.get('day_of_week', getattr(self.instance, 'day_of_week', None))
        start = attrs.get('start_time', getattr(self.instance, 'start_time', None))
        end = attrs.get('end_time', getattr(self.instance, 'end_time', None))
        if start and end and end <= start:
            raise serializers.ValidationError({'end_time': 'End time must be later than start time.'})
        if timetable and staff and day and start and end:
            overlaps = TeacherAvailability.objects.filter(timetable=timetable, staff=staff, day_of_week=day, start_time__lt=end, end_time__gt=start)
            if self.instance:
                overlaps = overlaps.exclude(pk=self.instance.pk)
            if overlaps.exists():
                raise serializers.ValidationError('This availability window overlaps another window for this teacher on the same day.')
            if not staff.teaching_assignments.filter(academic_session_id=timetable.session_id, is_active=True).exists():
                raise serializers.ValidationError({'staff': 'The teacher has no active teaching assignment in this timetable session.'})
        return attrs


class TimetableNotificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = TimetableNotification
        fields = ['id', 'title', 'message', 'is_read', 'read_at', 'timetable', 'created_at']
        read_only_fields = fields

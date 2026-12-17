from rest_framework import serializers
from django.core.exceptions import ValidationError as DjangoValidationError
from apps.academics.models import ClassSubject, TermSubjectOffering
from .term_subjects import term_curriculum_is_active, get_term_offering, get_confirmed_term_subject_enrollment_ids
from apps.students.models import StudentEnrollmentSubject
from .models import (
    Examination,
    AssessmentComponent,
    GradingScale,
    PassMarkConfiguration,
    StudentScore,
    ScoreCorrectionRequest,
    StudentResult,
    StudentTermSummary,
    ResultWorkflowAudit,
    ResultWorkflowStatus,
    ResultPublicationHold,
)
from .report_card_constants import AFFECTIVE_TRAITS, PSYCHOMOTOR_TRAITS
from .report_card_utils import report_card_details_complete


def _validate_model_clean(instance):
    try:
        instance.clean()
    except DjangoValidationError as exc:
        detail = getattr(exc, 'message_dict', None) or exc.messages
        raise serializers.ValidationError(detail) from exc


class ExaminationSerializer(serializers.ModelSerializer):
    session_name = serializers.ReadOnlyField(source='academic_session.name')
    term_name = serializers.ReadOnlyField(source='academic_term.get_name_display')

    class Meta:
        model = Examination
        fields = [
            'id', 'name', 'examination_type', 'academic_session', 'session_name',
            'academic_term', 'term_name', 'applicable_classes', 'start_date',
            'end_date', 'total_school_days', 'status', 'is_active', 'instructions', 'remarks',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate(self, attrs):
        instance = self.instance.__class__.objects.get(pk=self.instance.pk) if self.instance else Examination()
        for attr, value in attrs.items():
            # Many-to-many fields cannot be assigned directly to a model
            # instance before it has been saved. ModelSerializer.create/update
            # applies these values with the related manager's .set() after
            # saving the Examination instance.
            model_field = Examination._meta.get_field(attr)
            if model_field.many_to_many:
                continue
            setattr(instance, attr, value)
        if self.instance:
            linked_summaries = StudentTermSummary.objects.filter(examination=self.instance)
            if linked_summaries.exists():
                if 'academic_session' in attrs and attrs['academic_session'].pk != self.instance.academic_session_id:
                    raise serializers.ValidationError({
                        'academic_session': 'The academic session cannot be changed after this examination has been used on student report cards.'
                    })
                if 'academic_term' in attrs and attrs['academic_term'].pk != self.instance.academic_term_id:
                    raise serializers.ValidationError({
                        'academic_term': 'The academic term cannot be changed after this examination has been used on student report cards.'
                    })
                if 'applicable_classes' in attrs:
                    selected_class_ids = {item.pk for item in attrs['applicable_classes']}
                    if selected_class_ids and linked_summaries.exclude(student_enrollment__class_obj_id__in=selected_class_ids).exists():
                        raise serializers.ValidationError({
                            'applicable_classes': 'The applicable classes cannot exclude a class that already has linked student report cards.'
                        })

                if 'total_school_days' in attrs:
                    configured_days = attrs['total_school_days']
                    if configured_days is None:
                        raise serializers.ValidationError({
                            'total_school_days': 'Total school days cannot be cleared after this examination has been used on student report cards.'
                        })
                    if linked_summaries.filter(attendance_days_absent__gt=configured_days).exists():
                        raise serializers.ValidationError({
                            "total_school_days": "Total school days cannot be lower than a linked student's recorded days absent."
                        })
                    legacy_rows = linked_summaries.filter(
                        attendance_days_absent__isnull=True,
                        attendance_total_school_days__isnull=False,
                        attendance_days_present__isnull=False,
                    ).only('attendance_total_school_days', 'attendance_days_present')
                    if any(
                        row.attendance_total_school_days - row.attendance_days_present > configured_days
                        for row in legacy_rows
                    ):
                        raise serializers.ValidationError({
                            "total_school_days": "Total school days cannot be lower than a linked student's previously recorded days absent."
                        })
        _validate_model_clean(instance)
        return attrs


class AssessmentComponentSerializer(serializers.ModelSerializer):
    session_name = serializers.ReadOnlyField(source='academic_session.name')
    term_name = serializers.ReadOnlyField(source='academic_term.get_name_display')
    class_name = serializers.ReadOnlyField(source='class_obj.name')

    class Meta:
        model = AssessmentComponent
        fields = [
            'id', 'academic_session', 'session_name', 'academic_term', 'term_name',
            'class_obj', 'class_name', 'category', 'name', 'code',
            'maximum_score', 'weight_percentage', 'display_order', 'is_active',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate(self, attrs):
        instance = self.instance.__class__.objects.get(pk=self.instance.pk) if self.instance else AssessmentComponent()
        for attr, value in attrs.items():
            setattr(instance, attr, value)
        _validate_model_clean(instance)
        return attrs


class GradingScaleSerializer(serializers.ModelSerializer):
    class Meta:
        model = GradingScale
        fields = [
            'id', 'academic_session', 'education_level', 'grade_letter',
            'min_score', 'max_score', 'grade_point', 'remark', 'is_active',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate(self, attrs):
        instance = self.instance.__class__.objects.get(pk=self.instance.pk) if self.instance else GradingScale()
        for attr, value in attrs.items():
            setattr(instance, attr, value)
        _validate_model_clean(instance)
        return attrs


class PassMarkConfigurationSerializer(serializers.ModelSerializer):
    session_name = serializers.ReadOnlyField(source='academic_session.name')
    education_level_display = serializers.ReadOnlyField(source='get_education_level_display')

    class Meta:
        model = PassMarkConfiguration
        fields = [
            'id', 'academic_session', 'session_name', 'education_level',
            'education_level_display', 'pass_mark', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'session_name', 'education_level_display', 'created_at', 'updated_at']

    def validate(self, attrs):
        instance = (
            PassMarkConfiguration.objects.get(pk=self.instance.pk)
            if self.instance else PassMarkConfiguration()
        )
        for attr, value in attrs.items():
            setattr(instance, attr, value)

        if self.instance:
            if instance.academic_session_id != self.instance.academic_session_id:
                raise serializers.ValidationError({
                    'academic_session': 'The academic-session scope cannot be changed after a pass mark is created.'
                })
            if instance.education_level != self.instance.education_level:
                raise serializers.ValidationError({
                    'education_level': 'The education-level scope cannot be changed after a pass mark is created.'
                })

        _validate_model_clean(instance)
        return attrs


class StudentScoreSerializer(serializers.ModelSerializer):
    student_id = serializers.ReadOnlyField(source='student_enrollment.student.id')
    admission_number = serializers.ReadOnlyField(source='student_enrollment.student.user.login_id')
    student_name = serializers.SerializerMethodField()
    subject_name = serializers.ReadOnlyField(source='subject.name')
    subject_code = serializers.ReadOnlyField(source='subject.code')
    component_code = serializers.ReadOnlyField(source='assessment_component.code')
    weighted_score = serializers.DecimalField(max_digits=5, decimal_places=2, read_only=True)

    class Meta:
        model = StudentScore
        fields = [
            'id', 'student_enrollment', 'student_id', 'admission_number', 'student_name',
            'academic_term', 'subject', 'subject_name', 'subject_code',
            'assessment_component', 'component_code', 'examination',
            'score', 'is_absent', 'is_exempted', 'max_score_snapshot',
            'weight_snapshot', 'weighted_score', 'status', 'entered_by',
            'last_modified_by', 'submitted_at', 'remarks', 'created_at', 'updated_at',
        ]
        read_only_fields = [
            'id', 'max_score_snapshot', 'weight_snapshot', 'weighted_score',
            'status', 'entered_by', 'last_modified_by', 'submitted_at',
            'created_at', 'updated_at',
        ]

    def validate(self, attrs):
        """Validate cross-model score relationships for the admin CRUD path.

        Teacher score entry is handled by the stricter bulk-entry service. The
        generic serializer remains available to administrators, so it must
        enforce the same basic term, class, component and score constraints.
        """
        instance = self.instance.__class__.objects.get(pk=self.instance.pk) if self.instance else StudentScore()
        for field, value in attrs.items():
            setattr(instance, field, value)

        enrollment = instance.student_enrollment
        academic_term = instance.academic_term
        subject = instance.subject
        component = instance.assessment_component

        if self.instance is None:
            if not enrollment.class_obj.is_active:
                raise serializers.ValidationError({'student_enrollment': 'Scores cannot be created for an inactive class.'})
            if enrollment.class_arm_id and not enrollment.class_arm.is_active:
                raise serializers.ValidationError({'student_enrollment': 'Scores cannot be created for an inactive class arm.'})

        if academic_term.session_id != enrollment.academic_session_id:
            raise serializers.ValidationError({
                'academic_term': "Term does not match the student's enrollment session."
            })

        if component.academic_term_id != academic_term.id:
            raise serializers.ValidationError({
                'assessment_component': 'Assessment component does not belong to the selected term.'
            })

        if component.academic_session_id != academic_term.session_id:
            raise serializers.ValidationError({
                'assessment_component': 'Assessment component does not belong to the selected academic session.'
            })

        if component.class_obj_id and component.class_obj_id != enrollment.class_obj_id:
            raise serializers.ValidationError({
                'assessment_component': 'Assessment component is restricted to a different class.'
            })

        if term_curriculum_is_active(academic_term, enrollment.class_obj):
            offering = get_term_offering(academic_term, enrollment.class_obj, subject)
            if offering is None or not offering.is_assessed:
                raise serializers.ValidationError({'subject': 'The subject is not offered and assessed for this class and term.'})
            eligible_ids = get_confirmed_term_subject_enrollment_ids(
                academic_term, enrollment.class_obj, offering, enrollment_ids=[enrollment.id],
            )
            if enrollment.id not in eligible_ids:
                raise serializers.ValidationError({'student_enrollment': 'The student does not have a confirmed registration for this subject in the selected term.'})
        else:
            class_subject = ClassSubject.objects.filter(
                academic_session=enrollment.academic_session, class_obj=enrollment.class_obj,
                subject=subject, is_active=True, subject__is_active=True,
            ).first()
            if class_subject is None or not class_subject.is_available_for_track(enrollment.academic_track):
                raise serializers.ValidationError({'subject': 'The selected subject is not available for the student\'s academic track.'})
            if not enrollment.subjects_submitted or not enrollment.subjects_confirmed:
                raise serializers.ValidationError({'student_enrollment': 'The student subject registration must be submitted and administrator-confirmed before score entry.'})
            if not StudentEnrollmentSubject.objects.filter(student_enrollment=enrollment, class_subject=class_subject).exists():
                raise serializers.ValidationError({'student_enrollment': 'The student is not registered for this subject.'})

        if instance.score is not None:
            maximum_allowed = instance.max_score_snapshot or component.maximum_score
            if instance.score > maximum_allowed:
                raise serializers.ValidationError({
                    'score': f'Entered score cannot exceed the maximum score ({maximum_allowed}).'
                })

        if self.instance is None and not component.is_active:
            raise serializers.ValidationError({
                'assessment_component': 'Scores cannot be created for an inactive assessment component.'
            })

        if instance.examination_id:
            examination = instance.examination
            if (
                examination.academic_session_id != academic_term.session_id
                or examination.academic_term_id != academic_term.id
            ):
                raise serializers.ValidationError({
                    'examination': 'Examination does not belong to the selected academic term and session.'
                })

        try:
            instance.clean()
        except DjangoValidationError as exc:
            detail = getattr(exc, 'message_dict', None) or exc.messages
            raise serializers.ValidationError(detail) from exc

        return attrs

    def get_student_name(self, obj) -> str:
        s = obj.student_enrollment.student
        return f"{s.last_name}, {s.first_name} {s.middle_name or ''}".strip()


class SingleScoreEntryInputSerializer(serializers.Serializer):
    student_enrollment = serializers.UUIDField(required=True)
    score = serializers.DecimalField(max_digits=5, decimal_places=2, required=False, allow_null=True)
    is_absent = serializers.BooleanField(default=False)
    is_exempted = serializers.BooleanField(default=False)
    remarks = serializers.CharField(max_length=255, required=False, allow_blank=True)

    def validate(self, attrs):
        if attrs.get('is_absent') and attrs.get('is_exempted'):
            raise serializers.ValidationError('A student cannot be marked both absent and exempted for the same assessment.')
        if not attrs.get('is_absent') and not attrs.get('is_exempted') and attrs.get('score') is None:
            raise serializers.ValidationError({'score': 'A numeric score is required unless the student is absent or exempted.'})
        return attrs


class BulkScoreEntrySerializer(serializers.Serializer):
    academic_term = serializers.UUIDField(required=True)
    class_obj = serializers.UUIDField(required=True)
    class_arm = serializers.UUIDField(required=False, allow_null=True)
    subject = serializers.UUIDField(required=True)
    assessment_component = serializers.UUIDField(required=True)
    scores = SingleScoreEntryInputSerializer(many=True, min_length=1)

    def validate_scores(self, scores):
        enrollment_ids = [entry['student_enrollment'] for entry in scores]
        if len(enrollment_ids) != len(set(enrollment_ids)):
            raise serializers.ValidationError('Each student enrollment can appear only once in a bulk-entry request.')
        return scores


class SubjectScoreSubmitSerializer(serializers.Serializer):
    academic_term = serializers.UUIDField(required=True)
    class_obj = serializers.UUIDField(required=True)
    class_arm = serializers.UUIDField(required=False, allow_null=True)
    subject = serializers.UUIDField(required=True)


class ClassResultComputeSerializer(serializers.Serializer):
    academic_term = serializers.UUIDField(required=True)
    class_obj = serializers.UUIDField(required=True)
    class_arm = serializers.UUIDField(required=False, allow_null=True)
    allow_incomplete_assessments = serializers.BooleanField(required=False, default=False)


class ClassResultWorkflowSerializer(serializers.Serializer):
    academic_term = serializers.UUIDField(required=True)
    class_obj = serializers.UUIDField(required=True)
    class_arm = serializers.UUIDField(required=False, allow_null=True)
    target_status = serializers.ChoiceField(choices=ResultWorkflowStatus.choices, required=True)
    reason = serializers.CharField(required=False, allow_blank=True)
    allow_incomplete_assessments = serializers.BooleanField(required=False, default=False)


class ClassResultComputationResetSerializer(serializers.Serializer):
    academic_term = serializers.UUIDField(required=True)
    class_obj = serializers.UUIDField(required=True)
    reason = serializers.CharField(required=True, allow_blank=False, trim_whitespace=True, min_length=10, max_length=1000)


class StudentResultSerializer(serializers.ModelSerializer):
    student_id = serializers.ReadOnlyField(source='student_enrollment.student.id')
    admission_number = serializers.ReadOnlyField(source='student_enrollment.student.user.login_id')
    student_name = serializers.SerializerMethodField()
    subject_name = serializers.ReadOnlyField(source='subject.name')
    subject_code = serializers.ReadOnlyField(source='subject.code')

    class Meta:
        model = StudentResult
        fields = [
            'id', 'student_enrollment', 'student_id', 'admission_number', 'student_name',
            'academic_term', 'subject', 'subject_name', 'subject_code',
            'ca_total', 'exam_score', 'total_score', 'grade', 'grade_point',
            'remark', 'subject_position', 'class_highest', 'class_lowest',
            'class_average', 'is_incomplete', 'status', 'computed_at',
        ]
        read_only_fields = fields

    def get_student_name(self, obj) -> str:
        s = obj.student_enrollment.student
        return f"{s.last_name}, {s.first_name} {s.middle_name or ''}".strip()


class StudentTermSummarySerializer(serializers.ModelSerializer):
    student_id = serializers.ReadOnlyField(source='student_enrollment.student.id')
    admission_number = serializers.ReadOnlyField(source='student_enrollment.student.user.login_id')
    student_name = serializers.SerializerMethodField()
    session_name = serializers.ReadOnlyField(source='student_enrollment.academic_session.name')
    term_name = serializers.ReadOnlyField(source='academic_term.get_name_display')
    class_name = serializers.ReadOnlyField(source='student_enrollment.class_obj.name')
    class_arm_name = serializers.ReadOnlyField(source='student_enrollment.class_arm.name')
    subject_results = serializers.SerializerMethodField()
    report_card_details_complete = serializers.SerializerMethodField()

    class Meta:
        model = StudentTermSummary
        fields = [
            'id', 'student_enrollment', 'student_id', 'admission_number', 'student_name',
            'session_name', 'academic_term', 'term_name', 'class_name', 'class_arm_name',
            'examination', 'attendance_total_school_days', 'attendance_days_present',
            'attendance_days_absent', 'affective_assessment', 'psychomotor_assessment',
            'subjects_offered', 'subjects_passed', 'total_score', 'average_score',
            'gpa', 'class_position', 'arm_position', 'total_students_in_class',
            'teacher_remarks', 'principal_remarks', 'status', 'approved_by',
            'approved_at', 'published_by', 'published_at', 'subject_results',
            'report_card_details_complete',
        ]
        read_only_fields = [
            'id', 'student_enrollment', 'academic_term', 'subjects_offered',
            'subjects_passed', 'total_score', 'average_score', 'gpa',
            'class_position', 'arm_position', 'total_students_in_class',
            'status', 'approved_by', 'approved_at', 'published_by', 'published_at',
            'examination', 'attendance_total_school_days', 'attendance_days_present',
            'attendance_days_absent', 'affective_assessment', 'psychomotor_assessment',
        ]

    def get_student_name(self, obj) -> str:
        s = obj.student_enrollment.student
        return f"{s.last_name}, {s.first_name} {s.middle_name or ''}".strip()

    def get_subject_results(self, obj) -> list[dict]:
        # StudentTermSummaryViewSet prefetches all subject results for the
        # page's enrollments in one query. Filter the prefetched collection
        # by this summary's term without issuing a per-summary query.
        results = getattr(
            obj.student_enrollment,
            '_prefetched_subject_results',
            None,
        )
        if results is None:
            # Preserve correctness for serializer use outside the optimised
            # viewset (for example, isolated serializer usage in tests).
            results = StudentResult.objects.filter(
                student_enrollment=obj.student_enrollment,
                academic_term=obj.academic_term,
            ).select_related('subject').order_by('subject__name')
        else:
            results = [
                result for result in results
                if result.academic_term_id == obj.academic_term_id
            ]
        return StudentResultSerializer(results, many=True).data

    def get_report_card_details_complete(self, obj) -> bool:
        return report_card_details_complete(obj)


class ReportCardAssessmentUpdateSerializer(serializers.Serializer):
    """Validate one student's report-card details without changing computed marks."""

    examination = serializers.PrimaryKeyRelatedField(
        queryset=Examination.objects.filter(is_active=True), required=False,
    )
    # Kept for compatibility with older clients. New clients send examination + days absent.
    attendance_total_school_days = serializers.IntegerField(
        required=False, allow_null=True, min_value=0, max_value=366,
    )
    attendance_days_present = serializers.IntegerField(
        required=False, allow_null=True, min_value=0, max_value=366,
    )
    attendance_days_absent = serializers.IntegerField(
        required=False, allow_null=True, min_value=0, max_value=366,
    )
    affective_assessment = serializers.DictField(
        child=serializers.IntegerField(min_value=1, max_value=5), required=False,
    )
    psychomotor_assessment = serializers.DictField(
        child=serializers.IntegerField(min_value=1, max_value=5), required=False,
    )
    teacher_remarks = serializers.CharField(
        required=False, allow_blank=True, max_length=2000, trim_whitespace=True,
    )

    def validate(self, attrs):
        summary = self.context.get('summary')
        examination = attrs.get('examination')
        if examination:
            enrollment = summary.student_enrollment
            if (
                examination.academic_term_id != summary.academic_term_id
                or examination.academic_session_id != enrollment.academic_session_id
            ):
                raise serializers.ValidationError({
                    'examination': 'The selected examination must belong to this student report card academic session and term.'
                })
            if examination.total_school_days is None:
                raise serializers.ValidationError({
                    'examination': 'The administrator must set total school days in Examination Setup before report cards can be completed.'
                })
            if examination.applicable_classes.exists() and not examination.applicable_classes.filter(pk=enrollment.class_obj_id).exists():
                raise serializers.ValidationError({
                    "examination": "The selected examination does not apply to this student's class."
                })
            attrs['attendance_total_school_days'] = examination.total_school_days
            existing_absent = summary.attendance_days_absent
            if existing_absent is None and summary.attendance_total_school_days is not None and summary.attendance_days_present is not None:
                existing_absent = summary.attendance_total_school_days - summary.attendance_days_present
            absent = attrs.get('attendance_days_absent', existing_absent)
            if absent is None:
                raise serializers.ValidationError({"attendance_days_absent": "Enter the student's days absent for this examination."})
            attrs['attendance_days_absent'] = absent
            if absent > examination.total_school_days:
                raise serializers.ValidationError({'attendance_days_absent': 'Days absent cannot exceed total school days.'})
            attrs['attendance_days_present'] = examination.total_school_days - absent
            attrs['examination'] = examination
        elif 'attendance_days_absent' in attrs:
            raise serializers.ValidationError({
                'examination': 'Select the examination configured by the administrator before entering days absent.'
            })
        else:
            total_days = attrs.get('attendance_total_school_days', summary.attendance_total_school_days if summary else None)
            days_present = attrs.get('attendance_days_present', summary.attendance_days_present if summary else None)
            if (total_days is None) != (days_present is None):
                raise serializers.ValidationError({
                    'attendance': 'For legacy attendance updates, enter both total school days and days present, or leave both blank.'
                })
            if total_days is not None and days_present is not None and days_present > total_days:
                raise serializers.ValidationError({'attendance_days_present': 'Days present cannot exceed total school days.'})
            if 'attendance_total_school_days' in attrs or 'attendance_days_present' in attrs:
                attrs['attendance_days_absent'] = (total_days - days_present) if total_days is not None and days_present is not None else None

        for field, allowed_traits in (
            ('affective_assessment', AFFECTIVE_TRAITS),
            ('psychomotor_assessment', PSYCHOMOTOR_TRAITS),
        ):
            if field not in attrs:
                continue
            values = attrs[field]
            unknown = sorted(set(values) - set(allowed_traits))
            if unknown:
                raise serializers.ValidationError({field: f'Unknown trait(s): {", ".join(unknown)}.'})
            attrs[field] = {trait: values.get(trait, '') for trait in allowed_traits}
        return attrs


class BulkStudentReportCardAssessmentInputSerializer(serializers.Serializer):
    summary_id = serializers.UUIDField(required=True)
    # Drafts may omit fields while a teacher is still working. Attendance is
    # nevertheless persisted as an integer (the frontend defaults it to zero).
    attendance_days_absent = serializers.IntegerField(min_value=0, max_value=366, required=False)
    affective_assessment = serializers.DictField(
        child=serializers.IntegerField(min_value=1, max_value=5), required=False, default=dict,
    )
    psychomotor_assessment = serializers.DictField(
        child=serializers.IntegerField(min_value=1, max_value=5), required=False, default=dict,
    )
    teacher_remarks = serializers.CharField(
        max_length=2000, allow_blank=True, required=False,
        trim_whitespace=True,
    )

    def validate(self, attrs):
        for field, allowed_traits in (
            ('affective_assessment', AFFECTIVE_TRAITS),
            ('psychomotor_assessment', PSYCHOMOTOR_TRAITS),
        ):
            values = attrs.get(field, {})
            unknown = sorted(set(values) - set(allowed_traits))
            if unknown:
                raise serializers.ValidationError({field: f'Unknown traits: {", ".join(unknown)}.'})
        return attrs


class BulkReportCardAssessmentSerializer(serializers.Serializer):
    academic_term = serializers.UUIDField(required=True)
    class_obj = serializers.UUIDField(required=True)
    class_arm = serializers.UUIDField(required=False, allow_null=True)
    examination = serializers.PrimaryKeyRelatedField(queryset=Examination.objects.filter(is_active=True))
    save_mode = serializers.ChoiceField(choices=('DRAFT', 'COMPLETE'), required=False, default='COMPLETE')
    students = BulkStudentReportCardAssessmentInputSerializer(many=True, min_length=1)

    def validate(self, attrs):
        summary_ids = [item['summary_id'] for item in attrs['students']]
        if len(summary_ids) != len(set(summary_ids)):
            raise serializers.ValidationError({'students': 'Each student report may appear only once in a batch.'})
        examination = attrs['examination']
        if examination.total_school_days is None:
            raise serializers.ValidationError({'examination': 'The administrator must set total school days in Examination Setup before saving reports.'})

        if attrs['save_mode'] == 'COMPLETE':
            for item in attrs['students']:
                if 'attendance_days_absent' not in item:
                    raise serializers.ValidationError({'students': 'Days absent is required before completing the batch.'})
                if item['attendance_days_absent'] > examination.total_school_days:
                    raise serializers.ValidationError({'students': "A student's days absent cannot exceed the examination total school days."})
                for field, allowed_traits in (
                    ('affective_assessment', AFFECTIVE_TRAITS),
                    ('psychomotor_assessment', PSYCHOMOTOR_TRAITS),
                ):
                    values = item.get(field, {})
                    missing = sorted(set(allowed_traits) - set(values))
                    if missing:
                        raise serializers.ValidationError({field: f'Missing traits: {", ".join(missing)}.'})
                if not item.get('teacher_remarks', '').strip():
                    raise serializers.ValidationError({'teacher_remarks': 'A teacher remark is required before completing the batch.'})
        else:
            for item in attrs['students']:
                absent = item.get('attendance_days_absent')
                if absent is not None and absent > examination.total_school_days:
                    raise serializers.ValidationError({'students': "A student's days absent cannot exceed the examination total school days."})
        return attrs


class ResultWorkflowAuditSerializer(serializers.ModelSerializer):
    performed_by_name = serializers.ReadOnlyField(source='performed_by.get_full_name')
    class_name = serializers.ReadOnlyField(source='class_obj.name')
    subject_name = serializers.ReadOnlyField(source='subject.name')

    class Meta:
        model = ResultWorkflowAudit
        fields = [
            'id', 'academic_session', 'academic_term', 'class_obj', 'class_name',
            'class_arm', 'subject', 'subject_name', 'previous_status', 'new_status',
            'performed_by', 'performed_by_name', 'reason', 'created_at',
        ]
        read_only_fields = fields


class ScoreCorrectionRequestCreateSerializer(serializers.Serializer):
    student_score = serializers.UUIDField(required=True)
    proposed_score = serializers.DecimalField(
        max_digits=5, decimal_places=2, required=False, allow_null=True,
    )
    proposed_is_absent = serializers.BooleanField(required=False, default=False)
    proposed_is_exempted = serializers.BooleanField(required=False, default=False)
    reason = serializers.CharField(required=True, allow_blank=False, trim_whitespace=True, min_length=8)

    def validate(self, attrs):
        absent = attrs.get('proposed_is_absent', False)
        exempted = attrs.get('proposed_is_exempted', False)
        if absent and exempted:
            raise serializers.ValidationError({
                'proposed_is_exempted': 'A student cannot be marked both absent and exempted.'
            })
        if absent or exempted:
            attrs['proposed_score'] = None
        elif attrs.get('proposed_score') is None:
            raise serializers.ValidationError({
                'proposed_score': 'Enter a proposed score unless the student is marked absent or exempted.'
            })
        return attrs


class ScoreCorrectionReviewSerializer(serializers.Serializer):
    review_reason = serializers.CharField(required=False, allow_blank=True, trim_whitespace=True)


class ScoreCorrectionRequestSerializer(serializers.ModelSerializer):
    student_score_id = serializers.UUIDField(read_only=True)
    academic_session = serializers.ReadOnlyField(source='student_score.student_enrollment.academic_session_id')
    academic_term = serializers.ReadOnlyField(source='student_score.academic_term_id')
    class_obj = serializers.ReadOnlyField(source='student_score.student_enrollment.class_obj_id')
    class_name = serializers.ReadOnlyField(source='student_score.student_enrollment.class_obj.name')
    class_arm = serializers.ReadOnlyField(source='student_score.student_enrollment.class_arm_id')
    class_arm_name = serializers.ReadOnlyField(source='student_score.student_enrollment.class_arm.name')
    subject = serializers.ReadOnlyField(source='student_score.subject_id')
    subject_name = serializers.ReadOnlyField(source='student_score.subject.name')
    assessment_component = serializers.ReadOnlyField(source='student_score.assessment_component_id')
    component_name = serializers.ReadOnlyField(source='student_score.assessment_component.name')
    component_code = serializers.ReadOnlyField(source='student_score.assessment_component.code')
    maximum_score = serializers.DecimalField(
        max_digits=5, decimal_places=2, source='student_score.max_score_snapshot', read_only=True,
    )
    student_name = serializers.SerializerMethodField()
    admission_number = serializers.ReadOnlyField(source='student_score.student_enrollment.student.user.login_id')
    requested_by_name = serializers.ReadOnlyField(source='requested_by.get_full_name')
    requested_by_login_id = serializers.ReadOnlyField(source='requested_by.login_id')
    reviewed_by_name = serializers.ReadOnlyField(source='reviewed_by.get_full_name')

    class Meta:
        model = ScoreCorrectionRequest
        fields = [
            'id', 'student_score_id', 'academic_session', 'academic_term',
            'class_obj', 'class_name', 'class_arm', 'class_arm_name',
            'subject', 'subject_name', 'assessment_component', 'component_name',
            'component_code', 'maximum_score', 'student_name', 'admission_number',
            'original_score', 'original_is_absent', 'original_is_exempted',
            'proposed_score', 'proposed_is_absent', 'proposed_is_exempted',
            'reason', 'status', 'requested_by', 'requested_by_name',
            'requested_by_login_id', 'created_at', 'reviewed_by',
            'reviewed_by_name', 'reviewed_at', 'review_reason', 'applied_at',
        ]
        read_only_fields = fields

    def get_student_name(self, obj):
        student = obj.student_score.student_enrollment.student
        return f"{student.last_name}, {student.first_name} {student.middle_name or ''}".strip()

class ScoreEntryComponentsQuerySerializer(serializers.Serializer):
    """Query parameters for the teacher's applicable score-entry components."""
    academic_term = serializers.UUIDField(required=True)
    class_obj = serializers.UUIDField(required=True)
    class_arm = serializers.UUIDField(required=False, allow_null=True)
    subject = serializers.UUIDField(required=True)


class ScoreSheetQuerySerializer(serializers.Serializer):
    """Query parameters for the assignment-scoped score sheet endpoint."""
    academic_term = serializers.UUIDField(required=True)
    class_obj = serializers.UUIDField(required=True)
    class_arm = serializers.UUIDField(required=False, allow_null=True)
    subject = serializers.UUIDField(required=True)
    assessment_component = serializers.UUIDField(required=True)


class ResultPublicationHoldSerializer(serializers.ModelSerializer):
    student_name = serializers.SerializerMethodField()
    admission_number = serializers.CharField(source='student.user.login_id', read_only=True)
    term_name = serializers.CharField(source='academic_term.get_name_display', read_only=True)
    session_name = serializers.CharField(source='academic_term.session.name', read_only=True)
    reason_code_display = serializers.CharField(source='get_reason_code_display', read_only=True)
    class_name = serializers.SerializerMethodField()
    class_arm_name = serializers.SerializerMethodField()
    placed_by_name = serializers.CharField(source='placed_by.get_full_name', read_only=True)
    released_by_name = serializers.CharField(source='released_by.get_full_name', read_only=True, allow_null=True)

    class Meta:
        from .models import ResultPublicationHold
        model = ResultPublicationHold
        fields = [
            'id', 'student', 'student_name', 'admission_number', 'academic_term',
            'term_name', 'session_name', 'class_name', 'class_arm_name', 'reason_code', 'reason_code_display', 'reason', 'administrative_notes',
            'status', 'placed_by', 'placed_by_name', 'released_by', 'released_by_name',
            'released_at', 'created_at', 'updated_at',
        ]
        read_only_fields = [
            'id', 'student_name', 'admission_number', 'term_name', 'session_name', 'class_name', 'class_arm_name', 'reason_code_display',
            'status', 'placed_by', 'placed_by_name', 'released_by', 'released_by_name',
            'released_at', 'created_at', 'updated_at',
        ]

    def get_student_name(self, obj):
        return f'{obj.student.first_name} {obj.student.last_name}'.strip()

    def _get_term_enrollment(self, obj):
        rows = getattr(obj.student, 'hold_enrollments', None)
        if rows is not None:
            return next((row for row in rows if row.academic_session_id == obj.academic_term.session_id), None)
        return obj.student.enrollments.filter(academic_session_id=obj.academic_term.session_id).select_related('class_obj', 'class_arm').first()

    def get_class_name(self, obj):
        enrollment = self._get_term_enrollment(obj)
        return enrollment.class_obj.name if enrollment else ''

    def get_class_arm_name(self, obj):
        enrollment = self._get_term_enrollment(obj)
        return enrollment.class_arm.name if enrollment and enrollment.class_arm_id else ''


class BulkResultPublicationHoldSerializer(serializers.Serializer):
    student_ids = serializers.ListField(child=serializers.UUIDField(), min_length=1, max_length=200)
    academic_term = serializers.UUIDField()
    reason_code = serializers.ChoiceField(choices=ResultPublicationHold.ReasonCode.choices)
    reason = serializers.CharField(max_length=1000, allow_blank=False, trim_whitespace=True)
    administrative_notes = serializers.CharField(required=False, allow_blank=True)

    def validate_student_ids(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError('A student may only be selected once in a bulk hold operation.')
        return value

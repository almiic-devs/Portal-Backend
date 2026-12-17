"""Admin-only draft term curriculum endpoint. No live workflow is changed."""
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import IsAdminOrSuperAdmin
from .models import AcademicTerm, Class, ClassSessionCurriculum, ClassSubject, TermCurriculumDraft, TermCurriculumRelease, TermSubjectOffering, TermRegistrationPreparation
from .term_curriculum import TRACKS, available_tracks, curriculum_summary


class ScopeSerializer(serializers.Serializer):
    academic_session = serializers.UUIDField()
    academic_term = serializers.UUIDField()
    class_obj = serializers.UUIDField()


class SubjectRuleSerializer(serializers.Serializer):
    subject = serializers.UUIDField()
    is_offered = serializers.BooleanField()
    is_assessed = serializers.BooleanField()
    is_compulsory = serializers.BooleanField()
    available_tracks = serializers.ListField(child=serializers.ChoiceField(choices=TRACKS), max_length=4)
    required_for_tracks = serializers.ListField(child=serializers.ChoiceField(choices=TRACKS), max_length=4)
    choice_group = serializers.CharField(allow_blank=True, max_length=80)
    choice_group_min_select = serializers.IntegerField(min_value=0, max_value=100)
    choice_group_max_select = serializers.IntegerField(min_value=1, max_value=100)
    display_order = serializers.IntegerField(min_value=0, max_value=10000)

    def validate(self, attrs):
        for field in ('available_tracks', 'required_for_tracks'):
            values = attrs[field]
            if len(values) != len(set(values)):
                raise serializers.ValidationError({field: 'Duplicate tracks are not allowed.'})
        if attrs['is_assessed'] and not attrs['is_offered']:
            raise serializers.ValidationError('An excluded subject cannot be assessed.')
        if not set(attrs['required_for_tracks']).issubset(available_tracks(attrs)):
            raise serializers.ValidationError('A compulsory track must also have access to the subject.')
        if attrs['choice_group_min_select'] > attrs['choice_group_max_select']:
            raise serializers.ValidationError('Choice group minimum cannot exceed its maximum.')
        if attrs['choice_group']:
            if attrs['is_compulsory'] or attrs['required_for_tracks']:
                raise serializers.ValidationError('A choice-group alternative cannot itself be compulsory.')
        elif attrs['choice_group_min_select'] != 0 or attrs['choice_group_max_select'] != 1:
            raise serializers.ValidationError('Selection limits require a named choice group.')
        return attrs


class DraftSaveSerializer(ScopeSerializer):
    revision = serializers.IntegerField(min_value=0)
    minimum_subject_count = serializers.IntegerField(min_value=1, max_value=100)
    minimum_subjects_by_track = serializers.DictField(
        child=serializers.IntegerField(min_value=1, max_value=100),
    )
    subject_rules = SubjectRuleSerializer(many=True, max_length=500)

    def validate_minimum_subjects_by_track(self, value):
        if not set(value).issubset(TRACKS):
            raise serializers.ValidationError('Unknown academic track.')
        return value

    def validate_subject_rules(self, rows):
        if len({row['subject'] for row in rows}) != len(rows):
            raise serializers.ValidationError('Each subject may appear only once.')
        return rows


def _source_rows(class_obj, term):
    rows = ClassSubject.objects.filter(
        class_obj=class_obj, academic_session_id=term.session_id,
    ).select_related('subject').order_by('display_order', 'subject__name', 'id')
    return {
        str(link.subject_id): {
            'subject': str(link.subject_id),
            'subject_name': link.subject.name,
            'subject_code': link.subject.code,
            'subject_category': link.subject.category,
            'source_active': link.is_active and link.subject.is_active,
            'is_offered': True,
            'is_assessed': True,
            'is_compulsory': link.is_compulsory,
            'available_tracks': link.available_tracks or [],
            'required_for_tracks': link.required_for_tracks or [],
            'choice_group': link.choice_group or '',
            'choice_group_min_select': link.choice_group_min_select,
            'choice_group_max_select': link.choice_group_max_select,
            'display_order': link.display_order,
        }
        for link in rows
    }


def _scope(data, *, lock=False):
    classes = Class.objects.filter(is_active=True)
    if lock:
        classes = classes.select_for_update()
    class_obj = get_object_or_404(classes, pk=data['class_obj'])
    term = get_object_or_404(AcademicTerm.objects.select_related('session'), pk=data['academic_term'])
    if term.session_id != data['academic_session']:
        raise serializers.ValidationError({'academic_term': 'The selected term is not part of this academic session.'})
    return class_obj, term


def _curriculum_locked(class_obj, term):
    if TermCurriculumRelease.objects.filter(academic_term=term, class_obj=class_obj).exists():
        return True
    # A Phase 2 preparation that has already been promoted must not be
    # replaced by an unrelated revision, even before production release.
    return (
        TermSubjectOffering.objects.filter(academic_term=term, class_obj=class_obj).exists()
        and TermRegistrationPreparation.objects.filter(
            draft__academic_term=term, draft__class_obj=class_obj,
        ).exists()
    )


def _response(class_obj, term, draft, source):
    from apps.students.models import StudentEnrollment
    from apps.examinations.models import StudentScore, StudentResult, StudentTermSummary

    session_curriculum = ClassSessionCurriculum.objects.filter(
        class_obj=class_obj, academic_session_id=term.session_id,
    ).first()
    if draft:
        rows = []
        for saved in draft.subject_rules:
            current = source.get(saved['subject'])
            rows.append({
                **saved,
                'subject_name': current['subject_name'] if current else saved['subject_name'],
                'subject_code': current['subject_code'] if current else saved['subject_code'],
                'subject_category': current['subject_category'] if current else saved['subject_category'],
                'source_active': bool(current and current['source_active']),
            })
        minimum = draft.minimum_subject_count
        overrides = draft.minimum_subjects_by_track
    else:
        rows = [row for row in source.values() if row['source_active']]
        default = session_curriculum or class_obj
        minimum = default.minimum_subject_count
        overrides = default.minimum_subjects_by_track or {}
    ids = {row['subject'] for row in rows}
    importable = [row for row in source.values() if row['source_active'] and row['subject'] not in ids]
    tracks = list(StudentEnrollment.objects.filter(
        academic_session_id=term.session_id, class_obj=class_obj,
        status__in=['ENROLLED', 'REPEATING'],
    ).order_by().values_list('academic_track', flat=True).distinct())
    relevant = set(tracks)
    relevant.update(overrides)
    if class_obj.education_level == Class.EducationLevel.SENIOR_SECONDARY:
        relevant.update(('SCIENCE', 'ARTS', 'COMMERCIAL'))
    else:
        relevant.add('GENERAL')
    relevant_tracks = [track for track in TRACKS if track in relevant]
    summary = curriculum_summary(rows, minimum, overrides, relevant_tracks)
    for row in rows:
        if row['is_offered'] and not row['source_active']:
            summary['warnings'].append(f'{row["subject_name"]}: the session offering is no longer active. Exclude it or restore the session offering.')
    score_scope = {'academic_term': term, 'student_enrollment__class_obj': class_obj}
    has_assessment_records = (
        StudentScore.objects.filter(**score_scope).exists()
        or StudentResult.objects.filter(**score_scope).exists()
        or StudentTermSummary.objects.filter(**score_scope).exists()
    )
    return {
        'academic_session': str(term.session_id),
        'academic_term': str(term.pk),
        'class_obj': str(class_obj.pk),
        'class_name': class_obj.name,
        'term_name': term.get_name_display(),
        'revision': draft.revision if draft else 0,
        'status': 'DRAFT' if draft else 'NOT_SAVED',
        'updated_at': draft.updated_at.isoformat() if draft else None,
        'live_curriculum': 'TERM' if TermCurriculumRelease.objects.filter(academic_term=term, class_obj=class_obj).exists() else 'SESSION',
        'has_assessment_records': has_assessment_records,
        'curriculum_locked': _curriculum_locked(class_obj, term),
        'minimum_subject_count': minimum,
        'minimum_subjects_by_track': overrides,
        'relevant_tracks': relevant_tracks,
        'subject_rules': rows,
        'available_to_import': importable,
        'summary': summary,
    }


class TermCurriculumDraftView(APIView):
    permission_classes = [IsAdminOrSuperAdmin]

    def get(self, request):
        serializer = ScopeSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        class_obj, term = _scope(serializer.validated_data)
        draft = TermCurriculumDraft.objects.filter(class_obj=class_obj, academic_term=term).first()
        return Response(_response(class_obj, term, draft, _source_rows(class_obj, term)))

    @transaction.atomic
    def put(self, request):
        serializer = DraftSaveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        class_obj, term = _scope(data, lock=True)
        if _curriculum_locked(class_obj, term):
            return Response(
                {'detail': 'This class and term curriculum has been prepared in the term tables or released; its plan is locked.'},
                status=status.HTTP_409_CONFLICT,
            )
        draft = TermCurriculumDraft.objects.select_for_update().filter(
            class_obj=class_obj, academic_term=term,
        ).first()
        revision = draft.revision if draft else 0
        if data['revision'] != revision:
            return Response(
                {'detail': 'This draft was changed by another administrator. Reload before saving.'},
                status=status.HTTP_409_CONFLICT,
            )
        source = _source_rows(class_obj, term)
        previous = {row['subject']: row for row in draft.subject_rules} if draft else {}
        snapshot = []
        for row in data['subject_rules']:
            subject_id = str(row['subject'])
            active = source.get(subject_id)
            stored = previous.get(subject_id)
            if not active and not stored:
                raise serializers.ValidationError({'subject_rules': 'A subject is not in this class/session curriculum.'})
            if row['is_offered'] and not (active and active['source_active']):
                label = (active or stored)['subject_name']
                raise serializers.ValidationError({'subject_rules': f'{label} is no longer an active session offering. Exclude it or restore its session offering.'})
            labels = active or stored
            snapshot.append({
                **row, 'subject': subject_id,
                'subject_name': labels['subject_name'],
                'subject_code': labels['subject_code'],
                'subject_category': labels['subject_category'],
            })
        if draft is None:
            draft = TermCurriculumDraft(class_obj=class_obj, academic_term=term)
        draft.revision = revision + 1
        draft.minimum_subject_count = data['minimum_subject_count']
        draft.minimum_subjects_by_track = data['minimum_subjects_by_track']
        draft.subject_rules = snapshot
        draft.save()
        return Response(_response(class_obj, term, draft, source))

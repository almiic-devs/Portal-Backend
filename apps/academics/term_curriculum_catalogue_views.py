"""Read-only catalogue and durable release information for portal navigation."""
from collections import defaultdict

from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.pagination import PageNumberPagination

from apps.accounts.permissions import IsAdminOrSuperAdmin
from apps.examinations.term_subjects import ACTIVE_ENROLLMENT_STATUSES
from .live_term_registration_views import authorized_enrollments
from .models import (
    AcademicTerm, Class, TermCurriculumDraft, TermCurriculumRelease,
    TermRegistrationPreparation, TermSubjectOffering,
)


class CatalogueScope(serializers.Serializer):
    academic_term = serializers.UUIDField()
    academic_session = serializers.UUIDField(required=False)
    class_obj = serializers.UUIDField(required=False)


def _term(request):
    serializer = CatalogueScope(data=request.query_params)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    term = get_object_or_404(AcademicTerm.objects.select_related('session'), pk=data['academic_term'])
    if data.get('academic_session') and data['academic_session'] != term.session_id:
        raise serializers.ValidationError({'academic_session': 'The selected term is not in this session.'})
    return term, data


class CurriculumNavigationView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        term, data = _term(request)
        enrollments = authorized_enrollments(request.user).filter(
            academic_session_id=term.session_id, status__in=ACTIVE_ENROLLMENT_STATUSES,
            enrollment_date__lte=term.end_date, class_obj__is_active=True,
        )
        if data.get('class_obj'):
            enrollments = enrollments.filter(class_obj_id=data['class_obj'])
        class_ids = set(enrollments.order_by().values_list('class_obj_id', flat=True).distinct())
        released_ids = set(TermCurriculumRelease.objects.filter(
            academic_term=term, class_obj_id__in=class_ids,
        ).values_list('class_obj_id', flat=True))
        return Response({
            'academic_term': str(term.pk),
            'class_count': len(class_ids),
            'released_class_count': len(released_ids),
            'mode': 'TERM' if class_ids and class_ids == released_ids else 'MIXED' if released_ids else 'SESSION',
        })


class CataloguePagination(PageNumberPagination):
    page_size = 100
    max_page_size = 100


def _draft_row(rule, class_obj, source):
    return {
        'id': f'{class_obj.pk}:{rule["subject"]}',
        'class_obj': str(class_obj.pk), 'class_name': class_obj.name,
        'subject': str(rule['subject']), 'subject_name': rule.get('subject_name', ''),
        'subject_code': rule.get('subject_code', ''),
        'subject_category': rule.get('subject_category', ''),
        'is_offered': bool(rule.get('is_offered')),
        'is_assessed': bool(rule.get('is_offered') and rule.get('is_assessed')),
        'is_compulsory': bool(rule.get('is_compulsory')),
        'available_tracks': rule.get('available_tracks') or [],
        'required_for_tracks': rule.get('required_for_tracks') or [],
        'choice_group': rule.get('choice_group') or '',
        'choice_group_min_select': rule.get('choice_group_min_select', 0),
        'choice_group_max_select': rule.get('choice_group_max_select', 1),
        'source': source,
    }


class TermCurriculumCatalogueView(APIView):
    permission_classes = [IsAdminOrSuperAdmin]

    def get(self, request):
        term, data = _term(request)
        scope = {'academic_term': term}
        if data.get('class_obj'):
            get_object_or_404(Class, pk=data['class_obj'])
            scope['class_obj_id'] = data['class_obj']
        drafts = {d.class_obj_id: d for d in TermCurriculumDraft.objects.filter(**scope).select_related('class_obj')}
        offerings = defaultdict(list)
        for o in TermSubjectOffering.objects.filter(**scope).select_related('class_obj', 'subject'):
            offerings[o.class_obj_id].append(o)
        releases = {r.class_obj_id: r for r in TermCurriculumRelease.objects.filter(**scope).select_related('preparation')}
        preparations = {(p.draft.class_obj_id, p.draft_revision): p for p in TermRegistrationPreparation.objects.filter(
            draft__academic_term=term,
            draft__class_obj_id__in=set(offerings),
        ).select_related('draft')}
        rows = []
        for class_id in set(drafts) | set(offerings):
            actual = offerings.get(class_id, [])
            draft = drafts.get(class_id)
            release = releases.get(class_id)
            if actual:
                revisions = {o.curriculum_revision for o in actual}
                prep = release.preparation if release else preparations.get((class_id, next(iter(revisions)))) if len(revisions) == 1 else None
                source = 'RELEASED' if release else 'PREPARED' if prep else 'IMPORTED'
                for o in actual:
                    rows.append(_draft_row({
                        'subject': o.subject_id, 'subject_name': o.subject.name,
                        'subject_code': o.subject.code, 'subject_category': o.subject.category,
                        'is_offered': o.is_active and o.subject.is_active,
                        'is_assessed': o.is_assessed, 'is_compulsory': o.is_compulsory,
                        'available_tracks': o.available_tracks, 'required_for_tracks': o.required_for_tracks,
                        'choice_group': o.choice_group, 'choice_group_min_select': o.choice_group_min_select,
                        'choice_group_max_select': o.choice_group_max_select,
                    }, o.class_obj, source))
                # Exclusions are part of the exact preparation snapshot, not
                # inferred from today's session catalogue or a newer draft.
                actual_ids = {str(o.subject_id) for o in actual}
                if prep:
                    rows.extend(_draft_row(rule, actual[0].class_obj, source) for rule in prep.subject_rules
                        if not rule.get('is_offered') and str(rule['subject']) not in actual_ids)
            elif draft:
                rows.extend(_draft_row(rule, draft.class_obj, 'DRAFT') for rule in draft.subject_rules)
        rows.sort(key=lambda r: (r['class_name'].casefold(), r['subject_name'].casefold(), r['id']))
        paginator = CataloguePagination()
        return paginator.get_paginated_response(paginator.paginate_queryset(rows, request, view=self))

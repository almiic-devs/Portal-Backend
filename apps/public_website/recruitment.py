"""Private recruitment API. No endpoint in this module provisions a user or staff member."""
import hashlib
import json
from pathlib import Path

from django.contrib.auth import get_user_model
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.core.serializers.json import DjangoJSONEncoder
from rest_framework import mixins, permissions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from drf_spectacular.utils import extend_schema

from apps.accounts.permissions import IsAdminOrSuperAdmin
from apps.accounts.phone_numbers import normalize_phone_number, PhoneNumberFormatError
from .models import EmploymentApplication, ApplicationQualification, ApplicationDocument, ApplicationReviewEvent
from .views import NoStoreMixin

MAX_PDF = 2 * 1024 * 1024
MAX_REQUEST = 2 * MAX_PDF + 128 * 1024
S = EmploymentApplication.Status
TRANSITIONS = {
    S.RECEIVED: {S.UNDER_REVIEW, S.SHORTLISTED, S.REJECTED, S.WITHDRAWN},
    S.UNDER_REVIEW: {S.SHORTLISTED, S.REJECTED, S.WITHDRAWN},
    S.SHORTLISTED: {S.INTERVIEW, S.ACCEPTED, S.REJECTED, S.UNDER_REVIEW, S.WITHDRAWN},
    S.INTERVIEW: {S.ACCEPTED, S.REJECTED, S.UNDER_REVIEW, S.WITHDRAWN},
    S.ACCEPTED: {S.UNDER_REVIEW, S.WITHDRAWN},
    S.REJECTED: {S.UNDER_REVIEW},
    S.WITHDRAWN: set(),
}


class QualificationInput(serializers.ModelSerializer):
    completion_year = serializers.IntegerField(min_value=1900, max_value=timezone.now().year)

    class Meta:
        model = ApplicationQualification
        fields = ('qualification_name', 'institution', 'field_of_study', 'qualification_level', 'completion_year')


class ApplicationInput(serializers.Serializer):
    request_id = serializers.UUIDField()
    first_name = serializers.CharField(max_length=150)
    middle_name = serializers.CharField(max_length=150, required=False, allow_blank=True, default='')
    last_name = serializers.CharField(max_length=150)
    email = serializers.EmailField(max_length=254)
    phone_number = serializers.CharField(max_length=30)
    residential_address = serializers.CharField(max_length=500, required=False, allow_blank=True, default='')
    area = serializers.ChoiceField(choices=EmploymentApplication.Area.choices)
    position = serializers.CharField(max_length=150)
    subject_area = serializers.CharField(max_length=150, required=False, allow_blank=True, default='')
    years_experience = serializers.IntegerField(min_value=0, max_value=80)
    available_from = serializers.DateField(required=False, allow_null=True, default=None)
    bio = serializers.CharField(min_length=20, max_length=4000)
    qualifications = serializers.JSONField()
    cv = serializers.FileField()
    certificates = serializers.FileField(required=False)
    privacy_accepted = serializers.BooleanField()
    website = serializers.CharField(max_length=200, required=False, allow_blank=True, default='')

    def validate_phone_number(self, value):
        try:
            return normalize_phone_number(value)
        except PhoneNumberFormatError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate_qualifications(self, value):
        if not isinstance(value, list) or not 1 <= len(value) <= 5:
            raise serializers.ValidationError('Provide between one and five qualifications.')
        serializer = QualificationInput(data=value, many=True)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def validate_privacy_accepted(self, value):
        if not value:
            raise serializers.ValidationError('Please confirm the recruitment privacy notice.')
        return value

    def validate_website(self, value):
        if value:
            raise serializers.ValidationError('This application could not be accepted.')
        return value

    def validate_pdf(self, file):
        if file.size > MAX_PDF:
            raise serializers.ValidationError('Each PDF must be 2 MB or smaller.')
        # Basic format checks, not malware scanning. Never render the file inline.
        header = file.read(8)
        file.seek(max(0, file.size - 2048))
        tail = file.read()
        file.seek(0)
        if Path(file.name).suffix.lower() != '.pdf' or not header.startswith(b'%PDF-') or b'%%EOF' not in tail:
            raise serializers.ValidationError('Upload a valid PDF document.')
        return file

    validate_cv = validate_pdf
    validate_certificates = validate_pdf


class ApplicationReceipt(serializers.Serializer):
    success = serializers.BooleanField()
    reference = serializers.CharField()
    received_at = serializers.DateTimeField()


class ApplicationSubmissionView(NoStoreMixin, APIView):
    authentication_classes = ()
    permission_classes = (permissions.AllowAny,)
    parser_classes = (MultiPartParser,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = 'public_recruitment'

    @extend_schema(request=ApplicationInput, responses={201: ApplicationReceipt, 200: ApplicationReceipt})
    def post(self, request):
        try:
            size = int(request.META.get('CONTENT_LENGTH') or 0)
        except (ValueError, TypeError):
            size = 0
        if size > MAX_REQUEST:
            return Response({'detail': 'Application is too large.'}, status=413)
        # Reject unexpected extra uploads, not just the files referenced in the serializer.
        files = request.FILES
        if any(key not in ('cv', 'certificates') or len(items) != 1 for key, items in files.lists()):
            return Response({'detail': 'Upload one CV and at most one certificate PDF.'}, status=400)
        if sum(item.size for _, items in files.lists() for item in items) > 2 * MAX_PDF:
            return Response({'detail': 'Application is too large.'}, status=413)
        serializer = ApplicationInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = dict(serializer.validated_data)
        request_id = values.pop('request_id')
        values.pop('privacy_accepted')
        values.pop('website')
        values['email'] = values['email'].lower()
        qualifications = values.pop('qualifications')
        documents = []
        for key, kind in [('cv', 'CV'), ('certificates', 'CERTIFICATE')]:
            file = values.pop(key, None)
            if file:
                binary = file.read()
                documents.append(dict(document_type=kind, original_name=Path(file.name).name,
                                      size=len(binary), sha256=hashlib.sha256(binary).hexdigest(), content=binary))
        fingerprint = hashlib.sha256(json.dumps(
            [values, qualifications, [{k: v for k, v in doc.items() if k != 'content'} for doc in documents]],
            cls=DjangoJSONEncoder, sort_keys=True,
        ).encode()).hexdigest()
        with transaction.atomic():
            application, created = EmploymentApplication.objects.get_or_create(
                request_id=request_id, defaults={**values, 'submission_digest': fingerprint},
            )
            if not created and application.submission_digest != fingerprint:
                return Response({'detail': 'This request ID belongs to a different application.'}, status=409)
            if created:
                ApplicationQualification.objects.bulk_create([
                    ApplicationQualification(application=application, **item) for item in qualifications
                ])
                ApplicationDocument.objects.bulk_create([
                    ApplicationDocument(application=application, **doc) for doc in documents
                ])
        return Response(ApplicationReceipt({'success': True, 'reference': application.reference,
                            'received_at': application.created_at}).data, status=201 if created else 200)


class DocumentMetadata(serializers.ModelSerializer):
    class Meta:
        model = ApplicationDocument
        fields = ('id', 'document_type', 'original_name', 'size')


class ReviewEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = ApplicationReviewEvent
        fields = ('from_status', 'to_status', 'actor', 'created_at')


class ApplicationListSerializer(serializers.ModelSerializer):
    class Meta:
        model = EmploymentApplication
        fields = ('id', 'reference', 'first_name', 'last_name', 'email', 'area', 'position',
                  'years_experience', 'status', 'created_at', 'updated_at', 'hired_staff')


class ApplicationDetailSerializer(ApplicationListSerializer):
    qualifications = QualificationInput(many=True, read_only=True)
    documents = serializers.SerializerMethodField()

    def get_documents(self, obj):
        return DocumentMetadata(obj.documents.defer('content'), many=True).data
    review_history = ReviewEventSerializer(many=True, read_only=True)
    allowed_transitions = serializers.SerializerMethodField()

    def get_allowed_transitions(self, obj):
        return [] if obj.hired_staff_id else sorted(TRANSITIONS[obj.status])

    class Meta(ApplicationListSerializer.Meta):
        fields = ApplicationListSerializer.Meta.fields + (
            'middle_name', 'phone_number', 'residential_address', 'subject_area', 'available_from',
            'bio', 'consent_at', 'internal_notes', 'reviewed_by', 'qualifications', 'documents',
            'review_history', 'allowed_transitions',
        )


class ReviewInput(serializers.Serializer):
    status = serializers.ChoiceField(choices=S.choices, required=False)
    internal_notes = serializers.CharField(max_length=5000, allow_blank=True, required=False)

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError('Supply a status or notes.')
        if set(self.initial_data) - {'status', 'internal_notes'}:
            raise serializers.ValidationError('Only status and internal notes may be updated.')
        return attrs


class AdminApplicationViewSet(NoStoreMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    permission_classes = (IsAdminOrSuperAdmin,)
    lookup_value_regex = '[0-9a-fA-F-]{36}'
    serializer_class = ApplicationDetailSerializer
    queryset = EmploymentApplication.objects.all()
    filterset_fields = ('status', 'area')
    search_fields = ('reference', 'first_name', 'middle_name', 'last_name', 'email', 'position')
    ordering_fields = ('created_at', 'updated_at', 'years_experience', 'status')
    ordering = ('-created_at', '-id')
    http_method_names = ('get', 'post', 'head', 'options')

    def get_serializer_class(self):
        return ApplicationListSerializer if self.action == 'list' else ApplicationDetailSerializer

    @extend_schema(request=ReviewInput, responses=ApplicationDetailSerializer)
    @action(detail=True, methods=['post'])
    def review(self, request, pk=None):
        serializer = ReviewInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            application = get_object_or_404(EmploymentApplication.objects.select_for_update(), pk=pk)
            data = serializer.validated_data
            old = application.status
            new = data.get('status', old)
            if new != old and (application.hired_staff_id or new not in TRANSITIONS[old]):
                raise serializers.ValidationError({'status': 'This status transition is not allowed.'})
            if new != old:
                ApplicationReviewEvent.objects.create(application=application, from_status=old, to_status=new, actor=request.user)
            application.status = new
            application.internal_notes = data.get('internal_notes', application.internal_notes)
            application.reviewed_by = request.user
            application.save(update_fields=['status', 'internal_notes', 'reviewed_by', 'updated_at'])
        return Response(ApplicationDetailSerializer(application).data)

    @action(detail=True, methods=['get'], url_path=r'documents/(?P<document_id>[0-9a-f-]{36})')
    def document(self, request, pk=None, document_id=None):
        application = self.get_object()
        document = get_object_or_404(application.documents, pk=document_id)
        # Use a safe controlled name, never a user-controlled response header.
        response = HttpResponse(bytes(document.content), content_type='application/octet-stream')
        response['Content-Disposition'] = f'attachment; filename="{application.reference}-{document.document_type.lower()}.pdf"'
        response['X-Content-Type-Options'] = 'nosniff'
        return response

    @action(detail=True, methods=['get'], url_path='staff-draft')
    def staff_draft(self, request, pk=None):
        app = self.get_object()
        # A read-only prefill contract for the future portal hire screen.
        profile = {key: getattr(app, key) for key in (
            'first_name', 'middle_name', 'last_name', 'email', 'phone_number', 'residential_address', 'bio',
        )}
        return Response({
            'application_id': str(app.pk), 'reference': app.reference, 'status': app.status,
            'accepted': app.status == S.ACCEPTED, 'hired_staff': app.hired_staff_id,
            'existing_email_conflict': get_user_model().objects.filter(email__iexact=app.email).exists(),
            'staff_profile': profile, 'qualifications': QualificationInput(app.qualifications.all(), many=True).data,
            'documents': DocumentMetadata(app.documents.defer('content'), many=True).data,
            'employment_suggestion': {'position': app.position, 'area': app.area, 'available_from': app.available_from},
            'required_on_hire': ['gender', 'department', 'designation', 'employment_type', 'start_date'],
            'provisioning_enabled': False,
        })

# apps/academics/serializers.py
from rest_framework import serializers
from django.core.exceptions import ValidationError as DjangoValidationError
from .models import (
    SchoolSettings,
    AcademicSession,
    AcademicTerm,
    Class,
    ClassArm,
    Subject,
    ClassSubject,
    ClassSessionCurriculum,
)

class AcademicTermSerializer(serializers.ModelSerializer):
    session_name = serializers.ReadOnlyField(source='session.name')
    term_display = serializers.CharField(source='get_name_display', read_only=True)

    class Meta:
        model = AcademicTerm
        fields = ['id', 'session', 'session_name', 'name', 'term_display', 'start_date', 'end_date', 'is_current', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate(self, attrs):
        instance = self.instance.__class__.objects.get(pk=self.instance.pk) if self.instance else AcademicTerm()
        for attr, value in attrs.items():
            setattr(instance, attr, value)
        try:
            instance.clean()
        except DjangoValidationError as exc:
            detail = getattr(exc, 'message_dict', None) or exc.messages
            raise serializers.ValidationError(detail) from exc
        return attrs


class AcademicSessionSerializer(serializers.ModelSerializer):
    terms = AcademicTermSerializer(many=True, read_only=True)

    class Meta:
        model = AcademicSession
        fields = ['id', 'name', 'start_date', 'end_date', 'is_current', 'terms', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate(self, attrs):
        instance = self.instance.__class__.objects.get(pk=self.instance.pk) if self.instance else AcademicSession()
        for attr, value in attrs.items():
            setattr(instance, attr, value)
        try:
            instance.clean()
        except DjangoValidationError as exc:
            detail = getattr(exc, 'message_dict', None) or exc.messages
            raise serializers.ValidationError(detail) from exc
        return attrs


class SchoolSettingsSerializer(serializers.ModelSerializer):
    current_session_details = AcademicSessionSerializer(source='current_session', read_only=True)
    current_term_details = AcademicTermSerializer(source='current_term', read_only=True)

    def validate_logo(self, value):
        if value and value.size > 5 * 1024 * 1024:
            raise serializers.ValidationError('School logo cannot exceed 5MB.')
        return value

    def validate_principal_signature(self, value):
        if value and value.size > 5 * 1024 * 1024:
            raise serializers.ValidationError("Principal's signature cannot exceed 5MB.")
        return value

    def validate_examination_committee_chairman_signature(self, value):
        if value and value.size > 5 * 1024 * 1024:
            raise serializers.ValidationError("Chairman's signature cannot exceed 5MB.")
        return value

    class Meta:
        model = SchoolSettings
        fields = [
            'id', 'school_name', 'school_code', 'logo', 'address',
            'contact_email', 'phone_number', 'website', 'description',
            'principal_name', 'principal_signature',
            'examination_committee_chairman_name', 'examination_committee_chairman_signature',
            'current_session', 'current_session_details',
            'current_term', 'current_term_details',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate(self, attrs):
        current_session = attrs.get(
            'current_session',
            self.instance.current_session if self.instance else None,
        )
        current_term = attrs.get(
            'current_term',
            self.instance.current_term if self.instance else None,
        )

        if current_term and not current_session:
            raise serializers.ValidationError({
                'current_session': 'A current academic session is required when a current term is selected.'
            })
        if current_term and current_term.session_id != current_session.id:
            raise serializers.ValidationError({
                'current_term': 'The selected current term must belong to the selected current academic session.'
            })

        return attrs


class ClassArmSerializer(serializers.ModelSerializer):
    class_obj = serializers.PrimaryKeyRelatedField(queryset=Class.objects.filter(is_active=True))
    capacity = serializers.IntegerField(min_value=1)
    class_name = serializers.ReadOnlyField(source='class_obj.name')

    class Meta:
        model = ClassArm
        fields = ['id', 'class_obj', 'class_name', 'name', 'code', 'capacity', 'is_active', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate(self, attrs):
        instance = self.instance.__class__.objects.get(pk=self.instance.pk) if self.instance else ClassArm()
        for attr, value in attrs.items():
            setattr(instance, attr, value)
        try:
            instance.clean()
        except DjangoValidationError as exc:
            detail = getattr(exc, 'message_dict', None) or exc.messages
            raise serializers.ValidationError(detail) from exc
        return attrs


class ClassSubjectSerializer(serializers.ModelSerializer):
    academic_session = serializers.PrimaryKeyRelatedField(queryset=AcademicSession.objects.all(), required=False)
    academic_session_name = serializers.ReadOnlyField(source='academic_session.name')
    class_obj = serializers.PrimaryKeyRelatedField(queryset=Class.objects.filter(is_active=True))
    class_name = serializers.ReadOnlyField(source='class_obj.name')
    subject = serializers.PrimaryKeyRelatedField(queryset=Subject.objects.filter(is_active=True))
    subject_name = serializers.ReadOnlyField(source='subject.name')
    subject_code = serializers.ReadOnlyField(source='subject.code')
    subject_category = serializers.ReadOnlyField(source='subject.category')
    subject_is_active = serializers.BooleanField(source='subject.is_active', read_only=True)

    class Meta:
        model = ClassSubject
        fields = [
            'id', 'academic_session', 'academic_session_name',
            'class_obj', 'class_name', 'subject', 'subject_name',
            'subject_code', 'subject_category', 'subject_is_active', 'is_compulsory',
            'choice_group', 'choice_group_min_select', 'choice_group_max_select',
            'available_tracks', 'required_for_tracks', 'display_order',
            'is_active', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'academic_session_name', 'class_name', 'created_at', 'updated_at']

    def validate(self, attrs):
        if self.instance and 'academic_session' in attrs and (
            attrs['academic_session'].pk != self.instance.academic_session_id
        ):
            raise serializers.ValidationError({
                'academic_session': 'A session subject cannot be moved to another academic session. Create a separate session subject instead.'
            })
        instance = self.instance or ClassSubject()
        for field, value in attrs.items():
            setattr(instance, field, value)
        try:
            instance.full_clean()
        except DjangoValidationError as exc:
            detail = getattr(exc, 'message_dict', None) or exc.messages
            raise serializers.ValidationError(detail) from exc
        return attrs


class ClassSessionCurriculumSerializer(serializers.ModelSerializer):
    academic_session_name = serializers.ReadOnlyField(source='academic_session.name')
    class_name = serializers.ReadOnlyField(source='class_obj.name')

    class Meta:
        model = ClassSessionCurriculum
        fields = [
            'id', 'academic_session', 'academic_session_name',
            'class_obj', 'class_name', 'minimum_subject_count',
            'minimum_subjects_by_track', 'created_at', 'updated_at',
        ]
        read_only_fields = [
            'id', 'academic_session', 'academic_session_name',
            'class_obj', 'class_name', 'created_at', 'updated_at',
        ]

    def validate(self, attrs):
        instance = self.instance or ClassSessionCurriculum()
        for field, value in attrs.items():
            setattr(instance, field, value)
        try:
            instance.full_clean()
        except DjangoValidationError as exc:
            detail = getattr(exc, 'message_dict', None) or exc.messages
            raise serializers.ValidationError(detail) from exc
        return attrs


class ClassListSerializer(serializers.ModelSerializer):
    """Compact class directory representation with database-computed counts."""
    education_level_display = serializers.CharField(source='get_education_level_display', read_only=True)
    arms_count = serializers.IntegerField(read_only=True)
    class_subjects_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Class
        fields = [
            'id', 'name', 'code', 'education_level', 'education_level_display',
            'description', 'is_active', 'arms_count', 'class_subjects_count'
        ]
        read_only_fields = fields


class ClassSerializer(serializers.ModelSerializer):
    arms = ClassArmSerializer(many=True, read_only=True)
    class_subjects = serializers.SerializerMethodField()
    education_level_display = serializers.CharField(source='get_education_level_display', read_only=True)

    def get_class_subjects(self, obj):
        rows = getattr(obj, '_session_class_subjects', None)
        if rows is None:
            request = self.context.get('request')
            session_id = request.query_params.get('academic_session') if request else None
            if not session_id:
                settings_obj = SchoolSettings.objects.only('current_session_id').first()
                session_id = settings_obj.current_session_id if settings_obj else None
            rows = obj.class_subjects.select_related(
                'academic_session', 'subject'
            )
            if session_id:
                rows = rows.filter(academic_session_id=session_id)
        return ClassSubjectSerializer(rows, many=True, context=self.context).data

    class Meta:
        model = Class
        fields = ['id', 'name', 'code', 'education_level', 'education_level_display', 'description', 'display_order', 'minimum_subject_count', 'minimum_subjects_by_track', 'is_active', 'arms', 'class_subjects', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate(self, attrs):
        instance = self.instance or Class()
        for field, value in attrs.items():
            setattr(instance, field, value)
        try:
            instance.full_clean()
        except DjangoValidationError as exc:
            detail = getattr(exc, 'message_dict', None) or exc.messages
            raise serializers.ValidationError(detail) from exc
        return attrs


class SubjectSerializer(serializers.ModelSerializer):
    category_display = serializers.CharField(source='get_category_display', read_only=True)

    class Meta:
        model = Subject
        fields = ['id', 'name', 'code', 'description', 'category', 'category_display', 'is_active', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']
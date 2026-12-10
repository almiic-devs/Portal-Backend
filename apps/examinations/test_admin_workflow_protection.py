from types import SimpleNamespace

from django.contrib import admin
from django.test import SimpleTestCase

from .admin import ReadOnlyExaminationAdmin
from .models import (
    Examination,
    AssessmentComponent,
    GradingScale,
    StudentScore,
    StudentResult,
    StudentTermSummary,
    ResultWorkflowAudit,
)


class ExaminationAdminWorkflowProtectionTests(SimpleTestCase):
    protected_models = (
        Examination,
        AssessmentComponent,
        GradingScale,
        StudentScore,
        StudentResult,
        StudentTermSummary,
        ResultWorkflowAudit,
    )

    def test_all_examination_admin_models_are_registered_as_read_only(self):
        for model in self.protected_models:
            with self.subTest(model=model.__name__):
                model_admin = admin.site._registry[model]
                self.assertIsInstance(model_admin, ReadOnlyExaminationAdmin)

    def test_superuser_can_view_but_cannot_mutate_examination_records_in_admin(self):
        user = SimpleNamespace(is_active=True, is_superuser=True)
        request = SimpleNamespace(user=user)

        for model in self.protected_models:
            with self.subTest(model=model.__name__):
                model_admin = admin.site._registry[model]
                self.assertTrue(model_admin.has_view_permission(request))
                self.assertFalse(model_admin.has_add_permission(request))
                self.assertFalse(model_admin.has_change_permission(request))
                self.assertFalse(model_admin.has_delete_permission(request))

    def test_inactive_user_cannot_view_examination_records(self):
        user = SimpleNamespace(is_active=False, is_superuser=True)
        request = SimpleNamespace(user=user)
        model_admin = admin.site._registry[StudentTermSummary]

        self.assertFalse(model_admin.has_view_permission(request))

    def test_view_permission_is_respected_for_non_superusers(self):
        def has_perm(permission):
            return permission == 'examinations.view_studenttermsummary'

        user = SimpleNamespace(
            is_active=True,
            is_superuser=False,
            has_perm=has_perm,
        )
        request = SimpleNamespace(user=user)
        model_admin = admin.site._registry[StudentTermSummary]

        self.assertTrue(model_admin.has_view_permission(request))
        self.assertFalse(model_admin.has_change_permission(request))

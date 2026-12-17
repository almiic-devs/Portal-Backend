"""Read-only term catalogue and current-term switch regression checks."""
from django.test import TestCase, override_settings
from django.urls import reverse
from django.core.exceptions import ValidationError
from apps.accounts.models import Role
from apps.academics.models import AcademicTerm, Class, TermCurriculumDraft
from apps.academics import test_controlled_term_curriculum_release as fixtures
from apps.students.services import assert_legacy_registration_writable


@override_settings(DEBUG=False, TERM_SUBJECT_SCORE_ENTRY_SCOPES=[])
class TermCatalogueNavigationTests(TestCase):
    fixture = fixtures.ControlledTermCurriculumReleaseTests
    add_subject = fixture.add_subject
    enroll = fixture.enroll
    scope = fixture.scope
    save_draft = fixture.save_draft
    generate = fixture.generate
    confirm = fixture.confirm
    setUp = fixture.setUp
    command = fixture.command

    def test_exact_term_catalogue_and_access(self):
        url = reverse('academics:term-subject-list')
        first = self.client.get(url, self.scope(self.first))
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.data['count'], 0)
        response = self.client.get(url, self.scope())
        self.assertEqual(response.status_code, 200, response.data)
        rows = {r['subject']: r for r in response.data['results']}
        self.assertEqual(set(r['source'] for r in rows.values()), {'PREPARED'})
        self.assertTrue(rows[str(self.maths.subject_id)]['is_assessed'])
        self.assertFalse(rows[str(self.tech.subject_id)]['is_assessed'])
        self.assertTrue(rows[str(self.tech.subject_id)]['is_offered'])
        self.assertFalse(rows[str(self.history.subject_id)]['is_offered'])
        self.command(apply=True)
        self.assertEqual({r['source'] for r in self.client.get(url, self.scope()).data['results']}, {'RELEASED'})
        other = Class.objects.create(name='Other', code='OTHER-D', education_level=Class.EducationLevel.JUNIOR_SECONDARY)
        self.assertEqual(self.client.get(url, {**self.scope(), 'class_obj': other.pk}).data['count'], 0)
        draft = TermCurriculumDraft.objects.get(academic_term=self.second, class_obj=self.class_obj)
        TermCurriculumDraft.objects.create(academic_term=self.second, class_obj=other, subject_rules=draft.subject_rules)
        draft_rows = self.client.get(url, {**self.scope(), 'class_obj': other.pk}).data['results']
        self.assertTrue(draft_rows)
        self.assertEqual({r['source'] for r in draft_rows}, {'DRAFT'})
        self.client.force_authenticate(self.teacher)
        self.assertEqual(self.client.get(url, self.scope()).status_code, 403)

    def test_release_navigation_and_legacy_write_guard(self):
        url = reverse('academics:curriculum-navigation')
        self.assertEqual(self.client.get(url, self.scope()).data['mode'], 'SESSION')
        self.command(apply=True)
        self.assertEqual(self.client.get(url, self.scope(self.first)).data['mode'], 'SESSION')
        self.assertEqual(self.client.get(url, self.scope()).data['mode'], 'TERM')
        # Preparing/releasing a future term must not lock the running first term.
        assert_legacy_registration_writable(self.enrollment)
        original = list(self.enrollment.subject_registrations.values())
        other = Class.objects.create(name='Other', code='MIX-D', education_level=Class.EducationLevel.JUNIOR_SECONDARY)
        enrolled = self.enroll('MIX-D-STUDENT')
        type(enrolled).objects.filter(pk=enrolled.pk).update(class_obj=other)
        scope = self.scope()
        scope.pop('class_obj')
        self.assertEqual(self.client.get(url, scope).data['mode'], 'MIXED')
        role, _ = Role.objects.get_or_create(name=Role.RoleChoices.STUDENT)
        self.enrollment.student.user.roles.add(role)
        self.client.force_authenticate(self.enrollment.student.user)
        self.assertEqual(self.client.get(url, scope).data['mode'], 'TERM')
        self.assertEqual(self.client.get(url, {**scope, 'class_obj': other.pk}).data['class_count'], 0)
        AcademicTerm.objects.filter(pk=self.first.pk).update(is_current=False)
        AcademicTerm.objects.filter(pk=self.second.pk).update(is_current=True)
        with self.assertRaises(ValidationError):
            assert_legacy_registration_writable(self.enrollment)
        legacy_url = reverse('students:student-enrollment-subjects', kwargs={'pk': self.enrollment.pk})
        response = self.client.get(legacy_url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['legacy_read_only'])
        self.assertEqual(self.client.put(legacy_url, {'subject_ids': [str(self.maths.subject_id)]}, format='json').status_code, 400)
        self.assertEqual(original, list(self.enrollment.subject_registrations.values()))

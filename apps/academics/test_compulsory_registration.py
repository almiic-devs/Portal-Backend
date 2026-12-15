from datetime import date
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.academics.compulsory_registration import reconcile_compulsory_registrations
from apps.academics.models import AcademicSession, Class, ClassArm, ClassSubject, Subject
from apps.students.models import Student, StudentEnrollment, StudentEnrollmentSubject


class CompulsoryRegistrationRegressionTests(TestCase):
    def setUp(self):
        self.session = AcademicSession.objects.create(
            name='2026/2027', start_date=date(2026, 9, 1), end_date=date(2027, 7, 31),
        )
        self.other_session = AcademicSession.objects.create(
            name='2025/2026', start_date=date(2025, 9, 1), end_date=date(2026, 7, 31),
        )
        self.junior = Class.objects.create(
            name='JSS1', code='JSS1', education_level=Class.EducationLevel.JUNIOR_SECONDARY,
        )
        self.senior = Class.objects.create(
            name='SS1', code='SS1', education_level=Class.EducationLevel.SENIOR_SECONDARY,
        )
        self.subject = Subject.objects.create(name='Basic Technology', code='BTECH')
        self.arm_a = ClassArm.objects.create(class_obj=self.junior, name='A')
        self.arm_b = ClassArm.objects.create(class_obj=self.junior, name='B')
        self.admin = User.objects.create_user(
            login_id='SYNC-ADMIN', password='Strong-test-password-1',
            is_superuser=True,
        )
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def enroll(self, suffix, *, class_obj=None, session=None, track='GENERAL', arm=None, status='ENROLLED'):
        user = User.objects.create_user(login_id=f'SYNC-{suffix}', password='Strong-test-password-1')
        student = Student.objects.create(user=user, first_name='Test', last_name=suffix)
        return StudentEnrollment.objects.create(
            student=student, class_obj=class_obj or self.junior,
            academic_session=session or self.session,
            academic_track=track, class_arm=arm,
            enrollment_date=date(2026, 9, 1), status=status,
        )

    def link(self, *, class_obj=None, session=None, subject=None, required=('GENERAL',), active=True):
        return ClassSubject.objects.create(
            academic_session=session or self.session,
            class_obj=class_obj or self.junior,
            subject=subject or self.subject,
            is_compulsory=False, available_tracks=list(required or ['GENERAL']),
            required_for_tracks=list(required), is_active=active,
        )

    def test_elective_changed_to_general_compulsory_inherits_and_confirms_all_arms(self):
        link = self.link(required=())
        a = self.enroll('A', arm=self.arm_a)
        b = self.enroll('B', arm=self.arm_b, status='REPEATING')
        self.assertFalse(a.subjects_confirmed)
        self.assertFalse(a.subject_registrations.exists())
        response = self.client.patch(
            reverse('academics:class-subject-detail', args=[link.pk]),
            {'is_compulsory': True, 'required_for_tracks': []}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        for row in (a, b):
            row.refresh_from_db()
            self.assertTrue(row.subjects_submitted)
            self.assertTrue(row.subjects_confirmed)
            self.assertTrue(row.subject_registrations.filter(class_subject=link).exists())

        new_student = self.enroll('NEW', arm=self.arm_a)
        self.assertTrue(new_student.subjects_confirmed)
        self.assertTrue(new_student.subject_registrations.filter(class_subject=link).exists())

    def test_new_general_compulsory_offering_subscribes_existing_juniors(self):
        student = self.enroll('BEFORE-CREATE')
        response = self.client.post(
            reverse('academics:class-subject-list'),
            {
                'academic_session': str(self.session.pk), 'class_obj': str(self.junior.pk),
                'subject': str(self.subject.pk), 'is_compulsory': True,
                'available_tracks': [], 'required_for_tracks': [],
            }, format='json',
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(student.subject_registrations.filter(class_subject__subject=self.subject).exists())
        student.refresh_from_db()
        self.assertTrue(student.subjects_confirmed)

    def test_junior_compulsory_subject_applies_to_all_stored_tracks_and_arms(self):
        link = ClassSubject.objects.create(
            academic_session=self.session,
            class_obj=self.junior,
            subject=self.subject,
            is_compulsory=True,
            available_tracks=['GENERAL'],
            required_for_tracks=[],
        )
        students = [
            self.enroll('JSS-GENERAL', track='GENERAL', arm=self.arm_a),
            self.enroll('JSS-SCIENCE', track='SCIENCE', arm=self.arm_b),
            self.enroll('JSS-ARTS', track='ARTS', arm=self.arm_a),
            self.enroll('JSS-COMMERCIAL', track='COMMERCIAL', arm=self.arm_b),
        ]

        result = reconcile_compulsory_registrations(self.junior, self.session)
        self.assertEqual(result['registrations_added'], 4)
        for enrollment in students:
            self.assertTrue(enrollment.subject_registrations.filter(class_subject=link).exists())
            enrollment.refresh_from_db()
            self.assertTrue(enrollment.subjects_confirmed)

        # The same class-wide rule applies to students enrolled after the
        # curriculum has already been configured.
        new_student = self.enroll('JSS-NEW-SCIENCE', track='SCIENCE', arm=self.arm_b)
        self.assertTrue(new_student.subject_registrations.filter(class_subject=link).exists())
        self.assertTrue(new_student.subjects_confirmed)

    def test_one_off_junior_subject_assignment_covers_all_arms_and_tracks(self):
        link = self.link(required=('GENERAL',))
        science = self.enroll('QUICK-SCIENCE', track='SCIENCE', arm=self.arm_a)
        arts = self.enroll('QUICK-ARTS', track='ARTS', arm=self.arm_b)
        science_before = (science.subjects_submitted, science.subjects_confirmed)
        arts_before = (arts.subjects_submitted, arts.subjects_confirmed)

        response = self.client.post(
            reverse('academics:class-subject-apply-junior-subject-to-all'),
            {
                'academic_session': str(self.session.pk),
                'class_obj': str(self.junior.pk),
                'subject': str(self.subject.pk),
            }, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['enrollments_checked'], 2)
        self.assertEqual(response.data['registrations_added'], 2)
        self.assertTrue(StudentEnrollmentSubject.objects.filter(
            student_enrollment=science, class_subject=link,
        ).exists())
        self.assertTrue(StudentEnrollmentSubject.objects.filter(
            student_enrollment=arts, class_subject=link,
        ).exists())
        link.refresh_from_db()
        self.assertTrue(link.is_compulsory)
        self.assertEqual(link.available_tracks, [])
        science.refresh_from_db()
        arts.refresh_from_db()
        self.assertEqual((science.subjects_submitted, science.subjects_confirmed), science_before)
        self.assertEqual((arts.subjects_submitted, arts.subjects_confirmed), arts_before)

    def test_repair_is_additive_idempotent_and_scoped(self):
        link = self.link()
        inactive_link = self.link(
            subject=Subject.objects.create(name='Inactive offering', code='INACT'), active=False,
        )
        inactive_subject = Subject.objects.create(name='Inactive catalogue', code='INCAT', is_active=False)
        inactive_catalogue_link = self.link(subject=inactive_subject)
        older = self.link(session=self.other_session)
        current = self.enroll('CURRENT')
        historic = self.enroll('HISTORIC', session=self.other_session)
        transferred = self.enroll('TRANSFERRED', status='TRANSFERRED')
        for row in (current, historic, transferred):
            row.subject_registrations.all().delete()
            StudentEnrollment.objects.filter(pk=row.pk).update(subjects_confirmed=False, subjects_submitted=False)

        self.assertEqual(reconcile_compulsory_registrations(self.junior, self.session, dry_run=True)['registrations_to_add'], 1)
        self.assertFalse(current.subject_registrations.exists())

        response = self.client.post(
            reverse('academics:class-subject-reconcile-compulsory'),
            {'academic_session': str(self.session.pk), 'class_obj': str(self.junior.pk)},
            format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['registrations_added'], 1)
        self.assertEqual(response.data['registrations_auto_confirmed'], 1)
        self.assertEqual(set(current.subject_registrations.values_list('class_subject_id', flat=True)), {link.pk})
        self.assertFalse(historic.subject_registrations.filter(class_subject=older).exists())
        self.assertFalse(transferred.subject_registrations.exists())
        self.assertFalse(StudentEnrollmentSubject.objects.filter(class_subject__in=[inactive_link, inactive_catalogue_link]).exists())
        again = reconcile_compulsory_registrations(self.junior, self.session)
        self.assertEqual(again['registrations_added'], 0)
        self.assertEqual(again['registrations_auto_confirmed'], 0)

    def test_unchanged_bulk_curriculum_save_repairs_missing_subscriptions(self):
        link = self.link()
        enrollment = self.enroll('NOOP')
        enrollment.subject_registrations.all().delete()
        response = self.client.post(
            reverse('academics:class-subject-sync-curriculum'),
            {
                'academic_session': str(self.session.pk), 'class_obj': str(self.junior.pk),
                'assignments': [{
                    'subject': str(link.subject_id), 'is_compulsory': link.is_compulsory,
                    'choice_group': link.choice_group, 'choice_group_min_select': link.choice_group_min_select,
                    'choice_group_max_select': link.choice_group_max_select, 'available_tracks': link.available_tracks,
                    'required_for_tracks': link.required_for_tracks, 'display_order': link.display_order,
                    'is_active': link.is_active,
                }],
            }, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(enrollment.subject_registrations.filter(class_subject=link).exists())

    def test_senior_science_inherits_only_science_and_elective_review_remains(self):
        science = self.link(class_obj=self.senior, required=('SCIENCE',))
        elective = self.link(
            class_obj=self.senior,
            subject=Subject.objects.create(name='Science elective', code='SELEC'),
            required=('SCIENCE',),
        )
        elective.required_for_tracks = []
        elective.save()
        science_student = self.enroll('SCIENCE', class_obj=self.senior, track='SCIENCE')
        arts_student = self.enroll('ARTS', class_obj=self.senior, track='ARTS')
        science_student.subject_registrations.all().delete()
        StudentEnrollmentSubject.objects.create(student_enrollment=science_student, class_subject=elective)
        reconcile_compulsory_registrations(self.senior, self.session)
        self.assertEqual(
            set(science_student.subject_registrations.values_list('class_subject_id', flat=True)),
            {science.pk, elective.pk},
        )
        self.assertFalse(arts_student.subject_registrations.exists())
        science_student.refresh_from_db()
        self.assertFalse(science_student.subjects_confirmed)

    def test_assignment_list_includes_global_active_status_and_repair_requires_admin(self):
        link = self.link()
        response = self.client.get(
            reverse('academics:class-subject-list'),
            {'academic_session': str(self.session.pk), 'class_obj': str(self.junior.pk)},
        )
        self.assertEqual(response.status_code, 200, response.data)
        rows = response.data['results']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['id'], str(link.pk))
        self.assertTrue(rows[0]['subject_is_active'])
        self.assertEqual(rows[0]['required_for_tracks'], ['GENERAL'])
        normal_student = self.enroll('NO-ADMIN').student.user
        self.client.force_authenticate(normal_student)
        response = self.client.post(
            reverse('academics:class-subject-reconcile-compulsory'),
            {'academic_session': str(self.session.pk), 'class_obj': str(self.junior.pk)},
            format='json',
        )
        self.assertEqual(response.status_code, 403)

    def test_command_previews_unless_apply_is_given(self):
        link = self.link()
        enrollment = self.enroll('COMMAND')
        enrollment.subject_registrations.all().delete()
        out = StringIO()
        call_command('reconcile_compulsory_subjects', session=self.session.name, class_code=self.junior.code, stdout=out)
        self.assertIn('PREVIEW', out.getvalue())
        self.assertFalse(enrollment.subject_registrations.exists())
        call_command('reconcile_compulsory_subjects', session=self.session.name, class_code=self.junior.code, apply=True, stdout=StringIO())
        self.assertTrue(enrollment.subject_registrations.filter(class_subject=link).exists())

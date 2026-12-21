import json
import uuid

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APITestCase

from apps.accounts.models import Role
from apps.staff.models import Staff, StaffEmployment, StaffQualification, StaffDocument
from .models import EmploymentApplication, ApplicationDocument, ApplicationReviewEvent

BASE = '/api/v1/website/'
SUBMIT = BASE + 'careers/apply/'
ADMIN = BASE + 'admin/applications/'
PDF = b'%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n'


def payload(request_id=None, **changes):
    return {
        'request_id': str(request_id or uuid.uuid4()), 'first_name': 'Example', 'middle_name': '',
        'last_name': 'Candidate', 'email': 'candidate@example.test', 'phone_number': '08012345678',
        'area': 'ACADEMIC', 'position': 'Mathematics Teacher', 'years_experience': 3,
        'bio': 'Experience supporting students and mathematics education.',
        'qualifications': json.dumps([{'qualification_name': 'BSc Mathematics', 'institution': 'Example University',
            'field_of_study': 'Mathematics', 'qualification_level': 'Bachelor', 'completion_year': 2020}]),
        'cv': SimpleUploadedFile('cv.pdf', PDF, content_type='application/pdf'),
        'privacy_accepted': 'true', 'website': '', **changes,
    }


class RecruitmentTests(APITestCase):
    def setUp(self):
        cache.clear()

    def submit(self, **changes):
        return self.client.post(SUBMIT, payload(**changes), format='multipart')

    def login(self, role_name):
        user = get_user_model().objects.create_user(login_id=f'TEST-{role_name}', password='test-password')
        role, _ = Role.objects.get_or_create(name=role_name)
        user.roles.add(role)
        self.client.force_authenticate(user)
        return user

    def test_receipt_and_idempotency(self):
        key = uuid.uuid4()
        first = self.submit(request_id=key)
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(set(first.data), {'success', 'reference', 'received_at'})
        self.assertEqual(self.submit(request_id=key).data, first.data)
        self.assertEqual(self.submit(request_id=key, position='Other').status_code, 409)
        app = EmploymentApplication.objects.get()
        self.assertEqual(app.phone_number, '+2348012345678')
        self.assertEqual(app.qualifications.get().completion_year, 2020)
        self.assertEqual(bytes(app.documents.get().content), PDF)
        self.assertEqual(app.status, 'RECEIVED')
        self.assertEqual(get_user_model().objects.count(), 0)
        self.assertEqual(Staff.objects.count(), 0)
        self.assertEqual(self.client.get(SUBMIT).status_code, 405)
        self.assertIn('no-store', first['Cache-Control'])

    def test_validation(self):
        for bad in (
            {'cv': SimpleUploadedFile('cv.pdf', b'wrong')},
            {'cv': SimpleUploadedFile('cv.exe', PDF)},
            {'cv': SimpleUploadedFile('cv.pdf', b'%PDF-1.4' + b'a' * (2*1024*1024) + b'%%EOF')},
            {'privacy_accepted': 'false'}, {'website': 'spam'}, {'qualifications': '[]'},
        ):
            with self.subTest(bad=list(bad)):
                response = self.submit(**bad)
                self.assertIn(response.status_code, (400, 413), response.data)
        self.assertFalse(EmploymentApplication.objects.exists())

    def test_throttle(self):
        for _ in range(6):
            self.assertEqual(self.submit().status_code, 201)
        self.assertEqual(self.submit().status_code, 429)

    def test_admin_review_and_staff_draft(self):
        self.assertEqual(self.submit().status_code, 201)
        app = EmploymentApplication.objects.get()
        detail = ADMIN + str(app.pk) + '/'
        doc = detail + 'documents/' + str(app.documents.get().pk) + '/'
        for path in (ADMIN, detail, doc, detail + 'staff-draft/'):
            self.assertIn(self.client.get(path).status_code, (401, 403))
        self.login('STAFF')
        self.assertEqual(self.client.get(detail).status_code, 403)
        self.assertEqual(self.client.post(detail + 'review/', {'status': 'REJECTED'}).status_code, 403)
        manager = self.login('ADMIN')
        self.assertEqual(self.client.get(ADMIN, {'status': 'RECEIVED', 'search': app.reference}).data['count'], 1)
        result = self.client.get(detail)
        self.assertEqual(result.status_code, 200)
        self.assertNotIn('content', result.data['documents'][0])
        download = self.client.get(doc)
        self.assertEqual(download.content, PDF)
        self.assertIn('attachment', download['Content-Disposition'])
        self.assertIn('no-store', download['Cache-Control'])
        self.assertEqual(self.client.get(detail + 'documents/' + str(uuid.uuid4()) + '/').status_code, 404)
        self.assertEqual(self.client.post(detail + 'review/', {'status': 'ACCEPTED'}, format='json').status_code, 400)
        self.assertEqual(self.client.post(detail + 'review/', {'status': 'SHORTLISTED', 'email': 'changed@example.test'}, format='json').status_code, 400)
        for state in ('UNDER_REVIEW', 'SHORTLISTED', 'INTERVIEW', 'ACCEPTED'):
            answer = self.client.post(detail + 'review/', {'status': state, 'internal_notes': 'Reviewed.'}, format='json')
            self.assertEqual(answer.status_code, 200, answer.data)
        self.assertEqual(ApplicationReviewEvent.objects.count(), 4)
        self.assertEqual(ApplicationReviewEvent.objects.first().actor, manager)
        draft = self.client.get(detail + 'staff-draft/').data
        self.assertTrue(draft['accepted'])
        self.assertFalse(draft['provisioning_enabled'])
        self.assertEqual(draft['staff_profile']['first_name'], app.first_name)
        self.assertEqual(draft['qualifications'][0]['institution'], 'Example University')
        self.assertIsNone(draft['hired_staff'])
        self.assertEqual(get_user_model().objects.count(), 2)
        for model in (Staff, StaffEmployment, StaffQualification, StaffDocument):
            self.assertFalse(model.objects.exists())
        self.assertEqual(self.client.delete(detail).status_code, 405)

    def test_rejection_and_duplicate_email_flag(self):
        self.assertEqual(self.submit().status_code, 201)
        app = EmploymentApplication.objects.get()
        admin = self.login('ADMIN')
        admin.email = app.email
        admin.save()
        detail = ADMIN + str(app.pk) + '/'
        response = self.client.post(detail + 'review/', {'status': 'REJECTED'}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get(detail + 'staff-draft/').data['existing_email_conflict'], True)
        self.assertFalse(Staff.objects.exists())

# MIIC Backend API Integration Audit

**Review basis:** the uploaded Django backend, including the Phase 1 v6 changes, plus the saved React/TypeScript User Management requirements brief. The complete React frontend source archive was not present in this working directory, so this document verifies the backend contract and the frontend requirements, not the frontend's actual API-client call sites.

**API root:** `/api/v1/`

**Authentication:** JWT bearer authentication. Send `Authorization: Bearer <access_token>` for protected requests.

**Default pagination:** DRF `PageNumberPagination`, 20 records per page. Paginated list responses use `count`, `next`, `previous`, and `results`.

---

## 1. Authentication and account identity

| Method | Endpoint | Purpose | Contract notes |
|---|---|---|---|
| POST | `auth/login/` | Login | Request: `username`, `password`. `username` accepts a login ID or email. Response envelope: `data.user`, `data.tokens.access`, `data.tokens.refresh`. |
| POST | `auth/logout/` | Logout | Request: `refresh`. Response uses the standard `success/message/data` envelope. |
| POST | `auth/token/refresh/` | Refresh JWT | SimpleJWT response, not the custom `success/data` envelope. |
| GET | `auth/me/` | Current account | Returns the current user only, inside `data`. This is not a user-directory endpoint. |
| POST | `auth/change-password/` | Change password | Request: `old_password`, `new_password`. |
| POST | `auth/provision/` | Provision a generic account | Request: `role`, `first_name`, `last_name`, optional `email`. Returns `data.user` and `data.temporary_password`. `STUDENT` and `STAFF` roles are rejected; use their profile-specific provisioning endpoints. |

`UserSerializer` returns `id`, `login_id`, `email`, `first_name`, `last_name`, `is_verified`, `is_active`, `roles`, and `role_names`. `is_active` is read-only.

### Consolidated profile endpoints

| Method | Endpoint | Purpose |
|---|---|---|
| GET, PATCH | `profile/me/` | Account identity, role names, available portals, profile summaries and school context. PATCH accepts `first_name`, `last_name`, and `email`. |
| GET, PATCH | `profile/staff/` | Authenticated staff member's own profile. PATCH supports contact/emergency fields, biography and photograph; it does not permit employment or designation changes. |
| GET | `profile/student/` | Authenticated student's own profile and enrollment/guardian history. |
| GET, PATCH | `profile/parent/` | Parent account and linked children; PATCH accepts basic account details. |

Use `profile/me/` for frontend portal bootstrap. Do not use `auth/me/` as a substitute for the consolidated portal context.

---

## 2. Staff management API

### Staff profiles

| Method | Endpoint | Purpose / behaviour |
|---|---|---|
| GET | `staff/` | Paginated staff list. Admins see all staff; a staff user sees their own profile. |
| GET | `staff/{id}/` | Staff details. Includes user, employment records, assignments, qualifications and documents. |
| PATCH, PUT | `staff/{id}/` | Admin profile update. `user`, `staff_id`, `email`, and nested employment/assignment/qualification/document collections are read-only. Photograph upload is supported as multipart data. |
| POST | `staff/` | Disabled with HTTP 405. Staff and linked account must be created atomically through `staff/provision/`. |
| DELETE | `staff/{id}/` | Returns HTTP 409. Permanent deletion is disabled until an explicit offboarding policy exists; the previous default delete would remove profile/history but leave the linked User active with the STAFF role. |
| POST | `staff/provision/` | Dedicated staff onboarding. Creates the User account, STAFF role and Staff profile atomically; may also create the initial employment record. |
| POST | `staff/{id}/upload_document/` | Uploads one staff document. |

### Staff provisioning request

Required:
- `first_name`
- `last_name`
- `gender` (`MALE` or `FEMALE`)

Optional:
- `middle_name`, `email`, `date_of_birth`, `passport_photograph`, `nationality`, `state_of_origin`, `lga`, `residential_address`, `phone_number`, emergency-contact fields, `bio`, `administrative_notes`
- `employment` object containing `department`, `designation`, optional `employment_type`, `start_date`, and `remarks`

The endpoint response is an envelope:

```json
{
  "success": true,
  "message": "...",
  "data": {
    "staff": { "...": "complete StaffSerializer response" },
    "temporary_password": "..."
  }
}
```

The temporary password must be shown only through the intended one-time onboarding flow and must never be written to application logs.

### Multipart requests

For a combined photograph and initial-employment submission:
- Send `multipart/form-data`.
- Send `passport_photograph` as a real image file.
- Send `employment` as a JSON-encoded object string, for example `JSON.stringify({ department, designation, employment_type, start_date, remarks })`.

The backend now parses that JSON string into the nested serializer input. A normal JSON string is not a substitute for the image file.

For later photograph changes, use `PATCH staff/{id}/` with multipart data. Staff self-service photograph changes use `PATCH profile/staff/`.

### Staff list filters

| Query parameter | Type / meaning |
|---|---|
| `department` | Department UUID in an employment record |
| `designation` | Designation UUID in an employment record |
| `status` | Employment status: `ACTIVE`, `ON_LEAVE`, `SUSPENDED`, `RESIGNED`, `TERMINATED`, `RETIRED` |
| `gender` | `MALE` or `FEMALE` |
| `state_of_origin` | Case-insensitive partial text match |
| `search` | First name, last name, login ID, email or phone number |
| `ordering` | `last_name` or `created_at` |
| `page` | Page number |

`status` filters employment history, not the User login state. A staff member with several employment records can match a status because one of those records has that status. Use `user.is_active` for account activation and `employment_records` for employment history. The staff queryset now uses `distinct()` so joins across employment history do not duplicate profiles in filtered results.

### Department and designation endpoints

| Resource | Collection endpoint | Supported filters | Fields / choices |
|---|---|---|---|
| Departments | `staff/departments/` | `is_active`, `name`, `search`, `ordering`, `page` | `name`, `code`, `description`, `head` (Staff UUID), `head_name`, `is_active`. No `staff_count` is returned. |
| Designations | `staff/designations/` | `category`, `is_active`, `search`, `ordering`, `page` | Categories: `ACADEMIC`, `ADMINISTRATIVE`, `TECHNICAL`, `SUPPORT`. |

Both resources support standard GET detail, POST, PUT, PATCH and DELETE. If a department or designation is referenced by employment history, DELETE now returns HTTP 409; deactivate it with `is_active=false` instead. `head_name` is returned as a string or null.

### Teaching assignments

Collection: `staff/assignments/`

Supported filters: `staff`, `academic_session`, `class_obj`, `subject`, `assignment_type`, `is_class_teacher`, `is_active`, plus `search`, `ordering`, and `page`.

Assignment types:
- `SUBJECT_TEACHER`
- `CLASS_TEACHER`
- `CLASS_SUPERVISOR`

Create/update request uses IDs for `staff`, `academic_session`, `class_obj`, optional `class_arm`, and optional `subject`, plus `assignment_type`, `is_class_teacher`, `is_active`, and `remarks`. A subject is mandatory for `SUBJECT_TEACHER`; class arm is optional. The selected arm must belong to the selected class, and a subject-teacher subject must be offered by that class.

The response includes nested `staff_name`, `academic_session_details`, `class_details`, `class_arm_details`, and `subject_details`. The assignment collection supports standard CRUD. Reads are scoped by role; writes are administrator-only.

### Staff capabilities not currently exposed

| Capability | Current state |
|---|---|
| Employment history CRUD after onboarding | No independent employment endpoint. Nested `employment_records` are read-only. Initial employment can be included in `staff/provision/`. |
| Qualification CRUD | No qualification endpoint. `qualifications` are read-only nested data. |
| Staff document deletion | Upload action exists; no dedicated staff-document delete route. Documents are visible in staff detail responses. |
| Department staff count | Not included in DepartmentSerializer. Do not fabricate a count in the frontend. |
| Staff account status | Exposed as `staff.user.is_active` after this patch. Employment status remains a separate concept. |

---

## 3. Academic selector APIs used by Staff Management

All routes below are under `/api/v1/academics/`. Authenticated users can read; administrators can create/update/delete.

| Resource | Endpoint | Filters |
|---|---|---|
| School settings | `settings/` | GET and PUT; current session/term context and school details. |
| Sessions | `sessions/` | `is_current`, `search`, `ordering`, `page` |
| Terms | `terms/` | `session`, `is_current`, `name`, `search`, `ordering`, `page` |
| Classes | `classes/` | `education_level`, `is_active`, `search`, `ordering`, `page` |
| Class arms | `class-arms/` | `class_obj`, `is_active`, `search`, `ordering`, `page` |
| Subjects | `subjects/` | `category`, `is_active`, `search`, `ordering`, `page` |
| Class-subject links | `class-subjects/` | `class_obj`, `subject`, `is_compulsory`, `is_active`, `search`, `ordering`, `page` |

Class detail responses include nested `arms` and `class_subjects`, but those nested collections are read-only. Create/update arms through `class-arms/` and offerings through `class-subjects/`. `ClassSubject` is global to a class, not session-specific.

---

## 4. Student and parent/guardian API findings

Student routes are under `/api/v1/students/`.

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `students/`, `students/{id}/` | List/detail, scoped by role and student/guardian/teacher access. |
| PATCH, PUT | `students/{id}/` | Administrator updates. |
| POST | `students/provision/` | Creates student User + Student profile, with optional guardians and initial enrollment. |
| POST | `students/promote/` | Bulk promotion workflow. |
| POST | `students/{id}/upload_document/` | Upload student document. |
| CRUD | `students/documents/` | Student document collection/detail routes. |
| POST | `students/` | Disabled with HTTP 405; use `students/provision/`. |
| DELETE | `students/{id}/` | Returns HTTP 409 to preserve admission and enrollment history; update the Student status instead. |

Student status values: `ACTIVE`, `INACTIVE`, `GRADUATED`, `WITHDRAWN`, `TRANSFERRED`, `SUSPENDED`.

There is no independent guardian-link CRUD endpoint and no independent student-enrollment CRUD endpoint. Guardian links and the initial enrollment can be included in student provisioning; promotion is handled by the promotion action. The parent profile endpoint returns linked children, but there is no parent directory endpoint.

---

## 5. Other API groups

| Group | Base endpoint | Main resources |
|---|---|---|
| Dashboards | `dashboard/` | `admin/`, `staff/`, `student/`, `parent/`, `academic-overview/`, `analytics/enrollments/`, `analytics/staff/`, `analytics/results/` |
| Examinations | `examinations/` | `exams/`, `components/`, `grading-scales/`, `scores/`, `subject-results/`, `term-summaries/`, `audits/`; score actions include `scores/bulk-entry/` and `scores/submit/`; summary actions include `compute/`, `workflow-transition/`, and `{id}/report-card/`. |
| Audit | `audit/logs/` | Read-only logs plus `object-history/` and `summary/`; administrator-only. |

Dashboard and profile APIViews generally use the `success/data` envelope. ModelViewSet list/detail responses generally use standard DRF payloads; list responses are paginated. Custom actions often use their own `success/message/data` envelope. The frontend API layer must handle both response families and standard DRF validation errors.

---

## 6. Cross-cutting integration findings and decisions

### No unified user directory

There is no administrator-facing `GET /api/v1/users/` or equivalent account-list endpoint. `auth/me/` and `profile/me/` return only the authenticated account. A genuine All Users page cannot be implemented from the current backend without a dedicated endpoint. Do not merge paginated Staff and Student responses to simulate a unified directory; one person can have multiple roles and pagination/counts would be misleading.

Recommended future endpoint: an administrator-only paginated user directory with search, role, `is_active`, and `is_verified` filters, returning the User identity once and optional linked Staff/Student profile summaries.

### Response envelope differences

- Auth/profile/dashboard APIViews: usually `{ success, message?, data }`.
- Provisioning actions: `{ success, message, data: { staff|student|user, temporary_password } }`.
- ModelViewSet detail and mutation responses: raw serialized resource.
- ModelViewSet lists: paginated `{ count, next, previous, results }`.
- SimpleJWT refresh: SimpleJWT's native token response.
- Validation errors: standard DRF field-error objects for serializers; custom actions may wrap them in `success=false` and `errors`.

Do not globally unwrap every response as though all endpoints return `data`.

### Staff removal policy

Staff permanent deletion is currently blocked with HTTP 409 because the model's relationship direction means deleting the Staff profile alone would leave its linked User account active and would erase employment/assignment history. Before enabling deletion, choose an offboarding policy that specifies whether employment is ended, the login is disabled, the STAFF role is removed, and how multi-role accounts are handled.

### Frontend source verification boundary

The saved React brief requires the existing API client, existing authentication infrastructure, existing theme support, and existing data-fetching conventions. The complete React source archive was not available in this review workspace; therefore, exact API-client method signatures, interceptors, React Query setup, and route call sites still need to be checked against the frontend repository before wiring components.

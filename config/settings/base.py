import os
from pathlib import Path
import environ
from datetime import timedelta

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent.parent

# Add apps directory to system path
import sys
sys.path.insert(0, os.path.join(BASE_DIR, 'apps'))

# Initialize environ
env = environ.Env(
    DEBUG=(bool, False)
)

# Read .env file if it exists
environ.Env.read_env(os.path.join(BASE_DIR, '.env'))

# Quick-start development settings - unsuitable for production
SECRET_KEY = env('SECRET_KEY')

# Public frontend origin used in report-card QR verification links. Override in local .env when testing locally.
PUBLIC_PORTAL_URL = env('PUBLIC_PORTAL_URL', default='https://portal.almawrid.com.ng').strip().rstrip('/')

# Pilot only: explicitly select class/term UUID pairs for term-based score entry.
# Leaving this empty preserves the existing session-based live workflow.
# Do not enable in production before result computation and monitoring are migrated.
TERM_SUBJECT_SCORE_ENTRY_SCOPES = env.list('TERM_SUBJECT_SCORE_ENTRY_SCOPES', default=[])


# Application definition
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    # Third-party apps
    'rest_framework',
    'rest_framework_simplejwt.token_blacklist',
    'corsheaders',
    'django_filters',
    'drf_spectacular',

    # Local apps
    'apps.core',
    'apps.accounts',
    'apps.academics',
    'apps.students',
    'apps.parents',
    'apps.staff',
    'apps.timetables',
    'apps.examinations',
    'apps.dashboard',
    'apps.audit',
    'apps.communications',
    'apps.public_website.apps.PublicWebsiteConfig',
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware', # For static files in production
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'apps.core.middleware.StudentListPerformanceMiddleware',
    'apps.audit.middleware.AuditRequestContextMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'
ASGI_APPLICATION = 'config.asgi.application'

# Database configuration: prefer DATABASE_URL (managed hosting), otherwise
# use the individual DB_* values supplied in the local development environment.
DATABASE_URL = env('DATABASE_URL', default='').strip()
if DATABASE_URL:
    DATABASES = {'default': env.db_url('DATABASE_URL')}
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': env('DB_NAME', default='school_db'),
            'USER': env('DB_USER', default='postgres'),
            'PASSWORD': env('DB_PASSWORD', default='postgres'),
            'HOST': env('DB_HOST', default='localhost'),
            'PORT': env('DB_PORT', default='5432'),
        }
    }

DATABASES['default']['CONN_MAX_AGE'] = 600
DATABASES['default']['CONN_HEALTH_CHECKS'] = True

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator', 'OPTIONS': {'min_length': 10}},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# Internationalization
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Africa/Lagos'
USE_I18N = True
USE_TZ = True

# Static and Media Files
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
# Keep media storage provider-configurable. Production deployments should use
# a persistent disk or a remote object-storage backend; report-card PDFs read
# through the storage API and do not depend on local FieldFile.path values.
DEFAULT_FILE_STORAGE_BACKEND = env(
    'DEFAULT_FILE_STORAGE_BACKEND',
    default='django.core.files.storage.FileSystemStorage',
)
DEFAULT_FILE_STORAGE_OPTIONS = env.json('DEFAULT_FILE_STORAGE_OPTIONS', default={})
STORAGES = {
    'default': {
        'BACKEND': DEFAULT_FILE_STORAGE_BACKEND,
        'OPTIONS': DEFAULT_FILE_STORAGE_OPTIONS,
    },
    'staticfiles': {
        'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage',
    },
}

MEDIA_URL = '/media/'
# On platforms with persistent storage, set MEDIA_ROOT to the mounted path.
MEDIA_ROOT = Path(env('MEDIA_ROOT', default=str(BASE_DIR / 'media')))


DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'


AUTH_USER_MODEL = 'accounts.User'

# Django REST Framework Configuration
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'apps.accounts.authentication.PasswordChangeRequiredJWTAuthentication',
    ),
    'DEFAULT_PERMISSION_CLASSES': (
        'rest_framework.permissions.IsAuthenticated',
    ),
    'DEFAULT_FILTER_BACKENDS': (
        'django_filters.rest_framework.DjangoFilterBackend',
        'rest_framework.filters.SearchFilter',
        'rest_framework.filters.OrderingFilter',
    ),
    'DEFAULT_PAGINATION_CLASS': 'apps.core.pagination.StandardResultsSetPagination',
    'PAGE_SIZE': 20,
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
    'DEFAULT_THROTTLE_RATES': {
        'login': '30/minute',
        'public_result_verification': '30/minute',
        'public_contact': '10/hour',
        'public_recruitment': '6/hour',
    },
}


AUTHENTICATION_BACKENDS = [
    'apps.accounts.backends.MultiTypeAuthBackend',
    'django.contrib.auth.backends.ModelBackend',
]


# OpenAPI & Swagger UI (drf-spectacular)
SPECTACULAR_SETTINGS = {
    'TITLE': 'School Management System API',
    'DESCRIPTION': 'Production-ready backend API for school portal and website',
    'VERSION': '1.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
    'ENUM_NAME_OVERRIDES': {
        'RoleEnum': 'apps.accounts.models.Role.RoleChoices',
        'ParentRelationshipEnum': 'apps.students.models.StudentGuardian.RelationshipChoices',
        'StudentStatusEnum': 'apps.students.models.Student.StatusChoices',
        'EnrollmentStatusEnum': 'apps.students.models.StudentEnrollment.EnrollmentStatus',
        'EnrollmentTypeEnum': 'apps.students.models.StudentEnrollment.EnrollmentType',
        'SubjectCategoryEnum': 'apps.academics.models.Subject.Category',
        'DesignationCategoryEnum': 'apps.staff.models.Designation.Category',
        'AssessmentCategoryEnum': 'apps.examinations.models.AssessmentCategory',
        'AcademicTermNameEnum': 'apps.academics.models.AcademicTerm.TermChoices',
        'EducationLevelEnum': 'apps.academics.models.Class.EducationLevel',
        'StaffEmploymentTypeEnum': 'apps.staff.models.StaffEmployment.EmploymentType',
        'StaffEmploymentStatusEnum': 'apps.staff.models.StaffEmployment.EmploymentStatus',
        'TeacherAssignmentTypeEnum': 'apps.staff.models.TeacherAssignment.AssignmentType',
        'ExaminationTypeEnum': 'apps.examinations.models.Examination.ExamType',
        'ExaminationStatusEnum': 'apps.examinations.models.Examination.ExamStatus',
        'ResultWorkflowStatusEnum': 'apps.examinations.models.ResultWorkflowStatus',
        'ScoreSubmissionStatusEnum': 'apps.examinations.models.StudentScore.ScoreSubmissionStatus',
        'AuditActionEnum': 'apps.audit.models.AuditAction',
        'AuditCategoryEnum': 'apps.audit.models.AuditCategory',
    },
}


SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=60),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=7),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
    'AUTH_HEADER_TYPES': ('Bearer',),
}



# Web Push (VAPID) configuration. Private key stays server-side only.
WEB_PUSH_VAPID_PUBLIC_KEY = env('WEB_PUSH_VAPID_PUBLIC_KEY', default='').strip()
WEB_PUSH_VAPID_PRIVATE_KEY = env('WEB_PUSH_VAPID_PRIVATE_KEY', default='').strip()
WEB_PUSH_VAPID_SUBJECT = env('WEB_PUSH_VAPID_SUBJECT', default='mailto:admin@almawrid.com.ng').strip()

# Optional website enquiry office email. An empty recipient disables alerts
# without disabling the database inbox. Keep all credentials server-side.
CONTACT_NOTIFICATION_EMAIL = env('CONTACT_NOTIFICATION_EMAIL', default='').strip()
EMAIL_BACKEND = env('EMAIL_BACKEND', default='django.core.mail.backends.smtp.EmailBackend')
EMAIL_HOST = env('EMAIL_HOST', default='localhost')
EMAIL_PORT = env.int('EMAIL_PORT', default=587)
EMAIL_HOST_USER = env('EMAIL_HOST_USER', default='')
EMAIL_HOST_PASSWORD = env('EMAIL_HOST_PASSWORD', default='')
EMAIL_USE_TLS = env.bool('EMAIL_USE_TLS', default=True)
EMAIL_USE_SSL = env.bool('EMAIL_USE_SSL', default=False)
EMAIL_TIMEOUT = env.int('EMAIL_TIMEOUT', default=5)
DEFAULT_FROM_EMAIL = env('DEFAULT_FROM_EMAIL', default='webmaster@localhost')

# School mailbox client (separate from DEFAULT_FROM_EMAIL and existing alerts).
# Only trusted deployment environment variables set connection destinations.
SCHOOL_MAIL_IMAP_HOST = env('SCHOOL_MAIL_IMAP_HOST', default='').strip()
SCHOOL_MAIL_SMTP_HOST = env('SCHOOL_MAIL_SMTP_HOST', default='').strip()
SCHOOL_MAIL_SMTP_PORT = env.int('SCHOOL_MAIL_SMTP_PORT', default=465)
SCHOOL_MAIL_PASSWORDS = {
    key: env(f'SCHOOL_MAIL_{key.upper()}_PASSWORD', default='')
    for key in ('info', 'admission', 'careers', 'noreply')
}

"""Fast, isolated settings for local Django test commands only.

Do not run the application server with these settings. SQLite and the fast
password hasher are intentionally limited to this explicit test module.
"""
from .development import *
from tempfile import TemporaryDirectory

DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}
PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
_test_media = TemporaryDirectory(prefix='almiic-test-media-')
MEDIA_ROOT = Path(_test_media.name)
STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}
TERM_SUBJECT_SCORE_ENTRY_SCOPES = []

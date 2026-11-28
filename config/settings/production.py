from .base import *
from django.core.exceptions import ImproperlyConfigured

DEBUG = False

# Read allowed hosts safely as a list from environment variables
ALLOWED_HOSTS = env.list('ALLOWED_HOSTS', default=[])
if not ALLOWED_HOSTS:
    raise ImproperlyConfigured('ALLOWED_HOSTS must be configured in production.')

# Production must use the managed database URL supplied by the host. Do not
# silently fall back to the development PostgreSQL credentials in base.py.
if not env('DATABASE_URL', default=''):
    raise ImproperlyConfigured('DATABASE_URL must be configured in production.')
DATABASES = {'default': env.db('DATABASE_URL')}

# CORS configuration for production domains
CORS_ALLOWED_ORIGINS = env.list('CORS_ALLOWED_ORIGINS', default=[])
CSRF_TRUSTED_ORIGINS = env.list('CSRF_TRUSTED_ORIGINS', default=[])
CORS_ALLOW_CREDENTIALS = True

# Security Hardening
SECURE_SSL_REDIRECT = True
# Render and similar platforms terminate TLS at a trusted reverse proxy.
# This header lets Django recognise the original HTTPS request and avoids
# redirect loops when SECURE_SSL_REDIRECT is enabled.
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'
SECURE_REFERRER_POLICY = 'same-origin'
SECURE_CROSS_ORIGIN_OPENER_POLICY = 'same-origin'
SESSION_COOKIE_SAMESITE = 'Lax'
CSRF_COOKIE_SAMESITE = 'Lax'
SECURE_HSTS_SECONDS = 31536000 # 1 year
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True
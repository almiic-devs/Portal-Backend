"""Cloudinary-backed Django media storage for Al-MIIC.

The backend is deliberately implemented against Django's Storage API and the
official Cloudinary Python SDK. Local development continues to use Django's
FileSystemStorage; production opts in through DEFAULT_FILE_STORAGE_BACKEND.

Stored names use a compact, reversible marker (cld|resource_type|public_id[|format])
so existing database values remain untouched and legacy local media paths can
still be resolved through MEDIA_URL / MEDIA_ROOT when available.
"""
from __future__ import annotations

import logging
import os
import re
import urllib.request
import uuid
from pathlib import PurePosixPath

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, Storage
from django.utils.deconstruct import deconstructible
from django.utils.text import get_valid_filename

logger = logging.getLogger(__name__)

_IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.tif', '.tiff', '.avif', '.heic'}
_VIDEO_EXTENSIONS = {'.mp4', '.mov', '.webm', '.avi', '.m4v', '.mpeg', '.mpg'}


def _cloudinary_modules():
    try:
        import cloudinary
        import cloudinary.uploader
        import cloudinary.api
        import cloudinary.utils
    except ImportError as exc:  # pragma: no cover - depends on deployment extras
        raise RuntimeError(
            'Cloudinary storage is enabled but the "cloudinary" package is not installed. '
            'Install backend/requirements.txt and redeploy.'
        ) from exc

    config = cloudinary.config(secure=True)
    if not config.cloud_name or not config.api_key or not config.api_secret:
        raise RuntimeError(
            'Cloudinary credentials are missing. Configure CLOUDINARY_URL on the Render backend.'
        )
    return cloudinary


def _is_cloudinary_name(name: str) -> bool:
    return isinstance(name, str) and name.startswith('cld|')


def _parse_cloudinary_name(name: str):
    # cld|<resource_type>|<public_id>|<format>
    parts = name.split('|', 3)
    if len(parts) < 3 or parts[0] != 'cld':
        raise ValueError('Not a Cloudinary storage name.')
    resource_type = parts[1]
    if resource_type not in {'image', 'video', 'raw'}:
        raise ValueError('Unsupported Cloudinary resource type in stored file name.')
    public_id = parts[2]
    fmt = parts[3] if len(parts) == 4 else ''
    return resource_type, public_id, fmt


@deconstructible
class CloudinaryMediaStorage(Storage):
    """Store uploaded media in Cloudinary and deliver it through its CDN."""

    def __init__(self, *args, **kwargs):
        self.root_folder = (os.environ.get('CLOUDINARY_FOLDER') or 'bytenol-backend').strip('/ ')
        self.legacy_storage = FileSystemStorage(location=settings.MEDIA_ROOT, base_url=settings.MEDIA_URL)

    def _save(self, name, content):
        cloudinary = _cloudinary_modules()
        original = PurePosixPath(str(name).replace('\\', '/'))
        extension = original.suffix.lower()
        if extension in _VIDEO_EXTENSIONS:
            resource_type = 'video'
            fmt = extension.lstrip('.')
        elif extension in _IMAGE_EXTENSIONS:
            resource_type = 'image'
            fmt = 'jpg' if extension == '.jpeg' else extension.lstrip('.')
        else:
            resource_type = 'raw'
            fmt = ''

        # Keep logical upload folders (students/passports, staff/documents, etc.)
        # but never expose a student's name/admission number in the Cloudinary ID.
        relative_parent = str(original.parent)
        safe_parts = [re.sub(r'[^A-Za-z0-9_-]+', '-', part).strip('-') for part in relative_parent.split('/') if part not in {'', '.'}]
        folder_parts = [self.root_folder] + [part for part in safe_parts if part]
        public_id = '/'.join(folder_parts + [uuid.uuid4().hex])
        if resource_type == 'raw':
            # Cloudinary raw public IDs retain the original extension.
            public_id = f'{public_id}{extension}'

        if hasattr(content, 'seek'):
            try:
                content.seek(0)
            except (OSError, ValueError):
                pass

        options = {
            'public_id': public_id,
            'resource_type': resource_type,
            'overwrite': False,
            'unique_filename': False,
            'use_filename': False,
            'invalidate': True,
        }
        try:
            result = cloudinary.uploader.upload(content, **options)
        except Exception as exc:
            logger.exception('Cloudinary upload failed for media path %s', original.parent)
            raise RuntimeError(f'Cloudinary could not store the uploaded file: {exc}') from exc

        stored_public_id = result.get('public_id') or public_id
        stored_type = result.get('resource_type') or resource_type
        stored_format = (result.get('format') or fmt).lower() if stored_type in {'image', 'video'} else ''
        if stored_type == 'raw':
            return f'cld|raw|{stored_public_id}'
        return f'cld|{stored_type}|{stored_public_id}|{stored_format}'

    def _open(self, name, mode='rb'):
        if not _is_cloudinary_name(name):
            return self.legacy_storage.open(name, mode)
        if mode not in {'rb', 'r'}:
            raise ValueError('Cloudinary media is read-only through Django storage.')
        url = self.url(name)
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                return ContentFile(response.read(), name=PurePosixPath(name).name)
        except Exception as exc:
            raise OSError(f'Unable to retrieve Cloudinary asset: {exc}') from exc

    def _url(self, name):
        if not _is_cloudinary_name(name):
            return self.legacy_storage.url(name)
        cloudinary = _cloudinary_modules()
        resource_type, public_id, fmt = _parse_cloudinary_name(name)
        options = {'resource_type': resource_type, 'secure': True, 'type': 'upload'}
        if fmt and resource_type in {'image', 'video'}:
            options['format'] = fmt
        url, _ = cloudinary.utils.cloudinary_url(public_id, **options)
        return url

    def url(self, name):
        return self._url(name)

    def delete(self, name):
        if not name:
            return
        if not _is_cloudinary_name(name):
            # Legacy files are only deleted from the old local media directory.
            return self.legacy_storage.delete(name)
        cloudinary = _cloudinary_modules()
        resource_type, public_id, _ = _parse_cloudinary_name(name)
        try:
            cloudinary.uploader.destroy(public_id, resource_type=resource_type, invalidate=True)
        except Exception:
            logger.exception('Cloudinary delete failed for stored media key %s', name)
            raise

    def exists(self, name):
        if not _is_cloudinary_name(name):
            return self.legacy_storage.exists(name)
        # New uploads use random UUID public IDs in _save(), so collisions are
        # practically impossible and no Admin API request is needed here.
        return False

    def size(self, name):
        if not _is_cloudinary_name(name):
            return self.legacy_storage.size(name)
        cloudinary = _cloudinary_modules()
        resource_type, public_id, _ = _parse_cloudinary_name(name)
        result = cloudinary.api.resource(public_id, resource_type=resource_type)
        return int(result.get('bytes', 0))

    def path(self, name):
        if not _is_cloudinary_name(name):
            return self.legacy_storage.path(name)
        raise NotImplementedError('Cloudinary assets do not have a local filesystem path.')

    def listdir(self, path):
        if path:
            return [], []
        return [], []

    def get_available_name(self, name, max_length=None):
        # _save() creates a UUID-based Cloudinary public ID. Preserve the
        # upload_to directory so assets remain organised by model/field.
        # Do not call Cloudinary's Admin API merely to check a collision.
        path = PurePosixPath(str(name).replace('\\', '/'))
        safe_parts = [get_valid_filename(part) for part in path.parts if part not in {'', '.', '/', '..'}]
        return '/'.join(safe_parts)

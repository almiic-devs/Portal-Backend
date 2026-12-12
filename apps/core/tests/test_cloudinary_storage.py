from unittest.mock import patch, MagicMock
from django.test import SimpleTestCase, override_settings
from django.core.files.base import ContentFile
from apps.core.storage import CloudinaryMediaStorage


class CloudinaryMediaStorageTests(SimpleTestCase):
    @patch('cloudinary.config')
    @patch('cloudinary.uploader.upload')
    def test_image_upload_returns_compact_storage_key(self, upload, config):
        config.return_value = MagicMock(cloud_name='demo', api_key='key', api_secret='secret')
        upload.return_value = {'public_id': 'almiic/students/passports/abc123', 'resource_type': 'image', 'format': 'png'}
        storage = CloudinaryMediaStorage()
        key = storage.save('students/passports/photo.png', ContentFile(b'image-bytes', name='photo.png'))
        self.assertEqual(key, 'cld|image|almiic/students/passports/abc123|png')
        self.assertLessEqual(len(key), 100)

    @patch('cloudinary.config')
    @patch('cloudinary.uploader.upload')
    def test_pdf_upload_uses_raw_resource_type(self, upload, config):
        config.return_value = MagicMock(cloud_name='demo', api_key='key', api_secret='secret')
        upload.return_value = {'public_id': 'almiic/students/documents/abc123.pdf', 'resource_type': 'raw'}
        storage = CloudinaryMediaStorage()
        key = storage.save('students/documents/document.pdf', ContentFile(b'%PDF', name='document.pdf'))
        self.assertEqual(key, 'cld|raw|almiic/students/documents/abc123.pdf')

    @patch('cloudinary.config')
    @patch('cloudinary.utils.cloudinary_url')
    def test_cloudinary_key_generates_secure_url(self, cloudinary_url, config):
        config.return_value = MagicMock(cloud_name='demo', api_key='key', api_secret='secret')
        cloudinary_url.return_value = ('https://res.cloudinary.com/demo/image/upload/sample.png', {})
        storage = CloudinaryMediaStorage()
        url = storage.url('cld|image|almiic/students/passports/sample|png')
        self.assertTrue(url.startswith('https://res.cloudinary.com/'))

    def test_upload_path_is_preserved_for_cloudinary_folder_routing(self):
        storage = CloudinaryMediaStorage()
        self.assertEqual(storage.get_available_name('students/passports/photo one.png'), 'students/passports/photo_one.png')

    def test_legacy_key_is_not_rewritten_as_cloudinary(self):
        storage = CloudinaryMediaStorage()
        self.assertEqual(storage.exists('students/passports/old-photo.png'), False)

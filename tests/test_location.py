import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from PIL.TiffImagePlugin import IFDRational

from wardrobe_db.location import extract_exif_location, validate_location


def photo(gps=True, south=False):
    output = io.BytesIO()
    exif = Image.Exif()
    if gps:
        exif[0x8825] = {
            1: 'S' if south else 'N', 2: (IFDRational(31), IFDRational(12), IFDRational(30)),
            3: 'W' if south else 'E', 4: (IFDRational(121), IFDRational(30), IFDRational(0)),
        }
    Image.new('RGB', (20, 20), '#748b76').save(output, format='JPEG', exif=exif)
    output.seek(0)
    return output


class LocationTests(unittest.TestCase):
    def test_real_exif_and_stream_preserved(self):
        image = photo()
        location = extract_exif_location(image)
        self.assertAlmostEqual(location['latitude'], 31.2083333)
        self.assertEqual(location['longitude'], 121.5)
        self.assertEqual(location['source'], 'exif')
        self.assertEqual(image.tell(), 0)
        self.assertFalse(image.closed)
        self.assertEqual(extract_exif_location(photo(south=True))['longitude'], -121.5)

    def test_missing_corrupt_and_invalid_gps_do_not_fail(self):
        self.assertIsNone(extract_exif_location(photo(gps=False)))
        self.assertIsNone(extract_exif_location(io.BytesIO(b'broken exif')))
        self.assertIsNone(extract_exif_location(None))

    def test_validation_and_zero_coordinates(self):
        self.assertEqual(validate_location({'latitude': 0, 'longitude': 0})['latitude'], 0)
        self.assertIsNone(validate_location('null'))
        for value in [[], 'bad', {'latitude': True, 'longitude': 10},
                      {'latitude': 91, 'longitude': 1}, {'latitude': 0, 'longitude': float('nan')},
                      {'latitude': 0, 'longitude': 180.1}, {'latitude': 1},
                      {'latitude': '31', 'longitude': 12}]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_location(value)


@unittest.skipUnless(os.environ.get('DJANGO_SETTINGS_MODULE') == 'tests.location_settings',
                     'Run with DJANGO_SETTINGS_MODULE=tests.location_settings for isolated API tests')
class LocationApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import django
        django.setup()
        from django.apps import apps
        from django.db import connections
        connection = connections['business']
        connection.ensure_connection()
        connection.connection.create_collation('utf8mb3_general_ci', lambda a, b: (a > b) - (a < b))
        with connection.schema_editor() as schema:
            for model in apps.get_app_config('wardrobe_db').get_models():
                schema.create_model(model)

    def setUp(self):
        from rest_framework.test import APIRequestFactory
        from wardrobe_db.models import Pictures
        Pictures.objects.all().delete()
        self.factory = APIRequestFactory()

    def call(self, view, data=None, method='post', authenticated=True, multipart=False):
        from rest_framework.test import force_authenticate
        request = getattr(self.factory, method)('/', data or {}, format='multipart' if multipart else 'json', HTTP_AUTHORIZATION='Bearer test')
        if authenticated:
            force_authenticate(request, user=SimpleNamespace(is_authenticated=True))
        return view(request)

    def test_backfill_existing_files_and_collection_members(self):
        from django.core.management import call_command
        from django.test import override_settings
        from wardrobe_db.models import Pictures, CollectionItems
        command_module = 'wardrobe_db.management.commands.backfill_photo_locations'
        manual = validate_location({'latitude': 0, 'longitude': 0, 'name': '手动地点'})
        collection = Pictures.objects.create(href='cover.jpg', is_collection=True)
        shared = Pictures.objects.create(href='gps.jpg')
        protected = Pictures.objects.create(href='manual.jpg', location=manual)
        member = CollectionItems.objects.create(collection=collection, image_href='gps.jpg')
        member_only = CollectionItems.objects.create(collection=collection, image_href='member.jpg')
        Pictures.objects.create(href='no-gps.jpg')
        Pictures.objects.create(href='broken.jpg')
        Pictures.objects.create(href='missing.jpg')
        output, errors = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as folder, override_settings(IMAGE_STORAGE_PATH=folder):
            for name in ['gps.jpg', 'member.jpg', 'manual.jpg', 'cover.jpg']:
                Path(folder, name).write_bytes(photo().read())
            Path(folder, 'no-gps.jpg').write_bytes(photo(gps=False).read())
            Path(folder, 'broken.jpg').write_bytes(b'broken image')
            with patch(command_module + '.extract_exif_location', wraps=extract_exif_location) as extract:
                call_command('backfill_photo_locations', batch_size=2, stdout=output, stderr=errors)
            names = [Path(call.args[0].name).name for call in extract.call_args_list]
            self.assertEqual(names.count('gps.jpg'), 1)
            self.assertNotIn('manual.jpg', names)
            self.assertNotIn('cover.jpg', names)
        for record in [shared, member, member_only]:
            record.refresh_from_db()
            self.assertEqual(record.location['source'], 'exif')
        protected.refresh_from_db()
        self.assertEqual(protected.location, manual)
        collection.refresh_from_db()
        self.assertIsNone(collection.location)
        self.assertIn('图片 1 条，合集成员 2 条', output.getvalue())
        self.assertIn('无有效 GPS 2 个，无法读取 1 个', output.getvalue())
        self.assertIn('missing.jpg', errors.getvalue())

    def test_backfill_dry_run_overwrite_and_repeat(self):
        from django.core.management import call_command
        from wardrobe_db.models import Pictures
        manual = validate_location({'latitude': 0, 'longitude': 0, 'name': '手动地点'})
        record = Pictures.objects.create(href='gps.jpg', location=manual)
        plain = Pictures.objects.create(href='plain.jpg', location=manual)
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, 'gps.jpg').write_bytes(photo().read())
            Path(folder, 'plain.jpg').write_bytes(photo(gps=False).read())
            output = io.StringIO()
            call_command('backfill_photo_locations', image_root=folder, overwrite=True, dry_run=True, stdout=output)
            record.refresh_from_db()
            self.assertEqual(record.location, manual)
            self.assertIn('预计更新：图片 1 条', output.getvalue())
            call_command('backfill_photo_locations', image_root=folder, overwrite=True, stdout=io.StringIO())
            record.refresh_from_db()
            plain.refresh_from_db()
            self.assertEqual(record.location['source'], 'exif')
            self.assertEqual(plain.location, manual)
            output = io.StringIO()
            call_command('backfill_photo_locations', image_root=folder, stdout=output)
            self.assertIn('扫描 0 个原图文件', output.getvalue())

    def test_backfill_preserves_concurrent_manual_edit(self):
        from django.core.management import call_command
        from wardrobe_db.models import Pictures
        record = Pictures.objects.create(href='gps.jpg')
        manual = validate_location({'latitude': 1, 'longitude': 2})

        def concurrent_edit(image):
            Pictures.objects.filter(href=record.href).update(location=manual)
            return extract_exif_location(image)

        with tempfile.TemporaryDirectory() as folder:
            Path(folder, 'gps.jpg').write_bytes(photo().read())
            with patch('wardrobe_db.management.commands.backfill_photo_locations.extract_exif_location', side_effect=concurrent_edit):
                call_command('backfill_photo_locations', image_root=folder, stdout=io.StringIO())
        record.refresh_from_db()
        self.assertEqual(record.location, manual)

    def test_preview_auth_and_real_exif(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from wardrobe_db.views.location_views import previewLocation
        response = self.call(previewLocation, authenticated=False)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.call(previewLocation).status_code, 400)
        response = self.call(previewLocation, {'image': SimpleUploadedFile('gps.jpg', photo().read())}, multipart=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)['location']['longitude'], 121.5)

    def test_upload_normal_quick_manual_and_removed(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from wardrobe_db.models import Pictures
        from wardrobe_db.views.image_views import newImage
        from wardrobe_db.location import validate_location
        manual = validate_location({'latitude': -20, 'longitude': 0, 'name': '海边'})
        cases = [('normal', {}, False), ('quick', {}, True),
                 ('manual', {'location': json.dumps(manual)}, False), ('removed', {'location': 'null'}, False)]
        for href, extra, quick in cases:
            with self.subTest(href=href), patch('wardrobe_db.views.image_views.requests.post') as upload, patch('wardrobe_db.views.image_views.nlp_engine.update'):
                upload.return_value = SimpleNamespace(status_code=200, text=json.dumps({'md5': href + '.jpg'}))
                response = self.call(newImage, {
                    'image': SimpleUploadedFile('gps.jpg', photo().read()), 'title': '回忆', 'date': '2026-11-09',
                    'unprocessed': str(quick).lower(), **extra,
                }, multipart=True)
                self.assertEqual(response.status_code, 200, response.content)
                picture = Pictures.objects.get(href=href + '.jpg')
                if href == 'manual': self.assertEqual(picture.location, manual)
                elif href == 'removed': self.assertIsNone(picture.location)
                else: self.assertEqual(picture.location['source'], 'exif')

    def test_edit_omit_clear_invalid_and_detail(self):
        from wardrobe_db.models import Pictures, CollectionItems
        from wardrobe_db.views.image_views import setImageDetail, getImageDetail
        location = validate_location({'latitude': 0, 'longitude': 0})
        picture = Pictures.objects.create(href='zero.jpg', location=location)
        collection = Pictures.objects.create(href='collection.jpg', is_collection=True)
        member = CollectionItems.objects.create(collection=collection, image_href=picture.href, location=location)
        self.assertEqual(self.call(setImageDetail, {'src': picture.href, 'title': '标题'}).status_code, 200)
        picture.refresh_from_db()
        self.assertEqual(picture.location, location)
        with patch('wardrobe_db.views.image_views.get_image_usage', return_value=[]):
            response = self.call(getImageDetail, {'src': picture.href})
            self.assertEqual(json.loads(response.content)['location'], location)
        self.assertEqual(self.call(setImageDetail, {'src': picture.href, 'location': {'latitude': 99, 'longitude': 0}}).status_code, 400)
        picture.refresh_from_db()
        self.assertEqual(picture.location, location)
        self.assertEqual(self.call(setImageDetail, {'src': picture.href, 'location': None}).status_code, 200)
        picture.refresh_from_db()
        self.assertIsNone(picture.location)
        member.refresh_from_db()
        self.assertIsNone(member.location)

    def test_collection_merge_preserves_individual_coordinates(self):
        from wardrobe_db.models import Pictures, CollectionItems
        from wardrobe_db.views.collection_views import mergeIntoCollection
        first = validate_location({'latitude': 31, 'longitude': 121})
        second = validate_location({'latitude': -10, 'longitude': -70})
        Pictures.objects.create(href='first.jpg', location=first)
        Pictures.objects.create(href='second.jpg', location=second)
        with patch('wardrobe_db.views.collection_views.threading.Thread'):
            response = self.call(mergeIntoCollection, {'src': ['first.jpg', 'second.jpg']})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(CollectionItems.objects.get(image_href='first.jpg').location, first)
        self.assertEqual(CollectionItems.objects.get(image_href='second.jpg').location, second)
        self.assertFalse(Pictures.objects.filter(href__in=['first.jpg', 'second.jpg']).exists())

    def test_map_includes_collection_items_deduplicates_and_ignores_unlocated(self):
        from wardrobe_db.models import Pictures, CollectionItems
        from wardrobe_db.views.location_views import locatedImages
        location = validate_location({'latitude': 0, 'longitude': 0})
        Pictures.objects.create(href='one.jpg', location=location)
        Pictures.objects.create(href='unlocated.jpg')
        collection = Pictures.objects.create(href='collection.jpg', is_collection=True)
        CollectionItems.objects.create(collection=collection, image_href='one.jpg', location=location)
        CollectionItems.objects.create(collection=collection, image_href='two.jpg', location=location)
        response = self.call(locatedImages, method='get')
        images = json.loads(response.content)['images']
        self.assertEqual({image['src'] for image in images}, {'one.jpg', 'two.jpg'})
        self.assertEqual(next(image for image in images if image['src'] == 'two.jpg')['detailSrc'], collection.href)


if __name__ == '__main__':
    unittest.main()

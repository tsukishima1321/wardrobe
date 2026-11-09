from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import router, transaction

from wardrobe_db.location import extract_exif_location
from wardrobe_db.models import CollectionItems, Pictures


class Command(BaseCommand):
    help = '从已有原图的 EXIF GPS 回填图片及合集成员的位置，默认保留已有位置。'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='仅扫描并统计，不修改数据库。')
        parser.add_argument('--overwrite', action='store_true', help='用有效 EXIF 位置覆盖已有位置，包括手动选点。')
        parser.add_argument('--image-root', help='原图目录，默认使用 settings.IMAGE_STORAGE_PATH。')
        parser.add_argument('--batch-size', type=int, default=500, help='查询分块大小及进度输出间隔，默认 500。')

    def handle(self, *args, **options):
        batch_size = options['batch_size']
        if batch_size <= 0:
            raise CommandError('--batch-size 必须大于 0')
        root = Path(options['image_root'] or settings.IMAGE_STORAGE_PATH).expanduser().resolve()
        if not root.is_dir():
            raise CommandError(f'原图目录不存在或不是目录：{root}')

        database = router.db_for_write(Pictures)
        pictures = Pictures.objects.using(database).filter(is_collection=False)
        members = CollectionItems.objects.using(database).all()
        if not options['overwrite']:
            pictures = pictures.filter(location__isnull=True)
            members = members.filter(location__isnull=True)
        # UNION deduplicates files shared by standalone records and collections.
        # Clear CollectionItems' default ordering before constructing the union.
        candidates = (pictures.order_by().values_list('href', flat=True)
                      .union(members.order_by().values_list('image_href', flat=True))
                      .order_by('href'))
        scanned = updated_pictures = updated_members = no_gps = unreadable = 0
        dry_run = options['dry_run']
        self.stdout.write(f'{"预览" if dry_run else "回填"}图片位置，原图目录：{root}')

        for href in candidates.iterator(chunk_size=batch_size):
            scanned += 1
            try:
                path = (root / href).resolve()
                if not path.is_relative_to(root):
                    raise OSError('图片路径超出原图目录')
                with path.open('rb') as image:
                    location = extract_exif_location(image)
            except OSError as exc:
                unreadable += 1
                self.stderr.write(self.style.WARNING(f'跳过 {href}：{exc}'))
                location = None
            else:
                if location is None:
                    no_gps += 1

            if location is not None:
                photo_rows = pictures.filter(href=href)
                member_rows = members.filter(image_href=href)
                if dry_run:
                    photo_count, member_count = photo_rows.count(), member_rows.count()
                else:
                    # Recheck NULL at write time so a concurrent manual edit wins.
                    with transaction.atomic(using=database):
                        photo_count = photo_rows.update(location=location)
                        member_count = member_rows.update(location=location)
                updated_pictures += photo_count
                updated_members += member_count
                if options['verbosity'] >= 2:
                    self.stdout.write(f'{href}: {location["latitude"]}, {location["longitude"]}'
                                      f'（图片 {photo_count}，合集成员 {member_count}）')
            if options['verbosity'] >= 1 and scanned % batch_size == 0:
                self.stdout.write(f'已扫描 {scanned} 个原图文件')

        self.stdout.write(self.style.SUCCESS(
            f'{"预览完成，预计更新" if dry_run else "回填完成，已更新"}：图片 {updated_pictures} 条，'
            f'合集成员 {updated_members} 条；扫描 {scanned} 个原图文件，'
            f'无有效 GPS {no_gps} 个，无法读取 {unreadable} 个。'
        ))

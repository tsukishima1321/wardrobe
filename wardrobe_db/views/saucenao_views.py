import re
from collections.abc import Mapping
from pathlib import Path
from tempfile import NamedTemporaryFile

from django.conf import settings
from django.db import transaction
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from wardrobe_db import saucenao
from wardrobe_db.models import CollectionItems, Pictures
from wardrobe_db.property_aliases import BUSINESS_DB, load_aliases, normalize_properties


def _key_path():
    return Path(settings.SAUCENAO_KEY_FILE)


def _read_key():
    try:
        return _key_path().read_text(encoding='utf-8').strip()
    except FileNotFoundError:
        return ''


@api_view(['GET', 'PUT'])
@permission_classes([IsAuthenticated])
def config(request):
    try:
        if request.method == 'PUT':
            key = request.data.get('apiKey') if isinstance(request.data, Mapping) else None
            if not isinstance(key, str) or (key.strip() and not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', key.strip())):
                return Response({'message': '请输入有效的 SauceNAO API Key。'}, status=400)
            path = _key_path()
            if key.strip():
                with NamedTemporaryFile(dir=path.parent, prefix='.saucenao-key-', delete=False) as temp:
                    staged = Path(temp.name)
                    try:
                        temp.write(key.strip().encode('utf-8'))
                        temp.close()
                        staged.replace(path)
                    finally:
                        staged.unlink(missing_ok=True)
            else:
                path.unlink(missing_ok=True)
        return Response({'configured': bool(_read_key())})
    except (OSError, UnicodeError):
        return Response({'message': '无法读取或保存 SauceNAO 配置。'}, status=500)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def search(request):
    try:
        key = _read_key()
    except (OSError, UnicodeError):
        return Response({'message': '无法读取 SauceNAO 配置。'}, status=500)
    if not key:
        return Response({'message': '请先在管理 → 配置中保存 SauceNAO API Key。', 'code': 'not_configured'}, status=400)

    image = request.FILES.get('image')
    src = request.data.get('src') if isinstance(request.data, Mapping) else None
    if bool(image) == bool(src):
        return Response({'message': '请选择一张图片进行识图。'}, status=400)

    try:
        if image:
            if image.size > 32 * 1024 * 1024:
                return Response({'message': '图片文件超过 32 MB，请缩小后重试。'}, status=413)
            results = saucenao.search(image, key)
        else:
            if (not isinstance(src, str) or len(src) > 200 or src in ('.', '..')
                    or '/' in src or '\\' in src or '\x00' in src):
                return Response({'message': '图片地址无效。'}, status=400)
            if not (Pictures.objects.filter(href=src, is_collection=False).exists()
                    or CollectionItems.objects.filter(image_href=src).exists()):
                return Response({'message': '未找到图片。'}, status=404)
            root = Path(settings.IMAGE_STORAGE_PATH).resolve()
            path = (root / src).resolve()
            if path.parent != root:
                return Response({'message': '未找到图片文件。'}, status=404)
            try:
                with path.open('rb') as stored_image:
                    results = saucenao.search(stored_image, key)
            except OSError:
                return Response({'message': '无法读取已保存的图片文件。'}, status=404)
    except saucenao.SauceNaoError as exc:
        return Response({'message': str(exc)}, status=exc.status)

    if any(result['properties'] for result in results):
        aliases = load_aliases()
        for result in results:
            result['properties'] = normalize_properties(result['properties'], aliases)
    return Response({'results': results})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def apply(request):
    src = request.data.get('src') if isinstance(request.data, Mapping) else None
    if not isinstance(src, str) or not src or len(src) > 100:
        return Response({'message': '图片地址无效。'}, status=400)
    try:
        properties = saucenao.source_properties(request.data.get('properties'))
    except ValueError as exc:
        return Response({'message': str(exc)}, status=400)
    if not properties:
        return Response({'message': '请选择含作者或角色的结果。'}, status=400)

    with transaction.atomic(using=BUSINESS_DB):
        picture = Pictures.objects.select_for_update().filter(href=src).first()
        if picture is None:
            collections = list(
                CollectionItems.objects.filter(image_href=src).order_by('collection_id')
                .values_list('collection_id', flat=True).distinct()[:2]
            )
            if len(collections) > 1:
                return Response({'message': '这张图片位于多个合集，请打开对应合集保存识图属性。'}, status=409)
            if collections:
                picture = Pictures.objects.select_for_update().filter(href=collections[0]).first()
        if picture is None:
            return Response({'message': '未找到可保存属性的图片记录。'}, status=404)
        saved = saucenao.add_source_properties(picture, properties)
    return Response({'properties': saved})

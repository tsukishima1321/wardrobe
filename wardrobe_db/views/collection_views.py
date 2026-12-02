from typing import Dict, Any, Optional, List, Tuple
from django.db import transaction
from django.db.models import Count, Q
from django.http import HttpRequest, HttpResponse
from wardrobe_db.models import Pictures, CollectionItems, Keywords, Properties, PicturesOcr
from wardrobe_db.location import upload_location
from wardrobe_db.property_aliases import BUSINESS_DB, normalize_properties, normalize_submitted_properties
from wardrobe_db.saucenao import source_properties, add_source_properties
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
import json
import uuid
import os
import threading
import requests
from django.conf import settings
from PIL import Image, ImageDraw
from .common import LOCALHOST, _extract_body
from wardrobe_db.nlp.model import nlp_engine
from wardrobe_db.blog_service import is_image_referenced

_CANVAS = 600          # Final composite is _CANVAS x _CANVAS pixels
_GAP = 4               # Gap between cells (pixels)
_RADIUS = 12           # Corner radius for the overall composite
_BG = (245, 245, 245)  # Light-grey background visible through gaps
_MAX_IMAGES = 7        # Use up to this many images

def _center_crop_fill(img: Image.Image, target_w: int, target_h: int) -> Image.Image:
    src_ratio = img.width / img.height
    dst_ratio = target_w / target_h
    if src_ratio > dst_ratio:
        # Wider than needed – match height, crop width
        new_h = target_h
        new_w = int(target_h * src_ratio)
    else:
        new_w = target_w
        new_h = int(target_w / src_ratio) if src_ratio else target_h
    img = img.resize((max(new_w, 1), max(new_h, 1)), Image.LANCZOS)
    left = (img.width - target_w) // 2
    top = (img.height - target_h) // 2
    return img.crop((left, top, left + target_w, top + target_h))


def _round_corners(img: Image.Image, radius: int) -> Image.Image:
    if img.mode != 'RGBA':
        img = img.convert('RGBA')
    mask = Image.new('L', img.size, 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle([(0, 0), img.size], radius=radius, fill=255)
    img.putalpha(mask)
    return img


def _classify_orientation(images: List[Image.Image]) -> str:
    portraits = sum(1 for im in images if im.height > im.width)
    landscapes = sum(1 for im in images if im.width > im.height)
    total = len(images)
    if portraits >= total * 0.7:
        return 'portrait'
    if landscapes >= total * 0.7:
        return 'landscape'
    return 'mixed'


def _layout_cells(count: int, orientation: str) -> List[Tuple[int, int, int, int]]:
    S = _CANVAS
    G = _GAP
    half = (S - G) // 2
    third = (S - 2 * G) // 3

    if count == 1:
        return [(0, 0, S, S)]

    if count == 2:
        if orientation == 'portrait':
            # Two tall columns side by side
            return [(0, 0, half, S), (half + G, 0, half, S)]
        else:
            # Two wide rows stacked
            return [(0, 0, S, half), (0, half + G, S, half)]

    if count == 3:
        if orientation == 'portrait':
            # One big left column + two stacked on the right
            big_w = int(S * 0.6)
            small_w = S - big_w - G
            return [
                (0, 0, big_w, S),
                (big_w + G, 0, small_w, half),
                (big_w + G, half + G, small_w, half),
            ]
        elif orientation == 'landscape':
            # One big top row + two side-by-side bottom
            big_h = int(S * 0.6)
            small_h = S - big_h - G
            return [
                (0, 0, S, big_h),
                (0, big_h + G, half, small_h),
                (half + G, big_h + G, half, small_h),
            ]
        else:
            # T-layout: big left, two stacked right
            big_w = int(S * 0.55)
            small_w = S - big_w - G
            return [
                (0, 0, big_w, S),
                (big_w + G, 0, small_w, half),
                (big_w + G, half + G, small_w, half),
            ]

    if count == 4:
        # 2x2 grid – works well for any orientation
        return [
            (0, 0, half, half),
            (half + G, 0, half, half),
            (0, half + G, half, half),
            (half + G, half + G, half, half),
        ]

    if count == 5:
        if orientation == 'portrait':
            # Top row: 2 portrait slots, bottom row: 3 narrower
            top_h = int(S * 0.55)
            bot_h = S - top_h - G
            return [
                (0, 0, half, top_h),
                (half + G, 0, half, top_h),
                (0, top_h + G, third, bot_h),
                (third + G, top_h + G, third, bot_h),
                (2 * (third + G), top_h + G, third, bot_h),
            ]
        elif orientation == 'landscape':
            # Left column: 2 landscape rows, right: 3 rows
            left_w = int(S * 0.55)
            right_w = S - left_w - G
            return [
                (0, 0, left_w, half),
                (0, half + G, left_w, half),
                (left_w + G, 0, right_w, third),
                (left_w + G, third + G, right_w, third),
                (left_w + G, 2 * (third + G), right_w, third),
            ]
        else:
            # L-shape: big top-left, 2 stacked right, 2 side-by-side bottom
            big = int(S * 0.6)
            right_w = S - big - G
            right_h = (big - G) // 2
            bot_h = S - big - G
            bot_w = (S - G) // 2
            return [
                (0, 0, big, big),
                (big + G, 0, right_w, right_h),
                (big + G, right_h + G, right_w, right_h),
                (0, big + G, bot_w, bot_h),
                (bot_w + G, big + G, bot_w, bot_h),
            ]

    if count == 6:
        # 3x2 or 2x3 depending on orientation
        if orientation == 'landscape':
            row_h = (S - G) // 2
            col_w = third
            cells = []
            for r in range(2):
                for c in range(3):
                    cells.append((c * (third + G), r * (row_h + G), third, row_h))
            return cells
        else:
            col_w = (S - G) // 2
            row_h = third
            cells = []
            for r in range(3):
                for c in range(2):
                    cells.append((c * (col_w + G), r * (third + G), col_w, third))
            return cells

    # count >= 7: hero image on top + 3 on each side below (grid of 6)
    hero_h = int(S * 0.45)
    bot_h = S - hero_h - G
    bot_third = (S - 2 * G) // 3
    cells = [(0, 0, S, hero_h)]
    # Bottom two rows of 3
    remaining = min(count - 1, 6)
    cols = 3
    rows = (remaining + cols - 1) // cols  # 1 or 2 rows
    row_h = (bot_h - (rows - 1) * G) // rows if rows else bot_h
    idx = 0
    for r in range(rows):
        items_in_row = min(cols, remaining - idx)
        cw = (S - (items_in_row - 1) * G) // items_in_row
        for c in range(items_in_row):
            cells.append((c * (cw + G), hero_h + G + r * (row_h + G), cw, row_h))
            idx += 1
    return cells


def _generate_collection_thumbnail(collection_href: str) -> None:
    liked_items = CollectionItems.objects.filter(
        collection_id=collection_href, liked=True
    ).order_by('sort_order')[:_MAX_IMAGES]
    items = (
        liked_items if liked_items.exists()
        else CollectionItems.objects.filter(
            collection_id=collection_href
        ).order_by('sort_order')[:_MAX_IMAGES]
    )

    composite_path = os.path.join(settings.IMAGE_STORAGE_PATH, collection_href)

    if not items:
        for p in [composite_path]:
            if os.path.exists(p):
                os.remove(p)
        for thumb_dir in [settings.THUMBNAILS_STORAGE_PATH,
                          settings.THUMBNAILS_MEDIUM_STORAGE_PATH,
                          settings.THUMBNAILS_SMALL_STORAGE_PATH,
                          settings.THUMBNAILS_LARGE_STORAGE_PATH]:
            tp = os.path.join(thumb_dir, collection_href + '.avif')
            if os.path.exists(tp):
                os.remove(tp)
        return

    images = []
    for item in items:
        p = os.path.join(settings.IMAGE_STORAGE_PATH, item.image_href)
        if os.path.exists(p):
            try:
                img = Image.open(p)
                if img.mode not in ('RGB', 'RGBA'):
                    img = img.convert('RGB')
                images.append(img)
            except Exception:
                pass

    if not images:
        return

    orientation = _classify_orientation(images)
    cells = _layout_cells(len(images), orientation)

    composite = Image.new('RGB', (_CANVAS, _CANVAS), _BG)

    for img, (cx, cy, cw, ch) in zip(images, cells):
        cropped = _center_crop_fill(img, cw, ch)
        composite.paste(cropped, (cx, cy))

    # Round the overall corners
    composite = _round_corners(composite, _RADIUS)

    # Flatten to RGB on white for JPEG saving
    flat = Image.new('RGB', composite.size, (255, 255, 255))
    flat.paste(composite, mask=composite.split()[3])
    flat.save(composite_path, 'JPEG', quality=88)

    # Remove cached thumbnails so they get regenerated on next request
    for thumb_dir in [settings.THUMBNAILS_STORAGE_PATH,
                      settings.THUMBNAILS_MEDIUM_STORAGE_PATH,
                      settings.THUMBNAILS_SMALL_STORAGE_PATH,
                      settings.THUMBNAILS_LARGE_STORAGE_PATH]:
        tp = os.path.join(thumb_dir, collection_href + '.avif')
        if os.path.exists(tp):
            os.remove(tp)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def createCollection(request: HttpRequest) -> HttpResponse:
    body: Dict[str, Any] = _extract_body(request)
    title = (body.get('title') or '').strip()
    date = body.get('date') or None
    keywords = body.get('keywords', [])
    try:
        properties = normalize_submitted_properties(body.get('properties', []))
    except ValueError as exc:
        return HttpResponse(json.dumps({'message': str(exc)}), status=400, content_type='application/json')

    href = 'col_' + uuid.uuid4().hex[:8] + '.jpg'
    while Pictures.objects.filter(href=href).exists():
        href = 'col_' + uuid.uuid4().hex[:8] + '.jpg'

    picture = Pictures(href=href, description=title, date=date, is_collection=True)
    picture.save()

    for kw in keywords:
        Keywords.objects.create(href=picture, keyword=kw)

    prop_update_dict = {}
    for prop in properties:
        Properties.objects.create(href=picture, property_name=prop['name'], value=prop['value'])
        if prop['name'] not in prop_update_dict:
            prop_update_dict[prop['name']] = []
        prop_update_dict[prop['name']].append(prop['value'])

    # Update NLP model
    if title:
        nlp_engine.update(title, keywords=keywords, properties=prop_update_dict, mode='add', update_word_counts=True)

    return HttpResponse(json.dumps({'status': 'Success', 'href': href}), content_type='application/json')


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def addCollectionItem(request: HttpRequest) -> HttpResponse:
    try:
        location = upload_location(request)
        recognized = source_properties(json.loads(request.POST.get('sourceProperties', '[]')))
    except ValueError as exc:
        return HttpResponse(json.dumps({'message': str(exc)}), status=400, content_type='application/json')
    collection_href = request.POST.get('src', '').strip()
    if not collection_href:
        return HttpResponse('Missing collection src', status=400)

    collection = Pictures.objects.filter(href=collection_href, is_collection=True).first()
    if not collection:
        return HttpResponse('Collection not found', status=404)

    # Upload image via image bed
    url = LOCALHOST + '/api/upload/'
    headers = {'Authorization': request.headers['Authorization']}
    res = requests.post(url, files=request.FILES, headers=headers)

    if res.status_code == 200:
        data = json.loads(res.text)
        image_href = data['md5']
    elif res.status_code == 400:
        # Image may already exist, extract md5 if available
        try:
            data = json.loads(res.text)
            if 'md5' in data:
                image_href = data['md5']
            else:
                return HttpResponse(res.text, status=400)
        except json.JSONDecodeError:
            return HttpResponse(res.text, status=400)
    else:
        return HttpResponse(res.text, status=res.status_code)

    with transaction.atomic(using=BUSINESS_DB):
        collection = Pictures.objects.select_for_update().filter(href=collection_href, is_collection=True).first()
        if collection is None:
            return HttpResponse('Collection not found', status=404)
        if CollectionItems.objects.filter(collection=collection, image_href=image_href).exists():
            return HttpResponse(json.dumps({'status': 'Already exists', 'image_href': image_href}), status=400, content_type='application/json')

        max_order = CollectionItems.objects.filter(collection=collection).order_by('-sort_order').values_list('sort_order', flat=True).first()
        sort_order = (max_order or 0) + 1

        existing = Pictures.objects.filter(href=image_href).first()
        if existing is not None and 'location' not in request.POST:
            location = existing.location
        CollectionItems.objects.create(collection=collection, image_href=image_href, sort_order=sort_order, location=location)
        saved_properties = add_source_properties(collection, recognized) if recognized else []

    threading.Thread(target=_generate_collection_thumbnail, args=(collection_href,), daemon=True).start()

    return HttpResponse(json.dumps({
        'status': 'Success', 'image_href': image_href, 'sort_order': sort_order, 'properties': saved_properties,
    }), content_type='application/json')


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def likeCollectionItem(request: HttpRequest) -> HttpResponse:
    body: Dict[str, Any] = _extract_body(request)
    collection_href = (body.get('src') or '').strip()
    image_href = (body.get('image_href') or '').strip()
    liked = body.get('liked', True)

    if not collection_href or not image_href:
        return HttpResponse('Missing src or image_href', status=400)

    collection = Pictures.objects.filter(href=collection_href, is_collection=True).first()
    if not collection:
        return HttpResponse('Collection not found', status=404)

    item = CollectionItems.objects.filter(collection=collection, image_href=image_href).first()
    if not item:
        return HttpResponse('Item not found in collection', status=404)

    item.liked = bool(liked)
    item.save()

    threading.Thread(target=_generate_collection_thumbnail, args=(collection_href,), daemon=True).start()

    return HttpResponse(json.dumps({'status': 'Success', 'liked': item.liked}), content_type='application/json')


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def removeCollectionItem(request: HttpRequest) -> HttpResponse:
    body: Dict[str, Any] = _extract_body(request)
    collection_href = (body.get('src') or '').strip()
    image_href = (body.get('image_href') or '').strip()

    if not collection_href or not image_href:
        return HttpResponse('Missing src or image_href', status=400)

    collection = Pictures.objects.filter(href=collection_href, is_collection=True).first()
    if not collection:
        return HttpResponse('Collection not found', status=404)

    deleted_count, _ = CollectionItems.objects.filter(collection=collection, image_href=image_href).delete()
    if not deleted_count:
        return HttpResponse('Item not found in collection', status=404)

    # Delete the image file only if not referenced elsewhere
    other_refs = CollectionItems.objects.filter(image_href=image_href).exists()
    is_standalone = Pictures.objects.filter(href=image_href).exists()
    is_blog_ref = is_image_referenced(image_href)
    if not other_refs and not is_standalone and not is_blog_ref:
        image_path = os.path.join(settings.IMAGE_STORAGE_PATH, image_href)
        if os.path.exists(image_path):
            os.remove(image_path)
        for thumb_dir in [settings.THUMBNAILS_STORAGE_PATH,
                          settings.THUMBNAILS_MEDIUM_STORAGE_PATH,
                          settings.THUMBNAILS_SMALL_STORAGE_PATH,
                          settings.THUMBNAILS_LARGE_STORAGE_PATH]:
            tp = os.path.join(thumb_dir, image_href + '.avif')
            if os.path.exists(tp):
                os.remove(tp)

    threading.Thread(target=_generate_collection_thumbnail, args=(collection_href,), daemon=True).start()

    return HttpResponse(json.dumps({'status': 'Success'}), content_type='application/json')


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def deleteCollection(request: HttpRequest) -> HttpResponse:
    body: Dict[str, Any] = _extract_body(request)
    collection_href = (body.get('src') or '').strip()

    if not collection_href:
        return HttpResponse('Missing src', status=400)

    collection = Pictures.objects.filter(href=collection_href, is_collection=True).first()
    if not collection:
        return HttpResponse('Collection not found', status=404)

    items = list(CollectionItems.objects.filter(collection=collection))
    if is_image_referenced(collection_href) or any(is_image_referenced(item.image_href) for item in items):
        return HttpResponse(
            json.dumps({'error': {'message': '该合集或其中图片仍被文章引用，请先移除引用'}}),
            status=409,
            content_type='application/json',
        )

    # Delete all item image files that are not referenced elsewhere
    for item in items:
        other_refs = CollectionItems.objects.filter(image_href=item.image_href).exclude(collection=collection).exists()
        is_standalone = Pictures.objects.filter(href=item.image_href).exists()
        if not other_refs and not is_standalone and not is_image_referenced(item.image_href):
            image_path = os.path.join(settings.IMAGE_STORAGE_PATH, item.image_href)
            if os.path.exists(image_path):
                os.remove(image_path)
            for thumb_dir in [settings.THUMBNAILS_STORAGE_PATH,
                              settings.THUMBNAILS_MEDIUM_STORAGE_PATH,
                              settings.THUMBNAILS_SMALL_STORAGE_PATH,
                              settings.THUMBNAILS_LARGE_STORAGE_PATH]:
                tp = os.path.join(thumb_dir, item.image_href + '.avif')
                if os.path.exists(tp):
                    os.remove(tp)

    # Delete the collection record (CASCADE handles CollectionItems, Keywords, Properties, etc.)
    collection.delete()

    # Delete the composite image and its thumbnails
    composite_path = os.path.join(settings.IMAGE_STORAGE_PATH, collection_href)
    if os.path.exists(composite_path):
        os.remove(composite_path)
    for thumb_dir in [settings.THUMBNAILS_STORAGE_PATH,
                      settings.THUMBNAILS_MEDIUM_STORAGE_PATH,
                      settings.THUMBNAILS_SMALL_STORAGE_PATH,
                      settings.THUMBNAILS_LARGE_STORAGE_PATH]:
        tp = os.path.join(thumb_dir, collection_href + '.avif')
        if os.path.exists(tp):
            os.remove(tp)

    return HttpResponse(json.dumps({'status': 'Success'}), content_type='application/json')


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def searchCollections(request: HttpRequest) -> HttpResponse:
    body: Dict[str, Any] = _extract_body(request)
    search_key = str(body.get('searchKey', '') or '').strip()
    try:
        page = max(1, int(body.get('page', 1)))
        page_size = min(100, max(1, int(body.get('pageSize', 24))))
    except (TypeError, ValueError):
        page, page_size = 1, 24

    collections = Pictures.objects.filter(is_collection=True)
    if search_key:
        collections = collections.filter(
            Q(description__icontains=search_key) | Q(href__icontains=search_key)
        )
    collections = collections.annotate(item_count=Count('collection_items')).order_by('-date', 'href')

    total = collections.count()
    total_page = (total + page_size - 1) // page_size if total else 0
    if total_page and page > total_page:
        page = total_page
    start = (page - 1) * page_size
    rows = collections[start:start + page_size]

    items = [{
        'src': collection.href,
        'title': collection.description or collection.href,
        'date': collection.date.strftime('%Y-%m-%d') if collection.date else '',
        'itemCount': collection.item_count,
    } for collection in rows]

    return HttpResponse(json.dumps({
        'items': items,
        'total': total,
        'totalPage': total_page,
        'page': page,
        'pageSize': page_size,
    }), content_type='application/json')


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def listCollectionItems(request: HttpRequest) -> HttpResponse:
    body: Dict[str, Any] = _extract_body(request)
    collection_href = (body.get('src') or '').strip()

    if not collection_href:
        return HttpResponse('Missing src', status=400)

    collection = Pictures.objects.filter(href=collection_href, is_collection=True).first()
    if not collection:
        return HttpResponse('Collection not found', status=404)

    items = list(CollectionItems.objects.filter(collection=collection))
    picture_map = {
        picture['href']: picture
        for picture in Pictures.objects.filter(
            href__in=[item.image_href for item in items]
        ).values('href', 'description', 'date')
    }

    data = []
    collection_title = collection.description or collection.href
    for item in items:
        picture = picture_map.get(item.image_href)
        item_date = (picture or {}).get('date') or collection.date
        data.append({
            'image_href': item.image_href,
            'sort_order': item.sort_order,
            'liked': item.liked,
            'title': (picture or {}).get('description') or f'{collection_title} · {item.sort_order}',
            'date': item_date.strftime('%Y-%m-%d') if item_date else '',
            'collection_href': collection.href,
            'collection_title': collection_title,
        })

    return HttpResponse(json.dumps(data), content_type='application/json')


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def reorderCollectionItems(request: HttpRequest) -> HttpResponse:
    body: Dict[str, Any] = _extract_body(request)
    collection_href = (body.get('src') or '').strip()
    orders: List[Dict[str, Any]] = body.get('orders', [])

    if not collection_href:
        return HttpResponse('Missing src', status=400)
    if not orders:
        return HttpResponse('Missing orders', status=400)

    collection = Pictures.objects.filter(href=collection_href, is_collection=True).first()
    if not collection:
        return HttpResponse('Collection not found', status=404)

    for entry in orders:
        image_href = (entry.get('image_href') or '').strip()
        sort_order = entry.get('sort_order')
        if not image_href or sort_order is None:
            continue
        CollectionItems.objects.filter(collection=collection, image_href=image_href).update(sort_order=sort_order)

    return HttpResponse(json.dumps({'status': 'Success'}), content_type='application/json')


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def mergeIntoCollection(request: HttpRequest) -> HttpResponse:
    body: Dict[str, Any] = _extract_body(request)
    src_hrefs = body.get('src', [])

    if not src_hrefs or len(src_hrefs) < 2:
        return HttpResponse('At least two image hrefs are required', status=400)

    pictures = []
    for href in src_hrefs:
        pic = Pictures.objects.filter(href=href).first()
        if not pic:
            return HttpResponse(f'Image not found: {href}', status=404)
        if pic.is_collection:
            return HttpResponse(f'Image is already a collection: {href}', status=400)
        pictures.append(pic)

    first = pictures[0]
    title = first.description or ''
    date = first.date

    href = 'col_' + uuid.uuid4().hex[:8] + '.jpg'
    while Pictures.objects.filter(href=href).exists():
        href = 'col_' + uuid.uuid4().hex[:8] + '.jpg'

    ocr_texts = []
    for pic in pictures:
        ocr = PicturesOcr.objects.filter(href=pic.href).first()
        if ocr and ocr.ocr_result:
            ocr_texts.append(ocr.ocr_result)
    merged_ocr = '\n'.join(ocr_texts)

    all_keywords = set()
    for pic in pictures:
        kws = Keywords.objects.filter(href=pic.href).values_list('keyword', flat=True)
        all_keywords.update(kws)

    all_properties = normalize_properties(
        {'name': name, 'value': value}
        for name, value in Properties.objects.filter(href__in=src_hrefs).values_list('property_name', 'value')
    )
    prop_update_dict: Dict[str, Any] = {}
    for prop in all_properties:
        prop_update_dict.setdefault(prop['name'], []).append(prop['value'])

    collection = Pictures(href=href, description=title, date=date, is_collection=True)
    collection.save()

    for i, pic in enumerate(pictures):
        CollectionItems.objects.create(collection=collection, image_href=pic.href, sort_order=i + 1, location=pic.location)

    if merged_ocr:
        PicturesOcr.objects.create(href=collection, ocr_result=merged_ocr)

    for kw in all_keywords:
        Keywords.objects.create(href=collection, keyword=kw)

    for prop in all_properties:
        Properties.objects.create(href=collection, property_name=prop['name'], value=prop['value'])

    for pic in pictures:
        old_title = pic.description or ''
        old_kws = list(Keywords.objects.filter(href=pic.href).values_list('keyword', flat=True))
        old_props: Dict[str, Any] = {}
        for prop in Properties.objects.filter(href=pic.href):
            if prop.property_name not in old_props:
                old_props[prop.property_name] = []
            old_props[prop.property_name].append(prop.value)
        if old_title:
            nlp_engine.update(old_title, keywords=old_kws, properties=old_props, mode='remove', update_word_counts=True)
        PicturesOcr.objects.filter(href=pic.href).delete()
        Keywords.objects.filter(href=pic.href).delete()
        Properties.objects.filter(href=pic.href).delete()
        pic.delete()

    if title:
        nlp_engine.update(title, keywords=list(all_keywords), properties=prop_update_dict, mode='add', update_word_counts=True)

    threading.Thread(target=_generate_collection_thumbnail, args=(href,), daemon=True).start()

    return HttpResponse(json.dumps({'status': 'Success', 'href': href}), content_type='application/json')

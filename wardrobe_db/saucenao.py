"""SauceNAO requests and conversion to Wardrobe image properties."""
import math
import re
from io import BytesIO
from urllib.parse import urlsplit

import requests
from django.db import transaction
from PIL import Image, ImageOps, UnidentifiedImageError

from .models import Properties
from .nlp.model import nlp_engine
from .property_aliases import BUSINESS_DB, MAX_PROPERTY_VALUE, normalize_property_pairs
SOURCE_PROPERTY_NAMES = ('作者', '角色')


class SauceNaoError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def _safe_url(value):
    if not isinstance(value, str):
        return ''
    try:
        url = urlsplit(value)
        if url.scheme in ('http', 'https') and url.hostname and not url.username and not url.password:
            return value
    except ValueError:
        pass
    return ''


def _first_text(*values):
    return next((value.strip() for value in values if isinstance(value, str) and value.strip()), '')


def _names(value):
    parts = value if isinstance(value, list) else [value]
    return list(dict.fromkeys(
        name for part in parts if isinstance(part, str)
        for fragment in re.split(r'[,，、;；]', part)
        if (name := fragment.strip()) and '\x00' not in name and len(name) <= MAX_PROPERTY_VALUE
    ))


def _result(raw):
    if not isinstance(raw, dict):
        return None
    header, data = raw.get('header'), raw.get('data')
    if not isinstance(header, dict) or not isinstance(data, dict):
        return None
    try:
        similarity = float(header.get('similarity'))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(similarity) or not 0 <= similarity <= 100:
        return None

    creators = next((names for key in ('creator', 'author_name', 'artist', 'member_name',
                                         'artist_name', 'author', 'twitter_user_handle')
                     if (names := _names(data.get(key)))), [])
    characters = _names(data.get('characters')) or _names(data.get('character'))
    urls = data.get('ext_urls')
    return {
        'similarity': similarity,
        'index': _first_text(header.get('index_name')).split(': ', 1)[-1].split(' - ', 1)[0],
        'thumbnail': _safe_url(header.get('thumbnail')),
        'title': _first_text(data.get('title'), data.get('eng_name'), data.get('jp_name'),
                             data.get('material'), data.get('source')),
        'urls': list(dict.fromkeys(url for value in urls if (url := _safe_url(value)))) if isinstance(urls, list) else [],
        'properties': [
            {'name': name, 'value': value}
            for name, values in zip(SOURCE_PROPERTY_NAMES, (creators, characters))
            for value in values
        ],
    }


def search(image, api_key):
    try:
        with Image.open(image) as source:
            if source.width * source.height > 60_000_000:
                raise SauceNaoError('图片尺寸过大，请缩小后重试。', 400)
            source.thumbnail((1200, 1200))
            preview = ImageOps.exif_transpose(source).convert('RGBA')
            flattened = Image.new('RGB', preview.size, 'white')
            flattened.paste(preview, mask=preview.getchannel('A'))
            buffer = BytesIO()
            flattened.save(buffer, 'JPEG', quality=88)
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise SauceNaoError('无法读取图片，请选择有效的图片文件。', 400) from exc

    try:
        response = requests.post(
            'https://saucenao.com/search.php',
            data={'api_key': api_key, 'output_type': 2, 'numres': 8, 'db': 999},
            files={'file': ('image.jpg', buffer.getvalue(), 'image/jpeg')},
            timeout=(5, 25),
            allow_redirects=False,
        )
    except requests.Timeout as exc:
        raise SauceNaoError('SauceNAO 响应超时，请重试。', 504) from exc
    except requests.RequestException as exc:
        raise SauceNaoError('无法连接 SauceNAO，请稍后重试。') from exc

    try:
        payload = response.json()
    except ValueError:
        payload = None
    header = payload.get('header') if isinstance(payload, dict) else None
    message = str(header.get('message', '')).lower() if isinstance(header, dict) else ''
    if response.status_code == 429 or 'limit exceeded' in message:
        raise SauceNaoError('SauceNAO 查询次数已达上限，请稍后重试。', 429)
    if response.status_code in (401, 403) or 'api key' in message or 'api_key' in message:
        raise SauceNaoError('SauceNAO 拒绝了请求，请检查管理配置中的 API Key。', 400)
    if response.status_code != 200 or not isinstance(header, dict) or header.get('status') not in (0, '0'):
        raise SauceNaoError('SauceNAO 查询失败，请稍后重试。')
    results = payload.get('results', [])
    if not isinstance(results, list):
        raise SauceNaoError('SauceNAO 返回了无法读取的结果。')
    return sorted(
        (result for raw in results if (result := _result(raw)) is not None),
        key=lambda result: result['similarity'], reverse=True,
    )


def source_properties(payload):
    if not isinstance(payload, list):
        raise ValueError('识图属性格式无效。')
    properties = []
    for item in payload:
        if not isinstance(item, dict):
            raise ValueError('识图属性格式无效。')
        name, value = item.get('name'), item.get('value')
        if (name not in SOURCE_PROPERTY_NAMES or not isinstance(value, str)
                or not value.strip() or '\x00' in value or len(value.strip()) > MAX_PROPERTY_VALUE):
            raise ValueError('识图属性只接受有效的作者或角色。')
        pair = (name, value.strip())
        if pair not in properties:
            properties.append(pair)
    return properties


def add_source_properties(picture, properties):
    """Add properties to a picture locked by the caller's transaction."""
    properties = normalize_property_pairs(properties)
    existing = set(Properties.objects.filter(href=picture).values_list('property_name', 'value'))
    added = [(name, value) for name, value in properties if (name, value) not in existing]
    Properties.objects.bulk_create([
        Properties(href=picture, property_name=name, value=value) for name, value in added
    ])
    if added and picture.description:
        by_name = {}
        for name, value in added:
            by_name.setdefault(name, []).append(value)
        transaction.on_commit(
            lambda: nlp_engine.update(picture.description, properties=by_name, mode='add'),
            using=BUSINESS_DB,
        )
    return [{'name': name, 'value': value} for name, value in properties]

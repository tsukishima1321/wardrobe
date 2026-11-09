"""WGS84 photo locations. EXIF failures must never prevent an upload."""
import json
import math

from PIL import Image


def validate_location(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise ValueError('位置信息格式无效') from exc
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError('位置信息必须包含纬度和经度')
    coordinates = []
    for key, limit in [('latitude', 90), ('longitude', 180)]:
        number = value.get(key)
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            raise ValueError('纬度和经度必须为数字')
        if not math.isfinite(number) or not -limit <= number <= limit:
            raise ValueError('纬度须在 -90～90，经度须在 -180～180 之间')
        coordinates.append(round(number, 7))
    name = value.get('name', '')
    if not isinstance(name, str) or len(name) > 200:
        raise ValueError('地点名称最多 200 字')
    return dict(latitude=coordinates[0], longitude=coordinates[1],
                name=name.strip(), source='exif' if value.get('source') == 'exif' else 'manual')


def extract_exif_location(file):
    if file is None:
        return None
    position = file.tell() if hasattr(file, 'tell') else None
    try:
        # Do not close caller-owned upload streams or decode image pixels.
        image = Image.open(file)
        gps = image.getexif().get_ifd(0x8825)

        def coordinate(tag, reference, positive, negative):
            parts = [float(part) for part in gps[tag]]
            if len(parts) != 3 or not all(math.isfinite(part) for part in parts):
                raise ValueError('Invalid GPS components')
            if parts[0] < 0 or not 0 <= parts[1] < 60 or not 0 <= parts[2] < 60:
                raise ValueError('Invalid GPS components')
            direction = gps[reference]
            if isinstance(direction, bytes):
                direction = direction.decode('ascii')
            if direction not in (positive, negative):
                raise ValueError('Invalid GPS reference')
            number = parts[0] + parts[1] / 60 + parts[2] / 3600
            return -number if direction == negative else number

        return validate_location({
            'latitude': coordinate(2, 1, 'N', 'S'),
            'longitude': coordinate(4, 3, 'E', 'W'),
            'source': 'exif',
        })
    except Exception:
        return None
    finally:
        if position is not None:
            file.seek(position)


def upload_location(request):
    # Explicit null means the user removed EXIF location; omission means auto-detect.
    if 'location' in request.POST:
        return validate_location(request.POST['location'])
    return extract_exif_location(request.FILES.get('image'))

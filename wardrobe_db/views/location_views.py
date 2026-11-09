from django.http import JsonResponse
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from wardrobe_db.location import extract_exif_location
from wardrobe_db.models import Pictures, CollectionItems


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def previewLocation(request):
    image = request.FILES.get('image')
    if image is None:
        return JsonResponse({'message': '请选择图片'}, status=400)
    return JsonResponse({'location': extract_exif_location(image)})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def locatedImages(request):
    """Return lightweight metadata; image bytes load on demand in the client."""
    photos = list(Pictures.objects.filter(location__isnull=False)
                  .order_by('-date', 'href')
                  .values('href', 'description', 'date', 'location', 'is_collection'))
    results = [{
        'src': p['href'], 'detailSrc': p['href'], 'title': p['description'] or '',
        'date': p['date'], 'location': p['location'], 'isCollection': p['is_collection'],
    } for p in photos]
    seen = set()
    items = (CollectionItems.objects.filter(location__isnull=False)
             .exclude(image_href__in=Pictures.objects.values('href'))
             .select_related('collection').order_by('id'))
    for item in items:
        if item.image_href in seen:
            continue
        seen.add(item.image_href)
        results.append({
            'src': item.image_href, 'detailSrc': item.collection_id,
            'title': item.collection.description or '', 'date': item.collection.date,
            'location': item.location, 'isCollection': False,
        })
    return JsonResponse({'images': results})

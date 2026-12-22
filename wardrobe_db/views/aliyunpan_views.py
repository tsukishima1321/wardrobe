from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAdminUser

from ..aliyunpan import service
from ..aliyunpan.login import login


@never_cache
@api_view(['GET', 'POST'])
@permission_classes([IsAdminUser])
def cloud_backup(request):
    try:
        if request.method == 'GET':
            if request.GET.get('login'):
                return JsonResponse({'login': login(request.user.pk)})
            return JsonResponse(service.status(request.GET.get('refresh') == '1'))
        action = request.data.get('action')
        if action in ('service-start', 'service-stop', 'service-restart', 'resume'):
            command = 'start' if action == 'resume' else action.removeprefix('service-')
            return JsonResponse({'service': service.control(command)})
        if action in ('start', 'confirm', 'cancel'):
            return JsonResponse({'login': login(request.user.pk, action, request.data.get('id'))})
        return JsonResponse({'message': '未知的云盘操作。'}, status=400)
    except service.CloudError as exc:
        return JsonResponse({'message': str(exc)}, status=409)
    except (OSError, TimeoutError, KeyError, TypeError, AttributeError, ValueError):
        return JsonResponse({'message': '无法读取云盘状态，请检查配置和目录权限。'}, status=503)

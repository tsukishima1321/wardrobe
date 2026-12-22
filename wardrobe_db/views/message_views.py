from django.http import HttpRequest, HttpResponse, StreamingHttpResponse
from wardrobe_db.models import Messages
from django.db import transaction
from django.db.models import Max, Q
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework_simplejwt.authentication import JWTAuthentication
from asgiref.sync import sync_to_async
from typing import AsyncGenerator
import asyncio
import json
from .common import GENERATED_TIP_TYPES, _extract_body, superseded_tip_messages


def _message_data(message: Messages) -> dict:
    return {
        'id': message.id,
        'type': message.message_type,
        'text': message.text,
        'level': message.level,
        'timestamp': message.timestamp.isoformat(),
        'status': message.status,
        'link': message.link,
        'replacesType': message.message_type in GENERATED_TIP_TYPES,
    }


async def streamMessages(request: HttpRequest) -> StreamingHttpResponse:
    if request.method != 'GET':
        return HttpResponse(status=405)
    token = request.GET.get('token')
    try:
        jwt_auth = JWTAuthentication()
        validated_token = await sync_to_async(jwt_auth.get_validated_token)(token)
        user = await sync_to_async(jwt_auth.get_user)(validated_token)
        if not user or not user.is_authenticated:
            return HttpResponse(json.dumps({'status': 'error', 'message': 'Authentication failed'}), content_type="application/json", status=401)
    except Exception:
        return HttpResponse(json.dumps({'status': 'error', 'message': 'Invalid token'}), content_type="application/json", status=401)
    
    cursor = request.GET.get('after')
    try:
        after_id = int(cursor) if cursor is not None else None
        if after_id is not None and after_id < 0:
            raise ValueError
    except ValueError:
        return HttpResponse(status=400)

    async def event_stream() -> AsyncGenerator[str, None]:
        tip_types = Q(message_type__in=GENERATED_TIP_TYPES)
        last_id = after_id
        sent_tips: dict[str, int] = {}

        if last_id is None:
            def get_starting_position():
                max_id = Messages.objects.aggregate(max_id=Max('id'))['max_id'] or 0
                current_tips = (
                    Messages.objects.filter(tip_types, id__lte=max_id)
                    .exclude(superseded_tip_messages()).values_list('message_type', 'id')
                )
                return max_id, dict(current_tips)

            last_id, sent_tips = await sync_to_async(get_starting_position)()

        while True:
            def get_new_messages():
                # A tip's transaction can commit after a message with a higher ID.
                return list(
                    Messages.objects.filter(Q(id__gt=last_id) | tip_types)
                    # Keep the small cloud tip in the snapshot to detect recovery.
                    .exclude(pk__in=[pk for kind, pk in sent_tips.items() if kind != 'CloudBackup'])
                    .exclude(superseded_tip_messages()).order_by('id')
                )

            new_messages = await sync_to_async(get_new_messages)()
            previous_cloud = sent_tips.get('CloudBackup')
            if previous_cloud is not None:
                if not any(m.message_type == 'CloudBackup' for m in new_messages):
                    sent_tips.pop('CloudBackup')
                    yield f"event: cloud-resolved\ndata: {previous_cloud}\n\n"
                new_messages = [m for m in new_messages if m.id != previous_cloud]
            if not new_messages:
                yield ": keep-alive\n\n"
            for message in new_messages:
                if message.message_type in GENERATED_TIP_TYPES:
                    sent_tips[message.message_type] = message.id
                else:
                    last_id = message.id
                yield f"data: {json.dumps(_message_data(message))}\n\n"

            await asyncio.sleep(1)

    response = StreamingHttpResponse(event_stream(), content_type='text/event-stream')
    response['Cache-Control'] = 'no-cache'
    response['X-Accel-Buffering'] = 'no'
    response['Connection'] = 'keep-alive'
    return response

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def listMessages(request: HttpRequest) -> HttpResponse:
    messages = Messages.objects.exclude(superseded_tip_messages()).order_by('-timestamp', '-pk')[:100]
    data = [_message_data(message) for message in messages]
    return HttpResponse(json.dumps(data), content_type='application/json')

@api_view(['POST'])
@permission_classes([IsAuthenticated])
@transaction.atomic(using='business')
def deleteMessage(request: HttpRequest) -> HttpResponse:
    body = _extract_body(request)
    msg_id = body.get('id')
    if not msg_id:
        return HttpResponse('Missing message id', status=400)
    Messages.objects.filter(superseded_tip_messages()).delete()
    deleted_count, _ = Messages.objects.filter(id=msg_id).delete()
    if not deleted_count:
        return HttpResponse('Message does not exist', status=404)
    return HttpResponse(json.dumps({'status': 'Success'}), content_type='application/json')

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def readMessage(request: HttpRequest) -> HttpResponse:
    body = _extract_body(request)
    msg_id = body.get('id')
    if not msg_id:
        return HttpResponse('Missing message id', status=400)
    if not Messages.objects.filter(id=msg_id).update(status='read'):
        return HttpResponse('Message does not exist', status=404)
    return HttpResponse(json.dumps({'status': 'Success'}), content_type='application/json')

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def clearMessage(request: HttpRequest) -> HttpResponse:
    body = _extract_body(request)
    Messages.objects.filter(Q(status='read') | superseded_tip_messages()).delete()
    return HttpResponse(json.dumps({'status': 'Success'}), content_type='application/json')
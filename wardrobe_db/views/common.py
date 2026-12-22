import json
import logging
from typing import Dict, Any, Optional
from django.http import HttpRequest
from django.conf import settings
from django.db.models import OuterRef, Q, Subquery
from wardrobe_db.models import Messages
from django.utils import timezone

logger = logging.getLogger('db')
LOCALHOST = settings.LOCALHOST

GENERATED_TIP_TYPES = ('Diary', 'Backup', 'CloudBackup', 'BlankPictures', 'Report')


def superseded_tip_messages() -> Q:
    latest = Messages.objects.filter(message_type=OuterRef('message_type'))
    latest_id = Subquery(latest.order_by('-timestamp', '-pk').values('pk')[:1])
    return Q(message_type__in=GENERATED_TIP_TYPES) & ~Q(pk=latest_id)


def _extract_body(request: HttpRequest) -> Dict[str, Any]:
    if request.content_type == 'application/json':
        try:
            return json.loads(request.body)
        except json.JSONDecodeError:
            return {}
    return request.POST


def create_message(level: str, message_type: str, text: str, status: str = 'unread', link: str = '') -> Optional[Messages]:
    today = timezone.now().date()
    if Messages.objects.filter(text=text, timestamp__date=today).exists():
        logger.info(f'Message already exists for today: {text}')
        return None
    msg = Messages(level=level, message_type=message_type, text=text, status=status, link=link)
    msg.save()
    logger.info(f'Created message: {text} with level: {level}, type: {message_type}, status: {status}, link: {link}')
    return msg

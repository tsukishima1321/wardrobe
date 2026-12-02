from collections.abc import Mapping

from django.db import connections, transaction
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from wardrobe_db.models import PropertyValueAlias
from wardrobe_db.property_aliases import (
    BUSINESS_DB, MAX_PROPERTY_VALUE, canonical_property_value, load_aliases,
    normalize_submitted_properties, property_value_key,
)


def _serialize(alias):
    return {'id': alias.pk, 'alias': alias.alias, 'canonicalValue': alias.canonical_value}


def _save_alias(data, alias_id=None):
    data = data if isinstance(data, Mapping) else {}
    alias = data.get('alias')
    canonical = data.get('canonicalValue')
    if any(not isinstance(value, str) or not value.strip() or '\x00' in value
           or len(value.strip()) > MAX_PROPERTY_VALUE for value in (alias, canonical)):
        return Response({'message': '请输入别名和标准名称，各不超过 100 个字符。'}, status=400)

    alias, canonical = alias.strip(), canonical.strip()
    key = property_value_key(alias)
    with transaction.atomic(using=BUSINESS_DB):
        connection = connections[BUSINESS_DB]
        if connection.vendor == 'postgresql':
            # Serialize graph edits so concurrent updates cannot introduce a cycle.
            with connection.cursor() as cursor:
                cursor.execute('LOCK TABLE property_value_aliases IN SHARE ROW EXCLUSIVE MODE')

        row = None
        if alias_id is not None:
            row = PropertyValueAlias.objects.filter(pk=alias_id).first()
            if row is None:
                return Response({'message': '该别名已删除。'}, status=404)

        aliases = load_aliases()
        if row is not None:
            aliases.pop(row.alias_key)
        if key in aliases:
            return Response({'message': '该别名已存在，请编辑已有映射。'}, status=409)

        aliases[key] = canonical
        try:
            canonical_property_value(alias, aliases)
        except ValueError as exc:
            return Response({'message': str(exc)}, status=400)

        created = row is None
        if created:
            row = PropertyValueAlias()
        row.alias = alias
        row.alias_key = key
        row.canonical_value = canonical
        row.save()
        return Response(_serialize(row), status=201 if created else 200)


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def aliases(request):
    if request.method == 'POST':
        return _save_alias(request.data)
    return Response([_serialize(alias) for alias in PropertyValueAlias.objects.order_by('alias_key')])


@api_view(['PUT', 'DELETE'])
@permission_classes([IsAuthenticated])
def alias_detail(request, alias_id):
    if request.method == 'PUT':
        return _save_alias(request.data, alias_id)

    PropertyValueAlias.objects.filter(pk=alias_id).delete()
    return Response(status=204)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def normalize(request):
    properties = request.data.get('properties') if isinstance(request.data, Mapping) else None
    try:
        normalized = normalize_submitted_properties(properties)
    except ValueError as exc:
        return Response({'message': str(exc)}, status=400)
    return Response({'properties': normalized})

from .models import Properties, PropertyValueAlias

BUSINESS_DB = 'business'
MAX_PROPERTY_VALUE = Properties._meta.get_field('value').max_length


def property_value_key(value):
    return ' '.join(value.casefold().split())


def load_aliases():
    return dict(PropertyValueAlias.objects.values_list('alias_key', 'canonical_value'))


def canonical_property_value(value, aliases):
    key = property_value_key(value)
    visited = set()
    while key in aliases:
        if key in visited:
            raise ValueError('别名映射不能形成循环。')
        visited.add(key)
        value = aliases[key]
        next_key = property_value_key(value)
        if next_key == key:
            break
        key = next_key
    return value


def normalize_properties(properties, aliases=None):
    properties = list(properties)
    if not properties:
        return []
    if aliases is None:
        aliases = load_aliases()
    by_pair = {}
    for item in properties:
        name = item['name']
        value = canonical_property_value(item['value'], aliases)
        by_pair.setdefault((name, value), {**item, 'value': value})
    return list(by_pair.values())


def normalize_submitted_properties(properties):
    if not isinstance(properties, list) or any(
        not isinstance(item, dict) or not isinstance(item.get('name'), str)
        or not isinstance(item.get('value'), str) for item in properties
    ):
        raise ValueError('属性格式无效。')
    return normalize_properties(properties)


def normalize_property_pairs(pairs):
    properties = normalize_properties({'name': name, 'value': value} for name, value in pairs)
    return [(item['name'], item['value']) for item in properties]

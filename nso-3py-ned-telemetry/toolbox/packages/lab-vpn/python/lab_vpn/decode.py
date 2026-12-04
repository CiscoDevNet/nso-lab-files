"""Decode only the selected VPN/neighbor; partial unrelated updates do nothing."""
import json
from urllib.parse import unquote

from .contract import PEERS

MODULE = 'openconfig-network-instance'
PREFIXES = (MODULE, 'oc-netinst')
STATES = {'IDLE', 'CONNECT', 'ACTIVE', 'OPENSENT', 'OPENCONFIRM', 'ESTABLISHED'}
KEYS = {'network-instance': ('name',), 'protocol': ('identifier', 'name'), 'neighbor': ('neighbor-address',)}


def member(data, name):
    if not isinstance(data, dict):
        return None
    matches = [data[key] for key in (name, *(prefix + ':' + name for prefix in PREFIXES)) if key in data]
    if len(matches) > 1:
        raise ValueError('Ambiguous namespace members')
    return matches[0] if matches else None


def bgp_identity(value):
    return value in ('openconfig-policy-types:BGP', 'oc-pol-types:BGP')


def one_entry(data, node, predicate):
    entries = member(data, node)
    if entries is None:
        return None
    if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
        raise ValueError('List payload must contain objects')
    matched = [entry for entry in entries if predicate(entry)]
    if len(matched) > 1:
        raise ValueError('Duplicate matching list entry')
    return matched[0] if matched else None


def state_value(value):
    if value is not None and (not isinstance(value, str) or value not in STATES):
        raise ValueError('Invalid BGP session-state')
    return value


def snapshot(data, role):
    network = one_entry(member(data, 'network-instances'), 'network-instance', lambda e: member(e, 'name') == 'VPN-LAB')
    protocol = one_entry(member(network, 'protocols'), 'protocol',
                         lambda e: bgp_identity(member(e, 'identifier')) and member(e, 'name') == 'bgp')
    neighbor = one_entry(member(member(protocol, 'bgp'), 'neighbors'), 'neighbor',
                         lambda e: member(e, 'neighbor-address') == PEERS[role])
    return state_value(member(member(neighbor, 'state'), 'session-state'))


def expected_target(role):
    return [('network-instances', ()), ('network-instance', ('VPN-LAB',)), ('protocols', ()),
            ('protocol', ('openconfig-policy-types:BGP', 'bgp')), ('bgp', ()), ('neighbors', ()),
            ('neighbor', (PEERS[role],)), ('state', ()), ('session-state', ())]


def target_path(target):
    if not isinstance(target, str) or not target.startswith('/'):
        raise ValueError('Invalid patch target')
    result = []
    for segment in target[1:].split('/'):
        name, separator, keys = segment.partition('=')
        if ':' in name:
            module, name = name.split(':', 1)
            if module not in PREFIXES:
                return None
        values = tuple(unquote(key) for key in keys.split(',')) if separator else ()
        if name == 'protocol' and len(values) == 2 and bgp_identity(values[0]):
            values = ('openconfig-policy-types:BGP', values[1])
        result.append((name, values))
    return result


def raw_payload(raw, role):
    def unique(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('Duplicate JSON member')
            result[key] = value
        return result
    def reject_constant(value):
        raise ValueError('Invalid JSON numeric constant: ' + value)
    data = json.loads(raw, object_pairs_hook=unique, parse_constant=reject_constant)
    if not isinstance(data, dict):
        raise ValueError('Expected telemetry object')
    patch = data.get('ietf-yang-patch:yang-patch')
    if patch is None:
        return snapshot(data, role)
    if not isinstance(patch, dict) or not isinstance(patch.get('edit'), list):
        raise ValueError('Invalid YANG patch')
    observed, expected = None, expected_target(role)
    for edit in patch['edit']:
        if not isinstance(edit, dict):
            raise ValueError('Invalid edit')
        path = target_path(edit.get('target'))
        if not path or path != expected[:len(path)]:
            continue
        operation = edit.get('operation')
        if operation in ('delete', 'remove'):
            observed = 'IDLE'
        elif operation in ('merge', 'replace', 'create'):
            subtree = member(edit.get('value'), path[-1][0])
            if subtree is None:
                raise ValueError('Patch value must contain its target node')
            for name, keys in reversed(path):
                if keys:
                    if not isinstance(subtree, dict):
                        raise ValueError('Keyed patch target requires an entry object')
                    entry = dict(zip(KEYS[name], keys))
                    for key, value in entry.items():
                        actual = member(subtree, key)
                        if actual is not None and actual != value and not (key == 'identifier' and bgp_identity(actual)):
                            raise ValueError('Patch payload/path key mismatch')
                    entry.update(subtree)
                    subtree = [entry]
                subtree = {name: subtree}
            value = snapshot(subtree, role)
            if value is not None or operation == 'replace':
                observed = value or 'IDLE'
    return observed

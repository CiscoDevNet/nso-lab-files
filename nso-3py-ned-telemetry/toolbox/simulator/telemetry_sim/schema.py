"""Resolve real YANG nodes while enforcing the lab's deliberately small scope."""
from dataclasses import dataclass
from functools import lru_cache
import importlib.util
import json
from pathlib import Path
import pkgutil

if not hasattr(pkgutil, 'find_loader'):  # pyang 2.7.1 on development Python 3.14.
    pkgutil.find_loader = importlib.util.find_spec

from pyang import context, error, repository

TOOLBOX = Path(__file__).resolve().parents[2]


class Fault(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Element:
    tag: str
    keys: tuple = ()


def children(statement):
    for child in getattr(statement, 'i_children', []):
        if child.keyword in ('choice', 'case'):
            yield from children(child)
        else:
            yield child


def matches(candidate, pattern):
    return len(candidate) >= len(pattern) and all(
        actual.tag == wanted.tag and all(dict(actual.keys).get(k) == v or v == '*'
                                       for k, v in wanted.keys)
        for actual, wanted in zip(candidate, pattern))


class Schema:
    def __init__(self, toolbox=TOOLBOX):
        self.contract = json.loads((toolbox / 'simulator/contract.json').read_text())
        self.ctx = context.Context(repository.FileRepository(str(toolbox / 'models/xr-2541'),
                                                             no_path_recurse=True))
        for name in self.contract['root_modules']:
            self.ctx.search_module(None, name)
        self.ctx.validate()
        failures = [(str(pos), tag) for pos, tag, _ in self.ctx.errors
                    if error.is_error(error.err_level(tag))]
        if failures:
            raise ValueError(f'Invalid bundled YANG: {failures}')
        self.modules = {name: module for (name, _), module in self.ctx.modules.items()
                        if module.keyword == 'module'}
        self.aliases = {module.search_one('prefix').arg: name for name, module in self.modules.items()}
        self.aliases.update({name: name for name in self.modules})
        self.roots = {module.arg + ':' + child.arg: child
                      for module in self.modules.values() for child in children(module)}
        self.allowed = set()
        for raw in self.contract['supported_paths']:
            parts, module = [], None
            for tag in raw.strip('/').split('/'):
                if ':' in tag:
                    module, local = tag.split(':', 1)
                else:
                    local = tag
                parts.append(module + ':' + local)
            self.allowed.add(tuple(parts))
        self.empty_config_roots = set(self.contract['config_top_nodes'])

    def tag(self, raw, parent_module=None):
        if ':' in raw:
            prefix, local = raw.split(':', 1)
            module = self.aliases.get(prefix)
            if module is None:
                raise Fault('NOT_FOUND', f'Unknown model/prefix {prefix}')
            return module + ':' + local
        if parent_module:
            return parent_module + ':' + raw
        candidates = [tag for tag in self.roots if tag.split(':', 1)[1] == raw]
        if len(candidates) != 1:
            raise Fault('INVALID_ARGUMENT' if candidates else 'NOT_FOUND', f'Unknown or ambiguous top node {raw}')
        return candidates[0]

    @lru_cache(maxsize=4096)
    def node(self, tags):
        if not tags:
            return None
        if len(tags) == 1:
            node = self.roots.get(tags[0])
        else:
            parent = self.node(tags[:-1])
            node = next((child for child in children(parent)
                         if child.i_module.arg + ':' + child.arg == tags[-1]), None)
        if node is None:
            raise Fault('NOT_FOUND', 'Unknown schema path /' + '/'.join(tags))
        return node

    def supported(self, path, write=False):
        tags = tuple(element.tag for element in path)
        node = self.node(tags)
        if tags and tags not in self.allowed:
            if not write and len(tags) == 1 and tags[0] in self.empty_config_roots:
                return node
            raise Fault('UNIMPLEMENTED', 'Schema path is outside the lab scope: /' + '/'.join(tags))
        if write and node is not None and not node.i_config:
            raise Fault('INVALID_ARGUMENT', 'Operational state cannot be configured')
        if write and tags and tags[0] not in ('openconfig-network-instance:network-instances',
                                              'openconfig-interfaces:interfaces',
                                              'openconfig-routing-policy:routing-policy'):
            raise Fault('UNIMPLEMENTED', 'This configuration model is outside the lab scope')
        return node

    @staticmethod
    def key_names(node):
        key = node.search_one('key') if node is not None else None
        return key.arg.split() if key is not None else []

    def scalar(self, node, value, from_key=False):
        type_statement = node.search_one('type')
        spec = type_statement.i_type_spec
        visited = set()
        while spec.name == 'leafref':
            target = getattr(spec, 'i_target_node', None)
            if target is None:
                pointer = getattr(node, 'i_leafref_ptr', None)
                target = pointer[0] if pointer else None
            if target is None or id(target) in visited:
                break
            visited.add(id(target))
            node = target
            type_statement = node.search_one('type')
            spec = type_statement.i_type_spec
        name = spec.name
        numeric = name.startswith(('uint', 'int'))
        if not from_key:
            if name == 'boolean' and not isinstance(value, bool):
                raise Fault('INVALID_ARGUMENT', f'{node.arg} requires a JSON boolean')
            if numeric and name not in ('int64', 'uint64') and (not isinstance(value, int) or isinstance(value, bool)):
                raise Fault('INVALID_ARGUMENT', f'{node.arg} requires a JSON integer')
            if name in ('string', 'enumeration', 'identityref', 'decimal64', 'int64', 'uint64') and not isinstance(value, str):
                raise Fault('INVALID_ARGUMENT', f'{node.arg} requires an RFC7951 JSON string')
        text = str(value).lower() if isinstance(value, bool) else str(value)
        module = type_statement.i_module
        identity_module = None
        if name == 'identityref':
            if ':' in text:
                prefix, identity = text.split(':', 1)
                identity_module = self.modules.get(self.aliases.get(prefix))
            else:
                identity = text
                found = [m for m in self.modules.values() if identity in m.i_identities]
                identity_module = found[0] if len(found) == 1 else None
            if identity_module is None:
                raise Fault('INVALID_ARGUMENT', f'Unknown identity {text}')
            module, text = identity_module, identity
        errors = []
        parsed = spec.str_to_val(errors, type_statement.pos, text, module)
        if not errors:
            spec.validate(errors, type_statement.pos, parsed, module)
        if errors:
            raise Fault('INVALID_ARGUMENT', f'Invalid {node.arg} value {value!r}: {errors[0][1]}')
        if identity_module:
            return identity_module.arg + ':' + text
        if numeric and name not in ('int64', 'uint64'):
            return int(text)
        if name == 'boolean':
            return text == 'true'
        return text if from_key else value

    def path(self, prefix, path, device=None, write=False):
        if prefix.element or path.element:
            raise Fault('UNIMPLEMENTED', 'Deprecated string-element paths are not supported; use Path.elem')
        if prefix.origin and path.origin and prefix.origin != path.origin:
            raise Fault('INVALID_ARGUMENT', 'Conflicting prefix/path origins')
        origin = path.origin or prefix.origin
        if origin and origin not in self.modules:
            raise Fault('NOT_FOUND', f'Unknown origin {origin}')
        for target in (prefix.target, path.target):
            if target and device and target != device:
                raise Fault('INVALID_ARGUMENT', f'Target {target} does not match endpoint {device}')
        result = []
        raw_elements = list(prefix.elem) + list(path.elem)
        for position, raw in enumerate(raw_elements):
            if not raw.name or '/' in raw.name or '[' in raw.name:
                raise Fault('INVALID_ARGUMENT', 'Each PathElem must contain one schema name')
            module = result[-1].tag.split(':', 1)[0] if result else origin or None
            tag = self.tag(raw.name, module)
            if not result and origin and tag.split(':', 1)[0] != origin:
                raise Fault('INVALID_ARGUMENT', 'Origin disagrees with top-node model')
            tags = tuple(element.tag for element in result) + (tag,)
            node = self.node(tags)
            keys = []
            expected = self.key_names(node)
            for key, value in raw.key.items():
                key = key.split(':')[-1]
                if key not in expected:
                    raise Fault('INVALID_ARGUMENT', f'Invalid key {key} for {node.arg}')
                key_node = next(child for child in children(node) if child.arg == key)
                if value == '*' and write:
                    raise Fault('INVALID_ARGUMENT', 'Wildcard writes are not supported')
                normalized = value if value == '*' else str(self.scalar(key_node, value, from_key=True))
                keys.append((key, normalized))
            if write and keys and len(keys) != len(expected):
                raise Fault('INVALID_ARGUMENT', f'All list keys are required for writes to {node.arg}')
            if write and expected and not keys and position < len(raw_elements) - 1:
                raise Fault('INVALID_ARGUMENT', f'Keys are required below list {node.arg}')
            result.append(Element(tag, tuple(sorted(keys))))
        self.supported(tuple(result), write)
        return tuple(result)

    def flatten(self, path, value, write=True):
        result = {}

        def visit(current, data):
            node = self.supported(current, write)
            if node is None or node.keyword in ('container', 'list'):
                if not isinstance(data, dict):
                    raise Fault('INVALID_ARGUMENT', 'A container/list entry requires an object')
                module = current[-1].tag.split(':', 1)[0] if current else None
                for raw, child_value in data.items():
                    tag = self.tag(raw, module)
                    child_path = current + (Element(tag),)
                    child = self.supported(child_path, write)
                    if child.keyword == 'list':
                        if not isinstance(child_value, list):
                            raise Fault('INVALID_ARGUMENT', f'{raw} requires a JSON array')
                        seen = set()
                        for entry in child_value:
                            if not isinstance(entry, dict):
                                raise Fault('INVALID_ARGUMENT', f'{raw} entries must be objects')
                            keys = []
                            for key in self.key_names(child):
                                found = entry.get(key, entry.get(child.i_module.arg + ':' + key))
                                if found is None:
                                    raise Fault('INVALID_ARGUMENT', f'Missing list key {key}')
                                key_node = next(c for c in children(child) if c.arg == key)
                                keys.append((key, str(self.scalar(key_node, found))))
                            key_tuple = tuple(sorted(keys))
                            if key_tuple in seen:
                                raise Fault('INVALID_ARGUMENT', f'Duplicate list key in {raw}')
                            seen.add(key_tuple)
                            visit(current + (Element(tag, key_tuple),), entry)
                    else:
                        visit(child_path, child_value)
            else:
                if node.keyword == 'leaf-list':
                    if not isinstance(data, list):
                        raise Fault('INVALID_ARGUMENT', f'{node.arg} requires an array')
                    normalized = [self.scalar(node, v) for v in data]
                    if len(set(map(str, normalized))) != len(normalized):
                        raise Fault('INVALID_ARGUMENT', 'Duplicate leaf-list values')
                    result[current] = normalized
                else:
                    result[current] = self.scalar(node, data)
            for index, element in enumerate(current):
                if element.keys:
                    list_node = self.node(tuple(e.tag for e in current[:index + 1]))
                    for key, scalar in element.keys:
                        key_node = next(c for c in children(list_node) if c.arg == key)
                        key_path = current[:index + 1] + (Element(list_node.i_module.arg + ':' + key),)
                        value = self.scalar(key_node, scalar, from_key=True)
                        if key_path in result and result[key_path] != value:
                            raise Fault('INVALID_ARGUMENT', f'Payload key {key} disagrees with path')
                        result[key_path] = value

        node = self.supported(path, write)
        if node is not None and node.keyword == 'list' and not path[-1].keys:
            visit(path[:-1], {path[-1].tag: value})
        else:
            visit(path, value)
        return result

    @staticmethod
    def json_tag(tag, parent_module):
        module, local = tag.split(':', 1)
        return local if module == parent_module else tag

    def tree(self, leaves):
        root = {}
        for path, value in leaves.items():
            current, parent_module = root, None
            for index, element in enumerate(path):
                module = element.tag.split(':', 1)[0]
                tag = self.json_tag(element.tag, parent_module)
                if index == len(path) - 1:
                    current[tag] = value
                elif element.keys:
                    entries = current.setdefault(tag, [])
                    entry = next((item for item in entries if all(str(item.get(k)) == v for k, v in element.keys)), None)
                    if entry is None:
                        node = self.node(tuple(e.tag for e in path[:index + 1]))
                        entry = {key: self.scalar(next(c for c in children(node) if c.arg == key), scalar, from_key=True)
                                 for key, scalar in element.keys}
                        entries.append(entry)
                    current = entry
                else:
                    current = current.setdefault(tag, {})
                parent_module = module
        return root

    def select(self, leaves, path):
        tree = self.tree(leaves)
        def descend(value, remaining, concrete=(), parent_module=None):
            if not remaining:
                return [(concrete, value)]
            element, *rest = remaining
            tag = self.json_tag(element.tag, parent_module)
            if tag not in value:
                return []
            child = value[tag]
            node = self.node(tuple(e.tag for e in concrete) + (element.tag,))
            if node.keyword == 'list':
                selected = [entry for entry in child if all(v == '*' or str(entry.get(k)) == v for k, v in element.keys)]
                if not rest and not element.keys:
                    return [(concrete + (element,), selected)]
                records = []
                for entry in selected:
                    full = Element(element.tag, tuple(sorted((k, str(entry[k])) for k in self.key_names(node))))
                    records.extend(descend(entry, rest, concrete + (full,), node.i_module.arg))
                return records
            return descend(child, rest, concrete + (element,), node.i_module.arg)
        return descend(tree, list(path))

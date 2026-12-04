"""Plaintext loopback gNMI endpoints and a separate simulator control API."""
from concurrent import futures
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time

import grpc
import gnmi_pb2 as pb
import gnmi_pb2_grpc as rpc
from google.protobuf.json_format import MessageToDict

from .datastore import Device, strict_json
from .schema import Fault


def wire_path(path, native=False):
    result = pb.Path()
    previous = None
    for element in path:
        module, local = element.tag.split(':', 1)
        name = local if module == previous or (native and previous is None) else element.tag
        result.elem.add(name=name, key=dict(element.keys))
        previous = module
    return result


class Trace:
    def __init__(self, filename=None):
        self.filename = filename
        self.lock = threading.Lock()

    def write(self, device, method, direction, message):
        if self.filename:
            record = {'timestamp_ns': time.time_ns(), 'device': device, 'method': method,
                      'direction': direction, 'message': MessageToDict(message, preserving_proto_field_name=True)}
            with self.lock, open(self.filename, 'a') as stream:
                stream.write(json.dumps(record, separators=(',', ':')) + '\n')


class Gnmi(rpc.gNMIServicer):
    def __init__(self, device, trace=None):
        self.device = device
        self.trace = trace or Trace()

    def incoming(self, method, request):
        self.trace.write(self.device.name, method, 'request', request)
        with self.device.condition:
            self.device.counters[method] += 1
        if request.extension:
            raise Fault('UNIMPLEMENTED', 'gNMI extensions are outside the lab scope')

    def outgoing(self, method, response):
        self.trace.write(self.device.name, method, 'response', response)
        return response

    @staticmethod
    def abort(context, fault):
        context.abort(getattr(grpc.StatusCode, fault.code), str(fault))

    @staticmethod
    def encoding(value):
        if value != pb.JSON_IETF:
            raise Fault('UNIMPLEMENTED', 'Only JSON_IETF encoding is supported')

    def Capabilities(self, request, context):
        try:
            self.incoming('Capabilities', request)
            response = pb.CapabilityResponse(gNMI_version='0.10.0', supported_encodings=[pb.JSON_IETF])
            for name, model in self.device.schema.contract['modules'].items():
                if model['kind'] == 'module':
                    organization = self.device.schema.modules[name].search_one('organization')
                    response.supported_models.add(name=name, version=model['revision'],
                                                  organization=organization.arg if organization is not None else '')
            return self.outgoing('Capabilities', response)
        except Fault as fault:
            self.abort(context, fault)

    def notification(self, records, deleted=()):
        notification = pb.Notification(timestamp=time.time_ns())
        for path, value in records:
            native = bool(path and path[0].tag.startswith('Cisco-IOS-XR-'))
            notification.update.add(path=wire_path(path, native),
                                    val=pb.TypedValue(json_ietf_val=json.dumps(value, separators=(',', ':')).encode()))
        for path in deleted:
            notification.delete.add().CopyFrom(wire_path(path))
        return notification

    def Get(self, request, context):
        try:
            self.incoming('Get', request)
            self.encoding(request.encoding)
            if request.use_models:
                raise Fault('UNIMPLEMENTED', 'use_models filtering is not supported')
            paths = [self.device.schema.path(request.prefix, path, self.device.name)
                     for path in request.path] or [self.device.schema.path(request.prefix, pb.Path(), self.device.name)]
            response = pb.GetResponse()
            # One lock gives a consistent snapshot across all requested paths.
            with self.device.condition:
                for path in paths:
                    records = self.device.read(path, pb.GetRequest.DataType.Name(request.type))
                    if not records:
                        raise Fault('NOT_FOUND', 'The requested data is absent')
                    response.notification.add().CopyFrom(self.notification(records))
            return self.outgoing('Get', response)
        except Fault as fault:
            self.abort(context, fault)

    def Set(self, request, context):
        try:
            self.incoming('Set', request)
            if request.union_replace:
                raise Fault('UNIMPLEMENTED', 'union_replace is outside the lab scope')
            operations, results = [], []
            for name in ('delete', 'replace', 'update'):
                for item in getattr(request, name):
                    raw_path = item if name == 'delete' else item.path
                    path = self.device.schema.path(request.prefix, raw_path, self.device.name, write=True)
                    value = None
                    if name != 'delete':
                        if item.val.WhichOneof('value') != 'json_ietf_val':
                            raise Fault('UNIMPLEMENTED', 'Set values must use json_ietf_val')
                        value = strict_json(item.val.json_ietf_val)
                    operations.append((name, path, value))
                    results.append(pb.UpdateResult(path=raw_path, op=getattr(pb.UpdateResult, name.upper())))
            self.device.apply(operations)
            return self.outgoing('Set', pb.SetResponse(prefix=request.prefix, response=results, timestamp=time.time_ns()))
        except Fault as fault:
            self.abort(context, fault)

    def Subscribe(self, requests, context):
        device, stream_id = self.device, None
        error = []
        try:
            try:
                first = next(requests)
            except StopIteration:
                raise Fault('INVALID_ARGUMENT', 'An initial SubscriptionList is required')
            self.incoming('Subscribe', first)
            if device.reject_subscriptions:
                raise Fault('UNAVAILABLE', 'Subscriptions disabled by simulator fault control')
            if first.WhichOneof('request') != 'subscribe':
                raise Fault('INVALID_ARGUMENT', 'First request must contain a SubscriptionList')
            listing = first.subscribe
            self.encoding(listing.encoding)
            if listing.mode != pb.SubscriptionList.STREAM:
                raise Fault('UNIMPLEMENTED', 'Only STREAM subscriptions are supported; ONCE/POLL are not')
            if listing.use_models or listing.allow_aggregation:
                raise Fault('UNIMPLEMENTED', 'Model filtering and aggregation are not supported')
            subscriptions = []
            for sub in listing.subscription:
                path = device.schema.path(listing.prefix, sub.path, device.name)
                if sub.suppress_redundant or sub.heartbeat_interval:
                    raise Fault('UNIMPLEMENTED', 'Redundant suppression and heartbeat are outside the lab scope')
                mode = sub.mode
                if mode not in (pb.TARGET_DEFINED, pb.ON_CHANGE, pb.SAMPLE):
                    raise Fault('INVALID_ARGUMENT', 'Unknown subscription mode')
                if mode == pb.TARGET_DEFINED:
                    mode = pb.SAMPLE if path and path[-1].tag.endswith(':instant') else pb.ON_CHANGE
                interval = (sub.sample_interval or 3_000_000_000) / 1e9
                if mode == pb.SAMPLE and interval < 0.01:
                    raise Fault('INVALID_ARGUMENT', 'Minimum SAMPLE interval is 10 ms')
                subscriptions.append({'path': path, 'mode': mode, 'interval': interval,
                                      'next': time.monotonic() + interval, 'last': None})
            if not subscriptions:
                raise Fault('INVALID_ARGUMENT', 'At least one subscription is required')

            def wake():
                with device.condition:
                    device.condition.notify_all()
            context.add_callback(wake)

            def remaining_requests():
                try:
                    for _ in requests:
                        error.append(Fault('INVALID_ARGUMENT', 'STREAM accepts one SubscriptionList'))
                        wake()
                        return
                except grpc.RpcError:
                    pass
            threading.Thread(target=remaining_requests, daemon=True, name='gnmi-input-' + device.name).start()
            with device.condition:
                if len(device.streams) >= 16:
                    raise Fault('RESOURCE_EXHAUSTED', 'Maximum 16 streams per lab device')
                device.next_stream_id += 1
                stream_id = str(device.next_stream_id)
                device.streams[stream_id] = {'subscriptions': len(subscriptions),
                    'modes': [pb.SubscriptionMode.Name(s['mode']) for s in subscriptions]}
                initial = []
                for sub in subscriptions:
                    records = device.read(sub['path'])
                    sub['last'] = dict(records_as_pairs(records))
                    if not listing.updates_only:
                        initial.extend(records)
            if initial:
                yield self.outgoing('Subscribe', pb.SubscribeResponse(update=self.notification(initial)))
            yield self.outgoing('Subscribe', pb.SubscribeResponse(sync_response=True))
            while context.is_active():
                records, deleted = [], []
                with device.condition:
                    if device.closed or not context.is_active():
                        break
                    if error:
                        raise error[0]
                    now = time.monotonic()
                    for sub in subscriptions:
                        if sub['mode'] == pb.SAMPLE and now < sub['next']:
                            continue
                        current_records = device.read(sub['path'])
                        current = dict(records_as_pairs(current_records))
                        if not device.suppress_notifications:
                            records.extend((path, value) for path, value in current_records
                                           if sub['mode'] == pb.SAMPLE or sub['last'].get(path) != current[path])
                            deleted.extend(path for path in sub['last'] if path not in current)
                            sub['last'] = current
                        if sub['mode'] == pb.SAMPLE:
                            sub['next'] = now + sub['interval']
                    if not records and not deleted:
                        waits = [s['next'] - time.monotonic() for s in subscriptions if s['mode'] == pb.SAMPLE]
                        device.condition.wait(max(0, min(waits)) if waits else None)
                        continue
                    device.counters['notifications'] += 1
                yield self.outgoing('Subscribe', pb.SubscribeResponse(update=self.notification(records, deleted)))
        except Fault as fault:
            self.abort(context, fault)
        finally:
            with device.condition:
                if stream_id is not None:
                    device.streams.pop(stream_id, None)


def records_as_pairs(records):
    return [(path, json.dumps(value, sort_keys=True, separators=(',', ':'))) for path, value in records]


class Simulator:
    def __init__(self, schema, ports, control_port, host='127.0.0.1', state_dir=None, trace_file=None):
        self.devices = {name: Device(name, schema, state_dir) for name in ports}
        self.servers = []
        self.http = None
        self.started = False
        trace = Trace(trace_file)
        owner = self

        class Control(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self, code, data):
                body = (json.dumps(data) + '\n').encode()
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def handle_request(self, update=False):
                parts = self.path.strip('/').split('/')
                try:
                    if not update and parts == ['health']:
                        return self.respond(200, {'status': 'ready', 'devices': list(owner.devices)})
                    if not update and parts == ['devices']:
                        return self.respond(200, {name: device.status() for name, device in owner.devices.items()})
                    if len(parts) not in (2, 3) or parts[0] != 'devices' or parts[1] not in owner.devices:
                        return self.respond(404, {'error': 'Unknown endpoint/device'})
                    device = owner.devices[parts[1]]
                    if update:
                        if len(parts) != 3 or parts[2] not in ('temperature', 'controls'):
                            return self.respond(404, {'error': 'Unknown control'})
                        length = int(self.headers.get('Content-Length', '0'))
                        if not 0 < length <= 65536:
                            raise Fault('INVALID_ARGUMENT', 'A JSON body of at most 64 KiB is required')
                        values = strict_json(self.rfile.read(length))
                        if not isinstance(values, dict) or (parts[2] == 'temperature' and set(values) != {'temperature'}):
                            raise Fault('INVALID_ARGUMENT', 'Expected a JSON control object')
                        return self.respond(200, device.controls(values))
                    if len(parts) != 2:
                        return self.respond(404, {'error': 'Unknown endpoint'})
                    self.respond(200, device.status())
                except (Fault, ValueError) as fault:
                    self.respond(400, {'error': str(fault)})

            def do_GET(self):
                self.handle_request()

            def do_PUT(self):
                self.handle_request(update=True)

        try:
            for name, port in ports.items():
                server = grpc.server(futures.ThreadPoolExecutor(max_workers=24),
                                     options=[('grpc.so_reuseport', 0)])
                rpc.add_gNMIServicer_to_server(Gnmi(self.devices[name], trace), server)
                if not server.add_insecure_port(f'{host}:{port}'):
                    raise RuntimeError(f'Cannot bind {name} on {host}:{port}')
                self.servers.append(server)
            self.http = ThreadingHTTPServer((host, control_port), Control)
            self.http.daemon_threads = True
        except BaseException:
            self.close()
            raise

    def start(self):
        self.started = True
        for server in self.servers:
            server.start()
        threading.Thread(target=self.http.serve_forever, daemon=True, name='simulator-control').start()

    def close(self):
        for device in self.devices.values():
            device.close()
        for server in self.servers:
            server.stop(0).wait()
        if self.http:
            if self.started:
                self.http.shutdown()
            self.http.server_close()

"""Local HTTP API, full-state SSE and bundled browser assets."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import signal
import threading
from urllib.parse import urlsplit

from .app import App
from .restconf import Restconf

STATIC = Path(__file__).resolve().parents[1] / 'static'
LOG = logging.getLogger(__name__)


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    @property
    def app(self):
        return self.server.app

    def log_message(self, fmt, *args):
        LOG.debug(fmt, *args)

    def send(self, status, body, mime='application/json'):
        data = json.dumps(body, allow_nan=False).encode() if mime == 'application/json' else body
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'self'")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlsplit(self.path).path
        try:
            if path == '/api/state':
                self.send(200, self.app.state.snapshot())
            elif path == '/favicon.ico':
                self.send(204, b'', 'image/x-icon')
            elif path == '/api/events':
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Cache-Control', 'no-cache, no-transform')
                self.send_header('X-Accel-Buffering', 'no')
                self.send_header('Connection', 'close')
                self.end_headers()
                self.connection.settimeout(5)
                while not self.app.stop.is_set():
                    state = self.app.state.snapshot()
                    self.wfile.write(('event: state\nid: ' + str(state['revision']) + '\ndata: '
                        + json.dumps(state, allow_nan=False, separators=(',', ':')) + '\n\n').encode())
                    self.wfile.flush()
                    with self.app.state.condition:
                        self.app.state.condition.wait(timeout=1)
                self.close_connection = True
            elif path in ('/', '/index.html', '/app.js', '/style.css'):
                name = 'index.html' if path == '/' else path[1:]
                mime = {'html': 'text/html; charset=utf-8', 'js': 'text/javascript; charset=utf-8', 'css': 'text/css; charset=utf-8'}[name.rsplit('.', 1)[1]]
                self.send(200, (STATIC / name).read_bytes(), mime)
            else:
                self.send(404, {'error': 'Unknown endpoint'})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

    def do_POST(self):
        try:
            if self.headers.get('Origin') and urlsplit(self.headers['Origin']).netloc != self.headers.get('Host'):
                self.send(403, {'error': 'Origin does not match this OSS'})
                return
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 16384 or self.headers.get_content_type() != 'application/json':
                raise ValueError('Expected a JSON object, at most 16 KiB')
            inputs = json.loads(self.rfile.read(size))
            if not isinstance(inputs, dict):
                raise ValueError('Expected a JSON object')
            path = urlsplit(self.path).path
            if path == '/api/operations':
                identity = self.app.submit(inputs.pop('kind', None), inputs)
                self.send(202, {'accepted': True, 'operation_id': identity})
            elif path == '/api/temperature':
                self.app.temperature(inputs.get('device'), inputs.get('temp'))
                self.send(200, {'message': 'Control applied; waiting for the next Kafka sample'})
            elif path == '/api/acknowledge':
                if inputs.get('device') not in self.app.state.temperatures:
                    raise ValueError('Unknown device')
                self.app.state.acknowledge(inputs['device'], inputs.get('alarm_epoch'))
                self.send(200, {'acknowledged': True})
            else:
                self.send(404, {'error': 'Unknown endpoint'})
        except (ValueError, TypeError) as error:
            self.send(409, {'error': str(error)})
        except Exception as error:
            LOG.warning('HTTP operation: %s', error)
            self.send(502, {'error': str(error)[:600]})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8088)
    parser.add_argument('--nso-url', default='http://localhost:8080')
    parser.add_argument('--simulator-url', default='http://127.0.0.1:50050')
    parser.add_argument('--broker-port', type=int, default=9092)
    parser.add_argument('--topic', default='nso-lab-temperature')
    parser.add_argument('--verbose', action='store_true')
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
        format='%(asctime)s %(levelname)s %(threadName)s %(name)s %(message)s')
    # Third-party protocol debug output is noisy and not needed for evidence.
    for name in ('kafka', 'urllib3'):
        logging.getLogger(name).setLevel(logging.WARNING)
    rest = Restconf(args.nso_url, os.environ.get('NSO_USER', 'admin'),
        os.environ.get('NSO_PASSWORD', 'admin'), args.simulator_url)
    app = App(rest, '127.0.0.1:' + str(args.broker_port), args.broker_port, args.topic)
    server = Server((args.host, args.port), Handler)
    server.app = app
    stopped = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stopped.set())
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    try:
        app.start()
        worker.start()
        LOG.info('OSS ready at http://%s:%s/', args.host, server.server_port)
        stopped.wait()
    finally:
        server.shutdown()
        app.close()
        server.server_close()
        worker.join(timeout=5)


if __name__ == '__main__':
    main()

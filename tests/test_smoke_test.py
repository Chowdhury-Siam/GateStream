from contextlib import ExitStack, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
from threading import Thread
import unittest

from scripts import smoke_test


class SmokeProbeTests(unittest.TestCase):
    def test_three_hops_verify_suffix_and_use_disjoint_middle_ranges(self):
        total = 12 * smoke_test.MIB
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.send_response(200)
                self.send_header('Content-Length', str(total))
                self.send_header('Accept-Ranges', 'bytes')
                self.end_headers()

            def do_GET(self):
                if self.path == '/health':
                    self.send_response(200)
                    self.send_header('X-GateStream-Version', 'test')
                    self.end_headers()
                    self.wfile.write(b'OK')
                    return
                requested = self.headers['Range'].removeprefix('bytes=')
                first, last = requested.split('-')
                start = int(first) if first else total - int(last)
                end = int(last) if first else total - 1
                seen.append((start, end, first == ''))
                self.send_response(206)
                self.send_header('Content-Range', f'bytes {start}-{end}/{total}')
                self.send_header('Content-Length', str(end - start + 1))
                self.end_headers()
                self.wfile.write(b'x' * (end - start + 1))

        with ExitStack() as stack:
            endpoints = []
            for label in ('Loopback', 'Origin', 'Worker'):
                server = stack.enter_context(ThreadingHTTPServer(('127.0.0.1', 0), Handler))
                worker = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
                worker.start()
                stack.callback(worker.join)
                stack.callback(server.shutdown)
                endpoints.append((label, f'http://127.0.0.1:{server.server_port}'))
            output = io.StringIO()
            with redirect_stdout(output):
                smoke_test.measure(endpoints, 'private-code', smoke_test.MIB, 2)

        self.assertEqual(sum(suffix for _, _, suffix in seen), 3)
        ranges = sorted((start, end) for start, end, _ in seen if end - start + 1 == smoke_test.MIB)
        self.assertEqual(len(ranges), 6)
        self.assertTrue(all(left[1] < right[0] for left, right in zip(ranges, ranges[1:])))
        self.assertEqual(output.getvalue().count('sample verified'), 3)
        self.assertNotIn('private-code', output.getvalue())

    def test_small_fixture_is_rejected_before_benchmark(self):
        with self.assertRaisesRegex(smoke_test.SmokeError, 'too small'):
            smoke_test.benchmark_offsets(7 * smoke_test.MIB, smoke_test.MIB, 3)

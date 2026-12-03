"""The e2e's H.264 frame counter, against a real socket.

The helper's frames only prove anything if the daemon relays them, and the e2e is where
that gets counted. This exercises the envelope parser over HTTP rather than testing it
in isolation, because reading a streaming response is where it goes wrong (read(65536)
blocks for a full buffer; read1 returns what is there).
"""
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "packages", "mobilelab"))

from mobilelab.e2e import count_avcc_frames  # noqa: E402


def frame(tag: int, payload: bytes) -> bytes:
    body = bytes([tag]) + payload
    return len(body).to_bytes(4, "big") + body


class FakeStream(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()
        self.wfile.write(frame(0, b"avcC-description"))
        for _ in range(3):
            self.wfile.write(frame(2, b"keyframe"))
            self.wfile.write(frame(3, b"delta"))

    def log_message(self, *_args):
        pass


class CountAvccTests(unittest.TestCase):
    def test_it_counts_keyframes_and_deltas(self):
        server = HTTPServer(("127.0.0.1", 0), FakeStream)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}"
            frames, total, status, tags = count_avcc_frames(url, "tok", "sid", seconds=2)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(status, 200)
        self.assertEqual(frames, 6)                 # 3 keyframes + 3 deltas
        self.assertEqual(tags.get("0"), 1)          # the avcC description
        self.assertGreater(total, 0)


if __name__ == "__main__":
    unittest.main()

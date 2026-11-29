#!/usr/bin/python3 -I
"""A redis that answers every line with +PONG, on the loopback port given: parity_probe_test.sh's service."""
import socketserver, sys


class H(socketserver.StreamRequestHandler):
    def handle(self):
        for _ in self.rfile:
            self.wfile.write(b"+PONG\r\n")
            self.wfile.flush()


socketserver.ThreadingTCPServer.allow_reuse_address = True
with socketserver.ThreadingTCPServer(("127.0.0.1", int(sys.argv[1])), H) as s:
    s.serve_forever()

#!/usr/bin/python3 -I
"""A redis that answers every line with +PONG, on a free loopback port written to the file named: parity_probe_test.sh's service."""
import socketserver, sys


class H(socketserver.StreamRequestHandler):
    def handle(self):
        for _ in self.rfile:
            self.wfile.write(b"+PONG\r\n")
            self.wfile.flush()


with socketserver.ThreadingTCPServer(("127.0.0.1", 0), H) as s:
    open(sys.argv[1], "w").write(str(s.server_address[1]))
    s.serve_forever()

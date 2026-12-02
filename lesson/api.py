import argparse
from contextlib import closing
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path

from lesson.http import ClassroomRequestHandler, server_address
from lesson.storage import initialize_store, open_store
from lesson.templates import load_classroom_data


class ClassroomApiHandler(ClassroomRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"status": "ready"})
        else:
            self._send(404, {"error": "unknown operation"})


def main(argv=None):
    parser = argparse.ArgumentParser(description="Community drawing classroom API")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--host", choices=("127.0.0.1",), required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args(argv)
    data = load_classroom_data()
    with closing(open_store(args.db)) as db:
        initialize_store(db)
    handler = partial(ClassroomApiHandler, db_path=args.db, data=data)
    with ThreadingHTTPServer((args.host, args.port), handler) as server:
        print(f"Classroom listening on {server_address(server)}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return


if __name__ == "__main__":
    main()

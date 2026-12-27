"""The Control Center (B5; ADR-0004; docs/dashboard.md): a page on this computer that shows what the core wrote down, and can change none of it.

It listens on 127.0.0.1 and nowhere else, answers only GET, and gives nothing to a page of another site. It reads the Registry with SQLite in read-only mode, a moment for each question.
Nothing that comes in over HTTP starts, stops, approves or merges anything, also not the dashboard itself: `greenlight dashboard stop` leaves a file that the server looks for.

Whoever serves holds a lock, and the kernel lets go of it when that process ends, however it ends. So the lock says whether there is a dashboard, and no process is looked for by its number.
"""
from __future__ import annotations

import contextlib
import fcntl
import http.server
import os
import pathlib
import select
import socketserver
import sqlite3
import threading
import time
import urllib.parse

from . import journal, registry, schema, statefiles, strictjson, views

ADDRESS, PORT = "127.0.0.1", 4780
STREAMS = 16  # browsers that can listen at the same time
LOOK = 0.5  # seconds between two looks at the Journal, and for the file that ends it
ALIVE = 15  # seconds between two signs to a browser when nothing happens
PAGE = 200  # events in one look
_UNREAD = (registry.RegistryError, statefiles.StateError, schema.SchemaError, sqlite3.Error, OSError)  # why the registry cannot be read now
FILES = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"), "/app.css": ("app.css", "text/css; charset=utf-8"), "/favicon.svg": ("favicon.svg", "image/svg+xml")}
_HEADERS = {"Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
            "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "Cross-Origin-Resource-Policy": "same-origin", "Cross-Origin-Opener-Policy": "same-origin", "Cache-Control": "no-store"}


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, db, validator, ui):
        self.db, self.validator = db, validator
        self.files = {where: (kind, (ui / name).read_bytes()) for where, (name, kind) in FILES.items()}  # these and no others: no path is ever made from what is asked
        self.streams, self.ending = threading.BoundedSemaphore(STREAMS), threading.Event()
        super().__init__((ADDRESS, port), Handler)
        self.hosts = {f"{name}:{self.server_port}" for name in (ADDRESS, "localhost")}
        self.origins = {f"http://{host}" for host in self.hosts}

    def server_bind(self):  # as http.server does, without asking the network what this computer is called
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address

    def handle_error(self, request, client_address):
        """A browser that went away is no error. What is one was answered, or it ended a stream that had begun."""


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version, server_version, sys_version = "HTTP/1.1", "greenlight", ""
    timeout = 30  # seconds for a browser to ask, or to take what it asked for

    def log_message(self, *_):
        pass

    def _send(self, status, kind, body, **more):
        self.send_response(status)
        for name, value in {**_HEADERS, "Content-Type": kind, "Content-Length": str(len(body)), **more}.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, doc, **more):
        self._send(status, "application/json", strictjson.dumps(doc).encode(), **more)

    def send_error(self, code, message=None, explain=None):  # what http.server itself refuses: no page, and nothing of the request in it
        self.close_connection = True
        with contextlib.suppress(OSError):
            self._json(code, {"error": "this request cannot be answered"}, Connection="close")

    def _refused(self, api) -> str | None:
        """Why this is not from a page of the dashboard. The name of the host is checked because another site can give its own name the address of this computer."""
        if self.headers.get_all("Host") is None or len(self.headers.get_all("Host")) != 1 or self.headers["Host"].lower() not in self.server.hosts:
            return "the dashboard is only at its own address"
        if self.headers.get("Origin") is not None and self.headers["Origin"] not in self.server.origins or api and self.headers.get("Sec-Fetch-Site", "none") not in ("none", "same-origin"):
            return "another site asked"
        return None

    def do_GET(self):
        where, _, query = self.path.partition("?")
        why = self._refused(api := where.startswith("/api/"))
        if why:
            self.close_connection = True
            return self._json(403, {"error": why})
        if not api:
            found = self.server.files.get(where)
            return self._send(200, *found) if found else self._json(404, {"error": "there is nothing here"})
        try:
            pairs = urllib.parse.parse_qsl(query, keep_blank_values=True, strict_parsing=bool(query), max_num_fields=40)
        except ValueError:
            return self._json(400, {"error": "the parameters cannot be read"})
        try:
            if where == "/api/stream":
                return self._stream(views.asked(pairs, ("after", "journal", "project")))
            doc = views.answer(self.server.db, self.server.validator, where, pairs)
            body = strictjson.dumps(doc).encode()  # here, so that what cannot be said is answered too. It is sent below: a part of it is no place for another answer
        except views.Bad as e:
            return self._json(400, {"error": str(e)})
        except views.Unknown as e:
            return self._json(404, {**e.head, "error": str(e)})
        except _UNREAD as e:
            if isinstance(e, (ConnectionError, TimeoutError)):
                raise
            return self._json(503, {"error": f"the registry cannot be read now ({type(e).__name__})"}, Retry_After="2")
        except Exception:  # nobody expected it. It is said that there is no answer, and nothing of why: what is in it can be anything
            if where == "/api/stream":
                raise  # a part of it can be with the browser already
            return self._json(500, {"error": "this question could not be answered"})
        return self._send(200, "application/json", body) if doc is not None else self._json(404, {"error": "there is nothing here"})

    def _only_read(self):
        self.close_connection = True  # what comes with it is not read
        self._json(405, {"error": "the dashboard only shows: it takes no orders"}, Allow="GET")

    do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_CONNECT = do_TRACE = _only_read

    # ---------------------------------------------------------------- what happens, as it happens
    def _stream(self, q):
        """Every event after a cursor, each once and in order, for as long as the browser listens (text/event-stream).

        The id of each message is that of its event. A browser that lost its connection says the last one that it got (Last-Event-ID), whether this server or another one had sent it.
        A cursor is of one journal, and says which. If it does not, or it is of another one, or of an event that is not there, the first message says so, and what follows begins now.
        """
        if not self.server.streams.acquire(blocking=False):
            return self._json(503, {"error": f"{STREAMS} browsers listen already"}, Retry_After="5")
        try:
            last = self.headers.get("Last-Event-ID")
            cursor = views.asked([("after", last)], ("after",))["after"] if last is not None else q.get("after")
            which = q.get("journal")
            with views.looking(self.server.db, self.server.validator) as store:
                now = views.head(store)
                named = which == now["journal"] if which is not None else last is None and not cursor  # `after=0` is from the beginning, of whichever it is
                reset = not named or bool(cursor) and not (store and journal.there_is(store.db, cursor))
            cursor = now["last_event_id"] if reset or cursor is None else cursor
            self.close_connection = True
            self.send_response(200)
            for name, value in {**_HEADERS, "Content-Type": "text/event-stream", "Connection": "close"}.items():
                self.send_header(name, value)
            self.end_headers()
            self._say(f"retry: 1000\nid: {cursor}\nevent: hello\ndata: {strictjson.dumps({**now, 'reset': reset})}")  # with an id: whoever loses the connection before the first event has a cursor too
            quiet, pause = time.monotonic(), 0
            while self._listens(pause):
                try:
                    with views.looking(self.server.db, self.server.validator) as store:
                        if views.head(store)["journal"] != now["journal"]:
                            return  # another journal is in its place: the browser comes back, and is told
                        found = views.with_alarms(store, journal.read(store.db, store.validator, after=cursor, limit=PAGE, project_id=q.get("project"))) if store else []
                except _UNREAD:
                    return  # this answer has begun, and can say no more than that it is over: the next one says why
                for e in found:
                    self._say(f"id: {e['event_id']}\nevent: journal\ndata: {strictjson.dumps({'origin': now['origin'], **e})}")
                    cursor = e["event_id"]
                pause = 0 if len(found) == PAGE else LOOK
                if found:
                    quiet = time.monotonic()
                elif time.monotonic() - quiet >= ALIVE:  # so that both notice when the other one is gone
                    self._say(": nothing new")
                    quiet = time.monotonic()
        finally:
            self.server.streams.release()

    def _listens(self, seconds) -> bool:
        """Wait that long, and say whether the browser is still there. It has nothing more to say: when there is something to read, it is that it went away, and its place is for another one."""
        return not select.select([self.connection], [], [], seconds)[0] and not self.server.ending.is_set()

    def _say(self, message):
        self.wfile.write(message.encode() + b"\n\n")
        self.wfile.flush()


# ------------------------------------------------------------------------------------------ start, stop, status
def _files(home):
    return home / "dashboard.lock", home / "dashboard.stop"


def _taken(fd) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True


def address(port) -> str:
    return f"http://{ADDRESS}:{port}/"


def running(home) -> str | None:
    """The address of the dashboard of this GREENLIGHT_HOME, or None if nobody serves it."""
    lock, _ = _files(home)
    try:
        fd = statefiles.open_checked(lock, os.O_RDWR)
    except FileNotFoundError:
        return None
    try:
        if not _taken(fd):
            return None
        for _ in range(20):  # it writes its address right after it took the lock
            with contextlib.suppress(ValueError):
                said = strictjson.loads(os.pread(fd, 100, 0).decode())
                if strictjson.fits(said, {"port": int}):
                    return address(said["port"])
            time.sleep(0.05)
        raise registry.RegistryError("a dashboard is starting; try again")
    finally:
        os.close(fd)


def start(home, validator, ui, port, say):
    """Serve until somebody stops it. `say` gets the address once it can be opened."""
    lock, stop_file = _files(home)
    pathlib.Path(home).mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = statefiles.open_checked(lock, os.O_CREAT | os.O_RDWR)
    try:
        if _taken(fd):
            raise registry.RegistryError(f"the dashboard of this GREENLIGHT_HOME is running at {running(home) or 'an address that it does not say'}")
        os.ftruncate(fd, 0)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(stop_file)  # it was for one that is gone
        db = home / "greenlight.db"
        with views.looking(db, validator):  # refused here if it cannot be read
            pass
        try:
            server = Server(port, db, validator, ui)
        except OSError as e:
            raise registry.RegistryError(f"port {port} cannot be used ({e.strerror}): another program has it, or choose one with --port") from None
        with server:
            os.pwrite(fd, strictjson.dumps({"port": server.server_port}).encode(), 0)
            threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True).start()
            try:
                say(address(server.server_port))
                while not os.path.lexists(stop_file):
                    time.sleep(LOOK)
            except KeyboardInterrupt:
                pass
            finally:
                server.ending.set()
                server.shutdown()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(stop_file)
        os.ftruncate(fd, 0)
    finally:
        os.close(fd)  # releases the lock


def stop(home, wait=10.0) -> bool:
    """Ask the dashboard to end, and wait until it has. False if there was none."""
    lock, stop_file = _files(home)
    try:
        fd = statefiles.open_checked(lock, os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        if not _taken(fd):
            return False
        os.close(statefiles.open_checked(stop_file, os.O_CREAT | os.O_WRONLY))
        until = time.monotonic() + wait
        while _taken(fd):
            if time.monotonic() >= until:
                raise registry.RegistryError("the dashboard was asked to end, and is still there")
            time.sleep(0.05)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(stop_file)
        return True
    finally:
        os.close(fd)

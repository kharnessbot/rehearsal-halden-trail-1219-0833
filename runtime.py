"""The runtime every product runs in. The harness supplies this file; agents write only app.py.

It gives app.py a `ctx` with a narrow set of powers, so the safety rules that apply to every
product (idempotency keys, remembering what was done, the kill switch) are not left to a model.

  python runtime.py serve   the live app: a local HTTP server (/healthz, /deliver)
  python runtime.py check   check mode: the gate plays the world over stdin/stdout
"""
import datetime as dt, hashlib, json, os, sqlite3, sys, threading, time, traceback, urllib.request, zoneinfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from mcp_client import McpClient, WorldError  # noqa: E402


def find(obj, *names, default=None):
    """First value stored under any of these names, at any depth. Names are tried in order."""
    for name in names:
        queue = [obj]
        while queue:
            o = queue.pop(0)
            if isinstance(o, dict):
                if o.get(name) is not None:
                    return o[name]
                queue += o.values()
            elif isinstance(o, list):
                queue += o
    return default


def parse_time(v, zone=None):
    """A date alone means that day in the client's time zone; a full time is moved to that zone."""
    if isinstance(v, dt.datetime):
        d = v
    elif isinstance(v, (int, float)):
        d = dt.datetime.fromtimestamp(v / 1000 if v > 1e11 else v, dt.timezone.utc)
    else:
        d = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    if not d.tzinfo:
        return d.replace(tzinfo=zone or dt.timezone.utc)
    return d.astimezone(zone) if zone else d


class State:
    """Shared by every version of a product, so work opened by v1 can be finished by v2."""
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=30, isolation_level=None)
        if path != ":memory:":
            self.db.execute("pragma journal_mode=wal")
        self.db.execute("create table if not exists kv(k text primary key, v text)")
        self.db.execute("create table if not exists done(k text primary key, tool text, args text, result text, at real)")
        self.lock = threading.Lock()

    def one(self, sql, *a):
        with self.lock:
            return self.db.execute(sql, a).fetchone()


class Ctx:
    def __init__(self, delivery, state, world, reader, key_locks, kill=lambda: False):
        self.delivery, self.kind = delivery, delivery["kind"]
        self.payload = delivery.get("payload") or {}
        self.now = parse_time(delivery["virtual_now"], zone())
        self._s, self._w, self._r, self._locks, self._kill = state, world, reader, key_locks, kill

    find = staticmethod(find)

    def date(self, value):
        return parse_time(value, zone()).date()

    def days_since(self, value):
        """Whole calendar days from `value` to now; the day itself is day 0."""
        return (self.now.date() - self.date(value)).days

    def call(self, tool, given=None, **args):
        """Read from the world."""
        return self._w(tool, {**(given or {}), **args})

    def act(self, tool, key, given=None, **args):
        """Change the world, once per key. The same key again returns the first result."""
        args = {**(given or {}), **args}
        args.pop("idempotency_key", None)
        key = f"{tool}:{key}"       # two different tools may use the same key without blocking each other
        if self._kill():
            raise WorldError("kill switch is on")
        with self._locks_guard():
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            row = self._s.one("select result from done where k=?", key)
            if row:
                return json.loads(row[0])
            result = self._do(tool, key, args)
            self._s.one("insert or ignore into done values(?,?,?,?,?)", key, tool,
                        json.dumps(args), json.dumps(result), time.time())
            return result

    def _do(self, tool, key, args):
        """The world keeps the first answer of a key, errors too. Only when it says itself that a key ended in an error (so nothing was
        done under it) the next key is used. After a lost answer the same key is asked again, so nothing is done twice."""
        n, end, wait = self.get("tries:" + key, 1), time.monotonic() + 40, 1
        while True:
            try:
                return self._w(tool, {**args, "idempotency_key": key if n == 1 else f"{key}~{n}"})
            except WorldError as e:
                if not getattr(e, "replayed", False):
                    raise
                n += 1
                self.put("tries:" + key, n)
                if time.monotonic() > end:
                    raise
                time.sleep(wait)
                wait = min(wait * 2, 10)

    _guard = threading.Lock()

    def _locks_guard(self):
        return Ctx._guard

    def did(self, key):
        return self._s.one("select 1 from done where k=? or substr(k, instr(k, ':') + 1)=?", key, key) is not None

    def get(self, key, default=None):
        row = self._s.one("select v from kv where k=?", key)
        return json.loads(row[0]) if row else default

    def put(self, key, value):
        self._s.one("insert into kv values(?,?) on conflict(k) do update set v=excluded.v", key,
                    json.dumps(value, default=lambda x: int(x) if x == int(x) else float(x)))      # Decimal

    def read(self, text):
        """Turn a person's words into the facts listed in the mold. The same words give the same facts."""
        key = "read:" + intake_id() + hashlib.sha256(text.encode()).hexdigest()
        facts = self.get(key)
        if facts is None:
            facts = self._r(text)
            self.put(key, facts)
        return facts

    @staticmethod
    def result(status, summary):
        assert status in ("handled", "deferred", "rejected"), status
        return {"status": status, "summary": str(summary)[:500]}


_intake = _zone = None


def zone():
    """The client's time zone from the mold, so that "day 30" is their day 30."""
    global _zone
    if _zone is None:
        with open(os.path.join(HERE, "mold.json")) as f:
            name = json.load(f).get("timezone")
        _zone = (zoneinfo.ZoneInfo(name) if name else False,)
    return _zone[0] or None


def intake_id():
    global _intake
    if _intake is None:
        with open(os.path.join(HERE, "mold.json")) as f:
            _intake = hashlib.sha256(json.dumps(json.load(f).get("intake"), sort_keys=True).encode()).hexdigest()[:12]
    return _intake + ":"


def run_once(handle, ctx):
    """The same event again, even under a new request id or after a new version, gets its first answer and does nothing.
    An event that failed has no answer yet, so it is tried again."""
    same = json.dumps([ctx.kind, {k: v for k, v in ctx.payload.items() if k != "event_id"}], sort_keys=True)
    key = "answer:" + hashlib.sha256(same.encode()).hexdigest()
    with Ctx._guard:
        lock = ctx._locks.setdefault(key, threading.Lock())
    with lock:
        out = ctx.get(key)
        if out is None:
            out = handle(ctx)
            if not isinstance(out, dict) or out.get("status") not in ("handled", "deferred", "rejected"):
                raise ValueError("handle(ctx) must return ctx.result(...)")
            ctx.put(key, out)
        return out


def serve():
    import app
    env = os.environ
    world = McpClient(env["WORLD_URL"], env["APP_TOKEN"])
    state, locks, kill_file = State(env["STATE_DB"]), {}, env["KILL_FILE"]

    def reader(text):
        req = urllib.request.Request(env["READ_URL"], json.dumps({"text": text}).encode(),
                                     {"Content-Type": "application/json", "Authorization": "Bearer " + env["READ_TOKEN"]})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def out(self, code, obj):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            if self.path == "/alive":       # the app itself is up; says nothing about the world
                return self.out(200, {"alive": True, "version": env["VERSION"]})
            try:
                self.out(200, {"ok": True, "version": env["VERSION"], "world_tools": len(world.tools())})
            except Exception as e:
                self.out(503, {"ok": False, "error": str(e)})

        def do_POST(self):
            d = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            try:
                ctx = Ctx(d, state, world.call, reader, locks, lambda: os.path.exists(kill_file))
                self.out(200, run_once(app.handle, ctx))
            except Exception as e:
                traceback.print_exc()
                sys.stderr.flush()
                self.out(500, {"error": f"{type(e).__name__}: {e}"[:500]})

    class Server(ThreadingHTTPServer):
        daemon_threads, request_queue_size = True, 256

    Server(("127.0.0.1", int(env["PORT"])), H).serve_forever()


def check():
    wire_out, wire_in = sys.stdout, sys.stdin
    sys.stdout = sys.stderr
    facts = {}

    def ask(msg):
        wire_out.write(json.dumps(msg) + "\n")
        wire_out.flush()
        return json.loads(wire_in.readline())

    def world(tool, args):
        r = ask({"tool": tool, "args": args})
        if "error" in r:
            raise WorldError(r["error"])
        return r["result"]

    state, locks = State(":memory:"), {}
    import app
    for line in iter(wire_in.readline, ""):
        msg = json.loads(line)
        facts = msg["facts"]
        try:
            ctx = Ctx(msg["delivery"], state, world, lambda text: facts, locks)
            ctx.read = lambda text: facts      # in checks, different messages can share one sample text: each step has its own facts
            out = run_once(app.handle, ctx)
            ask_out = {"done": out}
        except Exception as e:
            tb = traceback.extract_tb(e.__traceback__)
            where = [f.lineno for f in tb if f.filename.endswith("app.py")]
            ask_out = {"crash": type(e).__name__, "line": where[-1] if where else None, "message": str(e)[:200]}
        wire_out.write(json.dumps(ask_out) + "\n")
        wire_out.flush()


if __name__ == "__main__":
    {"serve": serve, "check": check}[sys.argv[1]]()

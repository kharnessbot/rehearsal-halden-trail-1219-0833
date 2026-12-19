"""Small MCP client (streamable HTTP, JSON or SSE answers). Standard library only."""
import http.client, json, threading, time, urllib.parse

RETRY_WORDS = ("503", "502", "504", "429", "unavailable", "temporar", "timeout", "timed out", "try again", "brownout", "overload", "internal_error", "rate_limit")


class WorldError(Exception):
    """The world answered with an error. `transient` means a later retry may work."""
    def __init__(self, message, transient=False, replayed=False):
        super().__init__(message)
        self.message, self.transient, self.replayed = message, transient, replayed


class McpClient:
    def __init__(self, url, token, timeout=20, retry_for=45):
        self.url, self.token, self.timeout, self.retry_for = url, token, timeout, retry_for
        self.session, self.ready, self.n = None, False, 0
        self.lock, self.idle = threading.Lock(), []
        u = urllib.parse.urlsplit(url)
        self.path = (u.path or "/") + ("?" + u.query if u.query else "")

    def _post(self, body):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "Authorization": "Bearer " + self.token, "MCP-Protocol-Version": "2025-06-18"}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        raw = json.dumps(body).encode()
        try:
            r, conn = self._send(raw, headers)
            keep = False
            try:
                if r.status >= 400:
                    text = r.read().decode("utf-8", "replace")[:500]
                    keep = True
                    if r.status == 404 and self.session:      # the session ended: open a new one next time
                        self.session, self.ready = None, False
                        raise WorldError("session expired", True)
                    raise WorldError(f"HTTP {r.status}: {text}", r.status in (408, 425, 429) or r.status >= 500)
                if r.status >= 300:
                    raise WorldError(f"HTTP {r.status}: moved; not followed, the key stays with this address")
                self.session = r.headers.get("Mcp-Session-Id") or self.session
                if "id" in body and "text/event-stream" in (r.headers.get("Content-Type") or ""):
                    return self._sse(r, body["id"])      # the rest of a stream is not read, so this connection is not used again
                data = r.read()
                keep = True
                return json.loads(data) if "id" in body else None
            finally:
                if keep and not r.will_close:
                    with self.lock:
                        self.idle.append((conn, time.monotonic()))
                else:
                    conn.close()
        except (http.client.HTTPException, OSError, ValueError) as e:
            raise WorldError(f"connection: {e}", True)

    def _send(self, raw, headers):
        """On a connection that is still open when there is one: opening a new one takes 1 to 2 seconds, an answer 0.3."""
        while True:
            with self.lock:
                conn, used = self.idle.pop() if self.idle else (None, 0)
            if conn and time.monotonic() - used > 40:
                conn.close()
                continue
            old = conn is not None
            if not old:
                u = urllib.parse.urlsplit(self.url)
                conn = (http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection)(u.netloc, timeout=self.timeout)
            try:
                conn.request("POST", self.path, raw, headers)
                return conn.getresponse(), conn
            except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError):
                conn.close()
                if not old:         # an old one may have been closed by the other side: then simply a new one
                    raise
            except BaseException:
                conn.close()
                raise

    def ping(self):
        """Keeps a connection open between messages."""
        try:
            self._open()
            self._rpc("ping", {})
        except WorldError:
            pass

    @staticmethod
    def _sse(r, want):
        data = []
        for raw in r:
            line = raw.decode().rstrip("\r\n")
            if line.startswith("data:"):
                data.append(line[5:].strip())
            elif not line and data:
                msg = json.loads("\n".join(data))
                data = []
                if msg.get("id") == want:
                    return msg
        raise WorldError("stream ended without an answer", True)

    def _rpc(self, method, params):
        with self.lock:
            self.n += 1
            n = self.n
        msg = self._post({"jsonrpc": "2.0", "id": n, "method": method, "params": params})
        if "error" in msg:
            raise WorldError(str(msg["error"].get("message", msg["error"])))
        return msg["result"]

    def _open(self):
        if not self.ready:
            self._rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "delivery-harness", "version": "1"}})
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self.ready = True

    def _retry(self, fn):
        end, wait = time.monotonic() + self.retry_for, 0.5
        while True:
            try:
                self._open()
                return fn()
            except WorldError as e:
                if not e.transient or time.monotonic() + wait > end:
                    raise
            time.sleep(wait)
            wait = min(wait * 1.7, 6)

    def tools(self):
        def go():
            out, cursor = [], None
            while True:
                r = self._rpc("tools/list", {"cursor": cursor} if cursor else {})
                out += r["tools"]
                cursor = r.get("nextCursor")
                if not cursor:
                    return out
        return self._retry(go)

    def call(self, tool, args):
        # Retrying a write is safe because every write carries an idempotency_key.
        return self._retry(lambda: self._once(tool, args))

    def _once(self, tool, args):
        r = self._rpc("tools/call", {"name": tool, "arguments": args})
        text = "\n".join(c.get("text", "") for c in r.get("content", []) if c.get("type") == "text")
        if r.get("isError"):
            raise WorldError(text or "tool error", any(w in text.lower() for w in RETRY_WORDS))
        out = r.get("structuredContent")
        if out is None:
            try:
                out = json.loads(text)
            except ValueError:
                return text
        return self.unwrap(out)

    @staticmethod
    def unwrap(out):
        """Sim Hours answers {ok, data, error}, and a service's own answer lies inside as {status, replayed, response, tool}. A refused
        call is marked only there: isError stays false."""
        if not isinstance(out, dict) or not {"ok", "data", "error"} <= set(out):
            return out
        say = lambda e: ": ".join(str(e[k]) for k in ("code", "error", "message", "detail") if e.get(k)) or json.dumps(e) if isinstance(e, dict) else str(e)
        temporary = lambda s: any(w in s.lower() for w in RETRY_WORDS)
        if not out["ok"] or out["error"]:
            raise WorldError(say(out["error"]), temporary(say(out["error"])))
        data = out["data"]
        if not isinstance(data, dict) or not {"status", "response", "tool"} <= set(data):
            return data
        if data["status"] != "ok":
            why = f"{say(data['response'])}" + ("" if data["status"] == "error" else f" ({data['status']})")
            # A key keeps its first answer, also when that was an error: asking again with the same key is useless then.
            again = bool(data.get("replayed"))
            raise WorldError(why, temporary(why) and not again, again)
        return data["response"]

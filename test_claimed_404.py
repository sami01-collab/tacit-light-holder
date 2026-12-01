#!/usr/bin/env python3
"""Stub-test the claimed-404 grace (1 Dec 2026 fix).

Stub coordinator on one port with modes set via POST /__set {"mode": ...}:
  ok       -> 200 {state: waiting, ahead: 300, poll_seconds: 3}
  claim    -> 200 {state: claim, ahead: 0, poll_seconds: 3}
  dead404  -> 404 on /slot (coordinator gave the place away)

Test (CLAIMED_404_GRACE=20 in the holder's env):
  1. holder joins (join count 1), status waiting.
  2. stub flips to claim -> holder auto-claims, status claimed,
     token.json saved.
  3. stub flips to dead404, wait 10s (inside the 20s grace):
     EXPECT: no rejoin (join count still 1), token.json UNCHANGED,
     status still claimed. This is the bug that cost Ethan, Noah and
     Kenji their turns: the old code deleted the token and rejoined
     on the first 404 after a claim.
  4. keep 404ing past the 20s grace:
     EXPECT: holder rejoins (join count 2), token.json REPLACED with
     the new token, status waiting again. Proves the rejoin path
     still works and the grace cannot stall forever.
  5. also proves token.json is never deleted before a fresh join
     succeeds: at every check the file exists and holds a valid token.

Usage: python3 test_claimed_404.py
Exit 0 = PASS, 1 = FAIL. Runs ~60s. Nothing touches a live queue.
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API_PORT = 18711
STATUS_PORT = 18098
DATA_DIR = "/tmp/holder-claimed404-test"
HOLDER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "holder.py")
GRACE = 20

mode = {"current": "ok"}
stats = {"joins": 0}
stats_lock = threading.Lock()


def make_handler():
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            ln = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(ln) if ln else b"{}"
            if self.path == "/__set":
                mode["current"] = json.loads(raw or b"{}").get(
                    "mode", mode["current"])
                self._send(200, {"mode": mode["current"]})
                return
            if self.path.endswith("/join"):
                with stats_lock:
                    stats["joins"] += 1
                    n = stats["joins"]
                self._send(200, {"token": "stub-token-%d" % n,
                                 "poll_seconds": 3, "state": "waiting",
                                 "ahead": 300, "queue": 301})
                return
            if self.path.endswith("/claim"):
                self._send(200, {"ok": True})
                return
            self._send(404, {"error": "not found"})

        def do_GET(self):
            if self.path.endswith("/slot"):
                if mode["current"] == "dead404":
                    self._send(404, {"error": "place gone"})
                    return
                if mode["current"] == "claim":
                    self._send(200, {"state": "claim", "ahead": 0,
                                     "queue": 301, "poll_seconds": 3})
                    return
                self._send(200, {"state": "waiting", "ahead": 300,
                                 "queue": 301, "poll_seconds": 3})
                return
            self._send(404, {"error": "not found"})

    return H


def http_json(url, data=None, timeout=10):
    req = urllib.request.Request(url)
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, data=body, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {}
    except Exception as e:
        return 0, {"error": str(e)}


def set_mode(m):
    s, _ = http_json("http://127.0.0.1:%d/__set" % API_PORT, {"mode": m})
    assert s == 200, "could not set stub mode %s" % m


def holder_status(timeout=30):
    t0 = time.time()
    while time.time() - t0 < timeout:
        s, j = http_json("http://127.0.0.1:%d/" % STATUS_PORT, timeout=5)
        if s == 200:
            return j
        time.sleep(1)
    raise RuntimeError("holder status endpoint never answered")


def wait_state(want, timeout=30):
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = holder_status()
        if st.get("state") == want:
            return st
        time.sleep(1)
    raise RuntimeError("holder never reached state %r (last: %s)"
                       % (want, holder_status()))


def read_token():
    with open(os.path.join(DATA_DIR, "token.json")) as f:
        return json.load(f).get("token")


def main():
    shutil.rmtree(DATA_DIR, ignore_errors=True)
    os.makedirs(DATA_DIR, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", API_PORT), make_handler())
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    env = dict(os.environ)
    env.update({
        "API": "http://127.0.0.1:%d/api/c" % API_PORT,
        "NAME": "TestKenji",
        "HANDLE": "0x0000000000000000000000000000000000000000",
        "PORT": str(STATUS_PORT),
        "DATA_DIR": DATA_DIR,
        "CLAIMED_404_GRACE": str(GRACE),
    })
    proc = subprocess.Popen([sys.executable, HOLDER], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True)
    failed = []
    try:
        wait_state("waiting", 30)
        print("joined, status waiting (joins=%d)" % stats["joins"])
        set_mode("claim")
        st = wait_state("claimed", 30)
        assert st.get("claimed_at"), "claimed but no claimed_at"
        token1 = read_token()
        print("claimed, token saved: %s (joins=%d)"
              % (token1, stats["joins"]))
        assert stats["joins"] == 1, "expected 1 join, got %d" % stats["joins"]

        set_mode("dead404")
        time.sleep(10)  # inside the 20s grace
        if stats["joins"] != 1:
            failed.append("rejoined inside grace (joins=%d, want 1)"
                          % stats["joins"])
        if read_token() != token1:
            failed.append("token.json changed inside grace")
        st = holder_status()
        if st.get("state") != "claimed":
            failed.append("status left 'claimed' inside grace: %s"
                          % st.get("state"))
        print("inside grace (10s of 404s): joins=%d token unchanged=%s "
              "state=%s" % (stats["joins"], read_token() == token1,
                            st.get("state")))

        # Step 4: past the grace the holder must rejoin — but the stub is
        # still 404ing, so flip it back to ok the moment the rejoin
        # lands, otherwise the fresh token 404s too and it rejoins in a
        # loop (pre-existing unclaimed-404 behaviour, not this fix).
        t0 = time.time()
        while stats["joins"] < 2 and time.time() - t0 < 60:
            time.sleep(0.5)
        if stats["joins"] < 2:
            failed.append("no rejoin after sustained 404s (joins=%d, want 2)"
                          % stats["joins"])
        set_mode("ok")
        st = wait_state("waiting", 30)
        token2 = read_token()
        if stats["joins"] != 2:
            failed.append("extra rejoins after the stub recovered (joins=%d, want 2)"
                          % stats["joins"])
        if token2 == token1:
            failed.append("token.json NOT replaced after rejoin")
        print("after sustained 404s: joins=%d token replaced=%s state=%s"
              % (stats["joins"], token2 != token1, st.get("state")))
    except Exception as e:
        failed.append("test error: %s" % e)
    finally:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=10)
        except Exception:
            proc.kill()
            out, _ = proc.communicate()
        srv.shutdown()
        if failed:
            print("HOLDER LOG (tail):")
            print("\n".join((out or "").splitlines()[-25:]))
    if failed:
        print("RESULT: FAIL")
        for f in failed:
            print("  - " + f)
        return 1
    print("RESULT: PASS — 404-while-claimed keeps the token, "
          "sustained 404s still rejoin")
    return 0


if __name__ == "__main__":
    sys.exit(main())

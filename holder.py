"""TacitFi Praxis queue holder (Kenji) — lightweight, no browser.

The queue is plain HTTP polling, not a browser session (verified from the
official client source, tacit.finance/praxis/browser/flow.js + beat.js):
  POST {API}/join  {name, handle}  -> {token, poll_seconds, state, ahead}
  GET  {API}/slot  X-Ceremony-Token: <token>  every poll_seconds (~10s)
       — TWO staggered heartbeat threads, because one slow reply must
       never silence the holder for ~60s (the queue drops a place after
       ~60s of silence; on Cloady a single /slot reply takes 6-27s,
       one took ~45s and cost Kenji his spot on 29 Nov)
  v2 (30 Nov): on ANY failed poll, an immediate retry storm — a fresh
       attempt every ~2s for up to ~50s, alternating the HTTPS proxy and
       the direct coordinator (plain HTTP, no TLS to break), each attempt
       capped at 8s. A transient TLS/proxy break must no longer stretch
       into a ~60s silence (Ethan lost his 98-ahead spot to two SSL EOF
       blips on 30 Nov 07:32 WAT). A 404 from the primary still means the
       place is gone; a 404 from the fallback never triggers a rejoin.
  POST {API}/claim when state flips to 'claim'/'active' (within 3 min;
        the slot then lasts at most 2h for the contribution step)

A place that stops polling for ~60s is given away. The token lives only in
the coordinator's memory and this process's memory, so we also save it to
token.json: if this process restarts on the same egress IP, it resumes
polling with the saved token instead of rejoining at the back. If /slot
answers 404 the place is gone and we join fresh (back of the queue).

Holding needs no browser, no WASM, ~nothing of CPU/RAM. The 16 GB RAM /
~1 GB download only matter when the turn comes and the contribution runs —
that step is Sami's, on his own machine, never here.

Env:
  API        coordinator base (default the public HTTPS proxy)
  NAME       queue name (default Kenji)
  HANDLE     wallet address shown as the handle (default Kenji's wallet)
  PORT       status HTTP port (default 10000; Cloady sets PORT itself)
  DATA_DIR   where token.json / state.json live (default alongside this file)
  DRY_RUN=1  serve the status page without joining (local testing only)
"""
import json
import os
import threading
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

API = os.environ.get("API", "https://tacit-praxis-ceremony.onrender.com/api/c")
# Fallback coordinator: the coordinator's own IP, plain HTTP — no TLS to
# break, no proxy hop. Only used inside the retry storm (v2), and only a
# 200 from it counts as a live poll; a 404 from it never triggers a rejoin.
DIRECT_API = os.environ.get("DIRECT_API", "http://143.55.45.86:53874/api/c")
NAME = os.environ.get("NAME", "Kenji")
HANDLE = os.environ.get("HANDLE", "0xC502DB42F10EdB0Ac8Ae42f6C7EB5f3Eb4dbf715")
PORT = int(os.environ.get("PORT", "10000"))
DATA_DIR = os.environ.get("DATA_DIR", os.path.dirname(os.path.abspath(__file__)))
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"

TOKEN_FILE = os.path.join(DATA_DIR, "token.json")
STATE_FILE = os.path.join(DATA_DIR, "state.json")

state = {
    "state": "starting", "position": None, "queue": None,
    "token_saved": False, "claimed_at": None,
    "updatedAt": None, "log": [],
}


def now():
    return datetime.now(timezone.utc).isoformat()


def log(s):
    line = now() + " " + s
    print(line, flush=True)
    state["log"].append(line)
    state["log"] = state["log"][-200:]
    state["updatedAt"] = now()
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f)
    except Exception:
        pass


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps(state).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def serve():
    HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


def call(method, path, token=None, body=None, timeout=15, api_base=None):
    req = urllib.request.Request((api_base or API) + path, method=method)
    if token:
        req.add_header("X-Ceremony-Token", token)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, data=data, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            j = json.loads(e.read() or b"{}")
        except Exception:
            j = {}
        return e.code, j
    except Exception as e:
        return 0, {"error": str(e)}


def save_token(token):
    try:
        with open(TOKEN_FILE, "w") as f:
            json.dump({"token": token, "saved_at": now()}, f)
        state["token_saved"] = True
    except Exception as e:
        log("could not save token: %s" % e)


def load_token():
    try:
        with open(TOKEN_FILE) as f:
            return json.load(f).get("token")
    except Exception:
        return None


def join():
    """Join fresh. Returns (token, poll_seconds, first_state) or (None, 10, err)."""
    for attempt in range(12):
        status, j = call("POST", "/join", body={"name": NAME, "handle": HANDLE})
        if status == 200 and j.get("token"):
            return j["token"], max(3, j.get("poll_seconds") or 10), j
        err = (j.get("error") or "") if isinstance(j, dict) else ""
        log("join attempt %d: HTTP %s %s" % (attempt + 1, status, err[:160]))
        if status == 429 and "already" in err.lower():
            # this IP already holds a place (old token lost) — it frees up
            # after ~60s of silence, then a fresh join works
            time.sleep(75)
            continue
        time.sleep(5 * (attempt + 1))
    return None, 10, {"error": "join failed after retries"}


def main():
    threading.Thread(target=serve, daemon=True).start()
    log("light holder starting, status on port %d, API %s" % (PORT, API))
    if DRY_RUN:
        state["state"] = "dry-run"
        log("DRY_RUN set — not joining, status server only")
        while True:
            time.sleep(3600)

    token = load_token()
    poll_seconds = 10
    if token:
        status, j = call("GET", "/slot", token=token)
        if status == 200:
            log("resumed saved token, state=%s ahead=%s" % (j.get("state"), j.get("ahead")))
            poll_seconds = max(3, j.get("poll_seconds") or 10)
        else:
            log("saved token dead (HTTP %s), joining fresh" % status)
            token = None
    if not token:
        token, poll_seconds, j = join()
        if not token:
            state["state"] = "join-failed"
            log("JOIN FAILED — will keep retrying every 60s")
            while True:
                time.sleep(60)
                token, poll_seconds, j = join()
                if token:
                    break
        save_token(token)
        log("joined as %s, ahead=%s queue=%s poll=%ss" % (
            NAME, j.get("ahead"), j.get("queue"), poll_seconds))

    session["token"] = token
    session["poll_seconds"] = poll_seconds
    threading.Thread(target=poller, args=(0,), daemon=True).start()
    threading.Thread(target=poller, args=(7,), daemon=True).start()
    while True:
        time.sleep(3600)


# Shared session state for the twin heartbeat threads.
session = {"token": None, "poll_seconds": 15, "claimed": False}
session_lock = threading.Lock()


def slot_poll(token):
    """GET /slot with a retry storm on failure. Returns (status, json).

    v2 (30 Nov): the old code waited for the next ~7s tick after any failed
    poll, so a ~60s TLS/proxy break killed the place (Ethan, 07:32 WAT 30 Nov
    — two SSL EOF blips, then a 404). Now a failed poll triggers an immediate
    storm: a fresh attempt every ~2s for up to ~50s, alternating the HTTPS
    proxy and the direct coordinator (plain HTTP, no TLS to break), each
    attempt capped at 8s so a hung handshake cannot eat the whole window.
    A 200 anywhere in the storm is a live poll. A 404 from the PRIMARY means
    the place is gone; a 404 from the fallback is only a failed attempt and
    never triggers a rejoin (the fallback might serve different state).
    If the storm exhausts, the caller falls back to the normal tick rhythm
    and the other thread keeps storming on its own ticks."""
    status, j = call("GET", "/slot", token=token, timeout=30)
    if status in (200, 404):
        return status, j
    t0 = time.time()
    log("poll failing (HTTP %s) — retry storm" % status)
    attempt = 0
    last = (status, j)
    while time.time() - t0 < 50:
        attempt += 1
        use_direct = (attempt % 2 == 1)
        s, jj = call("GET", "/slot", token=token, timeout=8,
                     api_base=DIRECT_API if use_direct else API)
        if s == 200:
            log("poll recovered after %.0fs via %s" % (
                time.time() - t0, "direct" if use_direct else "primary"))
            return s, jj
        if s == 404 and not use_direct:
            return s, jj  # primary says the place is gone
        if s == 404 and use_direct:
            log("fallback 404 (ignored for rejoin)")
        last = (s, jj)
        time.sleep(2)
    log("retry storm exhausted after %.0fs, last HTTP %s" % (
        time.time() - t0, last[0]))
    return last


def poll_once():
    """One heartbeat. Returns the poll interval to sleep afterwards."""
    with session_lock:
        token = session["token"]
        poll_seconds = session["poll_seconds"]
    status, j = slot_poll(token)
    if status == 200:
        st = j.get("state")
        state["state"] = st or "in-line"
        state["position"] = j.get("ahead")
        state["queue"] = j.get("queue")
        if st in ("claim", "active"):
            with session_lock:
                if not session["claimed"]:
                    session["claimed"] = True
                    do_claim = True
                else:
                    do_claim = False
            if do_claim:
                cs, cj = call("POST", "/claim", token=token)
                if cs == 200:
                    state["claimed_at"] = now()
                    state["state"] = "claimed"
                    log("TURN REACHED — claimed the slot, Sami has up to 2h to contribute")
                else:
                    log("claim call failed: HTTP %s %s" % (cs, str(cj)[:160]))
                    with session_lock:
                        session["claimed"] = False
        elif state["position"] is not None:
            log("poll: state=%s ahead=%s queue=%s" % (state["state"], state["position"], state["queue"]))
        return poll_seconds
    elif status == 404:
        with session_lock:
            if session["token"] != token:
                return poll_seconds  # the other thread already rejoined
            log("PLACE LOST (404) — rejoining fresh at the back")
            state["state"] = "lost"
            try:
                os.remove(TOKEN_FILE)
            except Exception:
                pass
            new_token, new_poll, jj = join()
            if new_token:
                save_token(new_token)
                session["token"] = new_token
                session["poll_seconds"] = new_poll
                session["claimed"] = False
                log("rejoined, ahead=%s queue=%s" % (jj.get("ahead"), jj.get("queue")))
                return new_poll
            state["state"] = "join-failed"
            return poll_seconds
    else:
        # 5xx / network blip — coordinator tolerates ~60s of silence,
        # just retry on the next tick; do not rejoin, do not die
        log("poll blip: HTTP %s %s" % (status, str(j)[:120]))
        return poll_seconds


def poller(offset):
    """One heartbeat thread; the two threads are staggered so a single
    slow reply can never leave the holder silent for ~60s."""
    time.sleep(offset)
    while True:
        ps = poll_once()
        time.sleep(max(3, ps // 2))


if __name__ == "__main__":
    main()

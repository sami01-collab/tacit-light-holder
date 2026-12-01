"""TacitFi Praxis queue holder (Kenji) — lightweight, no browser.

The queue is plain HTTP polling, not a browser session (verified from the
official client source, tacit.finance/praxis/browser/flow.js + beat.js):
  POST {API}/join  {name, handle}  -> {token, poll_seconds, state, ahead}
  GET  {API}/slot  X-Ceremony-Token: <token>  every poll_seconds (~10s)
       — TWO staggered heartbeat threads, because one slow reply must
       never silence the holder for ~60s (the queue drops a place after
       ~60s of silence; on Cloady a single /slot reply takes 6-27s,
       one took ~45s and cost Kenji his spot on 29 Nov)
  POST {API}/claim when state flips to 'claim'/'active' (within 3 min;
        the slot then lasts at most 2h for the contribution step)

A place that stops polling for ~60s is given away. The token lives only in
the coordinator's memory and this process's memory, so we also save it to
token.json: if this process restarts on the same egress IP, it resumes
polling with the saved token instead of rejoining at the back. If /slot
answers 404 while still waiting the place is gone and we join fresh (back
of the queue). If /slot answers 404 AFTER a claim, we do NOT throw the
slot away on one 404: the token is kept and polling continues, and we
rejoin only if 404s persist for CLAIMED_404_GRACE seconds (1 Dec 2026
fix — Ethan, Noah and Kenji each lost a claimed turn because a single 404
minutes after the claim deleted the only token copy while the slot was
still good for ~2h). token.json is never deleted before a fresh join has
succeeded; a new token overwrites it only on success.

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


def call(method, path, token=None, body=None, timeout=15):
    req = urllib.request.Request(API + path, method=method)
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
session = {"token": None, "poll_seconds": 15, "claimed": False,
           "claimed_404_since": None}

# After a claim, a single 404 must not throw the slot away (see the
# module docstring): rejoin only if 404s persist for this long. 300s is
# well inside the slot's ~2h life, covers the observed coordinator blips
# (the 29 Nov outage was ~66s of silence, the 30 Nov one ~5 min of 502s),
# and costs only a few queue spots on a genuinely dead slot. Env override
# exists so the stub test can use a short grace (CLAIMED_404_GRACE=20).
CLAIMED_404_GRACE = int(os.environ.get("CLAIMED_404_GRACE", "300"))
session_lock = threading.Lock()


def poll_once():
    """One heartbeat. Returns the poll interval to sleep afterwards."""
    with session_lock:
        token = session["token"]
        poll_seconds = session["poll_seconds"]
    status, j = call("GET", "/slot", token=token, timeout=30)
    if status == 200:
        with session_lock:
            # A live poll clears any claimed-404 grace countdown.
            session["claimed_404_since"] = None
        state.pop("claimed_404s", None)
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
            if session.get("claimed"):
                # Claimed slot: one 404 must NOT delete the token and
                # rejoin (1 Dec 2026 — that threw away three claimed
                # turns). Keep polling with the same token; rejoin only
                # if 404s persist for CLAIMED_404_GRACE seconds.
                since = session.get("claimed_404_since")
                if since is None:
                    session["claimed_404_since"] = time.time()
                    state["claimed_404s"] = 1
                    log("404 while CLAIMED — keeping token, grace %ds "
                        "(slot good ~2h)" % CLAIMED_404_GRACE)
                    return poll_seconds
                state["claimed_404s"] = state.get("claimed_404s", 0) + 1
                if time.time() - since < CLAIMED_404_GRACE:
                    log("404 while CLAIMED persists %.0fs/%ds — keeping "
                        "token" % (time.time() - since, CLAIMED_404_GRACE))
                    return poll_seconds
                log("404 while CLAIMED sustained %.0fs — place really "
                    "gone, rejoining" % (time.time() - since))
                session["claimed_404_since"] = None
                state.pop("claimed_404s", None)
            # Rejoin path (waiting, or claimed with sustained 404s).
            # token.json is NOT deleted first: save_token() overwrites it
            # only after a fresh join succeeds, so a failed join (or a
            # restart mid-rejoin) can still resume with the old token.
            log("PLACE LOST (404) — rejoining fresh at the back")
            state["state"] = "lost"
            new_token, new_poll, jj = join()
            if new_token:
                save_token(new_token)
                session["token"] = new_token
                session["poll_seconds"] = new_poll
                session["claimed"] = False
                session["claimed_404_since"] = None
                state.pop("claimed_404s", None)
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

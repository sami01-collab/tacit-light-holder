# tacit-light-holder

Holds a place in the TacitFi Praxis ceremony queue with plain HTTP polling —
no browser, no WASM, almost no CPU or RAM.

The queue protocol (from the official client at `tacit.finance/praxis/`):

- `POST /join` with `{name, handle}` returns a token and `poll_seconds`
- `GET /slot` with `X-Ceremony-Token` every `poll_seconds` (~10s) keeps the place
- a place that stops polling for ~60s is given to the next person
- when the state flips to `claim`/`active`, `POST /claim` takes the slot
  (3-minute window; the slot then lasts at most 2h for the contribution)

The holder saves its token to `token.json`, so a process restart on the same
egress IP resumes polling with the same token instead of rejoining at the
back. If `/slot` answers 404 the place is gone and it joins fresh.

Polling runs on TWO staggered heartbeat threads (29 Nov fix): on Cloady a
single `/slot` reply takes 6–27s, so one thread only checks in every
25–40s and a single ~45s stall cost Kenji his spot (60s of silence loses
the place). Two threads keep a successful check-in landing every ~10s
even when one reply stalls. The claim and any rejoin are guarded so only
one thread does them.

The 16 GB RAM / ~1 GB download only matter when the turn comes and the
contribution itself runs — that step happens on the holder's own machine,
never here. This service only holds the queue and shouts when the turn comes.

Status: `GET /` on `$PORT` returns JSON
`{state, position, queue, token_saved, claimed_at, updatedAt}`.

Run locally (dry run, no join): `DRY_RUN=1 PORT=10000 python holder.py`
Run for real: `python holder.py`

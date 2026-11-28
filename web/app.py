"""Landed — the web layer.

Deliberately thin. It serves one page, answers one data request, hands
back the Excel model, and says whether the database is healthy. Every
figure it returns was computed by `engine/`, which knows nothing about
HTTP and is tested on its own; this file only decides what reaches the
screen.

What used to be here was the S&OP Insight demo shell: twenty views over
a scratch DuckDB, no tenancy, sample data baked in. It was the right
thing for a tool that analysed a file someone handed it, and the wrong
thing for a product with customers, so it has gone rather than been
adapted. The engine it drove came across untouched.
"""

from __future__ import annotations

import io
import pathlib
import tempfile

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               RedirectResponse, Response)
from fastapi.staticfiles import StaticFiles

from engine.supabase_auth import AuthError, Claims, Verifier
from web import api, session

__version__ = "0.4.0"

STATIC = pathlib.Path(__file__).parent / "static"

_verifier: Verifier | None = None
_auth: session.Auth | None = None


def auth() -> session.Auth:
    """The Auth client, built on first use from the environment."""
    global _auth
    if _auth is None:
        import os

        _auth = session.Auth(os.environ.get("SUPABASE_URL", ""),
                             session.public_key())
    return _auth


def verifier() -> Verifier:
    global _verifier
    if _verifier is None:
        import os

        _verifier = Verifier(os.environ.get("SUPABASE_URL", ""),
                             session.public_key())
    return _verifier


def base_url(request: Request) -> str:
    """The address this deployment is reachable at, from outside.

    Needed because a confirmation link has to be built before the
    browser that will follow it exists. Taken from configuration first,
    then Render's own variable, and only then from the request -- which
    behind a proxy reports http even when the world speaks to it over
    https, and a redirect_to that does not match the allow-list exactly
    is discarded without a word.
    """
    import os

    for name in ("LANDED_BASE_URL", "RENDER_EXTERNAL_URL"):
        if os.environ.get(name):
            return os.environ[name].rstrip("/")
    url = str(request.base_url).rstrip("/")
    if url.startswith("http://") and "localhost" not in url \
            and "127.0.0.1" not in url:
        url = "https://" + url[len("http://"):]
    return url


def who(request: Request) -> Claims | None:
    """The signed-in user, or None. Never raises.

    Used by routes that behave differently for a visitor rather than
    refusing them -- the page itself, mainly, which has to render a
    sign-in screen rather than a 401 nobody can read.
    """
    token = request.cookies.get(session.ACCESS)
    if not token:
        return None
    try:
        return verifier().verify(token)
    except AuthError:
        return None


def require(request: Request) -> Claims:
    """The signed-in user, or 401.

    Every route that touches tenant data depends on this. Note what it
    returns: claims proven against the project's signing keys, not a
    user id read out of a cookie. The difference is whether a request
    can choose whose data it sees.
    """
    claims = who(request)
    if claims is None:
        raise HTTPException(status_code=401, detail="sign in")
    return claims

app = FastAPI(title="Landed", version=__version__, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


# Paths that never need a session, so never spend a round trip looking.
# /health in particular is polled by the platform every few seconds.
NO_SESSION = ("/health", "/static", "/favicon.ico", "/auth/")


@app.middleware("http")
async def keep_the_session_alive(request: Request, call_next):
    """Renew the access token before it expires, using the refresh cookie.

    Supabase access tokens last an hour. Auth.refresh and REFRESH_WITHIN
    were both written and neither was ever called, so an hour into any
    session every request started failing: the access cookie was there,
    the verifier rejected it as expired, `who` returned None and
    `require` raised 401. The refresh cookie sat beside it, valid for
    thirty days, unused. What a person saw was the application going
    dead while they were working in it.

    Before the route, not after. By the time a handler has run it has
    already returned its 401, and refreshing then would fix the request
    after the one that failed.

    No endless loop: a refresh that Supabase rejects clears both
    cookies, so the next request arrives as a visitor and gets the
    sign-in screen. There is nothing left to retry with, which is a
    better guard than a counter because it cannot be got wrong.
    """
    if request.url.path.startswith(NO_SESSION):
        return await call_next(request)

    refresh = request.cookies.get(session.REFRESH)
    renewed = None
    failed = False

    # What the verifier makes of the token it has, which is the only
    # opinion about expiry worth holding: it is checked against the
    # project's signing keys. None means there is nothing usable.
    claims = who(request)
    if refresh and session.needs_refresh(
            claims.expires_at if claims else None):
        try:
            renewed = auth().refresh(refresh)
        except Exception:                                # noqa: BLE001
            # Rejected, expired, or Supabase unreachable. Either way
            # this session cannot be renewed; clear it rather than
            # leaving a cookie that will be retried on every request.
            failed = True

    if renewed:
        # The route is about to read the cookie header, so it has to see
        # the new token. Rewritten in the scope rather than handed down
        # some other way, so every existing reader -- `who`, `require`,
        # the ones that pass the token to Supabase -- picks it up
        # without knowing a refresh happened.
        _swap_access_cookie(request, renewed.access)

    response = await call_next(request)

    if renewed:
        session.set_session(response, renewed)
    elif failed:
        session.clear_session(response)
    return response


def _swap_access_cookie(request: Request, access: str) -> None:
    """Put the renewed token where the rest of the request will find it."""
    jar = dict(request.cookies)
    jar[session.ACCESS] = access
    cookie = "; ".join(f"{k}={v}" for k, v in jar.items())
    headers = [(k, v) for k, v in request.scope["headers"]
               if k != b"cookie"]
    headers.append((b"cookie", cookie.encode("latin-1")))
    request.scope["headers"] = headers
    # Starlette caches the parsed jar on first access, so the cached
    # copy has to go with it or the route reads the old token.
    request._cookies = jar


@app.get("/health")
def health() -> dict:
    """Is the process up? Nothing more.

    Separate from the database check on purpose: when Postgres is
    unreachable you still want this to answer, so the platform keeps the
    instance alive long enough for you to read why.
    """
    return {"status": "ok", "version": __version__}


# What a monitor should look at every few minutes.
#
# Each reading is (name, sql, the figure above which somebody
# should look, what it means). The sentence matters as much as the
# number: an alert that fires with no idea what to do about it is
# an alert somebody silences.
#
# Module level rather than inside the handler, so docs/RUNBOOK.md
# can be checked against it. The runbook has a row per reading
# saying what to do, written by hand, and nothing but that check
# holds the two together -- a reading renamed here and not there
# sends somebody at two in the morning to a table entry that is
# not in the document.
BOOK_PROBES: tuple[tuple[str, str, int | None, str], ...] = (
    ("migrations_applied",
     "select count(*) from public.schema_migrations", None,
     "How far the schema has been taken. A deploy that did not run "
     "its migrations shows up here before it shows up as a missing "
     "column on somebody's screen."),
    ("approvals_waiting",
     "select count(*) from public.approvals where state = 'waiting'",
     25,
     "Held actions nobody has decided. A queue that grows means the "
     "threshold is too low or the approvers have stopped looking, "
     "and both end with people working around it."),
    ("approvals_stale",
     "select count(*) from public.approvals where state = 'waiting'"
     "   and requested_at < now() - interval '3 days'", 1,
     "A held action waiting three days. Somebody is blocked and has "
     "probably stopped waiting."),
    ("stocktakes_open",
     "select count(*) from public.stocktakes where status = 'open'"
     "   and opened_at < now() - interval '2 days'", 1,
     "A count left open. Nothing it holds has reached the stock "
     "figure, so the shelf and the book have been disagreeing since "
     "it started."),
    ("provisional_costs",
     "select count(*) from public.item_cost where provisional", 50,
     "Items whose landed cost will move when a shipment's charges "
     "are entered. Every margin on them is a guess."),
    ("negative_shelves",
     "select count(*) from (select item_id, location_id"
     "   from public.stock_movement group by item_id, location_id"
     "  having sum(qty) < 0) s", 1,
     "A shelf below zero. Always a missing receipt somewhere, and "
     "every figure derived from that line is wrong until it is "
     "found."),
    ("unbilled_sales",
     "select count(*) from public.sold_not_invoiced", 40,
     "Stock that left with no invoice behind it in the last 120 "
     "days. Some of it is samples; the rest is revenue nobody "
     "billed."),
    ("sign_ins_refused_today",
     "select count(*) from public.sign_ins where not ok"
     "   and at > now() - interval '1 day'", 20,
     "Refused sign-ins. A handful is people mistyping; twenty "
     "against one address is somebody guessing."),
)


@app.get("/health/book")
def health_book(response: Response) -> dict:
    """Is the book in a state somebody should be told about?

    /health says the process is up. /health/supabase says the
    database is reachable and its policies are on. Neither says
    anything about the failures that do not page anybody: nothing
    is down, every request returns 200, and a figure has been
    quietly wrong since Tuesday.

    `watch` names the readings that have crossed their line. A
    monitor can alert on it being non-empty and read the rest when
    somebody opens it.

    Read as the service role, because a monitor has no session and
    the question is about every organisation rather than one.
    Nothing here is a row of anybody's data -- they are counts,
    which is what makes it safe to answer without one.
    """
    from engine.db.supabase import NotConfigured, database

    try:
        db = database()
    except NotConfigured as exc:
        response.status_code = 503
        return {"ok": False, "configured": False, "detail": str(exc)}

    out: dict = {"ok": True, "configured": True,
                 "version": __version__, "watch": [], "readings": {}}
    try:
        with db.as_service() as conn:
            for name, sql, limit, why in BOOK_PROBES:
                try:
                    # Each in its own savepoint.
                    #
                    # Without it the first probe that fails aborts
                    # the transaction and every one after it comes
                    # back "current transaction is aborted" -- so
                    # an endpoint whose whole purpose is to keep
                    # reporting when something is wrong went silent
                    # on all eight readings because one table was
                    # missing. Which is the failure it exists to
                    # catch, happening to it.
                    with conn.transaction():
                        got = conn.execute(sql).fetchone()[0]
                except Exception as exc:            # noqa: BLE001
                    out["readings"][name] = {
                        "value": None,
                        "note": f"could not be read: "
                                f"{str(exc).splitlines()[0][:120]}"}
                    continue
                reading = {"value": int(got), "means": why}
                if limit is not None:
                    reading["look_above"] = limit
                    if got >= limit:
                        out["watch"].append(name)
                out["readings"][name] = reading
    except Exception as exc:                        # noqa: BLE001
        from engine.db.supabase import redact

        response.status_code = 503
        return {"ok": False, "configured": True,
                "detail": redact(str(exc))[:200]}

    # 200 either way. A reading over its line is something to look
    # at, not an outage, and a monitor that restarts the process
    # because a stocktake was left open is worse than no monitor.
    return out


@app.get("/health/supabase")
def health_supabase(response: Response) -> dict:
    """Is the database reachable, and are its policies actually on?

    The second half is the one worth having. A Postgres with row-level
    security switched off answers every ordinary health check perfectly
    while serving every tenant's rows to anyone who asks, so this probe
    reads a protected table as a user who belongs to no organisation and
    expects to be told nothing.

    Returns 503 when either half fails, so a platform health check and a
    person reading the JSON reach the same conclusion.
    """
    from engine.db.supabase import NotConfigured, database

    try:
        db = database()
    except NotConfigured as exc:
        response.status_code = 503
        return {"ok": False, "configured": False, "detail": str(exc)}

    report = db.check().as_dict()
    report["configured"] = True
    if db.config.warnings:
        report["warnings"] = db.config.warnings
    if not report["ok"]:
        response.status_code = 503
    return report


@app.get("/health/auth")
def health_auth() -> dict:
    """Is sign-in switched on, and if not, what exactly is missing?

    This endpoint exists because of the shape of the failure it reports.
    With no anon key the app does not break -- it quietly drops the gate
    and serves sample data, which looks identical to a build where the
    login was never written. Naming the missing variable turns twenty
    minutes of wondering into one request.

    It reports which variables are set, never their values.
    """
    import os

    url = os.environ.get("SUPABASE_URL", "")
    key = session.public_key()
    missing = []
    if not url:
        missing.append("SUPABASE_URL")
    if not key:
        # Named with the current key first. Supabase is retiring the anon
        # key in favour of the publishable one, and a project created
        # now has only the latter -- so telling someone to go and find
        # an anon key sends them looking for something that is not there.
        missing.append("SUPABASE_PUBLISHABLE_KEY (or SUPABASE_ANON_KEY)")
    return {
        "sign_in_enabled": not missing,
        "missing": missing,
        "project": url or None,
        "detail": (
            "Sign-in is on."
            if not missing
            else "Sign-in is off, so the app is open and showing sample "
                 f"data. Set {' and '.join(missing)} in the environment "
                 "and redeploy."
        ),
        "version": __version__,
    }


@app.get("/api/config")
def config() -> dict:
    """What the page needs to know before it renders. No secrets."""
    import os

    return {
        "auth_configured": bool(os.environ.get("SUPABASE_URL")
                                and session.public_key()),
        "version": __version__,
    }


@app.post("/auth/sign-in")
async def sign_in(request: Request) -> JSONResponse:
    body = await request.json()
    a = auth()
    if not a.configured:
        return JSONResponse({"error": "auth is not configured"}, 503)
    try:
        tokens = a.sign_in(str(body.get("email", "")).strip(),
                           str(body.get("password", "")))
    except session.SignInFailed:
        # One message for every cause. Telling the person which half was
        # wrong tells anyone who asks whether an email has an account.
        #
        # The refusal is still recorded, for the same reason a bank
        # records a wrong PIN: six of them against one email in a
        # minute is the thing a review is looking for, and it leaves
        # no trace anywhere else.
        _note_sign_in(request, str(body.get("email", "")).strip(),
                      ok=False)
        return JSONResponse({"error": "That email and password do not match."},
                            401)
    r = JSONResponse({"ok": True})
    session.set_session(r, tokens)
    _note_sign_in(request, str(body.get("email", "")).strip(), ok=True,
                  access=tokens.access)
    return r


def _roughly(request: Request) -> str | None:
    """Where from, to about a neighbourhood.

    The last octet of an IPv4 address and everything past the
    network part of an IPv6 one are dropped. Enough to notice two
    cities in the same hour, not enough to be a location history of
    somebody's week -- and a sign-in log is worth little to an
    attacker while a detailed one is worth rather more.

    The forwarded header is taken only in front of a proxy that sets
    it, and its first entry, which is the client. Behind no proxy it
    is whatever the caller sent, so it is not trusted for anything
    but this.
    """
    raw = (request.headers.get("x-forwarded-for") or "").split(",")[0]
    raw = raw.strip() or (request.client.host if request.client else "")
    if not raw:
        return None
    if ":" in raw:                      # IPv6
        parts = raw.split(":")[:4]
        return ":".join(parts) + "::/64"
    bits = raw.split(".")
    if len(bits) == 4:
        return ".".join(bits[:3]) + ".0/24"
    return None


def _note_sign_in(request: Request, email: str, *, ok: bool,
                  access: str = "") -> None:
    """Record it, and never let recording it stop somebody signing in.

    A log that can refuse a sign-in is a log that locks the business
    out of its own product the first time the table is unreachable.
    Every failure here is swallowed on purpose.
    """
    if not email:
        return
    try:
        from engine.db.supabase import database
        from engine.supabase_auth import Claims  # noqa: F401

        who = None
        if access:
            who = verifier().verify(access).user_id
        if who is None:
            # A refused attempt has no verified user. The email is
            # worth keeping and is all there is; the row is written
            # by the service role because nobody is signed in.
            return
        with database().as_user(who) as conn:
            org = conn.execute(
                "select id from public.organisations"
                " order by created_at limit 1").fetchone()
            conn.execute(
                "insert into public.sign_ins (org_id, user_id, email,"
                " from_rough, ok) values (%s, %s, %s, %s, %s)",
                (org[0] if org else None, who, email,
                 _roughly(request), ok))
    except Exception:
        # Deliberately silent. See the docstring.
        pass


@app.post("/auth/sign-up")
async def sign_up(request: Request) -> JSONResponse:
    body = await request.json()
    a = auth()
    if not a.configured:
        return JSONResponse({"error": "auth is not configured"}, 503)
    password = str(body.get("password", ""))
    if len(password) < 10:
        # Checked here as well as at Supabase so the person is told
        # before the round trip, in the same words either way.
        return JSONResponse(
            {"error": "Use at least 10 characters."}, 400)
    try:
        tokens = a.sign_up(str(body.get("email", "")).strip(), password,
                           redirect_to=f"{base_url(request)}/auth/landing")
    except session.SignInFailed:
        return JSONResponse({"error": "That did not work. Try another email."},
                            400)
    if tokens is None:
        return JSONResponse({"ok": True, "confirm": True})
    r = JSONResponse({"ok": True, "confirm": False})
    session.set_session(r, tokens)
    return r


# The types Supabase sends on a confirmation link. Pinned rather than
# passed through: this value goes straight to the Auth server, and an
# allow-list is cheaper than reasoning about what else it would accept.
CONFIRM_TYPES = {"signup", "email", "magiclink", "recovery", "invite",
                 "email_change"}


@app.get("/auth/confirm")
def confirm(request: Request) -> Response:
    """The link in a confirmation email lands here.

    Redeemed server-side, so the session arrives as a cookie and no
    token is ever in a URL. On success the person is simply signed in
    and sent to the app -- there is no reason to make somebody who has
    just proved they own the address type their password again.
    """
    token_hash = request.query_params.get("token_hash", "")
    kind = request.query_params.get("type", "signup")
    if not token_hash or kind not in CONFIRM_TYPES:
        return RedirectResponse("/sign-in?problem=link", status_code=303)

    try:
        tokens = auth().verify_otp(token_hash, kind)
    except session.SignInFailed:
        # Almost always an expired or already-used link. Say which,
        # rather than "invalid", because the two have different fixes
        # and the person can act on one of them.
        return RedirectResponse("/sign-in?problem=expired", status_code=303)

    r = RedirectResponse("/", status_code=303)
    session.set_session(r, tokens)
    return r


@app.get("/auth/landing", response_class=HTMLResponse)
def landing() -> FileResponse:
    """Where Supabase's own confirmation link comes back to.

    The built-in email template cannot be edited without custom SMTP,
    so the link goes to Supabase, which verifies the token and then
    redirects here with the session in the URL fragment. This page
    hands those tokens to the server and removes them from the address
    bar. It is the lesser of the two routes -- /auth/confirm never puts
    a token in a URL at all -- and it is the one that works on a
    project using the default template.
    """
    return FileResponse(STATIC / "landing.html")


@app.post("/auth/session")
async def adopt_session(request: Request) -> JSONResponse:
    """Take tokens from the landing page and turn them into a cookie.

    Every token is verified before anything is set. This endpoint is
    public and accepts a token from whoever posts one, so trusting it
    would mean anybody could hand it a string and be issued a session
    cookie for whichever user they named. The signature is the only
    thing that makes the claim worth anything, and it is checked here
    exactly as it is checked on every other request.
    """
    body = await request.json()
    access = str(body.get("access_token", ""))
    refresh = str(body.get("refresh_token", ""))
    try:
        claims = verifier().verify(access)
    except AuthError:
        return JSONResponse({"error": "that link did not work"}, 401)

    r = JSONResponse({"ok": True})
    session.set_session(
        r, session.Tokens(access, refresh, max(claims.seconds_left, 60)))
    return r


@app.post("/auth/sign-out")
def sign_out(request: Request) -> JSONResponse:
    token = request.cookies.get(session.ACCESS)
    if token:
        auth().sign_out(token)
    r = JSONResponse({"ok": True})
    session.clear_session(r)
    return r


@app.get("/api/me")
def me(request: Request) -> JSONResponse:
    """Who is signed in, and do they have an organisation yet?

    The second half decides which screen the browser shows next, so it
    is answered here rather than inferred from an empty data response --
    a new account and a broken query would otherwise look the same.
    """
    claims = who(request)
    if claims is None:
        return JSONResponse({"signed_in": False})
    orgs = []
    try:
        from engine.db.supabase import NotConfigured, database

        with database().as_user(claims.user_id) as conn:
            # The role comes back with the organisation because the two
            # answer one question: whose business is this, and what am
            # I allowed to do in it. A person who cannot receive stock
            # should be able to see why from the chrome rather than
            # from a button that does nothing.
            orgs = [
                {"id": str(i), "name": n, "role": r}
                for i, n, r in conn.execute(
                    "select o.id, o.name, m.role"
                    "  from public.organisations o"
                    "  join public.memberships m on m.org_id = o.id"
                    " where m.user_id = %s and m.status = 'active'"
                    " order by o.name", (claims.user_id,)
                ).fetchall()
            ]
    except NotConfigured:
        pass
    except Exception:
        # A database that is down must not look like a signed-out user,
        # or the page bounces them to the login screen for a fault that
        # has nothing to do with their session.
        return JSONResponse(
            {"signed_in": True, "email": claims.email, "organisations": None,
             "detail": "the database is unreachable"})
    # Suspended, or simply new?
    #
    # Both look identical from here -- no active membership, so no
    # organisation -- and they need opposite screens. Somebody whose
    # access was withdrawn was shown the "name your business" card,
    # which is a product telling a dismissed employee to start a
    # company. Asked separately, without status, so the one query
    # that can tell them apart is the one that does.
    suspended = False
    if not orgs:
        try:
            from engine.db.supabase import database

            with database().as_user(claims.user_id) as conn:
                suspended = conn.execute(
                    "select exists (select 1 from public.memberships"
                    " where user_id = %s and status = 'suspended')",
                    (claims.user_id,)).fetchone()[0]
        except Exception:
            pass

    # The id as well as the email. The screen needs it to say "this
    # one is mine" without the browser having to guess which
    # membership row is the signed-in person's.
    out = {"signed_in": True, "email": claims.email,
           "user_id": claims.user_id, "organisations": orgs}
    if suspended:
        out["suspended"] = True
        out["note"] = (
            "Your access to this business has been withdrawn. Ask an "
            "owner if you think that is a mistake.")
    return JSONResponse(out)


@app.post("/api/organisation")
async def create_organisation(request: Request,
                              claims: Claims = Depends(require)) -> JSONResponse:
    """Start an organisation. The creator becomes its owner.

    The membership is not written here: a trigger in migration 0001 does
    it, inside the same transaction as the insert. Doing it in two
    statements from the application would leave an organisation with no
    members whenever the second one failed, and the owner locked out of
    the thing they just made.
    """
    body = await request.json()
    name = str(body.get("name", "")).strip()
    if not name:
        return JSONResponse({"error": "Give the business a name."}, 400)
    from engine.db.supabase import database

    try:
        with database().as_user(claims.user_id) as conn:
            row = conn.execute(
                "insert into public.organisations (name, created_by) "
                "values (%s, auth.uid()) returning id, name",
                (name,),
            ).fetchone()
    except Exception as exc:
        # Migration 0016 allows one active organisation per person, and
        # the reason is arithmetic rather than policy: the engine
        # groups demand by SKU, branch and month with no organisation
        # in the key, so two businesses under one login have their
        # sales summed into one forecast. The constraint is in the
        # database because an import and a script reach the same
        # tables; this turns its name into a sentence.
        if "memberships_one_active_org_per_user" not in str(exc):
            raise
        with database().as_user(claims.user_id) as conn:
            mine = conn.execute(
                "select o.name from public.organisations o"
                "  join public.memberships m on m.org_id = o.id"
                " where m.user_id = auth.uid() and m.status = 'active'"
                " limit 1").fetchone()
        return JSONResponse({
            "error": (
                f"This account already belongs to "
                f"{mine[0] if mine else 'a business'}. One business per "
                f"sign-in for now: the forecast groups demand by item, "
                f"branch and month, so two businesses here would have "
                f"their sales added together. Use a separate sign-in "
                f"for the other one."
            ),
        }, 409)
    return JSONResponse({"id": str(row[0]), "name": row[1]})


# An import is two requests on purpose: see what it will do, then do
# it. The file is sent twice rather than parked on the server between
# them -- server-side state would need a lifetime, a cleanup and a
# story about what happens when two tabs upload at once, and re-reading
# a spreadsheet costs milliseconds.

MAX_UPLOAD = 12 * 1024 * 1024


async def _read_upload(request: Request) -> bytes:
    form = await request.form()
    up = form.get("file")
    if up is None or not hasattr(up, "read"):
        raise HTTPException(400, "No file was sent.")
    data = await up.read()
    if not data:
        raise HTTPException(400, "That file is empty.")
    if len(data) > MAX_UPLOAD:
        raise HTTPException(
            413, f"That file is larger than {MAX_UPLOAD // (1024*1024)} MB.")
    return data


@app.post("/api/import/preview")
async def import_preview(request: Request,
                         claims: Claims = Depends(require)) -> JSONResponse:
    """Read the workbook and report what it would do. Writes nothing.

    Two halves. The plan is what is in the file and whether it is
    coherent; the inspection is how it compares to what is already
    recorded. The second is what somebody actually wants before
    pressing commit, because the file they are holding is very often
    one they have already imported -- a second click, or a corrected
    version with two edits buried in five thousand unchanged rows.

    The comparison needs the database, so it is skipped when the plan
    is not worth committing anyway, and a failure to produce it never
    blocks the import: the commit's own conflict clauses are what
    actually prevent a duplicate, and this is advice.
    """
    from engine.importer import BadWorkbook, inspect, plan

    data = await _read_upload(request)
    try:
        p = plan(data)
    except BadWorkbook as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, 400)

    payload = p.as_dict()
    if p.ok:
        from engine.db.supabase import NotConfigured, database

        try:
            with database().as_user(claims.user_id) as conn:
                payload["against_recorded"] = inspect(conn, p)
        except NotConfigured:
            payload["against_recorded"] = None
        except Exception as exc:
            payload["against_recorded"] = None
            payload["against_recorded_error"] = str(exc)[:200]
    return JSONResponse(payload)


@app.post("/api/import/commit")
async def import_commit(request: Request,
                        claims: Claims = Depends(require)) -> JSONResponse:
    """Write it. One transaction, so a failure leaves nothing behind."""
    from engine.db.supabase import NotConfigured, database
    from engine.importer import (BadWorkbook, NoOrganisation,
                                 apply, plan)

    data = await _read_upload(request)
    try:
        p = plan(data)
    except BadWorkbook as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, 400)
    if not p.ok:
        return JSONResponse(
            {"ok": False,
             "error": "This workbook still has problems that must be fixed.",
             **p.as_dict()}, 400)

    try:
        with database().as_user(claims.user_id) as conn:
            made = apply(conn, p)
    except NoOrganisation as exc:
        return JSONResponse({"ok": False, "error": str(exc),
                             "needs_organisation": True}, 409)
    except NotConfigured:
        return JSONResponse({"ok": False, "error": "No database is "
                             "configured for this deployment."}, 503)
    except Exception as exc:
        # The message, not just the class name.
        #
        # This handler used to report "TypeError" and nothing else,
        # which is the same as reporting nothing: it names the shape of
        # the problem and withholds the problem. The first real import
        # failed on it and neither of us could say why.
        #
        # The text is redacted because an exception from the database
        # layer can carry a connection string, and a connection string
        # carries a password.
        import logging
        import traceback

        from engine.db.supabase import redact

        logging.getLogger("landed.import").exception("import failed")
        detail = redact(f"{type(exc).__name__}: {exc}")[:400]
        return JSONResponse(
            {"ok": False,
             "error": f"Nothing was written. The import failed: {detail}",
             "where": redact(traceback.format_exc().strip().splitlines()[-2]
                             if traceback.format_exc().strip() else "")[:200],
             }, 400)
    return JSONResponse({"ok": True, "written": made})


# ------------------------------------------------- money owed, equipment
#
# Separate requests from /api/state, not folded into it. They are
# different modules with different entitlements, and a business that
# does not place machines should not pay the cost of that query on
# every load of the stock screen.


def _th(conn):
    row = conn.execute("select settings from public.organisations "
                       "order by created_at limit 1").fetchone()
    return thresholds_for(row[0] if row else {})


@app.get("/api/owed")
def owed(claims: Claims = Depends(require)) -> JSONResponse:
    """What customers owe, aged, with the intercompany part set aside."""
    from datetime import date as _d

    from engine.db.snapshot import read_invoices
    from engine.db.supabase import database
    from engine.modules import receivables

    try:
        with database().as_user(claims.user_id) as conn:
            invoices = read_invoices(conn)
            out = receivables.evaluate(invoices, _th(conn), _d.today())
            rows = [
                {"invoice": i.invoice_no, "customer": i.customer_name,
                 "due": i.due_date.isoformat(),
                 "days_overdue": max(0, (_d.today() - i.due_date).days),
                 "amount": i.amount, "paid": i.amount_paid,
                 "open": round(i.amount - i.amount_paid, 2),
                 "public_sector": i.is_public_sector,
                 "intercompany": i.is_intercompany}
                for i in invoices if i.amount > i.amount_paid
            ]
    except Exception as exc:
        return _op_error(exc)

    rows.sort(key=lambda r: -r["days_overdue"])
    return JSONResponse({
        "ok": True,
        "outstanding": out.outstanding,
        "overdue": out.overdue,
        "intercompany_excluded": out.intercompany_excluded,
        "dso_days": out.dso_days,
        "target_dso_days": out.target_dso_days,
        "cash_released_at_target": out.cash_released_at_target,
        "buckets": out.buckets,
        "invoices": rows,
    })


@app.get("/api/equipment")
def equipment(claims: Claims = Depends(require)) -> JSONResponse:
    """Placed machines, and what the workshop gave away this year."""
    from datetime import date as _d

    from engine.db.snapshot import read_jobs, read_machines
    from engine.db.supabase import database
    from engine.modules import machines as machines_mod
    from engine.modules import service

    try:
        with database().as_user(claims.user_id) as conn:
            th = _th(conn)
            placements = read_machines(conn)
            jobs = read_jobs(conn)
            judged = machines_mod.evaluate(placements, th, _d.today())
            work = service.evaluate(jobs, th, _d.today())
    except Exception as exc:
        return _op_error(exc)

    return JSONResponse({
        "ok": True,
        "machines": [
            {"key": m.machine_key, "model": m.model,
             "customer": m.customer_name,
             "capital": m.capital_cost,
             "recovered": m.net_recovered,
             "recovery_pct": m.recovery_pct,
             "months_elapsed": m.months_elapsed,
             "payback_months": m.payback_months,
             "months_left": m.months_remaining_on_contract,
             "utilisation": m.utilisation,
             "downtime_days": m.downtime_days_ytd,
             "service_cost": m.service_cost_to_date,
             "shortfall": m.unrecoverable_shortfall,
             "status": getattr(m.status, "value", str(m.status)),
             "why": m.reason}
            for m in judged
        ],
        "service": {
            "jobs": work.jobs, "open": work.jobs_open,
            "hours": work.labour_hours,
            "hours_unbilled": work.labour_hours_unbilled,
            "labour_value_lost": work.labour_value_lost,
            "parts_cost": work.parts_cost,
            "parts_uncharged": work.parts_uncharged,
            "parts_value_lost": work.parts_value_lost,
        },
    })


# --------------------------------------------------------- settings
#
# What a business can change about how its own figures are read. Held
# in organisations.settings, which is jsonb, so a new knob needs no
# migration -- and read back into Thresholds, which is where the
# engine already takes every number it uses.

# Only these, and only as numbers. A settings blob written straight
# into Thresholds would let anything in the column become anything in
# the engine, which is a wide door for a feature this small.
#
# Four of the engine's twenty-three numbers used to be here, which
# meant the other nineteen were settable in the dataclass and
# unreachable from the product -- a forecast's smoothing constants, the
# payroll minimum wage, the cash horizon. They are all here now, each
# with the module it moves, so a person can find the one that explains
# a figure they disagree with.
#
# `kind` is not decoration. Thresholds holds ints for the fields that
# index or iterate -- cash_horizon_weeks reaches a range(), target_dso
# days a timedelta -- and a float arriving there is a TypeError deep in
# a module rather than a rejection at the edge. The old table held only
# floats, so this never came up and would have the first time one of
# the week counts was exposed.


class Setting:
    """One settable number: its bounds, its type, and what it moves."""

    __slots__ = ("lo", "hi", "kind", "label", "help", "module", "advanced")

    def __init__(self, lo, hi, kind=float, label="", help="",
                 module="", advanced=True):
        self.lo, self.hi, self.kind = lo, hi, kind
        self.label, self.help, self.module = label, help, module
        self.advanced = advanced

    def clean(self, raw):
        """The value, or a sentence saying why not. Never a clamp.

        Clamping is the software deciding what the business meant. A
        person who types 400% for the cost of capital has made a
        mistake worth telling them about, and silently storing 100%
        hides it until a figure they cannot explain shows up.
        """
        try:
            v = self.kind(float(raw))
        except (TypeError, ValueError):
            return None, f"{self.label or 'that'} is not a number"
        if not (self.lo <= v <= self.hi):
            return None, (f"{self.label or 'that'} has to be between "
                          f"{self.lo:g} and {self.hi:g}")
        return v, None


SETTABLE: dict[str, Setting] = {
    # ---------------------------------------------------- stock policy
    "target_cover_months": Setting(
        0.25, 36.0, float, "Cover you aim to hold", module="stock",
        advanced=False,
        help="Months of demand a branch should have on the shelf."),
    "excess_cover_months": Setting(
        0.5, 60.0, float, "Standing-still limit", module="stock",
        advanced=False,
        help="Cover above which stock counts as money standing still."),
    "min_transfer_value": Setting(
        0.0, 1e12, float, "Smallest transfer worth making", module="stock",
        help="A move has paperwork and breakage risk, so below this the "
             "engine does not suggest it."),
    "sender_min_cover_months": Setting(
        0.0, 36.0, float, "Floor a sending branch keeps", module="stock",
        help="A branch is never stripped below this to rescue another."),
    "abc_a_cutoff": Setting(
        0.5, 0.99, float, "Where the A class ends", module="stock",
        help="Share of consumption value that counts as the A lines."),
    "abc_b_cutoff": Setting(
        0.6, 0.999, float, "Where the B class ends", module="stock"),
    "clinical_critical_floor": Setting(
        0.5, 0.9999, float, "Service level for critical lines",
        module="stock",
        help="Clinical criticality raises a service target and never "
             "lowers it."),
    # ------------------------------------------------------- forecasting
    "forecast_horizon_months": Setting(
        1, 36, int, "How far ahead to forecast", module="demand"),
    "min_periods_for_seasonality": Setting(
        6, 120, int, "History needed before fitting seasonality",
        module="demand",
        help="Two full cycles. Below this a seasonal pattern is a fit to "
             "noise that will read as insight."),
    "holt_alpha": Setting(
        0.01, 1.0, float, "Level smoothing", module="demand",
        help="Higher reacts faster to the last few months and is noisier."),
    "holt_beta": Setting(
        0.01, 1.0, float, "Trend smoothing", module="demand"),
    "croston_alpha": Setting(
        0.01, 1.0, float, "Smoothing for intermittent lines",
        module="demand",
        help="Used by the Syntetos-Boylan method on lines that sell in "
             "bursts."),
    # -------------------------------------------------------------- cash
    "cost_of_capital_annual": Setting(
        0.0, 1.0, float, "What money costs you a year", module="cash",
        advanced=False,
        help="Prices the delay in the ageing book and the stock you hold."),
    "cash_buffer": Setting(
        0.0, 1e15, float, "Cash you will not spend down to", module="cash",
        advanced=False,
        help="No order is ever recommended that eats into this."),
    "cash_horizon_weeks": Setting(
        4, 52, int, "Weeks the cash view covers", module="cash"),
    "overdue_catchup_weeks": Setting(
        1, 26, int, "Weeks to spread the overdue book across",
        module="cash",
        help="An invoice already past its customer's own average "
             "lateness is spread rather than expected this week."),
    "lc_payment_lag_days": Setting(
        0, 180, int, "Days before an order's money leaves", module="cash",
        help="A letter of credit is opened at close to full value days "
             "after the order, not on arrival."),
    # ------------------------------------------------------- receivables
    "target_dso_days": Setting(
        1, 365, int, "Collection days you aim for", module="money",
        advanced=False,
        help="What the ageing book would release if you hit it."),
    # ------------------------------------------- service and equipment
    "labour_rate_per_hour": Setting(
        0.0, 1e7, float, "An engineer's hour", module="service",
        advanced=False,
        help="Prices the hours worked that nobody billed."),
    "payback_target_months": Setting(
        1, 120, int, "Payback you expect on a placement",
        module="equipment", advanced=False),
    "placement_min_months_to_judge": Setting(
        1, 36, int, "Before a placement is judged", module="equipment",
        help="A rate extrapolated from a few weeks of pull is noise, so "
             "a new machine reads as ramping up rather than failing."),
    # ----------------------------------------------------------- payroll
    "minimum_wage_monthly": Setting(
        0.0, 1e7, float, "Monthly minimum wage", module="people",
        advanced=False,
        help="Provincial, reset each year, and EOBI is charged on it "
             "rather than on pay -- so one wrong figure moves every "
             "employee's contribution at once."),
    "social_security_wage_ceiling": Setting(
        0.0, 1e7, float, "Social security wage ceiling", module="people",
        help="Zero applies no ceiling, which overstates the cost rather "
             "than understating it."),
}

# Not numbers, so not range-checked: each is one of a known set.
SETTABLE_TEXT = {
    "currency": lambda v: (len(v) == 3 and v.isalpha(), v.upper()),
    "scale": lambda v: (v in ("indian", "western"), v.lower()),
    "country": lambda v: (len(v) == 2 and v.isalpha(), v.upper()),
}


def thresholds_for(settings: dict):
    """Thresholds with this organisation's own numbers in them."""
    from engine.schema import Thresholds

    clean = {}
    for key, spec in SETTABLE.items():
        if key not in (settings or {}):
            continue
        value, _ = spec.clean(settings[key])
        if value is not None:
            clean[key] = value
    # Nonsense is refused rather than clamped: an excess limit below
    # the reorder level means every line is at once too little and too
    # much, and silently swapping them would be the software deciding
    # what the business meant.
    if clean.get("excess_cover_months", 6.0) <= clean.get(
            "target_cover_months", 3.0):
        clean.pop("excess_cover_months", None)
        clean.pop("target_cover_months", None)
    # How the engine writes money into the sentences it produces. Not
    # one of SETTABLE's numeric thresholds, but it belongs on the same
    # object: the modules that write those sentences already receive
    # Thresholds and nothing else about the organisation.
    if (settings or {}).get("currency"):
        clean["currency"] = str(settings["currency"])
    if (settings or {}).get("scale"):
        clean["number_scale"] = str(settings["scale"])
    return Thresholds(**clean)


@app.post("/api/settings/country")
async def apply_country(request: Request,
                        claims: Claims = Depends(require)) -> JSONResponse:
    """Apply a country pack.

    A starting point, written in rather than referenced. Changing a
    pack in the code afterwards must never silently change a figure on
    somebody's screen -- they took a default, they did not subscribe
    to one. Every value it writes stays editable.
    """
    import json as _json

    from engine.country import PACKS, as_settings
    from engine.db.supabase import database

    body = await request.json()
    code = str(body.get("country", "")).upper()
    if code not in PACKS:
        return JSONResponse({"ok": False, "error": f"No pack for {code!r}."},
                            400)

    fresh = as_settings(code)
    with database().as_user(claims.user_id) as conn:
        row = conn.execute(
            "select settings from public.organisations "
            "order by created_at limit 1").fetchone()
        if not row:
            return JSONResponse({"ok": False, "error": "no organisation"}, 409)
        # Merged, not replaced. Anything already tuned by hand survives
        # applying a pack; only what the pack covers is overwritten.
        merged = dict(row[0] or {})
        merged.update(fresh)
        conn.execute(
            "update public.organisations set settings = %s, currency = %s, "
            "country = %s where id = (select id from public.organisations "
            "order by created_at limit 1)",
            (_json.dumps(merged), fresh["currency"], code))
    return JSONResponse({"ok": True, "applied": fresh})


@app.get("/api/countries")
def countries() -> JSONResponse:
    """Every pack, for the dropdown. Public: it is a list of countries."""
    from engine.country import listing

    return JSONResponse({"countries": listing()})


@app.get("/api/settings")
def read_settings(claims: Claims = Depends(require)) -> JSONResponse:
    from engine.db.supabase import database

    with database().as_user(claims.user_id) as conn:
        row = conn.execute(
            "select name, country, currency, settings from "
            "public.organisations order by created_at limit 1").fetchone()
        branches = [
            {"code": c, "name": n, "city": city or ""}
            for c, n, city in conn.execute(
                "select code, name, city from public.locations "
                "where is_active order by code").fetchall()]
    if not row:
        return JSONResponse({"error": "no organisation"}, 409)
    return JSONResponse({
        "name": row[0], "country": row[1], "currency": row[2],
        "settings": row[3] or {},
        "defaults": {k: getattr(thresholds_for({}), k) for k in SETTABLE},
        "fields": {
            k: {"lo": s.lo, "hi": s.hi,
                "kind": "int" if s.kind is int else "float",
                "label": s.label, "help": s.help,
                "module": s.module, "advanced": s.advanced}
            for k, s in SETTABLE.items()
        },
        # Kept for anything already reading it. The shape above carries
        # the same bounds plus what each number is for, which is what
        # makes twenty-three of them navigable rather than a wall.
        "limits": {k: [s.lo, s.hi] for k, s in SETTABLE.items()},
        "branches": branches,
        "email": claims.email,
    })


@app.post("/api/settings")
async def write_settings(request: Request,
                         claims: Claims = Depends(require)) -> JSONResponse:
    from engine.db.supabase import database

    body = await request.json()
    name = str(body.get("name", "")).strip()
    incoming = body.get("settings") or {}

    # Two lists, because they answer different questions. `problems`
    # is what the person reads; `rejected` is which field it was, so a
    # screen can mark the input and a caller can match on something
    # more stable than a sentence.
    keep, rejected, bad_fields = {}, [], []
    for key, spec in SETTABLE.items():
        if key not in incoming or incoming[key] in ("", None):
            continue
        value, why = spec.clean(incoming[key])
        if why:
            rejected.append(why)
            bad_fields.append(key)
            continue
        keep[key] = value

    for key, check in SETTABLE_TEXT.items():
        if key not in incoming or not incoming[key]:
            continue
        ok, cleaned = check(str(incoming[key]).strip())
        if not ok:
            rejected.append(f"{key} is not one this app knows")
            bad_fields.append(key)
            continue
        keep[key] = cleaned

    target = keep.get("target_cover_months", 3.0)
    excess = keep.get("excess_cover_months", 6.0)
    if excess <= target:
        rejected.append(
            "the standing-still limit has to be above the cover target, or "
            "every line is at once too little and too much")
        bad_fields += ["target_cover_months", "excess_cover_months"]
    if rejected:
        return JSONResponse(
            {"ok": False, "problems": rejected,
             "rejected": sorted(set(bad_fields))}, 400)

    import json as _json

    with database().as_user(claims.user_id) as conn:
        conn.execute(
            "update public.organisations set settings = %s"
            + (", name = %s" if name else "")
            + " where id = (select id from public.organisations "
              "order by created_at limit 1)",
            (_json.dumps(keep), name) if name else (_json.dumps(keep),))
    return JSONResponse({"ok": True, "settings": keep})


# ------------------------------------------------------- operations
#
# The four things that happen to stock in a day. Each is a row in the
# ledger and nothing else, so each is a POST that either writes one or
# says plainly why it will not.


def _ops(claims: Claims):
    from engine.db.supabase import database

    return database().as_user(claims.user_id)


def _held(claims: Claims, hold) -> JSONResponse:
    """An action held for a second person.

    200, not an error: the request was accepted and written down.
    Written here rather than inside the gate because the gate runs in
    the transaction being rolled back -- see engine.approvals.Hold.
    """
    from engine.approvals import Waiting, record

    try:
        with _ops(claims) as conn:
            held = record(conn, hold)
    except Exception as exc:
        return _op_error(exc)
    return _op_error(Waiting(held, hold.summary))


def _op_error(exc) -> JSONResponse:
    from engine.approvals import Waiting
    from engine.operations import NotAllowed

    if isinstance(exc, Waiting):
        # Held for a second person. Not an error, and not a failure:
        # 200, because the request was accepted and recorded. An
        # endpoint reports this without having to remember to, because
        # the gate raises rather than returns.
        return JSONResponse({"ok": True, "waiting": True,
                             "approval_id": exc.approval_id,
                             "summary": exc.summary,
                             "note": "Held for a second person."})
    if isinstance(exc, NotAllowed):
        return JSONResponse({"ok": False, "error": str(exc)}, 400)
    from engine.db.supabase import redact

    return JSONResponse(
        {"ok": False,
         "error": f"Nothing was recorded: {redact(str(exc))[:200]}"}, 400)


@app.post("/api/movement")
async def movement(request: Request,
                   claims: Claims = Depends(require)) -> JSONResponse:
    """Received, sold, issued, returned, written off."""
    from engine.operations import record

    b = await request.json()
    try:
        with _ops(claims) as conn:
            # The browser's key for this attempt. A request whose
            # reply was lost gets retried with the same key, and the
            # ledger's unique index on (org_id, client_ref) turns the
            # second attempt into a no-op instead of a second sale.
            # Trusted only as an opaque string: it identifies an
            # attempt, it does not grant anything.
            ref = str(b.get("client_ref") or "").strip()[:200] or None
            out = record(conn, str(b.get("sku", "")), str(b.get("branch", "")),
                         str(b.get("kind", "")), b.get("qty"),
                         unit_cost=b.get("unit_cost"),
                         note=str(b.get("note", "")),
                         client_ref=ref)
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, **out})


@app.get("/api/receiving")
def receiving_options(request: Request, sku: str = "", branch: str = "",
                      claims: Claims = Depends(require)) -> JSONResponse:
    """What this line is on order against, and what is carrying it.

    The three figures a person needs before typing a quantity --
    ordered, arrived, still outstanding -- and they need them for this
    item at this branch, not in general. Asked for when the form opens
    rather than carried in the stock payload: it is one row of a
    screen that lists hundreds, and most of them are never received
    against.
    """
    try:
        with _ops(claims) as conn:
            orders = [
                {"po_number": r[0], "ordered": float(r[1]),
                 "received": float(r[2]), "outstanding": float(r[3]),
                 "unit_price": float(r[4]), "currency": r[5],
                 "fx_rate": float(r[6]),
                 "expected_at": r[7].isoformat() if r[7] else None}
                for r in conn.execute(
                    "select o.po_number, o.ordered, o.received,"
                    "       o.outstanding, pl.unit_price, o.currency,"
                    "       o.fx_rate, o.expected_at"
                    "  from public.po_outstanding o"
                    "  join public.po_lines pl on pl.id = o.po_line_id"
                    "  join public.items i on i.id = o.item_id"
                    "  join public.locations l on l.id = o.location_id"
                    " where i.sku = %s and l.code = %s"
                    "   and o.outstanding > 0"
                    "   and o.status not in ('cancelled', 'closed')"
                    " order by o.expected_at nulls last, o.po_number",
                    (sku, branch)).fetchall()
            ]
            # Anything that could still be carrying goods. A closed
            # shipment is history; offering it would invite somebody
            # to hang a receipt off the wrong one.
            #
            # Per order, where there is one. Offering every shipment
            # in the business against every order is how one
            # supplier's goods came to be received onto another's
            # shipment, with that supplier's freight allocated to
            # them. The list carries which orders each shipment is
            # already known to be carrying, so the form can say so.
            if orders:
                # Two lists per shipment, and they are different
                # questions. for_orders is what it is already
                # carrying, which the form shows as a reassurance.
                # can_carry is what it is *allowed* to carry, which
                # is what the form narrows by.
                #
                # Both are needed because this is fetched before the
                # person has picked an order. Where a line has open
                # orders with two suppliers, the union of valid
                # shipments is wider than any one order allows --
                # so returning only the union left the second
                # supplier's shipment selectable against the first
                # supplier's order, and the only thing that said so
                # was the refusal after pressing Record.
                shipments = [
                    {"reference": r[0], "status": r[1], "mode": r[2],
                     "eta": r[3].isoformat() if r[3] else None,
                     "for_orders": sorted({x for x in (r[4] or []) if x}),
                     "can_carry": sorted({x for x in (r[5] or []) if x})}
                    for r in conn.execute(
                        "select s.reference, s.status, s.mode, s.eta,"
                        "       array_agg(distinct case when"
                        "         sf.already_carrying then sf.po_number end),"
                        "       array_agg(distinct sf.po_number)"
                        "  from public.shipment_for_order sf"
                        "  join public.shipments s on s.id = sf.shipment_id"
                        " where sf.po_number = any(%s)"
                        " group by s.reference, s.status, s.mode, s.eta,"
                        "          coalesce(s.eta, s.etd)"
                        " order by coalesce(s.eta, s.etd) desc nulls last"
                        " limit 40",
                        ([o["po_number"] for o in orders],)).fetchall()
                ]
            else:
                # No order to receive against, so nothing to
                # contradict: a shipment can be chosen freely.
                shipments = [
                    {"reference": r[0], "status": r[1], "mode": r[2],
                     "eta": r[3].isoformat() if r[3] else None,
                     "for_orders": [], "can_carry": []}
                    for r in conn.execute(
                        "select reference, status, mode, eta"
                        "  from public.shipments"
                        # Anything but closed. Listing three of the
                        # four open states meant a shipment booked
                        # this morning could not be received against
                        # this afternoon.
                        " where status <> 'closed'"
                        " order by coalesce(eta, etd) desc nulls last"
                        " limit 40").fetchall()
                ]
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, "orders": orders,
                         "shipments": shipments})


@app.post("/api/receive")
async def receive_goods(request: Request,
                        claims: Claims = Depends(require)) -> JSONResponse:
    """Goods arriving: the document, not a bare ledger row."""
    from datetime import date as _date

    from engine.operations import receive

    b = await request.json()

    def day(key):
        raw = str(b.get(key, "") or "").strip()
        if not raw:
            return None
        try:
            return _date.fromisoformat(raw)
        except ValueError:
            return None

    def num(key):
        raw = b.get(key)
        if raw in (None, ""):
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    try:
        with _ops(claims) as conn:
            out = receive(
                conn, str(b.get("sku", "")), str(b.get("branch", "")),
                b.get("qty"), num("unit_cost"),
                po=str(b.get("po", "") or ""),
                shipment=str(b.get("shipment", "") or ""),
                batch=str(b.get("batch", "") or ""),
                expiry=day("expiry"), when=day("when"),
                weight=num("weight"), volume=num("volume"),
                currency=str(b.get("currency", "") or ""),
                fx=num("fx"),
                # The receipt's own number, and the reason the
                # duplicate check exists: identity is the receipt, the
                # item and the batch. Left out of this call at first,
                # so every receipt invented a number of its own from
                # the idempotency key -- two lots of one arrival
                # landed on two different receipts, and re-sending one
                # could never be recognised as the same arrival.
                # Found by walking the fifteen-step scenario.
                grn=str(b.get("grn", "") or ""),
                note=str(b.get("note", "") or ""),
                client_ref=str(b.get("client_ref", "") or "").strip()[:200]
                or None)
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, **out})


@app.post("/api/receipt/correct")
async def correct_a_receipt(request: Request,
                            claims: Claims = Depends(require)) -> JSONResponse:
    """Put a receipt right without rewriting what happened."""
    from datetime import date as _date

    from engine.operations import correct_receipt

    b = await request.json()

    def num(key):
        raw = b.get(key)
        if raw in (None, ""):
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    expiry = None
    raw = str(b.get("expiry", "") or "").strip()
    if raw:
        try:
            expiry = _date.fromisoformat(raw)
        except ValueError:
            expiry = None

    try:
        with _ops(claims) as conn:
            out = correct_receipt(
                conn, str(b.get("grn", "")), str(b.get("sku", "")),
                batch=str(b.get("batch", "") or ""),
                qty=num("qty"), unit_cost=num("unit_cost"),
                expiry=expiry, fx=num("fx"),
                why=str(b.get("why", "") or ""))
    except Exception as exc:
        return _op_error(exc)
    # The ids are uuid.UUID, which JSONResponse cannot serialise -- the
    # endpoint raised a TypeError after the correction had already
    # been written, reporting a success as a failure. Stringified here
    # rather than in the operation, because the operation's caller in
    # Python wants the real thing.
    out["corrected"] = str(out["corrected"])
    out["line"] = str(out["line"])
    return JSONResponse({"ok": True, **out})


@app.post("/api/shipment/basis")
async def shipment_basis(request: Request,
                         claims: Claims = Depends(require)) -> JSONResponse:
    """The weight and volume freight is divided by."""
    from engine.operations import set_shipment_basis

    b = await request.json()

    def num(key):
        raw = b.get(key)
        if raw in (None, ""):
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    try:
        with _ops(claims) as conn:
            out = set_shipment_basis(
                conn, str(b.get("shipment", "")), str(b.get("sku", "")),
                batch=str(b.get("batch", "") or ""),
                weight=num("weight"), volume=num("volume"),
                why=str(b.get("why", "") or ""))
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, **out})


def _known_check_codes() -> set:
    """Every code engine/sanity.py can produce.

    A disposition against a code no check emits would sit in the
    table for ever, matching nothing and explaining nothing -- and
    a typo is exactly how that happens.
    """
    import re
    from engine import sanity as _s

    src = pathlib.Path(_s.__file__).read_text()
    return set(re.findall(r'_f\(\s*\n?\s*"([a-z_0-9]+)"', src))


def _settle_check(claims, code: str, state: str | None, *,
                  to: str = "", why: str = "",
                  rows: bool = False) -> JSONResponse:
    """Assign, accept or hand back one finding."""
    code = (code or "").strip()
    if code not in _known_check_codes():
        return JSONResponse(
            {"ok": False,
             "error": f"No check produces {code or '(blank)'}."}, 400)

    try:
        with _ops(claims) as conn:
            org = conn.execute(
                "select id from public.organisations"
                " order by created_at limit 1").fetchone()
            if not org:
                return JSONResponse(
                    {"ok": False, "error": "Name your business first."},
                    409)

            if state is None:
                conn.execute(
                    "delete from public.check_dispositions"
                    " where org_id = %s and code = %s", (org[0], code))
                return JSONResponse({"ok": True, "code": code,
                                     "state": "open"})

            who = None
            if to:
                found = conn.execute(
                    "select user_id from public.memberships"
                    " where org_id = %s and user_id = %s",
                    (org[0], to)).fetchone()
                if not found:
                    return JSONResponse(
                        {"ok": False,
                         "error": "That person is not in this business."},
                        400)
                who = found[0]

            covered = []
            if rows:
                # The rows this acceptance covers, taken from the
                # check as it stands now. Anything that appears
                # afterwards is outside it and brings the finding
                # back.
                from web.facts import Facts

                _role, _licensed, settings = _standing(conn, claims)
                facts = Facts(
                    conn,
                    thresholds=thresholds_for(settings),
                    currency=str(settings.get("currency") or "PKR"),
                    branch=None,
                )
                for finding in facts.findings:
                    if finding.code == code:
                        covered = list(finding.rows)
                        break

            conn.execute(
                "insert into public.check_dispositions"
                " (org_id, code, state, assigned_to, why, accepted_rows,"
                "  decided_at, decided_by)"
                " values (%s,%s,%s,%s,%s,%s,now(),auth.uid())"
                " on conflict (org_id, code) do update"
                "    set state = excluded.state,"
                "        assigned_to = excluded.assigned_to,"
                "        why = excluded.why,"
                "        accepted_rows = excluded.accepted_rows,"
                "        decided_at = now(),"
                "        decided_by = auth.uid()",
                (org[0], code, state, who, (why or "").strip() or None,
                 covered))
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, "code": code, "state": state})


@app.post("/api/check/assign")
async def assign_check(request: Request,
                       claims: Claims = Depends(require)) -> JSONResponse:
    """Say who is on a finding, or hand it back."""
    b = await request.json()
    to = str(b.get("to", "") or "").strip()
    if not to:
        return _settle_check(claims, str(b.get("code", "")), None)
    return _settle_check(claims, str(b.get("code", "")), "assigned",
                         to=to, why=str(b.get("note", "") or ""))


@app.post("/api/check/accept")
async def accept_check(request: Request,
                       claims: Claims = Depends(require)) -> JSONResponse:
    """Say this is how things are, and why."""
    b = await request.json()
    why = str(b.get("why", "") or "").strip()
    if not why:
        return JSONResponse(
            {"ok": False,
             "error": "Say why this is how things are. \"We know\" with "
                      "no reason is a finding somebody silences and "
                      "nobody can audit."}, 400)
    return _settle_check(claims, str(b.get("code", "")), "accepted",
                         why=why, rows=True)


@app.post("/api/check/reopen")
async def reopen_check(request: Request,
                       claims: Claims = Depends(require)) -> JSONResponse:
    """Take an acceptance back."""
    b = await request.json()
    return _settle_check(claims, str(b.get("code", "")), None)


@app.get("/api/detail/{kind}/{code}")
def record_detail(kind: str, code: str,
                  claims: Claims = Depends(require)) -> JSONResponse:
    """One customer or supplier, with the documents behind them.

    The grid answers "who owes the most". This answers the question
    somebody asks next, on the phone to that customer: what are
    these invoices, when were they raised, what have they paid, and
    who changed their credit limit.
    """
    kind = (kind or "").strip().lower()
    code = (code or "").strip().upper()
    if kind not in ("customer", "supplier"):
        raise HTTPException(404, f"There is no {kind} detail.")

    try:
        with _ops(claims) as conn:
            table = "customers" if kind == "customer" else "suppliers"
            head = conn.execute(
                f"select id, code, name from public.{table}"
                f" where upper(code) = %s", (code,)).fetchone()
            if not head:
                return JSONResponse(
                    {"ok": False,
                     "error": f"There is no {kind} {code} here."}, 404)

            documents, extra = [], {}
            if kind == "customer":
                documents = [
                    {"ref": r[0], "on": r[1].isoformat() if r[1] else None,
                     "due": r[2].isoformat() if r[2] else None,
                     "amount": float(r[3]), "paid": float(r[4]),
                     "outstanding": float(r[5])}
                    for r in conn.execute(
                        "select invoice_no, invoice_date, due_date,"
                        "       amount, paid, outstanding"
                        "  from public.invoice_settlement"
                        " where customer_id = %s"
                        " order by due_date desc nulls last limit 40",
                        (head[0],)).fetchall()
                ]
                account = conn.execute(
                    "select outstanding, received, unallocated"
                    "  from public.customer_account where customer_id = %s",
                    (head[0],)).fetchone()
                if account:
                    extra = {"outstanding": float(account[0]),
                             "received": float(account[1]),
                             "on_account": float(account[2])}
                extra["payments"] = [
                    {"on": r[0].isoformat() if r[0] else None,
                     "amount": float(r[1]), "method": r[2] or "",
                     "reference": r[3] or ""}
                    for r in conn.execute(
                        "select received_on, amount, method, reference"
                        "  from public.payments where customer_id = %s"
                        " order by received_on desc limit 20",
                        (head[0],)).fetchall()
                ]
            else:
                documents = [
                    {"ref": r[0], "on": r[1].isoformat() if r[1] else None,
                     "due": r[2].isoformat() if r[2] else None,
                     "amount": float(r[3]), "paid": 0.0,
                     "outstanding": float(r[4])}
                    for r in conn.execute(
                        "select po.po_number, po.ordered_at,"
                        "       po.expected_at,"
                        "       sum(pl.qty * pl.unit_price),"
                        "       sum(o.outstanding * pl.unit_price)"
                        "  from public.purchase_orders po"
                        "  join public.po_lines pl on pl.po_id = po.id"
                        "  left join public.po_outstanding o"
                        "    on o.po_line_id = pl.id"
                        " where po.supplier_id = %s"
                        " group by po.po_number, po.ordered_at,"
                        "          po.expected_at"
                        " order by po.ordered_at desc nulls last limit 40",
                        (head[0],)).fetchall()
                ]
                extra["shipments"] = [
                    {"reference": r[0], "status": r[1],
                     "eta": r[2].isoformat() if r[2] else None}
                    for r in conn.execute(
                        "select reference, status, eta"
                        "  from public.shipments where supplier_id = %s"
                        " order by coalesce(eta, etd) desc nulls last"
                        " limit 20", (head[0],)).fetchall()
                ]

            # And what somebody has typed over on the record itself,
            # which is the half of the story the documents never
            # carry -- a credit limit raised the week before the
            # order that went unpaid.
            history = [
                {"at": r[0].isoformat(), "field": r[1], "was": r[2],
                 "became": r[3], "who": r[4]}
                for r in conn.execute(
                    "select changed_at, field, was, became,"
                    "       changed_by_email"
                    "  from public.record_history"
                    " where table_name = %s and upper(record_label) = %s"
                    " order by changed_at desc limit 20",
                    (table, code)).fetchall()
            ]
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({
        "ok": True, "kind": kind, "code": head[1], "name": head[2],
        "documents": documents, "history": history, **extra,
    })


async def _set_access(user_id: str, claims: Claims, *,
                      status: str) -> JSONResponse:
    """Withdraw somebody's access, or give it back.

    Suspension rather than deletion. Deleting the membership takes
    their name off every change they ever made -- the history would
    say a figure moved and no longer say who moved it -- and
    withdrawing access and erasing a record of what somebody did are
    different things. The schema has had the status since the
    beginning and nothing ever wrote it, so the only route was the
    one that loses the history.

    It bites at the next query rather than when a token expires,
    because app.org_ids() filters on status and every policy in the
    schema goes through it.
    """
    if str(user_id) == str(claims.user_id):
        return JSONResponse(
            {"ok": False,
             "problems": ["You cannot change your own access. Ask "
                          "another owner -- this is what stops a "
                          "business locking itself out of its own "
                          "account."]}, 400)
    try:
        with _ops(claims) as conn:
            there = conn.execute(
                "select status, coalesce(email, '') from"
                " public.memberships where user_id = %s",
                (user_id,)).fetchone()
            if there is None:
                return JSONResponse(
                    {"ok": False,
                     "problems": ["Nobody here has that account."]}, 404)
            if there[0] == status:
                return JSONResponse({"ok": True, "status": status,
                                     "email": there[1],
                                     "changed": False})
            changed = conn.execute(
                "update public.memberships set status = %s"
                " where user_id = %s returning coalesce(email, '')",
                (status, user_id)).fetchone()
            if changed is None:
                return JSONResponse(
                    {"ok": False,
                     "problems": ["Only an owner can change who has "
                                  "access."]}, 403)
    except Exception as exc:
        text = str(exc)
        if "last owner" in text:
            # Raised by app.keep_one_owner. Said in its own words
            # rather than wrapped in "nothing was recorded", because
            # it is a refusal somebody can act on.
            return JSONResponse(
                {"ok": False,
                 "problems": [text.split("CONTEXT:")[0].strip()
                              .replace("\n", " ")]}, 400)
        return _op_error(exc)
    return JSONResponse({"ok": True, "status": status,
                         "email": changed[0], "changed": True})


@app.post("/api/member/{user_id}/suspend")
async def suspend_member(user_id: str,
                         claims: Claims = Depends(require)) -> JSONResponse:
    """Somebody has left. Their access goes, their history stays."""
    return await _set_access(user_id, claims, status="suspended")


@app.post("/api/member/{user_id}/restore")
async def restore_member(user_id: str,
                         claims: Claims = Depends(require)) -> JSONResponse:
    """They are back, or it was a mistake."""
    return await _set_access(user_id, claims, status="active")


@app.post("/api/member/{user_id}")
async def change_access(user_id: str, request: Request,
                        claims: Claims = Depends(require)) -> JSONResponse:
    """What somebody may open, and which branches they may see.

    The People screen showed both and gave no way to change either,
    so an owner who had invited a storekeeper to the wrong branch
    had the fact in front of them and a SQL console for a remedy.

    An owner cannot change their own membership. That is the
    policy's rule and it is the right one: an owner who can demote
    themselves can lock the business out of its own account with
    one mis-click, and there is nobody left who can put it back.
    """
    body = await request.json()
    role = str(body.get("role", "") or "").strip().lower() or None
    locations = body.get("locations")
    if locations is not None and not isinstance(locations, list):
        locations = None

    if role is None and locations is None:
        return JSONResponse(
            {"ok": False,
             "problems": ["Say what to change: a role, the branches, "
                          "or both."]}, 400)
    if role is not None and role not in ROLES:
        return JSONResponse(
            {"ok": False,
             "problems": [f"{role} is not a role here. The roles are "
                          f"{', '.join(sorted(ROLES))}."]}, 400)
    if str(user_id) == str(claims.user_id):
        return JSONResponse(
            {"ok": False,
             "problems": ["You cannot change your own access. Ask "
                          "another owner -- this is what stops a "
                          "business locking itself out of its own "
                          "account."]}, 400)

    try:
        with _ops(claims) as conn:
            org = conn.execute(
                "select id from public.organisations"
                " order by created_at limit 1").fetchone()
            if not org:
                return JSONResponse(
                    {"ok": False,
                     "problems": ["Name your business first."]}, 409)

            there = conn.execute(
                "select 1 from public.memberships where org_id = %s"
                "   and user_id = %s", (org[0], user_id)).fetchone()
            if not there:
                return JSONResponse(
                    {"ok": False,
                     "problems": ["That person is not in this "
                                  "business."]}, 404)

            if locations is not None:
                # Every branch named has to be one of ours. A uuid
                # from somewhere else would be stored and silently
                # match nothing, which reads as access granted and
                # behaves as access removed.
                wanted = [str(x) for x in locations]
                if wanted:
                    found = conn.execute(
                        "select id from public.locations"
                        " where org_id = %s and id = any(%s::uuid[])",
                        (org[0], wanted)).fetchall()
                    if len(found) != len(set(wanted)):
                        return JSONResponse(
                            {"ok": False,
                             "problems": ["One of those is not a branch "
                                          "of this business."]}, 400)

            sets, args = [], []
            if role is not None:
                sets.append("role = %s")
                args.append(role)
            if locations is not None:
                sets.append("location_ids = %s::uuid[]")
                args.append([str(x) for x in locations])
            args += [org[0], user_id]
            done = conn.execute(
                f"update public.memberships set {', '.join(sets)}"
                f" where org_id = %s and user_id = %s returning user_id",
                tuple(args)).fetchone()
            if not done:
                return JSONResponse(
                    {"ok": False,
                     "problems": ["Only an owner can change somebody's "
                                  "access."]}, 403)
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, "user_id": str(user_id)})


@app.get("/api/stocktake")
def list_stocktakes(claims: Claims = Depends(require)) -> JSONResponse:
    """Counts in progress, and the recent ones."""
    try:
        with _ops(claims) as conn:
            takes = [
                {"reference": r[0], "branch": r[1], "status": r[2],
                 "opened_at": r[3].isoformat() if r[3] else None,
                 "lines": int(r[4]), "counted": int(r[5])}
                for r in conn.execute(
                    "select s.reference, l.code, s.status, s.opened_at,"
                    "       count(sl.id),"
                    "       count(sl.id) filter (where sl.counted is not null)"
                    "  from public.stocktakes s"
                    "  join public.locations l on l.id = s.location_id"
                    "  left join public.stocktake_lines sl"
                    "    on sl.stocktake_id = s.id"
                    " group by s.reference, l.code, s.status, s.opened_at"
                    " order by s.status = 'open' desc, s.opened_at desc"
                    " limit 40").fetchall()
            ]
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, "stocktakes": takes})


@app.post("/api/stocktake")
async def start_stocktake(request: Request,
                          claims: Claims = Depends(require)) -> JSONResponse:
    """Start counting a branch, holding what the ledger says now."""
    from engine.operations import open_stocktake

    b = await request.json()
    try:
        with _ops(claims) as conn:
            out = open_stocktake(conn, str(b.get("branch", "") or ""),
                                 reference=str(b.get("reference", "") or ""),
                                 note=str(b.get("note", "") or ""))
            out["lines"] = _stocktake_lines(conn, out["reference"])
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, **out})


def _stocktake_lines(conn, reference: str) -> list:
    """The lines of one count, with their variances."""
    return [
        {"sku": r[0], "description": r[1] or "",
         "expected": float(r[2]),
         "counted": float(r[3]) if r[3] is not None else None,
         "variance": float(r[4]) if r[4] is not None else None,
         "on_hand_now": float(r[5]),
         "moved_since": bool(r[6])}
        for r in conn.execute(
            "select sku, description, expected, counted, variance,"
            "       on_hand_now, moved_since"
            "  from public.stocktake_variance"
            " where upper(reference) = %s"
            " order by sku", (reference.strip().upper(),)).fetchall()
    ]


@app.get("/api/stocktake/{reference}")
def read_stocktake(reference: str,
                   claims: Claims = Depends(require)) -> JSONResponse:
    """One count: its lines, what was expected, what was found."""
    try:
        with _ops(claims) as conn:
            head = conn.execute(
                "select s.reference, l.code, s.status, s.opened_at"
                "  from public.stocktakes s"
                "  join public.locations l on l.id = s.location_id"
                " where upper(s.reference) = %s",
                (reference.strip().upper(),)).fetchone()
            if not head:
                return JSONResponse(
                    {"ok": False,
                     "error": f"There is no count {reference} here."}, 404)
            lines = _stocktake_lines(conn, reference)
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({
        "ok": True, "reference": head[0], "branch": head[1],
        "status": head[2],
        "opened_at": head[3].isoformat() if head[3] else None,
        "lines": lines,
    })


@app.post("/api/stocktake/{reference}/count")
async def write_counts(reference: str, request: Request,
                       claims: Claims = Depends(require)) -> JSONResponse:
    """What is on the shelf. Nothing reaches the ledger yet."""
    from engine.operations import count_lines

    b = await request.json()
    counts = b.get("counts")
    if not isinstance(counts, list):
        counts = []
    try:
        with _ops(claims) as conn:
            out = count_lines(conn, reference,
                              [x for x in counts if isinstance(x, dict)])
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, **out})


@app.post("/api/stocktake/{reference}/post")
async def post_counts(reference: str, request: Request,
                      claims: Claims = Depends(require)) -> JSONResponse:
    """Reconcile the ledger to the count, every line together."""
    from engine.operations import post_stocktake

    b = await request.json()
    try:
        with _ops(claims) as conn:
            out = post_stocktake(conn, reference,
                                 note=str(b.get("note", "") or ""))
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, **out})


@app.post("/api/stocktake/{reference}/abandon")
async def drop_counts(reference: str, request: Request,
                      claims: Claims = Depends(require)) -> JSONResponse:
    """Throw a count away. The ledger is untouched."""
    from engine.operations import abandon_stocktake

    b = await request.json()
    try:
        with _ops(claims) as conn:
            out = abandon_stocktake(conn, reference,
                                    why=str(b.get("why", "") or ""))
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, **out})


@app.get("/api/owing")
def what_a_customer_owes(customer: str = "",
                         claims: Claims = Depends(require)) -> JSONResponse:
    """This customer's open invoices, oldest first.

    So a payment can be recorded without anybody knowing an invoice
    number by heart. The Owed screen lists customers, not invoices,
    which is right for deciding who to ring and leaves the person
    taking the call with nothing to allocate against.
    """
    code = (customer or "").strip().upper()
    if not code:
        return JSONResponse({"ok": False, "error": "Which customer?"}, 400)
    try:
        with _ops(claims) as conn:
            who = conn.execute(
                "select id, name from public.customers"
                " where upper(code) = %s", (code,)).fetchone()
            if not who:
                return JSONResponse(
                    {"ok": False,
                     "error": f"There is no customer {code} here."}, 404)
            invoices = [
                {"invoice_no": r[0], "due": r[1].isoformat() if r[1] else None,
                 "amount": float(r[2]), "paid": float(r[3]),
                 "outstanding": float(r[4])}
                for r in conn.execute(
                    "select invoice_no, due_date, amount, paid, outstanding"
                    "  from public.invoice_settlement"
                    " where customer_id = %s and outstanding > 0"
                    # Oldest first, because that is the order money is
                    # applied in unless somebody says otherwise.
                    " order by due_date nulls last, invoice_no",
                    (who[0],)).fetchall()
            ]
            account = conn.execute(
                "select unallocated from public.customer_account"
                " where customer_id = %s", (who[0],)).fetchone()
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({
        "ok": True, "customer": code, "name": who[1],
        "on_account": float(account[0]) if account else 0.0,
        "invoices": invoices,
    })


@app.post("/api/payment")
async def take_a_payment(request: Request,
                         claims: Claims = Depends(require)) -> JSONResponse:
    """Money in, against the invoices it settles."""
    from engine.approvals import Hold, gate
    from engine.operations import take_payment

    b = await request.json()

    def num(key):
        raw = b.get(key)
        if raw in (None, ""):
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    allocate = b.get("allocate")
    if not isinstance(allocate, list):
        allocate = []
    try:
        with _ops(claims) as conn:
            gate(conn, "payment", dict(b))
            out = take_payment(
                conn, str(b.get("customer", "") or ""),
                b.get("amount"),
                received_on=str(b.get("received_on", "") or "") or None,
                currency=str(b.get("currency", "") or ""),
                fx=num("fx_rate"),
                method=str(b.get("method", "") or ""),
                reference=str(b.get("reference", "") or ""),
                note=str(b.get("note", "") or ""),
                allocate=[x for x in allocate if isinstance(x, dict)],
                client_ref=str(b.get("client_ref", "") or "")
                .strip()[:200] or None)
    except Hold as hold:
        return _held(claims, hold)
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, **out})


@app.get("/api/history")
def recent_history(limit: int = 60,
                   claims: Claims = Depends(require)) -> JSONResponse:
    """What has been typed over lately, across the business.

    One screen answering "who changed that?", which until now had no
    answer at all for anything but a shipment's weight. Newest
    first, because the question is nearly always about something
    that moved recently.
    """
    try:
        with _ops(claims) as conn:
            rows = [
                {"at": r[0].isoformat(), "record": r[1] or "",
                 "kind": r[2], "field": r[3], "was": r[4],
                 "became": r[5], "who": r[6]}
                for r in conn.execute(
                    "select changed_at, record_label, table_name, field,"
                    "       was, became, changed_by_email"
                    "  from public.record_history"
                    " order by changed_at desc limit %s",
                    (max(1, min(int(limit or 60), 500)),)).fetchall()
            ]
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, "rows": rows})


@app.get("/api/what-happened")
def what_happened(limit: int = 200, subject: str = "", who: str = "",
                  claims: Claims = Depends(require)) -> JSONResponse:
    """Changes and sign-ins on one timeline.

    The endpoint above answers "what was typed over lately". This
    answers the question an access review actually asks, which needs
    both halves: who has been getting in, and what they did once
    they were. Read separately they mean holding two orderings in
    your head to work out what happened on Tuesday.
    """
    cap = max(1, min(int(limit or 200), 1000))
    where, args = [], []
    if subject.strip():
        where.append("subject = %s")
        args.append(subject.strip())
    if who.strip():
        where.append("who = %s")
        args.append(who.strip())
    clause = (" where " + " and ".join(where)) if where else ""
    try:
        with _ops(claims) as conn:
            rows = [
                {"at": r[0].isoformat(), "sort": r[1], "subject": r[2],
                 "record": r[3] or "", "field": r[4] or "",
                 "was": r[5], "became": r[6], "who": r[7] or ""}
                for r in conn.execute(
                    "select at, sort, subject, record, field, was,"
                    "       became, who from public.what_happened"
                    + clause + " order by at desc limit %s",
                    (*args, cap)).fetchall()]
            # What a reviewer picks from, rather than typing a table
            # name they would have to know.
            subjects = [r[0] for r in conn.execute(
                "select distinct subject from public.what_happened"
                " order by subject").fetchall()]
            people = [r[0] for r in conn.execute(
                "select distinct who from public.what_happened"
                " where who is not null and who <> ''"
                " order by who").fetchall()]
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({
        "ok": True, "rows": rows, "subjects": subjects,
        "people": people,
        "sign_ins": sum(1 for r in rows if r["sort"] == "sign-in"),
        "changes": sum(1 for r in rows if r["sort"] == "change"),
        "truncated": len(rows) >= cap,
    })


@app.get("/api/receiving/plan")
def receiving_plan(shipment: str = "",
                   claims: Claims = Depends(require)) -> JSONResponse:
    """What a shipment could be carrying, and how much is still due.

    The one-line form asks the same question for one item at one
    branch. This asks it for a whole container, so the receiving page
    opens with the lines already on it and the only thing typed is
    what actually turned up.

    Scoped the way the one-line form is scoped: an order whose
    supplier is not this shipment's supplier is not offered, because
    receiving one supplier's goods onto another's shipment allocates
    the wrong freight to the wrong inventory and says nothing.
    """
    reference = (shipment or "").strip().upper()
    if not reference:
        return JSONResponse(
            {"ok": False, "error": "Say which shipment arrived."}, 400)
    try:
        with _ops(claims) as conn:
            head = conn.execute(
                "select s.reference, s.status, s.mode, s.eta,"
                "       coalesce(sup.name, '')"
                "  from public.shipments s"
                "  left join public.suppliers sup on sup.id = s.supplier_id"
                " where upper(s.reference) = %s", (reference,)).fetchone()
            if not head:
                return JSONResponse(
                    {"ok": False,
                     "error": f"There is no shipment {reference} here."},
                    404)
            lines = [
                {"sku": r[0], "description": r[1] or "", "branch": r[2],
                 "po_number": r[3], "ordered": float(r[4]),
                 "received": float(r[5]), "outstanding": float(r[6]),
                 "unit_price": float(r[7]), "currency": r[8],
                 "fx_rate": float(r[9])}
                for r in conn.execute(
                    "select i.sku, i.description, l.code, o.po_number,"
                    "       o.ordered, o.received, o.outstanding,"
                    "       pl.unit_price, o.currency, o.fx_rate"
                    "  from public.po_outstanding o"
                    "  join public.po_lines pl on pl.id = o.po_line_id"
                    "  join public.items i on i.id = o.item_id"
                    "  join public.locations l on l.id = o.location_id"
                    # Only the orders this shipment may carry, which is
                    # the view that already knows the supplier rule.
                    "  join public.shipment_for_order sf"
                    "    on sf.po_number = o.po_number"
                    "   and upper(sf.reference) = %s"
                    " where o.outstanding > 0"
                    "   and o.status not in ('cancelled', 'closed')"
                    " order by i.sku", (reference,)).fetchall()
            ]
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({
        "ok": True,
        "shipment": {"reference": head[0], "status": head[1],
                     "mode": head[2],
                     "eta": head[3].isoformat() if head[3] else None,
                     "supplier": head[4]},
        "lines": lines,
    })


@app.post("/api/receive/many")
async def receive_many(request: Request,
                       claims: Claims = Depends(require)) -> JSONResponse:
    """A whole delivery, as one document. All of it or none of it.

    Half a container recorded is worse than none: the stock is wrong
    in a way that looks right, and nothing on any screen says which
    half is missing. One connection, one transaction, so a refusal on
    line six takes lines one to five with it.
    """
    from engine.operations import NotAllowed, receive

    b = await request.json()
    lines = b.get("lines")
    if not isinstance(lines, list):
        lines = []
    lines = [x for x in lines if isinstance(x, dict)]
    if not lines:
        return JSONResponse(
            {"ok": False,
             "error": "There are no lines on this delivery."}, 400)

    shipment = str(b.get("shipment", "") or "")
    grn = str(b.get("grn", "") or "")
    when = str(b.get("when", "") or "") or None
    ref = str(b.get("client_ref", "") or "").strip()[:180] or None

    def num(row, key):
        raw = row.get(key)
        if raw in (None, ""):
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    try:
        with _ops(claims) as conn:
            out = []
            for n, row in enumerate(lines, 1):
                try:
                    out.append(receive(
                        conn, str(row.get("sku", "") or ""),
                        str(row.get("branch", "") or ""),
                        row.get("qty"),
                        num(row, "unit_cost"),
                        po=str(row.get("po", "") or ""),
                        shipment=str(row.get("shipment") or shipment),
                        batch=str(row.get("batch", "") or ""),
                        expiry=str(row.get("expiry", "") or "") or None,
                        when=when,
                        weight=num(row, "weight"),
                        volume=num(row, "volume"),
                        currency=str(row.get("currency", "") or ""),
                        fx=num(row, "fx_rate"),
                        grn=grn,
                        note=str(row.get("note", "") or ""),
                        # Per line, so a repeated submission of the
                        # whole delivery lands nothing twice -- and a
                        # line added between the two attempts still
                        # lands once.
                        client_ref=f"{ref}:{n}" if ref else None))
                except NotAllowed as exc:
                    # Named by its place in the form. "There is no item
                    # NOPE-9" in a list of eight rows leaves somebody
                    # counting down it to find which one.
                    raise NotAllowed(f"Line {n}: {exc}") from None
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, "lines": len(out), "received": out})


@app.post("/api/order")
async def raise_purchase_order(
        request: Request,
        claims: Claims = Depends(require)) -> JSONResponse:
    """Place an order and its lines together, or place neither."""
    from engine.operations import raise_order

    b = await request.json()

    def num(key):
        raw = b.get(key)
        if raw in (None, ""):
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    lines = b.get("lines")
    if not isinstance(lines, list):
        lines = []
    try:
        with _ops(claims) as conn:
            out = raise_order(
                conn, str(b.get("po_number", "") or ""),
                branch=str(b.get("branch", "") or ""),
                supplier=str(b.get("supplier", "") or ""),
                currency=str(b.get("currency", "") or ""),
                fx=num("fx_rate"),
                expected=str(b.get("expected_at", "") or "") or None,
                ordered=str(b.get("ordered_at", "") or "") or None,
                note=str(b.get("note", "") or ""),
                lines=[x for x in lines if isinstance(x, dict)])
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, **out})


@app.post("/api/adjust")
async def adjust_count(request: Request,
                       claims: Claims = Depends(require)) -> JSONResponse:
    """A stock take. Takes the count, not the difference."""
    from engine.approvals import Hold, gate
    from engine.operations import adjust

    b = await request.json()
    try:
        with _ops(claims) as conn:
            asked = {"sku": str(b.get("sku", "")),
                     "branch": str(b.get("branch", "")),
                     "counted": b.get("counted"),
                     "note": str(b.get("note", "")),
                     "client_ref": str(b.get("client_ref", "") or "")
                     .strip()[:200] or None}
            gate(conn, "adjust", asked)
            out = adjust(conn, asked["sku"], asked["branch"],
                         asked["counted"], note=asked["note"],
                         client_ref=asked["client_ref"])
    except Hold as hold:
        return _held(claims, hold)
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, **out})


@app.post("/api/transfer")
async def transfer_stock(request: Request,
                         claims: Claims = Depends(require)) -> JSONResponse:
    """Between two branches: two rows, both or neither."""
    from engine.operations import transfer

    b = await request.json()
    try:
        with _ops(claims) as conn:
            out = transfer(conn, str(b.get("sku", "")),
                           str(b.get("from", "")), str(b.get("to", "")),
                           b.get("qty"), note=str(b.get("note", "")),
                           client_ref=str(b.get("client_ref", "") or "")
                           .strip()[:200] or None)
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, **out})


@app.get("/api/line/history")
def line_history(request: Request, sku: str, branch: str,
                 claims: Claims = Depends(require)) -> JSONResponse:
    """What has happened to this line. The panel asks for it on open."""
    from engine.operations import history

    try:
        with _ops(claims) as conn:
            # The receipts behind it, so the drawer can offer to
            # correct one. Live lines only: a line already superseded
            # by a correction is not the one to correct again, and
            # the chain stays readable that way.
            receipts = [
                {"grn": r[0], "batch": r[1], "qty": float(r[2]),
                 "unit_price": float(r[3]),
                 "currency": r[4], "fx_rate": float(r[5]),
                 "received_at": r[6].isoformat() if r[6] else None,
                 "corrects": bool(r[7])}
                for r in conn.execute(
                    "select g.grn_number, gl.batch, gl.qty, gl.unit_price,"
                    "       gl.currency, gl.fx_rate, g.received_at,"
                    "       gl.supersedes is not null"
                    "  from public.grn_lines_live gl"
                    "  join public.goods_receipts g on g.id = gl.grn_id"
                    "  join public.items i on i.id = gl.item_id"
                    "  join public.locations l on l.id = g.location_id"
                    " where i.sku = %s and l.code = %s"
                    " order by g.received_at desc, g.grn_number"
                    " limit 40", (sku, branch)).fetchall()
            ]
            # And what somebody typed over on the item itself. A
            # movement says the stock moved; this says the lead time
            # went from 120 to 12, which is why the reorder point
            # moved without any stock moving at all.
            edits = [
                {"at": r[0].isoformat(), "field": r[1], "was": r[2],
                 "became": r[3], "who": r[4]}
                for r in conn.execute(
                    "select h.changed_at, h.field, h.was, h.became,"
                    "       h.changed_by_email"
                    "  from public.record_history h"
                    "  join public.items i on i.sku = %s"
                    " where h.table_name = 'items'"
                    "   and h.record_label = i.sku"
                    " order by h.changed_at desc limit 20",
                    (sku,)).fetchall()
            ]
            return JSONResponse({"ok": True,
                                 "movements": history(conn, sku, branch),
                                 "receipts": receipts,
                                 "edits": edits})
    except Exception as exc:
        return _op_error(exc)


@app.get("/api/state")
def state(request: Request) -> dict:
    """Everything the screen needs, in one response.

    One request rather than six, because every view is a different cut
    of the same question. Six requests would be six chances for the cuts
    to disagree with each other on screen.

    Who is asking decides what comes back. A visitor gets the sample
    importer, which is how the product can be looked at before anyone
    has an account. Someone signed in gets their own rows -- including
    when there are none, which is the whole point: showing a new
    customer a fictional company's healthy numbers and calling it their
    dashboard is the worst of the three outcomes, because it is the one
    they might believe.
    """
    from datetime import date as _date

    claims = who(request)
    if claims is None:
        return api.state_payload()

    try:
        from engine.db.snapshot import read
        from engine.db.supabase import NotConfigured, database

        with database().as_user(claims.user_id) as conn:
            snap = read(conn, _date.today())
            row = conn.execute(
                "select settings from public.organisations "
                "order by created_at limit 1").fetchone()
            settings = row[0] if row else {}
            th = thresholds_for(settings)
    except NotConfigured:
        return api.state_payload()
    except Exception:
        # A database that is down must say so rather than quietly
        # falling back to the sample importer, which would show a
        # signed-in person someone else's figures and no warning.
        return {"error": "the database is unreachable", "source": "Error",
                "stock": [], "shipments": [], "decisions": [],
                "branches": ["ALL"], "line": {}, "currency": "PKR",
                "asof": _date.today().isoformat()}

    money_scale = (settings or {}).get("scale", "indian")
    currency = (settings or {}).get("currency") or snap.currency
    if snap.is_empty:
        return api.empty_payload(_date.today(), currency, money_scale)

    return api.state_payload(as_of=_date.today(), items=snap.items,
                             demand=snap.demand, source="Your data",
                             currency=currency, thresholds=th,
                             scale=money_scale)


XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _xlsx(book, filename: str) -> Response:
    import io

    buf = io.BytesIO()
    book.save(buf)
    return Response(
        content=buf.getvalue(),
        media_type=XLSX,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/model")
def data_model() -> JSONResponse:
    """What the workbook is, sheet by sheet.

    Served rather than written into the browser, because the list that
    describes the sheets and the code that reads them have to be the
    same list. The template this application used to offer was built
    by a different file; it shared six sheet names out of twenty-four
    and this importer refused it.
    """
    from engine.importer import REQUIRED_SHEETS, SHEET_MODEL

    return JSONResponse({
        "sheets": [
            dict(m, required=m["sheet"] in REQUIRED_SHEETS
                 or m["sheet"] == "Sales history",
                 tables=list(m["tables"]))
            for m in SHEET_MODEL
        ],
    })


@app.get("/api/template.xlsx")
def template() -> Response:
    """The empty workbook: every sheet Landed reads, no rows.

    This endpoint used to serve a different builder entirely, and the
    file it produced was refused by this application's own importer --
    "These sheets are missing: Items, Stock". It shared six sheet names
    out of twenty-four. Anybody who downloaded the template, filled it
    in and uploaded it hit a wall on the first thing they ever did.

    Both files come from one builder now. A template assembled
    separately drifts from the importer the moment a column changes,
    which is exactly how that happened.
    """
    from tools.make_import_workbook import blank

    return _xlsx(blank(), "landed-template.xlsx")


@app.get("/api/sample.xlsx")
def sample() -> Response:
    """The same sheets with an invented importer's figures in them.

    Worth having beside the empty one: a column makes more sense with
    a plausible value under it than with a header alone, and somebody
    deciding whether to buy this can upload it and see every screen
    populated without typing anything.
    """
    from tools.make_import_workbook import build

    return _xlsx(build("meridian", 7), "landed-sample.xlsx")


@app.get("/api/workbook.xlsx")
def workbook() -> Response:
    """Kept because links to it exist. It is the template."""
    return template()


@app.get("/sign-in", response_class=HTMLResponse)
def sign_in_page(request: Request) -> Response:
    """Already signed in? Then this page is not what they wanted."""
    if who(request) is not None:
        return RedirectResponse("/", status_code=303)
    return FileResponse(STATIC / "sign-in.html")


@app.get("/", response_class=HTMLResponse)
def index(request: Request) -> Response:
    """The app, or the gate.

    Decided on the server. Serving the app shell and letting it discover
    it has no session means a signed-out visitor watches the interface
    appear and then get taken away, and for a moment the page is asking
    the browser to render a tenant's screen with no tenant behind it.

    When auth is not configured at all the app still opens, on sample
    data, so the thing can be looked at before Supabase exists.
    """
    if auth().configured and who(request) is None:
        return RedirectResponse("/sign-in", status_code=303)
    return FileResponse(STATIC / "index.html")


# ───────────────────────────────────────────────────────── the platform
#
# One endpoint lists the modules and one runs a module. Both read the
# registry in engine/platform.py rather than a list of their own, so a
# module cannot exist in the rail and not in the API, or the reverse.


def _standing(conn, claims) -> tuple[str, set[str], dict]:
    """This person's role here, what the organisation has licensed, and
    its settings.

    Role comes from the membership rather than from anything the
    browser sent. A role in a request body is a role the browser can
    edit, and the modules this gates include payroll and the
    statements.

    An organisation with no entitlement rows at all is treated as
    having licensed everything. That is deliberate for now: billing
    does not exist, so an empty table means nobody has sold them
    anything yet rather than that they bought nothing, and the
    alternative is a product that shows a new account thirteen locked
    doors.
    """
    row = conn.execute(
        "select m.role from public.memberships m"
        "  join public.organisations o on o.id = m.org_id"
        " where m.user_id = auth.uid() and m.status = 'active'"
        " order by o.created_at limit 1"
    ).fetchone()
    role = row[0] if row else "staff"

    licensed = {
        r[0] for r in conn.execute(
            "select module from public.entitlements"
            " where status in ('active','trial')"
            "   and (valid_until is null or valid_until >= current_date)"
        ).fetchall()
    }
    settings = conn.execute(
        "select settings from public.organisations order by created_at limit 1"
    ).fetchone()
    return role, licensed, (settings[0] if settings and settings[0] else {})


@app.get("/api/modules")
def list_modules(claims: Claims = Depends(require)) -> JSONResponse:
    """The rail: every module, with the state that explains it.

    Four states, and the middle two are the point. `ready` has what it
    needs. `waiting` is licensed and permitted but has no figures yet,
    and says which record types are missing. `locked` is not licensed.
    A module the role may not open is not in the response at all --
    somebody who may not read the books should not be told the books
    exist.
    """
    from engine.db.supabase import NotConfigured, database
    from engine.platform import SECTIONS, catalogue

    try:
        with database().as_user(claims.user_id) as conn:
            role, licensed, _ = _standing(conn, claims)
            from engine.db import snapshot
            present = snapshot.present(conn)
            branches = [
                {"code": c, "name": n}
                for c, n in conn.execute(
                    "select code, name from public.locations"
                    " where is_active order by code").fetchall()
            ]
    except NotConfigured:
        return JSONResponse({"error": "the database is not configured"}, 503)
    except Exception as exc:
        return JSONResponse(
            {"error": "the database is unreachable", "detail": str(exc)[:200]},
            503)

    return JSONResponse({
        "role": role,
        "branches": branches,
        "sections": [{"id": i, "label": l} for i, l in SECTIONS],
        "modules": catalogue(
            present=present, role=role,
            licensed=licensed if licensed else None),
        "present": sorted(present),
    })


# Which screen an insight sends you to. The engine names the domain it
# came from, which is the shape of the problem; the rail names modules,
# which is where somebody goes to do something about it. Transfers are
# the one that is not a rename: a transfer is two branches of stock, so
# it belongs on the stock screen and there is no module of its own.
INSIGHT_MODULE = {
    "stock": "stock",
    "transfers": "stock",
    "purchasing": "buy",
    "forecast": "demand",
    "cash": "cash",
    "receivables": "money",
    "equipment": "equipment",
    "service": "service",
    "data": "quality",
}


@app.get("/api/today")
def read_today(claims: Claims = Depends(require)) -> JSONResponse:
    """What is worth a morning, across every module, in money order.

    The ranking has existed in engine/report.py since the beginning
    and went into the command-line report and nowhere else. It is the
    only thing that reads all fourteen modules at once and says which
    one to open first.

    Whole business, never a branch: the point of the list is that it
    sees across branches as well as across modules -- the transfer
    that avoids an import is visible only from above both ends.
    """
    from engine.db.supabase import NotConfigured, database
    from engine.platform import for_role
    from web.facts import Facts
    from web.modules import insights

    try:
        with database().as_user(claims.user_id) as conn:
            role, licensed, settings = _standing(conn, claims)
            allowed = {m.id for m in for_role(role)
                       if not licensed or m.id in licensed}
            facts = Facts(
                conn,
                thresholds=thresholds_for(settings),
                currency=str(settings.get("currency") or "PKR"),
                branch=None,
            )
            rows = insights(facts)
            # A role that may not open the books should not be handed
            # a line about them on the way in. The gate is the same
            # one the rail uses, read through the domain the insight
            # came from.
            rows = [r for r in rows
                    if INSIGHT_MODULE.get(r.get("domain")) in allowed]
            balance_known = facts.opening_balance is not None
    except NotConfigured:
        return JSONResponse({"error": "the database is not configured"}, 503)
    except Exception as exc:
        return JSONResponse(
            {"error": "the database is unreachable", "detail": str(exc)[:200]},
            503)

    return JSONResponse({
        "currency": str(settings.get("currency") or "PKR"),
        "balance_known": balance_known,
        "insights": [dict(r, module=INSIGHT_MODULE.get(r.get("domain")))
                     for r in rows],
    })


@app.get("/api/home")
def read_home(branch: str = "",
              claims: Claims = Depends(require)) -> JSONResponse:
    """Every module the role may see, in one figure each.

    One request rather than fourteen, and one Facts instance rather
    than fourteen, because Facts reads each record type once and
    lazily -- so the whole home screen costs roughly what the most
    expensive single module costs, not fourteen times it.

    A module that throws is reported as a module that threw. Fourteen
    runners over whatever happens to be in the database is exactly the
    situation where one bad record should not blank the home screen,
    and a card that says it could not be read is more useful than a
    card that is quietly missing.
    """
    from engine.db.supabase import NotConfigured, database
    from engine.platform import BY_ID, SECTIONS, for_role
    from web.facts import Facts
    from web.modules import headline, run

    try:
        with database().as_user(claims.user_id) as conn:
            role, licensed, settings = _standing(conn, claims)
            from engine.db import snapshot
            present = snapshot.present(conn)
            wanted = (branch or "").strip().upper()
            allowed = [m for m in for_role(role)
                       if not licensed or m.id in licensed]
            facts_all = Facts(
                conn,
                thresholds=thresholds_for(settings),
                currency=str(settings.get("currency") or "PKR"),
                branch=None,
            )
            facts_one = Facts(
                conn,
                thresholds=thresholds_for(settings),
                currency=str(settings.get("currency") or "PKR"),
                branch=wanted or None,
            ) if wanted else facts_all

            cards = []
            for m in allowed:
                card = {
                    "id": m.id, "name": m.name, "title": m.title,
                    "blurb": m.blurb, "section": m.section,
                    "group_level": m.group_level,
                    "missing": list(m.missing(present)),
                }
                if m.missing(present):
                    card["state"] = "waiting"
                    cards.append(card)
                    continue
                facts = facts_all if m.group_level else facts_one
                try:
                    payload = run(m.id, facts)
                    card["head"] = headline(m.id, payload.get("data"))
                    card["state"] = "ready" if card["head"] else "waiting"
                except Exception as exc:  # noqa: BLE001 - reported, not raised
                    card["state"] = "broken"
                    card["detail"] = str(exc)[:160]
                cards.append(card)
    except NotConfigured:
        return JSONResponse({"error": "the database is not configured"}, 503)
    except Exception as exc:
        return JSONResponse(
            {"error": "the database is unreachable", "detail": str(exc)[:200]},
            503)

    return JSONResponse({
        "currency": str(settings.get("currency") or "PKR"),
        "branch": wanted or None,
        "sections": [{"id": i, "label": l} for i, l in SECTIONS],
        "cards": cards,
    })


@app.get("/api/module/{module_id}")
def read_module(module_id: str, branch: str = "",
                claims: Claims = Depends(require)) -> JSONResponse:
    """One module's figures.

    The role gate is here rather than only in the rail, because a rail
    that hides a module is a hidden link and not a permission. The
    policies refuse the rows underneath as well, so this is the second
    of two gates and not the only one.
    """
    from engine.db.supabase import NotConfigured, database
    from engine.platform import BY_ID, for_role
    from web.facts import Facts
    from web.modules import run

    if module_id not in BY_ID:
        raise HTTPException(404, f"There is no {module_id} module.")

    try:
        with database().as_user(claims.user_id) as conn:
            role, licensed, settings = _standing(conn, claims)
            if module_id not in {m.id for m in for_role(role)}:
                raise HTTPException(
                    403, f"A {role} cannot open this module.")
            if licensed and module_id not in licensed:
                raise HTTPException(
                    402, f"This organisation has not licensed {module_id}.")
            # A group-level module ignores the branch rather than
            # pretending to honour it. There is no Karachi balance
            # sheet unless somebody keeps one, one bank balance serves
            # the whole business, and a transfer has two ends -- so
            # narrowing those would not make them more accurate, it
            # would make them wrong. The response says which happened,
            # so the screen can state its scope instead of implying
            # one.
            module = BY_ID[module_id]
            wanted = (branch or "").strip().upper()
            applied = wanted if (wanted and not module.group_level) else ""
            facts = Facts(
                conn,
                thresholds=thresholds_for(settings),
                currency=str(settings.get("currency") or "PKR"),
                branch=applied or None,
            )
            payload = run(module_id, facts)
            payload["branch"] = applied or None
            payload["branch_asked"] = wanted or None
            payload["can_narrow"] = not module.group_level
    except NotConfigured:
        return JSONResponse({"error": "the database is not configured"}, 503)
    except HTTPException:
        raise
    except Exception as exc:
        # The message, not the class. Twice now a failure has reached a
        # person as the name of a Python exception, which tells them
        # nothing and tells us only slightly more.
        return JSONResponse(
            {"error": "that module could not be read",
             "detail": str(exc)[:300]}, 500)
    return JSONResponse(payload)


# ───────────────────────────────────────────────── people in the business
#
# An organisation has had one member since migration 0001: whoever
# created it. These five routes are the rest of it.
#
# No email is sent. Sending one needs the Supabase admin key, which is
# server-side only and would make inviting somebody depend on a
# credential this app deliberately does not hold at request time. So an
# invite is a row, and the person inviting shares the sign-up link
# themselves -- which is also honest about what happens next, because
# the invite is claimed by a trigger when that address signs up. The
# response says so rather than letting somebody wait for a mail that
# was never going to arrive.

ROLES = ("owner", "manager", "staff", "accountant")

ROLE_BLURB = {
    "owner": "Everything, including the books, payroll and who else is here.",
    "manager": "Stock, buying, cash, customers and the pipeline. Not the "
               "books or payroll.",
    "accountant": "The books, payroll, cash and what you are owed. Not the "
                  "pipeline.",
    "staff": "Stock, shipments, customers and service. No money.",
}


@app.get("/api/users")
def list_users(claims: Claims = Depends(require)) -> JSONResponse:
    """Who is in this organisation, and who has been asked.

    Members and pending invites in one response because they are one
    list on the screen: somebody invited yesterday who has not signed
    up yet is part of the answer to "who has access".
    """
    from engine.db.supabase import NotConfigured, database
    from engine.platform import for_role

    try:
        with database().as_user(claims.user_id) as conn:
            role, _licensed, _settings = _standing(conn, claims)
            branches = {
                str(i): {"code": c, "name": n}
                for i, c, n in conn.execute(
                    "select id, code, name from public.locations"
                    " where is_active order by code").fetchall()
            }
            members = [
                {
                    "user_id": str(r[0]),
                    "role": r[1],
                    # The membership's own copy, kept because
                    # auth.users is not readable by a tenant and an
                    # owner who cannot tell one staff member from
                    # another cannot administer access -- which is
                    # the whole purpose of this screen. The caller's
                    # own address comes from their verified claims,
                    # which cannot be stale.
                    "email": (claims.email if str(r[0]) == str(
                        claims.user_id) else r[5]),
                    "is_you": str(r[0]) == str(claims.user_id),
                    "locations": [str(x) for x in (r[2] or [])],
                    "status": r[3],
                    "since": r[4].isoformat() if r[4] else None,
                }
                for r in conn.execute(
                    "select user_id, role, location_ids, status,"
                    "       created_at, email"
                    "  from public.memberships order by created_at"
                ).fetchall()
            ]
            invites = [
                {
                    "id": str(r[0]), "email": r[1], "role": r[2],
                    "locations": [str(x) for x in (r[3] or [])],
                    "invited": r[4].isoformat() if r[4] else None,
                    "expires": r[5].isoformat() if r[5] else None,
                    "expired": r[6],
                }
                for r in conn.execute(
                    "select id, email, role, location_ids, created_at,"
                    "       expires_at, expires_at <= clock_timestamp()"
                    "  from public.invites"
                    " where accepted_at is null and revoked_at is null"
                    " order by created_at desc"
                ).fetchall()
            ]
    except NotConfigured:
        return JSONResponse({"error": "the database is not configured"}, 503)
    except Exception as exc:
        return JSONResponse(
            {"error": "the people list could not be read",
             "detail": str(exc)[:200]}, 503)

    return JSONResponse({
        "role": role,
        "can_invite": role in ("owner", "manager"),
        "can_change": role == "owner",
        "members": members,
        "invites": invites,
        "branches": branches,
        "roles": [
            {"id": r, "blurb": ROLE_BLURB[r],
             "modules": [m.id for m in for_role(r)]}
            for r in ROLES
        ],
    })


@app.post("/api/invite")
async def create_invite(request: Request,
                        claims: Claims = Depends(require)) -> JSONResponse:
    """Ask somebody into this organisation, with a role and a branch scope.

    The address is folded here as well as constrained in the schema,
    because the fold is what makes the invite findable when they sign
    up -- GoTrue does not normalise it, so an invite to `Ahmed@x.test`
    matched against a stored `Ahmed@x.test` would be dead on arrival
    with no error anywhere to explain why they have a login and no
    organisation.
    """
    from engine.db.supabase import database

    body = await request.json()
    email = str(body.get("email", "")).strip().lower()
    role = str(body.get("role", "")).strip().lower()
    locations = body.get("locations") or []

    problems = []
    if "@" not in email or email.startswith("@") or email.endswith("@"):
        problems.append("That does not look like an email address.")
    if role not in ROLES:
        problems.append(f"Role has to be one of {', '.join(ROLES)}.")
    if not isinstance(locations, list):
        problems.append("Branches have to be a list.")
    if problems:
        return JSONResponse({"ok": False, "problems": problems}, 400)

    with database().as_user(claims.user_id) as conn:
        # Checked here so the answer is a sentence rather than a
        # constraint name. The policies refuse it as well, which is
        # what actually enforces it.
        standing, _licensed, _settings = _standing(conn, claims)
        if standing not in ("owner", "manager"):
            return JSONResponse(
                {"ok": False,
                 "problems": [f"A {standing} cannot invite people."]}, 403)
        if role == "owner" and standing != "owner":
            return JSONResponse(
                {"ok": False,
                 "problems": ["Only an owner can make somebody an owner."]},
                403)
        try:
            row = conn.execute(
                "insert into public.invites (org_id, email, role,"
                " location_ids, invited_by)"
                " values ((select id from public.organisations"
                "           order by created_at limit 1), %s, %s, %s,"
                "         auth.uid())"
                " returning id, expires_at",
                (email, role, locations),
            ).fetchone()
        except Exception as exc:
            text = str(exc)
            if "invites_live_idx" in text:
                return JSONResponse(
                    {"ok": False,
                     "problems": [f"{email} has already been invited and "
                                  f"has not answered yet."]}, 409)
            return JSONResponse(
                {"ok": False, "problems": ["That invite could not be "
                                           "written."],
                 "detail": text[:200]}, 400)

    return JSONResponse({
        "ok": True, "id": str(row[0]),
        "expires": row[1].isoformat() if row[1] else None,
        # The one thing somebody has to be told, because nothing else
        # will tell them.
        "note": f"No email was sent. Ask {email} to sign up at this "
                f"address with that exact email, and they will land in "
                f"this organisation.",
    })


@app.post("/api/invite/{invite_id}/revoke")
def revoke_invite(invite_id: str,
                  claims: Claims = Depends(require)) -> JSONResponse:
    """Withdraw an invite that has not been accepted.

    Revoked rather than deleted, so the record of having invited
    somebody survives withdrawing it -- and the live-invite index is
    scoped to unrevoked rows, so the same address can be invited again
    afterwards.
    """
    from engine.db.supabase import database

    with database().as_user(claims.user_id) as conn:
        got = conn.execute(
            "update public.invites set revoked_at = clock_timestamp()"
            " where id = %s and accepted_at is null and revoked_at is null"
            " returning email",
            (invite_id,),
        ).fetchone()
    if not got:
        return JSONResponse(
            {"ok": False,
             "error": "That invite is not open, or is not yours to withdraw."},
            404)
    return JSONResponse({"ok": True, "email": got[0]})


@app.post("/api/users/{user_id}/role")
async def change_member(user_id: str, request: Request,
                        claims: Claims = Depends(require)) -> JSONResponse:
    """Change somebody's role or which branches they see.

    An owner cannot act on their own membership: the policies refuse
    it, because the only owner of an organisation demoting themselves
    loses it permanently with nobody left who can let them back in. The
    refusal is translated into a sentence here.
    """
    from engine.db.supabase import database

    body = await request.json()
    role = str(body.get("role", "")).strip().lower()
    locations = body.get("locations")
    if role and role not in ROLES:
        return JSONResponse(
            {"ok": False,
             "problems": [f"Role has to be one of {', '.join(ROLES)}."]}, 400)

    if str(user_id) == str(claims.user_id):
        return JSONResponse(
            {"ok": False,
             "problems": ["You cannot change your own role. Ask another "
                          "owner, so an organisation can never be left "
                          "with nobody who can administer it."]}, 400)

    sets, args = [], []
    if role:
        sets.append("role = %s")
        args.append(role)
    if isinstance(locations, list):
        sets.append("location_ids = %s")
        args.append(locations)
    if not sets:
        return JSONResponse(
            {"ok": False, "problems": ["Nothing to change."]}, 400)

    with database().as_user(claims.user_id) as conn:
        got = conn.execute(
            f"update public.memberships set {', '.join(sets)}"
            " where user_id = %s returning role, location_ids",
            (*args, user_id),
        ).fetchone()
    if not got:
        return JSONResponse(
            {"ok": False,
             "problems": ["That change was refused. Only an owner can "
                          "change a membership."]}, 403)
    return JSONResponse({"ok": True, "role": got[0],
                         "locations": [str(x) for x in (got[1] or [])]})


@app.delete("/api/users/{user_id}")
def remove_member(user_id: str, forget: bool = False,
                  claims: Claims = Depends(require)) -> JSONResponse:
    """Take somebody out of this organisation, history and all.

    The docstring here used to say "nothing they wrote is removed,
    because a ledger that loses rows when a person leaves is not a
    ledger" -- true of the rows and not of the names on them. The
    membership is where the email lives, because auth.users is not
    readable by a tenant, so deleting it turns every change that
    person ever made into "(unknown)" on the history screen. The
    ledger keeps its rows and loses who wrote them, which is the
    half that matters in a review.

    So this refuses by default and points at suspension, which
    withdraws access and keeps the name. `?forget=yes` still does
    it, because a person asking to be forgotten is a request a
    business has to be able to carry out -- and then it says
    plainly what was lost.
    """
    from engine.db.supabase import database

    if str(user_id) == str(claims.user_id):
        return JSONResponse(
            {"ok": False,
             "error": "You cannot remove yourself. Ask another owner."}, 400)

    with database().as_user(claims.user_id) as conn:
        there = conn.execute(
            "select role, coalesce(email, '') from public.memberships"
            " where user_id = %s", (user_id,)).fetchone()
        if there is None:
            return JSONResponse(
                {"ok": False, "error": "Nobody here has that account."},
                404)
        if not forget:
            marks = conn.execute(
                "select count(*) from public.record_changes"
                " where changed_by = %s", (user_id,)).fetchone()[0]
            return JSONResponse(
                {"ok": False,
                 "error":
                     (f"Withdraw their access instead. Removing the "
                      f"membership takes their name off "
                      f"{marks} change{'' if marks == 1 else 's'} in the "
                      f"history, which is the half of it a review "
                      f"needs. Suspending them stops the access and "
                      f"keeps the record."),
                 "suspend": f"/api/member/{user_id}/suspend",
                 "marks": marks}, 409)
        try:
            got = conn.execute(
                "delete from public.memberships where user_id = %s"
                " returning role", (user_id,)).fetchone()
        except Exception as exc:
            if "last owner" in str(exc):
                return JSONResponse(
                    {"ok": False,
                     "error": str(exc).split("CONTEXT:")[0].strip()
                     .replace("\n", " ")}, 400)
            raise
    if not got:
        return JSONResponse(
            {"ok": False,
             "error": "That person was not removed. Only an owner can."}, 403)
    return JSONResponse({"ok": True, "was": got[0], "forgotten": True})


# ──────────────────────────────────────────────── adding one record
#
# Everything in this product arrived one of two ways until now: a
# spreadsheet import, or not at all. That is fine for the first
# afternoon and wrong forever after -- a customer rings, a machine is
# placed, a letter of credit is agreed, and re-importing a workbook to
# record one of them is not a workflow anybody follows.
#
# One declarative table rather than a route per record. Each entry
# names the columns it accepts and how to clean them, so adding a
# record type is a dict entry and not another forty lines that have
# their own ideas about whitespace and missing values. The policies
# decide who may write; this decides what a column can contain.


# The labels in RECORDS below appear inside a sentence -- "X is
# needed", "X has to be a date" -- so they are nouns. The labels a
# person reads on the form itself are in web/static/records.js and are
# free to be conversational: "What it is" is a good field label and a
# bad sentence subject, and "What it is is needed" was what came out
# of sharing one string between the two.


def _txt(v, limit=200):
    s = str(v or "").strip()
    return s[:limit] or None


def _upper(v, limit=40):
    s = _txt(v, limit)
    return s.upper() if s else None


def _lower(v, limit=200):
    s = _txt(v, limit)
    return s.lower() if s else None


def _number(v):
    if v in (None, ""):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        raise ValueError("has to be a number")


def _whole(v):
    n = _number(v)
    return None if n is None else int(n)


def _rate(v):
    """A fraction, not a percentage.

    Somebody typing 5 for five per cent is the commonest way to get a
    payroll figure wrong by twenty times, so anything above 1 is
    refused rather than quietly divided by a hundred -- which would be
    the software deciding what they meant.
    """
    n = _number(v)
    if n is None:
        return None
    if not (0 <= n <= 1):
        raise ValueError("is a fraction between 0 and 1, so five per "
                         "cent is 0.05")
    return n


def _flag(v):
    return bool(v)


def _day(v):
    if v in (None, ""):
        return None
    from datetime import date as _date

    try:
        return _date.fromisoformat(str(v)[:10])
    except ValueError:
        raise ValueError("has to be a date, as YYYY-MM-DD")


def _one_of(*allowed):
    def check(v):
        s = _lower(v, 40)
        if s is None:
            return None
        if s not in allowed:
            raise ValueError(f"has to be one of {', '.join(allowed)}")
        return s
    # Hung on the function so a test can walk the choices a form
    # offers against the check constraint behind them. A list here
    # wider than the constraint turns a refusal naming the field
    # into "one of those values is not one this app allows", which
    # says neither which value nor what it should have been -- and
    # that is how the machine form came to offer three statuses the
    # table refuses.
    check.allowed = allowed
    return check


# name -> (table, {column: (label, cleaner, required)}, extra SQL bits)
RECORDS: dict[str, dict] = {
    "item": {
        "correctable": True,
        "table": "public.items",
        "cols": {
            "sku": ("Code", _txt, True),
            "description": ("A description", _txt, True),
            "category": ("Category", _txt, False),
            "uom": ("Unit", _txt, False),
            "barcode": ("Barcode", _txt, False),
            "lead_time_days": ("Lead time", _number, False),
            "lead_time_days_std": ("Lead-time variation", _number, False),
            "is_clinical_critical": ("Clinically critical", _flag, False),
        },
        "unique": "sku",
    },
    "location": {
        "correctable": True,
        "table": "public.locations",
        "cols": {
            "code": ("Code", _upper, True),
            "name": ("Name", _txt, True),
            "city": ("City", _txt, False),
            "is_warehouse": ("Warehouse", _flag, False),
        },
        "unique": "code",
    },
    "supplier": {
        "correctable": True,
        "table": "public.suppliers",
        "cols": {
            "code": ("Code", _upper, True),
            "name": ("Name", _txt, True),
            "country": ("Country", _upper, False),
            "currency": ("Currency", _upper, False),
            "lead_time_days": ("Lead time", _number, False),
        },
        "unique": "code",
    },
    "customer": {
        "correctable": True,
        "table": "public.customers",
        "cols": {
            "code": ("Code", _upper, True),
            "name": ("Name", _txt, True),
            "city": ("City", _txt, False),
            "payment_terms_days": ("Terms", _whole, False),
            "credit_limit": ("Credit limit", _number, False),
            "is_public_sector": ("Public sector", _flag, False),
            "is_intercompany": ("Inter-company", _flag, False),
            "contact_name": ("Contact", _txt, False),
            "contact_phone": ("Phone", _txt, False),
            "contact_email": ("Email", _lower, False),
        },
        "unique": "code",
    },
    # A shipment and a charge on it. Single rows, so the generic
    # handler takes them; an order is the one of the three that
    # cannot come through here, because a header and its lines have
    # to land together or not at all. See /api/order.
    "shipment": {
        "correctable": True,
        "table": "public.shipments",
        "cols": {
            "reference": ("Reference", _upper, True),
            # Air, sea, road and courier are what the allocator and
            # the freight screen know how to talk about. A fifth word
            # would read through to a screen that has no column for it.
            "mode": ("Mode", _one_of("air", "sea", "road", "courier"),
                     False),
            "status": ("Status", _one_of("booked", "in_transit",
                                         "arrived", "cleared",
                                         "closed"), False),
            "etd": ("Left on", _day, False),
            "eta": ("Due", _day, False),
        },
        "lookup": {
            # Optional on purpose: a consolidation carries several
            # suppliers' goods and belongs to none of them, which is
            # also what makes it valid for any order's receipt.
            "supplier_code": ("supplier_id", "public.suppliers", "code"),
        },
        "unique": "reference",
    },
    "shipment_cost": {
        "correctable": True,
        "table": "public.shipment_costs",
        "cols": {
            "kind": ("Kind", _one_of("freight", "duty", "clearing",
                                     "inland", "bank", "insurance",
                                     "other"), True),
            # The four bases the allocator can actually divide by.
            # "per pallet" is a reasonable thing for an invoice to say
            # and nothing in the ledger counts pallets, so a charge on
            # that basis would land nowhere while the screen reported
            # it as allocated.
            "allocate_by": ("Divided by",
                            _one_of("value", "weight", "volume", "qty"),
                            True),
            "amount": ("Amount", _number, True),
            "currency": ("Currency", _upper, True),
            "fx_rate": ("Rate", _number, True),
            "note": ("Note", _txt, False),
        },
        "lookup": {
            "shipment_reference": ("shipment_id", "public.shipments",
                                   "reference"),
        },
        "requires": ("shipment_id",),
    },
    # A machine placed with a customer, and the jobs against it.
    #
    # Both modules read well and neither could be written to from a
    # screen -- the same gap purchase orders had. An importer who
    # places analysers and sells the reagents for them cannot answer
    # whether a placement has paid for itself if the placement was
    # never recorded, and the equipment module's whole purpose is
    # that question.
    "machine": {
        "correctable": True,
        "table": "public.machines",
        "cols": {
            "machine_key": ("Machine code", _upper, True),
            "model": ("Model", _txt, True),
            "serial_no": ("Serial number", _txt, False),
            "placed_date": ("Placed", _day, False),
            "capital_cost": ("What it cost you", _number, False),
            "contract_months": ("Contract months", _whole, False),
            "expected_monthly_tests": ("Tests a month, expected",
                                       _number, False),
            "revenue_per_test": ("Revenue a test", _number, False),
            # The four the table's check constraint allows, and no
            # more. A list here that is wider than the constraint
            # turns a validation refusal naming the field into a
            # database refusal that says "one of those values is not
            # one this app allows" and does not say which.
            "status": ("Status",
                       _one_of("placed", "returned", "sold", "retired"),
                       False),
        },
        "lookup": {
            "customer_code": ("customer_id", "public.customers", "code"),
            "branch": ("location_id", "public.locations", "code"),
        },
        "unique": "machine_key",
    },
    "service_job": {
        "correctable": True,
        "table": "public.service_jobs",
        "cols": {
            "job_no": ("Job number", _upper, True),
            "opened_date": ("Opened", _day, True),
            "closed_date": ("Closed", _day, False),
            "labour_hours": ("Hours spent", _number, False),
            "labour_hours_billed": ("Hours billed", _number, False),
            "parts_cost": ("Parts, at cost", _number, False),
            "parts_charged": ("Parts, charged", _number, False),
            "is_warranty": ("Under warranty", _flag, False),
            "is_repeat_visit": ("A repeat visit", _flag, False),
            "downtime_days": ("Days down", _number, False),
            "note": ("Note", _txt, False),
        },
        "lookup": {
            "machine": ("machine_id", "public.machines", "machine_key"),
            "branch": ("location_id", "public.locations", "code"),
        },
        "unique": "job_no",
    },
    "commitment": {
        "correctable": True,
        "table": "public.commitments",
        "cols": {
            "label": ("A label", _txt, True),
            "kind": ("Kind", _one_of("lc_settlement", "loan_repayment",
                                     "payroll", "rent", "tax", "supplier",
                                     "other"), True),
            "due_date": ("Due", _day, True),
            "amount": ("Amount", _number, True),
            "is_recurring": ("Recurring", _flag, False),
            "recurs_every_days": ("Recurrence", _whole, False),
        },
    },
    "cash_balance": {
        "table": "public.cash_balances",
        "cols": {
            "as_at": ("A date", _day, True),
            "balance": ("Balance", _number, True),
            "account_label": ("Account", _txt, False),
        },
        # A balance for a day already recorded is a correction, not a
        # second account.
        "upsert": ("org_id, as_at, account_label", ("balance",)),
    },
    "employee": {
        "correctable": True,
        "table": "public.employees",
        "cols": {
            "employee_no": ("Number", _txt, True),
            "name": ("Name", _txt, True),
            "department": ("Department", _txt, False),
            "basic_monthly": ("Basic", _number, True),
            "allowances_monthly": ("Allowances", _number, False),
            "medical_monthly": ("Medical", _number, False),
            "employer_pf_rate": ("Provident, employer", _rate, False),
            "employee_pf_rate": ("Provident, employee", _rate, False),
            "joined": ("Joined", _day, False),
        },
        "unique": "employee_no",
    },
    "opportunity": {
        "correctable": True,
        "table": "public.opportunities",
        "cols": {
            "reference": ("Reference", _txt, True),
            "stage": ("Stage", _one_of("lead", "qualified", "quoted",
                                       "tender_submitted", "won", "lost"),
                      True),
            "value": ("Value", _number, True),
            "expected_close": ("Expected to close", _day, False),
            "quantity": ("Quantity", _number, False),
            "owner_name": ("Owner", _txt, False),
            "source": ("Source", _txt, False),
        },
        # Looked up by the code a person knows rather than by an id
        # they would have to find first.
        "lookup": {
            "customer_code": ("customer_id", "public.customers", "code"),
            "item_sku": ("item_id", "public.items", "sku"),
        },
        "unique": "reference",
    },
    "interaction": {
        "table": "public.interactions",
        "cols": {
            "happened_on": ("A date", _day, True),
            "channel": ("Channel", _one_of("note", "call", "visit", "email",
                                       "whatsapp", "meeting"), False),
            "summary": ("A summary", _txt, True),
            "next_step": ("Next step", _txt, False),
            "next_step_on": ("Next-step date", _day, False),
        },
        "lookup": {
            "customer_code": ("customer_id", "public.customers", "code"),
        },
        "author": "created_by",
    },
}


def _record_refusal(exc, spec: dict, values: dict) -> JSONResponse:
    """A database refusal, as a sentence naming the field.

    A person filling in a form should never be shown a constraint
    name, and a unique violation in particular has an obvious meaning
    worth stating -- that code is already in use -- which
    `items_org_id_sku_key` does not convey.
    """
    text = str(exc)
    if "duplicate key" in text or "unique" in text.lower():
        field = spec.get("unique")
        shown = values.get(field) if field else None
        return JSONResponse(
            {"ok": False,
             "problems": [f"{shown} is already in use." if shown
                          else "That record already exists."]}, 409)
    if "violates row-level security" in text:
        return JSONResponse(
            {"ok": False,
             "problems": ["Your role cannot change this."]}, 403)
    if "violates check constraint" in text:
        return JSONResponse(
            {"ok": False,
             "problems": ["One of those values is not one this app "
                          "allows."]}, 400)
    return JSONResponse(
        {"ok": False, "problems": ["That could not be saved."],
         "detail": text[:200]}, 400)


def _write_record(conn, spec: dict, values: dict):
    """The insert at the end of a record save.

    Lifted out of the handler so a record held for a second person is
    written, on release, by the same code that would have written it
    straight away. A replay that built its own insert would be a
    second place for the upsert rules to drift.
    """
    cols = list(values)
    marks = ", ".join(["%s"] * len(cols))
    sql = (f"insert into {spec['table']} ({', '.join(cols)})"
           f" values ({marks})")
    if spec.get("upsert"):
        target, updates = spec["upsert"]
        sets = ", ".join(f"{c} = excluded.{c}" for c in updates)
        sql += f" on conflict ({target}) do update set {sets}"
    sql += " returning id"
    return conn.execute(sql, tuple(values[c] for c in cols)).fetchone()


@app.post("/api/record/{kind}")
async def add_record(kind: str, request: Request,
                     claims: Claims = Depends(require)) -> JSONResponse:
    """Write one record, or say in words why not.

    Every refusal is a sentence naming the field. A person filling in a
    form should never be shown a constraint name, and a unique
    violation in particular has an obvious meaning worth stating --
    that code is already in use -- which `items_org_id_sku_key` does
    not convey.
    """
    from engine.approvals import Hold, gate
    from engine.db.supabase import NotConfigured, database

    spec = RECORDS.get(kind)
    if spec is None:
        raise HTTPException(404, f"There is no {kind} record to add.")

    body = await request.json()
    values, problems = {}, []
    for col, (label, clean, required) in spec["cols"].items():
        raw = body.get(col)
        try:
            got = clean(raw)
        except ValueError as exc:
            problems.append(f"{label} {exc}.")
            continue
        if got is None and required:
            problems.append(f"{label} is needed.")
            continue
        if got is not None:
            values[col] = got
    if problems:
        return JSONResponse({"ok": False, "problems": problems}, 400)

    try:
        with database().as_user(claims.user_id) as conn:
            org = conn.execute(
                "select id from public.organisations"
                " order by created_at limit 1").fetchone()
            if not org:
                return JSONResponse(
                    {"ok": False,
                     "problems": ["Name your business first."]}, 409)
            values["org_id"] = org[0]

            # Codes a person knows, turned into ids they do not have to.
            for field, (col, table, key) in (spec.get("lookup") or {}).items():
                raw = _txt(body.get(field))
                if not raw:
                    continue
                found = conn.execute(
                    f"select id from {table} where upper({key}) = %s",
                    (raw.upper(),)).fetchone()
                if not found:
                    return JSONResponse(
                        {"ok": False,
                         "problems": [f"No record here has the code "
                                      f"{raw}."]}, 400)
                values[col] = found[0]

            # A lookup can be optional -- a consolidation has no
            # supplier -- or the whole point of the record. A charge
            # with no shipment behind it is not a charge on anything.
            for col in spec.get("requires", ()):
                if col not in values:
                    field = next(
                        (f for f, (c, _t, _k)
                         in (spec.get("lookup") or {}).items() if c == col),
                        col)
                    return JSONResponse(
                        {"ok": False,
                         "problems": [f"{field.replace('_', ' ')} "
                                      f"is needed."]}, 400)

            if spec.get("author"):
                values[spec["author"]] = claims.user_id

            try:
                # A customer record that raises a credit limit may be
                # held for a second person. The gate raises, so a
                # handler cannot report a held action as done by
                # forgetting to look at a flag.
                if kind == "customer":
                    gate(conn, "credit_limit",
                         {"record": kind, "values": values,
                          "code": values.get("code", "")})
                row = _write_record(conn, spec, values)
            except Hold as hold:
                return _held(claims, hold)
            except Exception as exc:
                return _record_refusal(exc, spec, values)
    except NotConfigured:
        return JSONResponse({"error": "the database is not configured"}, 503)

    return JSONResponse({"ok": True, "id": str(row[0]), "kind": kind})


# ------------------------------------------------------ two people
#
# A held action and the rule that held it. The queue is readable by
# everybody in the business on purpose: a queue only its approvers can
# see is one where the person who raised the request cannot tell
# whether it is still waiting, so they raise it again.


@app.get("/api/approvals")
def held_actions(limit: int = 80,
                 claims: Claims = Depends(require)) -> JSONResponse:
    """What is waiting, what was decided, and who by."""
    from engine.approvals import kinds

    cap = max(1, min(int(limit or 80), 300))
    try:
        with _ops(claims) as conn:
            rows = [
                {"id": str(r[0]), "kind": r[1], "summary": r[2],
                 "amount": None if r[3] is None else float(r[3]),
                 "state": r[4], "requested_at": r[5].isoformat(),
                 "requested_by_email": r[6],
                 "decided_at": r[7].isoformat() if r[7] else None,
                 "decided_by_email": r[8] or "", "why": r[9] or "",
                 "outcome": r[10] or "", "yours_to_decide": bool(r[11])}
                for r in conn.execute(
                    "select id, kind, summary, amount, state,"
                    " requested_at, requested_by_email, decided_at,"
                    " decided_by_email, why, outcome, yours_to_decide"
                    "  from public.approval_queue"
                    " order by (state = 'waiting') desc,"
                    "          requested_at desc limit %s",
                    (cap,)).fetchall()]
            rules = [
                {"kind": r[0],
                 "over_amount": None if r[1] is None else float(r[1])}
                for r in conn.execute(
                    "select kind, over_amount from public.approval_rules"
                    " order by kind").fetchall()]
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, "rows": rows, "rules": rules,
                         "holdable": kinds(),
                         "waiting": sum(1 for r in rows
                                        if r["state"] == "waiting")})


@app.post("/api/approval-rule")
async def set_approval_rule(
        request: Request,
        claims: Claims = Depends(require)) -> JSONResponse:
    """Put a kind of action behind a second person, above an amount."""
    from engine.approvals import set_rule

    b = await request.json()
    try:
        with _ops(claims) as conn:
            out = set_rule(conn, str(b.get("kind", "")),
                           b.get("over_amount"))
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, **out})


async def _decide(approval_id: str, request: Request, claims: Claims,
                  *, approve: bool) -> JSONResponse:
    """Release or refuse one.

    A release that cannot be carried out is not a release that worked,
    and must not leave a row reading as approved. The replay and the
    marking are one transaction, so a failure rolls both back; the
    reason is then written against the request in a second
    transaction, with the request still waiting.
    """
    from engine.approvals import _Failed, decide

    b = {}
    try:
        b = await request.json()
    except Exception:
        pass
    try:
        with _ops(claims) as conn:
            out = decide(conn, approval_id, approve=approve,
                         why=str(b.get("why", "") or ""))
    except _Failed as failed:
        try:
            with _ops(claims) as conn:
                conn.execute(
                    "update public.approvals set outcome = %s"
                    " where id = %s and state = 'waiting'",
                    (f"Could not be carried out: "
                     f"{failed.why[:300]}", approval_id))
        except Exception:
            pass
        return JSONResponse(
            {"ok": False,
             "error": f"Nothing happened -- this could not be carried "
                      f"out now, and is still waiting. {failed.why[:200]}"},
            400)
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, **out})


@app.post("/api/approval/{approval_id}/approve")
async def approve_action(approval_id: str, request: Request,
                         claims: Claims = Depends(require)) -> JSONResponse:
    return await _decide(approval_id, request, claims, approve=True)


@app.post("/api/approval/{approval_id}/decline")
async def decline_action(approval_id: str, request: Request,
                         claims: Claims = Depends(require)) -> JSONResponse:
    return await _decide(approval_id, request, claims, approve=False)


@app.post("/api/approval/{approval_id}/withdraw")
async def withdraw_action(approval_id: str,
                          claims: Claims = Depends(require)) -> JSONResponse:
    """Take back your own request."""
    from engine.approvals import withdraw

    try:
        with _ops(claims) as conn:
            out = withdraw(conn, approval_id)
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, **out})


@app.patch("/api/record/{kind}/{code}")
async def correct_record(kind: str, code: str, request: Request,
                         claims: Claims = Depends(require)) -> JSONResponse:
    """Change a record that is already here.

    Until now every record could be created and none could be
    corrected. A customer entered as "Shifa Trst", a credit limit
    typed with a zero too many, payment terms agreed at 45 days and
    recorded as 30 -- all of it was permanent, and the only way round
    it was a second record with a slightly different code, which is
    how a customer list comes to have four Shifas in it.

    Only the fields named in the body change. Sending the whole
    record back would mean a form that loaded one field and submitted
    twelve blanks would quietly empty the other eleven.

    Not everything is correctable. A payment, a stock movement and a
    receipt are append-only on purpose -- each one is a thing that
    happened, and the fix for a wrong one is a reversal that stays
    visible, not an edit that makes the original disappear.
    """
    from engine.approvals import Hold, gate
    from engine.db.supabase import NotConfigured, database

    spec = RECORDS.get(kind)
    if spec is None:
        raise HTTPException(404, f"There is no {kind} record.")
    if not spec.get("correctable"):
        return JSONResponse(
            {"ok": False,
             "problems": [f"A {kind.replace('_', ' ')} records something "
                          f"that happened, so it is not corrected in "
                          f"place. Reverse it and record it again, so "
                          f"both are visible."]}, 400)

    key = spec.get("unique") or "code"
    body = await request.json()
    if not isinstance(body, dict) or not body:
        return JSONResponse(
            {"ok": False, "problems": ["Nothing to change."]}, 400)

    # Only the fields that were sent, cleaned the same way they are
    # cleaned on the way in. A field cleaned on creation and not on
    # correction is a second set of rules, and the looser one wins.
    unknown = [f for f in body if f not in spec["cols"]
               and f not in (spec.get("lookup") or {})]
    if unknown:
        return JSONResponse(
            {"ok": False,
             "problems": [f"A {kind.replace('_', ' ')} has no "
                          f"{', '.join(sorted(unknown))}."]}, 400)

    values, problems = {}, []
    for col, (label, clean, required) in spec["cols"].items():
        if col not in body:
            continue
        try:
            got = clean(body.get(col))
        except ValueError as exc:
            problems.append(f"{label} {exc}.")
            continue
        if got is None and required:
            problems.append(f"{label} cannot be emptied.")
            continue
        values[col] = got
    if problems:
        return JSONResponse({"ok": False, "problems": problems}, 400)

    try:
        with database().as_user(claims.user_id) as conn:
            found = conn.execute(
                f"select id from {spec['table']}"
                f" where upper({key}) = %s", (code.upper(),)).fetchone()
            if not found:
                return JSONResponse(
                    {"ok": False,
                     "problems": [f"No {kind.replace('_', ' ')} here has "
                                  f"the code {code}."]}, 404)

            for field, (col, table, lkey) in (spec.get("lookup")
                                              or {}).items():
                if field not in body:
                    continue
                raw = _txt(body.get(field))
                if not raw:
                    values[col] = None
                    continue
                hit = conn.execute(
                    f"select id from {table} where upper({lkey}) = %s",
                    (raw.upper(),)).fetchone()
                if not hit:
                    return JSONResponse(
                        {"ok": False,
                         "problems": [f"No record here has the code "
                                      f"{raw}."]}, 400)
                values[col] = hit[0]

            for col in spec.get("requires", ()):
                if col in values and values[col] is None:
                    return JSONResponse(
                        {"ok": False,
                         "problems": [f"{col.replace('_id', '')
                                           .replace('_', ' ')} is "
                                      f"needed."]}, 400)
            if not values:
                return JSONResponse(
                    {"ok": False, "problems": ["Nothing to change."]}, 400)

            try:
                # A credit limit going up waits for a second person
                # here too. Gating creation and not correction would
                # leave the control with a door next to it.
                if kind == "customer" and "credit_limit" in values:
                    gate(conn, "credit_limit",
                         {"correct": kind, "code": code,
                          "values": values,
                          "credit_limit": values["credit_limit"]})
                sets = ", ".join(f"{c} = %s" for c in values)
                row = conn.execute(
                    f"update {spec['table']} set {sets}"
                    f" where id = %s returning id",
                    (*values.values(), found[0])).fetchone()
            except Hold as hold:
                return _held(claims, hold)
            except Exception as exc:
                return _record_refusal(exc, spec, values)
            if row is None:
                return JSONResponse(
                    {"ok": False,
                     "problems": ["Your role cannot change this."]}, 403)
    except NotConfigured:
        return JSONResponse({"error": "the database is not configured"}, 503)

    return JSONResponse({"ok": True, "id": str(row[0]), "kind": kind,
                         "changed": sorted(values)})


@app.post("/api/invoice")
async def raise_an_invoice(request: Request,
                           claims: Claims = Depends(require)) -> JSONResponse:
    """An invoice, and the stock that left to satisfy it.

    One transaction: either the whole invoice lands with its
    movements, or none of it does. An invoice that took the goods off
    the shelf and then failed to save its header would be worse than
    no invoice, because the stock would be gone with nothing to show
    for it.
    """
    from datetime import date as _d

    from engine.operations import raise_invoice

    b = await request.json()
    lines = b.get("lines")
    if not isinstance(lines, list):
        lines = []

    def day(key):
        raw = str(b.get(key, "") or "").strip()
        if not raw:
            return None
        try:
            return _d.fromisoformat(raw)
        except ValueError:
            return None

    try:
        with _ops(claims) as conn:
            out = raise_invoice(
                conn, str(b.get("customer", "") or ""),
                str(b.get("branch", "") or ""),
                [x for x in lines if isinstance(x, dict)],
                invoice_no=str(b.get("invoice_no", "") or ""),
                when=day("invoice_date"), due=day("due_date"),
                terms_days=b.get("terms_days"),
                note=str(b.get("note", "") or ""),
                client_ref=str(b.get("client_ref", "") or "")
                .strip()[:200] or None)
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, **out})


@app.get("/api/invoices")
def read_invoices(limit: int = 120,
                  claims: Claims = Depends(require)) -> JSONResponse:
    """Invoices with what they were worth and what they cost.

    And, beside them, the stock that left with no invoice behind it
    -- unbilled revenue, a sample or a consignment. Which of the
    three is the business's question, but until the two halves were
    joined it could not be asked at all.
    """
    cap = max(1, min(int(limit or 120), 500))
    try:
        with _ops(claims) as conn:
            rows = [
                {"invoice_no": r[0],
                 "invoice_date": r[1].isoformat() if r[1] else None,
                 "customer": r[2] or "",
                 "invoiced": float(r[3] or 0), "lines": int(r[4] or 0),
                 "revenue": float(r[5] or 0), "cost": float(r[6] or 0),
                 "margin": float(r[7] or 0),
                 # A share, not a percentage: every consumer of this
                 # multiplies by a hundred to show it.
                 "margin_share": (round(float(r[7]) / float(r[5]), 4)
                                  if float(r[5] or 0) else None),
                 "why_rough": r[8] or "",
                 "paid": float(r[9] or 0),
                 "open": round(float(r[3] or 0) - float(r[9] or 0), 2)}
                for r in conn.execute(
                    "select m.invoice_no, m.invoice_date,"
                    "       coalesce(c.name, ''), m.invoiced, m.lines,"
                    "       m.line_revenue, m.line_cost, m.margin,"
                    "       m.why_rough, coalesce(i.amount_paid, 0)"
                    "  from public.invoice_margin m"
                    "  left join public.customers c"
                    "         on c.id = m.customer_id"
                    "  left join public.invoices i on i.id = m.invoice_id"
                    " order by m.invoice_date desc, m.invoice_no desc"
                    " limit %s", (cap,)).fetchall()]
            loose = [
                {"sku": r[0], "branch": r[1], "qty": float(r[2] or 0),
                 "when": r[3].isoformat() if r[3] else None,
                 "note": r[4] or "", "at_cost": float(r[5] or 0)}
                # Limited, then priced. The view used to carry the
                # cost and the planner re-ran the landed-cost
                # aggregate once per unbilled sale: 9.8 seconds on a
                # three-year book to show sixty rows. See 0037.
                for r in conn.execute(
                    "with recent as ("
                    "  select item_id, sku, branch, qty, occurred_at,"
                    "         note from public.sold_not_invoiced"
                    "   order by occurred_at desc limit 60)"
                    " select r.sku, r.branch, r.qty, r.occurred_at,"
                    "        r.note,"
                    "        r.qty * coalesce(c.avg_unit_cost, 0)"
                    "   from recent r"
                    "   left join public.item_cost c"
                    "          on c.item_id = r.item_id"
                    "  order by r.occurred_at desc").fetchall()]
    except Exception as exc:
        return _op_error(exc)
    priced = [r for r in rows if r["lines"] and not r["why_rough"]]
    return JSONResponse({
        "ok": True, "rows": rows, "sold_not_invoiced": loose,
        "margin_known": round(sum(r["margin"] for r in priced), 2),
        "margin_rows": len(priced),
        "unbilled_at_cost": round(sum(r["at_cost"] for r in loose), 2),
    })


@app.put("/api/machine/{machine_key}/reagents")
async def link_reagents(machine_key: str, request: Request,
                        claims: Claims = Depends(require)) -> JSONResponse:
    """Which reagents a placement consumes.

    The equipment screen's own explanation told people to do this --
    "link the reagents this model takes to it, and the recovery
    follows from the sales already in the ledger" -- and there was no
    way to do it. The table has no id column, so it does not fit the
    generic record handler, and it had no endpoint of its own.

    The whole set is sent, not one addition, because that is how
    somebody thinks about it: this model takes these three reagents.
    Sending one at a time would need a second action to take one
    away, and a screen that can add but not remove is how a wrong
    link stays linked.
    """
    from engine.db.supabase import NotConfigured, database

    body = await request.json()
    skus = body.get("skus")
    if isinstance(skus, str):
        skus = [x.strip() for x in skus.replace("\n", ",").split(",")]
    if not isinstance(skus, list):
        skus = []
    skus = [str(x).strip().upper() for x in skus if str(x).strip()]

    try:
        with database().as_user(claims.user_id) as conn:
            found = conn.execute(
                "select id, org_id from public.machines"
                " where upper(machine_key) = %s",
                (machine_key.upper(),)).fetchone()
            if not found:
                return JSONResponse(
                    {"ok": False,
                     "problems": [f"No machine here has the code "
                                  f"{machine_key}."]}, 404)
            machine_id, org = found

            ids = {}
            for sku in skus:
                hit = conn.execute(
                    "select id from public.items where upper(sku) = %s",
                    (sku,)).fetchone()
                if not hit:
                    return JSONResponse(
                        {"ok": False,
                         "problems": [f"No item here has the code "
                                      f"{sku}."]}, 400)
                ids[sku] = hit[0]

            # Replace the set rather than add to it. Written as a
            # delete-then-insert inside the one transaction, so a
            # half-applied change cannot leave a machine linked to
            # some of the old reagents and some of the new.
            conn.execute(
                "delete from public.item_machines where machine_id = %s",
                (machine_id,))
            for sku, item_id in ids.items():
                conn.execute(
                    "insert into public.item_machines (org_id, item_id,"
                    " machine_id) values (%s, %s, %s)"
                    " on conflict do nothing", (org, item_id, machine_id))
    except NotConfigured:
        return JSONResponse({"error": "the database is not configured"}, 503)
    except Exception as exc:
        return _op_error(exc)
    return JSONResponse({"ok": True, "machine": machine_key,
                         "reagents": sorted(ids)})


# ──────────────────────────────────────────────────── two factors
#
# TOTP, which Supabase enables on every project at no cost. The
# factor belongs to the person, not to the business, so every call
# here acts as them with their own access token -- the service key
# could enrol a factor on somebody else's account and must not be
# anywhere near this.
#
# Not SSO. SAML needs a Supabase plan this project is not on, and a
# half-built sign-in is worse than an honest "not yet": see
# /api/access-controls, which says what is on and what is not
# rather than leaving somebody to find out by trying.


@app.get("/api/mfa")
def mfa_state(request: Request,
              claims: Claims = Depends(require)) -> JSONResponse:
    """Whether this person has a second factor, and which."""
    token = request.cookies.get(session.ACCESS, "")
    if not token:
        return JSONResponse({"ok": True, "factors": [], "on": False})
    a = auth()
    if not a.configured:
        return JSONResponse(
            {"ok": True, "factors": [], "on": False,
             "note": "Sign-in is not configured here."})
    try:
        factors = a.mfa_factors(token)
    except Exception:
        return JSONResponse(
            {"ok": True, "factors": [], "on": False,
             "note": "Two-factor could not be read just now."})
    live = [f for f in factors if f.get("status") == "verified"]
    return JSONResponse({
        "ok": True, "on": bool(live),
        "factors": [{"id": f.get("id"), "name": f.get("friendly_name") or "",
                     "status": f.get("status")} for f in factors],
    })


@app.post("/api/mfa/enroll")
async def mfa_enroll(request: Request,
                     claims: Claims = Depends(require)) -> JSONResponse:
    """Start adding a second factor.

    Returns the secret and a QR code. The factor is not active yet
    and will not be until a code from the person's own phone has
    been accepted -- an enrolment that activated on creation would
    lock out anybody whose scan silently failed.
    """
    import io

    token = request.cookies.get(session.ACCESS, "")
    a = auth()
    if not token or not a.configured:
        return JSONResponse(
            {"ok": False, "error": "Sign in again first."}, 401)
    try:
        # One unverified factor at a time. Opening the screen twice
        # otherwise leaves a trail of half-enrolled factors, and
        # Supabase refuses the next enrolment on the friendly name.
        for f in a.mfa_factors(token):
            if f.get("status") != "verified" and f.get("id"):
                try:
                    a.mfa_remove(token, str(f["id"]))
                except Exception:
                    pass
        made = a.mfa_enroll(token, "Authenticator")
    except session.SignInFailed as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, 400)

    totp = made.get("totp") or {}
    uri = totp.get("uri") or ""
    secret = totp.get("secret") or ""
    qr = ""
    if uri:
        try:
            import segno

            out = io.BytesIO()
            segno.make(uri, error="m").save(out, kind="svg", scale=4,
                                            border=2, xmldecl=False)
            qr = out.getvalue().decode()
        except Exception:
            # The secret is still typeable, so a QR that could not be
            # drawn is a worse screen and not a broken one.
            qr = ""
    return JSONResponse({
        "ok": True, "factor_id": made.get("id"), "secret": secret,
        "uri": uri, "qr": qr,
        # Grouped, because somebody typing it into a phone needs it
        # in fours and a thirty-two character run is how a digit
        # goes missing.
        "typed": " ".join(secret[i:i + 4] for i in range(0, len(secret), 4)),
    })


@app.post("/api/mfa/verify")
async def mfa_verify(request: Request,
                     claims: Claims = Depends(require)) -> JSONResponse:
    """Prove the code works, and only then switch it on."""
    token = request.cookies.get(session.ACCESS, "")
    a = auth()
    if not token or not a.configured:
        return JSONResponse(
            {"ok": False, "error": "Sign in again first."}, 401)
    b = await request.json()
    factor = str(b.get("factor_id", "") or "").strip()
    code = str(b.get("code", "") or "").strip().replace(" ", "")
    if not factor or not code:
        return JSONResponse(
            {"ok": False,
             "error": "Enter the six digits from your app."}, 400)
    try:
        challenge = a.mfa_challenge(token, factor)
        tokens = a.mfa_verify(token, factor, challenge, code)
    except session.SignInFailed as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, 400)
    r = JSONResponse({"ok": True, "on": True})
    # The session's assurance level has gone up, so it comes back
    # with new tokens. Keeping the old ones would leave the person
    # enrolled and still signed in at the lower level.
    session.set_session(r, tokens)
    return r


@app.delete("/api/mfa/{factor_id}")
def mfa_remove(factor_id: str, request: Request,
               claims: Claims = Depends(require)) -> JSONResponse:
    """Take it off. Only your own, which is what the token decides."""
    token = request.cookies.get(session.ACCESS, "")
    a = auth()
    if not token or not a.configured:
        return JSONResponse(
            {"ok": False, "error": "Sign in again first."}, 401)
    try:
        a.mfa_remove(token, factor_id)
    except session.SignInFailed as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, 400)
    return JSONResponse({"ok": True, "on": False})


@app.get("/api/access-controls")
def access_controls(claims: Claims = Depends(require)) -> JSONResponse:
    """What this product does about access, and what it does not.

    Written down rather than left to be discovered. A customer's
    security review asks these questions in this order, and the
    answers to two of them are "no" -- which is a fine answer and a
    terrible surprise.
    """
    return JSONResponse({"ok": True, "controls": [
        {"id": "roles", "state": "on",
         "what": "Four roles, and branch-level visibility inside them",
         "detail": "Every rule is a policy in the database rather "
                   "than a check in the application, so a query that "
                   "forgets to filter still cannot read another "
                   "business's rows."},
        {"id": "suspend", "state": "on",
         "what": "Access withdrawn without losing the history",
         "detail": "It takes effect at the next query rather than "
                   "when a token expires. The person keeps their name "
                   "on everything they did, which is what a review "
                   "needs."},
        {"id": "audit", "state": "on",
         "what": "Every change that reaches a decision, and every "
                 "sign-in",
         "detail": "Nobody can edit or delete it \u2014 not an owner, "
                   "and not whoever is running the server. Sign-in "
                   "addresses are truncated to a network."},
        {"id": "approvals", "state": "on",
         "what": "A second person for the actions that lose money "
                 "quietly",
         "detail": "The checker cannot be the maker, and that is a "
                   "check constraint rather than a convention."},
        {"id": "mfa", "state": "on",
         "what": "Two-factor sign-in, per person",
         "detail": "Time-based codes from an authenticator app. An "
                   "owner can see who has it on; nothing yet "
                   "compels it."},
        {"id": "mfa_required", "state": "off",
         "what": "Requiring two-factor for everybody",
         "detail": "Enforcing it needs the sign-in service to refuse "
                   "a session below the higher assurance level, which "
                   "is a project-level setting rather than something "
                   "this application can decide. An owner can see who "
                   "has not set it up and ask them."},
        {"id": "sso", "state": "off",
         "what": "Single sign-on (SAML)",
         "detail": "Supabase offers it on a plan this project is not "
                   "on. Nothing here half-implements it: a sign-in "
                   "that looks like SSO and is not is worse than "
                   "saying no."},
        {"id": "ip_allowlist", "state": "off",
         "what": "Restricting sign-in by address",
         "detail": "Not built. Sign-ins are recorded with a "
                   "truncated address, so an unexpected one can be "
                   "noticed after the fact rather than stopped "
                   "before it."},
    ]})


@app.get("/api/export.xlsx")
def export_workbook(claims: Claims = Depends(require)) -> Response:
    """This organisation's own data, in the shape the import reads.

    A business about to put its stock, its cash position and its
    payroll into somebody else's software asks, reasonably, how it
    gets them out again. "Export to CSV" is a thin answer when the
    thing being exported is twenty tables that reference each other,
    so the export is the import workbook: same sheets, same headers,
    same codes in the same columns.

    Which makes the claim checkable rather than reassuring. An export
    that can be imported has been checked, and
    tests/test_export.py round-trips it: export, import, and the
    preview reports that every row is already recorded.

    Read through the signed-in person's own connection, so it holds
    exactly what they are allowed to see. Built as the service role it
    would be a quiet way around every policy in the schema.
    """
    from datetime import date as _date

    from engine import exporter
    from engine.db.supabase import NotConfigured, database

    try:
        with database().as_user(claims.user_id) as conn:
            body = exporter.to_bytes(conn)
            name = conn.execute(
                "select name from public.organisations"
                " order by created_at limit 1").fetchone()
    except NotConfigured:
        return JSONResponse({"error": "the database is not configured"}, 503)
    except Exception as exc:
        return JSONResponse(
            {"error": "the export could not be built",
             "detail": str(exc)[:300]}, 500)

    slug = "".join(
        ch if ch.isalnum() else "-"
        for ch in (name[0] if name else "landed").lower()).strip("-")
    stamp = _date.today().isoformat()
    return Response(
        content=body,
        media_type=(
            "application/vnd.openxmlformats-officedocument"
            ".spreadsheetml.sheet"),
        headers={
            "Content-Disposition":
                f'attachment; filename="{slug or "landed"}-{stamp}.xlsx"',
        },
    )


@app.post("/api/item/{sku}")
async def edit_item(sku: str, request: Request,
                    claims: Claims = Depends(require)) -> JSONResponse:
    """Correct a fact about an item, in place.

    The question this answers is where data gets entered on a stock
    screen, and the answer is that there are two different acts and
    they must not share a control.

    Correcting a lead time, a description or a selling price is
    editing something somebody wrote down. It has no history worth
    keeping and no arithmetic behind it, so it is typed into the cell.

    Recording that forty units went out is a ledger event. It can
    never be edited, only reversed, because the stock figure is the
    sum of those events and nothing else. Those go through the
    operations -- receive, sell, count, transfer -- which write a row
    rather than change one.

    So `on_hand` and `unit_cost` are not in this list and never will
    be. Typing over either would put a number on screen that no
    movement supports, and the first person to reconcile would find
    stock that exists in the product and nowhere else.
    """
    from engine.db.supabase import database
    from web.modules import EDITABLE_ITEM_FIELDS

    body = await request.json()
    cleaners = {
        "description": _txt, "category": _txt, "uom": _txt,
        "barcode": _txt, "lead_time_days": _number,
        "lead_time_days_std": _number, "is_clinical_critical": _flag,
        "list_price": _number, "is_generic": _flag,
    }

    values, problems = {}, []
    for field, raw in body.items():
        if field not in EDITABLE_ITEM_FIELDS:
            problems.append(
                f"{field} is not something you can type over here."
                if field in ("on_hand", "unit_cost", "position")
                else f"{field} is not a field on an item.")
            continue
        try:
            values[field] = cleaners[field](raw)
        except ValueError as exc:
            problems.append(f"{field} {exc}.")
    if problems:
        return JSONResponse({"ok": False, "problems": problems}, 400)
    if not values:
        return JSONResponse(
            {"ok": False, "problems": ["Nothing to change."]}, 400)

    sets = ", ".join(f"{k} = %s" for k in values)
    with database().as_user(claims.user_id) as conn:
        got = conn.execute(
            f"update public.items set {sets} where sku = %s returning sku",
            (*values.values(), sku),
        ).fetchone()
    if not got:
        return JSONResponse(
            {"ok": False,
             "problems": [f"No item here has the code {sku}, or your "
                          f"role cannot change it."]}, 404)
    return JSONResponse({"ok": True, "sku": got[0], "changed": values})

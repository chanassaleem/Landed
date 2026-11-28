"""Some things take two people.

Almost everything in this product is one person pressing a button,
and that is right: a storekeeper recording a receipt does not need a
committee. But a handful of actions share a shape -- one person can
do them alone, each is entirely plausible on its own, and the loss
only shows up in aggregate months later. Stock written off. A credit
limit raised. Money recorded as received that nobody paid.

Maker-checker, done properly, holds the action rather than doing it
and reviewing it afterwards. Review after the fact is a much weaker
control, because by the time anybody looks the money has gone.

What makes it worth anything is that the checker is not the maker.
That is enforced in the database -- a check constraint and a policy
in 0031 -- and again here. The database is the control; this module
is the part that gives a person a sentence to read instead of json.
"""

from __future__ import annotations

import json
from collections.abc import Mapping

from engine.operations import NotAllowed


class Hold(Exception):
    """This needs a second person, and here is what to hold.

    Raised rather than returned so that a caller who forgets to look
    at a `waiting` flag cannot report the action as done. A control
    that depends on the caller remembering to check is not a control.

    It carries the request rather than writing it, because the
    assessment happens inside the same transaction as the operation
    it is gating -- which is then rolled back by this very exception.
    A row written there would be rolled back with it, and the action
    would vanish instead of waiting. So the caller writes it
    afterwards, with `record`.
    """

    def __init__(self, kind: str, payload: Mapping, summary: str,
                 amount: float) -> None:
        super().__init__(summary)
        self.kind = kind
        self.payload = dict(payload)
        self.summary = summary
        self.amount = amount


class Waiting(Exception):
    """Held, and written down. Carries the id to look it up by."""

    def __init__(self, approval_id: str, summary: str) -> None:
        super().__init__(summary)
        self.approval_id = approval_id
        self.summary = summary


def _money(n: float) -> str:
    return f"PKR {n:,.0f}"


# ------------------------------------------------------------------
# What can be held
#
# Each kind needs three things, and they are deliberately separate:
#
#   risk    what is at stake, as a number, so a threshold can be
#           compared against it -- or None when this particular call
#           risks nothing and should go straight through
#   say     the same thing as a sentence, because a checker should
#           not have to read json to know what they are releasing
#   replay  carry it out, from the payload, on approval
#
# A kind with no entry here cannot be gated, and a rule naming one is
# refused when it is written -- otherwise it would hold actions that
# could never be released.
# ------------------------------------------------------------------


def _adjust_risk(run, org: str, p: Mapping) -> tuple[float, str] | None:
    """A count that writes stock off, valued at what it cost.

    A count that *finds* stock risks nothing: it is worth recording,
    and it is nobody's route to a loss. Gating it would mean a
    storekeeper who finds four extra boxes waits a day to say so,
    which teaches people not to say so.
    """
    from engine.operations import _resolve

    try:
        counted = float(p.get("counted"))
    except (TypeError, ValueError):
        return None
    item_id, location_id = _resolve(run, org, str(p.get("sku", "")),
                                    str(p.get("branch", "")))
    on_hand = float(run.execute(
        "select coalesce(sum(qty), 0) from public.stock_movement"
        " where item_id = %s and location_id = %s",
        (item_id, location_id)).fetchone()[0])
    short = on_hand - counted
    if short <= 0:
        return None
    # What it cost to land, where there is a receipt to average. An
    # item with no receipt yet falls back to the ledger's own cost on
    # that shelf, so a write-off of opening stock is still valued
    # rather than waved through as worth nothing.
    cost = run.execute(
        "select coalesce(avg_unit_cost, 0) from public.item_cost"
        " where item_id = %s", (item_id,)).fetchone()
    unit = float(cost[0]) if cost and cost[0] else 0.0
    if not unit:
        fallback = run.execute(
            "select unit_cost from public.stock_movement"
            " where item_id = %s and location_id = %s"
            "   and unit_cost is not null"
            " order by occurred_at desc, created_at desc limit 1",
            (item_id, location_id)).fetchone()
        unit = float(fallback[0]) if fallback else 0.0
    return (short * unit,
            f"Write off {short:,.0f} of {p.get('sku')} at "
            f"{p.get('branch')}, worth {_money(short * unit)} at cost. "
            f"Counted {counted:,.0f} against {on_hand:,.0f} on the "
            f"ledger.")


def _adjust_replay(run, p: Mapping) -> dict:
    from engine.operations import adjust

    return adjust(run, str(p.get("sku", "")), str(p.get("branch", "")),
                  p.get("counted"), note=str(p.get("note", "")),
                  client_ref=p.get("client_ref") or None)


def _payment_risk(run, org: str, p: Mapping) -> tuple[float, str] | None:
    """Money recorded as received.

    The risk is not theft of cash -- it is a receivable cleared that
    nobody paid, which makes a customer look good for credit they
    have not earned.
    """
    try:
        amount = float(p.get("amount"))
    except (TypeError, ValueError):
        return None
    if amount <= 0:
        return None
    who = str(p.get("customer", "") or "a customer")
    return (amount, f"Record {_money(amount)} received from {who}.")


def _payment_replay(run, p: Mapping) -> dict:
    from engine.operations import take_payment

    allocate = p.get("allocate")
    if not isinstance(allocate, list):
        allocate = []

    def num(key):
        raw = p.get(key)
        if raw in (None, ""):
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    return take_payment(
        run, str(p.get("customer", "") or ""), p.get("amount"),
        received_on=str(p.get("received_on", "") or "") or None,
        currency=str(p.get("currency", "") or ""),
        fx=num("fx_rate"),
        method=str(p.get("method", "") or ""),
        reference=str(p.get("reference", "") or ""),
        note=str(p.get("note", "") or ""),
        allocate=[x for x in allocate if isinstance(x, dict)],
        client_ref=str(p.get("client_ref", "") or "").strip()[:200] or None)


def _credit_risk(run, org: str, p: Mapping) -> tuple[float, str] | None:
    """A credit limit going up: the order that was never going to be
    paid for starts with somebody quietly raising the ceiling.

    Only an increase. Lowering a limit is prudence, and holding it up
    for a day means somebody keeps shipping to a customer the sales
    lead has already decided is a risk.
    """
    held = p.get("values") if isinstance(p.get("values"), Mapping) else p
    try:
        now = float(held.get("credit_limit"))
    except (TypeError, ValueError):
        return None
    code = str(held.get("code", "") or p.get("code", ""))
    row = run.execute(
        "select coalesce(credit_limit, 0), name from public.customers"
        " where org_id = %s and upper(code) = upper(%s)",
        (org, code)).fetchone()
    before = float(row[0]) if row else 0.0
    name = row[1] if row else code
    if now <= before:
        return None
    return (now - before,
            f"Raise {name}\u2019s credit limit from {_money(before)} "
            f"to {_money(now)}.")


def _credit_replay(run, p: Mapping) -> dict:
    """Written by the same code that would have written it straight
    away, rather than a second insert that could drift from it."""
    from web.app import RECORDS, _write_record

    values = p.get("values")
    if not isinstance(values, Mapping):
        raise NotAllowed("That request did not record what to write.")

    if p.get("correct"):
        # A correction, not a new record.
        kind = str(p["correct"])
        spec = RECORDS.get(kind)
        if spec is None:
            raise NotAllowed(f"There is no {kind} record.")
        key = spec.get("unique") or "code"
        found = run.execute(
            f"select id from {spec['table']} where upper({key}) = %s",
            (str(p.get("code", "")).upper(),)).fetchone()
        if not found:
            raise NotAllowed(
                f"That {kind} is no longer here, so there is nothing "
                f"to change.")
        sets = ", ".join(f"{c} = %s" for c in values)
        row = run.execute(
            f"update {spec['table']} set {sets} where id = %s"
            f" returning id", (*values.values(), found[0])).fetchone()
        if row is None:
            raise NotAllowed("Your role cannot change this.")
        return {"id": str(row[0]), "kind": kind,
                "changed": sorted(values)}

    kind = str(p.get("record", "customer"))
    spec = RECORDS.get(kind)
    if spec is None:
        raise NotAllowed(f"There is no {kind} record to write.")
    row = _write_record(run, spec, dict(values))
    return {"id": str(row[0]) if row else None, "kind": kind}


GATED: dict[str, dict] = {
    "adjust": {
        "risk": _adjust_risk, "replay": _adjust_replay,
        "says": "Stock written off by a count",
    },
    "payment": {
        "risk": _payment_risk, "replay": _payment_replay,
        "says": "Money recorded as received",
    },
    "credit_limit": {
        "risk": _credit_risk, "replay": _credit_replay,
        "says": "A customer's credit limit raised",
    },
}


def kinds() -> list[dict]:
    """What can be put behind a second person, for the settings
    screen. Built from GATED so the screen cannot offer a kind that
    nothing knows how to replay."""
    return [{"kind": k, "says": v["says"]} for k, v in sorted(GATED.items())]


# ------------------------------------------------------------------
# The gate
# ------------------------------------------------------------------


def gate(run, kind: str, payload: Mapping) -> None:
    """Raise Waiting if this action needs a second person.

    Called before the operation, by the endpoint that would have
    performed it. Returns quietly when there is no rule, when the
    rule is switched off, when this particular call risks nothing, or
    when it is under the threshold -- which is almost always.
    """
    spec = GATED.get(kind)
    if spec is None:
        return
    from engine.operations import _org

    org = _org(run)
    rule = run.execute(
        "select over_amount from public.approval_rules"
        " where org_id = %s and kind = %s", (org, kind)).fetchone()
    if rule is None or rule[0] is None:
        return
    threshold = float(rule[0])

    assessed = spec["risk"](run, org, payload)
    if assessed is None:
        return
    amount, summary = assessed
    if amount <= threshold:
        return

    raise Hold(kind, payload, summary, amount)


def record(run, hold: Hold) -> str:
    """Write a held request down, in its own transaction.

    Separate from `gate` for the reason given on Hold: the
    transaction the assessment ran in is gone by now.
    """
    from engine.operations import _org

    held = run.execute(
        "insert into public.approvals (org_id, kind, payload, summary,"
        " amount) values (%s, %s, %s, %s, %s) returning id",
        (_org(run), hold.kind,
         json.dumps(hold.payload, default=str), hold.summary,
         hold.amount)).fetchone()
    if held is None:
        raise NotAllowed("That request could not be recorded.")
    return str(held[0])


def decide(run, approval_id: str, *, approve: bool, why: str = "") -> dict:
    """Release or refuse a held action.

    On release the payload is replayed rather than re-entered, so
    what happens is what was asked for and not a checker's reading of
    a summary.

    Order matters here. The action runs first and the row is marked
    afterwards, both inside one transaction: a release that cannot be
    carried out must not leave a row saying it was approved, because
    the next person to look would see an approval with no effect and
    no way to tell which it was.
    """
    row = run.execute(
        "select kind, payload, state, requested_by, summary"
        "  from public.approvals where id = %s", (approval_id,)).fetchone()
    if row is None:
        raise NotAllowed("That request is not here.")
    kind, payload, state, maker, summary = row
    if state != "waiting":
        raise NotAllowed(f"That request was already {state}.")
    me = run.execute("select auth.uid()").fetchone()[0]
    if me is not None and str(me) == str(maker):
        # The check constraint in 0031 refuses this too, and that is
        # the control. This is here so the person reads a sentence
        # rather than `approvals_two_people`, and so that a release
        # that was never going to happen does not run the action
        # first and get rolled back.
        raise NotAllowed(
            "You raised this one, so it is not yours to decide -- it "
            "needs another person.")
    if kind not in GATED:
        raise NotAllowed(
            f"Nothing here knows how to carry out a {kind!r} request.")
    if not approve and not str(why or "").strip():
        raise NotAllowed(
            "Say why you are turning it down. A refusal with no reason "
            "is one the maker raises again unchanged.")

    if isinstance(payload, str):
        payload = json.loads(payload)

    outcome = ""
    if approve:
        try:
            done = GATED[kind]["replay"](run, payload)
            outcome = "Carried out."
        except Exception as exc:
            # The failure is recorded against the request, which stays
            # waiting. Written in its own transaction because this one
            # is about to be rolled back.
            raise _Failed(approval_id, str(exc)) from exc
    else:
        done = {}

    changed = run.execute(
        "update public.approvals set state = %s, decided_at = now(),"
        " decided_by = auth.uid(), why = %s, outcome = %s"
        " where id = %s and state = 'waiting' returning id",
        ("approved" if approve else "declined", str(why or "").strip()
         or None, outcome or None, approval_id)).fetchone()
    if changed is None:
        # The policy refused, or somebody else got there first. The
        # usual cause is the first of those, and it has one cause.
        raise NotAllowed(
            "You cannot decide your own request -- it needs another "
            "person. (Or somebody has just decided it.)")
    return {"state": "approved" if approve else "declined",
            "summary": summary, **(done if isinstance(done, dict) else {})}


class _Failed(Exception):
    """A release that could not be carried out. Carries what to write
    against the request once this transaction has been rolled back."""

    def __init__(self, approval_id: str, why: str) -> None:
        super().__init__(why)
        self.approval_id = approval_id
        self.why = why


def withdraw(run, approval_id: str) -> dict:
    """Take back your own request. Not a decision, and allowed."""
    changed = run.execute(
        "update public.approvals set state = 'withdrawn',"
        " decided_at = now() where id = %s and state = 'waiting'"
        " returning id", (approval_id,)).fetchone()
    if changed is None:
        raise NotAllowed(
            "That is not yours to withdraw, or it is already decided.")
    return {"state": "withdrawn"}


def set_rule(run, kind: str, over_amount) -> dict:
    """Put a kind behind a second person, above an amount.

    None switches the rule off without losing the threshold somebody
    agreed, so turning it back on does not start another argument
    about the number.
    """
    if kind not in GATED:
        known = ", ".join(sorted(GATED))
        raise NotAllowed(
            f"Nothing here knows how to hold a {kind!r} action, so a "
            f"rule for it would hold requests that could never be "
            f"released. Holdable: {known}.")
    if over_amount is not None:
        try:
            over_amount = float(over_amount)
        except (TypeError, ValueError):
            raise NotAllowed("The amount is not a number.") from None
        if over_amount < 0:
            raise NotAllowed("The amount cannot be negative.")

    from engine.operations import _org

    org = _org(run)
    done = run.execute(
        "insert into public.approval_rules (org_id, kind, over_amount)"
        " values (%s, %s, %s) on conflict (org_id, kind)"
        " do update set over_amount = excluded.over_amount"
        " returning kind, over_amount", (org, kind, over_amount)).fetchone()
    if done is None:
        raise NotAllowed("Only an owner sets which actions wait.")
    return {"kind": done[0],
            "over_amount": None if done[1] is None else float(done[1])}

"""Settings schema and validation for Landed.

The Setting class defines what an organisation can change about how its
figures are computed.  Every knob lives in organisations.settings (jsonb),
so a new one needs no migration.  The values are cleaned here and
converted to a Thresholds dataclass that the engine already accepts.

Extracted from web/app.py to keep the route file from growing further.
"""

from __future__ import annotations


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

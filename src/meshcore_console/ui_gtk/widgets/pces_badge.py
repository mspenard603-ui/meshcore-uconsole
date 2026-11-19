"""A small "PCES" pill for a node whose route came from PCES. [pces patch]"""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import Gtk

_TIPS = {
    "confirmed": "Route from PCES, confirmed: an exchange has worked over it",
    "unverified": "Route from PCES, unverified: nothing answered over it yet",
    "hybrid": "Hybrid route: PCES's route up to a relay on its path, the learned path beyond it",
}


def pces_badge(state: str | None, metric: int | None = None) -> Gtk.Widget | None:
    """The badge for a pces_badge() state, or None when the route isn't from PCES. A plain PCES
    route shows its metric (0-100, its weakest leg's); a hybrid's is only measured part way."""
    if state not in _TIPS:
        return None
    if state == "hybrid":
        text = "PCES+"
    else:
        text = "PCES" if metric is None else f"PCES {metric}"
    lab = Gtk.Label(label=text)
    lab.add_css_class("pces-badge")
    lab.add_css_class(f"pces-badge-{state}")
    lab.set_valign(Gtk.Align.CENTER)
    tip = _TIPS[state]
    if metric is not None and state != "hybrid":
        tip += f"\nMetric {metric} of 100 (its weakest leg's)"
    lab.set_tooltip_text(tip)
    return lab


def badge_for(service, name: str) -> Gtk.Widget | None:
    """The badge for *name* on *service*, or None."""
    state = badge_state(service, name)
    metric = None
    if state in ("confirmed", "unverified") and hasattr(service, "pces_badge_metric"):
        try:
            metric = service.pces_badge_metric(name)
        except Exception:  # noqa: BLE001
            metric = None
    return pces_badge(state, metric)


def badge_state(service, name: str) -> str | None:
    """service.pces_badge(name), or None where the service has no PCES (mock mode)."""
    fn = getattr(service, "pces_badge", None)
    if fn is None:
        return None
    try:
        return fn(name)
    except Exception:  # noqa: BLE001 - a badge must never break a list
        return None

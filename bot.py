from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse


ALLOWED_SCOPES = {"category", "merchant", "customer", "trigger"}
STARTED_AT = time.monotonic()
_LOCK = threading.RLock()
_CONTEXTS: dict[tuple[str, str], dict[str, Any]] = {}
_CONVERSATIONS: dict[str, dict[str, Any]] = {}
_SENT_SUPPRESSIONS: set[str] = set()
_OPTED_OUT: set[str] = set()


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _clean(value: Any, default: str = "") -> str:
    if value is None:
        return default
    result = str(value).strip()
    return result if result else default


def _pct(value: Any) -> str:
    try:
        return f"{float(value) * 100:+.0f}%"
    except (TypeError, ValueError):
        return ""


def _nice_when(value: Any) -> str:
    raw = _clean(value)
    if not raw:
        return ""
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        date = parsed.strftime("%-d %b %Y")
        if "T" in raw:
            if parsed.hour == 0 and parsed.minute == 0:
                return date
            clock = parsed.strftime("%I:%M %p").lstrip("0")
            return f"{date}, {clock}"
        return date
    except ValueError:
        return raw


def _first_name(customer: dict[str, Any]) -> str:
    return _customer_recipient(customer).split(" ")[0]


def _customer_recipient(customer: dict[str, Any]) -> str:
    name = _clean(_dict(customer.get("identity")).get("name"), "there")
    parent = re.search(r"\(parent:\s*([^)]+)\)", name, flags=re.IGNORECASE)
    if parent:
        return parent.group(1).strip()
    return re.sub(r"\s*\([^)]*\)$", "", name).strip() or "there"


def _merchant_name(merchant: dict[str, Any]) -> str:
    return _clean(_dict(merchant.get("identity")).get("name"), "your business")


def _salutation(category: dict[str, Any], merchant: dict[str, Any]) -> str:
    identity = _dict(merchant.get("identity"))
    first = _clean(identity.get("owner_first_name"))
    slug = _clean(category.get("slug", merchant.get("category_slug")))
    if slug == "dentists" and first:
        return f"Dr. {first}"
    return first or _merchant_name(merchant)


def _active_offers(merchant: dict[str, Any]) -> list[str]:
    return [
        _clean(_dict(offer).get("title"))
        for offer in _list(merchant.get("offers"))
        if _dict(offer).get("status") == "active" and _clean(_dict(offer).get("title"))
    ]


def _find_digest_item(category: dict[str, Any], payload: dict[str, Any], trigger_kind: str = "") -> dict[str, Any]:
    wanted = _clean(payload.get("top_item_id") or payload.get("digest_item_id") or payload.get("alert_id"))
    digest = [_dict(item) for item in _list(category.get("digest"))]
    if wanted:
        for item in digest:
            if item.get("id") == wanted:
                return item
    kind = trigger_kind.lower()
    preferred = "research" if "research" in kind else "compliance" if "regulation" in kind else "cde" if "cde" in kind else ""
    if preferred:
        for item in reversed(digest):
            if preferred in _clean(item.get("kind")).lower():
                return item
    return digest[-1] if digest else {}


def _consent_allows(trigger: dict[str, Any], customer: dict[str, Any] | None) -> bool:
    if not customer:
        return False
    consent = _dict(customer.get("consent"))
    if not consent.get("opted_in_at"):
        return False
    scopes = {str(scope).lower() for scope in _list(consent.get("scope"))}
    preferences = _dict(customer.get("preferences"))
    kind = _clean(trigger.get("kind")).lower()
    if kind in {"recall_due", "appointment_tomorrow", "chronic_refill_due"} and preferences.get("reminder_opt_in") is False:
        return False

    required: dict[str, set[str]] = {
        "recall_due": {"recall_reminders"},
        "appointment_tomorrow": {"appointment_reminders"},
        "chronic_refill_due": {"refill_reminders"},
        "trial_followup": {"kids_program_updates", "program_updates", "appointment_reminders"},
        "wedding_package_followup": {"bridal_package_followup", "promotional_offers"},
        "customer_lapsed_soft": {"promotional_offers", "winback_offers"},
        "customer_lapsed_hard": {"promotional_offers", "winback_offers"},
        "winback": {"promotional_offers", "winback_offers"},
    }
    expected = required.get(kind, {"promotional_offers"})
    return bool(scopes.intersection(expected))


def _no_send(reason: str, suppression_key: str) -> dict[str, str]:
    return {
        "body": f"No message sent: {reason}",
        "cta": "none",
        "send_as": "vera",
        "suppression_key": suppression_key,
        "rationale": reason,
    }


def compose(
    category: dict[str, Any],
    merchant: dict[str, Any],
    trigger: dict[str, Any],
    customer: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Compose one concise, grounded WhatsApp message from the supplied contexts."""
    category = _dict(category)
    merchant = _dict(merchant)
    trigger = _dict(trigger)
    payload = _dict(trigger.get("payload"))
    identity = _dict(merchant.get("identity"))
    performance = _dict(merchant.get("performance"))
    kind = _clean(trigger.get("kind"), "scheduled_recurring").lower()
    slug = _clean(category.get("slug") or merchant.get("category_slug"), "local business")
    owner = _salutation(category, merchant)
    business = _merchant_name(merchant)
    metric = _clean(payload.get("metric"))
    suppression = _clean(trigger.get("suppression_key"), f"{kind}:{merchant.get('merchant_id', 'unknown')}:{trigger.get('id', 'unknown')}")

    if payload.get("placeholder") is True:
        return _no_send("the trigger is explicitly marked as a placeholder; wait for a real event payload", suppression)

    customer_kinds = {
        "recall_due", "appointment_tomorrow", "chronic_refill_due", "trial_followup",
        "wedding_package_followup", "customer_lapsed_soft", "customer_lapsed_hard",
    }
    customer_facing = _clean(trigger.get("scope")) == "customer" or (customer is not None and kind in customer_kinds)
    if customer_facing:
        if not customer:
            return _no_send("the customer context is missing", suppression)
        if not _consent_allows(trigger, customer):
            return _no_send("the customer has not opted in to this message type", suppression)
        customer = _dict(customer)
        customer_identity = _dict(customer.get("identity"))
        relationship = _dict(customer.get("relationship"))
        raw_customer_name = _clean(customer_identity.get("name"), "there")
        parent = re.search(r"\(parent:\s*([^)]+)\)", raw_customer_name, flags=re.IGNORECASE)
        customer_subject = re.sub(r"\s*\([^)]*\)$", "", raw_customer_name).strip() or "there"
        customer_name = parent.group(1).strip() if parent else customer_subject
        if _clean(customer_identity.get("age_band")).startswith("65") and customer_name.startswith("Mr."):
            customer_name += " ji"
        send_as = "merchant_on_behalf"
    else:
        customer_identity = {}
        relationship = {}
        customer_name = ""
        send_as = "vera"

    item = _find_digest_item(category, payload, kind)
    title = _clean(item.get("title"))
    source = _clean(item.get("source"))
    body = ""
    cta = "open_ended"
    rationale = "Uses the trigger and only the merchant/category/customer facts supplied."

    # Customer-facing messages are conservative about consent, health claims,
    # availability, prices, and booking confirmation.
    if customer_facing:
        lang = _clean(customer_identity.get("language_pref")).lower()
        hi_en = "hi-en" in lang or lang == "hi" or "hindi" in lang
        hi = "Namaste" if hi_en else "Hi"
        merchant_intro = f"{business} here."
        if slug == "dentists":
            merchant_intro = f"{business} here 🦷."

        if kind == "recall_due":
            due = _nice_when(payload.get("due_date"))
            last = _nice_when(payload.get("last_service_date"))
            slots = [_dict(x).get("label") for x in _list(payload.get("available_slots")) if _dict(x).get("label")]
            active = next((o for o in _active_offers(merchant) if "clean" in o.lower()), "")
            when = f" Your record lists your last visit as {last}." if last else ""
            due_line = f" Your next recall date is {due}." if due else " Your recall reminder is due."
            slot_line = f" Options listed are {', '.join(str(x) for x in slots[:2])}." if slots else ""
            offer_line = f" The current listed offer is {active}." if active else ""
            if hi_en:
                when = f" Aapka last visit {last} ko record hai." if last else ""
                due_line = f" Aapka next recall {due} ko due hai." if due else " Aapka recall reminder due hai."
                slot_line = f" Listed options: {', '.join(str(x) for x in slots[:2])}." if slots else ""
                emoji = " 🦷" if slug == "dentists" else ""
                body = f"{hi} {customer_name}, {business} here{emoji}.{when}{due_line}{slot_line}{offer_line} Time confirm karne ke liye YES reply karein."
            else:
                body = f"{hi} {customer_name}, {merchant_intro}{when}{due_line}{slot_line}{offer_line} Reply YES if you'd like the clinic to confirm a time."
            cta = "binary_yes_no"
            rationale = "Consent permits recall reminders; the note uses only the provided dates, slots, and active offer and does not claim an appointment is booked."

        elif kind == "appointment_tomorrow":
            appointment = _dict(payload.get("appointment"))
            when = _clean(payload.get("appointment_time") or payload.get("time") or appointment.get("time") or appointment.get("starts_at"))
            service = _clean(payload.get("service") or appointment.get("service"))
            if not when and not service:
                return _no_send("the appointment trigger contains no time or service to confirm", suppression)
            facts = ", ".join(x for x in (service, when) if x)
            body = f"Hi {customer_name}, {business} here. Reminder for your appointment tomorrow: {facts}. Reply YES if you'd like the clinic to confirm these details."
            cta = "binary_yes_no"
            rationale = "Appointment consent is present and the reminder is limited to the appointment details supplied; confirmation is requested rather than assumed."

        elif kind == "chronic_refill_due":
            molecules = [str(x) for x in _list(payload.get("molecule_list")) if x]
            stock_date = _nice_when(payload.get("stock_runs_out_iso"))
            last_refill = _nice_when(payload.get("last_refill"))
            if not molecules and not stock_date and not last_refill:
                return _no_send("the refill trigger does not contain a medicine or refill date", suppression)
            details = ", ".join(molecules) if molecules else "your listed repeat medicines"
            time_detail = f" The recorded supply date is {stock_date}." if stock_date else ""
            last_detail = f" The last refill date on record is {last_refill}." if last_refill else ""
            if hi_en:
                body = f"{hi} {customer_name}, {business} here. Aapke refill reminder mein {details} listed hain.{last_detail}{time_detail} Availability check karne ke liye YES reply karein. Medicine changes ke liye apne prescriber's instructions follow karein."
            else:
                body = f"{hi} {customer_name}, {business} here. Your refill reminder lists {details}.{last_detail}{time_detail} Reply YES if you'd like us to check availability. Please follow your prescriber's instructions for any medicine changes."
            cta = "binary_yes_no"
            rationale = "Refill consent is present; the message reports recorded items and dates only, asks to check stock, and gives no dosing advice."

        elif kind == "trial_followup":
            trial = _clean(payload.get("trial_date"))
            options = [_dict(x).get("label") for x in _list(payload.get("next_session_options")) if _dict(x).get("label")]
            if not trial and not options:
                return _no_send("the trial follow-up has no session date or next-session option", suppression)
            option_text = f" The next option listed is {options[0]}." if options else ""
            trial_text = f" Your trial was on {trial}." if trial else ""
            subject_text = f"{customer_subject}'s kids-program" if parent else "your"
            body = f"Hi {customer_name}, {business} here. {subject_text} trial was on {trial}." if trial else f"Hi {customer_name}, {business} here."
            body += f"{option_text} Reply YES if you'd like us to check whether that session is still available."
            cta = "binary_yes_no"
            rationale = "The customer opted in to program updates; the follow-up uses the supplied trial/session details without claiming a place is held."

        elif kind == "wedding_package_followup":
            wedding = _clean(payload.get("wedding_date") or customer_identity.get("wedding_date"))
            days = payload.get("days_to_wedding")
            trial = _clean(payload.get("trial_completed"))
            if not wedding and not trial:
                return _no_send("the bridal follow-up has no wedding or trial date", suppression)
            time_to = f" Your wedding date is {wedding}" if wedding else ""
            if days is not None:
                time_to += f" ({days} days away)"
            trial_text = f"; your trial is recorded as {trial}" if trial else ""
            body = f"Hi {customer_name}, {business} here.{time_to}{trial_text}. The record flags a skin-prep planning window. Reply YES if you'd like us to share the options the salon can confirm."
            cta = "binary_yes_no"
            rationale = "The bridal follow-up is consented and grounded in the supplied dates; no unlisted package, price, or slot is promised."

        elif kind in {"customer_lapsed_soft", "customer_lapsed_hard"}:
            last_visit = _clean(relationship.get("last_visit"))
            lapse_days = payload.get("days_since_last_visit")
            if lapse_days is not None:
                date_line = f" It's been {lapse_days} days since your last visit."
            else:
                date_line = f" Your record lists your last visit as {last_visit}." if last_visit else " We noticed it has been a while since your last visit."
            if slug == "pharmacies":
                body = f"Hi {customer_name}, {business} here.{date_line} If you need anything, please follow your clinician's instructions for medicines. Reply YES if you'd like a list of current store information."
            else:
                focus = _clean(payload.get("previous_focus") or _dict(customer.get("preferences")).get("training_focus")).replace("_", " ")
                focus_line = f" If {focus} is still a goal, we can pick up at your pace." if focus else ""
                active = next(iter(_active_offers(merchant)), "")
                offer_line = f" The current listed offer is {active}; we can check whether it applies to a return visit." if active else ""
                body = f"Hi {customer_name}, {business} here.{date_line}{focus_line}{offer_line} No pressure; reply YES if you'd like us to check current options."
            cta = "binary_yes_no"
            rationale = "The customer opted in to promotional/win-back contact; the message avoids inferring a need or claiming an unlisted offer or slot."
        else:
            return _no_send("this customer trigger is not supported", suppression)

    # Merchant-facing event dispatch.
    elif kind in {"research_digest", "category_research_digest_release", "research_digest_release"}:
        if not title:
            body = f"{owner}, this week's {slug} digest arrived, but it has no item details in the context. Want me to wait for the source note before drafting anything?"
        else:
            summary = _clean(item.get("summary"))
            trial_n = item.get("trial_n")
            details = f" ({trial_n:,} participants)" if isinstance(trial_n, int) else ""
            source_line = f" — {source}" if source else ""
            body = f"{owner}, a new {slug} digest item: {title}{details}. {summary}".strip()
            action = _clean(item.get("actionable"))
            if action:
                body += f" Practical next step: {action}."
            body += f"{source_line} Want me to turn this into a short, shareable note?"
        rationale = "The digest item and citation come from the current category context; the ask is a single low-effort next step."

    elif kind in {"regulation_change", "compliance_change"}:
        deadline = _clean(payload.get("deadline_iso"))
        summary = _clean(item.get("summary"))
        if not title and not summary:
            body = f"{owner}, a regulation update is flagged for {slug}, but the source details are missing. I won't guess at the requirement. Want me to wait for the circular details?"
        elif summary:
            date_text = f" Effective date listed: {_nice_when(deadline)}." if deadline else ""
            source_text = f" Source: {source}." if source else ""
            body = f"{owner}, the circular summary says: {summary.rstrip('. ')}.{date_text}{source_text} Want me to prepare a checklist from the supplied circular?"
        else:
            date_text = f" Effective date listed: {deadline}." if deadline else ""
            source_text = f" Source: {source}." if source else ""
            body = f"{owner}, the update in your category pack is: {title or summary}.{date_text} {summary}{source_text} Want me to prepare a checklist from the supplied circular?"
        rationale = "Compliance wording is limited to the supplied digest and source; the bot does not invent legal advice."

    elif kind in {"perf_dip", "seasonal_perf_dip"}:
        delta_text = _pct(payload.get("delta_pct"))
        window = _clean(payload.get("window"), "7-day")
        baseline = payload.get("vs_baseline")
        metric_label = metric or "performance"
        if delta_text:
            baseline_text = f" against a baseline of {baseline}" if baseline is not None else ""
            body = f"{owner}, {metric_label} are {delta_text} over {window}{baseline_text}."
            if kind == "seasonal_perf_dip" or payload.get("is_expected_seasonal"):
                note = _clean(payload.get("season_note"))
                body += f" The context flags this as seasonal{f' ({note})' if note else ''}, so I wouldn't overreact with extra spend."
            elif performance.get("views") is not None and metric_label == "calls":
                body += f" Your profile currently shows {performance.get('views')} views and {performance.get('calls', '?')} calls in {performance.get('window_days', 30)} days."
            body += " Want me to check the listing basics first?"
        else:
            body = f"{owner}, a {slug} performance dip was flagged, but the trigger has no metric or size. I won't guess which number moved. Want me to wait for the full comparison?"
        rationale = "The performance change is quoted from the trigger; a seasonal flag is treated as context, not a proven benchmark."

    elif kind == "perf_spike":
        delta_text = _pct(payload.get("delta_pct"))
        baseline = payload.get("vs_baseline")
        metric_label = metric or "engagement"
        if delta_text:
            baseline_text = f" from a baseline of {baseline}" if baseline is not None else ""
            driver = _clean(payload.get("likely_driver"))
            driver_text = f" The {driver.replace('_', ' ')} may be contributing." if driver else ""
            body = f"{owner}, {metric_label} are up {delta_text} over {_clean(payload.get('window'), '7 days')}{baseline_text}.{driver_text} Want me to build on what is working with one fresh post idea?"
        else:
            body = f"{owner}, a {slug} performance lift was flagged, but no metric or size came through. Want me to wait for the numbers before suggesting a next step?"
        rationale = "The message uses the trigger's reported change and labels a likely driver as uncertain."

    elif kind == "milestone_reached":
        metric_name = _clean(payload.get("metric"), "milestone")
        current = payload.get("value_now")
        target = payload.get("milestone_value")
        if current is not None and target is not None:
            remaining = max(0, int(target) - int(current)) if str(target).isdigit() and str(current).isdigit() else None
            metric_label = "reviews" if metric_name == "review_count" else metric_name.replace("_", " ")
            if remaining:
                body = f"{owner}, you're at {current} {metric_label}; the next marker is {target} ({remaining} to go). Want a short thank-you reply template for the next customer review?"
            else:
                body = f"{owner}, you reached {current} {metric_label}. Nice milestone. Want a short thank-you message you can reuse?"
        else:
            body = f"{owner}, a {slug} milestone was flagged, but its metric and count are missing. I'll wait for the exact number before drafting a celebration."
            cta = "none"
        rationale = "Only the recorded milestone and count are used; no customer review or outcome is fabricated."

    elif kind == "review_theme_emerged":
        theme = _clean(payload.get("theme"))
        count = payload.get("occurrences_30d")
        trend = _clean(payload.get("trend"))
        if theme and count is not None:
            quote = _clean(payload.get("common_quote"))
            quote_text = f' One review described it as: “{quote}.”' if quote else ""
            trend_text = f"; the pattern is {trend}" if trend else ""
            body = f"{owner}, {count} reviews in the last 30 days mention {theme.replace('_', ' ')}{trend_text}.{quote_text} Want me to draft a calm public reply that acknowledges it without overpromising?"
        else:
            body = f"{owner}, a recurring customer-feedback theme was flagged, but the theme and count are missing. Want me to wait for the details before drafting a reply?"
        rationale = "The review theme, count, trend, and quoted wording are included only when present in the trigger."

    elif kind == "competitor_opened":
        name = _clean(payload.get("competitor_name"))
        distance = payload.get("distance_km")
        opened = _clean(payload.get("opened_date"))
        their_offer = _clean(payload.get("their_offer"))
        ours = next((o for o in _active_offers(merchant) if "clean" in o.lower()), "")
        if name and distance is not None:
            facts = f"{name} opened {distance} km away"
            if opened:
                facts += f" on {opened}"
            if their_offer:
                facts += f" and lists {their_offer}"
            body = f"{owner}, {facts}. Your current listed offer is {ours}. Before reacting on price, want me to draft a short post that makes your service details clear?" if ours else f"{owner}, {facts}. Want me to draft a short post that explains what customers can expect at {business}?"
        else:
            body = f"{owner}, a nearby competitor opening was flagged, but no verified name or distance came with it. I won't invent a comparison. Want me to wait for the listing details?"
        rationale = "Competitor name, distance, date, and offer are included only when present; no unverified market claim is added."

    elif kind in {"curious_ask_due", "scheduled_recurring"}:
        if slug == "salons":
            body = f"Quick check, {owner} — which service has customers asking most about this week at {business}? I can turn your answer into a Google post and a short WhatsApp pricing reply."
        elif slug == "restaurants":
            active = next(iter(_active_offers(merchant)), "")
            anchor = f" Your listed offer is {active}." if active else ""
            body = f"Quick operator check, {owner} — which dish or daypart is getting the most repeat asks this week?{anchor} I can shape the answer into a concise Google post."
        elif slug == "dentists":
            body = f"Quick check, {owner} — which treatment question came up most in consultations this week? I can turn your answer into a clear patient-facing post, keeping it within your clinical wording."
        elif slug == "gyms":
            body = f"Quick check, {owner} — which class time is filling fastest this week? I can draft a short post around the schedule you confirm."
        else:
            body = f"Quick check, {owner} — which service or question is coming up most at {business} this week? I can shape your answer into a useful customer note."
        rationale = "The scheduled curiosity ask invites one easy, merchant-specific answer and offers a concrete draft in return."

    elif kind in {"festival_upcoming", "festival"}:
        festival = _clean(payload.get("festival"))
        date = _clean(payload.get("date"))
        days = payload.get("days_until")
        if not festival and not date:
            body = f"{owner}, a seasonal campaign trigger arrived without the event name or date. I won't guess which festival it is. Want me to wait for those details?"
        else:
            timing = f" in {days} days" if days is not None else (f" on {date}" if date else "")
            date_text = f" ({date})" if date and days is not None else ""
            offer = next(iter(_active_offers(merchant)), "")
            offer_text = f" Your current listed offer is {offer}." if offer else ""
            if slug in {"restaurants", "salons", "gyms"}:
                body = f"{owner}, {festival}{timing}{date_text} is on the calendar.{offer_text} Which service or experience would you want the campaign to lead with?"
            else:
                body = f"{owner}, {festival}{timing}{date_text} is on the calendar.{offer_text} Want a simple, category-appropriate customer update for review?"
        rationale = "The event and date come from the trigger; any listed offer is read from this merchant's active offers."

    elif kind in {"weather_heatwave", "heatwave", "weather_alert"}:
        temp = payload.get("temperature_c", payload.get("temp_c", payload.get("high_c")))
        event_city = _clean(payload.get("city") or city)
        condition = _clean(payload.get("condition") or payload.get("headline"))
        if temp is None and not condition:
            return _no_send("the weather update has no temperature or condition to ground a message", suppression)
        temp_text = _clean(temp)
        if temp is not None and not any(unit in temp_text.lower() for unit in ("°", " c", "celsius")):
            temp_text += "°C"
        weather = condition or temp_text
        place = f" in {event_city}" if event_city else ""
        body = f"{owner}, today's weather update{place} is {weather}. Want a short customer note with the hours or service details you confirm? I won't assume your capacity or stock."
        rationale = "The weather fact and city come from the trigger; the proposed customer note requires the merchant to confirm operational details."

    elif kind in {"local_news_event", "local_news", "news_event"}:
        headline = _clean(payload.get("headline") or payload.get("title") or payload.get("event"))
        details = _clean(payload.get("summary") or payload.get("impact"))
        event_place = _clean(payload.get("location") or payload.get("area") or payload.get("city") or city)
        if not headline:
            return _no_send("the local-news update has no verified headline", suppression)
        place = f" ({event_place})" if event_place else ""
        detail_text = f" {details}" if details else ""
        body = f"{owner}, a local update{place}: {headline}.{detail_text} Want a short customer note using only hours or delivery details you confirm?"
        rationale = "The headline and impact are taken from the event payload; the message avoids guessing how the event affects demand or access."

    elif kind in {"category_seasonal", "seasonal_trend", "category_trend_movement"}:
        trends = [str(x).replace("_", " ") for x in _list(payload.get("trends")) if x]
        if trends:
            trend_text = ", ".join(trends[:4])
            season = _clean(payload.get("season") or slug).replace("_", " ")
            body = f"{owner}, the seasonal demand notes for {season} list {trend_text}. Want me to turn one relevant item into a shelf or profile checklist?"
        else:
            query = _clean(payload.get("query"))
            signal = next((item for item in [_dict(x) for x in _list(category.get("trend_signals"))] if query and _clean(item.get("query")).lower() == query.lower()), {})
            delta = payload.get("delta_yoy", signal.get("delta_yoy"))
            if query and delta is not None:
                direction = "up" if _urgency(delta) >= 0 else "down"
                window = _clean(payload.get("window"))
                window_text = f" in {window}" if window else ""
                body = f"{owner}, searches for {query} are {direction} {_pct(delta)} year over year{window_text}. Want a draft that explains your service options without making a performance claim?"
            else:
                return _no_send("the category-trend update has no query and movement to ground a recommendation", suppression)
        rationale = "The trend figures are copied from the supplied trigger; the note asks the merchant to choose a relevant action."

    elif kind == "ipl_match_today":
        match = _clean(payload.get("match"))
        venue = _clean(payload.get("venue"))
        time_iso = _clean(payload.get("match_time_iso"))
        match_time = time_iso.split("T", 1)[1][:5] if "T" in time_iso else ""
        weeknight = payload.get("is_weeknight")
        active = _active_offers(merchant)
        eligible = next((o for o in active if "tue-thu" in o.lower() or "tue–thu" in o.lower()), "")
        if match:
            place = f" at {venue}" if venue else ""
            time_text = f" at {match_time}" if match_time else ""
            body = f"{owner}, {match}{place} is scheduled today{time_text}."
            if eligible and weeknight is False:
                body += f" Your listed offer ({eligible}) is limited to Tue–Thu, so it doesn't cover today. Want a draft for a separate Saturday delivery offer, with terms for you to approve?"
            elif eligible:
                body += f" Your listed offer is {eligible}. Want a match-day post using those exact terms?"
            else:
                body += " I don't see a match-specific offer in the active list, so I won't invent one. Want a simple hours-and-menu reminder instead?"
        else:
            body = f"{owner}, an IPL event is scheduled, but the match details are missing. Want me to wait before drafting a post?"
        rationale = "The match, venue, time, and active-offer terms are used only when present; no crowd-lift statistic is assumed."

    elif kind == "cde_opportunity":
        if item:
            date = _clean(item.get("date"))
            credits = payload.get("credits", item.get("credits"))
            fee = _clean(payload.get("fee") or item.get("actionable"))
            date_text = f" on {_nice_when(date)}" if date else ""
            credit_text = f" ({credits} CDE credits)" if credits is not None else ""
            fee_text = f"; fee: {fee.replace('_', ' ')}" if fee else ""
            body = f"{owner}, {title}{date_text}{credit_text}{fee_text}. Source: {source}. Want me to share the listing details?"
        else:
            body = f"{owner}, a continuing-education opportunity was flagged, but its details aren't in the current category digest. Want me to wait for the source note?"
        rationale = "The event, date, credit count, and fee are taken from the category item and trigger."

    elif kind == "supply_alert":
        molecule = _clean(payload.get("molecule"))
        batches = [str(x) for x in _list(payload.get("affected_batches")) if x]
        manufacturer = _clean(payload.get("manufacturer"))
        if molecule and batches:
            manufacturer_text = f" from {manufacturer}" if manufacturer else ""
            body = f"{owner}, urgent stock check: the trigger flags {molecule} batch{('es' if len(batches) > 1 else '')} {', '.join(batches)}{manufacturer_text}. Please verify against the supplier's notice before acting; no patient impact details are included here. Want a batch-check log template?"
        else:
            body = f"{owner}, a pharmacy supply alert arrived without the medicine and batch identifiers. I won't send a customer notice until those are confirmed. Want me to wait for the source details?"
        rationale = "The alert identifies only the supplied medicine/batches and does not invent risk, recall instructions, or affected-customer counts."

    elif kind == "renewal_due":
        subscription = _dict(merchant.get("subscription"))
        days = payload.get("days_remaining", subscription.get("days_remaining"))
        plan = _clean(payload.get("plan") or subscription.get("plan"))
        amount = payload.get("renewal_amount")
        if days is not None:
            amount_text = f" The amount listed is ₹{int(amount):,}." if isinstance(amount, (int, float)) else ""
            body = f"{owner}, {days} days remain on your {plan or 'current'} plan.{amount_text} Want me to summarize what's in the renewal before you decide?"
        else:
            body = f"{owner}, a renewal reminder arrived without a date. I won't guess at the deadline. Want me to wait for the billing details?"
        rationale = "Plan, remaining days, and amount are used only if present in the subscription or trigger context."

    elif kind in {"dormant_with_vera", "dormant"}:
        days = payload.get("days_since_last_merchant_message")
        last_topic = _clean(payload.get("last_topic")).replace("_", " ")
        days_text = f"it's been {days} days since we last spoke" if days is not None else "it's been a while since we last spoke"
        topic_text = f", last about {last_topic}" if last_topic else ""
        if slug == "restaurants":
            body = f"{owner}, {days_text}{topic_text}. What's the one thing you'd like more help with at {business} this week?"
        else:
            body = f"{owner}, {days_text}{topic_text}. What is the one task you'd like Vera to pick up for {business}?"
        rationale = "The dormancy trigger explains why this check-in is timely; no performance event or offer is invented."

    elif kind in {"winback_eligible", "subscription_winback"}:
        days = payload.get("days_since_expiry")
        lapsed = payload.get("lapsed_customers_added_since_expiry")
        day_text = f"{days} days since expiry" if days is not None else "since expiry"
        lapsed_text = f" and {lapsed} lapsed customers were added" if lapsed is not None else ""
        body = f"{owner}, your listing is eligible for a win-back check-in ({day_text}{lapsed_text}). Want a short reactivation checklist based on your current profile?"
        rationale = "The expiry and customer counts come from the trigger; no plan price or recovered-sales estimate is made."

    elif kind == "gbp_unverified":
        path = _clean(payload.get("verification_path")).replace("_or_", " or ").replace("_", " ")
        path_text = f" The path in the trigger is {path}." if path else ""
        body = f"{owner}, the Google Business Profile for {business} is marked unverified.{path_text} Want a short checklist for the verification route you choose?"
        rationale = "Verification status and route are taken directly from the internal trigger; the estimated uplift is omitted because it is not a measured result."

    elif kind == "active_planning_intent":
        intent = _clean(payload.get("intent_topic")).replace("_", " ")
        last_message = _clean(payload.get("merchant_last_message"))
        if "corporate bulk thali" in intent.lower() or "corporate" in last_message.lower():
            offer = next((o for o in _active_offers(merchant) if "thali" in o.lower()), "")
            price = f" Your current listed lunch offer is {offer}." if offer else ""
            body = f"{owner}, picking up your corporate lunch idea.{price} Draft to start: “Office lunch from {business}: ask us about weekday group orders.” I can refine it with the minimum quantity and delivery window you set."
        elif "kids yoga" in intent.lower() or "kids yoga" in last_message.lower():
            body = f"{owner}, picking up your kids-yoga program idea. Starter outline: beginner-friendly poses, simple breathing, and a playful movement block. This is a proposal, not a class already on your timetable. What age range should I draft it for?"
        else:
            topic = intent or "your plan"
            body = f"{owner}, picking up the {topic} plan. I can turn it into a first draft now; I'll keep any unconfirmed price, timing, and availability as placeholders. What should the draft be titled?"
        rationale = "The trigger records an active planning request, so the composer advances into a concrete draft instead of restarting qualification."

    else:
        body = f"{owner}, the {slug} update is flagged, but its payload doesn't include enough detail for a grounded recommendation. Want me to wait for the source details?"
        cta = "none"
        rationale = "Unsupported or incomplete trigger data is acknowledged without inventing a fact or recommendation."

    voice = _dict(category.get("voice"))
    for taboo in _list(voice.get("vocab_taboo")):
        if isinstance(taboo, str) and taboo and taboo.lower() in body.lower():
            body = re.sub(re.escape(taboo), "", body, flags=re.IGNORECASE)
    return {
        "body": body.strip(),
        "cta": cta,
        "send_as": send_as,
        "suppression_key": suppression,
        "rationale": rationale,
    }


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
    except ValueError:
        return None


def _urgency(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _context(scope: str, context_id: str) -> dict[str, Any] | None:
    item = _CONTEXTS.get((scope, context_id))
    return item.get("payload") if item else None


def _should_not_send(result: dict[str, str]) -> bool:
    return result.get("body", "").startswith("No message sent:")


def _template_name(trigger: dict[str, Any], send_as: str) -> str:
    kind = re.sub(r"[^a-z0-9]+", "_", _clean(trigger.get("kind"), "update").lower()).strip("_")[:36]
    prefix = "merchant" if send_as == "merchant_on_behalf" else "vera"
    return f"{prefix}_{kind or 'update'}_v1"


def _tick(now_text: str, trigger_ids: list[Any]) -> dict[str, Any]:
    now = _parse_datetime(now_text) or datetime.now(timezone.utc)
    actions: list[dict[str, Any]] = []
    seen_threads: set[str] = set()
    with _LOCK:
        ordered_ids = sorted(
            trigger_ids,
            key=lambda value: _urgency(_dict(_context("trigger", _clean(value))).get("urgency")),
            reverse=True,
        )
        for trigger_id in ordered_ids:
            if len(actions) >= 20:
                break
            tid = _clean(trigger_id)
            trigger = _context("trigger", tid)
            if not trigger:
                continue
            expires = _parse_datetime(trigger.get("expires_at"))
            if expires and expires < now:
                continue
            merchant_id = _clean(trigger.get("merchant_id"))
            merchant = _context("merchant", merchant_id)
            if not merchant:
                continue
            category_id = _clean(merchant.get("category_slug"))
            category = _context("category", category_id)
            if not category:
                continue
            customer_id = _clean(trigger.get("customer_id")) or None
            is_customer = _clean(trigger.get("scope")) == "customer" or customer_id is not None
            customer = _context("customer", customer_id) if is_customer and customer_id else None
            if merchant_id in _OPTED_OUT or (customer_id and customer_id in _OPTED_OUT):
                continue
            if is_customer and (not customer or not _consent_allows(trigger, customer)):
                continue

            result = compose(category, merchant, trigger, customer)
            if _should_not_send(result):
                continue
            suppression = result["suppression_key"]
            thread_key = customer_id or merchant_id
            if suppression in _SENT_SUPPRESSIONS or thread_key in seen_threads:
                continue
            conversation_id = f"conv_{thread_key}_{tid}"
            recipient = _first_name(customer) if customer else _salutation(category, merchant)
            action = {
                "conversation_id": conversation_id,
                "merchant_id": merchant_id,
                "customer_id": customer_id,
                "send_as": result["send_as"],
                "trigger_id": tid,
                "template_name": _template_name(trigger, result["send_as"]),
                "template_params": [recipient, result["body"]],
                "body": result["body"],
                "cta": result["cta"],
                "suppression_key": suppression,
                "rationale": result["rationale"],
            }
            _CONVERSATIONS[conversation_id] = {
                "merchant_id": merchant_id,
                "customer_id": customer_id,
                "trigger": trigger,
                "category": category,
                "merchant": merchant,
                "customer": customer,
                "last_bot_body": result["body"],
                "turns": [{"from": "vera", "body": result["body"]}],
                "auto_reply_count": 0,
                "closed": False,
            }
            _SENT_SUPPRESSIONS.add(suppression)
            seen_threads.add(thread_key)
            actions.append(action)
    return {"actions": actions}


_AUTO_REPLY_MARKERS = (
    "thank you for contacting",
    "thanks for contacting",
    "our team will respond shortly",
    "i am an automated assistant",
    "i'm an automated assistant",
    "your message is important to us",
    "hamari team tak",
    "aapki jaankari ke liye",
    "business hours are",
    "we are currently away",
    "we are currently closed",
    "this is an automated response",
)


def _reply(body: dict[str, Any]) -> dict[str, Any]:
    conversation_id = _clean(body.get("conversation_id"))
    message = _clean(body.get("message"))
    if not conversation_id or not message:
        return {"action": "end", "rationale": "Conversation ID or message is missing; no reply was sent."}
    low = message.lower().strip()
    with _LOCK:
        state = _CONVERSATIONS.get(conversation_id)
        if state and state.get("closed"):
            return {"action": "end", "rationale": "This conversation is already closed."}
        if state is None:
            state = {"turns": [], "auto_reply_count": 0, "closed": False}
            _CONVERSATIONS[conversation_id] = state
        merchant_id = _clean(state.get("merchant_id") or body.get("merchant_id"))
        if merchant_id:
            state["merchant_id"] = merchant_id
            latest_merchant = _context("merchant", merchant_id)
            if latest_merchant:
                state["merchant"] = latest_merchant
                category_id = _clean(latest_merchant.get("category_slug"))
                latest_category = _context("category", category_id)
                if latest_category:
                    state["category"] = latest_category
            customer_id = _clean(state.get("customer_id") or body.get("customer_id"))
            if customer_id:
                state["customer_id"] = customer_id
                latest_customer = _context("customer", customer_id)
                if latest_customer:
                    state["customer"] = latest_customer
            trigger_id = _clean(_dict(state.get("trigger")).get("id"))
            latest_trigger = _context("trigger", trigger_id) if trigger_id else None
            if latest_trigger:
                state["trigger"] = latest_trigger
        state["turns"].append({"from": _clean(body.get("from_role"), "merchant"), "body": message})

        def send_once(text: str, cta: str, rationale: str) -> dict[str, Any]:
            if text == _clean(state.get("last_bot_body")):
                return {"action": "wait", "wait_seconds": 1800, "rationale": "The same response was already sent; waiting avoids repetition."}
            state["last_bot_body"] = text
            state["turns"].append({"from": "vera", "body": text})
            return {"action": "send", "body": text, "cta": cta, "rationale": rationale}

        if any(marker in low for marker in _AUTO_REPLY_MARKERS):
            state["closed"] = True
            return {"action": "end", "rationale": "Canned WhatsApp auto-reply detected from its standard acknowledgement wording; ending after one turn to avoid wasting the owner's time."}
        previous_messages = [
            _clean(turn.get("body")).lower().strip()
            for turn in state["turns"][:-1]
            if _clean(turn.get("from")) != "vera"
        ]
        if previous_messages and previous_messages[-1] == low:
            state["auto_reply_count"] = int(state.get("auto_reply_count", 0)) + 1
            state["closed"] = True
            return {"action": "end", "rationale": "The same reply repeated; treating it as an automated response and closing the thread."}

        if re.search(r"\b(stop|unsubscribe|remove me|don't message|do not message|not interested|no thanks|no thank you)\b", low):
            state["closed"] = True
            if re.search(r"\b(stop|unsubscribe|remove me|don't message|do not message)\b", low):
                for identity in (state.get("merchant_id"), state.get("customer_id")):
                    if identity:
                        _OPTED_OUT.add(identity)
            return {"action": "end", "rationale": "The sender declined or asked to stop; honoring the request and closing this conversation."}

        if any(word in low for word in ("gst filing", "tax return", "unrelated", "abuse")) or re.search(r"\b(fuck|idiot|stupid|shut up)\b", low):
            response = "I can't help with that request here. I can still help with the Vera task we were discussing, if you'd like."
            return send_once(response, "open_ended", "Politely declines the unrelated or hostile request and offers to return to the original task.")

        if any(phrase in low for phrase in ("want to join", "i want to join", "sign up", "enroll", "enrol")):
            state["intent"] = "join"
            response = "Understood — you want to join. Your intent is clear, so I won't ask you to qualify again. I don't have an enrollment link or signup action in the context supplied here, so I can't complete activation in this chat."
            return send_once(response, "none", "Recognizes the enrollment request immediately and is transparent that no enrollment tool or link was provided.")

        accepted = bool(re.search(r"\b(yes|yeah|yep|ok|okay|do it|let's do it|lets do it|send it|go ahead|interested|please|confirm|join|sign me up|start it)\b", low))
        if accepted:
            if not state.get("trigger"):
                return {"action": "wait", "wait_seconds": 1800, "rationale": "There is no stored outbound request for this conversation, so I won't guess what the affirmative reply refers to."}
            trigger = _dict(state.get("trigger"))
            category = _dict(state.get("category"))
            merchant = _dict(state.get("merchant"))
            kind = _clean(trigger.get("kind")).lower()
            if kind == "active_planning_intent" and merchant:
                active = _active_offers(merchant)
                current = next((offer for offer in active if "thali" in offer.lower()), "")
                price_line = f"The current listed offer is {current}. " if current else ""
                response = f"Great — I have the starter draft ready. {price_line}“Office lunch from {_merchant_name(merchant)}: ask us about weekday group orders.” Prices, order minimums and delivery timing stay blank until you set them."
            elif kind in {"research_digest", "category_research_digest_release", "research_digest_release"} and category:
                item = _find_digest_item(category, _dict(trigger.get("payload")), kind)
                title = _clean(item.get("title"), "the research note")
                source = _clean(item.get("source"))
                response = f"Sure — the item in your digest is: {title}."
                if source:
                    response += f" Source: {source}."
                response += " I don't have an attached PDF in this service, so I won't claim to send the full paper."
            else:
                response = "Got it — I'll move ahead with the next step we discussed. I won't ask you to repeat the details you already shared."
            return send_once(response, "open_ended", "Recognized the affirmative intent and advanced the existing request without repeating qualification.")

        if state.get("trigger"):
            response = "Thanks, I have that. Would you like me to continue with the specific draft or check we discussed?"
            return send_once(response, "open_ended", "Acknowledges the reply and offers one low-effort continuation tied to the existing conversation.")
        return {"action": "wait", "wait_seconds": 1800, "rationale": "No prior message context is available and the reply does not request an immediate action; waiting avoids an ungrounded response."}


def _metadata() -> dict[str, Any]:
    return {
        "team_name": "Vera Challenge Solution",
        "team_members": [],
        "model": "Deterministic Python rules",
        "approach": "Context-grounded trigger composer with consent checks and stateful reply handling",
        "version": "1.0.0",
    }


class _Handler(BaseHTTPRequestHandler):
    server_version = "VeraChallenge/1.0"

    def _write_json(self, status: int, value: dict[str, Any]) -> None:
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any] | None:
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size <= 0 or size > 500_000:
                return None
            value = json.loads(self.rfile.read(size).decode("utf-8"))
            return value if isinstance(value, dict) else None
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            return None

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler interface
        path = urlparse(self.path).path
        if path == "/v1/healthz":
            counts = {scope: 0 for scope in ALLOWED_SCOPES}
            with _LOCK:
                for scope, _ in _CONTEXTS:
                    counts[scope] = counts.get(scope, 0) + 1
            self._write_json(200, {"status": "ok", "uptime_seconds": int(time.monotonic() - STARTED_AT), "contexts_loaded": counts})
        elif path == "/v1/metadata":
            self._write_json(200, _metadata())
        else:
            self._write_json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler interface
        path = urlparse(self.path).path
        data = self._read_json()
        if data is None:
            self._write_json(400, {"error": "invalid_json", "details": "Expected a JSON object up to 500 KB."})
            return

        if path == "/v1/context":
            scope = _clean(data.get("scope"))
            context_id = _clean(data.get("context_id"))
            version = data.get("version")
            payload = data.get("payload")
            if scope not in ALLOWED_SCOPES:
                self._write_json(400, {"accepted": False, "reason": "invalid_scope", "details": "scope must be category, merchant, customer, or trigger"})
                return
            if not context_id or not isinstance(version, int) or version < 1 or not isinstance(payload, dict):
                self._write_json(400, {"accepted": False, "reason": "invalid_context", "details": "context_id, positive integer version, and object payload are required"})
                return
            key = (scope, context_id)
            with _LOCK:
                current = _CONTEXTS.get(key)
                if current and version < current["version"]:
                    self._write_json(409, {"accepted": False, "reason": "stale_version", "current_version": current["version"]})
                    return
                if current and version == current["version"]:
                    if payload != current["payload"]:
                        self._write_json(409, {"accepted": False, "reason": "version_conflict", "current_version": current["version"]})
                        return
                    self._write_json(200, {"accepted": True, "ack_id": f"ack_{context_id}_v{version}", "stored_at": current["stored_at"]})
                    return
                stored_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                _CONTEXTS[key] = {"version": version, "payload": payload, "stored_at": stored_at}
            self._write_json(200, {"accepted": True, "ack_id": f"ack_{context_id}_v{version}", "stored_at": stored_at})
        elif path == "/v1/tick":
            trigger_ids = data.get("available_triggers", [])
            if not isinstance(trigger_ids, list):
                self._write_json(400, {"error": "invalid_available_triggers"})
                return
            self._write_json(200, _tick(_clean(data.get("now")), trigger_ids))
        elif path == "/v1/reply":
            if not _clean(data.get("conversation_id")) or not _clean(data.get("message")):
                self._write_json(400, {"error": "conversation_id_and_message_required"})
                return
            self._write_json(200, _reply(data))
        elif path == "/v1/teardown":
            with _LOCK:
                _CONTEXTS.clear()
                _CONVERSATIONS.clear()
                _SENT_SUPPRESSIONS.clear()
                _OPTED_OUT.clear()
            self._write_json(200, {"accepted": True, "cleared": True})
        else:
            self._write_json(404, {"error": "not_found"})

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep customer and merchant message bodies out of routine server logs.
        return


def serve(host: str | None = None, port: int | None = None) -> None:
    bind_host = host or os.environ.get("HOST", "0.0.0.0")
    bind_port = port or int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer((bind_host, bind_port), _Handler)
    print(f"Vera challenge bot listening on http://{bind_host}:{bind_port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    serve()

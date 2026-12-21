"""Small offline intent classifier. Only tools can supply order facts."""

import math
import re
from collections import Counter

from roads import itinerary
from routes import destination
from store import actor, first_drop, now, one, stop


def dispatch_issue(o):
    if o["status"] != "READY" or o["rider_id"]:
        return None
    row = one("SELECT parked FROM dispatch_faults WHERE order_id=?", o["id"])
    if not row:
        return None
    return "DISPATCH_PAUSED" if row["parked"] else "DISPATCH_RETRY"


def snapshot(o):
    s = o["status"]
    data = {
        "id": o["id"],
        "status": s,
        "rider_id": o["rider_id"],
        "location": None,
        "eta_seconds": None,
        "eta_source": "unavailable",
        "distance_m": None,
        "dispatch_issue": dispatch_issue(o),
    }
    if s in ("DELIVERED", "CANCELLED") or not o["rider_id"]:
        return data
    r = actor(o["rider_id"])
    if now() - r["seen"] >= 60:
        return data
    data["location"] = {"lat": r["lat"], "lng": r["lng"]}
    points = [r]
    handling = 0
    if s == "READY":
        points.append(actor(o["restaurant_id"]))
        handling = 60
    if stop(o["id"]):
        prior = first_drop(o["id"])
        data["stops_before"] = int(prior is not None)
        if prior:
            # Only expose a count and the combined estimate to the second customer.
            points.append(destination(prior, actor))
            handling += 30
    points.append(destination(o, actor))
    data.update(itinerary(points, handling))
    return data


def delay(o):
    s = o["status"]
    age = now() - o["updated"]
    if s in ("DELIVERED", "CANCELLED"):
        return "CLOSED"
    if not o["paid"]:
        return "AWAITING_PAYMENT"
    if s == "PLACED":
        return "AWAITING_RESTAURANT"
    if s == "ACCEPTED" and age > 900:
        return "LONG_PREPARATION"
    if s == "READY" and not o["rider_id"]:
        return dispatch_issue(o) or "AWAITING_RIDER"
    if o["rider_id"] and now() - actor(o["rider_id"])["seen"] >= 60:
        return "STALE_LOCATION"
    if s == "READY" and age > 600:
        return "LONG_PICKUP"
    if s == "PICKED_UP" and age > 1800:
        return "LONG_DELIVERY"
    return "NO_CONFIRMED_DELAY"


# Small offline multinomial Naive Bayes model with a closed set of supported tools.
TRAINING = {
    "status": "where where location track status rider delivery address arrived pickup reached progress kaha kahan kidhar track कहाँ कहां स्थिति पहुंचा पहुँचा ट्रैक लोकेशन",
    "delay": "why why late late delayed delay slow taking long reason waiting still overdue problem kyu kyun kyo deri late देरी देर क्यों लेट इंतजार अटका अटकी stuck",
    "eta": "when eta minutes time remaining distance arrival far arrive expected soon kab samay kitna time कितनी कितना समय कब आएगा पहुंचेगा पहुँचेगा दूरी",
    "payment": "payment payment paid pay bill amount money cost charges debit price paisa paise bhugtan भुगतान पैसे पैसा राशि पेमेंट हुआ",
    "dispatch": "dispatch dispatch offer offers assigned assignment reassigned reassign replacement switch switched redispatch badla badal badla badli बदला बदली बदल असाइन ऑफर डिस्पैच",
    "timeline": "history timeline events latest last update changed previous log activity updates पिछला अपडेट इतिहास आखिरी",
    "batch": "batch batched stop stops drop shared route first second another together deliveries pehle dusra रूट पहला दूसरा स्टॉप पहले",
}
counts = {k: Counter(v.split()) for k, v in TRAINING.items()}
vocab = set().union(*counts.values())


def classify(q):
    words = [w for w in re.findall(r"[a-z]+|[\u0900-\u097f]+", q.lower()) if w in vocab]
    if not words:
        return "unknown"

    def score(k):
        c = counts[k]
        return sum(math.log((c[w] + 1) / (c.total() + len(vocab))) for w in words)

    return max(counts, key=score)


REASONS = {
    "DISPATCH_PAUSED": "Rider assignment is paused for operator review.",
    "DISPATCH_RETRY": "Dispatch encountered an error and a retry is scheduled.",
    "CLOSED": "The order is closed.",
    "AWAITING_PAYMENT": "Payment confirmation is still pending.",
    "AWAITING_RESTAURANT": "The restaurant has not accepted the paid order yet.",
    "AWAITING_RIDER": "The food is ready. Dispatch is waiting for a rider to accept.",
    "STALE_LOCATION": "The rider has not sent a location in at least 60 seconds. A new ping is needed for an ETA.",
    "LONG_PREPARATION": "The restaurant accepted over 15 minutes ago and has not marked the order ready.",
    "LONG_PICKUP": "More than 10 minutes have passed since assignment without pickup.",
    "LONG_DELIVERY": "The order was picked up over 30 minutes ago and has not been delivered.",
    "NO_CONFIRMED_DELAY": "There is no confirmed cause of delay in the order data.",
}


HINDI_REASONS = {
    "DISPATCH_PAUSED": "राइडर का चयन रुका है। ऑपरेटर को इसकी जाँच करनी है।",
    "DISPATCH_RETRY": "राइडर चुनने में समस्या आई है। सिस्टम फिर से कोशिश करेगा।",
    "CLOSED": "ऑर्डर बंद हो चुका है।",
    "AWAITING_PAYMENT": "भुगतान की पुष्टि बाकी है।",
    "AWAITING_RESTAURANT": "भुगतान हो गया है। रेस्टोरेंट ने अभी ऑर्डर स्वीकार नहीं किया है।",
    "AWAITING_RIDER": "खाना तैयार है। राइडर का ऑर्डर स्वीकार करना बाकी है।",
    "STALE_LOCATION": "राइडर की लोकेशन कम से कम 60 सेकंड पुरानी है।",
    "LONG_PREPARATION": "रेस्टोरेंट को ऑर्डर स्वीकार किए 15 मिनट से अधिक हो गए हैं। खाना अभी तैयार नहीं दिख रहा है।",
    "LONG_PICKUP": "राइडर को ऑर्डर मिले 10 मिनट से अधिक हो गए हैं। पिकअप बाकी है।",
    "LONG_DELIVERY": "पिकअप हुए 30 मिनट से अधिक हो गए हैं। डिलीवरी बाकी है।",
    "NO_CONFIRMED_DELAY": "रिकॉर्ड में देरी की वजह की पुष्टि नहीं है।",
}


def latest_event(o):
    row = one(
        "SELECT event,at FROM history WHERE order_id=? ORDER BY seq DESC LIMIT 1",
        o["id"],
    )
    return dict(row) if row else {"event": o["status"], "at": o["updated"]}


def payment_state(o):
    return {"paid": bool(o["paid"]), "amount_minor": o["total"]}


def dispatch_summary(o):
    # No IDs or contact information from previous riders.
    stats = one(
        """SELECT COUNT(*) AS offers,
          COUNT(*) FILTER(WHERE state='revoked') AS replacements,
          COUNT(*) FILTER(WHERE state='expired' OR (state='open' AND expires<=?)) AS expired
          FROM offers WHERE order_id=?""",
        now(),
        o["id"],
    )
    return dict(stats)


TOOLS = {
    "get_dispatch_summary": dispatch_summary,
    "get_order_tracking": snapshot,
    "classify_delay": delay,
    "get_payment_state": payment_state,
    "get_latest_event": latest_event,
}


def answer(o, q):
    intent = classify(q)
    hi = bool(re.search(r"[\u0900-\u097f]", q)) or bool(
        re.search(r"\b(kab|kahan|kidhar|kyu|kyun|kitna|hai|mera|deri)\b", q.lower())
    )
    calls = ["get_order_tracking", "classify_delay"]
    if intent in ("delay", "dispatch"):
        calls.append("get_dispatch_summary")
    if intent == "payment":
        calls.append("get_payment_state")
    if intent == "timeline":
        calls.append("get_latest_event")
    facts = {name: TOOLS[name](o) for name in calls}
    data = facts["get_order_tracking"]
    reason = facts["classify_delay"]
    lines = [("ऑर्डर की स्थिति " if hi else "Order status is ") + data["status"] + "."]
    if intent in ("delay", "dispatch"):
        if intent == "delay" or reason in (
            "DISPATCH_PAUSED",
            "DISPATCH_RETRY",
            "AWAITING_RIDER",
            "STALE_LOCATION",
        ):
            lines.append((HINDI_REASONS if hi else REASONS)[reason])
        history = facts["get_dispatch_summary"]
        if intent == "dispatch":
            lines.append(
                f"भेजे गए ऑफर {history['offers']}। समय सीमा खत्म हुए ऑफर {history['expired']}।"
                if hi
                else f"Offers sent {history['offers']}. Expired offers {history['expired']}."
            )
        if history["replacements"]:
            lines.append(
                "पिछले राइडर की लोकेशन मिलनी बंद होने पर रेस्टोरेंट ने खाना अपने पास होने की पुष्टि की और नई खोज शुरू हुई।"
                if hi
                else "The previous rider stopped sending GPS updates. The restaurant confirmed it still had the food and requested a new search."
            )
        elif intent == "dispatch":
            lines.append(
                "राइडर बदलने का कोई रिकॉर्ड नहीं है।"
                if hi
                else "No rider replacement was recorded."
            )
        if (
            intent == "dispatch"
            and data["rider_id"]
            and data["status"] in ("READY", "PICKED_UP")
        ):
            lines.append("एक राइडर असाइन है।" if hi else "A rider is assigned.")

    if intent == "payment":
        p = facts["get_payment_state"]
        state = (
            (
                "भुगतान की पुष्टि हो गई है।"
                if p["paid"]
                else "भुगतान की पुष्टि नहीं हुई है।"
            )
            if hi
            else ("Payment confirmed." if p["paid"] else "Payment not confirmed.")
        )
        lines.append(
            state
            + (" कुल राशि " if hi else " Order total ")
            + f"₹{p['amount_minor']/100:.2f}."
        )
    if intent == "timeline":
        entry = facts["get_latest_event"]
        age = max(0, int(now() - entry["at"]))
        lines.append(
            f"आखिरी अपडेट {entry['event']} करीब {age} सेकंड पहले।"
            if hi
            else f"Last recorded event was {entry['event']} about {age} seconds ago."
        )
    if intent == "unknown":
        lines.append(
            "आप लोकेशन, देरी, समय, भुगतान, रूट, राइडर बदलने या आखिरी अपडेट पूछ सकते हैं।"
            if hi
            else "Ask about location, delays, ETA, payment, route, dispatch or the latest update."
        )
    if data.get("stops_before"):
        lines.append(
            "आपसे पहले एक और डिलीवरी है।"
            if hi
            else "One delivery is scheduled before yours."
        )
    elif intent == "batch":
        lines.append(
            "इस ऑर्डर से पहले कोई दूसरा स्टॉप रिकॉर्ड में नहीं है।"
            if hi
            else "No preceding stop is recorded for this order."
        )
    if data["location"] and intent in ("status", "eta", "batch", "delay"):
        loc = data["location"]
        secs = data["eta_seconds"]
        if intent == "status":
            lines.append(
                ("राइडर की लोकेशन " if hi else "Rider at ")
                + f"{loc['lat']:.5f}, {loc['lng']:.5f}."
            )
        lines.append(
            f"अनुमानित समय {secs} सेकंड।"
            if hi
            else f"Estimated arrival in {secs} seconds."
        )
    elif (
        not data["location"]
        and data["status"] not in ("DELIVERED", "CANCELLED")
        and intent in ("status", "eta", "delay")
    ):
        lines.append(
            "अभी लाइव लोकेशन और ETA उपलब्ध नहीं हैं।"
            if hi
            else "Live location and ETA unavailable."
        )
    return dict(
        answer=" ".join(lines),
        intent=intent,
        language="hi" if hi else "en",
        delay_reason=reason,
        tools=calls,
        **data,
    )

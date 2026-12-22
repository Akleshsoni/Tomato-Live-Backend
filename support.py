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
    "status": "where where location track status rider delivery address arrived pickup reached progress tracking whereabouts locate map food kaha kahan kidhar kha track कहाँ कहां स्थिति पहुंचा पहुँचा ट्रैक लोकेशन",
    "delay": "why why late late delayed delay slow taking long reason waiting still overdue problem kyu kyun kyo deri late देरी देर क्यों लेट इंतजार अटका अटकी stuck holdup hasn move moving atka ruk raha विलंब रुका",
    "eta": "when eta minutes time remaining distance arrival far arrive expected soon deliver reach arrives coming arrive aayega aaega pahuchega aega kab samay kitna time कितनी कितना समय कब आएगा पहुंचेगा पहुँचेगा दूरी बचे मिनट लगेगा",
    "payment": "payment payment paid pay bill amount received successful money cost charges debit price paisa paise bhugtan भुगतान पैसे पैसा राशि पेमेंट हुआ",
    "dispatch": "dispatch dispatch offer offers assigned assignment reassigned reassign replacement switch switched redispatch badla badal badla badli बदला बदली बदल असाइन ऑफर डिस्पैच",
    "timeline": "history timeline events latest last update changed previous log activity updates पिछला अपडेट इतिहास आखिरी",
    "cancel": "cancel cancel cancelled cancellation canceling cancelling canceled रद्द कैंसल कैंसिल निरस्त रद",
    "batch": "batch batched stop stops drop shared route first second another together deliveries pehle dusra रूट पहला दूसरा स्टॉप पहले",
}
counts = {k: Counter(v.split()) for k, v in TRAINING.items()}
vocab = set().union(*counts.values())


def classify(q):
    words = [w for w in re.findall(r"[a-z]+|[\u0900-\u097f]+", q.lower()) if w in vocab]
    if not words:
        return "unknown"
    # Handle explicit cancellation questions before general order vocabulary.
    if any(word in counts["cancel"] for word in words):
        return "cancel"

    def score(k):
        c = counts[k]
        return sum(math.log((c[w] + 1) / (c.total() + len(vocab))) for w in words)

    return max(counts, key=score)


def intents_for(question):
    # One classifier pass per clause. Repeated topics share a single tool read.
    clauses = re.split(
        r"(?:[?!.,;।]+|(?<![a-z])(?:and|aur|और|&)(?![a-z]))", question.lower()
    )
    intents = []
    for clause in clauses:
        name = classify(clause)
        if name != "unknown" and name not in intents:
            intents.append(name)
    return intents or ["unknown"]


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


def customer_options(o):
    # The customer rule also gates the real transition in main.change().
    return {"can_cancel": o["status"] == "PLACED"}


def delay_evidence(o):
    last_ping_age = None
    if o["rider_id"] and o["status"] in ("READY", "PICKED_UP"):
        last_ping_age = max(0, int(now() - actor(o["rider_id"])["seen"]))
    return {
        "seconds_since_update": max(0, int(now() - o["updated"])),
        "location_age_seconds": last_ping_age,
    }


TOOLS = {
    "get_customer_options": customer_options,
    "get_delay_evidence": delay_evidence,
    "get_dispatch_summary": dispatch_summary,
    "get_order_tracking": snapshot,
    "classify_delay": delay,
    "get_payment_state": payment_state,
    "get_latest_event": latest_event,
}


def answer(o, q):
    intents = intents_for(q)
    topics = set(intents)
    hi = bool(re.search(r"[\u0900-\u097f]", q)) or bool(
        re.search(
            r"\b(kab|kahan|kaha|kidhar|kyu|kyun|kitna|hai|mera|deri|aayega|kya|nahi|aur|karu|hoga)\b",
            q.lower(),
        )
    )
    calls = ["get_order_tracking", "classify_delay"]
    if {"delay", "dispatch"} & topics:
        calls.append("get_dispatch_summary")
    if "payment" in topics:
        calls.append("get_payment_state")
    if "timeline" in topics:
        calls.append("get_latest_event")
    if "cancel" in topics:
        calls.append("get_customer_options")
    if "delay" in topics:
        calls.append("get_delay_evidence")
    facts = {name: TOOLS[name](o) for name in calls}
    data = facts["get_order_tracking"]
    reason = facts["classify_delay"]
    lines = [("ऑर्डर की स्थिति " if hi else "Order status is ") + data["status"] + "."]
    if {"delay", "dispatch"} & topics:
        if "delay" in topics or reason in (
            "DISPATCH_PAUSED",
            "DISPATCH_RETRY",
            "AWAITING_RIDER",
            "STALE_LOCATION",
        ):
            lines.append((HINDI_REASONS if hi else REASONS)[reason])
        history = facts["get_dispatch_summary"]
        if "dispatch" in topics:
            lines.append(
                f"भेजे गए ऑफर {history['offers']}। समय सीमा खत्म हुए ऑफर {history['expired']}।"
                if hi
                else f"Offers sent {history['offers']}. Expired offers {history['expired']}."
            )
        if "delay" in topics:
            evidence = facts["get_delay_evidence"]
            if reason == "STALE_LOCATION":
                age = evidence["location_age_seconds"]
                lines.append(
                    f"आखिरी GPS अपडेट {age} सेकंड पहले आया था।"
                    if hi
                    else f"Last GPS update was {age} seconds ago."
                )
            elif reason in (
                "AWAITING_RIDER",
                "LONG_PREPARATION",
                "LONG_PICKUP",
                "LONG_DELIVERY",
            ):
                age = evidence["seconds_since_update"]
                lines.append(
                    f"आखिरी ऑर्डर अपडेट {age} सेकंड पहले हुआ था।"
                    if hi
                    else f"The order was last updated {age} seconds ago."
                )
            if (
                "dispatch" not in topics
                and reason == "AWAITING_RIDER"
                and history["expired"]
            ):
                expired = history["expired"]
                lines.append(
                    f"बिना स्वीकृति के समाप्त हुए ऑफर {expired}।"
                    if hi
                    else f"Expired offers without acceptance total {expired}."
                )
        if history["replacements"]:
            lines.append(
                "पिछले राइडर की लोकेशन मिलनी बंद होने पर रेस्टोरेंट ने खाना अपने पास होने की पुष्टि की और नई खोज शुरू हुई।"
                if hi
                else "The previous rider stopped sending GPS updates. The restaurant confirmed it still had the food and requested a new search."
            )
        elif "dispatch" in topics:
            lines.append(
                "राइडर बदलने का कोई रिकॉर्ड नहीं है।"
                if hi
                else "No rider replacement was recorded."
            )
        if (
            "dispatch" in topics
            and data["rider_id"]
            and data["status"] in ("READY", "PICKED_UP")
        ):
            lines.append("एक राइडर असाइन है।" if hi else "A rider is assigned.")

    if "payment" in topics:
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
    if "timeline" in topics:
        entry = facts["get_latest_event"]
        age = max(0, int(now() - entry["at"]))
        lines.append(
            f"आखिरी अपडेट {entry['event']} करीब {age} सेकंड पहले।"
            if hi
            else f"Last recorded event was {entry['event']} about {age} seconds ago."
        )
    if "cancel" in topics:
        if facts["get_customer_options"]["can_cancel"]:
            lines.append(
                "ग्राहक अभी ऑर्डर रद्द कर सकता है।"
                if hi
                else "The customer can still cancel before restaurant acceptance."
            )
        else:
            lines.append(
                "अभी ग्राहक इस ऑर्डर को रद्द नहीं कर सकता।"
                if hi
                else "Customer cancellation is unavailable in this state."
            )
        lines.append(
            "इस सवाल से ऑर्डर में कोई बदलाव नहीं हुआ।"
            if hi
            else "This question made no changes."
        )
    if "unknown" in topics:
        lines.append(
            "आप लोकेशन, देरी, समय, भुगतान, रद्द करने, रूट, राइडर बदलने या आखिरी अपडेट पूछ सकते हैं।"
            if hi
            else "Ask about location, delays, ETA, payment, cancellation, route, dispatch or the latest update."
        )
    if data.get("stops_before"):
        lines.append(
            "आपसे पहले एक और डिलीवरी है।"
            if hi
            else "One delivery is scheduled before yours."
        )
    elif "batch" in topics:
        lines.append(
            "इस ऑर्डर से पहले कोई दूसरा स्टॉप रिकॉर्ड में नहीं है।"
            if hi
            else "No preceding stop is recorded for this order."
        )
    if data["location"] and {"status", "eta", "batch", "delay"} & topics:
        loc = data["location"]
        secs = data["eta_seconds"]
        if "status" in topics:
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
        and {"status", "eta", "delay"} & topics
    ):
        lines.append(
            "अभी लाइव लोकेशन और ETA उपलब्ध नहीं हैं।"
            if hi
            else "Live location and ETA unavailable."
        )
    return dict(
        answer=" ".join(lines),
        intent=intents[0],
        intents=intents,
        evidence={
            name: result
            for name, result in facts.items()
            if name not in ("get_order_tracking", "classify_delay")
        },
        language="hi" if hi else "en",
        delay_reason=reason,
        tools=calls,
        **data,
    )

"""Local multinomial naive Bayes intent routing. Only tools supply order facts."""

from collections import Counter
import re, time, math


def words(text):
    return re.findall("[a-z]+", text.lower())


training = {
    "track": "where is my order where is the rider track delivery location eta when will it arrive status food",
    "delay": "why is my order late why delayed delay reason taking so long stuck slow waiting what happened overdue",
}
counts = {k: Counter(words(v)) for k, v in training.items()}
vocab = set().union(*counts.values())


def intent(q):
    terms = set(words(q))
    if terms & {"timeline", "history", "events", "updates"}:
        return "timeline"
    if terms & {"pay", "payment", "paid", "charged", "transaction"}:
        return "payment"
    if terms & {
        "late",
        "delay",
        "delayed",
        "overdue",
        "slow",
        "stuck",
        "waiting",
        "forever",
        "taking",
        "long",
        "hold",
        "slower",
    }:
        return "delay"
    tokens = [w for w in words(q) if w in vocab]
    return max(
        counts,
        key=lambda k: sum(
            math.log((counts[k][w] + 1) / (counts[k].total() + len(vocab)))
            for w in tokens
        ),
    )


def classify_delay(o, data):

    if o["status"] in ("DELIVERED", "CANCELLED"):
        return "CLOSED", "Tracking has ended."
    if not o["paid"]:
        return "PAYMENT_PENDING", "Payment has not been confirmed."
    if o["status"] == "PLACED":
        return "AWAITING_RESTAURANT", "The restaurant has not accepted yet."
    if o["status"] == "ACCEPTED":
        return "PREPARATION", "The restaurant has not marked the food ready."
    if not o["rider_id"]:
        return "DISPATCH", "No rider has accepted yet."
    if not data["location"]:
        return "STALE_GPS", "The rider has no recent location."
    if o["status"] == "READY":
        return "PICKUP", "The rider has not confirmed pickup."
    return "IN_TRANSIT", "Delivery is underway."


def answer(q, get_order, get_tracking, dispatch_facts, tool=None):
    route = tool or intent(q)
    o = get_order()
    data = get_tracking(o)
    reason, detail = classify_delay(o, data)
    tools = ["get_order", "get_tracking", "classify_delay"]
    facts = {"stage_seconds": max(0, int(time.time() - o["changed"]))}
    if route == "delay":
        tools.append("get_history")
    if reason == "DISPATCH":
        tools.append("dispatch_facts")
        facts.update(dispatch_facts(o["id"]))
        if facts["offer_pending"]:
            detail += " A rider has an open offer."
        else:
            detail += " Dispatch is waiting for an eligible rider."
    text = f"Order {o['id']} is {o['status']}. {detail}"
    if route == "delay":
        if reason != "CLOSED":
            text += f" The last order update was {facts['stage_seconds']} seconds ago. No promised delivery time is recorded, so lateness cannot be confirmed."
    if reason == "STALE_GPS":
        text += " ETA is paused until the next rider update."
    elif reason == "PREPARATION" and facts["stage_seconds"] > 1200:
        text += " The restaurant has been preparing this for over 20 minutes."
    elif reason == "DISPATCH" and facts["attempts"] > 1:
        text += f" {facts['attempts']} riders have been tried in this round."
    if data["location"]:
        facts["gps_age_seconds"] = max(0, int(time.time() - data["location"]["seen"]))
        if data.get("batched"):
            text += " The ETA includes other stops on the shared route."
        p = data["location"]
        text += f" Rider at {p['lat']:.5f}, {p['lng']:.5f}. Estimated delivery in {math.ceil(data['eta_seconds']/60)} min."
    return dict(
        answer=text,
        intent=route,
        delay_reason=reason,
        order=data,
        tool_calls=tools,
        evidence=facts,
    )


def explain_wait(result, events):
    """Derive elapsed intervals from actual audit events, including redispatch."""
    now = time.time()
    marks = {}
    for row in events:
        marks.setdefault(row["kind"], row["at"])
    spans = {}
    for name, start, end in (
        ("payment", "PLACED", "PAID"),
        ("restaurant", "PAID", "ACCEPTED"),
        ("preparation", "ACCEPTED", "READY"),
        ("first_assignment", "READY", "ASSIGNED"),
        ("pickup", "ASSIGNED", "PICKED_UP"),
        ("delivery", "PICKED_UP", "DELIVERED"),
    ):
        if start in marks and end in marks:
            spans[name] = max(0, int(marks[end] - marks[start]))
    if "READY" in marks:
        last_reset = max(e["at"] for e in events if e["kind"] in ("READY", "REQUEUED"))
        offered = [
            e for e in events if e["kind"] == "OFFERED" and e["at"] >= last_reset
        ]
        result["evidence"]["offers_since_queue"] = len(offered)
        if result["delay_reason"] == "DISPATCH":
            seconds = max(0, int(now - last_reset))
            result["evidence"]["queue_seconds"] = seconds
            result[
                "answer"
            ] += f" Waiting for assignment for {seconds}s, with {len(offered)} offers since entering this queue."
    result["evidence"]["completed_intervals_seconds"] = spans
    if spans and max(spans.values()) >= 60:
        longest = max(spans, key=spans.get)
        label = {
            "first_assignment": "initial rider search",
            "restaurant": "restaurant confirmation",
        }.get(longest, longest)
        result[
            "answer"
        ] += f" The longest completed step was {label} ({spans[longest]//60} min)."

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
    tokens = [w for w in words(q) if w in vocab]
    return max(
        counts,
        key=lambda k: sum(
            math.log((counts[k][w] + 1) / (counts[k].total() + len(vocab)))
            for w in tokens
        ),
    )


def classify_delay(o, data):
    age = time.time() - o["changed"]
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


def answer(q, get_order, get_tracking):
    route = intent(q)
    o = get_order()
    data = get_tracking(o)
    reason, detail = classify_delay(o, data)
    text = f"Order {o['id']} is {o['status']}. {detail}"
    if route == "delay":
        text += " There is no confirmed cause of lateness beyond this recorded stage."
    if data["location"]:
        p = data["location"]
        text += f" Rider at {p['lat']:.5f}, {p['lng']:.5f}. Estimated delivery in {math.ceil(data['eta_seconds']/60)} min."
    return dict(
        answer=text,
        intent=route,
        delay_reason=reason,
        order=data,
        tool_calls=["get_order", "get_tracking", "classify_delay"],
    )

"""The words of a delivery notice."""
from depot.money import won
from depot.settings import defaults

SMS_BYTES = 90
QUIET_FROM, QUIET_UNTIL = 21, 8
LANGUAGES = ("ko", "en")

TEMPLATES = {
    "booked": {
        "ko": "주문 {order} 건이 접수되었습니다.",
        "en": "Order {order} has been booked.",
    },
    "picked_up": {
        "ko": "주문 {order} 건을 {place}에서 가져갔습니다.",
        "en": "Order {order} was collected at {place}.",
    },
    "out_for_delivery": {
        "ko": "주문 {order} 건이 오늘 {place}(으)로 배송됩니다.",
        "en": "Order {order} is out for delivery to {place}.",
    },
    "delayed": {
        "ko": "주문 {order} 건이 늦어지고 있습니다. 새 예정일은 {day}입니다.",
        "en": "Order {order} is delayed. It is now expected on {day}.",
    },
    "payment": {
        "ko": "주문 {order} 건의 요금 {amount}이 청구되었습니다.",
        "en": "Order {order}: {amount} has been billed.",
    },
}


def arrived(order_id, place):
    return f"주문 {order_id} 건이 {place}에 도착했습니다."


class MissingValue(KeyError):
    """A template asks for something the caller did not give."""


def render(kind, language="ko", **values):
    """The text of one notice. An unknown language falls back to Korean, an unknown kind does not."""
    if kind not in TEMPLATES:
        raise KeyError(f"no such notice: {kind}")
    texts = TEMPLATES[kind]
    template = texts.get(language, texts["ko"])
    try:
        return template.format(**values)
    except KeyError as missing:
        raise MissingValue(f"{kind} needs {missing.args[0]}") from None


def payment(order_id, amount, language="ko"):
    shown = won.show(amount) if language == "ko" else f"KRW {amount:,}"
    return render("payment", language, order=order_id, amount=shown)


def byte_length(text):
    """Length as the phone company counts it: Korean characters take two bytes."""
    return sum(1 if ord(ch) < 128 else 2 for ch in text)


def fits_sms(text):
    return byte_length(text) <= SMS_BYTES


def split_sms(text, limit=SMS_BYTES):
    """Cuts a long notice at spaces into several messages."""
    parts, current = [], ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if byte_length(candidate) > limit and current:
            parts.append(current)
            current = word
        else:
            current = candidate
    if current:
        parts.append(current)
    return parts


def numbered(parts):
    if len(parts) <= 1:
        return list(parts)
    return [f"({index}/{len(parts)}) {part}" for index, part in enumerate(parts, start=1)]


def quiet(now):
    """Nothing is sent to a phone late at night."""
    return now.hour >= QUIET_FROM or now.hour < QUIET_UNTIL


def send_at(now):
    """Now, or the next morning when it is quiet time."""
    if not quiet(now):
        return now
    morning = now.replace(hour=QUIET_UNTIL, minute=0, second=0, microsecond=0)
    if now.hour >= QUIET_FROM:
        morning = morning.fromordinal(morning.toordinal() + 1).replace(hour=QUIET_UNTIL)
    return morning


def subject(kind, order_id):
    words = {
        "booked": "접수 안내",
        "picked_up": "집화 안내",
        "out_for_delivery": "배송 출발",
        "delayed": "배송 지연",
        "payment": "요금 청구",
    }
    return f"[{words.get(kind, '안내')}] 주문 {order_id}"


def compose(kind, order, channel=None, language="ko", **values):
    """A notice ready for the sender: subject for mail, short parts for a phone."""
    channel = channel or defaults.NOTICE["channel"]
    values.setdefault("order", order["id"])
    body = render(kind, language, **values)
    if channel == "sms":
        return {"channel": channel, "parts": numbered(split_sms(body))}
    return {"channel": channel, "subject": subject(kind, order["id"]), "body": body}


def preview(kind, language="ko"):
    """A sample with made-up values, for whoever edits the wording."""
    sample = {"order": "0000", "place": "창고 1", "day": "05-20", "amount": "10,000원"}
    return render(kind, language, **sample)


def batch(kind, orders, language="ko", **values):
    """The same notice for many orders, skipping those that lack a value the text needs."""
    ready, skipped = [], []
    for order in orders:
        try:
            ready.append(compose(kind, order, language=language, **dict(values)))
        except MissingValue:
            skipped.append(order["id"])
    return ready, skipped

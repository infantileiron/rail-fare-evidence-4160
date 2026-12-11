from dataclasses import dataclass
import re
from unicodedata import normalize


OPTIONS = {"waive", "use_same_day", "counter_review", "pay_difference"}
SOURCE = re.compile(r"[A-Z][A-Z0-9-]{2,23}")
LOCATOR = re.compile(r"[A-Za-z0-9.:-]{1,25}")


def integer(value, name, lower, upper=100000):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"invalid {name}")
    return value


def compact(text):
    if not isinstance(text, str) or len(text) > 150:
        raise ValueError("enter a short travel exception")
    return " ".join(re.findall(r"[^\W_]+", normalize("NFKC", text).casefold()))


def choice(value, options, label):
    if not isinstance(value, str) or value not in options:
        raise ValueError(f"unknown {label}")
    return value


@dataclass(frozen=True)
class Notice:
    key: str
    product: str
    cause: str
    link: str
    first: int
    until: int
    priority: int
    action: str
    source: str
    locator: str
    revision: int

    @classmethod
    def parse(cls, row, policy):
        source = row.get("source")
        locator = row.get("locator")
        if not isinstance(source, str) or not SOURCE.fullmatch(source):
            raise ValueError("invalid bulletin source")
        if not isinstance(locator, str) or not LOCATOR.fullmatch(locator):
            raise ValueError("invalid bulletin page")
        return cls(row["id"], choice(row.get("product"), policy["products"], "product"),
                   choice(row.get("cause"), policy["causes"].values(), "cause"),
                   choice(row.get("leg"), [*policy["links"], "*"], "route leg"),
                   integer(row.get("valid_from"), "valid from", 0), integer(row.get("expires"), "expiry", 1),
                   integer(row.get("priority"), "priority", 0, 9), choice(row.get("allow"), OPTIONS, "action"),
                   source, locator, integer(row.get("revision"), "revision", 1))

    def match(self, product, cause, link, date):
        return self.product == product and self.cause == cause and self.link in (link, "*") and self.first <= date < self.until

    def weight(self, link):
        return self.link == link, self.priority, self.first

    def cite(self, link):
        return {"id": self.key, "leg": link, "action": self.action, "source": self.source, "locator": self.locator,
                "validity": [self.first, self.until], "revision": self.revision,
                "citation": f"{self.key}:{self.revision}:{self.source}"}


def itinerary(legs, policy):
    if not isinstance(legs, list) or not 1 <= len(legs) <= 6:
        raise ValueError("itinerary needs one to six ordered legs")
    if any(not isinstance(leg, str) or leg not in policy["links"] for leg in legs):
        raise ValueError("unknown itinerary leg")
    for left, right in zip(legs, legs[1:]):
        if left.rsplit("-", 1)[-1] != right.split("-", 1)[0]:
            raise ValueError("itinerary legs do not connect")
    return legs

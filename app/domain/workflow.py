from .notices import Notice, integer


def note(text):
    if not isinstance(text, str) or not 8 <= len(text.strip()) <= 220:
        raise ValueError("attach a short audit note")
    return text.strip()


def apply(command, payload, records, policy, context):
    if command not in {"replace_notice", "retire_exception"} or context["role"] != "publisher":
        raise ValueError("fare notice publisher permission required")
    current = next((row for row in records if row["id"] == payload.get("id") and row.get("kind") == "rule"), None)
    if current is None or current.get("state") != "current":
        raise ValueError("current source cannot be found")
    previous = Notice.parse(current, policy)
    if integer(payload.get("revision"), "revision", 1) != previous.revision:
        raise ValueError("notice revision changed")
    item = {**current, "revision": previous.revision + 1}
    detail = note(payload.get("reason"))
    if command == "replace_notice":
        fields = ("source", "locator", "allow", "valid_from", "expires")
        item.update({field: payload.get(field) for field in fields})
        notice = Notice.parse(item, policy)
        if notice.source == previous.source or notice.first < previous.first or notice.first >= notice.until:
            raise ValueError("replacement must advance source and keep a valid date interval")
        if any(row["id"] != item["id"] and row.get("state") == "current" and row.get("source") == notice.source
               and row.get("locator") == notice.locator for row in records):
            raise ValueError("replacement source and page are already in use")
    else:
        item["state"] = "retired"
    entry = {"source": previous.source, "locator": previous.locator, "reason": detail,
             "effective_generation": context["generation"] + 1, "publisher": context["actor"]}
    item["history"] = [*current.get("history", []), entry]
    return {"changes": [item], "response": {"id": item["id"], "state": item["state"], "revision": item["revision"],
                                            "source": item["source"]}}

from .notices import Notice, choice, compact, integer, itinerary


def decide_leg(notices, product, cause, leg, as_of, citation):
    applicable = [notice for notice in notices if notice.match(product, cause, leg, as_of)]
    if not applicable:
        return "no_rule", []
    top = max(notice.weight(leg) for notice in applicable)
    winning = sorted((notice for notice in applicable if notice.weight(leg) == top), key=lambda notice: notice.key)
    if len({notice.action for notice in winning}) > 1:
        return "counter_review", []
    evidence = [notice.cite(leg) for notice in winning]
    if citation is not None:
        evidence = [item for item in evidence if item["citation"] == citation]
    return winning[0].action, evidence


def evaluate(query, records, policy, context):
    cause = policy["causes"].get(compact(query.get("text", "")))
    if cause is None or not {"product", "legs"} <= query.keys():
        return {"items": [], "status": "clarify", "required": ["exception", "product", "legs"]}
    product = choice(query["product"], policy["products"], "ticket product")
    legs = itinerary(query["legs"], policy)
    day = integer(query.get("day", policy["day"]), "travel day", 0)
    citation = query.get("citation")
    if citation is not None and (not isinstance(citation, str) or len(citation) > 100):
        raise ValueError("invalid citation")
    notices, malformed = [], []
    for row in records:
        if row.get("kind") != "rule" or row.get("state") != "current" or row.get("product") != product or row.get("cause") != cause:
            continue
        try:
            notice = Notice.parse(row, policy)
            if notice.first >= notice.until:
                raise ValueError("empty period")
            notices.append(notice)
        except ValueError:
            malformed.append(row.get("leg"))
    results, items = [], []
    for leg in legs:
        if "*" in malformed or leg in malformed:
            verdict, proof = "malformed_rule", []
        else:
            verdict, proof = decide_leg(notices, product, cause, leg, day, citation)
        results.append({"leg": leg, "verdict": verdict, "evidence_count": len(proof)})
        items.extend(proof)
    status = "cited" if items else "citation_stale" if citation else "no_clear_answer"
    return {"items": items, "status": status, "decisions": results, "travel_day": day}

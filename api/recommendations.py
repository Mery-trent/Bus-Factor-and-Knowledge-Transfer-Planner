"""Pure knowledge-transfer scoring; no graph writes or learning predictions."""
import math

STRATEGIES = {"contribution", "coverage", "combined"}


def validate_settings(strategy, k, threshold, similarity_weight, coverage_weight):
    if strategy not in STRATEGIES:
        raise ValueError("Choose a supported recommendation strategy.")
    if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= 100:
        raise ValueError("Top k must be an integer between 1 and 100.")
    if not math.isfinite(threshold) or not .01 <= threshold <= 1:
        raise ValueError("The knowledge threshold must be between 1% and 100%.")
    if any(not math.isfinite(w) or not 0 <= w <= 20 for w in (similarity_weight, coverage_weight)):
        raise ValueError("Recommendation weights must be between 0 and 20.")
    if strategy == "combined" and similarity_weight + coverage_weight == 0:
        raise ValueError("Set at least one recommendation weight above zero.")


def rank_recipients(components, target_id, strategy="contribution", k=5, threshold=.1,
                    similarity_weight=1, coverage_weight=1, similarities=None):
    """components maps component IDs to complete, already weighted developer entries.

    similarities maps component IDs to similarity with the target. None means
    unavailable; incomplete similarities never silently change the candidate set.
    """
    validate_settings(strategy, k, threshold, similarity_weight, coverage_weight)
    if target_id not in components:
        raise ValueError("Component not found in the selected repository.")
    people, known = {}, {}
    for component_id, entries in components.items():
        for entry in entries:
            identity = entry["developer_id"]
            people[identity] = entry
            if entry["contribution"] >= threshold:
                known.setdefault(identity, {})[component_id] = entry["weighted_score"]
    target = {e["developer_id"]: e for e in components[target_id]}
    candidates = []
    for identity, knowledge in known.items():
        share = target.get(identity, {}).get("contribution", 0.)
        if target_id in knowledge or share >= threshold:
            continue
        person = people[identity]
        growth = 1 / len(knowledge)
        candidates.append({"developer_id": identity, "github_id": person.get("github_id"),
                           "name": person.get("name"), "email": person.get("email"),
                           "current_contribution": share, "contribution_gain": threshold - share,
                           "known_components": len(knowledge), "known_components_after": len(knowledge) + 1,
                           "coverage_growth": growth, "similarity": None})
    required = {j for c in candidates for j in known[c["developer_id"]]}
    available = similarities is not None and required <= similarities.keys()
    if available:
        for c in candidates:
            activity = known[c["developer_id"]]
            c["similarity"] = math.fsum(a * similarities[j] for j, a in activity.items()) / math.fsum(activity.values())
    total = len(candidates)
    if strategy == "combined" and not available:
        return {"candidates": [], "eligible_count": total, "semantic_available": False}
    for c in candidates:
        c["score"] = (c["contribution_gain"] if strategy == "contribution" else
                      c["coverage_growth"] if strategy == "coverage" else
                      (similarity_weight * c["similarity"] + coverage_weight * c["coverage_growth"]) /
                      (similarity_weight + coverage_weight))
    candidates.sort(key=lambda c: (-c["score"], c["github_id"] is None,
                                  str(c["github_id"] or ""), c["email"] or "", c["developer_id"]))
    return {"candidates": candidates[:k], "eligible_count": total, "semantic_available": available}

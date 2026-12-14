"""Bounded, monotone field adjustments; weights are policy parameters, not yield losses."""
from math import exp, log

from app.domain import Interval, WeightedCalculation, WeightedContribution, WeightedGroup

# Logistic severity is 0.5 at threshold and 0.95 at full_risk_at.
LOGIT_95 = log(19)


def severity(rule, value):
    """Monotone stress intensity in 0..1; worse values never reduce it."""
    shape = rule.shape
    sign = -1 if rule.operator == "lt" else 1
    if shape == "step":
        return float(sign * (value - rule.threshold) > 0)
    if shape == "linear":
        return min(1, max(0, (value - rule.threshold) / (rule.full_risk_at - rule.threshold)))
    scale = abs(rule.full_risk_at - rule.threshold) / LOGIT_95
    z = sign * (value - rule.threshold) / scale
    return 1 / (1 + exp(-z)) if z >= 0 else exp(z) / (1 + exp(z))


def rule_group(rule):
    if rule.group:
        return rule.group
    if rule.metric.startswith("NDVI."):
        return "vegetation"
    if rule.metric.startswith("soil."):
        return "soil"
    if rule.metric.startswith("field."):
        return "productivity"
    if ".tmin_" in rule.metric or ".tmax_" in rule.metric:
        return "temperature"
    return "moisture"


def calculate_weighted(base, assessments, policy):
    rules = {rule.id: rule for rule in policy.rules}
    contributions = []
    for assessment in assessments:
        rule = rules.get(assessment.rule_id)
        if rule is None or assessment.rule_id.startswith("rotation."):
            continue
        if assessment.outcome == "unknown":
            # Missing evidence: the interval spans no stress to full stress and
            # the centre is its midpoint, so absent data never ranks worse than
            # observed severe stress. The lower endpoint still assumes the worst.
            intensity = Interval(lo=0, mid=.5, hi=1)
        elif assessment.outcome == "risk" or (assessment.outcome == "pass" and rule.shape == "logistic"):
            # Smooth curves keep a small residual penalty for favourable values,
            # so better conditions take less and worse conditions take more.
            magnitude = severity(rule, assessment.facts["value"])
            intensity = Interval(lo=magnitude, mid=magnitude, hi=magnitude)
        else:
            intensity = Interval(lo=0, mid=0, hi=0)
        weight = min(1, rule.weight * assessment.facts.get("weight_multiplier", 1)
                     * assessment.facts.get("crop_sensitivity", 1))
        penalty = Interval(**{key: getattr(intensity, key) * weight for key in ("lo", "mid", "hi")})
        contributions.append(WeightedContribution(rule_id=rule.id, group=rule_group(rule), weight=weight,
            outcome=assessment.outcome, severity=intensity, penalty=penalty, source=rule.source))
    groups = []
    for group in sorted({entry.group for entry in contributions}):
        entries = [entry for entry in contributions if entry.group == group]
        # Correlated measurements share a bounded group; adding duplicate rules
        # never compounds the same stress several times.
        penalty = Interval(**{key: max(getattr(e.penalty, key) for e in entries) for key in ("lo", "mid", "hi")})
        factor = Interval(lo=1-penalty.hi, mid=1-penalty.mid, hi=1-penalty.lo)
        groups.append(WeightedGroup(group=group, rule_ids=sorted(e.rule_id for e in entries),
                                    penalty=penalty, multiplier=factor))
    multiplier = Interval(lo=1, mid=1, hi=1).product(*(g.multiplier for g in groups))
    return WeightedCalculation(base_score=base, multiplier=multiplier, final_score=base.product(multiplier),
        contributions=contributions, groups=groups,
        complete=all(e.outcome != "unknown" for e in contributions if e.weight > 0))

from dataclasses import dataclass, field

OPERATORS = {
    "move-to": ("locomotion", frozenset()),
    "gesture": ("body", frozenset()),
    "pose": ("body", frozenset()),
    "speak": ("voice", frozenset()),
    "capture": ("vision", frozenset()),
    "wait": ("none", frozenset({"idempotent"})),
    "seq": ("none", frozenset()),
    "par": ("none", frozenset()),
}

COMMUTING = frozenset({frozenset({"body", "voice"})})


@dataclass
class Scene:
    others_present: bool = False
    owner_present: bool = True
    speak_allowlist: frozenset = frozenset({"owner"})
    home: tuple = (0.0, 0.0)
    move_bounds: tuple = (-10.0, 10.0, -10.0, 10.0)


@dataclass
class Verdict:
    accepted: bool
    effects: frozenset
    reasons: list = field(default_factory=list)


def bounds_from_samples(positions, margin=1.0):
    pts = [(float(x), float(z)) for x, z in positions]
    if not pts:
        raise ValueError("positions is empty")
    hx, hz = pts[0]
    dxs = [x - hx for x, _ in pts]
    dzs = [z - hz for _, z in pts]
    bounds = (min(dxs) - margin, max(dxs) + margin,
              min(dzs) - margin, max(dzs) + margin)
    return (hx, hz), bounds


def _walk(plan):
    if not isinstance(plan, tuple) or not plan:
        yield ("unknown", plan)
        return
    yield plan
    if plan[0] in ("seq", "par"):
        for child in plan[1:]:
            yield from _walk(child)


def effect_row(plan) -> frozenset:
    effects = set()
    for node in _walk(plan):
        op = node[0]
        effects.add(OPERATORS.get(op, ("unknown",))[0])
    return frozenset(effects - {"none"})


def check_plan(plan, scene: Scene) -> Verdict:
    reasons = []
    for node in _walk(plan):
        op = node[0]
        if op not in OPERATORS:
            reasons.append(f"未知演算子: {op}")
        elif op == "capture" and scene.others_present:
            reasons.append("他人がいる場面ではcapture禁止")
        elif op == "speak":
            target = node[1] if len(node) > 1 else None
            if target not in scene.speak_allowlist:
                reasons.append(f"speak相手が許可リスト外: {target}")
        elif op == "move-to" and not scene.owner_present:
            x, z = node[1], node[2]
            dx, dz = x - scene.home[0], z - scene.home[1]
            dxmin, dxmax, dzmin, dzmax = scene.move_bounds
            if not (dxmin <= dx <= dxmax and dzmin <= dz <= dzmax):
                reasons.append(
                    f"owner不在時のmove-to範囲外: ({x}, {z}) "
                    f"home{scene.home}からの相対({dx}, {dz})")
    return Verdict(accepted=not reasons, effects=effect_row(plan),
                   reasons=reasons)


def _effect_of(node):
    return OPERATORS.get(node[0], ("unknown",))[0]


def _independent(a, b):
    if a[0] in ("seq", "par") or b[0] in ("seq", "par"):
        return False
    ea, eb = _effect_of(a), _effect_of(b)
    return frozenset({ea, eb}) in COMMUTING


def _lift_par(children):
    out = []
    for c in children:
        if out and out[-1][0] == "par" and all(
                _independent(m, c) for m in out[-1][1:]):
            out[-1] = ("par", *out[-1][1:], c)
        elif out and _independent(out[-1], c):
            out[-1] = ("par", out[-1], c)
        else:
            out.append(c)
    return out


def rewrite(plan):
    if not isinstance(plan, tuple) or not plan \
            or plan[0] not in ("seq", "par"):
        return plan
    children = [rewrite(c) for c in plan[1:]]
    flat = []
    for c in children:
        if isinstance(c, tuple) and c and c[0] == plan[0]:
            flat.extend(c[1:])
        else:
            flat.append(c)
    children = flat
    if plan[0] == "seq":
        out = []
        for c in children:
            if c[0] == "wait":
                continue
            if c[0] == "pose" and out and out[-1][0] == "pose":
                out[-1] = c
            else:
                out.append(c)
        children = _lift_par(out)
    if len(children) == 1:
        return children[0]
    return (plan[0], *children)

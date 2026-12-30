"""Basis身体層 Plan IR 検査層（案B試作、2026-12-28）。

Agentの行動計画をS式相当のタプルで表し、実行前にeffect rowを計算して
場面ポリシーと照合する。実行系には繋がない。検査結果を返すだけ。

計画の形:
    ("seq", ("move-to", 1.0, 2.0), ("par", ("gesture", "wave"), ("speak", "owner", "...")))
    ("pose", {...}), ("capture",), ("wait", 1.0)

書き換え（rewrite）:
    - 連続poseの畳み込み（最後だけ残す）、冪等waitの除去
    - 独立な隣接演算子のpar持ち上げ：body（gesture/pose）とvoice（speak）は
      別チャネルで可換なので、seq内の隣接ペアをparに畳む。
      locomotion（move-to）とvision（capture）はタイミング意味論が
      未確定のため持ち上げない（保守側）。
    - 同種の入れ子（seq in seq / par in par）の平坦化、単一子のunwrap
    rewriteは冪等で、effect rowを変えない。

move-to範囲:
    ワールド寸法の実測記録はまだ無い（production-worldは石畳＋台と柱の小ワールド、
    4301試験では相手役が原点から数m圏内）。絶対座標の±10は仮置きで、
    ワールド端を超える可能性がある。そこで範囲はhome（スポーン等の
    基準点）からの相対オフセットとして解釈し、実測した位置列から
    bounds_from_samples() で範囲を決める形にした。段階Bでowner在室時に
    ピア位置を記録し、その外接矩形＋余白を範囲にするのが本線。
"""
from dataclasses import dataclass, field

# 演算子表: op -> (effect, laws)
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

# 可換なeffectの組（par持ち上げ可能）。body×voiceのみ。
COMMUTING = frozenset({frozenset({"body", "voice"})})


@dataclass
class Scene:
    """場面。others_present=owner以外の人がいる、owner_present=ownerがいる。

    move_boundsはhomeからの相対オフセット範囲
    (dxmin, dxmax, dzmin, dzmax)。既定±10mは仮置き（docstring参照）。
    """
    others_present: bool = False
    owner_present: bool = True
    speak_allowlist: frozenset = frozenset({"owner"})
    home: tuple = (0.0, 0.0)  # (x, z) 基準点
    move_bounds: tuple = (-10.0, 10.0, -10.0, 10.0)


@dataclass
class Verdict:
    accepted: bool
    effects: frozenset
    reasons: list = field(default_factory=list)


def bounds_from_samples(positions, margin=1.0):
    """実測位置列 [(x, z), ...] からhome相対のmove_boundsを作る。

    homeは位置列の重心ではなく先頭（スポーン想定）を基準にする。
    戻り値は (home, move_bounds)。位置が空ならValueError。
    """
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
    """aとbがparに持ち上げ可能か。葉同士で、effectが可換な組のときだけ。"""
    if a[0] in ("seq", "par") or b[0] in ("seq", "par"):
        return False
    ea, eb = _effect_of(a), _effect_of(b)
    return frozenset({ea, eb}) in COMMUTING


def _lift_par(children):
    """seqの子列で、独立な隣接演算子をparに畳む（左から貪欲に）。

    直前がparで、新しい葉がparの全子と独立ならparへ合流する。
    body×voiceしか可換でないため、parは最大でbody1＋voice1になる。
    """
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
    """pose畳み込み・wait除去・par持ち上げ・平坦化。冪等、effect不変。"""
    if not isinstance(plan, tuple) or not plan \
            or plan[0] not in ("seq", "par"):
        return plan
    children = [rewrite(c) for c in plan[1:]]
    # 同種の入れ子を平坦化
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

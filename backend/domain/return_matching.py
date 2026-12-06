"""认号引擎：把脱标盒位的倍率曲线与候选目镜的历次扫描曲线做一对一匹配。

设计原则
- 盒位与候选目镜都复用 ``response_curve`` 的二阶 Chebyshev 拟合，在五个公共半径
  ``COMPARE_POSITIONS`` 上评估局部倍率，保证与互认证书同一套口径。
- 每个候选目镜可带多条历次扫描；盒位到该编号的距离取其中最近一条（最近邻），
  既利用全部历史，又不被单条异常扫描带偏。
- 距离用五点倍率差的均方根（单位：倍）。全局用匈牙利算法做一对一指派，
  从结构上保证同箱一个编号最多认领一个盒位、一个盒位最多出一个编号。
- 曲线接近时宁转人工：距离超阈值、次优差距不足、或盒位自身拟合不稳，都置 ``review``。
- 纯函数、不接触数据库，便于在没有 Postgres 的环境下单测。
"""
from dataclasses import dataclass, field

import numpy as np
from scipy.optimize import linear_sum_assignment

from domain.response_curve import COMPARE_POSITIONS, model

# 五点 RMS 距离阈值（倍）：超过即认为没有候选足够接近，转待核。
MAX_MATCH_RMSE_X = 0.08
# 次优候选相对最优候选的安全余量（倍）：余量不足说明两号曲线接近，易还错学校。
AMBIGUITY_MARGIN_X = 0.03
# 盒位自身二阶拟合的残差门槛（倍），沿用互认口径。
MAX_BOX_FIT_RMSE_X = 0.08


@dataclass
class BoxEvidence:
    slot: str
    readings: list[dict]
    # 晚到验号坐实的目镜号；None 表示该盒位仍靠曲线认。
    verified_eyepiece: str | None = None
    # 本批读值所用标准片刻度间距，与候选扫描同一量纲（μm）。
    pitch_um: float = 50.0


@dataclass
class CandidateEvidence:
    eyepiece: str
    scans: list[dict]
    # 每条历史扫描：(扫描号, 五半径倍率, 拟合残差)
    curves: list[tuple[str, np.ndarray, float]] = field(init=False)

    def __post_init__(self):
        if not self.scans:
            raise ValueError(f"Candidate {self.eyepiece} has no historical scan")
        curves = []
        for scan in self.scans:
            values, meta = model(scan)
            curves.append((scan["code"], np.asarray(values, dtype=float), float(meta["rmse_x"])))
        self.curves = curves

    def nearest(self, box_values: np.ndarray) -> tuple[float, str]:
        """返回该候选历次扫描中距盒位最近的一条（距离, 扫描号）。"""
        best_distance, best_scan = None, None
        for scan_code, values, _fit_rmse in self.curves:
            distance = _rms_distance(box_values, values)
            if best_distance is None or distance < best_distance:
                best_distance, best_scan = distance, scan_code
        return best_distance, best_scan


@dataclass
class BoxCurve:
    slot: str
    values: np.ndarray
    fit_rmse_x: float


def fit_box(box: BoxEvidence) -> BoxCurve:
    scan = {"code": f"box:{box.slot}", "readings": box.readings, "pitch_um": box.pitch_um}
    values, meta = model(scan)
    return BoxCurve(box.slot, np.asarray(values, dtype=float), float(meta["rmse_x"]))


def _rms_distance(left: np.ndarray, right: np.ndarray) -> float:
    return float(np.sqrt(np.mean((left - right) ** 2)))


def _distance_matrix(box_curves, candidates):
    """返回代价矩阵，以及每个 (盒位,候选) 命中的最近历史扫描号。"""
    matrix = np.full((len(box_curves), len(candidates)), np.inf)
    chosen_scan: dict[tuple[int, int], str] = {}
    for row, box in enumerate(box_curves):
        for col, cand in enumerate(candidates):
            distance, scan_code = cand.nearest(box.values)
            matrix[row, col] = distance
            chosen_scan[(row, col)] = scan_code
    return matrix, chosen_scan


def assign(boxes: list[BoxEvidence], candidate_scans: dict[str, list[dict]]):
    """返回每个盒位的认号结论。

    ``candidate_scans`` 为 ``{目镜号: [历次扫描证据, ...]}``；同一目镜多条扫描时，
    盒位到该编号的距离取最近一条（见 :meth:`CandidateEvidence.nearest`）。
    已由盒位照片刻号坐实的盒位直接采信，不参与曲线指派，并把该编号从候选池移除。
    """
    fixed: dict[str, str] = {}
    open_boxes: list[BoxEvidence] = []
    for box in boxes:
        if box.verified_eyepiece:
            fixed[box.slot] = box.verified_eyepiece
        else:
            open_boxes.append(box)

    used = set(fixed.values())
    available = [code for code in candidate_scans if code not in used]
    candidates = [CandidateEvidence(code, candidate_scans[code]) for code in available]
    box_curves = [fit_box(box) for box in open_boxes]

    results = []
    for slot, serial in fixed.items():
        # 盒位照片刻号坐实：状态仍记 claimed，是否有照片由验号记录字段表达。
        results.append({
            "slot": slot, "status": "claimed", "claimed_eyepiece": serial,
            "matched_scan": None, "distance_x": None, "runner_up_x": None,
            "box_fit_rmse_x": None, "reason": "photo_serial_confirmed",
        })
    if not open_boxes:
        return results

    if not candidates:
        for box in box_curves:
            results.append(_review(box, "no_candidate_left"))
        return results

    distances, chosen_scan = _distance_matrix(box_curves, candidates)
    rows, cols = linear_sum_assignment(distances)
    assigned = {row: col for row, col in zip(rows, cols, strict=True)}
    # 全局指派后每个被占用候选对应一个盒位；判定歧义时只与“别的、未占用”候选比，
    # 避免把已一对一配给其他盒位的编号误当成竞争曲线。
    taken_cols = set(assigned.values())

    for row, box in enumerate(box_curves):
        col = assigned.get(row)
        if col is None:
            results.append(_review(box, "more_boxes_than_candidates"))
            continue
        best = float(distances[row, col])
        alternate = [
            float(distances[row, other]) for other in range(len(candidates)) if other not in taken_cols
        ]
        runner_up = min(alternate) if alternate else None
        payload = {
            "slot": box.slot,
            "matched_scan": chosen_scan[(row, col)],
            "distance_x": round(best, 6),
            "runner_up_x": None if runner_up is None else round(runner_up, 6),
            "box_fit_rmse_x": round(box.fit_rmse_x, 6),
        }
        reason = _adjudicate(box, best, runner_up)
        if reason is None:
            results.append({
                **payload, "status": "claimed",
                "claimed_eyepiece": candidates[col].eyepiece,
                "reason": "closest_unique_curve",
            })
        else:
            results.append({**payload, "status": "review", "claimed_eyepiece": None, "reason": reason})
    return results


def _adjudicate(box: BoxCurve, best: float, runner_up: float | None) -> str | None:
    if box.fit_rmse_x > MAX_BOX_FIT_RMSE_X:
        return "unstable_box_fit"
    if best > MAX_MATCH_RMSE_X:
        return "no_curve_within_tolerance"
    if runner_up is not None and (runner_up - best) < AMBIGUITY_MARGIN_X:
        return "curves_too_close_to_distinguish"
    return None


def _review(box: BoxCurve, reason: str) -> dict:
    return {
        "slot": box.slot, "status": "review", "claimed_eyepiece": None, "matched_scan": None,
        "distance_x": None, "runner_up_x": None,
        "box_fit_rmse_x": round(box.fit_rmse_x, 6), "reason": reason,
    }

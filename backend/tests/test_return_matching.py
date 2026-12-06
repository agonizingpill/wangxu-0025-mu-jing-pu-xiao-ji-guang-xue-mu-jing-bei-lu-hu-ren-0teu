"""认号引擎的无库单元测试：构造已知曲线，验证一对一指派、歧义待核与验号规则。

运行：python -I tests/test_return_matching.py
"""
import sys
import tempfile
from pathlib import Path

# 让脚本在仓库外也能 import backend 包。
BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from domain.return_matching import (  # noqa: E402
    AMBIGUITY_MARGIN_X,
    MAX_BOX_FIT_RMSE_X,
    MAX_MATCH_RMSE_X,
    BoxEvidence,
    assign,
)

POSITIONS = (0, 20, 40, 50, 60, 80, 100)
PITCH = 50.0


def make_scan(code, center, edge=0.08, noise=0.0, jitter_seed=None):
    rng = None
    if jitter_seed is not None:
        import random
        rng = random.Random(jitter_seed)
    readings = []
    for r in POSITIONS:
        mag = center + edge * (r / 100 - 0.5) ** 2
        if rng is not None:
            mag += rng.uniform(-noise, noise)
        readings.append({"radius_hundredths": r, "image_pitch_um": round(PITCH * mag, 3)})
    return {"code": code, "pitch_um": PITCH, "readings": readings}


def box_from_scan(slot, scan):
    return BoxEvidence(slot=slot, readings=scan["readings"])


def check(name, condition, detail=""):
    if not condition:
        raise AssertionError(f"{name} failed: {detail}")
    print(f"  ok - {name}")


def history(mapping):
    """单条扫描的便捷写法：{编号: scan} -> {编号: [scan]}。"""
    return {key: ([value] if isinstance(value, dict) else value) for key, value in mapping.items()}


def test_clean_one_to_one():
    print("test_clean_one_to_one")
    scans = {
        "QH-E10": make_scan("s1", 10.01),
        "HS-E10": make_scan("s2", 10.04),
        "HS-DRIFT": make_scan("s3", 10.39),
    }
    # 盒位曲线分别对应三个候选，中心倍率差异远大于阈值。
    boxes = [
        box_from_scan("A1", make_scan("b1", 10.01)),
        box_from_scan("A2", make_scan("b2", 10.04)),
        box_from_scan("A3", make_scan("b3", 10.39)),
    ]
    results = assign(boxes, history(scans))
    by_slot = {r["slot"]: r for r in results}
    check("all claimed", all(r["status"] == "claimed" for r in results), results)
    check("A1 -> QH-E10", by_slot["A1"]["claimed_eyepiece"] == "QH-E10", by_slot["A1"])
    check("A2 -> HS-E10", by_slot["A2"]["claimed_eyepiece"] == "HS-E10", by_slot["A2"])
    check("A3 -> HS-DRIFT", by_slot["A3"]["claimed_eyepiece"] == "HS-DRIFT", by_slot["A3"])
    serials = [r["claimed_eyepiece"] for r in results]
    check("one serial per box (unique)", len(set(serials)) == len(serials), serials)


def test_global_assignment_beats_greedy():
    print("test_global_assignment_beats_greedy")
    # 两个候选中心倍率：10.00 与 10.10。两个盒位都更接近 10.00，但 B2 整体偏移。
    scans = {
        "C10": make_scan("c10", 10.00),
        "C11": make_scan("c11", 10.10),
    }
    boxes = [
        box_from_scan("B1", make_scan("b1", 10.00)),
        box_from_scan("B2", make_scan("b2", 10.09)),
    ]
    results = assign(boxes, history(scans))
    by_slot = {r["slot"]: r for r in results}
    claimed = {r["slot"]: r["claimed_eyepiece"] for r in results if r["status"] == "claimed"}
    # 匈牙利全局最优：B1->C10，B2->C11（而非两盒抢 C10）。
    check("B1 -> C10", claimed.get("B1") == "C10", by_slot)
    check("B2 -> C11", claimed.get("B2") == "C11", by_slot)
    check("no duplicate serial", len(set(claimed.values())) == 2, claimed)


def test_ambiguous_curves_go_review():
    print("test_ambiguous_curves_go_review")
    # 两个候选曲线中心仅差 0.01 倍，小于歧义余量；盒位落在两者之间。
    scans = {
        "NEAR-A": make_scan("na", 10.00),
        "NEAR-B": make_scan("nb", 10.005),
    }
    boxes = [box_from_scan("D1", make_scan("d1", 10.002))]
    results = assign(boxes, history(scans))
    r = results[0]
    check("ambiguous -> review", r["status"] == "review", r)
    check("reason flags closeness", r["reason"] == "curves_too_close_to_distinguish", r)
    check("no serial claimed", r["claimed_eyepiece"] is None, r)


def test_no_curve_within_tolerance():
    print("test_no_curve_within_tolerance")
    scans = {"FAR": make_scan("far", 10.00)}
    # 盒位中心偏离候选 0.5 倍，远超 MAX_MATCH_RMSE_X。
    boxes = [box_from_scan("E1", make_scan("e1", 10.50))]
    results = assign(boxes, history(scans))
    r = results[0]
    check("distant -> review", r["status"] == "review", r)
    check("reason flags tolerance", r["reason"] == "no_curve_within_tolerance", r)
    check("distance recorded", r["distance_x"] is not None and r["distance_x"] > MAX_MATCH_RMSE_X, r)


def test_unstable_box_fit_go_review():
    print("test_unstable_box_fit_go_review")
    scans = {"GOOD": make_scan("good", 10.00)}
    # 大幅随机噪声让盒位二阶拟合残差超门槛。
    noisy = make_scan("noisy", 10.00, noise=0.45, jitter_seed=7)
    boxes = [BoxEvidence(slot="F1", readings=noisy["readings"])]
    results = assign(boxes, history(scans))
    r = results[0]
    check("unstable -> review", r["status"] == "review", r)
    check("reason flags fit", r["reason"] == "unstable_box_fit", r)
    check("fit rmse recorded", r["box_fit_rmse_x"] > MAX_BOX_FIT_RMSE_X, r)


def test_more_boxes_than_candidates():
    print("test_more_boxes_than_candidates")
    scans = {"ONLY": make_scan("only", 10.00)}
    boxes = [
        box_from_scan("G1", make_scan("g1", 10.00)),
        box_from_scan("G2", make_scan("g2", 10.00)),
    ]
    results = assign(boxes, history(scans))
    statuses = {r["slot"]: r["status"] for r in results}
    check("one claimed one review", sorted(statuses.values()) == ["claimed", "review"], results)
    review = next(r for r in results if r["status"] == "review")
    check("review reason", review["reason"] == "more_boxes_than_candidates", review)


def test_verification_fixes_box_and_frees_pool():
    print("test_verification_fixes_box_and_frees_pool")
    scans = {
        "QH-E10": make_scan("s1", 10.01),
        "HS-E10": make_scan("s2", 10.04),
    }
    # G1 被照片刻号坐实为 QH-E10；G2 曲线其实也更接近 QH-E10，但池子里只剩 HS-E10。
    boxes = [
        BoxEvidence(slot="G1", readings=make_scan("g1", 10.01)["readings"],
                    verified_eyepiece="QH-E10"),
        box_from_scan("G2", make_scan("g2", 10.01)),
    ]
    results = assign(boxes, history(scans))
    by_slot = {r["slot"]: r for r in results}
    check("G1 fixed claim", by_slot["G1"]["status"] == "claimed"
          and by_slot["G1"]["claimed_eyepiece"] == "QH-E10", by_slot["G1"])
    check("G1 photo reason", by_slot["G1"]["reason"] == "photo_serial_confirmed", by_slot["G1"])
    check("G2 cannot reuse QH-E10", by_slot["G2"]["claimed_eyepiece"] != "QH-E10", by_slot["G2"])


def test_duplicate_photo_serial_both_confirmed_at_engine_level():
    print("test_duplicate_photo_serial_both_confirmed_at_engine_level")
    # 引擎本身只忠实坐实；同号两盒的冲突在存储层 run_matching 里统一转 review。
    scans = {"X1": make_scan("x1", 10.00), "X2": make_scan("x2", 10.05)}
    boxes = [
        BoxEvidence(slot="H1", readings=make_scan("h1", 10.00)["readings"],
                    verified_eyepiece="X1"),
        BoxEvidence(slot="H2", readings=make_scan("h2", 10.05)["readings"],
                    verified_eyepiece="X1"),
    ]
    results = assign(boxes, history(scans))
    by_slot = {r["slot"]: r for r in results}
    check("both engine-fixed to X1", all(
        by_slot[s]["claimed_eyepiece"] == "X1" for s in ("H1", "H2")), by_slot)


def test_multi_scan_history_uses_nearest_curve():
    print("test_multi_scan_history_uses_nearest_curve")
    # QH-E10 有两条历史扫描：一次旧偏移 10.20，一次近期 10.01；盒位曲线落在 10.01。
    scans = {
        "QH-E10": [make_scan("qh-old", 10.20), make_scan("qh-new", 10.01)],
        "HS-E10": [make_scan("hs-scan", 10.40)],
    }
    boxes = [box_from_scan("M1", make_scan("m1", 10.01))]
    results = assign(boxes, scans)
    r = results[0]
    check("claimed QH-E10 via nearest history", r["status"] == "claimed"
          and r["claimed_eyepiece"] == "QH-E10", r)
    check("nearest scan identified", r["matched_scan"] == "qh-new", r)
    check("distance near zero", r["distance_x"] < 1e-9, r)


def test_thresholds_sane():
    print("test_thresholds_sane")
    check("match rmse positive", MAX_MATCH_RMSE_X > 0)
    check("ambiguity margin positive", AMBIGUITY_MARGIN_X > 0)
    check("fit rmse positive", MAX_BOX_FIT_RMSE_X > 0)


if __name__ == "__main__":
    # 防止在数据目录里误植 json.py 之类：用临时工作目录运行。
    with tempfile.TemporaryDirectory() as tmp:
        import os
        os.chdir(tmp)
        test_clean_one_to_one()
        test_global_assignment_beats_greedy()
        test_ambiguous_curves_go_review()
        test_no_curve_within_tolerance()
        test_unstable_box_fit_go_review()
        test_more_boxes_than_candidates()
        test_verification_fixes_box_and_frees_pool()
        test_duplicate_photo_serial_both_confirmed_at_engine_level()
        test_multi_scan_history_uses_nearest_curve()
        test_thresholds_sane()
    print("\nall return-matching tests passed")

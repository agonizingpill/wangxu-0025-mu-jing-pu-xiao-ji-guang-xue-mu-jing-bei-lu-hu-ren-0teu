"""存储层编排测试：用内存假连接跑通 return_claims 的开批、认领、晚到验号与冲突规则。

环境没有可用的 PostgreSQL 服务端，这里实现一个只覆盖本模块所用 SQL 子集的假连接，
验证的是“编排逻辑”（状态流转、候选池剔除、同号两盒转待核、照片坐实照旧），
纯曲线匹配口径由 test_return_matching.py 单独保证。

运行：python -I tests/test_return_claims_service.py
"""
import sys
import tempfile
from datetime import date
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from domain import return_claims  # noqa: E402
from tests.test_return_matching import PITCH, make_scan  # noqa: E402

POSITIONS = (0, 20, 40, 50, 60, 80, 100)


class Result:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class Cursor:
    def __init__(self, fake):
        self.fake = fake

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        return self.fake.route(sql, params or ())

    def executemany(self, sql, seq):
        for params in seq:
            self.fake.route(sql, params)


class FakeConn:
    """最小内存关系库，按 SQL 特征片段路由。"""

    def __init__(self):
        self.schools = {}
        self.standards = {}
        self.eyepieces = {}
        self.scans = {}          # code -> scan row
        self.scan_readings = {}  # code -> [(radius, um)]
        self.batches = {}
        self.boxes = {}          # (batch,slot) -> row
        self.box_readings = {}   # (batch,slot) -> [(radius, um)]
        self.verifications = {}  # (batch,slot) -> row
        self.candidates = {}     # batch -> set(eyepiece)

    def transaction(self):
        class _T:
            def __enter__(self_):
                pass

            def __exit__(self_, *exc):
                pass

        return _T()

    def cursor(self):
        return Cursor(self)

    def execute(self, sql, params=None):
        return self.route(sql, params or ())

    def route(self, sql, params):
        s = " ".join(sql.split())
        # ---- 基础数据 ----
        if "FROM grid_standards WHERE code" in s:
            return Result([dict(self.standards[params[0]])])
        if "FROM eyepieces WHERE code = ANY" in s:
            codes = params[0]
            return Result([dict(self.eyepieces[c]) for c in codes if c in self.eyepieces])
        if "FROM schools WHERE code" in s:
            return Result([{"one": 1}] if params[0] in self.schools else [])
        # ---- 扫描证据（grid_evidence.evidence 的两段查询）----
        if "FROM grid_scans s JOIN eyepieces" in s:
            scan = self.scans[params[0]]
            ep = self.eyepieces[scan["eyepiece"]]
            std = self.standards[scan["slide"]]
            return Result([{**scan, **ep, **std}])
        if "FROM grid_readings WHERE scan" in s:
            return Result([
                {"radius_hundredths": r, "image_pitch_um": um}
                for r, um in self.scan_readings[params[0]]
            ])
        # ---- 还箱批次写入 ----
        if s.startswith("INSERT INTO return_batches"):
            code = params[0]
            row = {
                "code": code, "slide": params[1], "aperture_hundredths": params[2],
                "nominal_x": params[3], "sleeve_family": params[4], "opened_on": params[5],
                "created_by": params[6], "created_at": "now",
            }
            self.batches[code] = row
            return Result([dict(row)])
        if s.startswith("INSERT INTO return_candidates"):
            self.candidates.setdefault(params[0], set()).add(params[1])
            return Result([])
        if s.startswith("INSERT INTO return_boxes"):
            key = (params[0], params[1])
            self.boxes[key] = {
                "batch": params[0], "slot": params[1], "fit_rmse_x": None,
                "claimed_eyepiece": None, "status": "pending", "claim_reason": None,
                "updated_at": "now",
            }
            return Result([])
        if s.startswith("INSERT INTO return_box_readings"):
            self.box_readings.setdefault((params[0], params[1]), []).append(
                (params[2], params[3])
            )
            return Result([])
        # ---- 还箱读取/加锁 ----
        if "FROM return_batches WHERE code=%s FOR UPDATE" in s:
            return Result([dict(self.batches[params[0]])])
        if "SELECT * FROM return_batches WHERE code=%s" in s:
            return Result([dict(self.batches[params[0]])])
        if "FROM return_box_readings" in s and "WHERE batch=%s ORDER BY slot" in s:
            rows = []
            for (b, slot), pts in self.box_readings.items():
                if b == params[0]:
                    for r, um in sorted(pts):
                        rows.append({"batch": b, "slot": slot,
                                     "radius_hundredths": r, "image_pitch_um": um})
            return Result(rows)
        if "FROM return_verifications WHERE batch" in s:
            return Result([
                dict(v) for (b, slot), v in self.verifications.items() if b == params[0]
            ])
        if "JOIN return_batches b ON b.code=c.batch" in s and "s.slide=b.slide" in s:
            batch = params[0]
            slide = self.batches[batch]["slide"]
            out = []
            for eyepiece in sorted(self.candidates.get(batch, set())):
                for code, sc in sorted(self.scans.items()):
                    if sc["eyepiece"] == eyepiece and sc["slide"] == slide:
                        out.append({"eyepiece": eyepiece, "scan_code": code})
            return Result(out)
        if s.startswith("UPDATE return_boxes SET"):
            # fit_rmse, claimed, matched_scan, distance, runner_up, status, reason, batch, slot
            (fit_rmse, claimed, matched_scan, distance, runner_up,
             status, reason, batch, slot) = params
            row = self.boxes[(batch, slot)]
            row.update({
                "fit_rmse_x": fit_rmse, "claimed_eyepiece": claimed,
                "matched_scan": matched_scan, "distance_x": distance,
                "runner_up_x": runner_up,
                "status": status, "claim_reason": reason, "updated_at": "now",
            })
            return Result([])
        # ---- 验号 ----
        if "FROM return_boxes WHERE batch=%s AND slot=%s FOR UPDATE" in s:
            return Result([{"slot": params[1]}] if (params[0], params[1]) in self.boxes else [])
        if "FROM return_candidates WHERE batch=%s AND eyepiece=%s" in s:
            ok = params[1] in self.candidates.get(params[0], set())
            return Result([{"one": 1}] if ok else [])
        if s.startswith("INSERT INTO return_verifications"):
            key = (params[0], params[1])
            self.verifications[key] = {
                "batch": params[0], "slot": params[1], "eyepiece": params[2],
                "school": params[3], "photo_ref": params[4], "recorded_by": params[5],
                "recorded_at": "now",
            }
            return Result([dict(self.verifications[key])])
        # ---- 明细/列表 ----
        if "FROM return_boxes b" in s and "LEFT JOIN return_verifications" in s:
            out = []
            for (b, slot), row in sorted(self.boxes.items()):
                if b != params[0]:
                    continue
                v = self.verifications.get((b, slot))
                out.append({
                    **row,
                    "verified_eyepiece": v["eyepiece"] if v else None,
                    "verified_school": v["school"] if v else None,
                    "photo_ref": v["photo_ref"] if v else None,
                    "verified_at": v["recorded_at"] if v else None,
                })
            return Result(out)
        if "FROM return_candidates WHERE batch=%s ORDER BY eyepiece" in s:
            return Result([{"eyepiece": c} for c in sorted(self.candidates.get(params[0], set()))])
        if "count(box.slot)" in s:
            out = []
            for code, batch in self.batches.items():
                boxes = [r for (b, _), r in self.boxes.items() if b == code]
                out.append({
                    **batch,
                    "box_count": len(boxes),
                    "claimed_count": sum(r["status"] == "claimed" for r in boxes),
                    "review_count": sum(r["status"] == "review" for r in boxes),
                    "verified_count": sum((code, r["slot"]) in self.verifications for r in boxes),
                })
            return Result(out)
        raise AssertionError(f"unhandled SQL: {s[:80]}")

    # 帮助测试构造数据 -------------------------------------------------
    def seed_base(self):
        self.schools.update({"QH-LAB": {"code": "QH-LAB", "lab_name": "青晖"},
                             "HS-LAB": {"code": "HS-LAB", "lab_name": "河实"}})
        self.standards["GRID-Q15"] = {
            "code": "GRID-Q15", "pitch_um": PITCH, "trace_ref": "STONE-SCALE-Q15",
            "valid_from": date(2026, 6, 1), "valid_until": date(2027, 1, 31),
        }
        for code, school, center in (("QH-E10", "QH-LAB", 10.01), ("HS-E10", "HS-LAB", 10.04)):
            self.eyepieces[code] = {
                "code": code, "school": school, "aperture_hundredths": 2320,
                "nominal_x": 10.0, "sleeve_family": "plain",
            }
            scan = make_scan(code + "-SCAN", center)
            self.scans[code + "-SCAN"] = {
                "code": code + "-SCAN", "eyepiece": code, "slide": "GRID-Q15",
                "measured_on": date(2026, 11, 27), "export_ref": code + "-grid.csv",
                "recorded_by": "operator",
            }
            self.scan_readings[code + "-SCAN"] = [
                (p["radius_hundredths"], p["image_pitch_um"]) for p in scan["readings"]
            ]


def box_input(slot, center):
    return {"slot": slot, "readings": make_scan(f"box-{slot}", center)["readings"]}


class BatchBody:
    def __init__(self, code, candidates, boxes):
        self.code = code
        self.slide = "GRID-Q15"
        self.aperture_hundredths = 2320
        self.nominal_x = 10.0
        self.sleeve_family = "plain"
        self.opened_on = date(2026, 12, 6)
        self.candidates = candidates
        self.boxes = [type("B", (), {"slot": b["slot"], "readings": [
            type("R", (), {"radius_hundredths": p["radius_hundredths"],
                           "image_pitch_um": p["image_pitch_um"]})() for p in b["readings"]
        ]})() for b in boxes]


class VerifyBody:
    def __init__(self, slot, eyepiece, school, photo_ref):
        self.slot, self.eyepiece, self.school, self.photo_ref = slot, eyepiece, school, photo_ref


def check(name, condition, detail=""):
    if not condition:
        raise AssertionError(f"{name} failed: {detail}")
    print(f"  ok - {name}")


def status_map(detail):
    return {b["slot"]: b for b in detail["boxes"]}


def test_create_and_claim_one_to_one():
    print("test_create_and_claim_one_to_one")
    conn = FakeConn()
    conn.seed_base()
    body = BatchBody("RB-1", ["QH-E10", "HS-E10"],
                     [box_input("A1", 10.01), box_input("A2", 10.04)])
    detail = return_claims.create_batch(conn, body, "operator")
    boxes = status_map(detail)
    check("two boxes", len(detail["boxes"]) == 2, detail["boxes"])
    check("A1 claimed QH-E10", boxes["A1"]["status"] == "claimed"
          and boxes["A1"]["claimed_eyepiece"] == "QH-E10", boxes["A1"])
    check("A2 claimed HS-E10", boxes["A2"]["status"] == "claimed"
          and boxes["A2"]["claimed_eyepiece"] == "HS-E10", boxes["A2"])
    serials = [b["claimed_eyepiece"] for b in detail["boxes"]]
    check("serial uniqueness", len(set(serials)) == 2, serials)
    check("reasons recorded", all(b["claim_reason"] for b in detail["boxes"]))
    listing = return_claims.list_batches(conn)
    check("list summary", listing[0]["box_count"] == 2 and listing[0]["claimed_count"] == 2, listing)


def test_late_verification_rematch_keeps_photo_box():
    print("test_late_verification_keeps_photo_box")
    conn = FakeConn()
    conn.seed_base()
    # 两个盒位曲线都更像 QH-E10；先用照片把 P1 坐实为 HS-E10，P2 应重新匹配到 QH-E10。
    body = BatchBody("RB-2", ["QH-E10", "HS-E10"],
                     [box_input("P1", 10.01), box_input("P2", 10.01)])
    return_claims.create_batch(conn, body, "operator")
    detail = return_claims.add_verification(
        conn, "RB-2", VerifyBody("P1", "HS-E10", "HS-LAB", "PHOTO-P1"), "operator",
    )
    boxes = status_map(detail)
    check("P1 stays photo-confirmed", boxes["P1"]["status"] == "claimed"
          and boxes["P1"]["claimed_eyepiece"] == "HS-E10"
          and boxes["P1"]["claim_reason"] == "photo_serial_confirmed", boxes["P1"])
    check("P1 carries photo fields", boxes["P1"]["verified_eyepiece"] == "HS-E10"
          and boxes["P1"]["photo_ref"] == "PHOTO-P1", boxes["P1"])
    check("P2 re-matched to remaining QH-E10", boxes["P2"]["status"] == "claimed"
          and boxes["P2"]["claimed_eyepiece"] == "QH-E10", boxes["P2"])
    check("no serial reused", len({b["claimed_eyepiece"] for b in detail["boxes"]}) == 2)


def test_duplicate_photo_serial_both_hold_others_stand():
    print("test_duplicate_photo_serial_both_hold_others_stand")
    conn = FakeConn()
    conn.seed_base()
    body = BatchBody("RB-3", ["QH-E10", "HS-E10"],
                     [box_input("P1", 10.01), box_input("P2", 10.04), box_input("P3", 10.04)])
    return_claims.create_batch(conn, body, "operator")
    # 两校各自把同号 QH-E10 认到 P1、P2 两个盒位。
    return_claims.add_verification(
        conn, "RB-3", VerifyBody("P1", "QH-E10", "QH-LAB", "PHOTO-QH-1"), "operator")
    detail = return_claims.add_verification(
        conn, "RB-3", VerifyBody("P2", "QH-E10", "HS-LAB", "PHOTO-HS-1"), "operator")
    boxes = status_map(detail)
    check("P1 held", boxes["P1"]["status"] == "review"
          and boxes["P1"]["claimed_eyepiece"] is None
          and boxes["P1"]["claim_reason"] == "duplicate_photo_serial_conflict", boxes["P1"])
    check("P2 held", boxes["P2"]["status"] == "review"
          and boxes["P2"]["claimed_eyepiece"] is None
          and boxes["P2"]["claim_reason"] == "duplicate_photo_serial_conflict", boxes["P2"])
    # 其余盒位重新匹配：QH-E10 被冲突照片占用，P3 只能在剩余池里认领 HS-E10。
    check("P3 still claimed HS-E10", boxes["P3"]["status"] == "claimed"
          and boxes["P3"]["claimed_eyepiece"] == "HS-E10", boxes["P3"])
    check("P3 photo fields absent", boxes["P3"]["verified_eyepiece"] is None, boxes["P3"])


def test_verification_unknown_slot_and_candidate_rejected():
    print("test_verification_unknown_slot_and_candidate_rejected")
    from core.errors import DomainError
    conn = FakeConn()
    conn.seed_base()
    body = BatchBody("RB-4", ["QH-E10"], [box_input("Z1", 10.01)])
    return_claims.create_batch(conn, body, "operator")
    try:
        return_claims.add_verification(
            conn, "RB-4", VerifyBody("NOPE", "QH-E10", "QH-LAB", "X"), "operator")
        raise AssertionError("unknown slot should fail")
    except DomainError as exc:
        check("unknown slot 404", exc.status == 404, exc.detail)
    try:
        return_claims.add_verification(
            conn, "RB-4", VerifyBody("Z1", "HS-E10", "HS-LAB", "X"), "operator")
        raise AssertionError("non-candidate serial should fail")
    except DomainError as exc:
        check("non-candidate serial 409", exc.status == 409, exc.detail)
    try:
        return_claims.add_verification(
            conn, "RB-4", VerifyBody("Z1", "QH-E10", "GHOST-LAB", "X"), "operator")
        raise AssertionError("unknown school should fail")
    except DomainError as exc:
        check("unknown school 404", exc.status == 404, exc.detail)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        import os
        os.chdir(tmp)
        test_create_and_claim_one_to_one()
        test_late_verification_rematch_keeps_photo_box()
        test_duplicate_photo_serial_both_hold_others_stand()
        test_verification_unknown_slot_and_candidate_rejected()
    print("\nall return-claims service tests passed")

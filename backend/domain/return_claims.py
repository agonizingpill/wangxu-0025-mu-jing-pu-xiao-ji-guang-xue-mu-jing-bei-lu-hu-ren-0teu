"""还箱批次的落库、曲线认号与晚到验号（盒位照片刻号）。"""
from core.errors import DomainError
from domain.grid_evidence import evidence
from domain.inventory import standard
from domain.return_matching import BoxEvidence, assign


def create_batch(conn, batch, actor):
    grid = standard(conn, batch.slide)
    _validate_candidates(conn, batch)
    rec = conn.execute(
        """
        INSERT INTO return_batches(code,slide,aperture_hundredths,nominal_x,sleeve_family,opened_on,created_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING *
        """,
        (batch.code, batch.slide, int(batch.aperture_hundredths), batch.nominal_x,
         batch.sleeve_family, batch.opened_on, actor),
    ).fetchone()
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO return_candidates(batch,eyepiece) VALUES (%s,%s)",
            [(batch.code, code) for code in batch.candidates],
        )
        for box in batch.boxes:
            cursor.execute(
                "INSERT INTO return_boxes(batch,slot) VALUES (%s,%s)", (batch.code, box.slot),
            )
            cursor.executemany(
                """
                INSERT INTO return_box_readings(batch,slot,radius_hundredths,image_pitch_um)
                VALUES (%s,%s,%s,%s)
                """,
                [(batch.code, box.slot, p.radius_hundredths, p.image_pitch_um) for p in box.readings],
            )
    run_matching(conn, batch.code)
    return get_batch(conn, batch.code)


def _validate_candidates(conn, batch):
    if len(batch.candidates) != len(set(batch.candidates)):
        raise DomainError(409, "Candidate eyepieces must be unique")
    rows = conn.execute(
        "SELECT code,school,aperture_hundredths,nominal_x,sleeve_family FROM eyepieces WHERE code = ANY(%s)",
        (batch.candidates,),
    ).fetchall()
    found = {row["code"]: row for row in rows}
    missing = [code for code in batch.candidates if code not in found]
    if missing:
        raise DomainError(404, f"Unknown candidate eyepiece: {missing[0]}")
    for code, row in found.items():
        if (
            int(row["aperture_hundredths"]) != int(batch.aperture_hundredths)
            or float(row["nominal_x"]) != float(batch.nominal_x)
            or row["sleeve_family"] != batch.sleeve_family
        ):
            raise DomainError(409, f"Candidate {code} is not the same aperture, sleeve and nominal magnification")
    slots = {box.slot for box in batch.boxes}
    if len(slots) != len(batch.boxes):
        raise DomainError(409, "Crate slots must be unique")


def _box_evidence_rows(conn, code):
    return conn.execute(
        "SELECT batch,slot,radius_hundredths,image_pitch_um FROM return_box_readings "
        "WHERE batch=%s ORDER BY slot,radius_hundredths",
        (code,),
    ).fetchall()


def _candidate_scans(conn, code):
    """取每个候选目镜在本批标准片上的全部历次扫描，按目镜分组供最近邻匹配。"""
    rows = conn.execute(
        """
        SELECT e.code AS eyepiece, s.code AS scan_code
        FROM return_candidates c
        JOIN eyepieces e ON e.code=c.eyepiece
        JOIN grid_scans s ON s.eyepiece=e.code
        JOIN return_batches b ON b.code=c.batch
        WHERE c.batch=%s AND s.slide=b.slide
        ORDER BY e.code, s.measured_on DESC, s.code DESC
        """,
        (code,),
    ).fetchall()
    grouped: dict[str, list] = {}
    for row in rows:
        grouped.setdefault(row["eyepiece"], []).append(evidence(conn, row["scan_code"]))
    return grouped


def run_matching(conn, code):
    batch = _lock_batch(conn, code)
    grid = standard(conn, batch["slide"])
    readings = _box_evidence_rows(conn, code)
    grouped: dict[str, list[dict]] = {}
    for row in readings:
        grouped.setdefault(row["slot"], []).append(
            {"radius_hundredths": row["radius_hundredths"], "image_pitch_um": float(row["image_pitch_um"])}
        )
    verifications = conn.execute(
        "SELECT slot,eyepiece FROM return_verifications WHERE batch=%s", (code,),
    ).fetchall()
    verified = {row["slot"]: row["eyepiece"] for row in verifications}

    boxes = [
        BoxEvidence(
            slot=slot, readings=points, verified_eyepiece=verified.get(slot),
            pitch_um=float(grid["pitch_um"]),
        )
        for slot, points in sorted(grouped.items())
    ]
    scans = _candidate_scans(conn, code)
    conclusions = assign(boxes, scans)
    by_slot = {item["slot"]: item for item in conclusions}

    conflicts = _photo_conflicts(verifications)
    with conn.cursor() as cursor:
        for slot in sorted(grouped):
            item = by_slot[slot]
            status = item["status"]
            claimed = item["claimed_eyepiece"]
            reason = item["reason"]
            if slot in conflicts:
                # 两校照片把同号认到两盒：两盒都转待核，等待人工裁定。
                status, claimed, reason = "review", None, "duplicate_photo_serial_conflict"
            cursor.execute(
                """
                UPDATE return_boxes SET fit_rmse_x=%s, claimed_eyepiece=%s, matched_scan=%s,
                       distance_x=%s, runner_up_x=%s, status=%s, claim_reason=%s, updated_at=now()
                WHERE batch=%s AND slot=%s
                """,
                (item["box_fit_rmse_x"], claimed, item["matched_scan"], item["distance_x"],
                 item["runner_up_x"], status, reason, code, slot),
            )
    return get_batch(conn, code)


def _photo_conflicts(verifications):
    serial_to_slots: dict[str, set] = {}
    for row in verifications:
        serial_to_slots.setdefault(row["eyepiece"], set()).add(row["slot"])
    conflicts = set()
    for slots in serial_to_slots.values():
        if len(slots) > 1:
            conflicts.update(slots)
    return conflicts


def add_verification(conn, code, body, actor):
    _lock_batch(conn, code)
    box = conn.execute(
        "SELECT slot FROM return_boxes WHERE batch=%s AND slot=%s FOR UPDATE",
        (code, body.slot),
    ).fetchone()
    if box is None:
        raise DomainError(404, "Crate slot not found in this return batch")
    candidate = conn.execute(
        "SELECT 1 FROM return_candidates WHERE batch=%s AND eyepiece=%s",
        (code, body.eyepiece),
    ).fetchone()
    if candidate is None:
        raise DomainError(409, "Photo serial must be one of the batch candidate eyepieces")
    school = conn.execute("SELECT 1 FROM schools WHERE code=%s", (body.school,)).fetchone()
    if school is None:
        raise DomainError(404, "School not found")
    conn.execute(
        """
        INSERT INTO return_verifications(batch,slot,eyepiece,school,photo_ref,recorded_by)
        VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT (batch,slot) DO UPDATE
        SET eyepiece=EXCLUDED.eyepiece, school=EXCLUDED.school, photo_ref=EXCLUDED.photo_ref,
            recorded_by=EXCLUDED.recorded_by, recorded_at=now()
        """,
        (code, body.slot, body.eyepiece, body.school, body.photo_ref, actor),
    )
    # 余下盒位按更新后的坐实集合重新匹配；已有照片坐实且不冲突的盒位照旧。
    return run_matching(conn, code)


def _lock_batch(conn, code):
    batch = conn.execute("SELECT * FROM return_batches WHERE code=%s FOR UPDATE", (code,)).fetchone()
    if batch is None:
        raise DomainError(404, "Return batch not found")
    return batch


def get_batch(conn, code):
    batch = conn.execute("SELECT * FROM return_batches WHERE code=%s", (code,)).fetchone()
    if batch is None:
        raise DomainError(404, "Return batch not found")
    boxes = conn.execute(
        """
        SELECT b.slot,b.status,b.claimed_eyepiece,b.matched_scan,b.distance_x,b.runner_up_x,
               b.claim_reason,b.fit_rmse_x,
               v.eyepiece AS verified_eyepiece, v.school AS verified_school,
               v.photo_ref, v.recorded_at AS verified_at
        FROM return_boxes b
        LEFT JOIN return_verifications v ON v.batch=b.batch AND v.slot=b.slot
        WHERE b.batch=%s ORDER BY b.slot
        """,
        (code,),
    ).fetchall()
    readings = conn.execute(
        "SELECT slot,radius_hundredths,image_pitch_um FROM return_box_readings "
        "WHERE batch=%s ORDER BY slot,radius_hundredths",
        (code,),
    ).fetchall()
    points: dict[str, list] = {}
    for row in readings:
        points.setdefault(row["slot"], []).append(
            {"radius_hundredths": row["radius_hundredths"], "image_pitch_um": float(row["image_pitch_um"])}
        )
    candidates = conn.execute(
        "SELECT eyepiece FROM return_candidates WHERE batch=%s ORDER BY eyepiece", (code,),
    ).fetchall()
    return {
        "batch": batch,
        "candidates": [row["eyepiece"] for row in candidates],
        "boxes": [{**box, "readings": points.get(box["slot"], [])} for box in boxes],
    }


def list_batches(conn):
    return conn.execute(
        """
        SELECT b.*, count(box.slot) AS box_count,
               count(*) FILTER (WHERE box.status='claimed') AS claimed_count,
               count(*) FILTER (WHERE box.status='review') AS review_count,
               count(*) FILTER (WHERE v.slot IS NOT NULL) AS verified_count
        FROM return_batches b
        LEFT JOIN return_boxes box ON box.batch=b.code
        LEFT JOIN return_verifications v ON v.batch=box.batch AND v.slot=box.slot
        GROUP BY b.code ORDER BY b.code
        """
    ).fetchall()

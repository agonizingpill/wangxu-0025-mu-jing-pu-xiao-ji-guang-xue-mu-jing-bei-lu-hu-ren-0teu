-- 还箱认领：同规格目镜脱标后，按盒位读值曲线对候选目镜历次扫描曲线认号。
CREATE TABLE return_batches (
    code text PRIMARY KEY,
    slide text NOT NULL REFERENCES grid_standards(code),
    aperture_hundredths integer NOT NULL CHECK (aperture_hundredths IN (2320,3000,3050)),
    nominal_x numeric(4,1) NOT NULL CHECK (nominal_x > 0),
    sleeve_family text NOT NULL CHECK (sleeve_family IN ('plain','threaded')),
    opened_on date NOT NULL,
    created_by text NOT NULL REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE return_boxes (
    batch text NOT NULL REFERENCES return_batches(code) ON DELETE CASCADE,
    slot text NOT NULL,
    PRIMARY KEY(batch, slot),
    fit_rmse_x numeric(9,6),
    claimed_eyepiece text REFERENCES eyepieces(code),
    matched_scan text REFERENCES grid_scans(code),
    distance_x numeric(9,6),
    runner_up_x numeric(9,6),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','claimed','review')),
    claim_reason text,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE return_box_readings (
    batch text NOT NULL,
    slot text NOT NULL,
    radius_hundredths integer NOT NULL CHECK (radius_hundredths BETWEEN 0 AND 100),
    image_pitch_um numeric(9,3) NOT NULL CHECK (image_pitch_um > 0),
    PRIMARY KEY(batch, slot, radius_hundredths),
    FOREIGN KEY(batch, slot) REFERENCES return_boxes(batch, slot) ON DELETE CASCADE
);
-- 同箱一个编号最多坐实一个盒位；刻号冲突（两校同号各认一盒）由应用层把两盒置 review。
CREATE TABLE return_verifications (
    batch text NOT NULL,
    slot text NOT NULL,
    PRIMARY KEY(batch, slot),
    eyepiece text NOT NULL REFERENCES eyepieces(code),
    school text NOT NULL REFERENCES schools(code),
    photo_ref text NOT NULL,
    recorded_by text NOT NULL REFERENCES users(username),
    recorded_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY(batch, slot) REFERENCES return_boxes(batch, slot) ON DELETE CASCADE
);
CREATE INDEX return_verifications_eyepiece ON return_verifications(batch, eyepiece);
CREATE TABLE return_candidates (
    batch text NOT NULL REFERENCES return_batches(code) ON DELETE CASCADE,
    eyepiece text NOT NULL REFERENCES eyepieces(code),
    PRIMARY KEY(batch, eyepiece)
);

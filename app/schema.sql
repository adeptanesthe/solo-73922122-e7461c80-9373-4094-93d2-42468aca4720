-- 机房维保值班演练：初始 schema（risk_level 为整数，巡检表后续会把该列改成文字）
CREATE TABLE IF NOT EXISTS inspection (
    station_id  int PRIMARY KEY,
    risk_level  int NOT NULL,
    note        text NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS duty_session (
    session_no  int PRIMARY KEY,
    operator    text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- 值班员暂存在各自 PostgreSQL 会话里的待核工位
CREATE TABLE IF NOT EXISTS pending_check (
    id          bigserial PRIMARY KEY,
    session_no  int NOT NULL REFERENCES duty_session(session_no),
    station_id  int NOT NULL,
    item        text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (session_no, station_id, item)
);

-- 正式交班单：整单只记一次（会话+工位+事项唯一）
CREATE TABLE IF NOT EXISTS handover_order (
    id           bigserial PRIMARY KEY,
    session_no   int NOT NULL,
    station_id   int NOT NULL,
    item         text NOT NULL,
    risk_level   text,
    confirmed_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (session_no, station_id, item)
);

-- 幂等播种：仅在空表时插入
INSERT INTO inspection (station_id, risk_level, note)
SELECT * FROM (VALUES
    (10, 3, 'A1 机柜 UPS 电池组'),
    (11, 2, 'A2 列头柜精密风机'),
    (20, 1, 'B1 冷机液位计'),
    (21, 2, 'B2 柴油发电机')
) AS v(station_id, risk_level, note)
WHERE NOT EXISTS (SELECT 1 FROM inspection);

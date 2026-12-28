-- RiverLine Voice AI - PostgreSQL / PostGIS Schema (SRID 4326)

CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

CREATE TABLE IF NOT EXISTS gauging_stations (
    station_code      VARCHAR(40) PRIMARY KEY,
    basin_code        VARCHAR(32) NOT NULL,
    authority         VARCHAR(160),
    name              VARCHAR(160) NOT NULL,
    river_name        VARCHAR(120) NOT NULL,
    state_name        VARCHAR(80) NOT NULL,
    elevation_m       NUMERIC(8, 2),
    geom              GEOMETRY(Point, 4326) NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rl_stations_geom ON gauging_stations USING GIST (geom);

CREATE TABLE IF NOT EXISTS wash_water_points (
    point_code        VARCHAR(48) PRIMARY KEY,
    osm_node_id       BIGINT UNIQUE,
    osm_url           VARCHAR(256),
    basin_code        VARCHAR(32) NOT NULL,
    community_name    VARCHAR(200) NOT NULL,
    state_name        VARCHAR(80) NOT NULL,
    source_type       VARCHAR(64) NOT NULL,
    status            VARCHAR(32) NOT NULL,
    operator          VARCHAR(160),
    geom              GEOMETRY(Point, 4326) NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rl_wash_geom ON wash_water_points USING GIST (geom);

CREATE TABLE IF NOT EXISTS water_incidents (
    id                UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    ticket_code       VARCHAR(24) UNIQUE NOT NULL,
    community_name    VARCHAR(180) NOT NULL,
    state_name        VARCHAR(80) NOT NULL,
    issue_type        VARCHAR(64) NOT NULL,
    severity          VARCHAR(24) NOT NULL DEFAULT 'medium',
    description       TEXT NOT NULL,
    caller_phone      VARCHAR(48),
    call_sid          VARCHAR(64),
    status            VARCHAR(24) NOT NULL DEFAULT 'open',
    geom              GEOMETRY(Point, 4326) NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_rl_incidents_geom ON water_incidents USING GIST (geom);

CREATE TABLE IF NOT EXISTS call_sessions (
    call_sid          VARCHAR(64) PRIMARY KEY,
    caller_phone      VARCHAR(48),
    channel           VARCHAR(32) NOT NULL DEFAULT 'twilio_voice',
    status            VARCHAR(24) NOT NULL DEFAULT 'active',
    turns_count       INTEGER NOT NULL DEFAULT 0,
    interrupts_count  INTEGER NOT NULL DEFAULT 0,
    tools_used        TEXT NOT NULL DEFAULT '[]',
    started_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ended_at          TIMESTAMPTZ
);

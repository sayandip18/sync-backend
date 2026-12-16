-- Date conversion as two cheap steps, so a caller that needs several answers about one value parses its
-- shape ONCE (registry._date_parts) and derives the rest with plain arithmetic:
--   _ymd_date(parts)             the date, or NULL if the shape or the calendar says no
--   _ymd_ambiguous(parts, fmt)   valid as spelled and still valid with day and month swapped
-- The staging queries of the profiler and the builder use these. registry.parse_date and
-- registry.is_ambiguous (migration 002) keep their meaning and now go through the same helpers, so
-- there is still one definition, and the parity tests still pin it to the Python reference.

CREATE FUNCTION registry._ymd_date(p int[]) RETURNS date
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$
    SELECT CASE WHEN registry._valid_ymd(p[1], p[2], p[3]) THEN make_date(p[1], p[2], p[3]) END
$$;

CREATE FUNCTION registry._ymd_ambiguous(p int[], fmt text) RETURNS boolean
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$
    SELECT COALESCE(
        fmt IN ('DD/MM/YYYY', 'MM/DD/YYYY', 'DD-MM-YYYY', 'MM-DD-YYYY')
        AND registry._valid_ymd(p[1], p[2], p[3])
        AND registry._valid_ymd(p[1], p[3], p[2]),
        false)
$$;

CREATE OR REPLACE FUNCTION registry.parse_date(raw text, fmt text) RETURNS date
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$ SELECT registry._ymd_date(registry._date_parts(registry.trim_ws(raw), fmt)) $$;

CREATE OR REPLACE FUNCTION registry.is_ambiguous(raw text, fmt text) RETURNS boolean
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$ SELECT registry._ymd_ambiguous(registry._date_parts(registry.trim_ws(raw), fmt), fmt) $$;

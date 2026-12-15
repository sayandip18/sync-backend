-- The one SQL definition of "convertible" (DESIGN 5.3). The profiler (checks) and the builder both
-- call these, so a suggestion can never pass a check and then be rejected for a different reason at
-- build time. app/domain/conversion.py and dates.py are the Python reference; the parity tests run a
-- corpus of tricky values through both and require the same answer.
--
-- Every function takes the RAW string (or NULL) and trims it itself. try_* return NULL when the value
-- does not convert; callers decide emptiness first with registry.is_empty.

-- Whitespace is an explicit set so Python's str.strip(WHITESPACE) and btrim agree.
CREATE FUNCTION registry.trim_ws(raw text) RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$ SELECT btrim(raw, E' \t\n\r\f\x0b') $$;

-- Missing, whitespace only, or (after trimming) one of the column's declared empty markers.
CREATE FUNCTION registry.is_empty(raw text, markers text[]) RETURNS boolean
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$
    SELECT raw IS NULL
        OR registry.trim_ws(raw) = ''
        OR registry.trim_ws(raw) = ANY (COALESCE(markers, '{}'::text[]))
$$;

-- integer is bigint: more than 19 significant digits, or outside the bigint range, does not convert.
CREATE FUNCTION registry.try_integer(raw text) RETURNS bigint
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$
    SELECT CASE
        WHEN registry.trim_ws(raw) !~ '^[+-]?[0-9]+$' THEN NULL
        WHEN length(ltrim(ltrim(registry.trim_ws(raw), '+-'), '0')) > 19 THEN NULL
        WHEN registry.trim_ws(raw)::numeric NOT BETWEEN -9223372036854775808 AND 9223372036854775807
            THEN NULL
        ELSE registry.trim_ws(raw)::bigint
    END
$$;

CREATE FUNCTION registry.try_decimal(raw text) RETURNS numeric
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$
    SELECT CASE
        WHEN length(registry.trim_ws(raw)) > 1000 THEN NULL
        WHEN registry.trim_ws(raw) ~ '^[+-]?([0-9]+(\.[0-9]+)?|\.[0-9]+)$'
            THEN registry.trim_ws(raw)::numeric
    END
$$;

CREATE FUNCTION registry.try_boolean(raw text) RETURNS boolean
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$
    SELECT CASE
        WHEN lower(registry.trim_ws(raw)) IN ('y', 'yes', 'true', 't', '1') THEN true
        WHEN lower(registry.trim_ws(raw)) IN ('n', 'no', 'false', 'f', '0') THEN false
    END
$$;

-- `000123`, `07.5`, `-007`; not `0` or `0.5`.
CREATE FUNCTION registry.has_leading_zero(raw text) RETURNS boolean
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$ SELECT registry.trim_ws(raw) ~ '^[+-]?0[0-9]' $$;

-- Dates. Widths are fixed (DD, MM two digits; YYYY four), so once the shape regex matches, the parts
-- are plain substr() calls. Written as SQL functions, not plpgsql: they run once per value over
-- hundreds of thousands of rows, and plpgsql call overhead was the dominant cost.

-- [year, month, day] as spelled under the format, or NULL if the shape does not match.
-- Shape only: whether it is a real date is _valid_ymd's job. `v` must already be trimmed.
CREATE FUNCTION registry._date_parts(v text, fmt text) RETURNS int[]
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$
    SELECT CASE fmt
        WHEN 'DD/MM/YYYY' THEN CASE WHEN v ~ '^[0-9]{2}/[0-9]{2}/[0-9]{4}$'
            THEN ARRAY[substr(v, 7, 4)::int, substr(v, 4, 2)::int, substr(v, 1, 2)::int] END
        WHEN 'MM/DD/YYYY' THEN CASE WHEN v ~ '^[0-9]{2}/[0-9]{2}/[0-9]{4}$'
            THEN ARRAY[substr(v, 7, 4)::int, substr(v, 1, 2)::int, substr(v, 4, 2)::int] END
        WHEN 'DD-MM-YYYY' THEN CASE WHEN v ~ '^[0-9]{2}-[0-9]{2}-[0-9]{4}$'
            THEN ARRAY[substr(v, 7, 4)::int, substr(v, 4, 2)::int, substr(v, 1, 2)::int] END
        WHEN 'MM-DD-YYYY' THEN CASE WHEN v ~ '^[0-9]{2}-[0-9]{2}-[0-9]{4}$'
            THEN ARRAY[substr(v, 7, 4)::int, substr(v, 1, 2)::int, substr(v, 4, 2)::int] END
        WHEN 'YYYY-MM-DD' THEN CASE WHEN v ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
            THEN ARRAY[substr(v, 1, 4)::int, substr(v, 6, 2)::int, substr(v, 9, 2)::int] END
        WHEN 'DD-Mon-YYYY' THEN CASE WHEN v ~ '^[0-9]{2}-[A-Za-z]{3}-[0-9]{4}$'
            AND lower(substr(v, 4, 3)) = ANY (ARRAY['jan','feb','mar','apr','may','jun',
                                                    'jul','aug','sep','oct','nov','dec'])
            THEN ARRAY[substr(v, 8, 4)::int,
                       array_position(ARRAY['jan','feb','mar','apr','may','jun',
                                            'jul','aug','sep','oct','nov','dec'], lower(substr(v, 4, 3))),
                       substr(v, 1, 2)::int] END
    END
$$;

-- A real calendar date, year 1 to 9999. A CASE chain: make_date raises on bad input, and AND/OR in
-- SQL do not guarantee evaluation order, while CASE does.
CREATE FUNCTION registry._valid_ymd(y int, m int, d int) RETURNS boolean
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$
    SELECT CASE
        WHEN y IS NULL OR m IS NULL OR d IS NULL THEN false
        WHEN y < 1 OR y > 9999 THEN false
        WHEN m < 1 OR m > 12 THEN false
        WHEN d < 1 THEN false
        ELSE d <= extract(day FROM (make_date(y, m, 1) + interval '1 month' - interval '1 day'))::int
    END
$$;

-- plpgsql only as a thin shell: a SQL function with a FROM clause cannot be inlined and costs far more
-- per call, while the two helpers it calls are plain expressions the planner inlines.
CREATE FUNCTION registry.parse_date(raw text, fmt text) RETURNS date
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE
AS $$
DECLARE p int[] := registry._date_parts(registry.trim_ws(raw), fmt);
BEGIN
    IF p IS NOT NULL AND registry._valid_ymd(p[1], p[2], p[3]) THEN
        RETURN make_date(p[1], p[2], p[3]);
    END IF;
    RETURN NULL;
END
$$;

-- Valid as spelled AND still valid with day and month swapped. Only the four DD/MM-style formats.
CREATE FUNCTION registry.is_ambiguous(raw text, fmt text) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE
AS $$
DECLARE p int[];
BEGIN
    IF fmt NOT IN ('DD/MM/YYYY', 'MM/DD/YYYY', 'DD-MM-YYYY', 'MM-DD-YYYY') THEN RETURN false; END IF;
    p := registry._date_parts(registry.trim_ws(raw), fmt);
    RETURN p IS NOT NULL AND registry._valid_ymd(p[1], p[2], p[3]) AND registry._valid_ymd(p[1], p[3], p[2]);
END
$$;

-- Ordering by source_file must agree with Python's code point order (the domain sorts the same way),
-- so the columns we order or paginate on use the C collation, whatever the database default is.
ALTER TABLE registry.rejected_values
    ALTER COLUMN source_file TYPE text COLLATE "C",
    ALTER COLUMN column_name TYPE text COLLATE "C";

-- Team update 2026-12-20: patients book a time window instead of an exact time.
--   * morning 08:30-12:00, afternoon 13:30-17:00 (Asia/Taipei), the same for every doctor;
--   * one regular doctor_slot per doctor per window;
--   * per doctor and window at most 10 hospital + remote appointments, or 5 home visits;
--   * appointment.time_window + appointment.queue_number (hospital/remote: booking order;
--     home visits: route order, set when the route is planned);
--   * a doctor is unavailable for whole windows (or whole days); cars and crew for any times.
-- design/schema_tables.sql already has all of this for new databases. Apply this once to a database
-- that exists (such as the team's shared Supabase), as the database owner:
--   psql "<POSTGRES_URI>" -v ON_ERROR_STOP=1 -f db/migrations/v2_time_windows.sql
-- It changes the schema and converts the data that is there: weekly hours become whole windows,
-- the 30-minute slots of each doctor, day and window merge into one window slot, appointments
-- take their window's times and a queue number, and doctor unavailability grows to the whole windows
-- it touches. The data is converted, not replaced: the new db/seed/seed_synthetic.sql also changes some
-- demo stories (lunch on-call hours, depot stops on routes, the stored emergency), so reload the seed to
-- get exactly those. Checked 2026-12-20 on a copy of the previous seed: every slot booking takes its
-- window, no window is over capacity, and a second run changes nothing.
-- Neo4j follows through the outbox when the outbox worker runs (or run a full graph sync).
-- Safe to run twice: the second time changes nothing.
BEGIN;

-- 1. new columns; a window holds several appointments, so the time-range EXCLUDE constraints go
ALTER TABLE appointment ADD COLUMN IF NOT EXISTS time_window TEXT CHECK (time_window IN ('morning','afternoon'));
ALTER TABLE appointment ADD COLUMN IF NOT EXISTS queue_number SMALLINT CHECK (queue_number > 0);
DO $$
DECLARE c RECORD;
BEGIN   -- constraint names differ between databases, so find them
  FOR c IN SELECT conname FROM pg_constraint WHERE conrelid = 'appointment'::regclass AND contype = 'x' LOOP
    EXECUTE format('ALTER TABLE appointment DROP CONSTRAINT %I', c.conname);
  END LOOP;
END $$;
CREATE INDEX IF NOT EXISTS appointment_slot_id_idx ON appointment (slot_id) WHERE slot_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS appointment_doctor_id_time_window_scheduled_start_idx
  ON appointment (doctor_id, time_window, scheduled_start) WHERE time_window IS NOT NULL;

-- ---------------------------------------------------------------- time windows and queue numbers (team update 2026-12-20)
-- Patients book a time window: morning 08:30-12:00 or afternoon 13:30-17:00 (Asia/Taipei), the same
-- for every doctor. A regular doctor_slot is one whole window. Per doctor and window at most 10
-- hospital + remote appointments, or 5 home visits (the setting of the slot decides).
CREATE OR REPLACE FUNCTION time_window_of(ts TIMESTAMPTZ) RETURNS TEXT LANGUAGE sql STABLE AS $$
  SELECT CASE WHEN (ts AT TIME ZONE 'Asia/Taipei')::time < '13:30' THEN 'morning' ELSE 'afternoon' END
$$;

CREATE OR REPLACE FUNCTION window_capacity(p_setting TEXT) RETURNS INT LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE WHEN p_setting = 'home_visit' THEN 5 ELSE 10 END
$$;

-- Queue numbers of one doctor's window. Hospital and remote: first booked, first served (booking
-- order = appointment_id). Home visits: the backend numbers them in route order after planning;
-- here they only close the gap a cancelled or moved visit leaves. Cancelled, rescheduled: no number.
CREATE OR REPLACE FUNCTION renumber_queue(p_doctor_id INT, p_day DATE, p_window TEXT, p_home BOOLEAN)
RETURNS VOID LANGUAGE plpgsql AS $$
BEGIN
  IF p_window IS NULL THEN RETURN; END IF;
  UPDATE appointment a SET queue_number = NULL
   WHERE a.doctor_id = p_doctor_id AND a.time_window = p_window
     AND (a.scheduled_start AT TIME ZONE 'Asia/Taipei')::date = p_day
     AND (a.modality = 'Offline') = p_home
     AND a.status NOT IN ('requested','confirmed','done') AND a.queue_number IS NOT NULL;
  UPDATE appointment a SET queue_number = r.q
    FROM (SELECT b.appointment_id,
                 row_number() OVER (ORDER BY CASE WHEN p_home THEN b.queue_number END, b.appointment_id) AS q
            FROM appointment b
           WHERE b.doctor_id = p_doctor_id AND b.time_window = p_window
             AND (b.scheduled_start AT TIME ZONE 'Asia/Taipei')::date = p_day
             AND (b.modality = 'Offline') = p_home
             AND b.status IN ('requested','confirmed','done')
             AND (NOT p_home OR b.queue_number IS NOT NULL)) r
   WHERE a.appointment_id = r.appointment_id AND a.queue_number IS DISTINCT FROM r.q;
END $$;

-- Before a booking or a move: the window of the slot, and its capacity. The slot row is locked, so two
-- bookings of the same window wait for each other.

-- 2. weekly hours: every regular row becomes a whole window (start before 13:30 = morning)
UPDATE doctor_availability
   SET start_time = CASE WHEN start_time < '13:30' THEN time '08:30' ELSE time '13:30' END,
       end_time   = CASE WHEN start_time < '13:30' THEN time '12:00' ELSE time '17:00' END,
       updated_at = now()
 WHERE slot_type = 'regular' AND (start_time, end_time) NOT IN (('08:30'::time, '12:00'::time), ('13:30'::time, '17:00'::time));
DELETE FROM doctor_availability a USING doctor_availability b   -- two rows that became the same window
 WHERE a.slot_type = 'regular' AND b.slot_type = 'regular' AND a.doctor_id = b.doctor_id
   AND a.day_of_week = b.day_of_week AND a.start_time = b.start_time AND a.availability_id > b.availability_id;
ALTER TABLE doctor_availability DROP CONSTRAINT IF EXISTS doctor_availability_window_check;
ALTER TABLE doctor_availability ADD CONSTRAINT doctor_availability_window_check CHECK (slot_type <> 'regular' OR
  (start_time, end_time) IN (('08:30'::time, '12:00'::time), ('13:30'::time, '17:00'::time)));

-- 3. slots: the regular slots of one doctor, day and window merge into one window slot (the first one is kept)
CREATE TEMP TABLE slot_block ON COMMIT DROP AS
SELECT slot_id, (starts_at AT TIME ZONE 'Asia/Taipei')::date AS day, time_window_of(starts_at) AS w,
       min(slot_id) OVER (PARTITION BY doctor_id, (starts_at AT TIME ZONE 'Asia/Taipei')::date, time_window_of(starts_at)) AS keep
  FROM doctor_slot WHERE slot_type = 'regular';
UPDATE appointment a SET slot_id = b.keep FROM slot_block b WHERE a.slot_id = b.slot_id AND b.slot_id <> b.keep;
DELETE FROM doctor_slot s USING slot_block b WHERE s.slot_id = b.slot_id AND b.slot_id <> b.keep;
UPDATE doctor_slot s
   SET starts_at = (b.day + CASE b.w WHEN 'morning' THEN time '08:30' ELSE time '13:30' END) AT TIME ZONE 'Asia/Taipei',
       ends_at   = (b.day + CASE b.w WHEN 'morning' THEN time '12:00' ELSE time '17:00' END) AT TIME ZONE 'Asia/Taipei',
       updated_at = now()
  FROM slot_block b
 WHERE s.slot_id = b.keep AND b.slot_id = b.keep
   AND (s.starts_at, s.ends_at) IS DISTINCT FROM
       ((b.day + CASE b.w WHEN 'morning' THEN time '08:30' ELSE time '13:30' END) AT TIME ZONE 'Asia/Taipei',
        (b.day + CASE b.w WHEN 'morning' THEN time '12:00' ELSE time '17:00' END) AT TIME ZONE 'Asia/Taipei');

-- 4. queue numbers, from the old exact times: hospital and remote by booking order; home visits in the
--    order of the car's active route (or, for past visits, by time); home visits not on a route: none
WITH numbered AS (
  SELECT a.appointment_id,
         row_number() OVER (
           PARTITION BY a.doctor_id, (a.scheduled_start AT TIME ZONE 'Asia/Taipei')::date, time_window_of(s.starts_at),
                        a.modality = 'Offline'
           ORDER BY CASE WHEN a.modality = 'Offline' THEN stop.stop_seq END NULLS LAST,
                    CASE WHEN a.modality = 'Offline' THEN a.scheduled_start END, a.appointment_id) AS q
    FROM appointment a
    JOIN doctor_slot s ON s.slot_id = a.slot_id AND s.slot_type = 'regular'
    LEFT JOIN LATERAL (SELECT min(rs.stop_seq) AS stop_seq FROM route_stop rs JOIN route r ON r.route_id = rs.route_id
                        WHERE r.is_active AND rs.appointment_id = a.appointment_id) stop ON true
   WHERE a.status IN ('requested','confirmed','done')
     AND (a.modality <> 'Offline' OR a.status = 'done' OR stop.stop_seq IS NOT NULL)
     AND NOT EXISTS (SELECT 1 FROM appointment z WHERE z.queue_number IS NOT NULL)   -- only the first time
)
UPDATE appointment a SET queue_number = n.q FROM numbered n
 WHERE a.appointment_id = n.appointment_id AND a.queue_number IS DISTINCT FROM n.q;

-- 5. appointments take their window's times
UPDATE appointment a
   SET scheduled_start = s.starts_at, scheduled_end = s.ends_at, time_window = time_window_of(s.starts_at), updated_at = now()
  FROM doctor_slot s
 WHERE s.slot_id = a.slot_id AND s.slot_type = 'regular'
   AND (a.scheduled_start, a.scheduled_end, a.time_window) IS DISTINCT FROM (s.starts_at, s.ends_at, time_window_of(s.starts_at));
UPDATE appointment SET time_window = time_window_of(scheduled_start), updated_at = now()   -- urgent visits (no slot) inside a window
 WHERE slot_id IS NULL AND time_window IS NULL
   AND ((scheduled_start AT TIME ZONE 'Asia/Taipei')::time >= '08:30' AND (scheduled_start AT TIME ZONE 'Asia/Taipei')::time < '12:00'
     OR (scheduled_start AT TIME ZONE 'Asia/Taipei')::time >= '13:30' AND (scheduled_start AT TIME ZONE 'Asia/Taipei')::time < '17:00');
UPDATE appointment SET queue_number = NULL, updated_at = now()
 WHERE status NOT IN ('requested','confirmed','done') AND queue_number IS NOT NULL;

-- 6. from now on the triggers keep capacity and queue numbers
CREATE OR REPLACE FUNCTION check_window_capacity() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE s RECORD; taken INT;
BEGIN
  IF NEW.slot_id IS NULL THEN RETURN NEW; END IF;
  SELECT slot_type, setting, starts_at INTO s FROM doctor_slot WHERE slot_id = NEW.slot_id FOR UPDATE;
  IF s.slot_type = 'regular' THEN NEW.time_window := time_window_of(s.starts_at); END IF;
  IF NEW.status NOT IN ('requested','confirmed')
     OR (TG_OP = 'UPDATE' AND OLD.slot_id = NEW.slot_id AND OLD.status IN ('requested','confirmed','done')) THEN
    RETURN NEW;
  END IF;
  SELECT count(*) INTO taken FROM appointment
   WHERE slot_id = NEW.slot_id AND status IN ('requested','confirmed','done') AND appointment_id <> NEW.appointment_id;
  IF taken >= window_capacity(s.setting) THEN
    RAISE EXCEPTION 'This time window is full (% of % places taken).', taken, window_capacity(s.setting);
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS appointment_window_capacity ON appointment;
CREATE TRIGGER appointment_window_capacity BEFORE INSERT OR UPDATE OF slot_id, status ON appointment
  FOR EACH ROW EXECUTE FUNCTION check_window_capacity();

-- After a booking, a cancellation or a move: renumber the window(s) involved. A new home visit gets
-- no number here (route planning gives it one).
CREATE OR REPLACE FUNCTION renumber_window_queue() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.modality <> 'Offline' THEN
      PERFORM renumber_queue(NEW.doctor_id, (NEW.scheduled_start AT TIME ZONE 'Asia/Taipei')::date, NEW.time_window, false);
    END IF;
    RETURN NULL;
  END IF;
  PERFORM renumber_queue(NEW.doctor_id, (NEW.scheduled_start AT TIME ZONE 'Asia/Taipei')::date, NEW.time_window,
                         NEW.modality = 'Offline');
  IF (OLD.doctor_id, OLD.time_window, (OLD.scheduled_start AT TIME ZONE 'Asia/Taipei')::date)
     IS DISTINCT FROM (NEW.doctor_id, NEW.time_window, (NEW.scheduled_start AT TIME ZONE 'Asia/Taipei')::date) THEN
    PERFORM renumber_queue(OLD.doctor_id, (OLD.scheduled_start AT TIME ZONE 'Asia/Taipei')::date, OLD.time_window,
                           OLD.modality = 'Offline');
  END IF;
  RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS appointment_queue ON appointment;
CREATE TRIGGER appointment_queue AFTER INSERT OR UPDATE OF slot_id, status ON appointment
  FOR EACH ROW EXECUTE FUNCTION renumber_window_queue();

-- 7. doctor unavailability: whole windows (from 08:30 or 13:30 to 12:00 or 17:00) or whole days. A row
--    becomes the windows it touches; a row that touches none (an on-call night) becomes whole days.
WITH touched AS (
  SELECT u.unavailability_id, min(w.ws) AS new_start, max(w.we) AS new_end
    FROM resource_unavailability u
   CROSS JOIN LATERAL generate_series((u.starts_at AT TIME ZONE 'Asia/Taipei')::date,
                                      (u.ends_at AT TIME ZONE 'Asia/Taipei')::date, interval '1 day') AS d(day)
   CROSS JOIN LATERAL (VALUES (time '08:30', time '12:00'), (time '13:30', time '17:00')) AS win(s, e)
   CROSS JOIN LATERAL (SELECT (d.day::date + win.s) AT TIME ZONE 'Asia/Taipei' AS ws,
                              (d.day::date + win.e) AT TIME ZONE 'Asia/Taipei' AS we) AS w
   WHERE u.doctor_id IS NOT NULL AND w.ws < u.ends_at AND w.we > u.starts_at
     AND NOT ((u.starts_at AT TIME ZONE 'Asia/Taipei')::time IN ('00:00', '08:30', '13:30')
              AND (u.ends_at AT TIME ZONE 'Asia/Taipei')::time IN ('00:00', '12:00', '17:00'))
   GROUP BY u.unavailability_id
)
UPDATE resource_unavailability u SET starts_at = t.new_start, ends_at = t.new_end, updated_at = now()
  FROM touched t WHERE u.unavailability_id = t.unavailability_id;
UPDATE resource_unavailability
   SET starts_at = date_trunc('day', starts_at AT TIME ZONE 'Asia/Taipei') AT TIME ZONE 'Asia/Taipei',
       ends_at = CASE WHEN (ends_at AT TIME ZONE 'Asia/Taipei')::time = '00:00' THEN ends_at
                      ELSE (date_trunc('day', ends_at AT TIME ZONE 'Asia/Taipei') + interval '1 day') AT TIME ZONE 'Asia/Taipei' END,
       updated_at = now()
 WHERE doctor_id IS NOT NULL
   AND NOT ((starts_at AT TIME ZONE 'Asia/Taipei')::time IN ('00:00', '08:30', '13:30')
            AND (ends_at AT TIME ZONE 'Asia/Taipei')::time IN ('00:00', '12:00', '17:00'));
ALTER TABLE resource_unavailability DROP CONSTRAINT IF EXISTS resource_unavailability_doctor_window_check;
ALTER TABLE resource_unavailability ADD CONSTRAINT resource_unavailability_doctor_window_check CHECK (doctor_id IS NULL OR
  ((starts_at AT TIME ZONE 'Asia/Taipei')::time IN ('00:00', '08:30', '13:30')
   AND (ends_at AT TIME ZONE 'Asia/Taipei')::time IN ('00:00', '12:00', '17:00')));

COMMIT;

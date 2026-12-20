# ADB Final Project: Mobile Healthcare System

Backend for the 2026 Advanced Database Systems final project: a mobile healthcare system
with patrol cars, remote diagnosis, spatial routing and graph-based scheduling.

* **PostgreSQL + PostGIS + pgRouting** is the system of record, online on **Supabase**. The schema
  is written for PostgreSQL 16 or newer; the tests use PostgreSQL 17 (Supabase's version) + PostGIS 3.5 + pgRouting 3.8.
* **Neo4j 5**, online on **Neo4j Aura**, is a read-only projection for relationship and
  scheduling queries. It is kept in sync by an outbox worker.
* **FastAPI** backend (Python 3.12, Pydantic v2, SQLAlchemy 2 + psycopg 3, official neo4j driver).

**Status.** The API contract is complete (151 operations, see `docs/openapi.json`).
Implemented:

* the **diagnosis records module** (RD-001 ... RD-009: diagnoses of hospital, home visit and
  remote appointments, status history, evidence files, consent, access log; 18 endpoints);
* the **system requirements** (SY-001 ... SY-005):
  * login, logout and accounts, with revocable sessions (SY-002);
  * the plan change log (SY-001);
  * TLS for every connection (SY-003);
  * `GET /health` and time zones (SY-004);
  * the synthetic data seed (SY-005).

The teammates' modules are merged in as well: spatial routing (SD), graph scheduling and booking (GFR,
PAT, ADM), real-time traffic, dispatch and notifications (RT), and diagnosis management (DM: retention,
destruction, signatures, privacy notices, backups and integrity checks). An endpoint that is not built yet returns
`501 Not Implemented` with the requirement IDs it serves.

Inputs: [`docs/2026 ADB Final Project Specifications.pdf`](docs/2026%20ADB%20Final%20Project%20Specifications.pdf),
[`docs/functional_requirements_v4.md`](docs/functional_requirements_v4.md) (current and final; v3 and v2 are
kept for their change history), [`design/database_design.md`](design/database_design.md).

## Quick start

Prerequisite: Docker Desktop (Compose v2). (You need to download it by yourself)

The databases are online: PostgreSQL on Supabase and Neo4j on Neo4j Aura. Docker runs only the
backend (and, for the tests, a throwaway PostgreSQL).

```bash
cp .env.example .env          # then fill in POSTGRES_URI, NEO4J_* and every "change-me" value
docker compose up -d --build
docker compose ps             # backend healthy; certs "Exited (0)"
docker compose cp backend:/certs/ca/ca.crt dev-ca.crt
curl --cacert dev-ca.crt https://localhost:8000/health   # Windows curl: add --ssl-no-revoke
```

`GET /health` shows which servers the API reached (PostgreSQL 17 on Supabase, `Neo4j Kernel ...
aura`). `.env` needs:

* `POSTGRES_URI`: the Supabase session-pooler connection string (Project Settings -> Database ->
  Connection string).
* `NEO4J_URI`, `NEO4J_USER`, `NEO4J_PASSWORD`: from the Aura credentials file. `NEO4J_DATABASE`
  can stay empty (the instance's default database).
* `JWT_SECRET` and `EVIDENCE_ENCRYPTION_KEY` (64 hex characters; generate with
  `python -c "import secrets; print(secrets.token_hex(32))"`). Keep a copy of the key outside the
  server: without it the stored evidence files cannot be decrypted.

### The online databases

* **The shared Supabase database has the full schema, RD and SY included** (checked read-only on
  2026-12-15): every table, column, function, trigger and index matches `design/schema_tables.sql`.
  Only some constraint names differ (they came from the migrations), and Supabase adds its own
  `rls_auto_enable()` function. Home visits are `Offline` there, as FR v4 says. The `healthcare_app`
  role does not exist there (see the next point).
* **The API connects as the user in `POSTGRES_URI`** (Supabase's `postgres`), not as the
  restricted `healthcare_app` role, so RD-009's "no direct SELECT on clinical tables" is checked
  only by the tests for now. Once the role exists online, give the backend a URI with that role.
* **TLS (SY-003):** Supabase uses `sslmode=require` (encrypted, certificate not checked). To check
  it, download the CA from Supabase (Project Settings -> Database -> SSL), save it as
  `backend/supabase-ca.crt` and append `?sslmode=verify-full&sslrootcert=/app/supabase-ca.crt` to
  `POSTGRES_URI`. Aura's `neo4j+s://` checks the certificate against the system's trusted roots.
* **Time zone (SY-004):** Supabase runs in Asia/Taipei; Aura runs in UTC and cannot be
  configured. Timestamps keep their offset, so only the zone shown by `/health` differs.
* **Loading the schema into an empty database** (a new Supabase project, or the shared one once
  the team agrees on a merged schema): as the owner, from the project folder, in this order.
  Without the reference data no diagnosis or consent can be saved.

  ```bash
  psql "$POSTGRES_URI" -v ON_ERROR_STOP=1 -f design/schema_tables.sql       # 45 tables, triggers, logged read functions
  psql "$POSTGRES_URI" -v ON_ERROR_STOP=1 -f db/init/20_reference_data.sql  # retention rules, processing purposes, privacy notice v1
  POSTGRES_APP_PASSWORD=<password> psql "$POSTGRES_URI" -v ON_ERROR_STOP=1 -f db/init/30_app_role.sql
  ```

  `design/graph_schema.cypher` (15 uniqueness constraints and 2 indexes, all `IF NOT EXISTS`)
  goes into Aura through the Aura console's Query tab or `cypher-shell -a "$NEO4J_URI" -u "$NEO4J_USER" -f
  design/graph_schema.cypher` (it asks for the password).
* **Migrations.** Schema changes for a database that already exists come in `db/migrations`,
  applied once, in this order: `v2_fr_v3_rules.sql`, `v2_hospital_modality.sql` (both applied on the
  shared Supabase on 2026-12-10), `v2_video_link_evidence_retention.sql` (`appointment.video_link`,
  the evidence retention trigger, DM-004 cascade; run it again if it was applied before 2026-12-15,
  because the trigger changed), then `v2_rd_sy.sql` (the RD and SY objects listed above:
  `auth_session`, `consent.proof`, the logged functions and triggers, their indexes; existing consents
  get a placeholder proof) followed by `db/init/20_reference_data.sql` (the DM-006 processing
  purposes). Each file can be run again safely. The application role, `db/init/30_app_role.sql`, is
  a separate step. Tested 2026-12-15 on a local copy of `main`'s schema with the demo data: the
  result matches a fresh `schema_tables.sql`, and the RD and SY tests pass on it. The shared
  Supabase already has everything these files add, so they are for other, older databases.
  Diagnosis management adds `v2_dm_records.sql` (the `sign_diagnosis` and `evidence_storage`
  functions, DM-004, DM-005, DM-010), then `20_reference_data.sql` again (privacy notice v1).
  It was applied to the shared Supabase on 2026-12-15; Supabase already had notice v1.
  The General department (`GEN`, which replaces Family Medicine, `FM`) comes with `v2_general_specialty.sql`:
  it moves the doctors and care requests from `FM` to `GEN` and removes `FM`; Neo4j follows through the outbox.
  It was applied to the shared Supabase on 2026-12-20.
* **The seed loads only an empty database** and never changes existing data (see "Synthetic data").

### Road map and demo data

The routing queries need the Hsinchu City road network, and the demo needs data. Run once, in PowerShell,
from the project folder (Docker running):

```powershell
# 1. build the road network from OpenStreetMap (downloads 1-3 minutes; writes db/roads/hsinchu_roads.sql)
docker run --rm -v "${PWD}:/w" -w /w python:3.12-slim python db/roads/osm_to_pgrouting.py

# 2. load roads, then demo data, into the online database (as its owner; psql 16 or newer)
psql "$env:POSTGRES_URI" -v ON_ERROR_STOP=1 -f db/roads/hsinchu_roads.sql
psql "$env:POSTGRES_URI" -v ON_ERROR_STOP=1 -f db/seed/seed_synthetic.sql
```

* This seed **empties the data tables** and refills them; dates move to the day you load it. Run it again for a clean
  demo. On the shared Supabase, agree with the team first: it replaces everyone's data. (The other seed,
  `docker compose --profile seed run --rm seed`, fills only an empty database; see "Synthetic data".)
* The demo data follows the final requirements (`docs/functional_requirements_v4.md`): three services at one hospital,
  **Ignis & Terra Health** (home visits `Offline`, `Hospital` appointments, `Remote` calls with a video link). Doctors
  work half-day sessions on set days (the week starts on the day the seed is loaded; demo day 12/21 is a Monday),
  and weekends are open clinic days. General (`GEN`) works 5 days a week in two teams per zone with opposite
  half-days, so a "General / not sure" visit is bookable every day; specialists work 3-5 sessions a week. A home-visit
  session names the car the doctor rides in (a shuttle takes the doctor to the car's depot); car 2 has no doctor in
  the afternoon (North standby car) and car 7 carries doctor 13 in the afternoon. The on-call team (doctors 16-18)
  covers every night 17:00-09:00, and car 2 is the night car (22:30-07:30, two crews on alternate nights), so
  emergencies are covered 24 hours. Besides a record expiring within 30 days and older expired ones, three
  diagnoses' retention ended 7, 30 and 90 days ago, for the custodian's list (DM-002, DM-003). The `Overview` tab of
  `docs/demo_data_v2.xlsx` lists every demo scenario with its ids.
* Demo logins: `admin`, `custodian`, `dr01`-`dr18`, `crew01`-`crew21`, `pt01`-`pt40`, password `demo1234`
  (stored as an Argon2id hash, as SY-002 requires).
* People names are in English or Hanyu Pinyin (e.g. `Chen Yijun`). Street names come from OpenStreetMap:
  the English name (`name:en`) when the road has one, otherwise the Chinese name.
* Besides their home, some patients have a work place, a day care centre or a relative's home
  (`patient_location`, not primary), and several alerts happen away from home (market, railway station, bike path).
* Route planning demo (SD-003): patrol car 1 has four home visits in the North area 3 days after the load day
  (morning window, doctor 1), booked in the order of the shortest road route. Planning gives them their
  queue numbers; each window is a round trip from the depot. Plan them with `POST /api/routes` for that date, area 1, car 1.
* Emergencies: yesterday at 10:40 a phoned-in emergency took car 1 and doctor 1 off their round (stored example,
  alert 1). For a live demo, enter a new alert as the admin; today car 1 also has afternoon visits to re-plan.
* Car breakdown: mark car 1 unavailable tomorrow afternoon and car 2 (standby, same area) can take its visits;
  car 6 is already at the garage today and tomorrow and its visits cannot move, so the patients get alternatives.
* To change the data, edit `db/seed/make_seed.py` and run
  `docker run --rm -v "${PWD}:/w" -w /w python:3.12-slim python db/seed/make_seed.py`.
* Add `db/roads/hsinchu.osm` and `db/roads/hsinchu_roads.sql` to `.gitignore` (large, re-creatable).
* Show "© OpenStreetMap contributors" on the map and the poster.

### Shared online database (Supabase)

1. Create a Supabase project (region Singapore or Tokyo). Use a password of letters and digits only.
2. **Database → Extensions:** enable `postgis`, `pgrouting`, `btree_gist`.
3. **Connect → Session pooler** (port 5432; not the transaction pooler). Save the URI in PowerShell, with your
   password and `?sslmode=require` at the end:
   `$env:SUPA = "postgresql://postgres.<ref>:<password>@<host>.pooler.supabase.com:5432/postgres?sslmode=require"`
4. Run the files in order with `psql` 16 or newer (the app's databases are online; Docker runs only the throwaway test ones):

   ```powershell
   foreach ($f in "design/schema_tables.sql","db/init/20_reference_data.sql","db/roads/hsinchu_roads.sql","db/seed/seed_synthetic.sql","db/supabase/supabase_lockdown.sql") { psql "$env:SUPA" -v ON_ERROR_STOP=1 -f $f }
   ```

5. Point the backend at Supabase in `.env`: `POSTGRES_URI` = the same URI.

`supabase_lockdown.sql` closes Supabase's automatic public API on the tables; the backend is not affected.
The free plan pauses a project after about a week without use: check it the day before the demo.
Re-run only the seed line to refresh the demo data.

**v2 gaps now closed** (in `design/schema_tables.sql`; existing v2 databases apply
`db/migrations/v2_video_link_evidence_retention.sql`):

* **Evidence retention date:** the `evidence_retention` trigger sets `evidence_file.retention_until` from the
  image/video rule, counted from `stored_at` (DM-001, DM-002, DM-012).
* **Destroying a diagnosis:** `ON DELETE CASCADE` on `evidence_file.diagnosis_id` removes its evidence rows too; the
  DM-003 guard still refuses while any of them is under retention (DM-004).

Optional services (Compose profiles):

| Command | Adds |
| --- | --- |
| `docker compose --profile seed run --rm seed` | Loads the synthetic demo data once (SY-005); see "Synthetic data" below. |
| `docker compose --profile workers up -d` | `outbox-worker` (PostgreSQL to Neo4j sync), `email-worker` + Mailpit (RT-008, inbox at http://localhost:8025), `gps-simulator` (RT-013) and `scheduler`: doctor slot generation (01:00), the daily backup (`BACKUP_HOUR`, DM-009) and the evidence integrity check (03:00, DM-010). The unsigned-record job (DM-005) is still a placeholder that logs a warning; `GET /api/unsigned-diagnoses` lists them. |
| `docker compose --profile test run --rm tests` | Runs pytest against `test-db`, a throwaway PostgreSQL 17 + PostGIS + pgRouting with this branch's schema, kept in memory. The tests never see the online databases' settings. Requests run as the restricted API role (RD-009); the DM tests set up their data as the owner, and the backup test also restores a backup into a new database there. |
| `powershell -File backend/tests/run_gfr_integration.ps1 [-Roads]` | Runs the GFR suite (booking, graph sync, dispatch, traffic, routes) on its own `test-db`, `test-neo4j` (in memory) and Mailpit, with the synthetic seed; removes them afterwards. `-Roads` also loads the road network (build it first with `python db/roads/osm_to_pgrouting.py`). |

### Neo4j Aura with the v2 Supabase database

Use the team's v2 Supabase database with its demo data and a Neo4j Aura instance for v2.
Get `.env.v2` from the team privately and keep it out of Git. Check that it includes the
Supabase session-pooler URI (`POSTGRES_URI=postgresql://postgres.<project-ref>:<password>@<pooler-host>:5432/postgres`,
encrypted with `sslmode=require` by default), `JWT_SECRET`, and the Aura settings
(`NEO4J_URI=neo4j+s://<instance>.databases.neo4j.io`, `NEO4J_USER`, `NEO4J_PASSWORD`,
`NEO4J_DATABASE`). The main `docker-compose.yml` uses the same online databases (HTTPS backend on
port 8000); this file is the team's lighter variant (HTTP on 127.0.0.1:8001, no evidence key).

From the project root, apply the graph constraints and indexes, then start the backend and worker.

```powershell
docker compose --env-file .env.v2 -f docker-compose.aura.yml --profile init run --rm neo4j-init
docker compose --env-file .env.v2 -f docker-compose.aura.yml up -d --build backend
docker compose --env-file .env.v2 -f docker-compose.aura.yml --profile workers up -d outbox-worker
# Run one doctor-slot scheduler per shared Supabase database (daily at 01:00 in APP_TIMEZONE).
docker compose --env-file .env.v2 -f docker-compose.aura.yml --profile slots up -d slot-scheduler
curl.exe http://127.0.0.1:8001/health
```

Open Swagger UI at http://127.0.0.1:8001/docs. Use the admin endpoint
`GET /api/graph/sync-status` to track the first sync. The worker and backend must point to
the same Aura instance. Use one Neo4j destination per shared PostgreSQL outbox because
workers consume the same queue.

### FR v4 booking and emergency rules

Agreed 2026-12-08 in FR v3 and kept in the final [`docs/functional_requirements_v4.md`](docs/functional_requirements_v4.md) (the
confirmed rules and proposed wording are in [`docs/functional_requirement_diff.md`](docs/functional_requirement_diff.md)).
For an existing v2 database, apply [the migration](db/migrations/v2_fr_v3_rules.sql) once; new volumes
get the columns from the schema. Both migrations are applied on the shared Supabase database (2026-12-10),
and so is everything the later ones add (checked 2026-12-15).
A third one, [`v2_video_link_evidence_retention.sql`](db/migrations/v2_video_link_evidence_retention.sql),
adds `appointment.video_link` (PAT-002, GFR-011), the `evidence_retention` trigger (DM-001, DM-002) and
`ON DELETE CASCADE` on `evidence_file.diagnosis_id` (DM-004). Restart the backend after applying it.

As FR v4 says:

- Home visits keep the v2 value `Offline` (FR v3 had renamed it `HomeVisit`; v4 dropped that), so
  existing data and code keep working; `Hospital` is added alongside it. The API accepts only
  `Hospital`, `Offline` and `Remote`; an emergency is an urgent `Offline` appointment (GFR-013).
  Whether a visit is a home visit is decided in one place, `is_home_visit()` in
  `backend/app/schemas/enums.py` (it needs a car, a `home_visit` slot and the doctor's area).
- There are no patrol-car pickups to the hospital: FR v4 has no such requirement, so the v3 `trip`
  table and its endpoints are not built.
- A booked remote diagnosis gets a video-call link (`video_link`, stored and shown only; the system
  does not run video calls). The seed has one hospital row in `clinic`.

- **Three services (PAT-002).** `Offline` (home visit, the doctor rides in the patrol car), `Remote`
  (video call) and `Hospital` (the patient comes to the hospital; no car, hospital slots, no area
  check). A `Hospital` request takes place at the hospital: leave `location_id` out, and another
  location answers 422 `not_the_hospital`. Existing v2 databases need
  [`v2_hospital_modality.sql`](db/migrations/v2_hospital_modality.sql) once.

- **Patients book home visits, but never the patrol car.** Patients see one option per doctor and slot,
  with no car, and book without `patrol_car_id` (sending one returns 403 `car_assigned_by_system`).
  The car is the one the doctor rides in during the slot, or, for a slot without a car, the nearest
  eligible car. The administrator still sees and may choose cars (`/patrol-car-candidates`).
- **Patients book a time window** (team update 2026-12-20): morning 08:30-12:00 or afternoon 13:30-17:00,
  the same for every doctor. A regular slot is one whole window, shared by up to 10 hospital + remote
  bookings or 5 home visits of the doctor (`GET /api/doctors/{id}/slots` shows `capacity` and `booked`); a
  full window answers 409 `window_full`, and the database refuses one too (`check_window_capacity`). An
  appointment has `time_window`, `queue_number` and `now_serving`: hospital and remote bookings are numbered
  in booking order, home visits in route order once the route is planned (SD-003), and a signed diagnosis
  marks the appointment `done`, so the queue moves on. Home visits can be booked until their window starts
  (409 `window_started`), hospital and remote bookings until it ends. Older databases:
  [`v2_time_windows.sql`](db/migrations/v2_time_windows.sql) once (applied to the shared Supabase on 2026-12-20).
- **Doctor hours have a setting** (ADM-002). `POST /api/doctors/{id}/availabilities` takes
  `setting: hospital` (default; hospital appointments and remote diagnosis) or `setting: home_visit`
  with the `patrol_car_id` the doctor rides in. A car carries one doctor at a time (409 `car_has_doctor`).
  Regular hours are exactly one window, 08:30-12:00 or 13:30-17:00 (422 otherwise); on-call
  (`slot_type: emergency`) hours keep any times and become 30-minute slots.
  Generated slots copy both. Slots without a setting (v2 seed data) fit either kind of visit.
- **Search** (GFR-007): a home visit needs a `home_visit` slot of a doctor practising in the patient's
  area; a remote diagnosis needs a `hospital` slot and no area check. Booking a slot of the wrong
  setting returns 422 `wrong_slot_setting`.
- **14-day horizon** (PAT-002): a care request's window must start now or later and end within
  14 days (422 `outside_booking_horizon`).
- **Emergencies are phoned in** (RT-005). Only doctors and the administrator call
  `POST /api/emergency-alerts`. The administrator enters a phone report with `caller_name` and
  `caller_relationship`; a doctor's alert has `source: doctor`. The patient view shows the number from
  `GET /api/emergency-contact` (`EMERGENCY_PHONE`).
- **Urgent doctor** (GFR-013). `GET /api/emergency-alerts/{id}/doctor-candidates?patrol_car_id=` proposes
  the doctor riding in that car first (`rides_in_car`), then doctors on duty now. `POST
  .../doctor-assignment` with `doctor_id` and `patrol_car_id` creates the urgent home-visit appointment
  (triage = urgency), moves the attending doctor's other bookings in the way to their best alternative
  (or cancels them), notifies everyone, sets the alert `dispatched` with `assigned_doctor_id`
  (Neo4j `ASSIGNED_TO`) and logs the change. The car's own home visits are not moved: they stay on its
  route after the emergency stop, move down one queue number and get an arrival-time notice (RT-007).

### Login, unavailability and notifications (SY-001, SY-002, RT-008 ... RT-012)

- **Login** (SY-002): `POST /api/auth/login` with a seed account (`admin`, `dr01`, `pt01`, ... password
  `demo1234`) returns the bearer token; `GET /api/auth/me`, `POST /api/auth/logout`. Every attempt is in
  `GET /api/auth-logs`. The administrator manages accounts at `/api/users`. The user in the login answer
  and in `/api/auth/me` has `full_name`, the name on the linked patient, doctor or crew record (null for
  admin and custodian), so the top bar can show it: a crew member cannot read crew records.
- **Create an account** (PAT-001, DM-008): a new patient reads the newest notice
  (`GET /api/privacy-notices`), then posts the form to `POST /api/auth/sign-up` (username, password,
  name, birth date, optional contact details and home location, and the notice version). The answer is
  the same as a login, so the patient is signed in. Only patient accounts can be made this way.
- **Unavailable doctor** (RT-008): the doctor posts `{"resource_type":"doctor","resource_id":<own id>,
  "starts_at":...,"ends_at":...,"reason":...}` to `/api/resource-unavailabilities`. Each affected patient
  gets a `doctor_unavailable` notification with the best alternative. Patients book time windows, so a
  doctor is unavailable for whole windows: from 08:30 or 13:30 to 12:00 or 17:00, or whole days (00:00 to
  00:00); other times answer 422 `not_a_time_window`, and the database refuses them too. Cars and crew
  members can be unavailable for any times.
- **Email to the patient** (RT-008, team decision): the same notification also queues an email in
  `email_outbox` (same transaction) when the patient has an email address; so does an emergency that moves
  or cancels a visit (GFR-013). The email worker sends them by SMTP and retries failures (5 tries, 30 s
  apart). Locally everything goes to the Mailpit test inbox, nothing reaches real addresses:
  `docker compose --profile workers up -d`, then open http://localhost:8025. For a real mail server set
  `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD` and `SMTP_STARTTLS=true` in `.env`.
  Older databases: apply `db/migrations/v2_fr_v3_rules.sql` (adds `email_outbox`).
- **Unavailable car** (RT-009, RT-010): the administrator posts the same with `resource_type: patrol_car`.
  `GET /api/reassignment-proposals` lists the car's visits with the cars that could take them;
  `POST /api/reassignments` moves one (the doctor moves with it). Visits no car can take were offered
  alternatives.
- **Patient answers** (RT-012): `PATCH /api/notifications/{id}` with `{"response":"accepted"}` (the proposed
  time), `{"selected_option_id":"d4-s123"}` (another option from `/appointments/{id}/alternatives`) or
  `{"response":"cancelled"}`.
- **ETA changes** (RT-011): planning a new route version (SD-003) notifies patients whose arrival moved by
  `ETA_CHANGE_NOTIFY_MINUTES` (default 15) or more.
- **Plan change log** (SY-001): `GET /api/plan-changes` and `/api/plan-changes/{id}`.

### Traffic, dispatch and the live map (RT-001 ... RT-007, RT-013)

- **Live road costs** (RT-001 ... RT-003). Every route (SD-003, SD-005) reads the roads through live costs:
  TDX speeds of the last 15 minutes replace the speed limits, blocked roads are left out, slow roads take
  `cost_factor` times longer. Without any live data the static costs are used.
- **TDX** (RT-001). Put your TDX key in `.env` (`TDX_CLIENT_ID`, `TDX_CLIENT_SECRET`, from
  https://tdx.transportdata.tw, never in git) wherever the backend runs (Railway variables for the live
  site). TDX is called **on demand only**, to stay inside the free quota: when the Live map asks for
  `GET /api/traffic-feed/status`, an admin plans a route or dispatches a car for an emergency (or presses
  refresh), and the last refresh is older than
  `TDX_FETCH_INTERVAL_MINUTES` (15), the backend refreshes in the background; at most
  `TDX_MAX_REFRESHES_PER_DAY` (40) a day, and after a failed call nothing for `TDX_FAILURE_BACKOFF_MINUTES`
  (60). Nobody watching = no TDX calls. (`TDX_SCHEDULED=true` brings back the timer; avoid it with a free
  key: a timer every 5 minutes on several computers got our first key suspended.) A refresh reads the vehicle detectors (VD)
  of the freeways, the provincial highways and Hsinchu County (TDX has no detector feed for Hsinchu City),
  puts each detector's speed on the road segments within 40 m of it (detectors outside the road map are
  ignored), and re-plans routes that became slower. `POST /api/traffic-feed/refreshes` fetches now; `GET /api/traffic-feed/status`
  shows how fresh the data is. TDX incident news has no position, so incidents are not imported.
- **Report a blocked road** (RT-002): `POST /api/traffic-events` with `event_type`, `is_blocked`, an
  optional `cost_factor` and `ends_at`, and a GeoJSON point (saved as the nearest road segment), line or
  polygon. `PATCH /api/traffic-events/{id}` with `ends_at` = now clears it.
- **Re-routing** (RT-003): today's active routes that use a blocked road, or that became >= 5 minutes
  (or 20 %) slower, get a new version (`reason: traffic`) from the car's GPS position, same visit order.
  After a report or change (RT-002) only the routes on that event's roads are checked, in the background
  after the API has answered: watch `GET /api/plan-changes` or `/api/traffic-impacts` for the result.
  After each TDX refresh every active route is checked. Patients whose arrival moved by >= 15 minutes
  are notified.
  The crew or the administrator can also run `POST /api/routes/{id}/recalculations`.
- **Map of disruptions** (RT-004): `GET /api/traffic-impacts`: active events with the routes, cars and
  visits they affect today.
- **Dispatch** (RT-006): `POST /api/emergency-alerts/{id}/dispatches` proposes up to 3 cars by road travel
  time; cars that carry a doctor now come first (`doctor_id`). The administrator confirms one with
  `PATCH /api/dispatches/{id}` `{"status":"confirmed"}`; the crew sees `GET /api/dispatches/{id}` (place,
  urgency, a phone number, route; no clinical record) and sets `acknowledged`, then `completed`.
- **Emergency stop in the route** (RT-007): confirming saves a new route version (`reason: emergency`)
  with the alert first and the remaining visits ordered by triage level, then distance, and lists the
  delayed visits. After the doctor assignment (GFR-013) the route is refreshed. Visits delayed by 15
  minutes or more: `GET /api/reassignment-proposals?route_id=<emergency route>` lists the cars with a
  free doctor of the same specialty; `POST /api/reassignments` rebooks the visit with that doctor at the
  same time. If no car can take it, the patient was offered alternatives (RT-012).
- **Live map** (RT-013): `GET /api/patrol-car-positions`. Real GPS: `PUT /api/patrol-cars/{id}/position`.
  For the demo start the simulator, which moves every car along its active route by the clock:
  `docker compose --profile workers up -d gps-simulator`.

### v2 scheduling and graph handoff

- **Book and reschedule.** Start at `GET /api/care-requests/{id}/options` and book the chosen IDs with
  `POST /api/appointments`. For an existing active appointment, call
  `GET /api/appointments/{id}/alternatives`, then PATCH the appointment with
  `{"slot_id": 123, "doctor_id": 4}` using the real IDs from the choice. Only the administrator may add
  `patrol_car_id`; otherwise the system assigns the car (see "FR v4 booking and emergency rules"). Omit the car for
  remote visits. An omitted doctor defaults to the existing one.
  The replacement receives a new appointment ID. PostgreSQL marks the original as rescheduled and
  writes the plan change in the same transaction. A conflict returns 409 and preserves the original.
  Follow `backend/app/api/routes/scheduling.py` into `services/booking_service.py`.
- **Read a graph.** Use `GET /api/graph/neighborhoods` for nodes and directed edges. Use
  `POST /api/graph/queries` with `{"entity_type":"appointment","entity_id":112,"depth":2}`
  to get those nodes and edges plus ordered traversal paths. Both calls apply the same role and record
  visibility checks. The POST sends a parameterized read query to the Neo4j HTTP Query API. The default
  uses the host in `NEO4J_URI` (HTTPS port 443 for Aura and HTTP port 7474 for local Compose).
  Set `NEO4J_QUERY_API_URL` to the trusted Neo4j HTTP origin only when your deployment uses a different one.
  See `backend/app/api/routes/graph.py` and `repositories/graph/exploration_repository.py`.
- **Reconcile.** With an admin token, send `{}` to `POST /api/graph/reconciliations` to preview missing,
  duplicate, orphaned or malformed graph data and stale diagnosis IDs on TREATED edges. After reviewing
  the result, submit `{"requeue":true}` to queue repairs and rerun the preview after the outbox drains.
  The API reads Neo4j. `backend/app/workers/outbox_sync.py` applies the repair events.

## URLs

| What | URL | Notes |
| --- | --- | --- |
| API docs (Swagger UI) | https://localhost:8000/docs | `POST /api/auth/login` ("Try it out"), then paste `access_token` into **Authorize** |
| ReDoc | https://localhost:8000/redoc | |
| OpenAPI spec | https://localhost:8000/openapi.json | Committed copy: `docs/openapi.json` |
| Health | https://localhost:8000/health | Server time vs. DB time (SY-004); 503 if a DB is down |
| Supabase dashboard | https://supabase.com/dashboard | Table editor and SQL editor of the project in `POSTGRES_URI` |
| Neo4j Aura console | https://console.neo4j.io | Query tab of the instance in `NEO4J_URI` |

The port is configurable in `.env` (`BACKEND_HOST_PORT`). Plain `http://` to the API is refused.
Your browser warns about the certificate until you trust the development CA (see "Connections use TLS").

## Everyday commands

```bash
# A token for an existing account without its password (development only); paste it into "Authorize".
docker compose exec backend python scripts/dev_token.py admin              # or doctor01, patient07, ...

docker compose --profile test run --rm tests  # tests on a throwaway database, as the app role; each rolls back
docker compose rm -sf test-db                  # stop the test database (it keeps nothing)
powershell -File backend/tests/run_gfr_integration.ps1 -Roads   # GFR suite on its own seeded test-db + test-neo4j
docker compose exec backend python scripts/export_openapi.py              # refresh docs/openapi.json
python backend/scripts/requirements_map.py --update-readme                # refresh the table below (stdlib only)
docker compose --profile seed run --rm seed --check                       # what the loaded demo data covers
docker compose logs -f backend
```

The backend reloads on code changes (source is bind-mounted; polling is enabled because
file events don't cross Windows bind mounts).

**Changing the schema:** edit `design/model.py`, then run `cd design && python model.py .`
to regenerate `schema_tables.sql` and `graph_schema.cypher`. Never hand-edit the generated SQL.
Write a migration in `db/migrations` for the online database, and run `docker compose rm -sf
test-db` so the next test run starts from the new schema.

## Project layout

```text
.
├── docker-compose.yml          certs, backend; profiles: workers, seed, test (test-db, test-neo4j, tests)
├── .env.example                every setting, no real secrets
├── db/
│   ├── init/20_reference_data.sql  reference data loaded after the schema (retention rules, purposes, privacy notice v1)
│   ├── init/30_app_role.sql        the API's database role and its grants (RD-009)
│   └── migrations/                 one-off changes for databases that already exist
├── design/                     data model (model.py generates schema_tables.sql + graph_schema.cypher)
├── docs/                       course spec, functional requirements, openapi.json (generated)
└── backend/
    ├── Dockerfile, requirements*.txt, pyproject.toml
    ├── app/
    │   ├── main.py             app factory, lifespan (DB engine + Neo4j driver), OpenAPI tweaks
    │   ├── api/                controllers: FastAPI routers only (validation + HTTP mapping)
    │   │   ├── health.py       GET /health (implemented)
    │   │   ├── deps.py         role guards (allow(...)), shared error responses
    │   │   ├── annotations.py  docstring -> summary, x-requirements, x-roles
    │   │   └── routes/         auth, patients, spatial, scheduling, graph, diagnosis, records, realtime, admin
    │   ├── schemas/            Pydantic request/response models per module; enums mirror DB CHECKs
    │   ├── services/           business logic; the only layer that touches both databases
    │   ├── repositories/
    │   │   ├── postgres/       one repository per aggregate (27) + health probe
    │   │   └── graph/          read-only query repositories + projection_repository (sync worker only)
    │   ├── core/               config (env), database, graph, security (JWT + roles), timeutils, errors, storage
    │   └── workers/            outbox_sync.py, scheduler.py, jobs/ (tdx_fetch, backup, slot_generation, ...)
    ├── scripts/                export_openapi, requirements_map, dev_token, dev_certs, seed_synthetic (+ sample_media/)
    └── tests/                  pytest: health, evidence store, remote diagnosis, system (against test-db);
                                GFR suite + run_gfr_integration.ps1 (seeded test-db + test-neo4j)
```

## Architecture

```text
client ─HTTPS─▶ api (controllers) ──▶ services ──▶ repositories/postgres ──▶ PostgreSQL (system of record)
                                          │                                        │ triggers write graph_sync_outbox
                                          └──▶ repositories/graph (READ only) ◀──── Neo4j ◀── workers/outbox_sync
```

* **Controllers** (`api/`) validate input and map results and errors to HTTP. No business logic.
* **Services** own transactions, enforce row-level access rules (SY-002), and are the only
  code that uses both databases.
* **Repositories** do data access only and never commit.
* **Neo4j is written only by the sync worker.** API graph repositories open READ-mode
  sessions (`core/graph.read_session`), so Neo4j rejects any write from the API side.
* **Consistency (GFR-004/005).** A change and its outbox row commit together. The worker
  re-reads the current row and MERGEs it on the PostgreSQL id, so replays are idempotent.
  Failed rows are retried, and answers built from stale entities carry `graph_may_be_stale`.
  Bookings always re-check conflicts in PostgreSQL (the slot row is locked and the
  `check_window_capacity` trigger limits each time window).

### Diagnosis records and the access log (RD-001 ... RD-009)

* **Three services (FR v4).** `appointment.modality`, `care_request.modality` and
  `diagnosis.modality` are `Hospital` (at the hospital, no car), `Offline` (home care visit: the
  doctor rides in the patrol car) or `Remote` (video call). A diagnosis takes the service of its appointment.
  Retention, signing, hashing and the access log apply to all three. The telemedicine rules
  apply to remote diagnoses only: they need the patient's consent (`consent_type` `diagnosis`)
  given before the call, and the identity check is an ID document shown on the video call. Remote
  appointments carry the hospital system's `video_link` (an `https://` link; the database
  refuses one on any other appointment), and remote diagnoses return it. `GET
  /api/patients/{id}/diagnoses` lists diagnoses in time order; `?modality=Remote` gives the course
  spec query "all remote diagnoses in time order".

* **The database enforces the access log.** The API's role `healthcare_app`
  (`db/init/30_app_role.sql`; the tests connect as it) has no SELECT on clinical content (diagnoses, medications, status history, evidence metadata).
  It reads them only through `SECURITY DEFINER` functions (`read_diagnoses`,
  `read_evidence_files`, `open_evidence_file`, `read_status_changes`) that write an
  `access_log` row for every record they return. Triggers log every insert, edit and delete,
  and record each status change in `diagnosis_update`. The role cannot INSERT, UPDATE or
  DELETE `access_log`, so the log is append-only. Workers keep the owner account.
* **Request context.** Each transaction carries who, from where and why
  (`app.user_id`, `app.ip_address`, `app.purpose_code`, set by `core/database.set_audit_context`).
  The read functions refuse to run without a user.
* **Row rules** (`services/clinical_access.py`): patients see only their own records; doctors
  see patients they have an appointment with or have diagnosed. A refused request is logged as
  `denied` and committed before the 403.
* **Consent first** (DM-007): a remote diagnosis needs an active telemedicine consent given
  before the call, and every upload (any service) an active recording consent, for the
  appointment or standing. Hospital and home visits rely on the hospital's normal consent.
* **Evidence files** (`core/storage.py`): type and content checks, SHA-256 of the plaintext,
  AES-256-GCM in 1 MiB chunks under `EVIDENCE_DIR`; every download is decrypted and re-hashed
  first, and a mismatch marks the file `mismatch` (409).

### System requirements (SY-001 ... SY-005)

* **Login and sessions (SY-002).** `POST /api/auth/login` checks the Argon2 hash and returns a
  JWT. Each token has an `auth_session` row, and every request checks that the session is still
  open and the account still active. So logout, a password reset or a deactivation
  (`PATCH /api/users/{id}`) ends the user's sessions at once. Every login, logout and failed
  attempt is written to `auth_log`. Wrong username, wrong password and deactivated account give
  the same 401. After `LOGIN_MAX_FAILURES` failures for one username within
  `LOGIN_LOCKOUT_MINUTES`, further attempts get 429. Roles are checked on every endpoint
  (`x-roles`), and administrators cannot read clinical content.
* **Patient sign-up (PAT-001).** `POST /api/auth/sign-up` is public and makes only patient accounts;
  the other roles are created by an administrator. In one transaction it stores the patient, the
  `notice_ack` for the newest privacy notice (an older version gets 409 `privacy_notice_outdated`, so
  the page shows the notice again), the optional home location, the login and its session; the sign-up
  is logged as the first login. It asks no national ID and leaves the identity unverified: the doctor
  checks it at the first visit (RD-004). A taken username gets 409 `username_taken`. There is no limit
  on sign-ups per address yet.
* **Plan change log (SY-001).** `services/plan_change_service.PlanChangeLog.record(...)` writes
  the trigger, the old and new plan (JSON) and the approver (none = automatic) in the caller's
  transaction. The real-time services call it when they change a plan. The API role cannot
  update or delete the log. Admins read it at `GET /api/plan-changes`.
* **Connections use TLS (SY-003).**
  * The API runs uvicorn with TLS only. Its certificate comes from the one-shot `certs`
    service, which runs `scripts/dev_certs.py`: a development CA and one certificate for
    `backend` (valid for the service name and localhost), stored in the `certs` volume with the
    private key readable only by the backend. The CA's key is discarded after signing, so no
    further certificates can be made with it. The certificate is renewed 30 days before it expires.
  * Supabase: `sslmode=require` unless `POSTGRES_URI` asks for more (`verify-full` with
    Supabase's CA; see "The online databases").
  * Neo4j Aura: `neo4j+s://`, the certificate checked against the system's trusted roots.
  * The throwaway test database is the one plain connection: it holds only test rows and is
    reachable only inside the Compose network.

  To stop the browser warnings, trust the CA once:
  1. Copy it out: `docker compose cp backend:/certs/ca/ca.crt dev-ca.crt`.
  2. Add it to your trusted roots:
     * Windows: `certutil -user -addstore Root dev-ca.crt`
     * macOS: `security add-trusted-cert -r trustRoot -k ~/Library/Keychains/login.keychain-db dev-ca.crt`

  If the `certs` volume is deleted (`docker compose down -v`, which also deletes the evidence
  files), there is a new CA, so trust it again.
* **Time (SY-004).** Every timestamp column is `TIMESTAMPTZ` (a test checks the live schema).
  Supabase runs in Asia/Taipei and the test database in `APP_TIMEZONE`; Neo4j Aura runs in UTC
  and cannot be changed. Naive timestamps in requests are rejected (422). `GET /health` reports
  each database's clock skew against the API server. The backend container uses the host's
  clock, so keep the host's time synchronization (NTP) on.
* **Synthetic data (SY-005).** `docker compose --profile seed run --rm seed` loads a
  reproducible demo dataset (`--seed`, default 42). It covers:
  * one hospital, where all 10 doctors work;
  * 40 patients in four patrol areas of Hsinchu, including minors and one who moved;
  * 10 doctors with one slot per time window for 14 days;
  * 5 cars with crew shifts and equipment, one item broken and one expired;
  * overlapping and uncovered patrol schedules;
  * unavailable doctor, car and nurse windows, and conflicting care requests;
  * all three services on the demo day (the next weekday): home visits in every area, hospital
    appointments, and remote appointments with video-call links;
  * about 100 diagnoses of all three services, some 7 years old (expiring within 30 days, or
    already past retention), unsigned and human-trial records;
  * a telemedicine consent before every remote diagnosis, recording consents, one of them withdrawn;
  * encrypted image and video evidence, including patient uploads.

  It needs the database owner in `POSTGRES_URI` and runs in one transaction. It loads only an
  empty database with this branch's schema, and refuses one that already has data. Afterwards it prints the shared password of all accounts (`admin`, `custodian`,
  `doctor01`..`doctor10`, `driver01`.., `nurse01`.., `patient01`..`patient40`) and a coverage
  report (`--check`). Names come from Faker, e-mail addresses use example.org, addresses are
  invented house numbers on real Hsinchu streets, and the media are generated test patterns.
  The graph sync waits for the outbox worker (GFR-004, not implemented yet); until then the
  changes stay queued in `graph_sync_outbox`.

## API conventions

* **Base path** `/api` (unversioned). Resources are plural kebab-case nouns (`/care-requests`,
  `/evidence-files`), with sub-resources for ownership (`/patients/{id}/consents`).
  Actions are modelled as nouns (`.../withdrawal`, `.../recalculations`, `.../retries`).
* **Methods and status codes:**

  | Call | Success status |
  | --- | --- |
  | GET | 200 |
  | POST that creates | 201 |
  | POST that starts async work | 202 |
  | PATCH | 200 |
  | DELETE, PUT position | 204 |

  Errors: 401 missing, invalid, expired or logged-out token, 403 wrong role, 404 not found,
  409 conflict (double booking, retention lock, signed record), 422 validation, 429 too many
  failed logins, 501 not implemented, 503 database down (`/health`).
* **One error format**, RFC 9457 Problem Details (`application/problem+json`):

  ```json
  {"type": "about:blank", "title": "Conflict", "status": 409, "code": "booking_conflict",
   "detail": "Doctor 12 already has an appointment between 09:00 and 09:30.", "instance": "/api/appointments"}
  ```

  422 responses add `errors: [{loc, msg, type}]`. 501 responses add `requirements: [...]`.
* **Time.** All timestamps are ISO 8601 **with offset** (`2026-12-01T10:00:00+08:00`), and
  naive values are rejected with 422. In query strings, encode `+` as `%2B` or use `Z`.
  Date-only and TIME values (e.g. `date=2026-12-01`, patrol schedule `start_time`) are read
  in `APP_TIMEZONE`. Event times (`reported_at`, `given_at`, log rows) come from the database
  clock, never from the client (SY-004).
* **Geometry** is GeoJSON (RFC 7946), `[longitude, latitude]`, WGS 84 / SRID 4326.
  Resources carry a `geometry` (or `point`) member. Map layers (`/patrol-car-positions`,
  `/traffic-impacts`) return a `FeatureCollection`.
* **Pagination:** `?limit=50&offset=0` returns `{items, total, limit, offset}`.
* **Auth:** `Authorization: Bearer <JWT>` from `POST /api/auth/login`, valid until
  `expires_at` (`JWT_EXPIRE_MINUTES`) or logout. Each operation lists its roles (`x-roles`)
  and the requirement IDs it serves (`x-requirements`) in the OpenAPI spec. Public endpoints:
  `/health`, `POST /auth/login`, `POST /auth/sign-up`, `GET /privacy-notices[/{version}]`.
* `day_of_week` is 0 = Sunday ... 6 = Saturday, matching PostgreSQL `EXTRACT(DOW)`.
* **Docstring convention:** each endpoint's first docstring line ends with the requirement
  IDs it serves, e.g. `"""Get one area. (SD-001, SD-004)"""`. The table below is generated
  from those IDs.

## Requirement → endpoint map

Paths are relative to `/api`, except `/health`.

<!-- requirements-map:start (generated by backend/scripts/requirements_map.py) -->
| ID | Requirement | Endpoint(s) |
| --- | --- | --- |
| SD-001 | Store and retrieve patient locations, patrol car service area boundaries, and ... | `/areas` GET, POST<br>`/areas/{area_id}` GET, PATCH<br>`/auth/sign-up` POST<br>`/locations` POST<br>`/locations/{location_id}` GET<br>`/patients` POST<br>`/patients/{patient_id}/locations` GET, POST<br>`/patients/{patient_id}/locations/{patient_location_id}` PATCH<br>`/patrol-cars` POST<br>`/patrol-schedules` GET, POST<br>`/patrol-schedules/{patrol_schedule_id}` GET, PATCH, DELETE |
| SD-002 | Return the service areas covering the visit location and the patrol cars ... | `/coverages` GET |
| SD-003 | Calculate a visit order and driving route using total road distance as the ... | `/routes` GET, POST<br>`/routes/{route_id}` GET |
| SD-004 | Display coverage query results and planned routes on a map, with the relevant ... | `/areas` GET<br>`/areas/{area_id}` GET<br>`/coverage-gaps` GET<br>`/coverages` GET<br>`/patrol-car-positions` GET<br>`/routes` GET<br>`/routes/{route_id}` GET<br>`/traffic-impacts` GET |
| SD-005 | Return the road route with the shortest estimated travel time and report that ... | `/emergency-alerts/{alert_id}/dispatches` POST<br>`/travel-estimates` GET |
| SD-006 | Compare required coverage with patrol car assignments and operating schedules ... | `/areas/{area_id}` PATCH<br>`/coverage-gaps` GET |
| GFR-001 | Create uniquely identified graph nodes for Patient, Doctor, Specialty, Clinic ... | **none** (see below) |
| GFR-002 | Represent the ER model's links as typed relationships, including: patient ... | **none** (see below) |
| GFR-003 | Enforce uniqueness of each (label, source ID) pair | **none** (see below) |
| GFR-004 | Update graph nodes and relationships only from committed relational records ... | `/graph/sync-events` GET<br>`/graph/sync-status` GET |
| GFR-005 | Keep the change for retry and shall not report the failed part of the graph as ... | `/care-requests/{request_id}/doctor-candidates` GET<br>`/care-requests/{request_id}/options` GET<br>`/graph/sync-events` GET<br>`/graph/sync-events/{event_id}/retries` POST<br>`/graph/sync-status` GET |
| GFR-006 | The administrator shall be able to run a reconciliation that identifies ... | `/graph/reconciliations` POST |
| GFR-007 | Traverse the graph to return doctors who have the chosen specialty and a free ... | `/care-requests/{request_id}/doctor-candidates` GET<br>`/care-requests/{request_id}/options` GET<br>`/doctors/{doctor_id}/slots` GET<br>`/specialties` GET |
| GFR-008 | Check that this car is eligible based on status, schedule, assigned area, and ... | `/care-requests/{request_id}/options` GET<br>`/care-requests/{request_id}/patrol-car-candidates` GET<br>`/patrol-cars/{patrol_car_id}/equipment` GET |
| GFR-009 | Detect when a proposed doctor, time slot, patrol car, crew member, or required ... | `/care-requests/{request_id}/doctor-candidates` GET<br>`/care-requests/{request_id}/options` GET<br>`/care-requests/{request_id}/patrol-car-candidates` GET |
| GFR-010 | Show all feasible options, each a combination of doctor, time slot, and (for ... | `/appointments/{appointment_id}/alternatives` GET<br>`/care-requests/{request_id}/options` GET |
| GFR-011 | Book it as an appointment in PostgreSQL in one transaction, re-checking for ... | `/appointments` POST<br>`/appointments/{appointment_id}` PATCH |
| GFR-012 | An authorized user shall be able to view the relationships of a selected ... | `/graph/neighborhoods` GET<br>`/graph/queries` POST |
| GFR-013 | Propose available doctors (on duty, not unavailable, right specialty when one ... | `/emergency-alerts/{alert_id}/doctor-assignment` POST<br>`/emergency-alerts/{alert_id}/doctor-candidates` GET |
| RD-001 | List all of the patient's diagnoses (filterable by service: hospital, home ... | `/diagnoses/{diagnosis_id}` GET<br>`/diagnoses/{diagnosis_id}/evidence-files` GET<br>`/evidence-files/{evidence_id}` GET<br>`/patients/{patient_id}/diagnoses` GET |
| RD-002 | Provide a page for the doctor to record a diagnosis (hospital, home care visit ... | `/diagnoses` POST<br>`/diagnoses/{diagnosis_id}` PATCH |
| RD-003 | Allow the doctor to upload evidence files (images or videos) and link them to ... | `/diagnoses/{diagnosis_id}/evidence-files` GET, POST |
| RD-004 | Require the doctor to confirm the patient's identity and record the method used ... | `/diagnoses` POST |
| RD-005 | Allow the doctor to update a diagnosis status (current → past) and shall keep a ... | `/diagnoses/{diagnosis_id}/status-changes` GET, POST |
| RD-006 | Allow the patient (or guardian/agent) to give or withdraw consent separately ... | `/patients/{patient_id}/consents` GET, POST<br>`/patients/{patient_id}/consents/{consent_id}/withdrawal` POST |
| RD-007 | Allow the patient to view their own diagnosis results, prescribed medication ... | `/diagnoses/{diagnosis_id}` GET<br>`/patients/{patient_id}/diagnoses` GET |
| RD-008 | Allow the patient to upload images or videos of their symptoms for an upcoming ... | `/appointments/{appointment_id}/evidence-files` GET, POST<br>`/evidence-files/{evidence_id}` PATCH |
| RD-009 | Record every view, edit, upload, download, copy, and deletion of diagnosis ... | `/access-logs` GET<br>`/diagnoses/{diagnosis_id}` GET, PATCH<br>`/diagnoses/{diagnosis_id}/evidence-files` POST<br>`/evidence-files/{evidence_id}/content` GET<br>`/patients/{patient_id}/diagnoses` GET |
| DM-001 | Compute and store a retention end date for each diagnosis record and evidence ... | `/diagnoses` POST<br>`/expiring-records` GET<br>`/retention-rules` GET |
| DM-002 | List diagnosis records and evidence files whose retention period ends within ... | `/expiring-records` GET |
| DM-003 | Block deletion of any record before its retention end date or when it has no ... | `/destruction-requests` GET, POST<br>`/destruction-requests/{request_id}` GET, PATCH<br>`/expiring-records` GET |
| DM-004 | Remove its contents and evidence files so they cannot be recovered through the ... | `/destruction-logs` GET<br>`/destruction-requests/{request_id}` PATCH |
| DM-005 | Mark a diagnosis record as unsigned until the doctor signs it, flag records not ... | `/diagnoses/{diagnosis_id}` PATCH<br>`/diagnoses/{diagnosis_id}/signatures` POST<br>`/unsigned-diagnoses` GET |
| DM-006 | Record, for each type of sensitive data processing (clinical record, recording ... | `/patients/{patient_id}/consents` POST<br>`/processing-purposes` GET, POST |
| DM-007 | Block recording, evidence upload, and data sharing unless the patient (or ... | `/appointments/{appointment_id}/evidence-files` POST<br>`/diagnoses` POST<br>`/diagnoses/{diagnosis_id}/evidence-files` POST<br>`/patients/{patient_id}/consent-status` GET |
| DM-008 | Show a privacy notice (purpose, data categories, use, retention, rights) and ... | `/auth/sign-up` POST<br>`/patients` POST<br>`/patients/{patient_id}/notice-acknowledgements` POST<br>`/privacy-notices` GET, POST<br>`/privacy-notices/{notice_version}` GET |
| DM-009 | Back up the clinical database and the evidence file store daily to a separate ... | `/backups` GET, POST |
| DM-010 | Prove that each stored evidence file is unchanged: it shall compute a SHA-256 ... | `/appointments/{appointment_id}/evidence-files` POST<br>`/diagnoses/{diagnosis_id}/evidence-files` POST<br>`/evidence-files/{evidence_id}` GET<br>`/evidence-files/{evidence_id}/content` GET<br>`/evidence-files/{evidence_id}/integrity-checks` POST |
| DM-011 | Store evidence files encrypted at rest, outside the database, and serve them ... | `/appointments/{appointment_id}/evidence-files` POST<br>`/diagnoses/{diagnosis_id}/evidence-files` POST<br>`/evidence-files/{evidence_id}/content` GET |
| DM-012 | Apply a configurable retention rule per evidence type (image, video), so that ... | `/retention-rules` GET, POST |
| RT-001 | Fetch live traffic data (road speeds and incidents) from Taiwan's TDX platform ... | `/traffic-feed/refreshes` POST<br>`/traffic-feed/status` GET<br>`/travel-estimates` GET |
| RT-002 | The crew or the administrator shall be able to mark a road segment as blocked ... | `/traffic-events` GET, POST<br>`/traffic-events/{traffic_event_id}` GET, PATCH |
| RT-003 | Recalculate the remaining route and show the new route and arrival times on the ... | `/routes/{route_id}/recalculations` POST<br>`/traffic-events` POST<br>`/traffic-events/{traffic_event_id}` PATCH |
| RT-004 | Display all active traffic disruptions on the map and highlight the routes ... | `/traffic-events` GET<br>`/traffic-impacts` GET |
| RT-005 | A doctor or the administrator shall be able to raise an emergency alert (the ... | `/emergency-alerts` GET, POST<br>`/emergency-alerts/{alert_id}` GET, PATCH<br>`/emergency-contact` GET |
| RT-006 | Find the available patrol cars with the shortest road travel time (not ... | `/dispatches/{dispatch_id}` GET, PATCH<br>`/emergency-alerts` GET<br>`/emergency-alerts/{alert_id}/dispatches` GET, POST |
| RT-007 | Reorder the remaining visits by urgency, then distance, show which existing ... | `/dispatches/{dispatch_id}` PATCH<br>`/routes/{route_id}` GET |
| RT-008 | List the affected appointments, propose alternatives from GFR-010, and notify ... | `/appointments/{appointment_id}/alternatives` GET<br>`/doctors/{doctor_id}/slots` GET<br>`/resource-unavailabilities` GET, POST<br>`/resource-unavailabilities/{unavailability_id}` DELETE |
| RT-009 | The administrator shall be able to mark a patrol car unavailable for a time ... | `/resource-unavailabilities` GET, POST<br>`/resource-unavailabilities/{unavailability_id}` DELETE |
| RT-010 | Propose reassigning its remaining visits to other patrol cars covering the same ... | `/reassignment-proposals` GET<br>`/reassignments` POST |
| RT-011 | Notify a patient when their appointment time or the patrol car's ETA changes by ... | `/notifications` GET<br>`/notifications/{notification_id}` PATCH |
| RT-012 | Notify a patient when their appointment cannot be kept, because the doctor ... | `/appointments/{appointment_id}` PATCH<br>`/appointments/{appointment_id}/alternatives` GET<br>`/notifications` GET<br>`/notifications/{notification_id}` PATCH |
| RT-013 | The administrator shall be able to view each patrol car's live position and ... | `/patrol-car-positions` GET<br>`/patrol-cars/{patrol_car_id}/position` PUT |
| PAT-001 | Register a new patient or update an existing one, with contact details ... | `/auth/sign-up` POST<br>`/locations` POST<br>`/patients` GET, POST<br>`/patients/{patient_id}` GET, PATCH<br>`/patients/{patient_id}/locations` GET, POST |
| PAT-002 | A patient (or the administrator on their behalf) shall be able to submit a care ... | `/care-requests` GET, POST<br>`/care-requests/{request_id}` GET, PATCH |
| ADM-001 | The administrator shall be able to review the visits of a day and the patrol ... | `/appointments` GET<br>`/appointments/{appointment_id}` GET<br>`/crew-assignments` GET |
| ADM-002 | The administrator shall be able to manage doctors, the hospital, patrol cars ... | `/clinics` GET, POST<br>`/clinics/{clinic_id}` GET, PATCH<br>`/crew-assignments` GET, POST<br>`/crew-assignments/{assignment_id}` DELETE<br>`/crew-members` GET, POST<br>`/crew-members/{crew_member_id}` GET, PATCH<br>`/doctors` GET, POST<br>`/doctors/{doctor_id}` GET, PATCH<br>`/doctors/{doctor_id}/availabilities` GET, POST<br>`/doctors/{doctor_id}/availabilities/{availability_id}` DELETE<br>`/equipment` GET, POST<br>`/equipment/{equipment_id}` GET, PATCH<br>`/patrol-cars` GET, POST<br>`/patrol-cars/{patrol_car_id}` GET, PATCH<br>`/patrol-cars/{patrol_car_id}/equipment` GET, POST<br>`/patrol-cars/{patrol_car_id}/equipment/{car_equipment_id}` PATCH, DELETE<br>`/specialties` GET, POST |
| SY-001 | Log every real-time plan change: the trigger, the old plan, the new plan, who ... | `/appointments/{appointment_id}` PATCH<br>`/dispatches/{dispatch_id}` PATCH<br>`/emergency-alerts/{alert_id}/doctor-assignment` POST<br>`/plan-changes` GET<br>`/plan-changes/{change_id}` GET<br>`/reassignments` POST<br>`/routes/{route_id}/recalculations` POST |
| SY-002 | Every user shall authenticate before using the system, and access shall follow ... | `/appointments/{appointment_id}` GET<br>`/auth-logs` GET<br>`/auth/login` POST<br>`/auth/logout` POST<br>`/auth/me` GET<br>`/auth/sign-up` POST<br>`/patients/{patient_id}/diagnoses` GET<br>`/users` GET, POST<br>`/users/{user_id}` GET, PATCH |
| SY-003 | All transmission of medical records, evidence files, and credentials between ... | `/evidence-files/{evidence_id}/content` GET |
| SY-004 | All servers shall use synchronized time (NTP), and timestamps shall be stored ... | `/health` GET |
| SY-005 | Be loaded with synthetic data only (no real patients), covering all demo ... | **none** (see below) |
<!-- requirements-map:end -->

### Requirements with no endpoint, or only part of one

| ID | Why | Where it lives instead |
| --- | --- | --- |
| GFR-001, GFR-002, GFR-003 | Creating graph nodes and relationships and keeping their keys unique is the sync worker's job, not an HTTP call. | `workers/outbox_sync.py` (+ `repositories/graph/projection_repository.py`) and the constraints in `design/graph_schema.cypher`. Observable through `GET /graph/neighborhoods`, `GET /graph/sync-status` and Neo4j Browser. |
| SY-005 | Synthetic data loading is a script. | `backend/scripts/seed_synthetic.py` (Compose service `seed`). |
| DM-007 (sharing), RD-009 (`copy`) | The requirements never define a sharing/export feature, so no endpoint shares or copies a record. A `sharing` consent can be recorded and checked, but nothing uses it yet. | Needs a requirement first, e.g. `POST /diagnoses/{id}/exports`. |
| SY-003 | TLS is infrastructure; only the evidence download is an endpoint. | `docker-compose.yml` (`certs` service, uvicorn `--ssl-*`), `scripts/dev_certs.py`, `core/config.py` (`sslmode=require` to Supabase), `neo4j+s://` to Neo4j Aura. Production needs a certificate from a real CA. |
| DM-009 (restore) | The tested restore procedure is a script plus documentation. | `backend/scripts/restore_backup.py` (see Notes, Backups), tested end to end by `tests/test_records_management.py`. |
| RT-001 (incidents) | TDX incident news has no position, so only road speeds are imported; blocked roads come from RT-002 reports. | FR RT-001 allows a simpler feed for the demo. |
| RT-011, RT-012 (push) | Notifications are pull-only (`GET /notifications`). Push (WebSocket/SSE) is not specified. | Add later if the demo needs it. |

## Known schema gaps

The schema gaps found while loading schema v2 (destroying a diagnosis that has evidence, the
outbox losing keys on delete, the road network import, ...) are listed, with the ones fixed so
far, in
[`design/database_design.md`, section 5](design/database_design.md#5-open-points-for-the-team).
Their effect on each requirement is summarised in the "Design status" section of
[`docs/functional_requirements_v4.md`](docs/functional_requirements_v4.md#design-status-checked-2026-11-27-rd-and-sy-rows-updated-2026-12-15).

## Notes

* **Synthetic data only.** Never load real patients, real national IDs, or images or videos
  of real people. Evidence files and backups live in Docker volumes and are git-ignored. The
  only media in the repository are the generated test patterns in `backend/scripts/sample_media`.
* **Backups (DM-009):** the scheduler's daily job (or `POST /api/backups`, which runs it after
  answering 202) writes one `.tar` to the `backup_data` volume: `pg_dump` of the `public` schema and
  the extensions' schema, plus the evidence files as stored (still encrypted). `backup_log` gets one
  row when it ends (append-only), and a PostgreSQL advisory lock keeps two backups from overlapping.
  The image installs PostgreSQL 17's `pg_dump` from the PGDG repository: it must be at least the
  server's version (Supabase runs 17). `pg_dump` connects as the owner: `BACKUP_POSTGRES_URI`, or
  `POSTGRES_URI` when that is empty. Supabase also keeps its own daily backups of the database, but
  not of the evidence files. To restore into a new database, and copy the evidence files back:

  ```powershell
  docker compose exec backend python scripts/restore_backup.py --target-uri "postgresql://<user>:<password>@<host>:5432/healthcare_restore"
  ```

  It checks the file against the checksum in `backup_log`, refuses the live database, creates the
  named one (the user needs CREATEDB, on PostgreSQL 17 or newer), loads the dump, puts the extensions'
  schema on its search path (Supabase keeps PostGIS in `extensions`), copies the missing evidence
  files back and counts rows. Checked 2026-12-15 with a read-only dump of the shared Supabase restored
  into a local PostgreSQL 17: all 47 tables and their rows matched. `--archive` and `--checksum` restore a file when `backup_log` is gone with the database.

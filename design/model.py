# Single source of truth for the ADB final project data model (v2).
# FR v4 (2026-12-13): modality Hospital / Offline (home care visit) / Remote, appointment.video_link
# (existing v2 databases: db/migrations/v2_hospital_modality.sql, v2_video_link_evidence_retention.sql).
#
# PostgreSQL (+PostGIS, pgRouting) is the system of record for everything.
# Neo4j holds a read-only projection used for relationship and scheduling queries.
# Every projected node keeps the PostgreSQL primary key under the same property name
# (patient_id, doctor_id, ...), which is the link between the two databases.
#
# Run:  python3 model.py <out_dir>
# Writes: schema_tables.sql, er_diagram.dot, graph_schema.cypher, graph_model.dot, cross_db_mapping.md
import sys, os
OUT = sys.argv[1] if len(sys.argv) > 1 else '.'

GROUPS = {
 'people':   ('People & resources', '#E3F2FD'),
 'spatial':  ('Spatial & routing (PostGIS / pgRouting)', '#FFF3E0'),
 'sched':    ('Scheduling & real-time', '#E8F5E9'),
 'clinical': ('Remote diagnosis & records compliance', '#FCE4EC'),
 'system':   ('System', '#ECEFF1'),
}
GRAPH_BORDER = '#2E7D32'   # entities projected to Neo4j get a thick green border in the ER diagram

# column tuple: (name, sql type, key)  key in '', 'PK', 'FK', 'REF'
#   REF = logical reference without FK constraint (append-only logs must outlive the rows they mention)
E = {}
def ent(name, group, cols, extra=None, audit=False, graph=None):
    """audit=True: append-only, no updated_at column. graph: how the table appears in Neo4j."""
    E[name] = dict(group=group, cols=cols, extra=extra or [], audit=audit, graph=graph)

N = lambda label: ('node', label)          # table -> node label
R = lambda rel: ('rel', rel)               # table -> relationship type

# ---------------------------------------------------------------- people & resources
ent('specialty','people',[('specialty_code','TEXT','PK'),('name','TEXT NOT NULL',''),
  ('required_equipment_type','TEXT','')], graph=N('Specialty'))
ent('clinic','people',[('clinic_id','SERIAL','PK'),('name','TEXT NOT NULL',''),('phone','TEXT',''),
  ('location_id','INT NOT NULL REFERENCES location','FK')], graph=N('Clinic'))
ent('patient','people',[('patient_id','SERIAL','PK'),('full_name','TEXT NOT NULL',''),('birth_date','DATE NOT NULL',''),
  ('phone','TEXT',''),('email','TEXT',''),('national_id_hash','TEXT UNIQUE',''),('identity_verified_at','TIMESTAMPTZ',''),
  ('emergency_contact_name','TEXT',''),('emergency_contact_phone','TEXT',''),('guardian_name','TEXT',''),
  ('guardian_phone','TEXT','')], graph=N('Patient'))
ent('doctor','people',[('doctor_id','SERIAL','PK'),('full_name','TEXT NOT NULL',''),('license_no','TEXT UNIQUE NOT NULL',''),
  ('specialty_code','TEXT NOT NULL REFERENCES specialty','FK'),('phone','TEXT',''),('email','TEXT',''),
  ('clinic_id','INT NOT NULL REFERENCES clinic','FK'),('practice_area_id','INT REFERENCES area','FK')], graph=N('Doctor'))
ent('crew_member','people',[('crew_member_id','SERIAL','PK'),('full_name','TEXT NOT NULL',''),
  ('role',"TEXT NOT NULL CHECK (role IN ('driver','paramedic','nurse'))",''),('license_no','TEXT',''),('phone','TEXT',''),
  ('status',"TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','inactive'))",'')], graph=N('CrewMember'))
ent('equipment','people',[('equipment_id','SERIAL','PK'),('name','TEXT NOT NULL',''),
  ('equipment_type','TEXT NOT NULL',''),('description','TEXT','')], graph=N('Equipment'))
ent('patrol_car','people',[('patrol_car_id','SERIAL','PK'),('plate_number','TEXT UNIQUE NOT NULL',''),('vehicle_model','TEXT',''),
  ('status',"TEXT NOT NULL DEFAULT 'idle' CHECK (status IN ('idle','en_route','on_visit','unavailable'))",''),
  ('current_geom','geometry(Point,4326)',''),('last_seen_at','TIMESTAMPTZ',''),
  ('depot_location_id','INT REFERENCES location','FK')], graph=N('PatrolCar'))
ent('app_user','people',[('user_id','SERIAL','PK'),('username','TEXT UNIQUE NOT NULL',''),('password_hash','TEXT NOT NULL',''),
  ('role',"TEXT NOT NULL CHECK (role IN ('patient','doctor','crew','admin','custodian'))",''),
  ('doctor_id','INT UNIQUE REFERENCES doctor','FK'),('crew_member_id','INT UNIQUE REFERENCES crew_member','FK'),
  ('patient_id','INT UNIQUE REFERENCES patient','FK'),('is_active','BOOLEAN NOT NULL DEFAULT true','')],
  extra=["CHECK ((role='doctor') = (doctor_id IS NOT NULL) AND (role='crew') = (crew_member_id IS NOT NULL) "
         "AND (role='patient') = (patient_id IS NOT NULL))"])

# ---------------------------------------------------------------- spatial & routing
ent('area','spatial',[('area_id','SERIAL','PK'),('area_name','TEXT NOT NULL',''),
  ('area_type',"TEXT NOT NULL CHECK (area_type IN ('patrol','practice'))",''),
  ('required_from','TIME',''),('required_to','TIME',''),
  ('geom','geometry(MultiPolygon,4326) NOT NULL','')], graph=N('Area'))
ent('location','spatial',[('location_id','SERIAL','PK'),('address','TEXT',''),
  ('location_type',"TEXT NOT NULL CHECK (location_type IN ('home','clinic','depot','emergency','other'))",''),
  ('geom','geometry(Point,4326) NOT NULL','')], graph=N('Location'))
ent('patient_location','spatial',[('patient_location_id','SERIAL','PK'),('patient_id','INT NOT NULL REFERENCES patient','FK'),
  ('location_id','INT NOT NULL REFERENCES location','FK'),('label','TEXT',''),('is_primary','BOOLEAN NOT NULL DEFAULT false',''),
  ('valid_from','TIMESTAMPTZ NOT NULL DEFAULT now()',''),('valid_to','TIMESTAMPTZ','')], graph=R('LIVES_AT'))
ent('route','spatial',[('route_id','SERIAL','PK'),('patrol_car_id','INT NOT NULL REFERENCES patrol_car','FK'),
  ('route_date','DATE NOT NULL',''),('version','INT NOT NULL DEFAULT 1',''),('is_active','BOOLEAN NOT NULL DEFAULT true',''),
  ('reason',"TEXT NOT NULL DEFAULT 'planned' CHECK (reason IN ('planned','traffic','emergency','reassignment'))",''),
  ('supersedes_route_id','INT REFERENCES route','FK'),
  ('geom','geometry(LineString,4326)',''),('distance_km','NUMERIC(8,2)',''),('est_minutes','NUMERIC(8,1)',''),
  ('computed_at','TIMESTAMPTZ NOT NULL DEFAULT now()','')],
  extra=['UNIQUE (patrol_car_id, route_date, version)'], graph=N('Route'))
ent('route_stop','spatial',[('route_stop_id','SERIAL','PK'),('route_id','INT NOT NULL REFERENCES route ON DELETE CASCADE','FK'),
  ('stop_seq','INT NOT NULL',''),('location_id','INT NOT NULL REFERENCES location','FK'),
  ('appointment_id','INT REFERENCES appointment','FK'),('alert_id','INT REFERENCES emergency_alert','FK'),
  ('eta','TIMESTAMPTZ',''),('delay_minutes','NUMERIC(6,1)',''),('arrived_at','TIMESTAMPTZ',''),
  ('reachable','BOOLEAN NOT NULL DEFAULT true','')],
  extra=['UNIQUE (route_id, stop_seq)','CHECK (num_nonnulls(appointment_id, alert_id) <= 1)'], graph=R('STOP'))
ent('traffic_event','spatial',[('traffic_event_id','SERIAL','PK'),
  ('event_type',"TEXT NOT NULL CHECK (event_type IN ('accident','roadblock','construction','congestion','other'))",''),
  ('severity','SMALLINT CHECK (severity BETWEEN 1 AND 5)',''),('is_blocked','BOOLEAN NOT NULL DEFAULT false',''),
  ('cost_factor','NUMERIC(5,2) NOT NULL DEFAULT 1.0 CHECK (cost_factor >= 1)',''),
  ('geom','geometry(Geometry,4326) NOT NULL',''),('starts_at','TIMESTAMPTZ NOT NULL',''),('ends_at','TIMESTAMPTZ',''),
  ('source',"TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual','tdx','simulated'))",''),
  ('external_id','TEXT',''),('reported_by','INT REFERENCES app_user','FK')], graph=N('TrafficEvent'))
ent('tdx_section_map','spatial',[('tdx_section_id','TEXT','PK'),('way_gid','BIGINT','PK')])
ent('live_edge_speed','spatial',[('way_gid','BIGINT','PK'),('speed_kmh','NUMERIC(5,1) NOT NULL',''),
  ('observed_at','TIMESTAMPTZ NOT NULL',''),
  ('source',"TEXT NOT NULL DEFAULT 'tdx' CHECK (source IN ('tdx','simulated'))",'')])

# ---------------------------------------------------------------- scheduling & real-time
ent('doctor_availability','sched',[('availability_id','SERIAL','PK'),('doctor_id','INT NOT NULL REFERENCES doctor','FK'),
  ('day_of_week','SMALLINT NOT NULL CHECK (day_of_week BETWEEN 0 AND 6)',''),('start_time','TIME NOT NULL',''),('end_time','TIME NOT NULL',''),
  ('slot_type',"TEXT NOT NULL CHECK (slot_type IN ('regular','emergency'))",''),
  ('setting',"TEXT CHECK (setting IN ('hospital','home_visit'))",''),
  ('patrol_car_id','INT REFERENCES patrol_car','FK')],
  # ADM-002: hospital hours (hospital appointments, remote diagnosis) or home-visit hours in a named
  # patrol car. NULL setting = v2 data that predates the rule: usable for either setting.
  # Team update 2026-12-20: regular hours are whole time windows, the same for every doctor:
  # morning 08:30-12:00 or afternoon 13:30-17:00. Emergency (on-call) hours keep their own times.
  extra=['CHECK (end_time > start_time)',
         "CHECK (CASE setting WHEN 'home_visit' THEN patrol_car_id IS NOT NULL ELSE patrol_car_id IS NULL END)",
         "CONSTRAINT doctor_availability_window_check CHECK (slot_type <> 'regular' OR (start_time, end_time) IN "
         "(('08:30'::time, '12:00'::time), ('13:30'::time, '17:00'::time)))"])
ent('doctor_slot','sched',[('slot_id','BIGSERIAL','PK'),('doctor_id','INT NOT NULL REFERENCES doctor','FK'),
  ('starts_at','TIMESTAMPTZ NOT NULL',''),('ends_at','TIMESTAMPTZ NOT NULL',''),
  ('slot_type',"TEXT NOT NULL CHECK (slot_type IN ('regular','emergency'))",''),
  ('setting',"TEXT CHECK (setting IN ('hospital','home_visit'))",''),
  ('patrol_car_id','INT REFERENCES patrol_car','FK')],
  # setting and car are copied from doctor_availability. GFR-009: a car carries one doctor at a time.
  # A regular slot is one whole time window (team update 2026-12-20); it holds several appointments.
  extra=['UNIQUE (doctor_id, starts_at)','CHECK (ends_at > starts_at)',
         "CHECK (CASE setting WHEN 'home_visit' THEN patrol_car_id IS NOT NULL ELSE patrol_car_id IS NULL END)",
         'EXCLUDE USING gist (patrol_car_id WITH =, tstzrange(starts_at, ends_at) WITH &&) WHERE (patrol_car_id IS NOT NULL)'],
  graph=N('TimeSlot'))
ent('resource_unavailability','sched',[('unavailability_id','SERIAL','PK'),
  ('doctor_id','INT REFERENCES doctor','FK'),('patrol_car_id','INT REFERENCES patrol_car','FK'),
  ('crew_member_id','INT REFERENCES crew_member','FK'),
  ('starts_at','TIMESTAMPTZ NOT NULL',''),('ends_at','TIMESTAMPTZ NOT NULL',''),('reason','TEXT NOT NULL',''),
  ('created_by','INT NOT NULL REFERENCES app_user','FK')],
  # Team update 2026-12-20: a doctor is unavailable for whole time windows (08:30-12:00, 13:30-17:00) or whole
  # days, because patients book windows; patrol cars and crew members for any times.
  extra=['CHECK (num_nonnulls(doctor_id, patrol_car_id, crew_member_id) = 1)','CHECK (ends_at > starts_at)',
         "CONSTRAINT resource_unavailability_doctor_window_check CHECK (doctor_id IS NULL OR "
         "((starts_at AT TIME ZONE 'Asia/Taipei')::time IN ('00:00', '08:30', '13:30') "
         "AND (ends_at AT TIME ZONE 'Asia/Taipei')::time IN ('00:00', '12:00', '17:00')))"],
  graph=N('Unavailability'))
ent('patrol_schedule','sched',[('patrol_schedule_id','SERIAL','PK'),('patrol_car_id','INT NOT NULL REFERENCES patrol_car','FK'),
  ('area_id','INT NOT NULL REFERENCES area','FK'),('day_of_week','SMALLINT NOT NULL CHECK (day_of_week BETWEEN 0 AND 6)',''),
  ('start_time','TIME NOT NULL',''),('end_time','TIME NOT NULL',''),
  ('coverage_type',"TEXT NOT NULL CHECK (coverage_type IN ('routine','emergency'))",'')],
  extra=['CHECK (end_time > start_time)'], graph=R('COVERS'))
ent('car_crew_assignment','sched',[('assignment_id','SERIAL','PK'),('patrol_car_id','INT NOT NULL REFERENCES patrol_car','FK'),
  ('crew_member_id','INT NOT NULL REFERENCES crew_member','FK'),('shift_start','TIMESTAMPTZ NOT NULL',''),('shift_end','TIMESTAMPTZ NOT NULL','')],
  extra=['CHECK (shift_end > shift_start)',
         'EXCLUDE USING gist (crew_member_id WITH =, tstzrange(shift_start, shift_end) WITH &&)'], graph=R('STAFFED_BY'))
ent('car_equipment','sched',[('car_equipment_id','SERIAL','PK'),('patrol_car_id','INT NOT NULL REFERENCES patrol_car','FK'),
  ('equipment_id','INT NOT NULL REFERENCES equipment','FK'),('quantity','INT NOT NULL CHECK (quantity >= 0)',''),
  ('expiration_date','DATE',''),("status","TEXT NOT NULL DEFAULT 'ok' CHECK (status IN ('ok','expired','broken'))",'')],
  extra=['UNIQUE (patrol_car_id, equipment_id)'], graph=R('CARRIES'))
ent('care_request','sched',[('request_id','SERIAL','PK'),('patient_id','INT NOT NULL REFERENCES patient','FK'),
  ('location_id','INT NOT NULL REFERENCES location','FK'),
  ('modality',"TEXT NOT NULL CHECK (modality IN ('Offline','Remote','Hospital'))",''),
  ('window_start','TIMESTAMPTZ NOT NULL',''),('window_end','TIMESTAMPTZ NOT NULL',''),
  ('specialty_code','TEXT REFERENCES specialty','FK'),('preferred_doctor_id','INT REFERENCES doctor','FK'),
  ('notes','TEXT',''),('status',"TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','booked','cancelled'))",''),
  ('submitted_by','INT NOT NULL REFERENCES app_user','FK'),('submitted_at','TIMESTAMPTZ NOT NULL DEFAULT now()','')],
  extra=['CHECK (window_end > window_start)'])
ent('appointment','sched',[('appointment_id','SERIAL','PK'),('patient_id','INT NOT NULL REFERENCES patient','FK'),
  ('doctor_id','INT NOT NULL REFERENCES doctor','FK'),('patrol_car_id','INT REFERENCES patrol_car','FK'),
  ('location_id','INT NOT NULL REFERENCES location','FK'),('slot_id','BIGINT REFERENCES doctor_slot','FK'),
  ('care_request_id','INT REFERENCES care_request','FK'),
  ('modality',"TEXT NOT NULL CHECK (modality IN ('Offline','Remote','Hospital'))",''),
  ('scheduled_start','TIMESTAMPTZ NOT NULL',''),('scheduled_end','TIMESTAMPTZ NOT NULL',''),
  ('triage_level','SMALLINT CHECK (triage_level BETWEEN 1 AND 3)',''),
  ('status',"TEXT NOT NULL DEFAULT 'requested' CHECK (status IN ('requested','confirmed','done','cancelled','rescheduled'))",''),
  ('video_link','TEXT',''),  # PAT-002 / GFR-011 / RD-002: the hospital system's video-call link, Remote only
  # Team update 2026-12-20: patients book a time window; the queue number orders the patients of one
  # doctor's window (hospital + remote: booking order; home visits: route order, NULL until planned).
  ('time_window',"TEXT CHECK (time_window IN ('morning','afternoon'))",''),
  ('queue_number','SMALLINT CHECK (queue_number > 0)','')],
  # A window holds several appointments, so the doctor and car time-range EXCLUDE constraints are gone:
  # the check_window_capacity trigger limits each window instead (10 hospital + remote, 5 home visits).
  extra=['CHECK (scheduled_end > scheduled_start)',
         "CONSTRAINT appointment_video_link_remote_check CHECK (modality = 'Remote' OR video_link IS NULL)",
         "CONSTRAINT appointment_video_link_https_check CHECK (video_link IS NULL OR video_link ~ '^https://')"],
  graph=N('Appointment'))
ent('emergency_alert','sched',[('alert_id','SERIAL','PK'),('patient_id','INT NOT NULL REFERENCES patient','FK'),
  ('location_id','INT NOT NULL REFERENCES location','FK'),
  ('urgency_level','SMALLINT NOT NULL CHECK (urgency_level BETWEEN 1 AND 3)',''),('description','TEXT NOT NULL',''),
  ('raised_by','INT NOT NULL REFERENCES app_user','FK'),('reported_at','TIMESTAMPTZ NOT NULL DEFAULT now()',''),
  ('status',"TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','dispatched','resolved','cancelled'))",''),
  ('source',"TEXT NOT NULL DEFAULT 'doctor' CHECK (source IN ('phone','doctor'))",''),
  ('caller_name','TEXT',''),
  ('caller_relationship',"TEXT CHECK (caller_relationship IN ('self','guardian','family','other'))",''),
  ('appointment_id','INT REFERENCES appointment','FK'),
  ('assigned_doctor_id','INT REFERENCES doctor','FK'),('doctor_assigned_at','TIMESTAMPTZ','')],
  # GFR-013: the doctor who attends the emergency (the car's own doctor, or one the administrator
  # assigns); appointment_id is the urgent home-visit appointment created for it.
  # RT-005: patients report by phone and the administrator enters the alert with the caller.
  # The API always sets source; rows inserted without one (v2 seed data) count as raised by staff.
  extra=["CHECK (source <> 'phone' OR (caller_name IS NOT NULL AND caller_relationship IS NOT NULL))"],
  graph=N('EmergencyAlert'))
ent('dispatch','sched',[('dispatch_id','SERIAL','PK'),('alert_id','INT NOT NULL REFERENCES emergency_alert','FK'),
  ('patrol_car_id','INT NOT NULL REFERENCES patrol_car','FK'),('proposal_rank','SMALLINT NOT NULL',''),
  ('est_minutes','NUMERIC(6,1) NOT NULL',''),
  ('status',"TEXT NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed','confirmed','rejected','acknowledged','completed'))",''),
  ('proposed_at','TIMESTAMPTZ NOT NULL DEFAULT now()',''),('confirmed_by','INT REFERENCES app_user','FK'),
  ('confirmed_at','TIMESTAMPTZ',''),('acknowledged_at','TIMESTAMPTZ','')], graph=R('DISPATCHED'))
ent('notification','sched',[('notification_id','BIGSERIAL','PK'),('recipient_user_id','INT NOT NULL REFERENCES app_user','FK'),
  ('appointment_id','INT REFERENCES appointment','FK'),
  ('kind',"TEXT NOT NULL CHECK (kind IN ('eta_change','doctor_unavailable','dispatch','reassignment','other'))",''),
  ('payload','JSONB NOT NULL',''),('created_at','TIMESTAMPTZ NOT NULL DEFAULT now()',''),('read_at','TIMESTAMPTZ',''),
  ('response',"TEXT CHECK (response IN ('accepted','rejected','cancelled'))",'')])
# RT-008 email: one row per email to send, written in the same transaction as its notification;
# the email worker sends pending rows by SMTP and records the result (retried like the graph outbox).
ent('email_outbox','sched',[('email_id','BIGSERIAL','PK'),
  ('notification_id','BIGINT NOT NULL UNIQUE REFERENCES notification','FK'),
  ('to_address','TEXT NOT NULL',''),('subject','TEXT NOT NULL',''),('body','TEXT NOT NULL',''),
  ('status',"TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','sent','failed'))",''),
  ('attempts','SMALLINT NOT NULL DEFAULT 0',''),('last_error','TEXT',''),
  ('created_at','TIMESTAMPTZ NOT NULL DEFAULT now()',''),('sent_at','TIMESTAMPTZ','')])
ent('plan_change_log','sched',[('change_id','BIGSERIAL','PK'),
  ('trigger_type',"TEXT NOT NULL CHECK (trigger_type IN ('traffic','alert','doctor_unavailable','car_unavailable','manual'))",''),
  ('trigger_ref','TEXT',''),('old_plan','JSONB',''),('new_plan','JSONB NOT NULL',''),
  ('approved_by','INT REFERENCES app_user','FK'),('changed_at','TIMESTAMPTZ NOT NULL DEFAULT now()','')], audit=True)

# ---------------------------------------------------------------- remote diagnosis & records compliance
ent('processing_purpose','clinical',[('purpose_code','TEXT','PK'),('description','TEXT NOT NULL',''),
  ('lawful_basis','TEXT NOT NULL','')])
ent('privacy_notice','clinical',[('notice_version','INT','PK'),('body','TEXT NOT NULL',''),
  ('published_at','TIMESTAMPTZ NOT NULL DEFAULT now()','')])
ent('notice_ack','clinical',[('ack_id','SERIAL','PK'),('patient_id','INT NOT NULL REFERENCES patient','FK'),
  ('notice_version','INT NOT NULL REFERENCES privacy_notice','FK'),('acknowledged_at','TIMESTAMPTZ NOT NULL DEFAULT now()','')],
  extra=['UNIQUE (patient_id, notice_version)'], audit=True)
ent('retention_rule','clinical',[('rule_id','SERIAL','PK'),
  ('record_kind',"TEXT NOT NULL CHECK (record_kind IN ('diagnosis','image','video'))",''),
  ('min_years','INT NOT NULL CHECK (min_years > 0)',''),('years_after_majority','INT NOT NULL DEFAULT 7',''),
  ('basis','TEXT NOT NULL',''),('effective_from','DATE NOT NULL','')],
  extra=['UNIQUE (record_kind, effective_from)'])
ent('consent','clinical',[('consent_id','SERIAL','PK'),('patient_id','INT NOT NULL REFERENCES patient','FK'),
  ('appointment_id','INT REFERENCES appointment','FK'),
  ('consent_type',"TEXT NOT NULL CHECK (consent_type IN ('diagnosis','recording','sharing'))",''),
  ('purpose_code','TEXT NOT NULL REFERENCES processing_purpose','FK'),
  ('given_by_name','TEXT NOT NULL',''),('relationship',"TEXT NOT NULL CHECK (relationship IN ('self','guardian','agent'))",''),
  ('method',"TEXT NOT NULL CHECK (method IN ('e_signature','checkbox','verbal_recorded','paper_scanned'))",''),
  ('proof','TEXT NOT NULL',''),  # RD-006: the signature, the acknowledged text, or a reference to the recording/scan
  ('given_at','TIMESTAMPTZ NOT NULL',''),('withdrawn_at','TIMESTAMPTZ','')],
  extra=['CHECK (withdrawn_at IS NULL OR withdrawn_at >= given_at)'])
ent('diagnosis','clinical',[('diagnosis_id','SERIAL','PK'),('patient_id','INT NOT NULL REFERENCES patient','FK'),
  ('doctor_id','INT NOT NULL REFERENCES doctor','FK'),('appointment_id','INT REFERENCES appointment','FK'),
  ('modality',"TEXT NOT NULL CHECK (modality IN ('Offline','Remote','Hospital'))",''),('diagnosed_at','TIMESTAMPTZ NOT NULL',''),
  ('symptoms','TEXT',''),('icd10_code',"TEXT CHECK (icd10_code ~ '^[A-Z][0-9]{2}(\\.[0-9A-Z]{1,4})?$')",''),
  ('disease_name','TEXT NOT NULL',''),('summary','TEXT',''),('treatment','TEXT',''),
  ('status',"TEXT NOT NULL DEFAULT 'current' CHECK (status IN ('current','past'))",''),
  ('identity_check_method','TEXT NOT NULL',''),('record_hash','CHAR(64)',''),
  ('signature_type',"TEXT CHECK (signature_type IN ('doctor','institutional'))",''),
  ('doctor_signature','TEXT',''),('signed_at','TIMESTAMPTZ',''),
  ('is_human_trial','BOOLEAN NOT NULL DEFAULT false',''),('retention_until','DATE',''),
  ('created_at','TIMESTAMPTZ NOT NULL DEFAULT now()','')],
  extra=['CHECK (is_human_trial OR retention_until IS NOT NULL)',
         'CHECK ((signed_at IS NULL) = (signature_type IS NULL))'],
  graph=R('TREATED (aggregated)'))
ent('diagnosis_medication','clinical',[('medication_id','SERIAL','PK'),('diagnosis_id','INT NOT NULL REFERENCES diagnosis ON DELETE CASCADE','FK'),
  ('drug_name','TEXT NOT NULL',''),('dose','TEXT',''),('frequency','TEXT',''),('duration_days','INT','')])
ent('diagnosis_update','clinical',[('update_id','SERIAL','PK'),('diagnosis_id','INT NOT NULL REFERENCES diagnosis ON DELETE CASCADE','FK'),
  ('updated_by','INT NOT NULL REFERENCES app_user','FK'),('changed_at','TIMESTAMPTZ NOT NULL DEFAULT now()',''),
  ('previous_status','TEXT',''),('new_status','TEXT',''),('notes','TEXT','')], audit=True)
ent('evidence_file','clinical',[('evidence_id','SERIAL','PK'),('diagnosis_id','INT REFERENCES diagnosis ON DELETE CASCADE','FK'),
  ('appointment_id','INT REFERENCES appointment','FK'),('uploaded_by','INT NOT NULL REFERENCES app_user','FK'),
  ('file_type',"TEXT NOT NULL CHECK (file_type IN ('video','image'))",''),('storage_uri','TEXT NOT NULL',''),
  ('sha256','CHAR(64) NOT NULL',''),('size_bytes','BIGINT NOT NULL',''),('mime_type','TEXT',''),
  ('captured_at','TIMESTAMPTZ NOT NULL',''),('stored_at','TIMESTAMPTZ NOT NULL DEFAULT now()',''),
  ('encryption_key_id','TEXT NOT NULL',''),
  ('integrity_status',"TEXT NOT NULL DEFAULT 'ok' CHECK (integrity_status IN ('ok','mismatch','missing'))",''),
  ('last_verified_at','TIMESTAMPTZ',''),('retention_until','DATE',''),('deleted_at','TIMESTAMPTZ','')],
  extra=['CHECK (num_nonnulls(diagnosis_id, appointment_id) >= 1)'])
ent('access_log','clinical',[('log_id','BIGSERIAL','PK'),('user_id','INT REFERENCES app_user','FK'),
  ('diagnosis_id','INT','REF'),('evidence_id','INT','REF'),
  ('action',"TEXT NOT NULL CHECK (action IN ('view','edit','upload','download','copy','delete'))",''),
  ('outcome',"TEXT NOT NULL CHECK (outcome IN ('allowed','denied'))",''),
  ('purpose_code','TEXT REFERENCES processing_purpose','FK'),
  ('accessed_at','TIMESTAMPTZ NOT NULL DEFAULT now()',''),('ip_address','INET','')], audit=True)
ent('destruction_request','clinical',[('request_id','SERIAL','PK'),('diagnosis_id','INT','REF'),('evidence_id','INT','REF'),
  ('requested_by','INT NOT NULL REFERENCES app_user','FK'),('requested_at','TIMESTAMPTZ NOT NULL DEFAULT now()',''),
  ('status',"TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected','done'))",''),
  ('decided_by','INT REFERENCES app_user','FK'),('decided_at','TIMESTAMPTZ','')],
  extra=['CHECK (num_nonnulls(diagnosis_id, evidence_id) = 1)'])
ent('destruction_log','clinical',[('destruction_id','SERIAL','PK'),
  ('record_type',"TEXT NOT NULL CHECK (record_type IN ('diagnosis','evidence'))",''),('record_id','INT NOT NULL','REF'),
  ('file_sha256','CHAR(64)',''),('destroyed_at','TIMESTAMPTZ NOT NULL DEFAULT now()',''),
  ('approved_by','INT NOT NULL REFERENCES app_user','FK'),('method','TEXT NOT NULL','')], audit=True)

# ---------------------------------------------------------------- system
ent('auth_log','system',[('auth_log_id','BIGSERIAL','PK'),('username','TEXT NOT NULL',''),
  ('user_id','INT REFERENCES app_user','FK'),
  ('event',"TEXT NOT NULL CHECK (event IN ('login','logout','login_failed'))",''),
  ('ip_address','INET',''),('at','TIMESTAMPTZ NOT NULL DEFAULT now()','')], audit=True)
# SY-002: one row per issued bearer token (its JWT `jti`). A token is accepted only while its session
# is not revoked or expired and the user is active, so logout, deactivation and password resets
# end it before the JWT itself expires.
ent('auth_session','system',[('session_id','TEXT','PK'),('user_id','INT NOT NULL REFERENCES app_user','FK'),
  ('issued_at','TIMESTAMPTZ NOT NULL DEFAULT now()',''),('expires_at','TIMESTAMPTZ NOT NULL',''),
  ('ip_address','INET',''),('revoked_at','TIMESTAMPTZ','')],
  extra=['CHECK (expires_at > issued_at)'])
ent('backup_log','system',[('backup_id','SERIAL','PK'),('started_at','TIMESTAMPTZ NOT NULL',''),('finished_at','TIMESTAMPTZ',''),
  ('target_uri','TEXT NOT NULL',''),('size_bytes','BIGINT',''),('checksum','TEXT',''),
  ('status',"TEXT NOT NULL CHECK (status IN ('running','ok','failed'))",'')], audit=True)
ent('graph_sync_outbox','system',[('event_id','BIGSERIAL','PK'),('entity','TEXT NOT NULL',''),('entity_id','TEXT NOT NULL',''),
  ('op',"TEXT NOT NULL CHECK (op IN ('upsert','delete'))",''),
  ('status',"TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','done','failed'))",''),
  ('attempts','INT NOT NULL DEFAULT 0',''),('last_error','TEXT',''),
  ('created_at','TIMESTAMPTZ NOT NULL DEFAULT now()',''),('processed_at','TIMESTAMPTZ','')], audit=True)

# ---------------------------------------------------------------- relationships for the ER drawing
# (parent, child, label, child-side cardinality[, dashed]) dashed = logical REF link
RELS = [
 ('location','clinic','at','1'),('clinic','doctor','employs','0..*'),('area','doctor','practice area','0..*'),
 ('specialty','doctor','has','0..*'),('location','patrol_car','depot','0..*'),
 ('patient','patient_location','has','1..*'),('location','patient_location','','0..*'),
 ('doctor','app_user','login','0..1'),('crew_member','app_user','login','0..1'),('patient','app_user','login','0..1'),
 ('app_user','auth_log','','0..*'),('app_user','auth_session','','0..*'),
 ('doctor','doctor_availability','weekly pattern','0..*'),('doctor','doctor_slot','has','0..*'),
 ('patrol_car','doctor_availability','doctor rides in','0..*'),('patrol_car','doctor_slot','doctor rides in','0..*'),
 ('doctor','resource_unavailability','','0..*'),('patrol_car','resource_unavailability','','0..*'),
 ('crew_member','resource_unavailability','','0..*'),
 ('patrol_car','patrol_schedule','covers','0..*'),('area','patrol_schedule','','0..*'),
 ('patrol_car','car_crew_assignment','staffed by','0..*'),('crew_member','car_crew_assignment','','0..*'),
 ('patrol_car','car_equipment','carries','0..*'),('equipment','car_equipment','','0..*'),
 ('patient','care_request','submits','0..*'),('location','care_request','','0..*'),('specialty','care_request','','0..*'),
 ('care_request','appointment','booked as','0..1'),('doctor_slot','appointment','uses','0..1'),
 ('patient','appointment','books','0..*'),('doctor','appointment','attends','0..*'),
 ('patrol_car','appointment','visits','0..*'),('location','appointment','held at','0..*'),
 ('patient','emergency_alert','raises','0..*'),('location','emergency_alert','','0..*'),
 ('appointment','emergency_alert','resolved by','0..1'),('doctor','emergency_alert','attends','0..*'),
 ('emergency_alert','dispatch','proposals','0..*'),('patrol_car','dispatch','','0..*'),
 ('app_user','notification','receives','0..*'),('notification','email_outbox','emailed as','0..1'),('app_user','plan_change_log','approves','0..*'),
 ('patrol_car','route','drives','0..*'),('route','route_stop','ordered stops','1..*'),
 ('location','route_stop','','0..*'),('appointment','route_stop','serves','0..1'),('emergency_alert','route_stop','serves','0..1'),
 ('app_user','traffic_event','reports','0..*'),
 ('patient','diagnosis','history','0..*'),('doctor','diagnosis','makes','0..*'),('appointment','diagnosis','results in','0..1'),
 ('diagnosis','diagnosis_medication','prescribes','0..*'),
 ('diagnosis','diagnosis_update','status changes','0..*'),('app_user','diagnosis_update','by','0..*'),
 ('patient','consent','gives','0..*'),('appointment','consent','scoped to','0..*'),('processing_purpose','consent','purpose','0..*'),
 ('patient','notice_ack','acknowledges','0..*'),('privacy_notice','notice_ack','','0..*'),
 ('diagnosis','evidence_file','supported by','0..*'),('appointment','evidence_file','patient upload','0..*'),
 ('app_user','access_log','who','0..*'),('processing_purpose','access_log','','0..*'),
 ('diagnosis','access_log','','0..*',True),('evidence_file','access_log','','0..*',True),
 ('diagnosis','destruction_request','','0..1',True),('evidence_file','destruction_request','','0..1',True),
 ('app_user','destruction_log','approves','0..*'),
]

# ---------------------------------------------------------------- graph projection (Neo4j)
# label -> (source table, key property = PG primary key, properties copied from PG)
GNODES = {
 'Patient':       ('patient', 'patient_id', ['birth_year']),
 'Doctor':        ('doctor', 'doctor_id', ['full_name','specialty_code']),
 'Specialty':     ('specialty', 'specialty_code', ['name','required_equipment_type']),
 'Clinic':        ('clinic', 'clinic_id', ['name']),
 'Area':          ('area', 'area_id', ['area_name','area_type']),
 'Location':      ('location', 'location_id', ['location_type','point']),
 'PatrolCar':     ('patrol_car', 'patrol_car_id', ['plate_number','status']),
 'CrewMember':    ('crew_member', 'crew_member_id', ['role','status']),
 'Equipment':     ('equipment', 'equipment_id', ['name','equipment_type']),
 'TimeSlot':      ('doctor_slot', 'slot_id', ['starts_at','ends_at','slot_type','setting']),
 'Unavailability':('resource_unavailability', 'unavailability_id', ['starts_at','ends_at']),
 'Appointment':   ('appointment', 'appointment_id', ['scheduled_start','scheduled_end','modality','status','triage_level']),
 'EmergencyAlert':('emergency_alert', 'alert_id', ['urgency_level','status','reported_at']),
 'Route':         ('route', 'route_id', ['route_date','version','is_active','reason']),
 'TrafficEvent':  ('traffic_event', 'traffic_event_id', ['event_type','is_blocked','starts_at','ends_at']),
}
# (from, REL, to, source, properties)  source: table/column it comes from, or 'PostGIS' when computed spatially
GRELS = [
 ('Patient','LIVES_AT','Location','patient_location',['patient_location_id','is_primary','valid_from','valid_to']),
 ('Location','IN_AREA','Area','PostGIS: ST_Covers(area.geom, location.geom)',[]),
 ('Clinic','AT','Location','clinic.location_id',[]),
 ('Doctor','WORKS_AT','Clinic','doctor.clinic_id',[]),
 ('Doctor','HAS_SPECIALTY','Specialty','doctor.specialty_code',[]),
 ('Doctor','PRACTICES_IN','Area','doctor.practice_area_id',[]),
 ('Doctor','HAS_SLOT','TimeSlot','doctor_slot.doctor_id',[]),
 ('TimeSlot','IN_CAR','PatrolCar','doctor_slot.patrol_car_id',[]),
 ('Doctor','TREATED','Patient','diagnosis (aggregated: ids and dates only)',['first_at','last_at','count','diagnosis_ids']),
 ('Doctor','HAS_UNAVAILABILITY','Unavailability','resource_unavailability.doctor_id',[]),
 ('PatrolCar','HAS_UNAVAILABILITY','Unavailability','resource_unavailability.patrol_car_id',[]),
 ('CrewMember','HAS_UNAVAILABILITY','Unavailability','resource_unavailability.crew_member_id',[]),
 ('PatrolCar','BASED_AT','Location','patrol_car.depot_location_id',[]),
 ('PatrolCar','COVERS','Area','patrol_schedule',['patrol_schedule_id','day_of_week','start_time','end_time','coverage_type']),
 ('PatrolCar','STAFFED_BY','CrewMember','car_crew_assignment',['assignment_id','shift_start','shift_end']),
 ('PatrolCar','CARRIES','Equipment','car_equipment',['car_equipment_id','quantity','status','expiration_date']),
 ('Appointment','FOR','Patient','appointment.patient_id',[]),
 ('Appointment','WITH','Doctor','appointment.doctor_id',[]),
 ('Appointment','USES','TimeSlot','appointment.slot_id',[]),
 ('Appointment','SERVED_BY','PatrolCar','appointment.patrol_car_id',[]),
 ('Appointment','AT','Location','appointment.location_id',[]),
 ('EmergencyAlert','FOR','Patient','emergency_alert.patient_id',[]),
 ('EmergencyAlert','AT','Location','emergency_alert.location_id',[]),
 ('EmergencyAlert','ASSIGNED_TO','Doctor','emergency_alert.assigned_doctor_id',[]),
 ('EmergencyAlert','DISPATCHED','PatrolCar','dispatch',['dispatch_id','status','est_minutes']),
 ('Route','DRIVEN_BY','PatrolCar','route.patrol_car_id',[]),
 ('Route','STOP','Appointment','route_stop',['route_stop_id','stop_seq','eta']),
 ('Route','STOP','EmergencyAlert','route_stop',['route_stop_id','stop_seq','eta']),
 ('TrafficEvent','AFFECTS','Route','PostGIS: ST_Intersects(traffic_event.geom, route.geom)',[]),
]

# =============================================================== generators
order = ['specialty','area','location','clinic','patient','doctor','crew_member','equipment','patrol_car','app_user','auth_log','auth_session',
 'patient_location','doctor_availability','doctor_slot','resource_unavailability','patrol_schedule','car_crew_assignment',
 'car_equipment','care_request','appointment','emergency_alert','dispatch','notification','email_outbox','plan_change_log',
 'route','route_stop','traffic_event','tdx_section_map','live_edge_speed',
 'processing_purpose','privacy_notice','notice_ack','retention_rule','consent','diagnosis','diagnosis_medication',
 'diagnosis_update','evidence_file','access_log','destruction_request','destruction_log','backup_log','graph_sync_outbox']
assert set(order) == set(E), set(E) ^ set(order)

def pk_cols(n): return [c for c,t,k in E[n]['cols'] if 'PK' in k]

# ---- DDL
ddl = ['-- ADB final project schema v2 (PostgreSQL 16 + PostGIS + pgRouting)',
       '-- Generated by model.py; edit there and regenerate. PostgreSQL is the system of record;',
       '-- tables marked "-> Neo4j" are projected to the graph through graph_sync_outbox.',
       '-- Road network tables (ways, ways_vertices_pgr) are created by osm2pgrouting, not here.',
       'CREATE EXTENSION IF NOT EXISTS postgis;','CREATE EXTENSION IF NOT EXISTS pgrouting;',
       'CREATE EXTENSION IF NOT EXISTS btree_gist;  -- for EXCLUDE constraints on (id, time range)','']
for n in order:
    pks = pk_cols(n); lines = []
    for c,t,k in E[n]['cols']:
        if k == 'PK' and len(pks) == 1: t = t + ' PRIMARY KEY'
        if k == 'REF': t = t + '  -- logical reference, no FK (must survive deletion)'
        lines.append(f'  {c} {t}')
    if not E[n]['audit']: lines.append('  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()')
    if len(pks) > 1: lines.append(f'  PRIMARY KEY ({", ".join(pks)})')
    lines += ['  ' + x for x in E[n]['extra']]
    body = []
    for i, l in enumerate(lines):
        sep = ',' if i < len(lines) - 1 else ''
        if '  -- ' in l:
            code, cm = l.split('  -- ', 1); body.append(f'{code}{sep}  -- {cm}')
        else: body.append(l + sep)
    g = E[n]['graph']
    tag = f'  -- -> Neo4j {g[0]} :{g[1]}' if g else ''
    ddl.append(f'CREATE TABLE {n} ({tag}\n' + '\n'.join(body) + '\n);\n')

ddl.append('-- ---------------------------------------------------------------- indexes')
for n in order:
    for c,t,k in E[n]['cols']:
        if t.startswith('geometry'): ddl.append(f'CREATE INDEX ON {n} USING gist ({c});')
ddl += [
 'CREATE INDEX ON patient_location (patient_id) WHERE valid_to IS NULL;',
 'CREATE INDEX ON appointment (scheduled_start);',
 'CREATE INDEX ON email_outbox (status, email_id);',
 'CREATE INDEX ON appointment (patient_id);',
 'CREATE INDEX ON appointment (slot_id) WHERE slot_id IS NOT NULL;',
 'CREATE INDEX ON appointment (doctor_id, time_window, scheduled_start) WHERE time_window IS NOT NULL;',
 'CREATE INDEX ON doctor_slot (doctor_id, starts_at);',
 'CREATE INDEX ON diagnosis (patient_id, diagnosed_at);',
 'CREATE INDEX ON diagnosis (retention_until);',
 'CREATE INDEX ON evidence_file (diagnosis_id, captured_at);',
 'CREATE INDEX ON evidence_file (retention_until) WHERE deleted_at IS NULL;',
 'CREATE INDEX ON access_log (evidence_id, accessed_at);',
 'CREATE INDEX ON access_log (diagnosis_id, accessed_at);',
 'CREATE INDEX ON access_log (user_id, accessed_at);',
 'CREATE INDEX ON access_log (accessed_at);',
 'CREATE INDEX ON consent (patient_id, consent_type);',
 'CREATE INDEX ON graph_sync_outbox (status, event_id);',
 'CREATE INDEX ON auth_log (username, at);',
 'CREATE INDEX ON auth_session (user_id) WHERE revoked_at IS NULL;',
 'CREATE UNIQUE INDEX one_active_route_per_car_day ON route (patrol_car_id, route_date) WHERE is_active;',
 '']

# Team update 2026-12-20: time windows, window capacity and queue numbers (also in
# db/migrations/v2_time_windows.sql for databases that already exist).
TIME_WINDOW_SQL = '''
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
CREATE TRIGGER appointment_queue AFTER INSERT OR UPDATE OF slot_id, status ON appointment
  FOR EACH ROW EXECUTE FUNCTION renumber_window_queue();
'''

ddl.append('''-- ---------------------------------------------------------------- graph sync outbox (GFR-004)
-- One row per committed change to a projected table. The sync worker reads pending rows,
-- re-reads the current PostgreSQL row by its id, and MERGEs it into Neo4j.
CREATE OR REPLACE FUNCTION enqueue_graph_sync() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE pk TEXT := TG_ARGV[0]; rec RECORD;
BEGIN
  IF TG_OP = 'DELETE' THEN rec := OLD; ELSE rec := NEW; END IF;
  INSERT INTO graph_sync_outbox (entity, entity_id, op)
  VALUES (TG_TABLE_NAME, to_jsonb(rec) ->> pk, CASE TG_OP WHEN 'DELETE' THEN 'delete' ELSE 'upsert' END);
  RETURN NULL;
END $$;
''')
for n in order:
    if E[n]['graph']:
        pk = pk_cols(n)[0]
        ddl.append(f"CREATE TRIGGER {n}_graph_sync AFTER INSERT OR UPDATE OR DELETE ON {n} "
                   f"FOR EACH ROW EXECUTE FUNCTION enqueue_graph_sync('{pk}');")
ddl.append(TIME_WINDOW_SQL)
ddl.append('''
-- ---------------------------------------------------------------- retention (DM-001, DM-012)
CREATE OR REPLACE FUNCTION retention_date(kind TEXT, created DATE, birth DATE) RETURNS DATE LANGUAGE sql STABLE AS $$
  SELECT GREATEST(created + make_interval(years => r.min_years),
                  birth + make_interval(years => 18 + r.years_after_majority))::date
  FROM retention_rule r
  WHERE r.record_kind = kind AND r.effective_from <= created
  ORDER BY r.effective_from DESC LIMIT 1
$$;

CREATE OR REPLACE FUNCTION set_diagnosis_retention() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.is_human_trial THEN NEW.retention_until := NULL;
  ELSE NEW.retention_until := retention_date('diagnosis', NEW.diagnosed_at::date,
         (SELECT birth_date FROM patient WHERE patient_id = NEW.patient_id));
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER diagnosis_retention BEFORE INSERT OR UPDATE OF diagnosed_at, is_human_trial ON diagnosis
  FOR EACH ROW EXECUTE FUNCTION set_diagnosis_retention();

-- ---------------------------------------------------------------- deletion guard (DM-003)
CREATE OR REPLACE FUNCTION block_early_delete() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF OLD.retention_until IS NULL OR OLD.retention_until > current_date THEN
    RAISE EXCEPTION '% is under retention until %', TG_TABLE_NAME, coalesce(OLD.retention_until::text, 'forever');
  END IF;
  RETURN OLD;
END $$;
CREATE TRIGGER diagnosis_no_early_delete BEFORE DELETE ON diagnosis FOR EACH ROW EXECUTE FUNCTION block_early_delete();
CREATE TRIGGER evidence_no_early_delete BEFORE DELETE ON evidence_file FOR EACH ROW EXECUTE FUNCTION block_early_delete();

-- ---------------------------------------------------------------- evidence retention (DM-001, DM-012)
-- Each file follows the rule for its type (image/video), counted from when it was stored. The patient
-- comes from the diagnosis or, for a patient upload, the appointment. Evidence of a human-trial
-- diagnosis has no end date. SECURITY DEFINER: the application role cannot read is_human_trial.
CREATE OR REPLACE FUNCTION set_evidence_retention() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE pid INT; trial BOOLEAN;
BEGIN
  SELECT coalesce(d.patient_id, a.patient_id), coalesce(d.is_human_trial, false) INTO pid, trial
  FROM (SELECT 1) one
  LEFT JOIN diagnosis d ON d.diagnosis_id = NEW.diagnosis_id
  LEFT JOIN appointment a ON a.appointment_id = NEW.appointment_id;
  IF trial THEN NEW.retention_until := NULL;
  ELSE NEW.retention_until := retention_date(NEW.file_type, coalesce(NEW.stored_at, now())::date,
         (SELECT birth_date FROM patient WHERE patient_id = pid));
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER evidence_retention BEFORE INSERT OR UPDATE OF diagnosis_id, appointment_id, file_type ON evidence_file
  FOR EACH ROW EXECUTE FUNCTION set_evidence_retention();

-- ---------------------------------------------------------------- clinical access log (RD-001, RD-005, RD-007, RD-009)
-- The application role has no SELECT on clinical content (db/init/30_app_role.sql): diagnoses,
-- medications, status history and evidence metadata are read only through the functions below,
-- which log each record they return. Writes are logged by triggers. Both take the request context
-- that the backend sets per transaction with set_config(name, value, true):
--   app.user_id       the app_user acting (required for reads and status changes)
--   app.ip_address    where the request came from
--   app.purpose_code  the processing purpose (DM-006)
--   app.status_note   the note stored with a status change (RD-005)
CREATE OR REPLACE FUNCTION app_setting(name TEXT) RETURNS TEXT LANGUAGE sql STABLE AS $$
  SELECT nullif(current_setting('app.' || name, true), '')
$$;

CREATE OR REPLACE FUNCTION app_user_required() RETURNS INT LANGUAGE plpgsql STABLE AS $$
BEGIN
  IF app_setting('user_id') IS NULL THEN
    RAISE EXCEPTION 'app.user_id is not set: clinical records are read and changed only on behalf of a user (RD-009)'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN app_setting('user_id')::int;
END $$;

-- One access_log row. A repeat of the same user, record, action and outcome in the same transaction
-- (accessed_at = now() is the transaction start) is skipped, so a request logs each record once.
CREATE OR REPLACE FUNCTION append_access_log(p_action TEXT, p_outcome TEXT, p_diagnosis_id INT, p_evidence_id INT)
RETURNS VOID LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
  INSERT INTO access_log (user_id, diagnosis_id, evidence_id, action, outcome, purpose_code, ip_address)
  SELECT app_setting('user_id')::int, p_diagnosis_id, p_evidence_id, p_action, p_outcome,
         app_setting('purpose_code'), app_setting('ip_address')::inet
  WHERE NOT EXISTS (
    SELECT 1 FROM access_log l
    WHERE l.accessed_at = now() AND l.action = p_action AND l.outcome = p_outcome
      AND l.user_id IS NOT DISTINCT FROM app_setting('user_id')::int
      AND l.diagnosis_id IS NOT DISTINCT FROM p_diagnosis_id
      AND l.evidence_id IS NOT DISTINCT FROM p_evidence_id)
$$;

-- Denied attempts (RD-009). The backend commits this before answering 403.
CREATE OR REPLACE FUNCTION log_denied_access(p_action TEXT, p_diagnosis_id INT, p_evidence_id INT)
RETURNS VOID LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
  SELECT append_access_log(p_action, 'denied', p_diagnosis_id, p_evidence_id)
$$;

-- RD-001 / RD-007: a patient's diagnoses (or one diagnosis) in time order, optionally of one service
-- (Hospital, Offline, Remote; Remote alone is the course spec query), with doctor and medication.
-- Each returned diagnosis is logged as a 'view' in the same statement.
CREATE OR REPLACE FUNCTION read_diagnoses(p_patient_id INT, p_diagnosis_id INT DEFAULT NULL,
                                          p_modality TEXT DEFAULT NULL, p_status TEXT DEFAULT NULL)
RETURNS TABLE (diagnosis_id INT, patient_id INT, doctor_id INT, doctor_name TEXT, specialty_code TEXT,
               appointment_id INT, modality TEXT, diagnosed_at TIMESTAMPTZ, identity_check_method TEXT,
               symptoms TEXT, icd10_code TEXT, disease_name TEXT, summary TEXT, treatment TEXT, medications JSONB,
               status TEXT, signature_type TEXT, signed_at TIMESTAMPTZ, is_human_trial BOOLEAN,
               retention_until DATE, created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ)
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
  WITH r AS (
    SELECT d.diagnosis_id, d.patient_id, d.doctor_id, doc.full_name, doc.specialty_code, d.appointment_id,
           d.modality, d.diagnosed_at, d.identity_check_method, d.symptoms, d.icd10_code, d.disease_name,
           d.summary, d.treatment,
           coalesce((SELECT jsonb_agg(jsonb_build_object('medication_id', m.medication_id, 'drug_name', m.drug_name,
                                        'dose', m.dose, 'frequency', m.frequency, 'duration_days', m.duration_days)
                                      ORDER BY m.medication_id)
                     FROM diagnosis_medication m WHERE m.diagnosis_id = d.diagnosis_id), '[]'::jsonb),
           d.status, d.signature_type, d.signed_at, d.is_human_trial, d.retention_until, d.created_at, d.updated_at
    FROM diagnosis d JOIN doctor doc ON doc.doctor_id = d.doctor_id
    WHERE (p_patient_id IS NOT NULL OR p_diagnosis_id IS NOT NULL)
      AND (p_patient_id IS NULL OR d.patient_id = p_patient_id)
      AND (p_diagnosis_id IS NULL OR d.diagnosis_id = p_diagnosis_id)
      AND (p_modality IS NULL OR d.modality = p_modality)
      AND (p_status IS NULL OR d.status = p_status)
  ), logged AS (
    INSERT INTO access_log (user_id, diagnosis_id, action, outcome, purpose_code, ip_address)
    SELECT app_user_required(), r.diagnosis_id, 'view', 'allowed', app_setting('purpose_code'),
           app_setting('ip_address')::inet
    FROM r
    WHERE NOT EXISTS (SELECT 1 FROM access_log l
                      WHERE l.accessed_at = now() AND l.diagnosis_id = r.diagnosis_id AND l.evidence_id IS NULL
                        AND l.action = 'view' AND l.outcome = 'allowed' AND l.user_id = app_user_required())
  )
  SELECT * FROM r ORDER BY r.diagnosed_at, r.diagnosis_id
$$;

-- RD-001 / RD-003 / RD-008: evidence metadata (never the storage path or key), each file logged as a 'view'.
CREATE OR REPLACE FUNCTION read_evidence_files(p_diagnosis_ids INT[] DEFAULT NULL, p_appointment_id INT DEFAULT NULL,
                                               p_evidence_id INT DEFAULT NULL)
RETURNS TABLE (evidence_id INT, diagnosis_id INT, appointment_id INT, uploaded_by INT, file_type TEXT,
               mime_type TEXT, size_bytes BIGINT, sha256 TEXT, captured_at TIMESTAMPTZ, stored_at TIMESTAMPTZ,
               integrity_status TEXT, last_verified_at TIMESTAMPTZ, retention_until DATE, deleted BOOLEAN)
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
  WITH r AS (
    SELECT e.evidence_id, e.diagnosis_id, e.appointment_id, e.uploaded_by, e.file_type, e.mime_type, e.size_bytes,
           e.sha256::text, e.captured_at, e.stored_at, e.integrity_status, e.last_verified_at, e.retention_until,
           e.deleted_at IS NOT NULL
    FROM evidence_file e
    WHERE num_nonnulls(p_diagnosis_ids, p_appointment_id, p_evidence_id) > 0
      AND (p_diagnosis_ids IS NULL OR e.diagnosis_id = ANY (p_diagnosis_ids))
      AND (p_appointment_id IS NULL OR e.appointment_id = p_appointment_id)
      AND (p_evidence_id IS NULL OR e.evidence_id = p_evidence_id)
  ), logged AS (
    INSERT INTO access_log (user_id, diagnosis_id, evidence_id, action, outcome, purpose_code, ip_address)
    SELECT app_user_required(), r.diagnosis_id, r.evidence_id, 'view', 'allowed', app_setting('purpose_code'),
           app_setting('ip_address')::inet
    FROM r
    WHERE NOT EXISTS (SELECT 1 FROM access_log l
                      WHERE l.accessed_at = now() AND l.evidence_id = r.evidence_id
                        AND l.action = 'view' AND l.outcome = 'allowed' AND l.user_id = app_user_required())
  )
  SELECT * FROM r ORDER BY r.captured_at, r.evidence_id
$$;

-- RD-009 / DM-011: where a file is stored and which key encrypts it; every call is logged as a 'download'.
CREATE OR REPLACE FUNCTION open_evidence_file(p_evidence_id INT)
RETURNS TABLE (evidence_id INT, diagnosis_id INT, storage_uri TEXT, encryption_key_id TEXT, sha256 TEXT,
               mime_type TEXT, file_type TEXT)
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
  WITH r AS (
    SELECT e.evidence_id, e.diagnosis_id, e.storage_uri, e.encryption_key_id, e.sha256::text, e.mime_type, e.file_type
    FROM evidence_file e WHERE e.evidence_id = p_evidence_id AND e.deleted_at IS NULL
  ), logged AS (
    INSERT INTO access_log (user_id, diagnosis_id, evidence_id, action, outcome, purpose_code, ip_address)
    SELECT app_user_required(), r.diagnosis_id, r.evidence_id, 'download', 'allowed', app_setting('purpose_code'),
           app_setting('ip_address')::inet
    FROM r
  )
  SELECT * FROM r
$$;

-- DM-005: sign a diagnosis. The record hash covers the clinical columns, which the application role
-- may not read, so it is computed here (in UTC, so the same record always gives the same hash). The
-- update is logged as an 'edit' by the diagnosis_access_log trigger, on behalf of app.user_id.
CREATE OR REPLACE FUNCTION sign_diagnosis(p_diagnosis_id INT, p_signature_type TEXT, p_signature TEXT)
RETURNS TABLE (diagnosis_id INT, record_hash TEXT, signature_type TEXT, signed_at TIMESTAMPTZ)
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp SET timezone = 'UTC' AS $$
  UPDATE diagnosis d
  SET record_hash = encode(sha256(convert_to(concat_ws('|', d.diagnosis_id, d.patient_id, d.doctor_id,
        d.appointment_id, d.modality, d.diagnosed_at, d.symptoms, d.icd10_code, d.disease_name, d.summary,
        d.treatment, d.status, d.identity_check_method), 'UTF8')), 'hex'),
      signature_type = p_signature_type, doctor_signature = p_signature, signed_at = now(), updated_at = now()
  WHERE d.diagnosis_id = p_diagnosis_id AND app_user_required() IS NOT NULL
  RETURNING d.diagnosis_id, d.record_hash::text, d.signature_type, d.signed_at
$$;

-- DM-004 / DM-010: where evidence files are stored, for the integrity check and for destruction only.
-- They serve no content, so nothing is logged; downloads go through open_evidence_file, which logs them.
CREATE OR REPLACE FUNCTION evidence_storage(p_evidence_ids INT[])
RETURNS TABLE (evidence_id INT, storage_uri TEXT, encryption_key_id TEXT, sha256 TEXT)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
  SELECT e.evidence_id, e.storage_uri, e.encryption_key_id, e.sha256::text
  FROM evidence_file e WHERE e.evidence_id = ANY (p_evidence_ids)
$$;

-- RD-005: the status history of a diagnosis, logged as a 'view' of the diagnosis.
CREATE OR REPLACE FUNCTION read_status_changes(p_diagnosis_id INT) RETURNS SETOF diagnosis_update
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
  IF EXISTS (SELECT 1 FROM diagnosis d WHERE d.diagnosis_id = p_diagnosis_id) THEN
    PERFORM app_user_required();
    PERFORM append_access_log('view', 'allowed', p_diagnosis_id, NULL);
  END IF;
  RETURN QUERY SELECT u.* FROM diagnosis_update u WHERE u.diagnosis_id = p_diagnosis_id
               ORDER BY u.changed_at, u.update_id;
END $$;

-- RD-002: replace the medication list. The application cannot write diagnosis_medication directly;
-- touching diagnosis.updated_at logs the change as an edit of the diagnosis. Signed records are final (DM-005).
CREATE OR REPLACE FUNCTION set_diagnosis_medications(p_diagnosis_id INT, p_medications JSONB)
RETURNS VOID LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
  PERFORM app_user_required();
  IF NOT EXISTS (SELECT 1 FROM diagnosis d WHERE d.diagnosis_id = p_diagnosis_id) THEN
    RAISE EXCEPTION 'diagnosis % does not exist', p_diagnosis_id USING ERRCODE = 'no_data_found';
  END IF;
  IF EXISTS (SELECT 1 FROM diagnosis d WHERE d.diagnosis_id = p_diagnosis_id AND d.signed_at IS NOT NULL) THEN
    RAISE EXCEPTION 'diagnosis % is signed and cannot be changed', p_diagnosis_id USING ERRCODE = 'check_violation';
  END IF;
  DELETE FROM diagnosis_medication m WHERE m.diagnosis_id = p_diagnosis_id;
  INSERT INTO diagnosis_medication (diagnosis_id, drug_name, dose, frequency, duration_days)
  SELECT p_diagnosis_id, x.drug_name, x.dose, x.frequency, x.duration_days
  FROM jsonb_to_recordset(coalesce(p_medications, '[]'::jsonb))
       AS x(drug_name TEXT, dose TEXT, frequency TEXT, duration_days INT);
  UPDATE diagnosis d SET updated_at = now() WHERE d.diagnosis_id = p_diagnosis_id;
END $$;

-- RD-009: every change to a diagnosis or evidence file is logged, whoever makes it.
CREATE OR REPLACE FUNCTION log_diagnosis_change() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN PERFORM append_access_log('delete', 'allowed', OLD.diagnosis_id, NULL);
  ELSE PERFORM append_access_log('edit', 'allowed', NEW.diagnosis_id, NULL);
  END IF;
  RETURN NULL;
END $$;
CREATE TRIGGER diagnosis_access_log AFTER INSERT OR UPDATE OR DELETE ON diagnosis
  FOR EACH ROW EXECUTE FUNCTION log_diagnosis_change();

-- Uploads, edits and deletions (including the soft delete) of evidence files. Integrity checks
-- (integrity_status, last_verified_at) are not edits and are not logged.
CREATE OR REPLACE FUNCTION log_evidence_change() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    PERFORM append_access_log('upload', 'allowed', NEW.diagnosis_id, NEW.evidence_id);
  ELSIF TG_OP = 'DELETE' THEN
    PERFORM append_access_log('delete', 'allowed', OLD.diagnosis_id, OLD.evidence_id);
  ELSIF OLD.deleted_at IS NULL AND NEW.deleted_at IS NOT NULL THEN
    PERFORM append_access_log('delete', 'allowed', NEW.diagnosis_id, NEW.evidence_id);
  ELSIF to_jsonb(OLD) - '{integrity_status,last_verified_at,updated_at}'::text[]
        IS DISTINCT FROM to_jsonb(NEW) - '{integrity_status,last_verified_at,updated_at}'::text[] THEN
    PERFORM append_access_log('edit', 'allowed', NEW.diagnosis_id, NEW.evidence_id);
  END IF;
  RETURN NULL;
END $$;
CREATE TRIGGER evidence_access_log AFTER INSERT OR UPDATE OR DELETE ON evidence_file
  FOR EACH ROW EXECUTE FUNCTION log_evidence_change();

-- RD-005: every status change leaves a diagnosis_update row in the same transaction.
CREATE OR REPLACE FUNCTION record_status_change() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
  INSERT INTO diagnosis_update (diagnosis_id, updated_by, previous_status, new_status, notes)
  VALUES (NEW.diagnosis_id, app_user_required(), OLD.status, NEW.status, app_setting('status_note'));
  RETURN NULL;
END $$;
CREATE TRIGGER diagnosis_status_history AFTER UPDATE OF status ON diagnosis
  FOR EACH ROW WHEN (OLD.status IS DISTINCT FROM NEW.status) EXECUTE FUNCTION record_status_change();

-- DM-007: the newest active consent of a type for a patient, scoped to the appointment or standing
-- (appointment_id NULL). Returns the consent_id, or NULL when there is none.
CREATE OR REPLACE FUNCTION has_consent(p_patient_id INT, p_appointment_id INT, p_consent_type TEXT)
RETURNS INT LANGUAGE sql STABLE AS $$
  SELECT c.consent_id FROM consent c
  WHERE c.patient_id = p_patient_id AND c.consent_type = p_consent_type
    AND c.withdrawn_at IS NULL AND c.given_at <= now()
    AND (c.appointment_id IS NULL OR c.appointment_id = p_appointment_id)
  ORDER BY c.given_at DESC, c.consent_id DESC
  LIMIT 1
$$;

-- Only the application role may call the logged functions (granted in db/init/30_app_role.sql).
REVOKE EXECUTE ON FUNCTION append_access_log(TEXT, TEXT, INT, INT), log_denied_access(TEXT, INT, INT),
  read_diagnoses(INT, INT, TEXT, TEXT), read_evidence_files(INT[], INT, INT), open_evidence_file(INT),
  read_status_changes(INT), set_diagnosis_medications(INT, JSONB), sign_diagnosis(INT, TEXT, TEXT),
  evidence_storage(INT[]) FROM PUBLIC;
''')
open(os.path.join(OUT, 'schema_tables.sql'), 'w').write('\n'.join(ddl))

# ---- ER diagram (DOT)
def esc(s): return s.replace('&','&amp;').replace('<','&lt;').replace('>','&gt;')
def short_type(t):
    tt = t.split(' ')[0]
    if t.startswith('TEXT') and 'CHECK' in t and 'IN (' in t:
        inside = t[t.index('IN (')+4:t.rindex(')')-1]
        return 'TEXT {' + inside.replace("'",'').replace(' ','') + '}'
    return tt
dot = ['digraph ER {',
 'graph [rankdir=LR, splines=polyline, nodesep=0.45, ranksep=1.4, fontname="Helvetica", fontsize=24, pad=0.4, newrank=true,',
 f' label="Home-care system ER model v2 ({len(E)} tables, PostgreSQL/PostGIS = system of record)\\n'
 f'Thick green border = also projected to Neo4j (see header)   PK/FK = keys   REF = logical id, no FK   dashed edge = REF link", labelloc=t];',
 'node [shape=plain, fontname="Helvetica", fontsize=11];',
 'edge [color="#607D8B", fontname="Helvetica", fontsize=9, arrowsize=0.7];']
for g,(lab,col) in GROUPS.items():
    dot.append(f'subgraph cluster_{g} {{ label="{lab}"; style="rounded"; color="#9E9E9E"; fontsize=18;')
    for n in order:
        if E[n]['group'] != g: continue
        gr = E[n]['graph']
        border = f' border="3" color="{GRAPH_BORDER}"' if gr else ' border="0"'
        head = f'<b>{n.upper()}</b>' + (f'<br/><font point-size="9" color="{GRAPH_BORDER}">Neo4j {gr[0]} :{esc(gr[1])}</font>' if gr else '')
        rows = [f'<tr><td bgcolor="{col}" colspan="2">{head}</td></tr>']
        for c,t,k in E[n]['cols']:
            kk = f'<b>{k}</b>' if k else ''
            name = f'<u>{esc(c)}</u>' if 'PK' in k else esc(c)
            rows.append(f'<tr><td align="left">{kk} {name}</td><td align="left"><font color="#757575">{esc(short_type(t))}</font></td></tr>')
        dot.append(f'{n} [label=<<table{border} cellborder="1" cellspacing="0" cellpadding="3">{"".join(rows)}</table>>];')
    dot.append('}')
for r in RELS:
    p,c,l,card = r[:4]; dashed = len(r) > 4 and r[4]
    st = ', style=dashed' if dashed else ''
    dot.append(f'{p} -> {c} [xlabel="{l}", headlabel="{card}", taillabel="1", labeldistance=1.6{st}];')
dot.append('}')
open(os.path.join(OUT, 'er_diagram.dot'), 'w').write('\n'.join(dot))

# ---- Neo4j schema (Cypher)
cy = ['// Neo4j graph schema v2, generated by model.py.',
      '// The graph is a read-only projection of PostgreSQL. Each node keeps the PostgreSQL primary key',
      '// under the same property name (e.g. :Patient {patient_id}), which is the cross-database link.',
      '// No clinical content (diagnoses, evidence, consent) and no patient names are stored here.','']
for lab,(tbl,key,props) in GNODES.items():
    cy.append(f'CREATE CONSTRAINT {lab.lower()}_key IF NOT EXISTS FOR (n:{lab}) REQUIRE n.{key} IS UNIQUE;')
cy += ['', 'CREATE INDEX timeslot_start IF NOT EXISTS FOR (s:TimeSlot) ON (s.starts_at);',
       'CREATE INDEX appointment_start IF NOT EXISTS FOR (a:Appointment) ON (a.scheduled_start);',
       'CREATE CONSTRAINT patrol_schedule_edge_key IF NOT EXISTS FOR ()-[r:COVERS]->() REQUIRE r.patrol_schedule_id IS UNIQUE;', '',
       '// ---- node and relationship catalogue (for reference; the sync worker creates them)']
for lab,(tbl,key,props) in GNODES.items():
    cy.append(f'// (:{lab} {{{key}, {", ".join(props)}}})   <- {tbl}')
for a,rel,b,src,props in GRELS:
    pr = f' {{{", ".join(props)}}}' if props else ''
    cy.append(f'// (:{a})-[:{rel}{pr}]->(:{b})   <- {src}')
cy.append('''
// ---- sync worker pattern: idempotent upsert keyed on the PostgreSQL id (GFR-003)
// MERGE (p:Patient {patient_id: $patient_id}) SET p.birth_year = $birth_year, p.synced_at = datetime();
// MATCH (p:Patient {patient_id: $patient_id}), (l:Location {location_id: $location_id})
// MERGE (p)-[r:LIVES_AT {patient_location_id: $patient_location_id}]->(l)
//   SET r.is_primary = $is_primary, r.valid_from = $valid_from, r.valid_to = $valid_to;

// ---- GFR-010: all options for a new request, with alternatives (sketch)
// params: $patient_id, $from, $to (requested window), $specialty, $modality, $alt_days (e.g. 3)
// MATCH (p:Patient {patient_id: $patient_id})-[lv:LIVES_AT]->(:Location)-[:IN_AREA]->(a:Area)
// WHERE lv.valid_to IS NULL AND lv.is_primary
// MATCH (d:Doctor)-[:PRACTICES_IN]->(a), (d)-[:HAS_SPECIALTY]->(sp:Specialty {specialty_code: $specialty})
// MATCH (d)-[:HAS_SLOT]->(s:TimeSlot)
// WHERE s.starts_at >= $from - duration({days: $alt_days}) AND s.ends_at <= $to + duration({days: $alt_days})
//   AND NOT EXISTS { MATCH (s)<-[:USES]-(x:Appointment) WHERE x.status IN ['requested','confirmed'] }
//   AND NOT EXISTS { MATCH (d)-[:HAS_UNAVAILABILITY]->(u) WHERE u.starts_at < s.ends_at AND u.ends_at > s.starts_at }
// OPTIONAL MATCH (car:PatrolCar)-[cv:COVERS]->(a)
// WHERE $modality = 'Offline' AND cv.day_of_week = s.starts_at.dayOfWeek % 7
//   AND cv.start_time <= time(s.starts_at) AND cv.end_time >= time(s.ends_at)
//   AND (sp.required_equipment_type IS NULL
//        OR EXISTS { MATCH (car)-[:CARRIES]->(:Equipment {equipment_type: sp.required_equipment_type}) })
//   AND EXISTS { MATCH (car)-[st:STAFFED_BY]->() WHERE st.shift_start <= s.starts_at AND st.shift_end >= s.ends_at }
//   AND NOT EXISTS { MATCH (car)<-[:SERVED_BY]-(x:Appointment) WHERE x.status IN ['requested','confirmed']
//                    AND x.scheduled_start < s.ends_at AND x.scheduled_end > s.starts_at }
//   AND NOT EXISTS { MATCH (car)-[:HAS_UNAVAILABILITY]->(u) WHERE u.starts_at < s.ends_at AND u.ends_at > s.starts_at }
// WITH p, d, s, car, (s.starts_at >= $from AND s.ends_at <= $to) AS as_requested
// WHERE $modality = 'Remote' OR car IS NOT NULL
// RETURN d.doctor_id, d.full_name, s.slot_id, s.starts_at, car.patrol_car_id,
//        CASE WHEN as_requested THEN 'as requested' ELSE 'alternative' END AS option_kind,
//        EXISTS { (d)-[:TREATED]->(p) } AS previous_doctor
// ORDER BY as_requested DESC, previous_doctor DESC, s.starts_at
// LIMIT 50;

// ---- GFR-012: explore around a record, 2 hops, max 50 nodes
// MATCH path = (n:Patient {patient_id: $id})-[*1..2]-(m) RETURN path LIMIT 50;
''')
open(os.path.join(OUT, 'graph_schema.cypher'), 'w').write('\n'.join(cy))

# ---- graph model diagram
gd = ['digraph G {','graph [rankdir=LR, fontname="Helvetica", fontsize=20, pad=0.4, nodesep=0.5, ranksep=1.2,',
      ' label="Neo4j graph model v2 (projection of PostgreSQL; key property = PostgreSQL primary key)\\n'
      'dashed edge = computed in PostGIS during sync", labelloc=t];',
      'node [shape=box, style="rounded,filled", fillcolor="#E8F5E9", color="#2E7D32", fontname="Helvetica", fontsize=12];',
      'edge [fontname="Helvetica", fontsize=10, color="#546E7A"];']
for lab,(tbl,key,props) in GNODES.items():
    gd.append(f'{lab} [label=<<b>:{lab}</b><br/><font point-size="10">{key}</font><br/><font point-size="9" color="#616161">{", ".join(props)}</font>>];')
for a,rel,b,src,props in GRELS:
    st = ', style=dashed' if src.startswith('PostGIS') else ''
    gd.append(f'{a} -> {b} [label="{rel}"{st}];')
gd.append('}')
open(os.path.join(OUT, 'graph_model.dot'), 'w').write('\n'.join(gd))

# ---- cross-database mapping table (markdown)
md = ['| PostgreSQL source | Shared ID (PG primary key = Neo4j key property) | In Neo4j as |','| --- | --- | --- |']
for lab,(tbl,key,props) in GNODES.items():
    md.append(f'| `{tbl}` | `{key}` | node `:{lab}` |')
for a,rel,b,src,props in GRELS:
    keys = f'`{props[0]}`' if props and props[0].endswith('_id') else 'endpoint ids'
    md.append(f'| `{src}` | {keys} | `(:{a})-[:{rel}]->(:{b})` |')
open(os.path.join(OUT, 'cross_db_mapping.md'), 'w').write('\n'.join(md) + '\n')
print('ok', len(E), 'tables,', len(RELS), 'ER links,', len(GNODES), 'graph labels,', len(GRELS), 'graph relationships')

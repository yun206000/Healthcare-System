"""Load SYNTHETIC demo data into PostgreSQL, then wait for the outbox to sync it to Neo4j (SY-005).

    docker compose --profile seed run --rm seed                        # seed 42, demo day = next weekday
    docker compose --profile seed run --rm seed --seed 7 --demo-date 2026-12-08
    docker compose --profile seed run --rm seed --plan                 # list the steps, change nothing
    docker compose --profile seed run --rm seed --check                # report what the loaded data covers

Runs in the `seed` Compose service against POSTGRES_URI, which must be the database owner: historic
records need historic timestamps (a diagnosis and its evidence stored 7 years ago) that the API's
role may not set. Clinical rows are still written on behalf of the doctor or patient concerned
(`app.user_id`), so the access log and the status history record who did what. Everything is
loaded in one transaction; if any step fails nothing is kept (encrypted evidence files written so
far are deleted). Loads only an empty database with this branch's schema: it refuses one that
already has patients or accounts and never changes existing data; pass --check to inspect.

SYNTHETIC DATA ONLY. Never load real patients, real national IDs, real addresses of people, or
real images or videos of people (course spec section 3). Names and phone numbers come from Faker
(seeded, so every teammate gets the same dataset); e-mail addresses use example.org; addresses
are invented house numbers on real Hsinchu street names, and each home is a random point inside
its patrol area; the images are generated colour bars and the videos are ffmpeg test patterns
(scripts/sample_media). National ID hashes are left empty.

What the data covers (SY-005 and the demo queries); `--check` verifies each item:
* reference data: specialties with required equipment types (the retention rules, processing
  purposes and privacy notice v1 come from db/init/20_reference_data.sql);
* four patrol areas and three practice areas in Hsinchu City, with the hospital (one, where all
  doctors work), depots and homes;
* 40 patients across the areas, including minors with guardians, elderly patients and one who moved;
* 10 doctors with weekly hours in the two booking windows (morning 08:30-12:00, afternoon 13:30-17:00;
  one slot per window, 30-minute slots for on-call hours) for the next 14 days; 5 patrol cars with
  crew shifts and equipment (one broken, one expired);
* overlapping patrol schedules (East, 12:00-16:00), uncovered areas and times on the demo day
  (SD-006), and unavailable doctor, car and nurse windows that conflict with bookings (GFR-009);
* the three services (FR v4): home visits on the demo day in every patrol area (SD-003 routing),
  hospital appointments, and remote appointments, each with a video-call link (PAT-002); open care
  requests whose preferred doctor, car or area is not available (GFR-007 ... GFR-010);
* diagnoses of all three services (RD-001) with medications and status history, some about 7 years old so DM-002 lists records
  expiring within 30 days, two past their retention date (DM-003, DM-004), records of minors,
  unsigned records older than 24 hours (DM-005) and a human-trial record (DM-001);
* consents: a telemedicine consent before every remote diagnosis (hospital and home visits rely on
  the hospital's normal consent), recording consents, and a withdrawn recording consent (DM-007);
* image and video evidence with SHA-256 hashes, encrypted in the evidence store, including
  patient uploads for an upcoming remote appointment (RD-008).
"""

import argparse
import io
import os
import random
import secrets
import string
import struct
import sys
import time as clock
import zlib
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from faker import Faker  # noqa: E402
from sqlalchemy import Engine, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.core.config import Settings, get_settings  # noqa: E402
from app.core.database import create_db_engine  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.core.storage import EvidenceStore  # noqa: E402
from app.core.timeutils import postgres_day_of_week  # noqa: E402
from app.core.timewindows import window_at, window_bounds  # noqa: E402

SAMPLE_MEDIA = Path(__file__).resolve().parent / "sample_media"
WEEKDAYS = (1, 2, 3, 4, 5)  # PostgreSQL DOW: 0 = Sunday
SLOT_MINUTES = 30
SLOT_DAYS = 14
VISIT = timedelta(minutes=30)

# ---------------------------------------------------------------- the city (Hsinchu, WGS 84)
# key: (name, district for addresses, envelope (west, south, east, north), required coverage, streets, patients)
PATROL_AREAS: dict[str, tuple[str, str, tuple[float, float, float, float], tuple[str, str], list[str], int]] = {
    "north": ("North 北區", "北區", (120.930, 24.795, 120.975, 24.840), ("08:00", "20:00"),
              ["北大路", "中正路", "西大路", "中華路二段", "經國路一段", "湳雅街", "武陵路", "東大路二段"], 11),
    "east": ("East 東區", "東區", (120.975, 24.770, 121.005, 24.815), ("08:00", "20:00"),
             ["光復路一段", "建功一路", "東門街", "林森路", "民族路", "東大路一段", "學府路", "食品路"], 13),
    "xiangshan": ("Xiangshan 香山", "香山區", (120.915, 24.745, 120.975, 24.795), ("08:00", "20:00"),
                  ["中華路五段", "牛埔路", "五福路", "大庄路", "經國路三段", "元培街"], 10),
    "science_park": ("Science Park 科學園區", "東區", (121.005, 24.765, 121.030, 24.795), ("08:00", "18:00"),
                     ["園區二路", "力行路", "研發二路", "新安路", "工業東九路", "關新路"], 5),
}
# key: (name, envelope, patrol areas inside it)
PRACTICE_AREAS: dict[str, tuple[str, tuple[float, float, float, float], set[str]]] = {
    "citywide": ("Hsinchu City (citywide practice)", (120.915, 24.745, 121.030, 24.840), set(PATROL_AREAS)),
    "east_side": ("East side practice (East, Science Park)", (120.975, 24.765, 121.030, 24.815), {"east", "science_park"}),
    "west_side": ("West side practice (North, Xiangshan)", (120.915, 24.745, 120.975, 24.840), {"north", "xiangshan"}),
}
# FR v4: one hospital; every doctor works there. Hospital appointments take place at it (no car).
HOSPITAL = ("east", "新竹居家醫療醫院 Hsinchu Home Care Hospital")
DEPOTS = {"east": "東區車輛基地", "north": "西區車輛基地"}

SPECIALTIES = [  # code, name, required equipment type
    ("GEN", "General 一般科", None),
    ("IM", "Internal medicine 內科", "bp_monitor"),
    ("PED", "Pediatrics 小兒科", "pediatric_kit"),
    ("GER", "Geriatrics 老年醫學科", "bp_monitor"),
    ("CARD", "Cardiology 心臟內科", "ecg"),
    ("REHAB", "Rehabilitation 復健科", None),
]
EQUIPMENT_NAMES = {
    "ecg": "12-lead ECG monitor", "bp_monitor": "Blood pressure monitor", "pediatric_kit": "Pediatric kit",
    "oxygen": "Oxygen cylinder", "aed": "Defibrillator (AED)", "wound_care": "Wound care kit",
}
# Team update 2026-12-20: regular hours are the two booking windows, the same for every doctor.
FULL_DAY = [("08:30", "12:00", "regular"), ("13:30", "17:00", "regular")]
# specialty, practice area (home visits), weekly availability: [(days, start, end, slot type)]
DOCTORS: list[tuple[str, str, list[tuple[tuple[int, ...], str, str, str]]]] = [
    ("GEN", "east_side", [(WEEKDAYS, *slot) for slot in FULL_DAY]),
    ("IM", "east_side", [(WEEKDAYS, *slot) for slot in FULL_DAY]),
    ("PED", "citywide", [((1, 3, 5), *slot) for slot in FULL_DAY]),
    ("GER", "west_side", [(WEEKDAYS, *slot) for slot in FULL_DAY]),
    ("CARD", "citywide", [(WEEKDAYS, *FULL_DAY[0]), (WEEKDAYS, "18:00", "20:00", "emergency")]),
    ("GEN", "west_side", [(WEEKDAYS, *slot) for slot in FULL_DAY]),
    ("REHAB", "citywide", [((2, 4), *slot) for slot in FULL_DAY]),
    ("IM", "west_side", [(WEEKDAYS, *slot) for slot in FULL_DAY]),
    ("PED", "east_side", [(WEEKDAYS, *FULL_DAY[0])]),
    ("GER", "citywide", [(WEEKDAYS, *FULL_DAY[1])]),
]
# RD-004 (FR v4): in person at the hospital or the home visit; an ID document on the video call.
IDENTITY_CHECKS = {
    "Hospital": "NHI card checked in person at the hospital",
    "Offline": "NHI card checked in person at the home visit",
    "Remote": "ID document shown on the video call",
}
# plate, depot, equipment {type: status}
CARS: list[tuple[str, str, dict[str, str]]] = [
    ("SYN-1001", "east", {"ecg": "ok", "bp_monitor": "ok", "oxygen": "ok", "aed": "ok"}),
    ("SYN-1002", "east", {"ecg": "broken", "bp_monitor": "ok", "pediatric_kit": "ok", "oxygen": "ok"}),
    ("SYN-2001", "north", {"ecg": "ok", "bp_monitor": "ok", "pediatric_kit": "ok", "wound_care": "ok"}),
    ("SYN-2002", "north", {"bp_monitor": "ok", "oxygen": "ok", "aed": "ok", "pediatric_kit": "expired"}),
    ("SYN-3001", "east", {"ecg": "ok", "bp_monitor": "ok", "oxygen": "ok", "aed": "ok"}),
]
# plate, area, days, start, end, coverage type. East has two cars from 12:00 to 16:00 (overlap); North has no
# car after 14:00 on Mon/Wed/Fri, Science Park only Mon/Wed/Fri mornings (SD-006).
PATROL_SCHEDULES = [
    ("SYN-1001", "east", WEEKDAYS, "08:00", "16:00", "routine"),
    ("SYN-1002", "east", WEEKDAYS, "12:00", "20:00", "routine"),
    ("SYN-1002", "science_park", (1, 3, 5), "08:00", "12:00", "routine"),
    ("SYN-2001", "north", (1, 2, 3, 4, 5, 6), "08:00", "14:00", "routine"),
    ("SYN-2002", "xiangshan", WEEKDAYS, "08:00", "20:00", "routine"),
    ("SYN-3001", "north", (2, 4), "14:00", "20:00", "emergency"),
    ("SYN-3001", "east", (0, 6), "09:00", "17:00", "emergency"),
]
CREW = [("driver", 5), ("nurse", 4), ("paramedic", 3)]
TEAMS = {"SYN-1001": ("driver1", "nurse1"), "SYN-1002": ("driver2", "nurse2"), "SYN-2001": ("driver3", "paramedic1"),
         "SYN-2002": ("driver4", "nurse3"), "SYN-3001": ("driver5", "paramedic2")}

# icd10, disease, symptoms, summary, treatment, medications [(drug, dose, frequency, days)], suitable for children
CONDITIONS: list[tuple[str, str, str, str, str, list[tuple[str, str, str, int]], bool]] = [
    ("J06.9", "Acute upper respiratory infection", "Sore throat, runny nose and mild fever for three days.",
     "Viral infection; lungs clear.", "Rest and fluids.", [("Acetaminophen 500 mg", "1 tablet", "every 6 hours as needed", 5)], True),
    ("I10", "Essential hypertension", "Headaches; home blood pressure readings around 150/95.",
     "Blood pressure 152/96 at the visit.", "Low-salt diet; daily blood pressure log.", [("Amlodipine 5 mg", "1 tablet", "once a day", 30)], False),
    ("E11.9", "Type 2 diabetes mellitus without complications", "Thirst and frequent urination; HbA1c 7.8 %.",
     "Newly diagnosed, no complications found.", "Diet counselling and an exercise plan.", [("Metformin 500 mg", "1 tablet", "twice a day with meals", 30)], False),
    ("M54.5", "Low back pain", "Lower back pain after lifting a box; no radiating pain.",
     "Muscle strain; no neurological signs.", "Heat packs and stretching exercises.", [("Ibuprofen 400 mg", "1 tablet", "three times a day after meals", 7)], False),
    ("K21.9", "Gastro-oesophageal reflux disease", "Heartburn after meals, worse at night.",
     "Typical reflux symptoms.", "Smaller meals; no eating within 3 hours of bedtime.", [("Omeprazole 20 mg", "1 capsule", "once a day before breakfast", 28)], False),
    ("L30.9", "Dermatitis", "Itchy red rash on both forearms.",
     "Contact dermatitis likely.", "Moisturiser; avoid the suspected irritant.", [("Hydrocortisone 1 % cream", "thin layer", "twice a day", 7)], True),
    ("N39.0", "Urinary tract infection", "Burning on urination and frequency for two days.",
     "Urine dipstick positive for nitrites.", "Fluids; urine culture sent.", [("Nitrofurantoin 100 mg", "1 capsule", "twice a day", 5)], False),
    ("J45.909", "Asthma", "Wheezing at night and a dry cough.",
     "Mild intermittent asthma.", "Inhaler technique reviewed.", [("Salbutamol inhaler 100 mcg", "2 puffs", "as needed", 30)], True),
    ("H10.9", "Conjunctivitis", "Red, watery left eye since yesterday.",
     "Viral conjunctivitis likely.", "Warm compresses; hand hygiene.", [("Lubricating eye drops", "1 drop", "four times a day", 5)], True),
    ("R50.9", "Fever", "Fever of 38.5 °C for one day, no other symptoms.",
     "No focus of infection found.", "Fluids; review if the fever lasts more than 3 days.", [("Acetaminophen 500 mg", "1 tablet", "every 6 hours as needed", 3)], True),
    ("S93.4", "Ankle sprain", "Swollen right ankle after a fall on stairs.",
     "Grade 1 sprain; walks without help.", "Rest, ice, compression and elevation.", [("Ibuprofen 400 mg", "1 tablet", "three times a day", 5)], True),
]

# ---------------------------------------------------------------- helpers
def years_before(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year - years)
    except ValueError:  # 29 February
        return day.replace(year=day.year - years, day=28)


def hhmm(value: str) -> time:
    hour, minute = value.split(":")
    return time(int(hour), int(minute))


def at(day: date, clock_time: str | time, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, hhmm(clock_time) if isinstance(clock_time, str) else clock_time, tzinfo=tz)


def next_weekday(today: date) -> date:
    day = today + timedelta(days=1)
    while day.isoweekday() > 5:
        day += timedelta(days=1)
    return day


def envelope_sql(box: tuple[float, float, float, float]) -> str:
    return "ST_Multi(ST_MakeEnvelope(%r, %r, %r, %r, 4326))" % box


def test_pattern_png(index: int, width: int = 320, height: int = 240) -> bytes:
    """Colour bars over a grey ramp, with a square whose place and colour depend on `index`."""
    bars = [(192, 192, 192), (192, 192, 0), (0, 192, 192), (0, 192, 0), (192, 0, 192), (192, 0, 0), (0, 0, 192)]
    shift = index % len(bars)
    sx, sy = (index * 37) % (width - 40), height // 2 + (index * 53) % (height // 2 - 40)
    accent = (255, (255 - index * 29) % 256, (index * 71) % 256)
    rows = []
    for y in range(height):
        row = bytearray(b"\x00")  # PNG filter type 0 for this row
        for x in range(width):
            if sx <= x < sx + 40 and sy <= y < sy + 40:
                pixel = accent
            elif y < height * 2 // 3:
                pixel = bars[(x * len(bars) // width + shift) % len(bars)]
            else:
                level = x * 255 // (width - 1)
                pixel = (level, level, level)
            row += bytes(pixel)
        rows.append(bytes(row))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)  # 8-bit RGB
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b"")


@dataclass
class PatientInfo:
    patient_id: int
    user_id: int
    name: str
    birth_date: date
    area: str
    location_id: int
    guardian: str | None
    registered_at: datetime


@dataclass
class Calendar:
    """Planned visit times per doctor and car, so the demo bookings are spread over the day. A booking holds
    its whole time window in the database (team update 2026-12-20); the window's capacity is checked there."""

    busy: dict[tuple[str, int], list[tuple[datetime, datetime]]] = field(default_factory=lambda: defaultdict(list))

    def free(self, kind: str, ident: int, start: datetime, end: datetime) -> bool:
        return all(end <= s or start >= e for s, e in self.busy[(kind, ident)])

    def book(self, kind: str, ident: int, start: datetime, end: datetime) -> None:
        self.busy[(kind, ident)].append((start, end))


# ---------------------------------------------------------------- the seeder
class Seeder:
    def __init__(self, session: Session, settings: Settings, seed: int, locale: str, demo_day: date, password: str) -> None:
        self.s = session
        self.settings = settings
        self.tz = settings.tz
        self.rng = random.Random(seed)
        self.fake = Faker(locale)
        self.fake.seed_instance(seed)
        self.now = datetime.now(self.tz)
        self.today = self.now.date()
        self.demo_day = demo_day
        self.password_hash = hash_password(password)
        self.store = EvidenceStore.from_settings(settings)
        self.written: list[str] = []
        self.calendar = Calendar()
        self.ids: dict[str, Any] = defaultdict(dict)
        self.patients: list[PatientInfo] = []
        self.doctors: list[dict[str, Any]] = []  # doctor_id, user_id, specialty, practice, availability
        self.slots: dict[tuple[int, datetime], int] = {}
        self.media_index = 0
        self.counts: dict[str, int] = defaultdict(int)
        self.hospital_location = 0  # set by places()
        self.demo_patients: set[int] = set()  # patients with a booking on the demo day

    # ---- small SQL helpers
    def one(self, sql: str, **params: Any) -> Any:
        return self.s.execute(text(sql), params).scalar_one()

    def run(self, sql: str, rows: list[dict[str, Any]] | dict[str, Any] | None = None) -> None:
        self.s.execute(text(sql), rows or {})

    def act_as(self, user_id: int, purpose: str = "clinical_record", note: str = "") -> None:
        """The user the access log and status history attribute the next clinical writes to (RD-009)."""
        self.run(
            "SELECT set_config('app.user_id', :u, true), set_config('app.purpose_code', :p, true),"
            " set_config('app.status_note', :n, true), set_config('app.ip_address', '', true)",
            {"u": str(user_id), "p": purpose, "n": note},
        )

    def place_of(self, patient: PatientInfo, modality: str) -> int:
        """Where a visit happens: the hospital for hospital appointments, otherwise the patient's home."""
        return self.hospital_location if modality == "Hospital" else patient.location_id

    def video_link(self, modality: str) -> str | None:
        """PAT-002: the hospital system's video-call link of a remote appointment (synthetic, example.org)."""
        if modality != "Remote":
            return None
        token = "-".join("".join(self.rng.choice(string.ascii_lowercase) for _ in range(n)) for n in (3, 4, 3))
        return f"https://meet.hospital.example.org/{token}"

    def point_in(self, box: tuple[float, float, float, float], margin: float = 0.002) -> tuple[float, float]:
        west, south, east, north = box
        return round(self.rng.uniform(west + margin, east - margin), 6), round(self.rng.uniform(south + margin, north - margin), 6)

    def location(self, kind: str, address: str | None, point: tuple[float, float]) -> int:
        return self.one(
            "INSERT INTO location (address, location_type, geom) VALUES (:a, :t, ST_SetSRID(ST_MakePoint(:x, :y), 4326))"
            " RETURNING location_id",
            a=address, t=kind, x=point[0], y=point[1],
        )

    def address(self, area: str) -> str:
        _, district, _, _, streets, _ = PATROL_AREAS[area]
        floor = f"{self.rng.randint(2, 12)}樓" if self.rng.random() < 0.4 else ""
        return f"新竹市{district}{self.rng.choice(streets)}{self.rng.randint(1, 399)}號{floor}"

    def user(self, username: str, role: str, **link: int) -> int:
        return self.one(
            "INSERT INTO app_user (username, password_hash, role, doctor_id, crew_member_id, patient_id)"
            " VALUES (:u, :h, :r, :d, :c, :p) RETURNING user_id",
            u=username, h=self.password_hash, r=role,
            d=link.get("doctor_id"), c=link.get("crew_member_id"), p=link.get("patient_id"),
        )

    # ---- steps
    def reference_data(self) -> None:
        """specialty (retention rules, processing purposes and privacy notice v1 come from db/init)."""
        self.run(
            "INSERT INTO specialty (specialty_code, name, required_equipment_type) VALUES (:c, :n, :e)",
            [{"c": code, "n": name, "e": equipment} for code, name, equipment in SPECIALTIES],
        )
        missing = self.one("SELECT count(*) FROM (VALUES ('clinical_record'), ('telemedicine'), ('recording')) v(p)"
                           " WHERE NOT EXISTS (SELECT 1 FROM processing_purpose WHERE purpose_code = v.p)")
        missing += 0 if self.one("SELECT count(*) FROM privacy_notice WHERE notice_version = 1") else 1
        if missing:
            raise RuntimeError("processing purposes or privacy notice v1 missing: apply db/init/20_reference_data.sql first")

    def places(self) -> None:
        """area polygons (patrol + practice), location points for the hospital and the depots."""
        for key, (name, _, box, (required_from, required_to), _, _) in PATROL_AREAS.items():
            self.ids["area"][key] = self.one(
                f"INSERT INTO area (area_name, area_type, required_from, required_to, geom)"
                f" VALUES (:n, 'patrol', :f, :t, {envelope_sql(box)}) RETURNING area_id",
                n=name, f=hhmm(required_from), t=hhmm(required_to),
            )
        for key, (name, box, _) in PRACTICE_AREAS.items():
            self.ids["practice"][key] = self.one(
                f"INSERT INTO area (area_name, area_type, geom) VALUES (:n, 'practice', {envelope_sql(box)}) RETURNING area_id",
                n=name,
            )
        area, name = HOSPITAL
        self.hospital_location = self.location("clinic", f"{name} ({self.address(area)})", self.point_in(PATROL_AREAS[area][2]))
        for area, name in DEPOTS.items():
            self.ids["depot"][area] = self.location("depot", f"{name} ({self.address(area)})", self.point_in(PATROL_AREAS[area][2]))

    def people_and_resources(self) -> None:
        """the hospital (clinic), doctor, patient (+ patient_location, notice_ack), crew_member, equipment, patrol_car, app_user."""
        self.ids["user"]["admin"] = self.user("admin", "admin")
        self.ids["user"]["custodian"] = self.user("custodian", "custodian")
        hospital = self.one(
            "INSERT INTO clinic (name, phone, location_id) VALUES (:n, :p, :l) RETURNING clinic_id",
            n=HOSPITAL[1], p=self.fake.phone_number(), l=self.hospital_location,
        )
        for number, (specialty, practice, availability) in enumerate(DOCTORS, start=1):
            doctor_id = self.one(
                "INSERT INTO doctor (full_name, license_no, specialty_code, phone, email, clinic_id, practice_area_id)"
                " VALUES (:n, :lic, :s, :p, :e, :c, :a) RETURNING doctor_id",
                n=self.fake.name(), lic=f"SYN-MD-{number:04d}", s=specialty, p=self.fake.phone_number(),
                e=f"doctor{number:02d}@example.org", c=hospital, a=self.ids["practice"][practice],
            )
            user_id = self.user(f"doctor{number:02d}", "doctor", doctor_id=doctor_id)
            self.doctors.append({"doctor_id": doctor_id, "user_id": user_id, "specialty": specialty,
                                 "practice": practice, "availability": availability, "number": number})
        self._patients()
        self._crew_cars_equipment()

    def _patients(self) -> None:
        plan: list[tuple[str, str]] = []  # (area, age group)
        for area, (*_, count) in PATROL_AREAS.items():
            groups = ["adult"] * count
            groups[0] = groups[1] = "elderly"
            groups[2] = "minor"
            if count > 8:
                groups[3] = "elderly"
                groups[4] = "minor"
            plan += [(area, group) for group in groups]
        plan.append(("east", "moved"))  # lived in North until 90 days ago
        self.rng.shuffle(plan)
        for number, (area, group) in enumerate(plan, start=1):
            age = {"minor": self.rng.randint(3, 16), "elderly": self.rng.randint(70, 92)}.get(group, self.rng.randint(25, 65))
            birth = years_before(self.today, age) - timedelta(days=self.rng.randint(1, 360))
            # Patients who may have records from 7 years ago (adults over 40, older children) were registered before them.
            long_ago = age >= 40 or (group == "minor" and age >= 12)
            registered = self.now - timedelta(days=self.rng.randint(8 * 365, 9 * 365) if long_ago else self.rng.randint(30, 900))
            name = self.fake.name()
            guardian = self.fake.name() if group == "minor" else None
            patient_id = self.one(
                "INSERT INTO patient (full_name, birth_date, phone, email, identity_verified_at, emergency_contact_name,"
                " emergency_contact_phone, guardian_name, guardian_phone)"
                " VALUES (:n, :b, :p, :e, :v, :ecn, :ecp, :g, :gp) RETURNING patient_id",
                n=name, b=birth, p=self.fake.phone_number(),
                e=f"patient{number:02d}@example.org" if self.rng.random() < 0.6 else None,
                v=registered + timedelta(days=1), ecn=guardian or self.fake.name(), ecp=self.fake.phone_number(),
                g=guardian, gp=self.fake.phone_number() if guardian else None,
            )
            self.run("INSERT INTO notice_ack (patient_id, notice_version, acknowledged_at) VALUES (:p, 1, :t)",
                     {"p": patient_id, "t": registered})
            home_area = area
            if group == "moved":
                old = self.location("home", self.address("north"), self.point_in(PATROL_AREAS["north"][2]))
                moved_at = self.now - timedelta(days=90)
                self.run(
                    "INSERT INTO patient_location (patient_id, location_id, label, is_primary, valid_from, valid_to)"
                    " VALUES (:p, :l, 'previous home', false, :f, :t)",
                    {"p": patient_id, "l": old, "f": registered, "t": moved_at},
                )
                registered_home = moved_at
            else:
                registered_home = registered
            home = self.location("home", self.address(home_area), self.point_in(PATROL_AREAS[home_area][2]))
            self.run(
                "INSERT INTO patient_location (patient_id, location_id, label, is_primary, valid_from)"
                " VALUES (:p, :l, 'home', true, :f)",
                {"p": patient_id, "l": home, "f": registered_home},
            )
            user_id = self.user(f"patient{number:02d}", "patient", patient_id=patient_id)
            self.patients.append(PatientInfo(patient_id, user_id, name, birth, home_area, home, guardian, registered))
        # One deactivated account (SY-002): the patient asked to close it.
        last = self.patients[-1]
        self.run("UPDATE app_user SET is_active = false WHERE user_id = :u", {"u": last.user_id})

    def _crew_cars_equipment(self) -> None:
        for role, count in CREW:
            for n in range(1, count + 1):
                prefix = {"driver": "DL", "nurse": "RN", "paramedic": "EMT"}[role]
                crew_id = self.one(
                    "INSERT INTO crew_member (full_name, role, license_no, phone) VALUES (:n, :r, :l, :p) RETURNING crew_member_id",
                    n=self.fake.name(), r=role, l=f"SYN-{prefix}-{n:04d}", p=self.fake.phone_number(),
                )
                self.ids["crew"][f"{role}{n}"] = crew_id
                self.ids["crew_user"][f"{role}{n}"] = self.user(f"{role}{n:02d}", "crew", crew_member_id=crew_id)
        # A paramedic who left: inactive, account deactivated.
        self.run("UPDATE crew_member SET status = 'inactive' WHERE crew_member_id = :c", {"c": self.ids["crew"]["paramedic3"]})
        self.run("UPDATE app_user SET is_active = false WHERE user_id = :u", {"u": self.ids["crew_user"]["paramedic3"]})
        for plate, depot, equipment in CARS:
            car_id = self.one(
                "INSERT INTO patrol_car (plate_number, vehicle_model, status, current_geom, last_seen_at, depot_location_id)"
                " SELECT :p, 'Mobile clinic van (synthetic)', 'idle', l.geom, :t, l.location_id FROM location l WHERE l.location_id = :d"
                " RETURNING patrol_car_id",
                p=plate, t=self.now - timedelta(minutes=5), d=self.ids["depot"][depot],
            )
            self.ids["car"][plate] = car_id
            for kind, status in equipment.items():
                equipment_id = self.one(
                    "INSERT INTO equipment (name, equipment_type, description) VALUES (:n, :t, :d) RETURNING equipment_id",
                    n=f"{EQUIPMENT_NAMES[kind]} ({plate})", t=kind, d="Synthetic equipment item",
                )
                expires = None
                if kind in ("oxygen", "pediatric_kit", "wound_care"):
                    expires = self.today - timedelta(days=10) if status == "expired" else self.today + timedelta(days=self.rng.randint(60, 400))
                self.run(
                    "INSERT INTO car_equipment (patrol_car_id, equipment_id, quantity, expiration_date, status)"
                    " VALUES (:c, :e, 1, :x, :s)",
                    {"c": car_id, "e": equipment_id, "x": expires, "s": status},
                )

    def schedules(self) -> None:
        """doctor_availability -> doctor_slot (14 days), patrol_schedule, car_crew_assignment, unavailability."""
        availability_rows, slot_rows = [], []
        for doctor in self.doctors:
            for days, start, end, slot_type in doctor["availability"]:
                for dow in days:
                    availability_rows.append({"d": doctor["doctor_id"], "w": dow, "s": hhmm(start), "e": hhmm(end), "t": slot_type})
        self.run(
            "INSERT INTO doctor_availability (doctor_id, day_of_week, start_time, end_time, slot_type) VALUES (:d, :w, :s, :e, :t)",
            availability_rows,
        )
        for offset in range(SLOT_DAYS):
            day = self.today + timedelta(days=offset)
            dow = postgres_day_of_week(at(day, "12:00", self.tz))
            for row in availability_rows:
                if row["w"] != dow:
                    continue
                start, end = at(day, row["s"], self.tz), at(day, row["e"], self.tz)
                if row["t"] == "regular":   # one slot per time window, shared by its patients (team update 2026-12-20)
                    slot_rows.append({"d": row["d"], "s": start, "e": end, "t": row["t"]})
                    continue
                while start + timedelta(minutes=SLOT_MINUTES) <= end:   # on-call hours: 30-minute slots
                    slot_rows.append({"d": row["d"], "s": start, "e": start + timedelta(minutes=SLOT_MINUTES), "t": row["t"]})
                    start += timedelta(minutes=SLOT_MINUTES)
        self.run("INSERT INTO doctor_slot (doctor_id, starts_at, ends_at, slot_type) VALUES (:d, :s, :e, :t)", slot_rows)
        for slot_id, doctor_id, starts_at in self.s.execute(text("SELECT slot_id, doctor_id, starts_at FROM doctor_slot")):
            self.slots[(doctor_id, starts_at)] = slot_id
        self.counts["doctor_slot"] = len(slot_rows)

        self.run(
            "INSERT INTO patrol_schedule (patrol_car_id, area_id, day_of_week, start_time, end_time, coverage_type)"
            " VALUES (:c, :a, :w, :s, :e, :t)",
            [
                {"c": self.ids["car"][plate], "a": self.ids["area"][area], "w": dow, "s": hhmm(start), "e": hhmm(end), "t": kind}
                for plate, area, days, start, end, kind in PATROL_SCHEDULES
                for dow in days
            ],
        )
        shifts = []
        for offset in range(SLOT_DAYS):
            day = self.today + timedelta(days=offset)
            dow = postgres_day_of_week(at(day, "12:00", self.tz))
            for plate, team in TEAMS.items():
                windows = [(start, end) for p, _, days, start, end, _ in PATROL_SCHEDULES if p == plate and dow in days]
                if not windows:
                    continue
                shift_start = at(day, min(w[0] for w in windows), self.tz) - timedelta(minutes=30)
                shift_end = at(day, max(w[1] for w in windows), self.tz) + timedelta(minutes=30)
                shifts += [{"c": self.ids["car"][plate], "m": self.ids["crew"][member], "s": shift_start, "e": shift_end} for member in team]
        self.run(
            "INSERT INTO car_crew_assignment (patrol_car_id, crew_member_id, shift_start, shift_end) VALUES (:c, :m, :s, :e)", shifts
        )
        admin = self.ids["user"]["admin"]
        # Demo-day conflicts (GFR-009, RT-008, RT-009): a doctor at a conference, a car in maintenance, a sick nurse.
        unavailable = [
            ("doctor_id", self.doctors[1]["doctor_id"], "13:30", "17:00", "Medical conference"),   # a whole window
            ("patrol_car_id", self.ids["car"]["SYN-2002"], "16:00", "20:00", "Scheduled maintenance"),
            ("crew_member_id", self.ids["crew"]["nurse2"], "13:00", "17:00", "Sick leave"),
        ]
        for column, ident, start, end, reason in unavailable:
            self.ids["unavailable"][(column, ident)] = (at(self.demo_day, start, self.tz), at(self.demo_day, end, self.tz))
            self.run(
                f"INSERT INTO resource_unavailability ({column}, starts_at, ends_at, reason, created_by) VALUES (:i, :s, :e, :r, :u)",
                {"i": ident, "s": at(self.demo_day, start, self.tz), "e": at(self.demo_day, end, self.tz), "r": reason, "u": admin},
            )

    # ---- appointments
    def _window(self, start: datetime) -> tuple[datetime, datetime] | None:
        """The booking window that holds `start` (morning 08:30-12:00, afternoon 13:30-17:00), or None."""
        name = window_at(start, self.tz)
        return window_bounds(start.astimezone(self.tz).date(), name, self.tz) if name else None

    def _doctor_slot(self, doctor: dict[str, Any], start: datetime) -> int | None:
        """The doctor's slot for a visit at `start`: the slot of its time window."""
        window = self._window(start)
        return self.slots.get((doctor["doctor_id"], window[0] if window else start))

    def _doctor_unavailable(self, doctor: dict[str, Any], start: datetime, end: datetime) -> bool:
        window = self.ids["unavailable"].get(("doctor_id", doctor["doctor_id"]))
        return window is not None and start < window[1] and end > window[0]

    def _pick_doctor(self, area: str | None, start: datetime, specialty: str | None = None) -> dict[str, Any] | None:
        """A free doctor with a slot at `start`; `area` None (hospital appointments) skips the practice-area check."""
        end = start + VISIT
        candidates = [
            d for d in self.doctors
            if (area is None or area in PRACTICE_AREAS[d["practice"]][2])
            and (specialty is None or d["specialty"] == specialty)
            and self._doctor_slot(d, start) is not None
            and self.calendar.free("doctor", d["doctor_id"], start, end)
            and not self._doctor_unavailable(d, start, end)
        ]
        return self.rng.choice(candidates) if candidates else None

    def _covering_car(self, area: str, start: datetime) -> int | None:
        end = start + VISIT
        dow = postgres_day_of_week(start)
        for plate, schedule_area, days, from_, to, _ in PATROL_SCHEDULES:
            car_id = self.ids["car"][plate]
            window = self.ids["unavailable"].get(("patrol_car_id", car_id))
            if (schedule_area == area and dow in days and at(start.date(), from_, self.tz) <= start
                    and end <= at(start.date(), to, self.tz) and self.calendar.free("car", car_id, start, end)
                    and not (window and start < window[1] and end > window[0])):
                return car_id
        return None

    def _book(self, patient: PatientInfo, doctor: dict[str, Any], start: datetime, modality: str,
              car_id: int | None, status: str, request_status: str = "booked") -> int:
        end = start + VISIT
        # the booking holds its whole time window; the database sets time_window and the queue number
        booked = self._window(start) or (start, end)
        place = self.place_of(patient, modality)
        request_id = self.one(
            "INSERT INTO care_request (patient_id, location_id, modality, window_start, window_end, specialty_code,"
            " status, submitted_by, submitted_at) VALUES (:p, :l, :m, :ws, :we, :s, :st, :u, :t) RETURNING request_id",
            p=patient.patient_id, l=place, m=modality, ws=start - timedelta(hours=1), we=end + timedelta(hours=1),
            s=doctor["specialty"], st=request_status, u=patient.user_id, t=self.now - timedelta(days=self.rng.randint(2, 6)),
        )
        appointment_id = self.one(
            "INSERT INTO appointment (patient_id, doctor_id, patrol_car_id, location_id, slot_id, care_request_id, modality,"
            " scheduled_start, scheduled_end, status, video_link)"
            " VALUES (:p, :d, :c, :l, :sl, :r, :m, :s, :e, :st, :v) RETURNING appointment_id",
            p=patient.patient_id, d=doctor["doctor_id"], c=car_id, l=place, sl=self._doctor_slot(doctor, start),
            r=request_id, m=modality, s=booked[0], e=booked[1], st=status, v=self.video_link(modality),
        )
        if status in ("requested", "confirmed"):
            self.demo_patients.add(patient.patient_id)
            self.calendar.book("doctor", doctor["doctor_id"], start, end)
            if car_id:
                self.calendar.book("car", car_id, start, end)
        self.counts[f"demo {modality.lower()} {status}"] += 1
        return appointment_id

    def appointments(self) -> None:
        """care_request + appointment on the demo day: home visits per area, hospital and remote visits, conflicts, open requests."""
        by_area: dict[str, list[PatientInfo]] = defaultdict(list)
        for patient in self.patients[:-1]:  # the last patient's account is deactivated
            by_area[patient.area].append(patient)
        day = self.demo_day
        east_gen = self.doctors[0]  # GEN, east side: two remote calls 09:00-10:00 (the open request below prefers this doctor)
        remote_patients = iter(by_area["east"][6:] + by_area["north"][6:])
        self.ids["remote_demo"] = []
        for clock_time in ("09:00", "09:30"):
            patient = next(remote_patients)
            self.ids["remote_demo"].append((patient, self._book(patient, east_gen, at(day, clock_time, self.tz), "Remote", None, "confirmed")))

        visit_times = {
            "east": ["09:00", "10:00", "11:00", "14:00", "15:00", "16:00"],
            "north": ["09:00", "10:00", "11:00", "13:30"],   # inside the two windows (no hours over lunch)
            "xiangshan": ["09:30", "10:30", "14:30", "15:30", "16:30"],
            "science_park": ["10:00", "15:00"],
        }
        for area, times in visit_times.items():
            for patient, clock_time in zip(by_area[area], times):
                start = at(day, clock_time, self.tz)
                doctor = self._pick_doctor(area, start)
                if doctor is None:
                    continue
                car_id = self._covering_car(area, start)
                # No car covers the place at that time: the visit stays "requested" and SD-006 lists it.
                self._book(patient, doctor, start, "Offline", car_id, "confirmed" if car_id else "requested")

        for clock_time in ("10:30", "11:30", "14:30"):
            patient = next(remote_patients)
            start = at(day, clock_time, self.tz)
            doctor = self._pick_doctor(patient.area, start)
            if doctor:
                self.ids["remote_demo"].append((patient, self._book(patient, doctor, start, "Remote", None, "confirmed")))

        # Open care requests that the scheduler cannot fully meet (GFR-007 ... GFR-010, SD-006).
        minor = next(p for p in self.patients[:-1] if p.guardian)
        open_requests = [
            (by_area["east"][-1], "Remote", "09:00", "10:00", "GEN", east_gen["doctor_id"], "Wants the same doctor as last time."),
            (by_area["north"][-1], "Offline", "15:00", "17:00", "GER", None, "Afternoon home visit; North has no car then on Mon/Wed/Fri."),
            (by_area["east"][-2], "Offline", "12:00", "14:00", "CARD", None, "Needs an ECG: one East car's ECG is broken."),
            (by_area["xiangshan"][-2], "Offline", "16:00", "18:00", "PED", None, "Xiangshan's car is in maintenance from 16:00."),
            (by_area["science_park"][-1], "Offline", "13:00", "15:00", "GEN", None, "Science Park has no car in the afternoon."),
            (minor, "Remote", "10:00", "12:00", "PED", None, "Guardian requests a video consultation."),
            (by_area["north"][-2], "Hospital", "09:00", "10:00", "CARD", None, "Comes to the hospital for an ECG; cardiology is busy then."),
        ]

        # Hospital appointments (FR v4): at the hospital, no patrol car, any doctor with a free slot.
        waiting = {patient.patient_id for patient, *_ in open_requests}
        for clock_time in ("09:00", "10:30", "14:00", "15:30"):
            patient = next(p for p in self.patients[:-1] if p.patient_id not in self.demo_patients | waiting)
            start = at(day, clock_time, self.tz)
            doctor = self._pick_doctor(None, start)
            if doctor:
                self._book(patient, doctor, start, "Hospital", None, "confirmed")

        # A cancelled and a rescheduled booking (no longer block their slots).
        spare = by_area["xiangshan"][-1]
        doctor = self._pick_doctor("xiangshan", at(day, "11:00", self.tz)) or self.doctors[3]
        self._book(spare, doctor, at(day, "11:00", self.tz), "Offline", None, "cancelled", "cancelled")
        self._book(spare, doctor, at(day, "11:30", self.tz), "Remote", None, "rescheduled", "cancelled")

        for patient, modality, start, end, specialty, preferred, notes in open_requests:
            self.run(
                "INSERT INTO care_request (patient_id, location_id, modality, window_start, window_end, specialty_code,"
                " preferred_doctor_id, notes, status, submitted_by, submitted_at)"
                " VALUES (:p, :l, :m, :ws, :we, :s, :d, :n, 'open', :u, :t)",
                {"p": patient.patient_id, "l": self.place_of(patient, modality), "m": modality, "ws": at(day, start, self.tz),
                 "we": at(day, end, self.tz), "s": specialty, "d": preferred, "n": notes, "u": patient.user_id,
                 "t": self.now - timedelta(hours=self.rng.randint(2, 30))},
            )
            self.counts["open care requests"] += 1

    # ---- clinical records
    def _consent(self, patient: PatientInfo, appointment_id: int | None, kind: str, given_at: datetime,
                 withdrawn_at: datetime | None = None) -> None:
        purpose = {"diagnosis": "telemedicine", "recording": "recording", "sharing": "sharing"}[kind]
        method = self.rng.choice(["e_signature", "checkbox", "verbal_recorded", "paper_scanned"])
        who, relationship = (patient.guardian, "guardian") if patient.guardian else (patient.name, "self")
        self.run(
            "INSERT INTO consent (patient_id, appointment_id, consent_type, purpose_code, given_by_name, relationship,"
            " method, proof, given_at, withdrawn_at) VALUES (:p, :a, :k, :pc, :w, :r, :m, :pr, :g, :x)",
            {"p": patient.patient_id, "a": appointment_id, "k": kind, "pc": purpose, "w": who, "r": relationship,
             "m": method, "pr": f"Synthetic consent ({method}) given by {who}.", "g": given_at, "x": withdrawn_at},
        )
        self.counts["consent"] += 1

    def _appointment(self, patient: PatientInfo, doctor: dict[str, Any], start: datetime, modality: str) -> int:
        """A past, completed visit (past visits keep no car: the car schedules only cover the next 14 days)."""
        return self.one(
            "INSERT INTO appointment (patient_id, doctor_id, location_id, modality, scheduled_start, scheduled_end, status,"
            " video_link) VALUES (:p, :d, :l, :m, :s, :e, 'done', :v) RETURNING appointment_id",
            p=patient.patient_id, d=doctor["doctor_id"], l=self.place_of(patient, modality), m=modality, s=start,
            e=start + VISIT, v=self.video_link(modality),
        )

    def _diagnosis(self, patient: PatientInfo, doctor: dict[str, Any], start: datetime, modality: str, *,
                   signed: str | None = "doctor", status: str = "current", human_trial: bool = False,
                   appointment: bool = True) -> tuple[int, date | None]:
        appointment_id = self._appointment(patient, doctor, start, modality) if appointment else None
        if appointment_id and modality == "Remote":  # telemedicine consent before the call (RD-002, RD-006)
            self._consent(patient, appointment_id, "diagnosis", start - timedelta(minutes=10))
        adult = (start.date() - patient.birth_date).days >= 18 * 365
        conditions = [c for c in CONDITIONS if adult or c[6]]
        icd, disease, symptoms, summary, treatment, medications, _ = self.rng.choice(conditions)
        diagnosed_at = start + timedelta(minutes=20)
        self.act_as(doctor["user_id"])
        row = self.s.execute(
            text(
                "INSERT INTO diagnosis (patient_id, doctor_id, appointment_id, modality, diagnosed_at, symptoms, icd10_code,"
                " disease_name, summary, treatment, status, identity_check_method, signature_type, signed_at,"
                " is_human_trial, created_at, updated_at)"
                " VALUES (:p, :d, :a, :m, :t, :sy, :icd, :dn, :su, :tr, :st, :idm, :sig, :sat, :ht, :t, :t)"
                " RETURNING diagnosis_id, retention_until"
            ),
            {"p": patient.patient_id, "d": doctor["doctor_id"], "a": appointment_id, "m": modality, "t": diagnosed_at,
             "sy": symptoms, "icd": icd, "dn": disease, "su": summary, "tr": treatment, "st": status,
             "idm": IDENTITY_CHECKS[modality],
             "sig": signed, "sat": diagnosed_at + timedelta(hours=2) if signed else None, "ht": human_trial},
        ).one()
        self.run(
            "INSERT INTO diagnosis_medication (diagnosis_id, drug_name, dose, frequency, duration_days) VALUES (:d, :n, :o, :f, :u)",
            [{"d": row.diagnosis_id, "n": n, "o": o, "f": f, "u": u} for n, o, f, u in medications],
        )
        self.counts["diagnosis"] += 1
        return row.diagnosis_id, row.retention_until

    def _evidence(self, kind: str, uploader: int, diagnosis_id: int | None, appointment_id: int | None,
                  captured_at: datetime, stored_at: datetime, purpose: str = "clinical_record") -> date | None:
        if kind == "image":
            data, mime = test_pattern_png(self.media_index), "image/png"
        else:
            data, mime = (SAMPLE_MEDIA / ("test-pattern-a.mp4", "test-pattern-b.mp4")[self.media_index % 2]).read_bytes(), "video/mp4"
        self.media_index += 1
        stored = self.store.put(io.BytesIO(data), self.settings.evidence_max_bytes)
        self.written.append(stored.storage_uri)
        self.act_as(uploader, purpose)
        retention = self.one(
            "INSERT INTO evidence_file (diagnosis_id, appointment_id, uploaded_by, file_type, storage_uri, sha256, size_bytes,"
            " mime_type, captured_at, stored_at, encryption_key_id, last_verified_at)"
            " VALUES (:d, :a, :u, :k, :uri, :h, :n, :m, :c, :s, :key, :s) RETURNING retention_until",
            d=diagnosis_id, a=appointment_id, u=uploader, k=kind, uri=stored.storage_uri, h=stored.sha256,
            n=stored.size_bytes, m=mime, c=captured_at, s=stored_at, key=stored.encryption_key_id,
        )
        self.counts[f"evidence {kind}"] += 1
        return retention

    def clinical_records(self) -> None:
        """consent, diagnosis (7 years old, recent, minors), medication, status history, evidence (synthetic media)."""
        patients = self.patients[:-1]
        adults = [p for p in patients if (self.today - p.birth_date).days > 40 * 365]
        minors = [p for p in patients if p.guardian]

        # ~7 years old: expiring within 30 days (DM-002), and two already past their retention date (DM-003/DM-004).
        seven_years_ago = years_before(self.today, 7)
        for index, days_left in enumerate((2, 6, 11, 17, 23, 28, -20, -45)):
            patient = adults[index % len(adults)]
            doctor = self.rng.choice(self.doctors)
            start = at(seven_years_ago + timedelta(days=days_left), "10:00", self.tz)
            diagnosis_id, _ = self._diagnosis(patient, doctor, start, ("Hospital", "Offline")[index % 2], status="past")
            if index in (0, 3):  # evidence stored on the day: expires with the record (image retention rule)
                self._consent(patient, None, "recording", start - timedelta(minutes=15))
                self._evidence("image", doctor["user_id"], diagnosis_id, None, start, start + timedelta(minutes=40))
        # A child's record from 7 years ago is kept until 7 years after the patient turns 18 (DM-001).
        child = max(minors, key=lambda p: p.birth_date.toordinal() * -1)  # the oldest minor
        self._diagnosis(child, self.doctors[2], at(seven_years_ago + timedelta(days=5), "10:00", self.tz), "Hospital", status="past")

        # Recent history: 1-3 visits per patient in the last two years, of all three services (RD-001);
        # remote ones with video evidence, hospital and home visits with images.
        for patient in patients:
            for _ in range(self.rng.randint(1, 3)):
                eligible = [d for d in self.doctors if patient.area in PRACTICE_AREAS[d["practice"]][2]]
                doctor = self.rng.choice(eligible)
                day = self.today - timedelta(days=self.rng.randint(3, 720))
                start = at(day, f"{self.rng.choice([9, 10, 11, 14, 15, 16])}:{self.rng.choice(['00', '30'])}", self.tz)
                if start < patient.registered_at:
                    start = patient.registered_at + timedelta(days=2)
                    start = start.replace(hour=10, minute=0, second=0, microsecond=0)
                modality = self.rng.choices(("Hospital", "Offline", "Remote"), weights=(4, 3, 3))[0]
                diagnosis_id, _ = self._diagnosis(patient, doctor, start, modality)
                if (self.today - day).days > 60 and self.rng.random() < 0.5:
                    self.act_as(doctor["user_id"], note="Resolved at the follow-up visit.")
                    self.run("UPDATE diagnosis SET status = 'past', updated_at = now() WHERE diagnosis_id = :d", {"d": diagnosis_id})
                    self.counts["status changes"] += 1
                if self.rng.random() < 0.3:
                    self._consent(patient, None, "recording", start - timedelta(minutes=12))
                    kind = "video" if modality == "Remote" else "image"
                    self._evidence(kind, doctor["user_id"], diagnosis_id, None, start + timedelta(minutes=5), start + timedelta(minutes=25))

        # DM-005: two unsigned records older than 24 hours, and one with a temporary institutional signature.
        for patient, signature in ((patients[0], None), (patients[1], None), (patients[2], "institutional")):
            doctor = self.rng.choice([d for d in self.doctors if patient.area in PRACTICE_AREAS[d["practice"]][2]])
            self._diagnosis(patient, doctor, at(self.today - timedelta(days=2), "15:00", self.tz), "Remote", signed=signature)
        # DM-001: a record linked to a human trial has no retention end date.
        self._diagnosis(patients[3], self.doctors[4], at(self.today - timedelta(days=40), "10:00", self.tz), "Hospital",
                        human_trial=True)

        # Upcoming remote appointments (RD-008): consents, and patient uploads waiting for the doctor.
        demo = self.ids["remote_demo"]
        for index, (patient, appointment_id) in enumerate(demo):
            self._consent(patient, appointment_id, "diagnosis", self.now - timedelta(hours=20))
            if index == len(demo) - 1:  # DM-007: recording consent withdrawn, so uploads are refused
                self._consent(patient, None, "recording", self.now - timedelta(days=30), self.now - timedelta(days=2))
                continue
            self._consent(patient, appointment_id, "recording", self.now - timedelta(hours=20))
            if index < 2:
                captured = self.now - timedelta(hours=3)
                for kind in ("image", "video"):
                    self._evidence(kind, patient.user_id, None, appointment_id, captured, self.now, "patient_access")
                    self.counts["patient uploads"] += 1

    def run_all(self, steps: list[tuple[str, Callable[[], None]]]) -> None:
        for name, step in steps:
            started = clock.monotonic()
            step()
            print(f"   {name}: done in {clock.monotonic() - started:.1f}s")

    def remove_files(self) -> None:
        for uri in self.written:
            self.store.delete(uri)


# ---------------------------------------------------------------- coverage report (--check)
def _minutes(value: time) -> int:
    return value.hour * 60 + value.minute


def _fmt(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def uncovered_windows(session: Session, day: date, tz: ZoneInfo) -> list[tuple[str, int, int]]:
    """(area, from, to) in minutes of `day` where a patrol area needs coverage but no available car covers it."""
    dow = postgres_day_of_week(at(day, "12:00", tz))
    start, end = at(day, "00:00", tz), at(day, "00:00", tz) + timedelta(days=1)
    areas = session.execute(text(
        "SELECT area_id, area_name, required_from, required_to FROM area"
        " WHERE area_type = 'patrol' AND required_from IS NOT NULL ORDER BY area_id"
    )).all()
    schedules = session.execute(text(
        "SELECT area_id, patrol_car_id, start_time, end_time FROM patrol_schedule WHERE day_of_week = :d"), {"d": dow}).all()
    away = session.execute(text(
        "SELECT patrol_car_id, greatest(starts_at, :s) AS away_from, least(ends_at, :e) AS away_to FROM resource_unavailability"
        " WHERE patrol_car_id IS NOT NULL AND starts_at < :e AND ends_at > :s"), {"s": start, "e": end}).all()
    gaps = []
    for area in areas:
        covered = [False] * 24 * 60
        for schedule in (s for s in schedules if s.area_id == area.area_id):
            blocked: set[int] = set()  # minutes this car is unavailable (RT-009)
            for window in (w for w in away if w.patrol_car_id == schedule.patrol_car_id):
                first = int((window.away_from - start).total_seconds() // 60)
                blocked.update(range(first, int((window.away_to - start).total_seconds() // 60)))
            for minute in range(_minutes(schedule.start_time), _minutes(schedule.end_time)):
                if minute not in blocked:
                    covered[minute] = True
        gap_start = None
        for minute in range(_minutes(area.required_from), _minutes(area.required_to) + 1):
            missing = minute < _minutes(area.required_to) and not covered[minute]
            if missing and gap_start is None:
                gap_start = minute
            elif not missing and gap_start is not None:
                gaps.append((area.area_name, gap_start, minute))
                gap_start = None
    return gaps


def check(session: Session, tz: ZoneInfo) -> bool:
    q = lambda sql, **params: session.execute(text(sql), params).scalar_one()  # noqa: E731
    demo = session.execute(text(
        "SELECT (scheduled_start AT TIME ZONE current_setting('TimeZone'))::date FROM appointment"
        " WHERE modality = 'Offline' AND status IN ('requested', 'confirmed') AND scheduled_start > now()"
        " GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 1")).scalar_one_or_none()
    per_area = session.execute(text(
        "SELECT a.area_name, count(DISTINCT pl.patient_id) AS n FROM area a"
        " JOIN location l ON ST_Covers(a.geom, l.geom)"
        " JOIN patient_location pl ON pl.location_id = l.location_id AND pl.valid_to IS NULL"
        " WHERE a.area_type = 'patrol' GROUP BY a.area_id, a.area_name ORDER BY a.area_id")).all()
    gaps = uncovered_windows(session, demo, tz) if demo else []
    visits = session.execute(text(
        "SELECT a.area_name, count(*) AS n FROM appointment ap JOIN location l ON l.location_id = ap.location_id"
        " JOIN area a ON a.area_type = 'patrol' AND ST_Covers(a.geom, l.geom)"
        " WHERE ap.modality = 'Offline' AND ap.status IN ('requested', 'confirmed')"
        " AND (ap.scheduled_start AT TIME ZONE current_setting('TimeZone'))::date = :d"
        " GROUP BY a.area_id, a.area_name ORDER BY a.area_id"), {"d": demo}).all() if demo else []
    services = session.execute(text(
        "SELECT modality, count(*) AS n FROM appointment WHERE status IN ('requested', 'confirmed')"
        " AND (scheduled_start AT TIME ZONE current_setting('TimeZone'))::date = :d GROUP BY 1 ORDER BY 1"),
        {"d": demo}).all() if demo else []
    diagnosed = session.execute(text("SELECT modality, count(*) AS n FROM diagnosis GROUP BY 1 ORDER BY 1")).all()
    items = [
        ("one hospital, where every doctor works", q("SELECT count(*) FROM clinic") == 1
         and q("SELECT count(*) FROM doctor WHERE clinic_id IS DISTINCT FROM (SELECT min(clinic_id) FROM clinic)") == 0, None),
        ("hospital, home visit and remote appointments on the demo day", len(services) == 3,
         ", ".join(f"{r.modality} {r.n}" for r in services)),
        ("a video-call link on every remote appointment, and only there", q(
            "SELECT count(*) FROM appointment WHERE (modality = 'Remote') <> (video_link IS NOT NULL)") == 0
         and q("SELECT count(*) FROM appointment WHERE modality = 'Remote'") > 0, None),
        ("patients in several patrol areas", len(per_area) >= 2, ", ".join(f"{r.area_name} {r.n}" for r in per_area)),
        ("minors (with guardians)", q("SELECT count(*) FROM patient WHERE birth_date > current_date - interval '18 years'"
                                      " AND guardian_name IS NOT NULL") > 0, None),
        ("a patient who moved (location history)", q("SELECT count(*) FROM patient_location WHERE valid_to IS NOT NULL") > 0, None),
        ("overlapping patrol schedules", q(
            "SELECT count(*) FROM patrol_schedule a JOIN patrol_schedule b ON a.area_id = b.area_id"
            " AND a.day_of_week = b.day_of_week AND a.patrol_schedule_id < b.patrol_schedule_id"
            " AND a.patrol_car_id <> b.patrol_car_id AND a.start_time < b.end_time AND b.start_time < a.end_time") > 0, None),
        (f"uncovered areas/times on the demo day {demo}", bool(gaps),
         "; ".join(f"{name} {_fmt(f)}-{_fmt(t)}" for name, f, t in gaps)),
        ("home visits on the demo day in each patrol area", len(visits) == len(per_area) and len(visits) > 0,
         ", ".join(f"{r.area_name} {r.n}" for r in visits)),
        ("doctor slots in the next 14 days", q("SELECT count(*) FROM doctor_slot WHERE starts_at > now()") > 0, None),
        ("unavailable doctor, car and crew windows", q(
            "SELECT count(DISTINCT (doctor_id IS NOT NULL, patrol_car_id IS NOT NULL)) FROM resource_unavailability"
            " WHERE ends_at > now()") == 3, None),
        ("conflicting bookings: open requests whose preferred doctor is booked", q(
            "SELECT count(*) FROM care_request r JOIN appointment a ON a.doctor_id = r.preferred_doctor_id"
            " AND a.status IN ('requested', 'confirmed')"
            " AND tstzrange(a.scheduled_start, a.scheduled_end) && tstzrange(r.window_start, r.window_end)"
            " WHERE r.status = 'open'") > 0, None),
        ("diagnoses of all three services (RD-001)", len(diagnosed) == 3, ", ".join(f"{r.modality} {r.n}" for r in diagnosed)),
        ("a telemedicine consent before every remote diagnosis", q(
            "SELECT count(*) FROM diagnosis d WHERE d.modality = 'Remote' AND NOT EXISTS (SELECT 1 FROM consent c"
            " WHERE c.patient_id = d.patient_id AND c.consent_type = 'diagnosis' AND c.given_at <= d.diagnosed_at"
            " AND (c.appointment_id IS NULL OR c.appointment_id = d.appointment_id))") == 0, None),
        ("diagnoses expiring within 30 days", q(
            "SELECT count(*) FROM diagnosis WHERE retention_until BETWEEN current_date AND current_date + 30") > 0, None),
        ("evidence files expiring within 30 days", q(
            "SELECT count(*) FROM evidence_file WHERE deleted_at IS NULL"
            " AND retention_until BETWEEN current_date AND current_date + 30") > 0, None),
        ("records past their retention date", q("SELECT count(*) FROM diagnosis WHERE retention_until < current_date") > 0, None),
        ("records of minors kept until age 25", q(
            "SELECT count(*) FROM diagnosis d JOIN patient p USING (patient_id)"
            " WHERE d.retention_until = (p.birth_date + interval '25 years')::date") > 0, None),
        ("unsigned records older than 24 hours", q(
            "SELECT count(*) FROM diagnosis WHERE signed_at IS NULL AND created_at < now() - interval '24 hours'") > 0, None),
        ("a human-trial record without a retention date", q("SELECT count(*) FROM diagnosis WHERE is_human_trial") > 0, None),
        ("status history", q("SELECT count(*) FROM diagnosis_update") > 0, None),
        ("a withdrawn recording consent", q(
            "SELECT count(*) FROM consent WHERE consent_type = 'recording' AND withdrawn_at IS NOT NULL") > 0, None),
        ("image evidence", q("SELECT count(*) FROM evidence_file WHERE file_type = 'image'") > 0, None),
        ("video evidence", q("SELECT count(*) FROM evidence_file WHERE file_type = 'video'") > 0, None),
        ("patient uploads waiting for a doctor", q(
            "SELECT count(*) FROM evidence_file WHERE diagnosis_id IS NULL AND appointment_id IS NOT NULL") > 0, None),
    ]
    ok = True
    print(f"Demo coverage (demo day {demo or 'not found'}):")
    for label, passed, detail in items:
        ok &= passed
        print(f"  {'ok     ' if passed else 'MISSING'}  {label}" + (f": {detail}" if detail else ""))
    outbox = session.execute(text(
        "SELECT count(*) FILTER (WHERE status = 'pending') AS pending, count(*) FILTER (WHERE status = 'done') AS done,"
        " count(*) FILTER (WHERE status = 'failed') AS failed FROM graph_sync_outbox")).one()
    print(f"  graph sync outbox: {outbox.done} done, {outbox.pending} pending, {outbox.failed} failed")
    return ok


# ---------------------------------------------------------------- graph sync
def wait_for_graph_sync(engine: Engine, idle_seconds: float) -> None:
    """Poll graph_sync_outbox until no rows are pending, or until nothing has moved for `idle_seconds`."""
    last, still_since = None, clock.monotonic()
    while True:
        with engine.connect() as connection:
            pending, failed = connection.execute(text(
                "SELECT count(*) FILTER (WHERE status = 'pending'), count(*) FILTER (WHERE status = 'failed')"
                " FROM graph_sync_outbox")).one()
        if pending == 0:
            print(f"   graph sync: all changes applied to Neo4j ({failed} failed)")
            return
        if pending != last:
            last, still_since = pending, clock.monotonic()
        elif clock.monotonic() - still_since > idle_seconds:
            print(f"   graph sync: {pending} changes still pending and none applied for {idle_seconds:.0f}s.\n"
                  "   Start the outbox worker (docker compose --profile workers up -d outbox-worker) once it is\n"
                  "   implemented (GFR-004); the pending changes stay queued until then.")
            return
        clock.sleep(2)


# ---------------------------------------------------------------- main
STEPS = [
    ("reference data", Seeder.reference_data),
    ("areas and locations", Seeder.places),
    ("people and resources", Seeder.people_and_resources),
    ("schedules", Seeder.schedules),
    ("appointments", Seeder.appointments),
    ("clinical records", Seeder.clinical_records),
]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--locale", default="zh_TW")
    parser.add_argument("--demo-date", type=date.fromisoformat, help="the day with the home visits (default: next weekday)")
    parser.add_argument("--password", help="password of every seeded account (default: $SEED_PASSWORD, else random)")
    parser.add_argument("--sync-wait", type=float, default=30, help="seconds to wait for the outbox worker to make progress")
    parser.add_argument("--plan", action="store_true", help="print the steps and exit")
    parser.add_argument("--check", action="store_true", help="report what the loaded data covers and exit")
    args = parser.parse_args()

    settings = get_settings()
    if settings.app_env == "production":
        sys.exit("refusing to seed: APP_ENV=production")
    print("SYNTHETIC DATA ONLY - no real patient data.")
    for number, (name, step) in enumerate(STEPS, start=1):
        print(f"{number}. {name}: {(step.__doc__ or '').strip()}")
    print(f"{len(STEPS) + 1}. graph sync: {(wait_for_graph_sync.__doc__ or '').strip()}")
    if args.plan:
        return

    engine = create_db_engine(settings)
    try:
        with Session(engine) as session:
            if args.check:
                sys.exit(0 if check(session, settings.tz) else 1)
            if not session.execute(text("SELECT has_column_privilege('evidence_file', 'stored_at', 'INSERT')")).scalar_one():
                sys.exit("run the seed as the database owner: docker compose --profile seed run --rm seed")
            if session.execute(text("SELECT EXISTS (SELECT 1 FROM patient) OR EXISTS (SELECT 1 FROM app_user)")).scalar_one():
                sys.exit("the database (POSTGRES_URI) already has patients or accounts; the seed loads only an"
                         " empty database and never changes existing data. Use --check to see what it covers.")
            if EvidenceStore.from_settings(settings).key_problem():
                sys.exit("EVIDENCE_ENCRYPTION_KEY must be 64 hex characters (see .env.example)")
            today = datetime.now(settings.tz).date()
            demo_day = args.demo_date or next_weekday(today)
            if not today < demo_day < today + timedelta(days=SLOT_DAYS):
                sys.exit(f"--demo-date must be within the next {SLOT_DAYS - 1} days (doctor slots exist only there)")
            password = args.password or os.environ.get("SEED_PASSWORD") or secrets.token_urlsafe(9)

            seeder = Seeder(session, settings, args.seed, args.locale, demo_day, password)
            print(f"-> loading (demo day {demo_day}, seed {args.seed})")
            try:
                seeder.run_all([(name, step.__get__(seeder)) for name, step in STEPS])
                session.commit()
            except BaseException:
                session.rollback()
                seeder.remove_files()
                raise
        print("-> committed")
        wait_for_graph_sync(engine, args.sync_wait)
        with Session(engine) as session:
            covered = check(session, settings.tz)
    finally:
        engine.dispose()

    print("\nAccounts (all share one password):")
    print("  admin, custodian, doctor01..doctor10, driver01..05, nurse01..04, paramedic01..03, patient01..patient40")
    print("  deactivated: paramedic03, patient40")
    print(f"  password: {password}" if not (args.password or os.environ.get("SEED_PASSWORD")) else "  password: as given")
    if not covered:
        sys.exit(1)


if __name__ == "__main__":
    main()

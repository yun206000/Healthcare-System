#!/usr/bin/env python3
"""Generate seed_synthetic.sql: synthetic demo data for every table (SY-005), set in Hsinchu City.

    python3 make_seed.py                # writes seed_synthetic.sql next to this file

Python standard library only. The output is deterministic (fixed random seed), so every
teammate gets the same rows and ids. All dates are relative to the day the SQL is RUN
(Asia/Taipei), so "today's routes" are always today. Nothing here is a real person:
names are random combinations, phones/IDs are made up, e-mails use example.com.

Load order: schema_tables.sql -> 20_reference_data.sql -> (optional) hsinchu_roads.sql -> this file.
With the road network loaded, homes snap to real roads, get real street names, and routes
follow real roads (pgr_dijkstra). Without it, routes are straight-line placeholders.
"""
import hashlib, json, os, random

R = random.Random(20261213)
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'seed_synthetic.sql')
PASSWORD = 'demo1234'          # every demo login
HOSPITAL = 'Ignis & Terra Health'   # the one hospital (FR v3): every doctor works here
VIDEO_BASE = 'https://video.ignis-terra.example/room/'   # same as the backend's booking_service.VIDEO_BASE
# Argon2id hash of PASSWORD, made once with argon2-cffi (PasswordHasher defaults), as SY-002 requires.
# PostgreSQL can't make Argon2 hashes, so it is stored here. All demo accounts share it.
PASSWORD_HASH = '$argon2id$v=19$m=65536,t=3,p=4$SI4tJ0bCw4hnAN4/d6lY4w$t8YlQ4Lpgvvg0EfpDzishunldb1KsyBSb2w99DqINlY'


class S(str):
    """Raw SQL expression (not quoted)."""


def lit(v):
    if v is None: return 'NULL'
    if isinstance(v, S): return str(v)
    if isinstance(v, bool): return 'true' if v else 'false'
    if isinstance(v, (int, float)): return repr(v)
    if isinstance(v, (dict, list)): return lit(json.dumps(v, ensure_ascii=False)) + '::jsonb'
    return "'" + str(v).replace("'", "''") + "'"


def hm(minutes):
    return f'{minutes // 60:02d}:{minutes % 60:02d}'


def T(day, minutes, plus=None):
    """Timestamp: local Taipei clock time on (today + day)."""
    e = f"pg_temp.ts({day},'{hm(minutes)}')"
    return S(f"({e} + interval '{plus}')" if plus else e)


def D(day):
    return S(f'pg_temp.day({day})')


def NOW(delta=None):
    return S(f"(now() {delta})" if delta else 'now()')


def sha(*parts):
    return hashlib.sha256('|'.join(map(str, parts)).encode()).hexdigest()


out = []
def emit(s=''): out.append(s)


def insert(table, cols, rows, suffix=''):
    for i in range(0, len(rows), 200):
        chunk = rows[i:i + 200]
        vals = ',\n'.join('  (' + ', '.join(lit(r[c]) for c in cols) + ')' for r in chunk)
        emit(f'INSERT INTO {table} ({", ".join(cols)}) VALUES\n{vals}{suffix};')
    emit()


# ============================================================ fixed reference data
# Areas are simplified rectangles around Hsinchu City's three districts (not official boundaries).
AREAS = [
    (1, 'North District patrol zone', 'patrol', '08:00', '22:00', (120.900, 24.805, 120.975, 24.860)),
    (2, 'East District patrol zone', 'patrol', '08:00', '22:00', (120.975, 24.760, 121.035, 24.830)),
    (3, 'Xiangshan District patrol zone', 'patrol', '07:00', '22:00', (120.880, 24.725, 120.975, 24.805)),
    (4, 'North & City Centre practice zone', 'practice', None, None, (120.900, 24.790, 120.990, 24.860)),
    (5, 'East & Science Park practice zone', 'practice', None, None, (120.975, 24.760, 121.035, 24.830)),
    (6, 'Xiangshan practice zone', 'practice', None, None, (120.880, 24.725, 120.975, 24.805)),
]
# zone: patrol area, practice area, district name, box where homes are placed (inside both areas)
ZONES = {
    'N': dict(patrol=1, practice=4, district='North', box=(120.948, 24.812, 120.968, 24.835), cars=[1, 2]),
    'E': dict(patrol=2, practice=5, district='East', box=(120.982, 24.772, 121.015, 24.808), cars=[3, 4]),
    'X': dict(patrol=3, practice=6, district='Xiangshan', box=(120.928, 24.765, 120.958, 24.795), cars=[5, 6]),
}
SPECIALTIES = [
    ('GEN', 'General', None), ('GER', 'Geriatrics', None), ('CARD', 'Cardiology', 'ecg'),
    ('RESP', 'Pulmonology', 'oxygen'), ('WOUND', 'Wound care', 'wound_kit'), ('PALL', 'Palliative care', 'infusion_pump'),
]
SPEC_EQ = {c: e for c, _, e in SPECIALTIES}
CONDITIONS = {
    'GEN': [('I10', 'Essential hypertension'), ('E11.9', 'Type 2 diabetes mellitus'),
           ('J06.9', 'Acute upper respiratory infection'), ('K59.0', 'Constipation')],
    'GER': [('F03', 'Dementia, unspecified'), ('M81.0', 'Age-related osteoporosis'), ('R26.8', 'Gait abnormality')],
    'CARD': [('I50.9', 'Heart failure'), ('I48.9', 'Atrial fibrillation'), ('I25.1', 'Coronary artery disease')],
    'RESP': [('J44.1', 'COPD with acute exacerbation'), ('J18.9', 'Pneumonia'), ('J45.9', 'Asthma')],
    'WOUND': [('L89.1', 'Pressure ulcer, stage 2'), ('E11.621', 'Diabetic foot ulcer'), ('T81.4', 'Post-procedure wound infection')],
    'PALL': [('C34.9', 'Lung cancer, palliative care'), ('C18.9', 'Colon cancer, palliative care'), ('R52', 'Chronic pain')],
}
DRUGS = {
    'GEN': [('Amlodipine', '5 mg', 'once daily'), ('Metformin', '500 mg', 'twice daily'), ('Acetaminophen', '500 mg', 'every 6 h as needed')],
    'GER': [('Donepezil', '5 mg', 'once nightly'), ('Calcium carbonate', '600 mg', 'twice daily'), ('Vitamin D3', '1000 IU', 'once daily')],
    'CARD': [('Furosemide', '40 mg', 'once daily'), ('Apixaban', '5 mg', 'twice daily'), ('Bisoprolol', '2.5 mg', 'once daily')],
    'RESP': [('Tiotropium inhaler', '18 mcg', 'once daily'), ('Amoxicillin', '500 mg', 'three times daily'), ('Salbutamol inhaler', '100 mcg', 'as needed')],
    'WOUND': [('Silver sulfadiazine cream', '1%', 'daily dressing'), ('Cephalexin', '500 mg', 'four times daily')],
    'PALL': [('Morphine oral solution', '5 mg', 'every 4 h as needed'), ('Ondansetron', '4 mg', 'every 8 h as needed')],
}
EQUIPMENT = [  # id, name, type
    (1, 'Portable ECG monitor', 'ecg'), (2, 'Portable oxygen concentrator', 'oxygen'), (3, 'Wound care kit', 'wound_kit'),
    (4, 'Infusion pump', 'infusion_pump'), (5, 'AED defibrillator', 'aed'), (6, 'Vital signs monitor', 'vitals'),
]
# car -> {equipment_id: status}
CAR_EQ = {
    1: {5: 'ok', 6: 'ok', 1: 'ok', 2: 'ok'},
    2: {5: 'ok', 6: 'ok', 2: 'ok', 3: 'ok'},               # car 2 can take car 1's afternoon (RESP) visits (RT-010)
    3: {5: 'ok', 6: 'ok', 1: 'ok', 4: 'ok'},
    4: {5: 'ok', 6: 'ok', 3: 'ok', 2: 'ok'},
    5: {5: 'ok', 6: 'ok', 2: 'ok', 3: 'ok'},
    6: {5: 'ok', 6: 'ok', 2: 'ok', 1: 'broken'},          # broken ECG
    7: {5: 'ok', 6: 'ok', 3: 'ok', 2: 'expired'},         # expired oxygen: car 7 can't serve RESP (GFR-008)
}
CAR_ZONE = {1: 'N', 2: 'N', 3: 'E', 4: 'E', 5: 'X', 6: 'X', 7: 'N'}

SURNAMES = '陳林黃張李王吳劉蔡楊許鄭謝郭洪曾邱廖賴徐周葉蘇莊呂江何蕭羅高潘簡朱鍾彭'
GIVEN = '怡君雅婷志明家豪淑芬美玲建宏冠宇俊傑宗翰承恩詠晴思妤柏翰品妍子涵宇軒佳穎文雄秀英國華玉蘭金鳳春梅'
used_names = set()


# Names are written in Hanyu Pinyin (surname first), e.g. "Chen Yijun". The Chinese characters are
# only used to draw realistic name combinations.
PINYIN = {
    '陳': 'Chen', '林': 'Lin', '黃': 'Huang', '張': 'Zhang', '李': 'Li', '王': 'Wang', '吳': 'Wu', '劉': 'Liu',
    '蔡': 'Cai', '楊': 'Yang', '許': 'Xu', '鄭': 'Zheng', '謝': 'Xie', '郭': 'Guo', '洪': 'Hong', '曾': 'Zeng',
    '邱': 'Qiu', '廖': 'Liao', '賴': 'Lai', '徐': 'Xu', '周': 'Zhou', '葉': 'Ye', '蘇': 'Su', '莊': 'Zhuang',
    '呂': 'Lyu', '江': 'Jiang', '何': 'He', '蕭': 'Xiao', '羅': 'Luo', '高': 'Gao', '潘': 'Pan', '簡': 'Jian',
    '朱': 'Zhu', '鍾': 'Zhong', '彭': 'Peng',
    '怡': 'yi', '君': 'jun', '雅': 'ya', '婷': 'ting', '志': 'zhi', '明': 'ming', '家': 'jia', '豪': 'hao',
    '淑': 'shu', '芬': 'fen', '美': 'mei', '玲': 'ling', '建': 'jian', '宏': 'hong', '冠': 'guan', '宇': 'yu',
    '俊': 'jun', '傑': 'jie', '宗': 'zong', '翰': 'han', '承': 'cheng', '恩': 'en', '詠': 'yong', '晴': 'qing',
    '思': 'si', '妤': 'yu', '柏': 'bo', '品': 'pin', '妍': 'yan', '子': 'zi', '涵': 'han', '軒': 'xuan',
    '佳': 'jia', '穎': 'ying', '文': 'wen', '雄': 'xiong', '秀': 'xiu', '英': 'ying', '國': 'guo', '華': 'hua',
    '玉': 'yu', '蘭': 'lan', '金': 'jin', '鳳': 'feng', '春': 'chun', '梅': 'mei',
}


def pinyin_name(zh):
    return f"{PINYIN[zh[0]]} {(PINYIN[zh[1]] + PINYIN[zh[2]]).capitalize()}"


def name():
    while True:
        n = R.choice(SURNAMES) + R.choice(GIVEN) + R.choice(GIVEN)
        if n not in used_names and n[1] != n[2]:
            used_names.add(n)
            return pinyin_name(n)


def phone():
    return f'09{R.randint(10, 99)}-{R.randint(100, 999)}-{R.randint(100, 999)}'


def rand_point(box):
    w, s, e, n = box
    return round(R.uniform(w, e), 6), round(R.uniform(s, n), 6)


# ============================================================ build rows
locations = []
def add_location(kind, lon, lat, address):
    lid = len(locations) + 1
    locations.append(dict(location_id=lid, address=address, location_type=kind,
                          geom=S(f'ST_SetSRID(ST_MakePoint({lon}, {lat}), 4326)')))
    return lid


def synthetic_address(zone_key):
    return f"Synthetic address, {ZONES[zone_key]['district']} District, Hsinchu City"


depot = {z: add_location('depot', *rand_point(ZONES[z]['box']), f"Home-care depot, {ZONES[z]['district']} District, Hsinchu City (synthetic)") for z in ZONES}
# One hospital (FR v3, ADM-002): hospital appointments happen here and every doctor works here.
hospital_location = add_location('clinic', 120.9640, 24.8160, f"{HOSPITAL}, Synthetic address, North District, Hsinchu City")
clinic_rows = [dict(clinic_id=1, name=HOSPITAL, phone='03-5123456', location_id=hospital_location)]

# doctors: per zone GEN + 3 others; schedule type A or B (hospital-only doctors: H); 5 days a week (DAYS_OFF below)
DOC_SPECS = {'N': ['GEN', 'GER', 'CARD', 'RESP'], 'E': ['GEN', 'CARD', 'WOUND', 'PALL'], 'X': ['GEN', 'GER', 'RESP', 'WOUND']}
# Doctor-car pairing (FR v4, ADM-002): each doctor has a morning and an afternoon block every day.
# In a home-visit block the doctor rides in the named car; the other block is at the hospital
# (hospital appointments and remote calls). A car carries at most one doctor at a time.
# Per zone: car A has a doctor in the morning and the afternoon, car B only in the morning, so car B
# is a standby car in the afternoon (RT-010 can move car A's visits to it; GFR-013 needs a doctor
# assigned when it is dispatched). The fourth doctor of a zone works at the hospital only.
# doctor_id -> (block, car): block 0 = morning, 1 = afternoon
HOME_BLOCK = {1: (0, 1), 2: (0, 2), 4: (1, 1),       # North: car 1 = GEN am + RESP pm, car 2 = GER am; CARD hospital only
              5: (0, 3), 7: (0, 4), 8: (1, 3),       # East: car 3 = GEN am + PALL pm, car 4 = WOUND am; CARD hospital only
              9: (0, 5), 11: (0, 6), 12: (1, 5)}     # Xiangshan: car 5 = GEN am + WOUND pm, car 6 = RESP am; GER hospital only
# Team update 2026-12-20: bookings are made for a time window, the same for every doctor. The TIMES_*
# grids below only place the stories inside a window (and keep the random draws, so ids stay the same).
WINDOWS = [(510, 720), (810, 1020)]   # morning 08:30-12:00, afternoon 13:30-17:00


def window_of_t(t):
    """The window of a grid time (minutes after midnight): before 13:30 morning (as SQL time_window_of)."""
    return 'morning' if t < 810 else 'afternoon'


TIMES_A = [(540, 720), (840, 1020)]   # 09:00-12:00, 14:00-17:00
TIMES_B = [(510, 690), (810, 990)]   # 08:30-11:30, 13:30-16:30
doctors = []
for z in 'NEX':
    for k, sp in enumerate(DOC_SPECS[z]):
        did = len(doctors) + 1
        times = TIMES_A if did % 2 else TIMES_B
        doctors.append(dict(doctor_id=did, full_name=name(), license_no=f'SYN-DOC-{did:04d}', specialty_code=sp,
                            phone=phone(), email=f'dr{did:02d}@example.com', clinic_id=1,
                            practice_area_id=ZONES[z]['practice'], zone=z, times=times))
# Weekly roster in half-day sessions, as hospitals run clinics. Days are counted from the load day, k = 0..6.
# The demo loads on a Monday (12/21), so k 0 = Monday ... k 5 = Saturday, k 6 = Sunday; loaded on another day,
# the week starts that day. Each doctor keeps one morning and one afternoon block (TIMES_A / TIMES_B, hospital-
# only doctors TIMES_H); SESSIONS says which of them they work on each day. A doctor's home-visit block is in
# the car named in HOME_BLOCK; a shuttle takes the doctor to that car's depot (no hospital stop in the route).
# - General works 5 days, the weekend included (open clinic days), in two teams per zone: doctors 1, 5, 9
#   (home visits mornings, hospital afternoons) Mon-Thu + Sat; doctors 13, 14, 15 (hospital mornings, home visits
#   afternoons) Mon-Wed, Fri + Sun. Mon-Wed both teams work, so every service is open morning and afternoon.
# - Specialists work 3 or 4 sessions a week. Home visits fall on Monday and Tuesday (today's and tomorrow's demo
#   rounds) and one more day.
# - Cardiology and geriatrics at the hospital (3, 6, 10) work 10:00-13:30 and 14:30-17:00, so a doctor is at the
#   hospital over lunch every day.
# - Doctors 16-18, the on-call team: nights only, 17:00 to 09:00 the next morning (24-hour cover, GFR-013).
TIMES_H = [(600, 810), (870, 1020)]
for d in doctors:
    if d['doctor_id'] not in HOME_BLOCK:
        d['times'] = TIMES_H
BOTH = {0, 1}
FM_A, FM_B = (0, 1, 2, 3, 5), (0, 1, 2, 4, 6)
SESSIONS = {
    1: {k: BOTH for k in FM_A}, 5: {k: BOTH for k in FM_A}, 9: {k: BOTH for k in FM_A},
    13: {k: BOTH for k in FM_B}, 14: {k: BOTH for k in FM_B}, 15: {k: BOTH for k in FM_B},
    2: {0: {0}, 1: {0}, 2: {1}, 3: {0}, 5: {1}},  # geriatrics, North: home visits car 2 Mon, Tue, Thu; clinic Wed, Sat pm
    4: {0: {1}, 1: {1}, 2: {0}, 4: {1}},          # pulmonology, North: home visits car 1 Mon, Tue, Fri; clinic Wed am
    7: {0: {0}, 1: {0}, 3: {1}, 4: {0}},          # wound care, East: home visits car 4 Mon, Tue, Fri; clinic Thu pm
    8: {0: {1}, 1: {1}, 3: {1}, 4: {0}},          # palliative, East: home visits car 3 Mon, Tue, Thu; clinic Fri am
    11: {0: {0}, 1: {0}, 2: {1}, 3: {0}},         # pulmonology, Xiangshan: home visits car 6 Mon, Tue, Thu; clinic Wed pm
    12: {0: {1}, 1: {1}, 2: {0}, 4: {1}},         # wound care, Xiangshan: home visits car 5 Mon, Tue, Fri; clinic Wed am
    3: {0: {0}, 2: {0}, 5: {0}},                  # cardiology, North: Mon, Wed, Sat 10:00-13:30
    6: {1: {0}, 3: {0}, 6: BOTH},                 # cardiology, East: Tue, Thu 10:00-13:30; Sun all day
    10: {2: {1}, 4: BOTH},                        # geriatrics, Xiangshan: Wed 14:30-17:00; Fri all day
    16: {}, 17: {}, 18: {},
}
# More doctors, fixed values (no random draws), so the names and ids of everyone else stay the same.
# 13-15: the second General team; they ride car 7 (new, North), car 4 and car 6 in the afternoon, so
# car 2 stays free in the afternoon as the North standby car (RT-010). 16-18: the night on-call team.
EXTRA_CAR = 7
EXTRA_DOCS = []
for did, z, nm, times, home in [(13, 'N', 'Su Yating', TIMES_B, (1, EXTRA_CAR)), (14, 'E', 'Peng Zhihao', TIMES_B, (1, 4)),
                                (15, 'X', 'Zhou Meiling', TIMES_B, (1, 6)),
                                (16, 'N', 'Luo Jianguo', TIMES_H, None), (17, 'N', 'Gao Shuhua', TIMES_H, None),
                                (18, 'N', 'Lai Zongxian', TIMES_H, None)]:
    EXTRA_DOCS.append(dict(doctor_id=did, full_name=nm, license_no=f'SYN-DOC-{did:04d}', specialty_code='GEN',
                           phone=f'0912-{did:03d}-{did:03d}', email=f'dr{did:02d}@example.com', clinic_id=1,
                           practice_area_id=ZONES[z]['practice'], zone=z, times=times))
    if home: HOME_BLOCK[did] = home
ONCALL_TEAM = (16, 17, 18)
# Night on call k: 17:00 on day k to 09:00 on day k + 1; 2 or 3 nights a week each.
NIGHTS = {0: 16, 1: 17, 2: 18, 3: 16, 4: 17, 5: 18, 6: 18}
NIGHT_END = '09:00'
# Lunch on call k (team update 2026-12-20): every doctor works the same two windows, so 12:00-13:30 has
# no regular hours. A General doctor who works that day stays at the hospital for emergencies (24/7 cover,
# GFR-013). Team 1 (1, 5, 9) works Mon-Thu + Sat, team 2 (13, 14, 15) Mon-Wed, Fri + Sun.
LUNCH = {0: 1, 1: 5, 2: 9, 3: 1, 4: 13, 5: 5, 6: 14}
LUNCH_START, LUNCH_END = '12:00', '13:30'
CAR7_DAYS = sorted(SESSIONS[13])


def works(did, day, block=None):
    """Does the doctor work on that day (in that block: 0 = morning, 1 = afternoon)?"""
    blocks = SESSIONS[did].get(day % 7, ())
    return bool(blocks) if block is None else block in blocks


def day_grid(did, day, home):
    """The doctor's 30-minute start times that day, for home visits (home=True) or at the hospital."""
    hb = HOME_BLOCK.get(did)
    return [m for k in SESSIONS[did].get(day % 7, ()) if (hb is not None and hb[0] == k) == home
            for m in block_grid(DOC[did], k)]


def block_grid(d, block):
    a, b = d['times'][block]
    return list(range(a, b, 30))


home_grid, hosp_grid, car_of = {}, {}, {}
for d in doctors + EXTRA_DOCS:
    did = d['doctor_id']
    hb = HOME_BLOCK.get(did)
    home_grid[did] = block_grid(d, hb[0]) if hb else []
    car_of[did] = hb[1] if hb else None
    hosp_grid[did] = [m for k in range(len(d['times'])) if not hb or k != hb[0] for m in block_grid(d, k)]
DOC = {d['doctor_id']: d for d in doctors + EXTRA_DOCS}

# patients
patients = []
MINORS = {7: '2018-05-14', 20: '2014-09-02', 33: '2010-03-21'}
for pid in range(1, 41):
    z = 'N' if pid <= 14 else 'E' if pid <= 28 else 'X'
    specs = DOC_SPECS[z]
    need = 'GEN' if pid in MINORS else R.choices(specs, weights=[4, 2, 2, 2])[0]
    if pid in MINORS:
        bd = MINORS[pid]
    elif pid % 9 == 0:
        bd = f'{R.randint(1968, 1990)}-{R.randint(1, 12):02d}-{R.randint(1, 28):02d}'
    else:
        bd = f'{R.randint(1931, 1958)}-{R.randint(1, 12):02d}-{R.randint(1, 28):02d}'
    minor = pid in MINORS
    p = dict(patient_id=pid, full_name=name(), birth_date=bd, phone=None if minor else phone(),
             email=None if minor else f'pt{pid:02d}@example.com', national_id_hash=sha('SYNTHETIC-NATIONAL-ID', pid),
             identity_verified_at=T(-R.randint(100, 200), 600),
             emergency_contact_name=None if minor else name(), emergency_contact_phone=None if minor else phone(),
             guardian_name=name() if minor else None, guardian_phone=phone() if minor else None,
             zone=z, need=need, minor=minor)
    if pid == 25: p['phone'] = None; p['email'] = None      # no phone, no login: admin acts on their behalf
    patients.append(p)
P = {p['patient_id']: p for p in patients}

home = {}
patient_locations = []
for p in patients:
    z = p['zone']
    if p['patient_id'] == 5:   # moved two months ago
        old = add_location('home', *rand_point(ZONES[z]['box']), synthetic_address(z))
        patient_locations.append(dict(patient_id=5, location_id=old, label='previous home', is_primary=False,
                                      valid_from=T(-400, 600), valid_to=T(-60, 600)))
    lid = add_location('home', *rand_point(ZONES[z]['box']), synthetic_address(z))
    home[p['patient_id']] = lid
    patient_locations.append(dict(patient_id=p['patient_id'], location_id=lid, label='home', is_primary=True,
                                  valid_from=T(-400 if p['patient_id'] != 5 else -60, 600), valid_to=None))
    if p['patient_id'] == 9:
        sec = add_location('home', *rand_point(ZONES[z]['box']), synthetic_address(z))
        patient_locations.append(dict(patient_id=9, location_id=sec, label="daughter's home (weekends)", is_primary=False,
                                      valid_from=T(-200, 600), valid_to=None))
# Other places some patients spend time (SD-001): work, a day care centre, a relative's home.
# Fixed points (no random numbers), so the rest of the demo data stays the same.
PLACES = {
    'work_N': ('other', 120.9600, 24.8240, 'Office building, Synthetic address, North District, Hsinchu City'),
    'work_E': ('other', 121.0050, 24.7800, 'Office park, Synthetic address, East District, Hsinchu City'),
    'daycare_N': ('other', 120.9550, 24.8180, 'Day care centre for seniors, Synthetic address, North District, Hsinchu City'),
    'daycare_E': ('other', 120.9900, 24.8000, 'Day care centre for seniors, Synthetic address, East District, Hsinchu City'),
    'daycare_X': ('other', 120.9350, 24.7700, 'Day care centre for seniors, Synthetic address, Xiangshan District, Hsinchu City'),
    'family_E': ('home', 121.0100, 24.7900, synthetic_address('E')),
}
place = {k: add_location(*v) for k, v in PLACES.items()}
for pid, key, label in [(9, 'work_N', 'work (weekdays)'), (18, 'work_E', 'work (weekdays)'), (27, 'work_E', 'work (weekdays)'),
                        (36, 'work_E', 'work (weekdays)'), (3, 'daycare_N', 'day care centre (weekdays)'),
                        (16, 'daycare_E', 'day care centre (weekdays)'), (30, 'daycare_X', 'day care centre (Mon, Wed, Fri)'),
                        (22, 'family_E', "son's home (some weekends)")]:
    patient_locations.append(dict(patient_id=pid, location_id=place[key], label=label, is_primary=False,
                                  valid_from=T(-200, 600), valid_to=None))
for i, r in enumerate(patient_locations, 1): r['patient_location_id'] = i
park = add_location('emergency', *rand_point(ZONES['E']['box']), 'Riverside park, Synthetic address, East District, Hsinchu City')
# More places where emergencies happen away from home (RT-005)
market_E = add_location('emergency', 120.9950, 24.7950, 'Traditional market, Synthetic address, East District, Hsinchu City')
market_N = add_location('emergency', 120.9625, 24.8300, 'Morning market, Synthetic address, North District, Hsinchu City')
station_E = add_location('emergency', 120.9860, 24.8050, 'Railway station plaza, Synthetic address, East District, Hsinchu City')
bikepath_X = add_location('emergency', 120.9300, 24.7900, 'Seaside bike path, Synthetic address, Xiangshan District, Hsinchu City')

# patrol cars
cars = []
for c in range(1, 7):
    z = CAR_ZONE[c]
    lon, lat = rand_point(ZONES[z]['box'])
    cars.append(dict(patrol_car_id=c, plate_number=f'SYN-{1000 + c}', vehicle_model=R.choice(['Toyota HiAce home-care van', 'Ford Transit home-care van']),
                     status='unavailable' if c == 6 else 'en_route' if c == 2 else 'idle',
                     current_geom=S(f'ST_SetSRID(ST_MakePoint({lon}, {lat}), 4326)'),
                     last_seen_at=NOW("- interval '2 hours'") if c == 6 else NOW(f"- interval '{c} minutes'"),
                     depot_location_id=depot[z]))
# Car 7 (North): the afternoon car of doctor 13 on the days doctor 13 works. Fixed values, so the other rows stay the same.
cars.append(dict(patrol_car_id=EXTRA_CAR, plate_number='SYN-1007', vehicle_model='Toyota HiAce home-care van', status='idle',
                 current_geom=S('ST_SetSRID(ST_MakePoint(120.9575, 24.8230), 4326)'), last_seen_at=NOW("- interval '7 minutes'"),
                 depot_location_id=depot['N']))

# crew: car c -> crew 2c-1 (driver), 2c (paramedic/nurse); 13,14 evening crew; 15 inactive
crew = []
for i in range(1, 16):
    role = 'driver' if i % 2 else ('paramedic' if i % 4 == 0 else 'nurse')
    if i == 13: role = 'nurse'
    if i == 14: role = 'paramedic'
    crew.append(dict(crew_member_id=i, full_name=name(), role=role, license_no=f'SYN-CREW-{i:04d}', phone=phone(),
                     status='inactive' if i == 15 else 'active'))
# 24-hour emergency cover: crew 16-19 drive car 2 at night (22:30-07:30); crew 20-21 run car 7. Fixed values,
# so the random draws of every other row stay the same.
EXTRA_CREW = [dict(crew_member_id=16, full_name='Lin Jiahao', role='driver', license_no='SYN-CREW-0016',
                   phone='0912-160-016', status='active'),
              dict(crew_member_id=17, full_name='Cai Yuting', role='nurse', license_no='SYN-CREW-0017',
                   phone='0912-170-017', status='active'),
              dict(crew_member_id=18, full_name='Wu Jianhong', role='driver', license_no='SYN-CREW-0018',
                   phone='0912-180-018', status='active'),
              dict(crew_member_id=19, full_name='Zheng Yawen', role='nurse', license_no='SYN-CREW-0019',
                   phone='0912-190-019', status='active'),
              # crew 20 + 21: car 7, afternoons 12:30-17:30 on doctor 13's days
              dict(crew_member_id=20, full_name='Yang Guanyu', role='driver', license_no='SYN-CREW-0020',
                   phone='0912-200-020', status='active'),
              dict(crew_member_id=21, full_name='Xie Pinyan', role='nurse', license_no='SYN-CREW-0021',
                   phone='0912-210-021', status='active')]
# Two night teams take turns, night on, night off: crew 16 + 17 on even days, crew 18 + 19 on odd days.
NIGHT_CAR = 2

# users
users = [dict(user_id=1, username='admin', role='admin', doctor_id=None, crew_member_id=None, patient_id=None),
         dict(user_id=2, username='custodian', role='custodian', doctor_id=None, crew_member_id=None, patient_id=None)]
doc_user, crew_user, pat_user = {}, {}, {}
for d in doctors:
    uid = len(users) + 1; doc_user[d['doctor_id']] = uid
    users.append(dict(user_id=uid, username=f"dr{d['doctor_id']:02d}", role='doctor', doctor_id=d['doctor_id'], crew_member_id=None, patient_id=None))
for c in crew:
    uid = len(users) + 1; crew_user[c['crew_member_id']] = uid
    users.append(dict(user_id=uid, username=f"crew{c['crew_member_id']:02d}", role='crew', doctor_id=None, crew_member_id=c['crew_member_id'], patient_id=None))
for p in patients:
    if p['minor'] or p['patient_id'] == 25: continue
    uid = len(users) + 1; pat_user[p['patient_id']] = uid
    users.append(dict(user_id=uid, username=f"pt{p['patient_id']:02d}", role='patient', doctor_id=None, crew_member_id=None, patient_id=p['patient_id']))
for c in EXTRA_CREW:     # after the patients, so the other user ids stay the same
    uid = len(users) + 1; crew_user[c['crew_member_id']] = uid
    users.append(dict(user_id=uid, username=f"crew{c['crew_member_id']:02d}", role='crew', doctor_id=None, crew_member_id=c['crew_member_id'], patient_id=None))
for d in EXTRA_DOCS:    # last, for the same reason
    uid = len(users) + 1; doc_user[d['doctor_id']] = uid
    users.append(dict(user_id=uid, username=f"dr{d['doctor_id']:02d}", role='doctor', doctor_id=d['doctor_id'], crew_member_id=None, patient_id=None))
doctors += EXTRA_DOCS
for u in users:
    u['password_hash'] = PASSWORD_HASH
    u['is_active'] = u['username'] != 'crew15'
ADMIN, CUSTODIAN = 1, 2


def submitter(pid):
    return pat_user.get(pid, ADMIN)


# ============================================================ appointments
doc_busy, car_busy, pat_busy = set(), set(), set()
prev_doctor = {}
appointments = []


def car_ok(car, day, t, spec):
    eq = SPEC_EQ[spec]
    if eq and not any(EQUIPMENT[e - 1][2] == eq and st == 'ok' for e, st in CAR_EQ[car].items()):
        return False
    return all((car, day, t + k) not in car_busy for k in (-30, 0, 30))


def new_appointment(pid, doc, car, day, t, modality, status, triage=None, location=None):
    doc_busy.add((doc, day, t)); pat_busy.add((pid, day))
    if car: car_busy.add((car, day, t))
    prev_doctor.setdefault(pid, doc)
    if location is None:
        location = hospital_location if modality == 'Hospital' else home[pid]
    a = dict(appointment_id=len(appointments) + 1, patient_id=pid, doctor_id=doc, patrol_car_id=car,
             location_id=location, day=day, t=t, modality=modality, status=status,
             triage_level=triage or R.choice([2, 3, 3]), spec=P[pid]['need'], care_request_id=None,
             video_link=VIDEO_BASE + sha('room', len(appointments) + 1)[:10] if modality == 'Remote' else None,
             slot=True)
    appointments.append(a)
    return a


def book(pid, day, modality, status, car=None, triage=None, avoid_cars=()):
    """Home visits (Offline) use the doctor's home-visit block and its car (the patient never picks the car);
    hospital appointments and remote calls use the doctor's hospital block and no car (FR v3/v4)."""
    p = P[pid]
    if (pid, day) in pat_busy: return None
    z = p['zone']
    zone_docs = [d for d in doctors if d['zone'] == z]
    if modality == 'Offline':
        riders = [d for d in zone_docs if car_of[d['doctor_id']] and (car is None or car_of[d['doctor_id']] == car)
                  and car_of[d['doctor_id']] not in avoid_cars]
        docs = [d for d in riders if d['specialty_code'] == p['need']] or [d for d in riders if d['specialty_code'] == 'GEN'] or \
               (riders if car else [])
    else:
        docs = [d for d in zone_docs if d['specialty_code'] == p['need']] or [d for d in zone_docs if d['specialty_code'] == 'GEN']
    docs = sorted(docs, key=lambda d: (d['doctor_id'] != prev_doctor.get(pid), R.random()))
    for d in docs:
        did = d['doctor_id']
        times = day_grid(did, day, modality == 'Offline')      # empty on a day off
        R.shuffle(times)
        for t in times:
            if (did, day, t) in doc_busy: continue
            c = car_of[did] if modality == 'Offline' else None
            if c and not car_ok(c, day, t, p['need']): continue
            return new_appointment(pid, did, c, day, t, modality, status, triage)
    return None


# Route-planning demo (SD-003): four morning home visits on car 1 (doctor 1) three days after loading,
# booked in the order of the shortest road route (pgr_TSP). Reserved first, added last.
ROUTE_DEMO_DAY = 3
ROUTE_DEMO = [(10, 540), (3, 570), (2, 600), (6, 630)]
for pid, t in ROUTE_DEMO:
    doc_busy.add((1, ROUTE_DEMO_DAY, t)); car_busy.add((1, ROUTE_DEMO_DAY, t)); pat_busy.add((pid, ROUTE_DEMO_DAY))

# Stored emergency example (RT-005/006/007, GFR-013), on day -2 (the last Saturday): car 1 with doctor 1 on its morning round.
# A phoned-in emergency at 10:40 puts car 1 on the way; doctor 1 attends. Team update 2026-12-20: the car's
# own visits stay on its route after the emergency stop: the 11:00 and 11:30 visits are late, each moves down
# one queue number (the urgent visit takes #3) and their patients get an arrival-time notice. Fixed times, so
# it reads correctly whenever the seed is loaded.
EMERGENCY_DAY = -2     # the last Saturday when the seed is loaded on a Monday (doctor 1 works Saturdays)
EMERGENCY_VISITS = [(4, 570, 'done'), (9, 600, 'done'), (13, 660, 'done'), (11, 690, 'done')]
for pid, t, _ in EMERGENCY_VISITS:
    doc_busy.add((1, EMERGENCY_DAY, t)); car_busy.add((1, EMERGENCY_DAY, t)); pat_busy.add((pid, EMERGENCY_DAY))
pids = [p['patient_id'] for p in patients]


def any_modality():
    r = R.random()
    return 'Offline' if r < 0.6 else 'Remote' if r < 0.8 else 'Hospital'


for day in range(-30, 0):
    for _ in range(R.choice([1, 2, 2, 3])):
        book(R.choice(pids), day, any_modality(), 'cancelled' if R.random() < 0.1 else 'done')


def book_for_car(day, car, n, block=None):
    """n home visits on one car that day (block 0 = morning, 1 = afternoon, None = either)."""
    z = CAR_ZONE[car]
    cand = [p for p in pids if P[p]['zone'] == z]
    R.shuffle(cand)
    got = 0
    for pid in cand:
        if got == n: break
        if (pid, day) in pat_busy: continue
        riders = [d for d in doctors if car_of[d['doctor_id']] == car and works(d['doctor_id'], day, HOME_BLOCK[d['doctor_id']][0]) and (block is None or HOME_BLOCK[d['doctor_id']][0] == block)]
        for d in sorted(riders, key=lambda d: (d['specialty_code'] not in (P[pid]['need'], 'GEN'), d['doctor_id'])):
            times = [t for t in day_grid(d['doctor_id'], day, True) if (d['doctor_id'], day, t) not in doc_busy and car_ok(car, day, t, P[pid]['need'])]
            if times:
                new_appointment(pid, d['doctor_id'], car, day, times[0], 'Offline', 'confirmed'); got += 1   # earliest free time, so every planned visit fits
                break
    assert got == n, (day, car, n, got)


# today: car 1 also has afternoon visits (a live emergency after 12:00 changes its route, RT-007);
# tomorrow: car 1 has afternoon visits that car 2 (standby, no doctor) can take over if car 1 breaks down (RT-010)
for day, plan in [(0, [(1, 0, 2), (1, 1, 3), (2, 0, 2), (3, None, 3), (4, 0, 2), (5, None, 2), (6, 0, 2), (7, 1, 2)]),
                  (1, [(1, 0, 2), (1, 1, 3), (2, 0, 2), (3, None, 2), (4, 0, 1), (5, None, 2), (6, 0, 2), (7, 1, 2)])]:
    for car, block, n in plan: book_for_car(day, car, n, block)
    for modality in ('Remote', 'Remote', 'Hospital', 'Hospital'): book(R.choice(pids), day, modality, 'confirmed')
for day in range(2, 15):
    for _ in range(R.choice([1, 2, 2, 3])):
        book(R.choice(pids), day, any_modality(), R.choice(['confirmed', 'requested']))
# one rescheduled visit: the old booking stays as history
resched_old = next(a for a in appointments if a['day'] in (2, 3, 4) and a['status'] in ('confirmed', 'requested') and a['modality'] == 'Offline')
resched_old['status'] = 'rescheduled'
resched_new = None
for day in (6, 7, 8, 9):
    resched_new = book(resched_old['patient_id'], day, 'Offline', 'confirmed')
    if resched_new: break

# the stored emergency (day -2): car 1's morning round and the urgent visit without a slot. The 11:00 visit is
# late, not moved (team update 2026-12-20); its patient also has a follow-up home visit two days after loading
# (kept so every later id stays the same).
emergency_visits = [new_appointment(pid, 1, 1, EMERGENCY_DAY, t, 'Offline', st, triage=3) for pid, t, st in EMERGENCY_VISITS]
late_visit = next(a for a in emergency_visits if a['t'] == 660)
followup = None
for t in day_grid(1, 2, True):     # doctor 1 on car 1, two days after loading
    if (1, 2, t) not in doc_busy and car_ok(1, 2, t, P[late_visit['patient_id']]['need']) and (late_visit['patient_id'], 2) not in pat_busy:
        followup = new_appointment(late_visit['patient_id'], 1, 1, 2, t, 'Offline', 'confirmed', triage=3)
        break
assert followup, 'no free time for the follow-up visit'
A = {a['appointment_id']: a for a in appointments}
active = ('confirmed', 'requested')

# doctor unavailable tomorrow (RT-008/RT-012): the East or Xiangshan doctor with the most bookings tomorrow,
# so car 1's afternoon visits tomorrow stay free for the car-breakdown demo
tomorrow = [a for a in appointments if a['day'] == 1 and a['status'] in active]
sick_doc = max({a['doctor_id'] for a in tomorrow if DOC[a['doctor_id']]['zone'] != 'N'},
               key=lambda d: (sum(a['doctor_id'] == d for a in tomorrow), -d))

# ============================================================ care requests
care_requests = []
def add_request(pid, day, t0, t1, modality, status, spec, sub_day, pref=None):
    rid = len(care_requests) + 1
    care_requests.append(dict(request_id=rid, patient_id=pid, location_id=hospital_location if modality == 'Hospital' else home[pid], modality=modality,
                              window_start=T(day, t0), window_end=T(day, t1), specialty_code=spec,
                              preferred_doctor_id=pref, notes=R.choice([None, 'Please call before arriving.', 'Elevator is out of order, 3rd floor.', 'Daughter will be present.']),
                              status=status, submitted_by=submitter(pid), submitted_at=T(sub_day, R.choice([540, 600, 780, 900]))))
    return rid


for a in appointments:
    if a['day'] < 0 and R.random() < 0.5 or a['day'] >= 0 and R.random() < 0.7 or a is resched_new or a is resched_old:
        if a is resched_new and resched_old['care_request_id']:
            a['care_request_id'] = resched_old['care_request_id']; continue
        a['care_request_id'] = add_request(a['patient_id'], a['day'], max(a['t'] - 90, 480), min(a['t'] + 120, 1080), a['modality'],
                                           'cancelled' if a['status'] == 'cancelled' else 'booked', a['spec'],
                                           a['day'] - R.randint(2, 6), prev_doctor.get(a['patient_id']) if R.random() < 0.3 else None)
# Open requests for the booking demo (GFR-007..011), one per day from day +3. The first one is the
# integration tests' home-visit request: a North patient needing the General department, GEN (doctor 1, car 1).
def pick(zone, need, taken):
    return next(p for p in pids if P[p]['zone'] == zone and P[p]['need'] == need and p in pat_user and p not in taken
                and p not in [x for x, _ in ROUTE_DEMO])


open_requests, _taken = [], set()
for k, (zone, need, modality) in enumerate([('N', 'GEN', 'Offline'), ('E', 'WOUND', 'Offline'), ('N', 'CARD', 'Remote'),
                                             ('E', 'CARD', 'Hospital'), ('X', 'RESP', 'Offline')]):
    pid = pick(zone, need, _taken); _taken.add(pid)
    open_requests.append(add_request(pid, (3, 4, 7, 8, 10)[k], 540, 1020, modality, 'open', need, -1))   # days the needed doctor works
for pid in R.sample(pids, 2):
    add_request(pid, 5, 540, 720, 'Offline', 'cancelled', P[pid]['need'], -4)

# ============================================================ emergency alerts and dispatches
def first(pred):
    return next(p for p in pids if pred(P[p]))


# Stored example, day -2 (see EMERGENCY_VISITS): a family member phones at 10:40; the admin enters the
# alert; car 1 (doctor 1 on board) is proposed first and confirmed; doctor 1 attends (GFR-013); the 11:00 and
# 11:30 visits stay on the route and are late (RT-007, RT-011).
em_pid = first(lambda p: p['zone'] == 'N' and p['patient_id'] in pat_user
               and all((p['patient_id'], d) not in pat_busy for d in (EMERGENCY_DAY, 0)))
urgent_visit = new_appointment(em_pid, 1, 1, EMERGENCY_DAY, 650, 'Offline', 'done', triage=1, location=market_N)
urgent_visit.update(slot=False, minutes=40)      # 10:50-11:30, created outside the doctor's slots
A = {a['appointment_id']: a for a in appointments}
_q = lambda pred, taken: first(lambda p: pred(p) and p['patient_id'] in pat_user and p['patient_id'] not in taken)
alerts = [
    dict(alert_id=1, patient_id=em_pid, location_id=market_N, urgency_level=1,
         description='Collapsed at the morning market, chest pain and sweating.', raised_by=ADMIN,
         reported_at=T(EMERGENCY_DAY, 640), status='resolved', source='phone', caller_name=name(), caller_relationship='family',
         appointment_id=urgent_visit['appointment_id'], assigned_doctor_id=1, doctor_assigned_at=T(EMERGENCY_DAY, 643)),
]
_p2 = _q(lambda p: p['zone'] == 'E', {em_pid})
_p3 = _q(lambda p: p['zone'] == 'E', {em_pid, _p2})
_p4 = _q(lambda p: p['zone'] == 'X', {em_pid, _p2, _p3})
alerts += [
    dict(alert_id=2, patient_id=_p2, location_id=park, urgency_level=3, description='Alarm call by mistake during a walk.',
         raised_by=ADMIN, reported_at=T(-3, 1000), status='cancelled', source='phone', caller_name=P[_p2]['full_name'],
         caller_relationship='self', appointment_id=None, assigned_doctor_id=None, doctor_assigned_at=None),
    dict(alert_id=3, patient_id=_p3, location_id=station_E, urgency_level=2,
         description='Fainted at the railway station; woke up quickly and family took them home.', raised_by=ADMIN,
         reported_at=T(-6, 1010), status='cancelled', source='phone', caller_name=name(), caller_relationship='family',
         appointment_id=None, assigned_doctor_id=None, doctor_assigned_at=None),
    dict(alert_id=4, patient_id=_p4, location_id=bikepath_X, urgency_level=3,
         description='Dizzy after a long bike ride; felt better after resting and drinking water.', raised_by=doc_user[9],
         reported_at=T(-11, 960), status='cancelled', source='doctor', caller_name=None, caller_relationship=None,
         appointment_id=None, assigned_doctor_id=None, doctor_assigned_at=None),
]
dispatches = [
    dict(dispatch_id=1, alert_id=1, patrol_car_id=1, proposal_rank=1, est_minutes=6.5, status='completed', proposed_at=T(EMERGENCY_DAY, 641),
         confirmed_by=ADMIN, confirmed_at=T(EMERGENCY_DAY, 642), acknowledged_at=T(EMERGENCY_DAY, 643)),
    dict(dispatch_id=2, alert_id=1, patrol_car_id=2, proposal_rank=2, est_minutes=9.0, status='rejected', proposed_at=T(EMERGENCY_DAY, 641),
         confirmed_by=None, confirmed_at=None, acknowledged_at=None),
]

# ============================================================ routes (today, tomorrow, day -2)
routes, stops = [], []
route_ids = {}


def visits(car, day):
    return sorted([a for a in appointments if a['patrol_car_id'] == car and a['day'] == day and a['slot']
                   and a['status'] in ('confirmed', 'requested', 'done')], key=lambda a: a['t'])


def add_route(car, day, version, active_, reason, supersedes=None, delay=None, unreachable_seq=None, arrived=False, vs=None):
    """A stored route. Team update 2026-12-20: one round trip per time window: the depot when the window opens,
    the window's visits (in booked order), back to the depot. `delay` makes visits from the 2nd on late;
    `unreachable_seq` marks the n-th visit (counting visits only) unreachable."""
    rid = len(routes) + 1
    routes.append(dict(route_id=rid, patrol_car_id=car, route_date=D(day), version=version, is_active=active_, reason=reason,
                       supersedes_route_id=supersedes, computed_at=T(day, 420) if day > 0 else NOW(f"- interval '{(3 - version) * 30} minutes'") if day == 0 else T(day, 420)))
    vs = vs or visits(car, day)
    seq, n = -1, 0

    def stop(location_id, appointment_id, eta, delay_minutes=None, reachable=True):
        nonlocal seq
        seq += 1
        stops.append(dict(route_id=rid, stop_seq=seq, location_id=location_id, appointment_id=appointment_id, alert_id=None,
                          eta=eta, delay_minutes=delay_minutes, arrived_at=eta if arrived and reachable else None,
                          reachable=reachable))

    for k, (w_start, _) in enumerate(WINDOWS):
        block = [a for a in vs if (a['t'] < 810) == (k == 0)]
        if not block:
            continue
        stop(depot[CAR_ZONE[car]], None, T(day, w_start))                         # leaves the depot
        last = w_start
        for a in block:
            n += 1
            late = delay if delay and n >= 2 else None
            at = max(a['t'] - 5, w_start + 10)                                     # not before the car leaves
            stop(a['location_id'], a['appointment_id'], T(day, at, f'{late} minutes') if late else T(day, at),
                 delay_minutes=float(late) if late else None, reachable=n != unreachable_seq)
            last = at + 30 + (late or 0)
        stop(depot[CAR_ZONE[car]], None, T(day, last + 15))                        # back to the depot
    return rid


route_ids['car1_v1'] = add_route(1, 0, 1, False, 'planned', unreachable_seq=2)
route_ids['car1_v2'] = add_route(1, 0, 2, True, 'traffic', supersedes=route_ids['car1_v1'], delay=6)
route_ids['car3_v1'] = add_route(3, 0, 1, True, 'planned', delay=12)       # congestion not yet handled (RT-003 demo)
for car in (2, 4, 5, 7): add_route(car, 0, 1, True, 'planned')               # car 6 is at the garage (RT-009)
for car in (1, 2, 3, 4, 5, 7): add_route(car, 1, 1, True, 'planned')
for car in range(2, 8):
    if visits(car, EMERGENCY_DAY): add_route(car, EMERGENCY_DAY, 1, True, 'planned', arrived=True)
# day -2: emergency on car 1: the planned round, then version 2 with the emergency first and the 11:00 visit moved
route_ids['em_v1'] = add_route(1, EMERGENCY_DAY, 1, False, 'planned', arrived=True, vs=emergency_visits)
rid = len(routes) + 1
routes.append(dict(route_id=rid, patrol_car_id=1, route_date=D(EMERGENCY_DAY), version=2, is_active=True, reason='emergency',
                   supersedes_route_id=route_ids['em_v1'], computed_at=T(EMERGENCY_DAY, 642)))
route_ids['em_v2'] = rid
v_done = [a for a in emergency_visits if a['t'] < 640]
v_late = [a for a in emergency_visits if a['t'] > 640]           # 11:00 and 11:30: stay on the route, late
LATE_MINUTES = {660: 45, 690: 50}                                   # after the urgent visit (10:50-11:30)
em_stops = [(depot['N'], None, None, T(EMERGENCY_DAY, 510), None)]
em_stops += [(a['location_id'], a['appointment_id'], None, T(EMERGENCY_DAY, a['t'] - 5), None) for a in v_done]
em_stops += [(market_N, None, 1, T(EMERGENCY_DAY, 650), None)]
em_stops += [(a['location_id'], a['appointment_id'], None, T(EMERGENCY_DAY, a['t'] - 5, f"{LATE_MINUTES[a['t']]} minutes"),
              float(LATE_MINUTES[a['t']])) for a in v_late]
em_stops += [(depot['N'], None, None, T(EMERGENCY_DAY, 690 - 5 + LATE_MINUTES[690] + 25 + 15), None)]   # back to the depot
for seq, (loc, appt, alert_id, eta, delay) in enumerate(em_stops):
    stops.append(dict(route_id=rid, stop_seq=seq, location_id=loc, appointment_id=appt, alert_id=alert_id, eta=eta,
                      delay_minutes=delay, arrived_at=eta, reachable=True))
for i, s in enumerate(stops, 1): s['route_stop_id'] = i

# ============================================================ clinical records
diagnoses, meds, updates, evidence = [], [], [], []
signed_hours = {}


def add_diagnosis(pid, doc, appt, modality, at, status='current', signed=True, trial=False):
    did = len(diagnoses) + 1
    code, disease = R.choice(CONDITIONS[P[pid]['need']])
    d = dict(diagnosis_id=did, patient_id=pid, doctor_id=doc, appointment_id=appt, modality=modality, diagnosed_at=at,
             symptoms=R.choice(['Fatigue and reduced appetite for a week.', 'Shortness of breath on exertion.', 'Swelling of both ankles.',
                                'Wound on the left heel, slow healing.', 'Intermittent dizziness when standing.', 'Cough with yellow sputum.']),
             icd10_code=code, disease_name=disease, summary=f'Home visit assessment: {disease.lower()}. Condition stable, follow-up planned.',
             treatment=R.choice(['Medication adjusted; review in two weeks.', 'Dressing changed; family taught wound care.', 'Continue current therapy; monitor vital signs daily.']),
             status=status, identity_check_method=R.choice(['NHI card checked in person', 'Video call: ID card shown and face matched', 'Known patient, verified with date of birth and address']),
             record_hash=sha('diagnosis', did, pid, code), signature_type='doctor' if signed else None,
             doctor_signature=('sig:' + sha('signature', did)[:48]) if signed else None,
             signed_at=S(f"({at} + interval '{R.randint(1, 6)} hours')") if signed else None, is_human_trial=trial)
    diagnoses.append(d)
    for drug in R.sample(DRUGS[P[pid]['need']], R.randint(0, 2)):
        meds.append(dict(diagnosis_id=did, drug_name=drug[0], dose=drug[1], frequency=drug[2], duration_days=R.choice([7, 14, 30, 90])))
    return d


done = [a for a in appointments if a['status'] == 'done' and a is not late_visit]   # late_visit: added last, below
for a in done:
    add_diagnosis(a['patient_id'], a['doctor_id'], a['appointment_id'], a['modality'], T(a['day'], a['t'] + 25),
                  status='past' if a['day'] < -20 and R.random() < 0.5 else 'current')
# two overdue unsigned records (DM-005) + one fresh unsigned one
for d in [x for x in diagnoses if x['appointment_id'] and A[x['appointment_id']]['day'] in (-6, -4)][:2]:
    d.update(signature_type=None, doctor_signature=None, signed_at=None)
fresh = max((a for a in done if a['day'] < 0), key=lambda a: (a['day'], a['t']))
add_diagnosis(fresh['patient_id'], fresh['doctor_id'], None, 'Remote', NOW("- interval '3 hours'"), signed=False)

adults = [p for p in pids if not P[p]['minor'] and int(P[p]['birth_date'][:4]) < 1960]
YEARS7 = 7 * 365 + 2
old_patients = R.sample(adults, 9)
expiring = add_diagnosis(old_patients[0], prev_doctor.get(old_patients[0], 1), None, 'Offline', T(-YEARS7 + 18, 630), status='past')      # retention ends in ~2-3 weeks (DM-002)
expired = add_diagnosis(old_patients[1], prev_doctor.get(old_patients[1], 1), None, 'Offline', T(-YEARS7 - 45, 630), status='past')       # retention ended (DM-003/004)
for pid in old_patients[2:8]:
    add_diagnosis(pid, prev_doctor.get(pid, 1), None, R.choice(['Offline', 'Remote']), T(-R.randint(300, 2400), 600), status='past')
trial = add_diagnosis(old_patients[8], prev_doctor.get(old_patients[8], 1), None, 'Offline', T(-500, 600), status='past', trial=True)
minor_diag = add_diagnosis(7, prev_doctor.get(7, 1), None, 'Remote', T(-700, 600), status='past')
# More removal examples (DM-002 ... DM-004): two more expired records with their photos and videos, and an
# old record of a child that is past 7 years but still kept, because the 7 years count from age 18.
_more_old = [p for p in adults if p not in old_patients][:2]
expired2 = add_diagnosis(_more_old[0], prev_doctor.get(_more_old[0], 1), None, 'Offline', T(-YEARS7 - 120, 600), status='past')
expired3 = add_diagnosis(_more_old[1], prev_doctor.get(_more_old[1], 1), None, 'Remote', T(-YEARS7 - 400, 660), status='past')
child_kept = add_diagnosis(33, prev_doctor.get(33, 1), None, 'Offline', T(-9 * 365, 600), status='past')
# Records whose keeping period ended only recently: 7, 30 and 90 days ago (DM-003: removable now).
_recent_old = [p for p in adults if p not in old_patients and p not in _more_old][:3]
recently_expired = [add_diagnosis(pid_, prev_doctor.get(pid_, 1), None, mod_, T(-YEARS7 - days_, 600 + 30 * k_), status='past')
                    for k_, (pid_, days_, mod_) in enumerate(zip(_recent_old, (7, 30, 90), ('Offline', 'Remote', 'Offline')))]
for d in diagnoses:
    if d['status'] == 'past':
        updates.append(dict(diagnosis_id=d['diagnosis_id'], updated_by=doc_user[d['doctor_id']], changed_at=S(f"least({d['diagnosed_at']} + interval '{R.randint(20, 60)} days', now() - interval '1 day')"),
                            previous_status='current', new_status='past', notes='Resolved at follow-up visit.'))

# evidence files
def add_evidence(diag=None, appt=None, uploader=None, ftype='image', captured=None, integrity='ok', pid=None):
    eid = len(evidence) + 1
    big = ftype == 'video'
    evidence.append(dict(evidence_id=eid, diagnosis_id=diag, appointment_id=appt, uploaded_by=uploader, file_type=ftype,
                         storage_uri=f'evidence://seed/{sha("uri", eid)[:24]}.enc', sha256=sha('file', eid),
                         size_bytes=R.randint(5_000_000, 80_000_000) if big else R.randint(150_000, 3_000_000),
                         mime_type='video/mp4' if big else 'image/jpeg', captured_at=captured,
                         stored_at=S(f"({captured} + interval '{R.randint(1, 30)} minutes')"), encryption_key_id='kek-synthetic-2026',
                         integrity_status=integrity, last_verified_at=NOW("- interval '1 day'"),
                         retention_until=S(f"retention_date('{ftype}', ({captured})::date, (SELECT birth_date FROM patient WHERE patient_id = {pid}))")))
    return eid


R.choice([p for p in pat_user if P[p]['zone'] == 'N'])   # (draw kept, so the later random rows stay the same)
recording_withdrawn = 8     # story 10: patient 8 has withdrawn recording consent; pt01 still has it (story 12)
recent = [d for d in diagnoses if d['appointment_id'] and A[d['appointment_id']]['day'] >= -20]
for d in recent[:10]:
    for _ in range(R.randint(1, 2)):
        add_evidence(diag=d['diagnosis_id'], uploader=doc_user[d['doctor_id']], ftype=R.choice(['image', 'image', 'video']),
                     captured=S(f"({d['diagnosed_at']} - interval '10 minutes')"), pid=d['patient_id'])
evidence[1]['integrity_status'] = 'mismatch'
evidence[4]['integrity_status'] = 'missing'
upcoming = [a for a in appointments if 1 <= a['day'] <= 6 and a['status'] in active and a['patient_id'] in pat_user and a['patient_id'] != recording_withdrawn]
patient_uploads = []
for a in upcoming[:4]:
    patient_uploads.append(add_evidence(appt=a['appointment_id'], uploader=pat_user[a['patient_id']], ftype=R.choice(['image', 'video']),
                                        captured=NOW(f"- interval '{R.randint(2, 30)} hours'"), pid=a['patient_id']))
old_img_expired = add_evidence(diag=expired['diagnosis_id'], uploader=doc_user[expired['doctor_id']], captured=expired['diagnosed_at'], pid=expired['patient_id'])
add_evidence(diag=expiring['diagnosis_id'], uploader=doc_user[expiring['doctor_id']], captured=expiring['diagnosed_at'], pid=expiring['patient_id'])
for d_, kinds in ((expired2, ('image', 'video')), (expired3, ('video',)), (child_kept, ('image',)),
                  (recently_expired[0], ('image',)), (recently_expired[1], ('video',)), (recently_expired[2], ('image', 'video'))):
    for k_ in kinds:
        add_evidence(diag=d_['diagnosis_id'], uploader=doc_user[d_['doctor_id']], ftype=k_, captured=d_['diagnosed_at'], pid=d_['patient_id'])

# consents (RD-006, DM-006, DM-007)
consents = []
PURPOSES = [('clinical_care', 'Diagnosis and treatment during home and remote visits', 'Medical Care Act / PDPA Art. 6: written consent for medical records'),
            ('remote_recording', 'Recording images and video for remote diagnosis', 'PDPA Art. 6: written consent'),
            ('record_sharing', 'Sharing records with another care provider', 'PDPA Art. 6: written consent')]
for p in patients:
    pid = p['patient_id']
    rel = 'guardian' if p['minor'] else ('agent' if pid in (12, 31) else 'self')
    who = p['guardian_name'] if p['minor'] else (name() if rel == 'agent' else p['full_name'])
    meth = 'paper_scanned' if rel != 'self' else R.choice(['e_signature', 'checkbox'])
    base = dict(patient_id=pid, appointment_id=None, given_by_name=who, relationship=rel, method=meth)
    consents.append(dict(base, consent_type='diagnosis', purpose_code='clinical_care', given_at=T(-150, 600), withdrawn_at=None))
    if R.random() < 0.85 or pid == recording_withdrawn or any(e['uploaded_by'] == pat_user.get(pid) for e in evidence):
        consents.append(dict(base, consent_type='recording', purpose_code='remote_recording', given_at=T(-150, 605),
                             withdrawn_at=T(-5, 900) if pid == recording_withdrawn else None))
    if R.random() < 0.2:
        consents.append(dict(base, consent_type='sharing', purpose_code='record_sharing', given_at=T(-90, 610), withdrawn_at=None))
# patients who upload need active recording consent; make sure it exists
for e in evidence:
    if e['appointment_id']:
        pid = A[e['appointment_id']]['patient_id']
        if not any(c['patient_id'] == pid and c['consent_type'] == 'recording' and not c['withdrawn_at'] for c in consents):
            consents.append(dict(patient_id=pid, appointment_id=e['appointment_id'], given_by_name=P[pid]['full_name'], relationship='self',
                                 method='checkbox', consent_type='recording', purpose_code='remote_recording', given_at=T(-10, 600), withdrawn_at=None))

# consent.proof (RD-006): what was signed, ticked or scanned. Set after the random draws, so the other rows stay the same.
for c in consents:
    c['proof'] = f"Synthetic consent ({c['method']}) given by {c['given_by_name']}."

acks = []
for p in patients:
    acks.append(dict(patient_id=p['patient_id'], notice_version=1, acknowledged_at=T(-160 + p['patient_id'], 600)))
    if p['patient_id'] % 8 != 3:
        acks.append(dict(patient_id=p['patient_id'], notice_version=2, acknowledged_at=T(-R.randint(1, 9), 700)))

# access log (RD-009)
access = []
for d in diagnoses:
    if d['diagnosis_id'] in (expiring['diagnosis_id'], expired['diagnosis_id'], expired2['diagnosis_id'], expired3['diagnosis_id'], child_kept['diagnosis_id'],
                             *[r['diagnosis_id'] for r in recently_expired]) or R.random() < 0.6:
        at = d['diagnosed_at']
        access.append(dict(user_id=doc_user[d['doctor_id']], diagnosis_id=d['diagnosis_id'], evidence_id=None, action='edit', outcome='allowed',
                           purpose_code='clinical_care', accessed_at=S(f"({at} + interval '5 minutes')"), ip_address=f'10.20.{d["doctor_id"]}.{R.randint(2, 250)}'))
        if d['patient_id'] in pat_user and R.random() < 0.6:
            access.append(dict(user_id=pat_user[d['patient_id']], diagnosis_id=d['diagnosis_id'], evidence_id=None, action='view', outcome='allowed',
                               purpose_code='clinical_care', accessed_at=S(f"({at} + interval '{R.randint(1, 5)} days')"), ip_address=f'192.168.{R.randint(0, 9)}.{R.randint(2, 250)}'))
for e in evidence:
    access.append(dict(user_id=e['uploaded_by'], diagnosis_id=e['diagnosis_id'], evidence_id=e['evidence_id'], action='upload', outcome='allowed',
                       purpose_code='remote_recording', accessed_at=e['stored_at'], ip_address=f'10.30.0.{R.randint(2, 250)}'))
e0 = evidence[0]
access += [
    dict(user_id=doc_user[doctors[0]['doctor_id']], diagnosis_id=e0['diagnosis_id'], evidence_id=e0['evidence_id'], action='download', outcome='allowed', purpose_code='clinical_care', accessed_at=NOW("- interval '2 days'"), ip_address='10.20.1.15'),
    dict(user_id=pat_user[_p2], diagnosis_id=next(d['diagnosis_id'] for d in diagnoses if d['patient_id'] != _p2), evidence_id=None, action='view', outcome='denied', purpose_code=None, accessed_at=NOW("- interval '1 day'"), ip_address='192.168.3.77'),
    dict(user_id=CUSTODIAN, diagnosis_id=expired['diagnosis_id'], evidence_id=None, action='view', outcome='allowed', purpose_code='clinical_care', accessed_at=NOW("- interval '3 days'"), ip_address='10.10.0.5'),
    dict(user_id=CUSTODIAN, diagnosis_id=None, evidence_id=patient_uploads[0], action='delete', outcome='denied', purpose_code=None, accessed_at=NOW("- interval '2 days'"), ip_address='10.10.0.5'),
]

destruction_requests = [
    dict(request_id=1, diagnosis_id=expired['diagnosis_id'], evidence_id=None, requested_by=CUSTODIAN, requested_at=NOW("- interval '3 days'"), status='pending', decided_by=None, decided_at=None),
    dict(request_id=2, diagnosis_id=None, evidence_id=patient_uploads[0], requested_by=uploader if (uploader := evidence[patient_uploads[0] - 1]['uploaded_by']) else ADMIN,
         requested_at=NOW("- interval '2 days'"), status='rejected', decided_by=CUSTODIAN, decided_at=NOW("- interval '2 days' + interval '1 hour'")),
    dict(request_id=3, diagnosis_id=900001, evidence_id=None, requested_by=CUSTODIAN, requested_at=T(-40, 600), status='done', decided_by=CUSTODIAN, decided_at=T(-39, 600)),
]
destruction_logs = [dict(record_type='diagnosis', record_id=900001, file_sha256=None, destroyed_at=T(-39, 630), approved_by=CUSTODIAN,
                         method='Row deleted; linked evidence files crypto-shredded (key destroyed) and overwritten')]

# ============================================================ real-time: unavailability, traffic, notifications, plan changes
# Team update 2026-12-20: a doctor is unavailable for whole time windows (here both, 08:30-17:00); cars and crew any times.
unavail = [
    dict(unavailability_id=1, doctor_id=sick_doc, patrol_car_id=None, crew_member_id=None, starts_at=T(1, WINDOWS[0][0]), ends_at=T(1, WINDOWS[1][1]), reason='Sick leave', created_by=ADMIN),
    dict(unavailability_id=2, doctor_id=None, patrol_car_id=6, crew_member_id=None, starts_at=T(0, 420), ends_at=T(2, 420), reason='Engine warning light; vehicle at the garage', created_by=ADMIN),
    dict(unavailability_id=3, doctor_id=None, patrol_car_id=None, crew_member_id=4, starts_at=T(3, 480), ends_at=T(3, 1080), reason='Annual leave (still on the car 2 roster: conflict to resolve)', created_by=ADMIN),
]
notifications = []
def notify(uid, appt, kind, payload, read=False, response=None, created=None):
    if uid is None: return
    notifications.append(dict(recipient_user_id=uid, appointment_id=appt, kind=kind, payload=payload,
                              created_at=created or NOW("- interval '20 minutes'"), read_at=NOW("- interval '10 minutes'") if read else None, response=response))


for a in visits(3, 0)[1:]:
    notify(pat_user.get(a['patient_id']), a['appointment_id'], 'eta_change', {'delay_minutes': 12, 'reason': 'congestion', 'route_id': route_ids['car3_v1']})
# the day -2 emergency (GFR-013, RT-007, RT-011): the doctor and crew of car 1, the moved booking, the late visit
_em = {'alert_id': 1, 'appointment_id': urgent_visit['appointment_id'], 'patrol_car_id': 1, 'urgency_level': 1}
notify(doc_user[1], urgent_visit['appointment_id'], 'dispatch', {**_em, 'message': 'Emergency: join the patrol car for an urgent home visit.'},
       read=True, created=T(EMERGENCY_DAY, 643))
for c in (1, 2):
    notify(crew_user[c], urgent_visit['appointment_id'], 'dispatch', {**_em, 'doctor_id': 1, 'message': 'Emergency dispatch.'},
           read=True, created=T(EMERGENCY_DAY, 643))
for a in v_late:   # RT-011: the late visits' patients get the new arrival time (moved by 15+ minutes)
    notify(pat_user.get(a['patient_id']), a['appointment_id'], 'eta_change',
           {'delay_minutes': LATE_MINUTES[a['t']], 'reason': 'emergency', 'route_id': route_ids['em_v2'],
            'old_eta': T(EMERGENCY_DAY, a['t'] - 5), 'new_eta': T(EMERGENCY_DAY, a['t'] - 5, f"{LATE_MINUTES[a['t']]} minutes"),
            'message': 'The patrol car\'s planned arrival time changed.'}, read=True, created=T(EMERGENCY_DAY, 643))
for k, a in enumerate([a for a in tomorrow if a['doctor_id'] == sick_doc]):
    notify(pat_user.get(a['patient_id']), a['appointment_id'], 'doctor_unavailable',
           {'doctor_id': sick_doc, 'options': 'GET /api/appointments/%d/alternatives' % a['appointment_id']},
           read=k == 0, response='accepted' if k == 0 else None)
for a in [a for a in appointments if a['patrol_car_id'] == 6 and a['day'] in (0, 1) and a['status'] in active]:
    notify(pat_user.get(a['patient_id']), a['appointment_id'], 'reassignment', {'patrol_car_id': 6, 'reason': 'car unavailable', 'proposal': 'pending admin approval'})
for p in patients:
    if p['patient_id'] % 8 == 3:
        notify(pat_user.get(p['patient_id']), None, 'other', {'message': 'A new privacy notice (version 2) needs your acknowledgement.'})

plan_changes = [
    dict(trigger_type='traffic', trigger_ref='traffic_event:1', old_plan={'route_id': route_ids['car1_v1'], 'version': 1},
         new_plan={'route_id': route_ids['car1_v2'], 'version': 2, 'note': 'detour around road block'}, approved_by=ADMIN, changed_at=NOW("- interval '45 minutes'")),
    dict(trigger_type='alert', trigger_ref='emergency_alert:1',
         old_plan={'doctor_id': 1, 'patrol_car_id': 1, 'bookings': []},
         new_plan={'urgent_appointment_id': urgent_visit['appointment_id'], 'doctor_id': 1, 'patrol_car_id': 1, 'doctor_was_in_car': True,
                   'moved': [], 'note': "the car's own visits stay on its route (RT-007)"},
         approved_by=ADMIN, changed_at=T(EMERGENCY_DAY, 643)),
    dict(trigger_type='alert', trigger_ref='emergency_alert:1', old_plan={'route_id': route_ids['em_v1'], 'version': 1},
         new_plan={'route_id': route_ids['em_v2'], 'version': 2, 'inserted_stop': 'alert 1 first', 'delayed': [a['appointment_id'] for a in v_late],
                   'queue': 'urgent visit #3; the 11:00 and 11:30 visits move down one (#4, #5)'},
         approved_by=ADMIN, changed_at=T(EMERGENCY_DAY, 642)),
    dict(trigger_type='car_unavailable', trigger_ref='resource_unavailability:2', old_plan={'patrol_car_id': 6},
         new_plan={'status': 'proposal pending', 'affected_appointments': [a['appointment_id'] for a in appointments if a['patrol_car_id'] == 6 and a['day'] in (0, 1)]},
         approved_by=None, changed_at=NOW("- interval '2 hours'")),
    dict(trigger_type='manual', trigger_ref=f"appointment:{resched_old['appointment_id']}", old_plan={'appointment_id': resched_old['appointment_id']},
         new_plan={'appointment_id': resched_new['appointment_id'] if resched_new else None, 'note': 'patient asked for a later date'}, approved_by=ADMIN, changed_at=T(-2, 700)),
]

# ============================================================ write SQL
emit('-- Synthetic demo data for the ADB home-care system (SY-005). GENERATED by make_seed.py; do not edit by hand.')
emit('-- Every person, phone, ID and record here is fake. Dates are relative to the day you run this (Asia/Taipei).')
emit('-- Run after schema_tables.sql and 20_reference_data.sql (and, optionally, hsinchu_roads.sql).')
emit('-- It EMPTIES the data tables first (keeps retention_rule, processing_purpose, privacy_notice and the road network).')
emit(f'-- All demo logins use the password "{PASSWORD}" (stored as an Argon2id hash): admin, custodian, dr01-dr18, crew01-crew21, pt01-pt40 (not every number exists).')
emit()
emit("SET client_encoding = 'UTF8';")
emit('BEGIN;')
emit("""CREATE FUNCTION pg_temp.day(d int) RETURNS date LANGUAGE sql STABLE AS
  $$ SELECT (now() AT TIME ZONE 'Asia/Taipei')::date + d $$;
CREATE FUNCTION pg_temp.ts(d int, t time) RETURNS timestamptz LANGUAGE sql STABLE AS
  $$ SELECT ((now() AT TIME ZONE 'Asia/Taipei')::date + d + t) AT TIME ZONE 'Asia/Taipei' $$;""")
emit()
TRUNC = ['access_log', 'auth_log', 'backup_log', 'destruction_log', 'destruction_request', 'evidence_file', 'diagnosis_update',
         'diagnosis_medication', 'diagnosis', 'consent', 'notice_ack', 'notification', 'plan_change_log', 'route_stop', 'route',
         'traffic_event', 'dispatch', 'emergency_alert', 'appointment', 'care_request', 'car_equipment', 'car_crew_assignment',
         'patrol_schedule', 'resource_unavailability', 'doctor_slot', 'doctor_availability', 'patient_location', 'app_user',
         'patrol_car', 'equipment', 'crew_member', 'doctor', 'patient', 'clinic', 'location', 'area', 'specialty',
         'live_edge_speed', 'tdx_section_map', 'graph_sync_outbox']
emit('TRUNCATE ' + ', '.join(TRUNC) + ' RESTART IDENTITY CASCADE;')
emit()
emit('-- reference data (kept if 20_reference_data.sql already loaded it)')
insert('retention_rule', ['record_kind', 'min_years', 'years_after_majority', 'basis', 'effective_from'],
       [dict(record_kind=k, min_years=7, years_after_majority=7, basis='Medical Care Act Art. 70', effective_from='1900-01-01') for k in ('diagnosis', 'image', 'video')],
       ' ON CONFLICT (record_kind, effective_from) DO NOTHING')
insert('processing_purpose', ['purpose_code', 'description', 'lawful_basis'],
       [dict(purpose_code=a, description=b, lawful_basis=c) for a, b, c in PURPOSES], ' ON CONFLICT (purpose_code) DO NOTHING')
insert('privacy_notice', ['notice_version', 'body', 'published_at'], [
    dict(notice_version=1, body='Privacy notice v1 (synthetic): purpose, data categories, use, retention period and your rights.', published_at=T(-365, 0)),
    dict(notice_version=2, body='Privacy notice v2 (synthetic): adds recording of images and video for remote diagnosis.', published_at=T(-10, 0))],
    ' ON CONFLICT (notice_version) DO NOTHING')

emit('-- people, places, resources')
insert('specialty', ['specialty_code', 'name', 'required_equipment_type'], [dict(specialty_code=a, name=b, required_equipment_type=c) for a, b, c in SPECIALTIES])
insert('area', ['area_id', 'area_name', 'area_type', 'required_from', 'required_to', 'geom'],
       [dict(area_id=i, area_name=nm, area_type=ty, required_from=f, required_to=t,
             geom=S(f"ST_GeomFromText('MULTIPOLYGON((({w} {s_}, {e} {s_}, {e} {n}, {w} {n}, {w} {s_})))', 4326)"))
        for i, nm, ty, f, t, (w, s_, e, n) in AREAS])
insert('location', ['location_id', 'address', 'location_type', 'geom'], locations)
emit("""-- With the Hsinchu road network loaded: move every location onto the nearest road node and give it a real street name.
DO $$
BEGIN
  IF to_regclass('public.ways_vertices_pgr') IS NULL THEN
    RAISE NOTICE 'No road network (ways_vertices_pgr): locations keep their generated coordinates.';
    RETURN;
  END IF;
  UPDATE location l SET geom = (SELECT v.the_geom FROM ways_vertices_pgr v ORDER BY v.the_geom <-> l.geom LIMIT 1);
  -- Street name of the nearest road: English (OSM name:en) when the map has one, otherwise the Chinese name.
  UPDATE location l SET address = regexp_replace(l.address, 'Synthetic address',
           concat_ws(', ', 'No. ' || ((l.location_id * 37) % 280 + 1),
                  (SELECT w.name FROM ways w WHERE w.name IS NOT NULL ORDER BY w.the_geom <-> l.geom LIMIT 1)))
   WHERE l.address LIKE '%Synthetic address%';
END $$;
""")
insert('clinic', ['clinic_id', 'name', 'phone', 'location_id'], clinic_rows)
insert('patient', ['patient_id', 'full_name', 'birth_date', 'phone', 'email', 'national_id_hash', 'identity_verified_at',
                   'emergency_contact_name', 'emergency_contact_phone', 'guardian_name', 'guardian_phone'], patients)
insert('doctor', ['doctor_id', 'full_name', 'license_no', 'specialty_code', 'phone', 'email', 'clinic_id', 'practice_area_id'], doctors)
insert('crew_member', ['crew_member_id', 'full_name', 'role', 'license_no', 'phone', 'status'], crew + EXTRA_CREW)
insert('equipment', ['equipment_id', 'name', 'equipment_type', 'description'],
       [dict(equipment_id=i, name=n, equipment_type=t, description=f'{n} (synthetic inventory)') for i, n, t in EQUIPMENT])
insert('patrol_car', ['patrol_car_id', 'plate_number', 'vehicle_model', 'status', 'current_geom', 'last_seen_at', 'depot_location_id'], cars)
insert('app_user', ['user_id', 'username', 'password_hash', 'role', 'doctor_id', 'crew_member_id', 'patient_id', 'is_active'], users)
insert('patient_location', ['patient_location_id', 'patient_id', 'location_id', 'label', 'is_primary', 'valid_from', 'valid_to'], patient_locations)

emit('-- schedules')
avail = []
def dow_of(k):
    """The day of the week of day k after loading (0 = Sunday, as PostgreSQL counts)."""
    return S(f'extract(dow FROM pg_temp.day({k}))::int')


for d in doctors:
    hb = HOME_BLOCK.get(d['doctor_id'])
    for k_, blocks in sorted(SESSIONS[d['doctor_id']].items()):
        for k in sorted(blocks):
            a, b = WINDOWS[k]       # team update 2026-12-20: weekly hours are whole time windows
            home_ = hb is not None and hb[0] == k
            avail.append(dict(doctor_id=d['doctor_id'], day_of_week=dow_of(k_), start_time=hm(a), end_time=hm(b), slot_type='regular',
                              setting='home_visit' if home_ else 'hospital', patrol_car_id=hb[1] if home_ else None))
# 24-hour emergency cover (GFR-013): the on-call doctor of night k is at the hospital from 17:00 on day k to
# 09:00 on day k + 1. Weekly hours stay inside one day, so "24:00" is written 23:59:59. Over lunch
# (12:00-13:30) the lunch on-call doctor (LUNCH) is at the hospital.
for k, did in NIGHTS.items():
    for kk, start, end in ((k, '17:00', '23:59:59'), (k + 1, '00:00', NIGHT_END)):
        avail.append(dict(doctor_id=did, day_of_week=dow_of(kk), start_time=start, end_time=end,
                          slot_type='emergency', setting='hospital', patrol_car_id=None))
for k, did in LUNCH.items():   # lunch on call: emergency hours between the two windows
    assert works(did, k), (k, did)
    avail.append(dict(doctor_id=did, day_of_week=dow_of(k), start_time=LUNCH_START, end_time=LUNCH_END,
                      slot_type='emergency', setting='hospital', patrol_car_id=None))
emit('-- weekly hours (ADM-002): hospital hours, or home-visit hours that name the car the doctor rides in')
insert('doctor_availability', ['doctor_id', 'day_of_week', 'start_time', 'end_time', 'slot_type', 'setting', 'patrol_car_id'], avail)
emit("""-- slots from 30 days ago to 14 days ahead, generated from the weekly hours (setting and car copied):
-- one slot per time window for regular hours (team update 2026-12-20), 30-minute slots for on-call hours
INSERT INTO doctor_slot (doctor_id, starts_at, ends_at, slot_type, setting, patrol_car_id)
SELECT a.doctor_id, pg_temp.ts(d, a.start_time), pg_temp.ts(d, a.end_time), a.slot_type, a.setting, a.patrol_car_id
  FROM doctor_availability a
 CROSS JOIN generate_series(-30, 14) d
 WHERE extract(dow FROM pg_temp.day(d)) = a.day_of_week AND a.slot_type = 'regular'
UNION ALL
SELECT a.doctor_id, pg_temp.ts(d, a.start_time) + make_interval(mins => 30 * m),
       pg_temp.ts(d, a.start_time) + make_interval(mins => 30 * m + 30), a.slot_type, a.setting, a.patrol_car_id
  FROM doctor_availability a
 CROSS JOIN generate_series(-30, 14) d
 CROSS JOIN LATERAL generate_series(0, floor(extract(epoch FROM a.end_time - a.start_time) / 1800)::int - 1) m
 WHERE extract(dow FROM pg_temp.day(d)) = a.day_of_week AND a.slot_type <> 'regular'
 ORDER BY 2, 1;
""")
psched = []
for c in range(1, 7):
    z = CAR_ZONE[c]
    for dow in range(7):
        psched.append(dict(patrol_car_id=c, area_id=ZONES[z]['patrol'], day_of_week=dow, start_time='08:00', end_time='18:00', coverage_type='routine'))
        if c in (1, 3):
            psched.append(dict(patrol_car_id=c, area_id=ZONES[z]['patrol'], day_of_week=dow, start_time='18:00', end_time='22:00', coverage_type='emergency'))
for dow in range(7):     # 24-hour emergency cover: the night car covers every patrol area 22:00-08:00
    for z in ZONES:
        psched.append(dict(patrol_car_id=NIGHT_CAR, area_id=ZONES[z]['patrol'], day_of_week=dow, start_time='22:00',
                           end_time='23:59:59', coverage_type='emergency'))
        psched.append(dict(patrol_car_id=NIGHT_CAR, area_id=ZONES[z]['patrol'], day_of_week=dow, start_time='00:00',
                           end_time='08:00', coverage_type='emergency'))
for k in CAR7_DAYS:   # car 7: North, the afternoons doctor 13 works
    psched.append(dict(patrol_car_id=EXTRA_CAR, area_id=ZONES['N']['patrol'], day_of_week=dow_of(k), start_time='13:00',
                       end_time='17:30', coverage_type='routine'))
emit('-- Xiangshan needs cover 07:00-22:00 but is only covered 08:00-18:00: a coverage gap for SD-006')
insert('patrol_schedule', ['patrol_car_id', 'area_id', 'day_of_week', 'start_time', 'end_time', 'coverage_type'], psched)
roster = ', '.join(f'({c},{2 * c - 1}),({c},{2 * c})' for c in range(1, 7))
emit(f"""-- crew shifts for 7 days back and 7 days ahead; crew 13 and 14 cover the evening emergency shifts of cars 1 and 3;
-- crew 20 and 21 run car 7 in the afternoon (12:30-17:30) on doctor 13's days; the night car (22:30-07:30) is driven by crew 16 + 17 and
-- crew 18 + 19 on alternate nights, so a car can be sent at any hour
INSERT INTO car_crew_assignment (patrol_car_id, crew_member_id, shift_start, shift_end)
SELECT r.car, r.crew, pg_temp.ts(d, '07:30'), pg_temp.ts(d, '18:30')
  FROM (VALUES {roster}) r(car, crew) CROSS JOIN generate_series(-7, 7) d
UNION ALL
SELECT r.car, r.crew, pg_temp.ts(d, '18:30'), pg_temp.ts(d, '22:30')
  FROM (VALUES (1, 13), (3, 14)) r(car, crew) CROSS JOIN generate_series(-7, 7) d
UNION ALL
SELECT {EXTRA_CAR}, r.crew, pg_temp.ts(d, '12:30'), pg_temp.ts(d, '17:30')
  FROM (VALUES (20), (21)) r(crew) CROSS JOIN generate_series(-7, 7) d
 WHERE (d % 7 + 7) % 7 IN ({', '.join(map(str, CAR7_DAYS))})
UNION ALL
SELECT {NIGHT_CAR}, CASE WHEN d % 2 = 0 THEN r.a ELSE r.b END, pg_temp.ts(d, '22:30'), pg_temp.ts(d + 1, '07:30')
  FROM (VALUES (16, 18), (17, 19)) r(a, b) CROSS JOIN generate_series(-8, 7) d
 ORDER BY 3, 1, 2;
""")
ce = []
for c, eqs in CAR_EQ.items():
    for e, st in eqs.items():
        ce.append(dict(patrol_car_id=c, equipment_id=e, quantity=2 if e == 3 else 1,
                       expiration_date=D(-10) if st == 'expired' else D(R.randint(60, 400)) if e in (2, 3, 4) else None, status=st))
insert('car_equipment', ['patrol_car_id', 'equipment_id', 'quantity', 'expiration_date', 'status'], ce)
insert('resource_unavailability', ['unavailability_id', 'doctor_id', 'patrol_car_id', 'crew_member_id', 'starts_at', 'ends_at', 'reason', 'created_by'], unavail)

emit('-- requests and bookings')
insert('care_request', ['request_id', 'patient_id', 'location_id', 'modality', 'window_start', 'window_end', 'specialty_code',
                        'preferred_doctor_id', 'notes', 'status', 'submitted_by', 'submitted_at'], care_requests)
for pid, t in ROUTE_DEMO:     # the route-planning demo visits (reserved above), so they get the last ids
    new_appointment(pid, 1, 1, ROUTE_DEMO_DAY, t, 'Offline', 'confirmed', triage=3)
# Team update 2026-12-20: a booking holds a time window, not an exact time. `t` (the 30-minute grid used to
# build the stories) only decides the window and, for home visits, the order; the booking gets the window's
# times. Queue numbers: hospital and remote by booking order (appointment id); home visits in the order of
# the car's active route (the emergency stop counts as its urgent visit), past ones by time, and none
# while no route plans them.
route_pos = {}
alert_appt = {al['alert_id']: al['appointment_id'] for al in alerts if al['appointment_id']}
for r in routes:
    if r['is_active']:
        for st in sorted((x for x in stops if x['route_id'] == r['route_id']), key=lambda x: x['stop_seq']):
            appt = st['appointment_id'] or alert_appt.get(st['alert_id'])
            if appt: route_pos[appt] = st['stop_seq']
queue_groups = {}
for a in appointments:
    a['time_window'] = window_of_t(a['t'])
    home_ = a['modality'] == 'Offline'
    if a['status'] in ('confirmed', 'requested', 'done') and a['time_window'] and (
            not home_ or a['status'] == 'done' or a['appointment_id'] in route_pos):
        queue_groups.setdefault((a['doctor_id'], a['day'], a['time_window'], home_), []).append(a)
for (_, _, _, home_), group in queue_groups.items():
    key = (lambda a: (route_pos.get(a['appointment_id'], 10_000), a['t'], a['appointment_id'])) if home_ else \
          (lambda a: a['appointment_id'])
    for q, a in enumerate(sorted(group, key=key), 1):
        a['queue_number'] = q
for a in appointments:
    a.setdefault('queue_number', None)
    k = 0 if a['time_window'] == 'morning' else 1
    if a['slot']:
        a['slot_id'] = S(f"(SELECT slot_id FROM doctor_slot WHERE doctor_id = {a['doctor_id']} "
                         f"AND starts_at = pg_temp.ts({a['day']}, '{hm(WINDOWS[k][0])}'))")
        a['scheduled_start'] = T(a['day'], WINDOWS[k][0])
        a['scheduled_end'] = T(a['day'], WINDOWS[k][1])
    else:                           # an emergency appointment has no slot (GFR-013) and keeps its real time
        a['slot_id'] = None
        a['scheduled_start'] = T(a['day'], a['t'])
        a['scheduled_end'] = T(a['day'], a['t'] + a.get('minutes', 30))
insert('appointment', ['appointment_id', 'patient_id', 'doctor_id', 'patrol_car_id', 'location_id', 'slot_id', 'care_request_id',
                       'modality', 'scheduled_start', 'scheduled_end', 'video_link', 'triage_level', 'status',
                       'time_window', 'queue_number'], appointments)
emit(f"""DO $$
BEGIN   -- every slot-based appointment found its slot, and the slot's setting and car match the booking (FR v4)
  IF EXISTS (SELECT 1 FROM appointment a LEFT JOIN doctor_slot s USING (slot_id)
              WHERE a.appointment_id <> {urgent_visit['appointment_id']} AND (s.slot_id IS NULL
                 OR s.setting <> CASE a.modality WHEN 'Offline' THEN 'home_visit' ELSE 'hospital' END
                 OR s.patrol_car_id IS DISTINCT FROM a.patrol_car_id)) THEN
    RAISE EXCEPTION 'seed: an appointment does not match its doctor slot';
  END IF;
END $$;
""")
insert('emergency_alert', ['alert_id', 'patient_id', 'location_id', 'urgency_level', 'description', 'raised_by', 'reported_at', 'status',
                           'source', 'caller_name', 'caller_relationship', 'appointment_id', 'assigned_doctor_id', 'doctor_assigned_at'], alerts)
insert('dispatch', ['dispatch_id', 'alert_id', 'patrol_car_id', 'proposal_rank', 'est_minutes', 'status', 'proposed_at', 'confirmed_by', 'confirmed_at', 'acknowledged_at'], dispatches)

emit('-- routes: straight lines between stops first; replaced by real road routes below when the road network exists')
insert('route', ['route_id', 'patrol_car_id', 'route_date', 'version', 'is_active', 'reason', 'supersedes_route_id', 'computed_at'], routes)
insert('route_stop', ['route_stop_id', 'route_id', 'stop_seq', 'location_id', 'appointment_id', 'alert_id', 'eta', 'delay_minutes', 'arrived_at', 'reachable'], stops)
v1, v2, c3 = route_ids['car1_v1'], route_ids['car1_v2'], route_ids['car3_v1']
emit(f"""UPDATE route r SET geom = g.line,
       distance_km = round((ST_Length(g.line::geography) * 1.3 / 1000)::numeric, 2),
       est_minutes = round((ST_Length(g.line::geography) * 1.3 / 1000 / 25 * 60)::numeric, 1)
  FROM (SELECT s.route_id, ST_MakeLine(array_agg(l.geom ORDER BY s.stop_seq)) line
          FROM route_stop s JOIN location l USING (location_id) GROUP BY s.route_id) g
 WHERE g.route_id = r.route_id;
-- car 1 version 2 bends around the road block on its 1st -> 2nd visit leg
UPDATE route SET geom = ST_AddPoint(geom, ST_SetSRID(ST_MakePoint(
         (ST_X(q.a) + ST_X(q.b)) / 2 - (ST_Y(q.b) - ST_Y(q.a)) / q.len * 0.004,
         (ST_Y(q.a) + ST_Y(q.b)) / 2 + (ST_X(q.b) - ST_X(q.a)) / q.len * 0.004), 4326), 2)
  FROM (SELECT a, b, greatest(sqrt(power(ST_X(b) - ST_X(a), 2) + power(ST_Y(b) - ST_Y(a), 2)), 1e-9) len
          FROM (SELECT ST_PointN(geom, 2) a, ST_PointN(geom, 3) b FROM route WHERE route_id = {v1}) p) q
 WHERE route_id = {v2};
""")
tev = [
    dict(traffic_event_id=1, event_type='roadblock', severity=4, is_blocked=True, cost_factor=1.0, source='manual', external_id=None,
         reported_by=crew_user[1], starts_at=NOW("- interval '50 minutes'"), ends_at=None,
         geom=S(f"(SELECT ST_Buffer(ST_LineInterpolatePoint(ST_MakeLine(ST_PointN(geom, 2), ST_PointN(geom, 3)), 0.5)::geography, 40)::geometry FROM route WHERE route_id = {v1})")),
    dict(traffic_event_id=2, event_type='congestion', severity=3, is_blocked=False, cost_factor=2.5, source='tdx', external_id='TDX-SIM-HSZ-0007',
         reported_by=None, starts_at=NOW("- interval '30 minutes'"), ends_at=NOW("+ interval '60 minutes'"),
         geom=S(f"(SELECT ST_Buffer(ST_LineInterpolatePoint(ST_MakeLine(ST_PointN(geom, 2), ST_PointN(geom, 3)), 0.5)::geography, 60)::geometry FROM route WHERE route_id = {c3})")),
    dict(traffic_event_id=3, event_type='construction', severity=2, is_blocked=False, cost_factor=1.5, source='manual', external_id=None,
         reported_by=ADMIN, starts_at=T(-9, 480), ends_at=T(-2, 1080), geom=S("ST_Buffer(ST_SetSRID(ST_MakePoint(120.995, 24.79), 4326)::geography, 80)::geometry")),
    dict(traffic_event_id=4, event_type='construction', severity=2, is_blocked=False, cost_factor=1.8, source='simulated', external_id=None,
         reported_by=ADMIN, starts_at=T(1, 420), ends_at=T(1, 960), geom=S("ST_Buffer(ST_SetSRID(ST_MakePoint(120.943, 24.78), 4326)::geography, 80)::geometry")),
    dict(traffic_event_id=5, event_type='other', severity=3, is_blocked=True, cost_factor=1.0, source='manual', external_id=None,
         reported_by=ADMIN, starts_at=T(5, 900), ends_at=T(6, 1320), geom=S("ST_Buffer(ST_SetSRID(ST_MakePoint(120.958, 24.82), 4326)::geography, 150)::geometry")),
]
insert('traffic_event', ['traffic_event_id', 'event_type', 'severity', 'is_blocked', 'cost_factor', 'geom', 'starts_at', 'ends_at', 'source', 'external_id', 'reported_by'], tev)
emit(f"""-- With the road network: real road routes (pgr_dijkstra on travel time), the road block on a real road of car 1's
-- planned route (version 2 avoids it), congestion on car 3's route, simulated live speeds and TDX section ids.
-- If anything here fails, it is skipped with a warning and the straight-line placeholders stay.
DO $$
DECLARE
  r record; s record; prev bigint; seg int; parts geometry[]; pg geometry; pd float8; ps float8;
  dist float8; secs float8; esql text; blocked bigint; congested bigint; mid bigint;
  base text := 'SELECT gid AS id, source, target, cost_s AS cost, reverse_cost_s AS reverse_cost FROM ways';
BEGIN
  IF to_regclass('public.ways') IS NULL THEN
    RAISE NOTICE 'No road network (ways): routes keep straight-line placeholder geometry.';
    RETURN;
  END IF;
  BEGIN
    FOR r IN SELECT route_id FROM route ORDER BY route_id LOOP
      esql := base || CASE WHEN r.route_id = {v2} AND blocked IS NOT NULL THEN ' WHERE gid <> ' || blocked ELSE '' END;
      parts := '{{}}'; dist := 0; secs := 0; prev := NULL; seg := 0;
      FOR s IN SELECT rs.route_stop_id,
                      (SELECT v.id FROM ways_vertices_pgr v ORDER BY v.the_geom <-> l.geom LIMIT 1) AS vid
                 FROM route_stop rs JOIN location l USING (location_id)
                WHERE rs.route_id = r.route_id ORDER BY rs.stop_seq LOOP
        IF prev IS NOT NULL AND prev <> s.vid THEN
          seg := seg + 1;
          SELECT ST_MakeLine(array_agg(CASE WHEN d.node = w.source THEN w.the_geom ELSE ST_Reverse(w.the_geom) END ORDER BY d.seq)),
                 sum(w.length_m), sum(d.cost)
            INTO pg, pd, ps
            FROM pgr_dijkstra(esql, prev, s.vid, true) d JOIN ways w ON w.gid = d.edge;
          IF pg IS NULL THEN
            UPDATE route_stop SET reachable = false WHERE route_stop_id = s.route_stop_id;
          ELSE
            parts := parts || pg; dist := dist + pd; secs := secs + ps;
            IF seg = 2 AND r.route_id IN ({v1}, {c3}) THEN   -- the 1st -> 2nd visit leg: pick its middle road segment
              SELECT x.edge INTO STRICT mid FROM (
                SELECT d.edge, row_number() OVER (ORDER BY d.seq) rn, count(*) OVER () n
                  FROM pgr_dijkstra(esql, prev, s.vid, true) d WHERE d.edge <> -1) x
               WHERE x.rn = (x.n + 1) / 2;
              IF r.route_id = {v1} THEN blocked := mid; ELSE congested := mid; END IF;
            END IF;
          END IF;
        END IF;
        prev := s.vid;
      END LOOP;
      IF array_length(parts, 1) > 0 THEN
        UPDATE route SET geom = ST_MakeLine(parts), distance_km = round((dist / 1000)::numeric, 2),
               est_minutes = round((secs / 60)::numeric, 1) WHERE route_id = r.route_id;
      END IF;
    END LOOP;
    IF blocked IS NOT NULL THEN
      UPDATE traffic_event SET geom = (SELECT ST_LineSubstring(the_geom, 0.3, 0.7) FROM ways WHERE gid = blocked) WHERE traffic_event_id = 1;
    END IF;
    IF congested IS NOT NULL THEN
      UPDATE traffic_event SET geom = (SELECT ST_LineSubstring(the_geom, 0.2, 0.8) FROM ways WHERE gid = congested) WHERE traffic_event_id = 2;
    END IF;
  EXCEPTION WHEN others THEN
    RAISE WARNING 'Road routes skipped (%); routes keep straight-line placeholder geometry.', SQLERRM;
  END;
  -- simulated live speeds and TDX section mapping for main roads (RT-001 without a TDX account)
  INSERT INTO live_edge_speed (way_gid, speed_kmh, observed_at, source)
  SELECT gid, round((maxspeed_forward * (0.45 + (gid * 37 % 50) / 100.0))::numeric, 1), now() - interval '2 minutes', 'simulated'
    FROM ways WHERE highway IN ('trunk', 'primary', 'secondary', 'tertiary') ORDER BY gid LIMIT 400;
  INSERT INTO tdx_section_map (tdx_section_id, way_gid)
  SELECT 'HSZ-SIM-' || lpad(((row_number() OVER (ORDER BY gid) + 4) / 5)::text, 4, '0'), gid
    FROM ways WHERE highway IN ('trunk', 'primary') ORDER BY gid LIMIT 200;
END $$;
""")

emit('-- notifications and plan changes')
insert('notification', ['recipient_user_id', 'appointment_id', 'kind', 'payload', 'created_at', 'read_at', 'response'], notifications)
insert('plan_change_log', ['trigger_type', 'trigger_ref', 'old_plan', 'new_plan', 'approved_by', 'changed_at'], plan_changes)

emit('-- clinical records and compliance (diagnosis.retention_until is set by the schema trigger)')
insert('notice_ack', ['patient_id', 'notice_version', 'acknowledged_at'], acks)
insert('consent', ['patient_id', 'appointment_id', 'consent_type', 'purpose_code', 'given_by_name', 'relationship', 'method', 'proof', 'given_at', 'withdrawn_at'], consents)
# the late 11:00 visit of the day -2 emergency (done, not moved): its diagnosis comes last, drawn from its own
# random stream, so every other diagnosis keeps its id and content
_R, R = R, random.Random(20261220)
add_diagnosis(late_visit['patient_id'], 1, late_visit['appointment_id'], 'Offline', T(EMERGENCY_DAY, 660 - 5 + 45 + 25))
R = _R
insert('diagnosis', ['diagnosis_id', 'patient_id', 'doctor_id', 'appointment_id', 'modality', 'diagnosed_at', 'symptoms', 'icd10_code',
                     'disease_name', 'summary', 'treatment', 'status', 'identity_check_method', 'record_hash', 'signature_type',
                     'doctor_signature', 'signed_at', 'is_human_trial'], diagnoses)
insert('diagnosis_medication', ['diagnosis_id', 'drug_name', 'dose', 'frequency', 'duration_days'], meds)
insert('diagnosis_update', ['diagnosis_id', 'updated_by', 'changed_at', 'previous_status', 'new_status', 'notes'], updates)
insert('evidence_file', ['evidence_id', 'diagnosis_id', 'appointment_id', 'uploaded_by', 'file_type', 'storage_uri', 'sha256', 'size_bytes',
                         'mime_type', 'captured_at', 'stored_at', 'encryption_key_id', 'integrity_status', 'last_verified_at', 'retention_until'], evidence)
insert('access_log', ['user_id', 'diagnosis_id', 'evidence_id', 'action', 'outcome', 'purpose_code', 'accessed_at', 'ip_address'], access)
insert('destruction_request', ['request_id', 'diagnosis_id', 'evidence_id', 'requested_by', 'requested_at', 'status', 'decided_by', 'decided_at'], destruction_requests)
insert('destruction_log', ['record_type', 'record_id', 'file_sha256', 'destroyed_at', 'approved_by', 'method'], destruction_logs)

emit('-- system logs')
auth = []
for u in users:
    if not u['is_active']: continue
    for _ in range(R.randint(1, 4)):
        d, m = -R.randint(0, 14), R.randint(420, 1260)
        auth.append(dict(username=u['username'], user_id=u['user_id'], event='login', ip_address=f'10.{R.randint(0, 50)}.{R.randint(0, 255)}.{R.randint(2, 250)}', at=T(d, m)))
        if R.random() < 0.6:
            auth.append(dict(username=u['username'], user_id=u['user_id'], event='logout', ip_address=auth[-1]['ip_address'], at=T(d, min(m + R.randint(10, 240), 1439))))
for k in range(3):
    auth.append(dict(username='admin', user_id=ADMIN, event='login_failed', ip_address=f'203.0.113.{40 + k}', at=NOW(f"- interval '{5 - k} hours'")))
auth.append(dict(username='root', user_id=None, event='login_failed', ip_address='198.51.100.23', at=NOW("- interval '2 days'")))
insert('auth_log', ['username', 'user_id', 'event', 'ip_address', 'at'], auth)
backups = []
for d in range(-14, 1):
    ok = d != -5
    backups.append(dict(started_at=T(d, 120), finished_at=T(d, 127) if ok else T(d, 121), status='ok' if ok else 'failed',
                        target_uri=S(f"'file:///backups/healthcare_' || to_char(pg_temp.day({d}), 'YYYYMMDD') || '.dump'"),
                        size_bytes=R.randint(40_000_000, 46_000_000) if ok else None, checksum=sha('backup', d) if ok else None))
insert('backup_log', ['started_at', 'finished_at', 'target_uri', 'size_bytes', 'checksum', 'status'], backups)
emit(f"""-- one failed graph sync event (GFR-005 demo); every other insert above queued a pending event through the triggers
INSERT INTO graph_sync_outbox (entity, entity_id, op, status, attempts, last_error, created_at)
VALUES ('appointment', '{appointments[-1]['appointment_id']}', 'upsert', 'failed', 5, 'ServiceUnavailable: could not connect to Neo4j (synthetic)', now() - interval '1 hour');

-- move every id sequence past the ids used above
DO $$
DECLARE c record;
BEGIN
  FOR c IN SELECT table_name, column_name FROM information_schema.columns
            WHERE table_schema = 'public' AND column_default LIKE 'nextval(%' LOOP
    EXECUTE format('SELECT setval(pg_get_serial_sequence(%L, %L), coalesce((SELECT max(%I) FROM %I), 0) + 1, false)',
                   c.table_name, c.column_name, c.column_name, c.table_name);
  END LOOP;
END $$;
COMMIT;

SELECT 'seed loaded' AS status, (SELECT count(*) FROM patient) AS patients, (SELECT count(*) FROM appointment) AS appointments,
       (SELECT count(*) FROM doctor_slot) AS slots, (SELECT count(*) FROM diagnosis) AS diagnoses,
       (SELECT count(*) FROM graph_sync_outbox WHERE status = 'pending') AS pending_graph_events;
""")

with open(OUT, 'w', encoding='utf-8', newline='\n') as f:
    f.write('\n'.join(out))
print(f'wrote {OUT}: {len(appointments)} appointments, {len(diagnoses)} diagnoses, sick doctor {sick_doc}, '
      f'recording consent withdrawn by patient {recording_withdrawn}; diagnoses: expiring {expiring["diagnosis_id"]}, '
      f'expired {expired["diagnosis_id"]}, {expired2["diagnosis_id"]}, {expired3["diagnosis_id"]}, '
      f'recently expired (7/30/90 days) {[r["diagnosis_id"] for r in recently_expired]}, child kept {child_kept["diagnosis_id"]}')

"""Build the crime database: police.uk crimes, Home Office and ONS figures for the gaps,
ONS boundaries and Nomis populations. Then run export.py to make the website.

    DATABASE_URL=postgresql://... python load.py
    python load.py --changed     # only reports whether the sources have new data
"""
import collections, concurrent.futures, csv, http.client, io, json, os, re, struct, sys, time, zipfile, zlib
import urllib.error, urllib.parse, urllib.request
from datetime import date
from pathlib import Path
from xml.etree.ElementTree import fromstring, iterparse

import openpyxl
import psycopg

YEARS = int(os.environ.get("YEARS", "3"))   # 12-month periods to compare (the archive holds 3)
MIN_MONTHS = 9        # publish a rate only if at least this many of 12 months are usable
PARTIAL_BELOW = 0.75  # a force's month is incomplete if its total is under 75% of its own median
CATEGORY_BELOW = 0.4  # one crime type is incomplete if under 40% of its median...
CATEGORY_MIN = 100    # ...tested only where the median is at least this, as small counts jump about
MAX_UNASSIGNED = 0.10  # use a Home Office quarter only if the force placed 90% of its crimes in districts
MAX_MISMATCH = 0.15    # ...and only for districts where the two sources normally agree within 15%

# Says who is asking: ONS turns away Python's default name.
USER_AGENT = "uk-crime-map/1.0 (" + os.environ.get("GITHUB_REPOSITORY", "local build") + ")"
ARCHIVE = "https://data.police.uk/data/archive/latest.zip"
HOME_OFFICE = "https://www.gov.uk/government/statistical-data-sets/police-recorded-crime-and-outcomes-open-data-tables"
ONS_TABLES = "https://www.ons.gov.uk/peoplepopulationandcommunity/crimeandjustice/datasets/policeforceareadatatables"
ONS = "https://services1.arcgis.com/ESMARspQHYMw9BZ9/arcgis/rest/services/"
LAD_COARSE = "Local_Authority_Districts_May_2026_Boundaries_UK_BSC/FeatureServer/0"
LAD_FINE = "Local_Authority_Districts_May_2026_Boundaries_UK_BGC/FeatureServer/0"
LSOA_SHAPES = "LSOA_2021_EW_BFE_V10_RUC/FeatureServer/3"
LSOA_TO_LAD = "LSOA21_WD26_LAD26_EW_LU/FeatureServer/0"
LAD_CSP_FORCE = "LAD26_CSP26_PFA26_EW_LU/FeatureServer/0"
NOMIS = "https://www.nomisweb.co.uk/api/v01/dataset/"

# ONS police force names that differ from the file names in the archive.
FORCE_SLUGS = {"London, City of": "city-of-london", "Metropolitan Police": "metropolitan",
               "Devon & Cornwall": "devon-and-cornwall"}

# Home Office names for Community Safety Partnerships that differ from the ONS names.
CSP_NAMES = {"Folkestone and Hythe": "Shepway", "Kings Lynn and West Norfolk": "King's Lynn and West Norfolk",
             "London, City of": "City of London", "Northern Devon": "North Devon"}

CATEGORIES = {   # id: (slug, name). 0 is a total this script adds up itself.
    0: ("all", "All crime (excluding anti-social behaviour)"),
    1: ("anti-social-behaviour", "Anti-social behaviour"),
    2: ("bicycle-theft", "Bicycle theft"),
    3: ("burglary", "Burglary"),
    4: ("criminal-damage-and-arson", "Criminal damage and arson"),
    5: ("drugs", "Drugs"),
    6: ("other-theft", "Other theft"),
    7: ("possession-of-weapons", "Possession of weapons"),
    8: ("public-order", "Public order"),
    9: ("robbery", "Robbery"),
    10: ("shoplifting", "Shoplifting"),
    11: ("theft-from-the-person", "Theft from the person"),
    12: ("vehicle-crime", "Vehicle crime"),
    13: ("violence-and-sexual-offences", "Violence and sexual offences"),
    14: ("other-crime", "Other crime"),
}
CATEGORY_ID = {name: i for i, (_, name) in CATEGORIES.items() if i}

# Home Office offence groups and subgroups, matched to police.uk crime types.
HO_GROUPS = {"Violence against the person": 13, "Sexual offences": 13, "Criminal damage and arson": 4,
             "Drug offences": 5, "Possession of weapons offences": 7, "Public order offences": 8, "Robbery": 9,
             "Miscellaneous crimes against society": 14, "Fraud offences": None}
HO_THEFT = {"Bicycle theft": 2, "Domestic burglary": 3, "Non-domestic burglary": 3, "Residential burglary": 3,
            "Non-residential burglary": 3, "Other theft offences": 6, "Shoplifting": 10,
            "Theft from the person": 11, "Vehicle offences": 12}

# Column headings in the ONS district tables, matched the same way.
ONS_COLUMNS = {"Violence against the person": 13, "Sexual offences": 13, "Robbery": 9, "Burglary": 3,
               "Vehicle offences": 12, "Theft from the person": 11, "Bicycle theft": 2, "Shoplifting": 10,
               "All other theft offences": 6, "Criminal damage and arson": 4, "Drug offences": 5,
               "Possession of weapons offences": 7, "Public order offences": 8,
               "Miscellaneous crimes against society": 14}
ONS_TOTAL = "Total recorded crime (excluding fraud)"


# Greater Manchester Police publishes these crime types itself. Its website refuses automated
# downloads, so the spreadsheet is saved here by hand (see README.md).
GMP_FILE = Path(__file__).parent / "manual" / "gmp-neighbourhood-crime.xlsx"
GMP_SHEETS = {"Residential_Burglary": 3, "Business_and_Community_Burglary": 3, "Theft_from_the_Person": 11,
              "Robbery_of_Personal_Property": 9, "Robbery_of_Business_Property": 9, "Vehicle_Offences": 12}
GMP_PARTS = {"CoM North": "Manchester", "CoM Central": "Manchester", "CoM South": "Manchester"}
GMP_NOT_DISTRICTS = {"Manchester Airport", "Unknown"}
GMP_MAX_MISMATCH = 0.05    # stop if a year of its figures is over 5% away from ONS


# Scotland records crime under different law and rules, so it has its own crime types and its own view.
SCOTLAND = "https://data.gov.scot/dataset/recorded_crimes_and_offences"
SCOTLAND_YEARS = 10
SCOTLAND_CATEGORIES = [   # (slug, name on the site, name in the file)
    ("all", "All crimes (excluding offences)", "All Crimes"),
    ("violence", "Non-sexual crimes of violence", "All Group 1: Non-sexual crimes of violence"),
    ("common-assault", "Common assault", "Crimes: Group 1: Common assault"),
    ("robbery", "Robbery", "Crimes: Group 1: Robbery"),
    ("sexual-crimes", "Sexual crimes", "All Group 2: Sexual crimes"),
    ("dishonesty", "Crimes of dishonesty", "All Group 3: Crimes of dishonesty"),
    ("housebreaking", "Housebreaking", "Crimes: Group 3: Housebreaking"),
    ("shoplifting", "Shoplifting", "Crimes: Group 3: Shoplifting"),
    ("theft-from-vehicle", "Theft from a motor vehicle", "Crimes: Group 3: Theft from a motor vehicle"),
    ("theft-of-vehicle", "Theft of a motor vehicle", "Crimes: Group 3: Theft of a motor vehicle"),
    ("fraud", "Fraud", "Crimes: Group 3: Fraud"),
    ("damage", "Damage and reckless behaviour", "All Group 4: Damage and reckless behaviour"),
    ("society", "Crimes against society", "All Group 5: Crimes against society"),
    ("drugs-possession", "Drug possession", "Crimes: Group 5: Drugs - Possession"),
    ("drugs-supply", "Drug supply", "Crimes: Group 5: Drugs - Supply"),
    ("antisocial-offences", "Antisocial offences", "All Group 6: Antisocial offences"),
]


def force_slug(name):
    return FORCE_SLUGS.get(name, name.lower().replace(" ", "-"))


def get(url, headers=None):
    for attempt in range(5):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})}), timeout=120) as r:
                return r.read()
        except (OSError, http.client.HTTPException) as err:
            if isinstance(err, urllib.error.HTTPError) and err.code < 500 and err.code != 429:
                raise
            if attempt == 4:
                raise
            time.sleep(2 ** attempt)


def ons(layer, fields, geometry=False, **extra):
    """Yield every (attributes, geometry) in an ONS Open Geography layer."""
    params = {"where": "1=1", "outFields": ",".join(fields), "f": "geojson", "outSR": 4326,
              "orderByFields": fields[0], "returnGeometry": str(geometry).lower(), **extra}
    offset = 0
    while True:
        page = json.loads(get(f"{ONS}{layer}/query?" + urllib.parse.urlencode({**params, "resultOffset": offset})))
        if "error" in page:
            raise RuntimeError(f"ONS refused {layer}: {page['error']}")
        if not page["features"]:
            return
        for f in page["features"]:
            yield f["properties"], json.dumps(f["geometry"]) if geometry else None
        offset += len(page["features"])


def nomis(dataset, geography):
    """Latest mid-year population: {area code: (people, year)}."""
    rows, offset = {}, 0
    while True:
        text = get(f"{NOMIS}{dataset}.data.csv?" + urllib.parse.urlencode({
            "geography": geography, "date": "latest", "gender": 0, "c_age": 200, "measures": 20100,
            "select": "geography_code,date_name,obs_value", "recordlimit": 25000, "recordoffset": offset})).decode()
        page = list(csv.DictReader(io.StringIO(text)))
        for r in page:
            rows[r["GEOGRAPHY_CODE"]] = (int(float(r["OBS_VALUE"])), int(r["DATE_NAME"]))
        if len(page) < 25000:
            return rows
        offset += 25000


class RemoteFile(io.RawIOBase):
    """Read parts of a file over HTTP, so we fetch only the months we need."""
    def __init__(self, url):
        with urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=60) as r:
            self.url, self.size, self.pos = r.url, int(r.headers["Content-Length"]), 0
    def readable(self): return True
    def seekable(self): return True
    def tell(self): return self.pos
    def seek(self, offset, whence=0):
        self.pos = (0, self.pos, self.size)[whence] + offset
        return self.pos
    def readinto(self, buffer):
        if self.pos >= self.size:
            return 0
        end = min(self.pos + len(buffer), self.size) - 1
        data = get(self.url, {"Range": f"bytes={self.pos}-{end}"})
        if len(data) != end - self.pos + 1:
            raise OSError("The archive server ignored a partial read")
        buffer[:len(data)] = data
        self.pos += len(data)
        return len(data)


def fetch_member(url, info):
    """Download and unpack one CSV from the remote zip in a single request."""
    start, slack = info.header_offset, 30 + len(info.filename.encode()) + 1024
    data = get(url, {"Range": f"bytes={start}-{start + slack + info.compress_size - 1}"})
    name_len, extra_len = struct.unpack("<HH", data[26:30])
    body = data[30 + name_len + extra_len:][:info.compress_size]
    if info.compress_type == zipfile.ZIP_DEFLATED:
        body = zlib.decompress(body, -15)
    if zlib.crc32(body) != info.CRC:
        raise OSError(f"{info.filename} was damaged in transit")
    return body.decode("utf-8")


def home_office_files():
    """{last month covered: url} for the district (CSP) tables on GOV.UK."""
    found = {}
    page = get(HOME_OFFICE).decode()
    for url, end in re.findall(r'href="(https://assets[^"]+/prc-csp-[a-z]{3}\d\d-([a-z]{3}\d\d)-tables[^"]*\.ods)"', page):
        found[date.fromtimestamp(time.mktime(time.strptime("01" + end, "%d%b%y")))] = url
    if not found:
        raise RuntimeError("Could not find the Home Office district tables; GOV.UK may have renamed them")
    return found


def ons_table_file():
    """The newest ONS police force area workbook, which also has yearly figures by district."""
    found = re.findall(r'"(/file\?uri=[^"]+/yearending[^"]+\.xlsx)"', get(ONS_TABLES).decode())
    if not found:
        raise RuntimeError("Could not find the ONS district tables; the page may have changed")
    return "https://www.ons.gov.uk" + found[0]       # listed newest first


def scotland_file():
    """The address of the current CSV of recorded crimes and offences by council."""
    found = re.search(r"/dataset/recorded_crimes_and_offences/resource/[0-9a-f-]+", get(SCOTLAND).decode())
    if not found:
        raise RuntimeError("Could not find the Scottish crime file; the page may have changed")
    return "https://data.gov.scot" + found[0] + "/download"


def sources():
    """What the data is built from. If this has not changed, there is nothing to update."""
    with urllib.request.urlopen(urllib.request.Request(ARCHIVE, method="HEAD"), timeout=60) as r:
        return {"police_uk": r.url.rsplit("/", 1)[-1] + " " + r.headers["ETag"].strip('"'),
                "home_office": max(home_office_files().items())[1].rsplit("/", 1)[-1],
                "ons": ons_table_file().rsplit("/", 1)[-1],
                "scotland": last_modified(scotland_file())}


def ods_rows(data):
    """Yield (sheet, cells) for each row of an .ods spreadsheet without holding it all in memory."""
    ns = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
    sheet = table = None
    with zipfile.ZipFile(io.BytesIO(data)).open("content.xml") as f:
        for event, e in iterparse(f, ("start", "end")):
            if event == "start" and e.tag == ns + "table":
                sheet, table = e.get(ns + "name"), e
            elif event == "end" and e.tag == ns + "table-row":
                cells = []
                for c in e:
                    cells += ["".join(c.itertext())] * min(int(c.get(ns + "number-columns-repeated", "1")), 20)
                yield sheet, cells
                table.clear()


def last_modified(url):
    # A normal request, closed before the body is read: this server rejects header-only ones.
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as r:
        return r.headers["Last-Modified"]


def load_scotland(cur):
    """Yearly crimes by council, with the population in the middle of each year."""
    print("Scotland")
    cur.execute("""
        CREATE TABLE scot_category (id smallint PRIMARY KEY, slug text UNIQUE, name text);
        CREATE TABLE scot (code text, first date, category smallint, n int NOT NULL, population int NOT NULL,
                           PRIMARY KEY (category, first, code));""")
    cur.executemany("INSERT INTO scot_category VALUES (%s, %s, %s)", [(i, s, n) for i, (s, n, _) in enumerate(SCOTLAND_CATEGORIES)])
    wanted = {source: i for i, (_, _, source) in enumerate(SCOTLAND_CATEGORIES)}
    rows = list(csv.DictReader(io.StringIO(get(scotland_file()).decode("utf-8-sig"))))
    years = sorted({r["DateCode"] for r in rows})[-SCOTLAND_YEARS:]
    people = {}
    text = get(f"{NOMIS}NM_2002_1.data.csv?" + urllib.parse.urlencode({
        "geography": "TYPE424", "date": f"latestMINUS{SCOTLAND_YEARS}-latest", "gender": 0, "c_age": 200, "measures": 20100,
        "select": "geography_code,date_name,obs_value"})).decode()
    for r in csv.DictReader(io.StringIO(text)):
        people[r["GEOGRAPHY_CODE"], r["DATE_NAME"]] = int(float(r["OBS_VALUE"]))
    councils = {r[0] for r in cur.execute("SELECT code FROM lad WHERE code LIKE 'S%'")}
    counts, total = [], {}
    for r in rows:
        if r["Measurement"] != "Count" or r["DateCode"] not in years or r["Crime Or Offence"] not in wanted:
            continue
        year, category, n = r["DateCode"][:4], wanted[r["Crime Or Offence"]], int(float(r["Value"]))
        if r["GeographyType"] == "Country":
            total[year, category] = n
        else:
            # If this year's population is not out yet, use the year before's.
            population = people.get((r["GeographyCode"], year)) or people[r["GeographyCode"], str(int(year) - 1)]
            counts.append((r["GeographyCode"], year + "-04-01", category, n, population))
    if {c[0] for c in counts} != councils:
        raise RuntimeError("The Scottish file and the ONS boundaries have different councils")
    check = collections.Counter()
    for _, first, category, n, _ in counts:
        check[first[:4], category] += n
    if len(total) != len(years) * len(wanted) or check != collections.Counter(total):
        raise RuntimeError("The Scottish councils do not add up to the national figures, or a crime type was renamed")
    cur.executemany("INSERT INTO scot VALUES (%s, %s, %s, %s, %s)", counts)


def whole_districts():
    """Which partnerships make up each district: ({partnership: districts}, {district: partnerships}).

    A partnership may cover part of a district or several. The second dict keeps only
    districts made of whole partnerships."""
    districts, partnerships = collections.defaultdict(set), collections.defaultdict(set)
    for p, _ in ons(LAD_CSP_FORCE, ["LAD26CD", "CSP26NM"]):
        districts[p["CSP26NM"]].add(p["LAD26CD"])
        partnerships[p["LAD26CD"]].add(p["CSP26NM"])
    return districts, {lad: names for lad, names in partnerships.items() if all(len(districts[n]) == 1 for n in names)}


def load_ons_years(cur):
    """Yearly crimes by district: the latest year and the one before."""
    print("ONS yearly figures")
    cur.execute("""CREATE TABLE ons_year (code text, last date, category smallint, n int, unassigned real,
                                          PRIMARY KEY (code, category, last))""")
    districts, whole = whole_districts()
    book = openpyxl.load_workbook(io.BytesIO(get(ons_table_file())), read_only=True, data_only=True)
    years = 0
    for sheet in book:
        rows = list(sheet.iter_rows(values_only=True))
        title = re.search(r"Number of police recorded crimes for headline offences by Community Safety.*year ending (\w+ \d{4})",
                          str(rows[0][0]) if rows and rows[0] else "")
        if not title:
            continue
        years += 1
        last = date(*time.strptime("1 " + title[1], "%d %B %Y")[:3])
        start = next(i for i, r in enumerate(rows) if any(" ".join(str(c).split()) == ONS_TOTAL for c in r))
        heads = [" ".join(str(c).split()) for c in rows[start]]
        total_at = heads.index(ONS_TOTAL)
        parts = [(heads.index(h), c) for h, c in ONS_COLUMNS.items()]       # stops if a heading changes
        force_at, name_at = heads.index("Police Force Area name"), heads.index("Community Safety Partnership name")
        number = lambda v: int(v) if isinstance(v, (int, float)) else 0
        counts, total, lost, seen, force_of = collections.Counter(), {}, collections.Counter(), set(), {}
        for r in rows[start + 1:]:
            if not r[force_at]:
                continue
            force = re.sub(r"\s*\[note.*", "", r[force_at])
            if not r[name_at]:
                total[force] = number(r[total_at])
                continue
            name = re.sub(r"\s*\[note.*", "", r[name_at])
            if name.startswith("Unassigned"):
                lost[force] += number(r[total_at])
                continue
            name = CSP_NAMES.get(name, name)
            seen.add(name)
            for lad in districts.get(name, ()):
                if lad in whole:
                    force_of[lad] = force
                    for i, category in parts:
                        counts[lad, category] += number(r[i])
                        counts[lad, 0] += number(r[i])
        absent = {lad for lad, names in whole.items() if not names <= seen}
        if len(absent) > 5:
            raise RuntimeError(f"ONS area names no longer match for {len(absent)} districts")
        cur.executemany("INSERT INTO ons_year VALUES (%s, %s, %s, %s, %s)",
                        [(lad, last, c, max(n, 0), lost[force_of[lad]] / total[force_of[lad]])
                         for (lad, c), n in counts.items() if lad not in absent and total.get(force_of[lad])])
    if years != 2:
        raise RuntimeError(f"Expected two years of ONS district figures but found {years}")


def xlsx_sheets(path):
    """{sheet: {row: {column: text}}}. The police file is in "strict" .xlsx format, which openpyxl cannot read."""
    with zipfile.ZipFile(path) as z:
        def tree(name):
            root = fromstring(z.read(name))
            for e in root.iter():
                e.tag = e.tag.rsplit("}", 1)[-1]
            return root
        text = lambda e: "".join(t.text or "" for t in e.iter("t"))
        shared = [text(si) for si in tree("xl/sharedStrings.xml").iter("si")]
        target = {r.get("Id"): r.get("Target") for r in tree("xl/_rels/workbook.xml.rels")}
        out = {}
        for sheet in tree("xl/workbook.xml").iter("sheet"):
            rel = next(v for k, v in sheet.attrib.items() if k.endswith("}id"))
            rows = out[sheet.get("name")] = {}
            for row in tree("xl/" + target[rel].removeprefix("/xl/")).iter("row"):
                for c in row.iter("c"):
                    value = c.findtext("v")
                    if value is not None:
                        rows.setdefault(int(row.get("r")), {})[c.get("r").rstrip("0123456789")] = \
                            shared[int(value)] if c.get("t") == "s" else value
        return out


def load_gmp(cur):
    """Monthly crimes by district for the four crime types Greater Manchester Police publishes."""
    cur.execute("CREATE TABLE gmp (code text, month date, category smallint, n int, PRIMARY KEY (code, category, month))")
    if not GMP_FILE.exists():
        print("No Greater Manchester Police file; using ONS and Home Office figures only")
        return
    code = {name: c for c, name in cur.execute("SELECT code, name FROM lad WHERE force = 'greater-manchester'")}
    counts, seen = collections.Counter(), collections.Counter()
    sheets = xlsx_sheets(GMP_FILE)
    for sheet, category in GMP_SHEETS.items():
        rows = sheets[sheet]
        months = {c: v[:10] for c, v in rows[1].items() if re.fullmatch(r"\d{4}-\d\d-01.*", v)}
        areas, r = {}, 4                      # the first block is the total; later ones are sub-types
        while "A" in rows.get(r, {}):
            areas[rows[r]["A"].strip()] = rows[r]
            r += 1
        named = {GMP_PARTS.get(a, a) for a in areas} - GMP_NOT_DISTRICTS - {"GMP"}
        if named != set(code):
            raise RuntimeError(f"{GMP_FILE.name}: the areas in {sheet} have changed: {sorted(named ^ set(code))}")
        for c, month in months.items():
            values = {a: row.get(c, "") for a, row in areas.items()}
            if not all(re.fullmatch(r"-?\d+(\.0+)?", v) for v in values.values()):
                continue                      # months still to come hold #REF!
            values = {a: int(float(v)) for a, v in values.items()}
            total = values.pop("GMP")
            if total != sum(values.values()):
                raise RuntimeError(f"{GMP_FILE.name}: {sheet} for {month} does not add up")
            if total == 0:
                continue                      # before the records begin
            seen[month, category] += 1
            for a, n in values.items():
                if a not in GMP_NOT_DISTRICTS:
                    counts[code[GMP_PARTS.get(a, a)], month, category] += n
    parts = collections.Counter(GMP_SHEETS.values())
    kept = [(a, m, c, n) for (a, m, c), n in counts.items() if seen[m, c] == parts[c]]
    cur.executemany("INSERT INTO gmp VALUES (%s, %s, %s, %s)", kept)
    print(f"Greater Manchester Police figures to {max(m for _, m, _, _ in kept)[:7]}")
    off = cur.execute("""
        SELECT category, last, sum(o.n) AS ons, sum(g.n) AS gmp FROM ons_year o
          JOIN LATERAL (SELECT sum(n) n, count(*) months FROM gmp WHERE gmp.code = o.code AND gmp.category = o.category
                           AND month BETWEEN o.last - interval '11 months' AND o.last) g ON g.months = 12
         GROUP BY 1, 2 HAVING abs(sum(g.n) / sum(o.n) - 1) > %s""", (GMP_MAX_MISMATCH,)).fetchall()
    if off:
        raise RuntimeError(f"{GMP_FILE.name} disagrees with ONS (category, year end, ONS, police): {off}")


def load_home_office(cur, months):
    """Quarterly crimes by district, for England and Wales."""
    print("Home Office figures")
    first = date.fromisoformat(months[0] + "-01")
    first = first.replace(month=(first.month - 1) // 3 * 3 + 1)
    districts, whole = whole_districts()

    counts, placed, total, seen = collections.Counter(), collections.Counter(), collections.Counter(), set()
    for end, url in home_office_files().items():
        if end < first:
            continue
        for sheet, row in ods_rows(get(url)):
            if not re.fullmatch(r"\d{4}_\d\d", sheet) or not row or not re.match(r"\d{4}/", row[0]):
                continue
            year, quarter, force, csp, _, group, subgroup, _, n = row[:9]
            start = date(int(year[:4]) + (quarter == "4"), {"1": 4, "2": 7, "3": 10, "4": 1}[quarter], 1)
            if start < first:
                continue
            category = HO_THEFT[subgroup] if group == "Theft offences" else HO_GROUPS[group]  # stops on a new type
            if category is None:
                continue
            n, force = int(float(n.replace(",", ""))), force_slug(force)
            total[force, start] += n
            if csp.startswith("Unassigned"):
                continue
            placed[force, start] += n
            csp = CSP_NAMES.get(csp, csp)
            seen.add(csp)
            for lad in districts.get(csp, ()):
                if lad in whole:
                    counts[lad, start, category] += n
                    counts[lad, start, 0] += n
    absent = {lad for lad, names in whole.items() if not names <= seen}
    if len(absent) > 5:
        raise RuntimeError(f"Home Office area names no longer match ONS names for {len(absent)} districts")
    cur.execute("""
        CREATE TABLE ho (code text, quarter date, category smallint, n int, PRIMARY KEY (code, category, quarter));
        CREATE TABLE ho_force (force text, quarter date, unassigned real, PRIMARY KEY (force, quarter));""")
    with cur.copy("COPY ho FROM STDIN") as copy:
        for (lad, start, category), n in counts.items():
            if lad not in absent:
                copy.write_row((lad, start, category, max(n, 0)))   # late corrections can be negative
    cur.executemany("INSERT INTO ho_force VALUES (%s, %s, %s)",
                    [(f, q, 1 - placed[f, q] / n) for (f, q), n in total.items() if n > 0])


def load_areas(cur):
    print("Boundaries and lookups")
    cur.execute("""
        CREATE TABLE lad (code text PRIMARY KEY, name text NOT NULL, force text, population int,
                          geom geometry(MultiPolygon, 3857), geom_low geometry(MultiPolygon, 3857));
        CREATE TABLE lsoa (code text PRIMARY KEY, name text NOT NULL, lad text NOT NULL REFERENCES lad,
                           population int, geom geometry(MultiPolygon, 3857));
        CREATE TEMP TABLE shape (code text, name text, g text);""")
    clean = "ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_Transform(ST_GeomFromGeoJSON(g), 3857)), 3))"

    def shapes(layer, code, name, **extra):
        cur.execute("TRUNCATE shape")
        with cur.copy("COPY shape FROM STDIN") as copy:
            for props, geom in ons(layer, [code, name], True, geometryPrecision=6, **extra):
                copy.write_row((props[code], props[name], geom))

    shapes(LAD_FINE, "LAD26CD", "LAD26NM")
    cur.execute(f"INSERT INTO lad (code, name, geom) SELECT code, name, {clean} FROM shape")
    shapes(LAD_COARSE, "LAD26CD", "LAD26NM")
    cur.execute(f"UPDATE lad SET geom_low = {clean} FROM shape WHERE shape.code = lad.code")

    forces = {p["LAD26CD"]: p["PFA26NM"] for p, _ in ons(LAD_CSP_FORCE, ["LAD26CD", "PFA26NM"])}
    cur.executemany("UPDATE lad SET force = %s WHERE code = %s",
                    [(force_slug(n), c) for c, n in forces.items()])
    cur.execute("UPDATE lad SET force = 'northern-ireland' WHERE code LIKE 'N%'")

    lad_of = {p["LSOA21CD"]: p["LAD26CD"] for p, _ in ons(LSOA_TO_LAD, ["LSOA21CD", "LAD26CD"])}
    people = nomis("NM_2014_1", "TYPE151")
    # Full-resolution shapes, thinned to about 20 m by the ONS server.
    shapes(LSOA_SHAPES, "LSOA21CD", "LSOA21NM", maxAllowableOffset=0.0002)
    cur.execute("CREATE TEMP TABLE info (code text, lad text, population int)")
    with cur.copy("COPY info FROM STDIN") as copy:
        for code, lad in lad_of.items():
            copy.write_row((code, lad, people[code][0]))
    cur.execute(f"INSERT INTO lsoa SELECT code, name, lad, population, {clean} FROM shape JOIN info USING (code)")
    cur.execute("SELECT count(*) FROM lsoa")
    if not cur.fetchone()[0] == len(lad_of) == len(people):
        raise RuntimeError("ONS boundaries, lookup and population cover different LSOAs; check the versions match")

    # England and Wales add up from LSOAs, so district and LSOA figures always agree.
    cur.execute("UPDATE lad SET population = s.p FROM (SELECT lad, sum(population) p FROM lsoa GROUP BY 1) s WHERE s.lad = lad.code")
    cur.executemany("UPDATE lad SET population = %s WHERE code = %s",
                    [(n, c) for c, (n, _) in nomis("NM_2002_1", "TYPE424").items() if c.startswith("N")])
    cur.execute("CREATE INDEX ON lad USING gist (geom); CREATE INDEX ON lsoa USING gist (geom); CREATE INDEX ON lsoa (lad); ANALYZE")
    return max(y for _, y in people.values())


def load_crimes(cur):
    remote = RemoteFile(ARCHIVE)
    archive = zipfile.ZipFile(io.BufferedReader(remote, 1 << 20))
    files = collections.defaultdict(dict)
    for info in archive.infolist():
        name = info.filename.rsplit("/", 1)[-1]
        if name.endswith("-street.csv"):
            files[name[:7]][name[8:-11]] = info
    months = sorted(files)[-12 * YEARS:]
    if len(months) < 12:
        raise RuntimeError("The archive holds fewer than 12 months")
    print(f"Crimes {months[0]} to {months[-1]}")

    cur.execute("""
        CREATE TABLE force_month (force text, month date, category smallint, crimes int NOT NULL,
                                  usable boolean, PRIMARY KEY (force, category, month));
        CREATE TABLE unlocated (force text, month date, missing int, total int);
        CREATE UNLOGGED TABLE lsoa_month (code text, month date, category smallint, n int);
        CREATE UNLOGGED TABLE spot_month (month date, category smallint, lng float8, lat float8, name text, n int);
        CREATE TEMP TABLE point (month date, category smallint, lng float8, lat float8);""")
    known = {r[0] for r in cur.execute("SELECT code FROM lsoa")}
    unknown = 0
    for month in months:
        day, counts, points, spots, names = month + "-01", collections.Counter(), [], collections.Counter(), {}
        # British Transport Police only appears in some months, so it would distort trends.
        members = {f: info for f, info in files[month].items() if f != "btp"}
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            texts = pool.map(lambda info: fetch_member(remote.url, info), members.values())
            for force, text in zip(members, texts):
                kinds, unlocated = collections.Counter(), 0
                rows = csv.reader(io.StringIO(text, newline=""))
                col = {h: i for i, h in enumerate(next(rows))}
                lsoa, kind, lng, lat, place = (col[h] for h in ("LSOA code", "Crime type", "Longitude", "Latitude", "Location"))
                for r in rows:
                    category = CATEGORY_ID[r[kind]]    # stops with an error if a new type appears
                    kinds[category] += 1
                    if r[lng] and float(r[lat]) > 49:      # some unplaced crimes are given as 0, 0
                        spots[category, r[lng], r[lat]] += 1
                        names[r[lng], r[lat]] = r[place].removeprefix("On or near ").strip()
                    if r[lsoa] in known:
                        counts[r[lsoa], category] += 1
                    elif force == "northern-ireland" and r[lng]:   # no LSOA codes there
                        points.append((day, category, float(r[lng]), float(r[lat])))
                    else:
                        unlocated += 1
                        unknown += bool(r[lsoa])
                total = sum(kinds.values())
                cur.execute("INSERT INTO unlocated VALUES (%s, %s, %s, %s)", (force, day, unlocated, total))
                kinds[0] = total - kinds[1]
                cur.executemany("INSERT INTO force_month VALUES (%s, %s, %s, %s)",
                                [(force, day, c, n) for c, n in kinds.items()])
        with cur.copy("COPY lsoa_month FROM STDIN") as copy:
            for (code, category), n in counts.items():
                copy.write_row((code, day, category, n))
        with cur.copy("COPY spot_month FROM STDIN") as copy:
            for (category, x, y), n in spots.items():
                copy.write_row((day, category, x, y, names[x, y], n))
        with cur.copy("COPY point FROM STDIN") as copy:
            for p in points:
                copy.write_row(p)
        print(" ", month, f"{sum(counts.values()) + len(points):,}")
    if unknown:
        print(f"  Warning: {unknown:,} crimes have an LSOA code that is not in the 2021 set")
    return months


def summarise(cur, months):
    print("Rates")
    cur.execute("ANALYZE lsoa_month, point, force_month")    # keeps the big joins below fast
    # Missing or half-empty months must not look like low crime: mark them unusable.
    cur.execute("""
        INSERT INTO force_month SELECT f.force, m::date, c, 0
          FROM (SELECT DISTINCT force FROM lad WHERE force IS NOT NULL) f, unnest(%s::text[]) m, unnest(%s::int[]) c
          ON CONFLICT DO NOTHING""", ([m + "-01" for m in months], list(CATEGORIES)))
    cur.execute("""
        WITH typical AS (SELECT force, category, percentile_cont(0.5) WITHIN GROUP (ORDER BY crimes) mid
                           FROM force_month GROUP BY 1, 2),
        whole AS (SELECT force, month, crimes > 0 AND crimes >= %s * mid ok
                    FROM force_month JOIN typical USING (force, category) WHERE category = 0)
        UPDATE force_month f SET usable = w.ok AND (f.category = 0 OR t.mid < %s OR f.crimes >= %s * t.mid)
          FROM typical t, whole w
         WHERE t.force = f.force AND t.category = f.category AND w.force = f.force AND w.month = f.month""",
                (PARTIAL_BELOW, CATEGORY_MIN, CATEGORY_BELOW))
    cur.execute("""
        CREATE TABLE lad_month AS
          SELECT l.lad AS code, month, category, sum(n)::int n FROM lsoa_month m JOIN lsoa l USING (code) GROUP BY 1, 2, 3
          UNION ALL
          SELECT l.code, month, category, count(*)::int FROM point p
            JOIN lad l ON l.code LIKE 'N%' AND ST_Intersects(l.geom, ST_Transform(ST_SetSRID(ST_MakePoint(lng, lat), 4326), 3857))
           GROUP BY 1, 2, 3;
        INSERT INTO lad_month SELECT code, month, 0, sum(n) FROM lad_month WHERE category <> 1 GROUP BY 1, 2;
        ALTER TABLE lad_month ADD PRIMARY KEY (code, category, month);
        INSERT INTO lsoa_month SELECT code, month, 0, sum(n) FROM lsoa_month WHERE category <> 1 GROUP BY 1, 2;
        CREATE TABLE category (id smallint PRIMARY KEY, slug text UNIQUE, name text);
        CREATE TABLE period (id smallint PRIMARY KEY, first date, last date);""")
    cur.executemany("INSERT INTO category VALUES (%s, %s, %s)", [(i, s, n) for i, (s, n) in CATEGORIES.items()])
    for i in range(len(months) // 12):    # period 0 is the latest 12 months
        span = months[len(months) - 12 * (i + 1):len(months) - 12 * i]
        cur.execute("INSERT INTO period VALUES (%s, %s, %s)", (i, span[0] + "-01", span[-1] + "-01"))

    cur.execute("ANALYZE lad_month, lsoa_month, force_month, category, period, ho, ho_force")
    # cell: the monthly figure used for each district and crime type, and where it came from.
    # If police.uk has an unusable month, the official Home Office count for that whole quarter
    # replaces it, spread evenly over the quarter's three months.
    cur.execute(f"""
        CREATE TABLE cell AS
          SELECT l.code, f.category, f.month, coalesce(m.n, 0)::float8 n, NULL::text AS source
            FROM lad l JOIN force_month f USING (force)
            LEFT JOIN lad_month m ON m.code = l.code AND m.category = f.category AND m.month = f.month
           WHERE f.usable;
        ALTER TABLE cell ADD PRIMARY KEY (code, category, month);
        ANALYZE cell;

        -- Districts where the two sources disagree in quarters that both cover.
        CREATE TEMP TABLE mismatch AS
        WITH q AS (SELECT code, date_trunc('quarter', month)::date quarter, sum(n) n FROM cell
                    WHERE category = 0 GROUP BY 1, 2 HAVING count(*) = 3)
        SELECT code FROM q JOIN ho USING (code, quarter) WHERE ho.category = 0
         GROUP BY 1 HAVING count(*) >= 4 AND abs(sum(ho.n) / sum(q.n) - 1) > {MAX_MISMATCH};

        CREATE TEMP TABLE good_quarter AS
        SELECT ho.* FROM ho JOIN lad USING (code) JOIN ho_force q ON q.force = lad.force AND q.quarter = ho.quarter
         WHERE q.unassigned <= {MAX_UNASSIGNED} AND code NOT IN (SELECT code FROM mismatch);

        INSERT INTO cell
          SELECT h.code, h.category, f.month, h.n / 3.0, 'Home Office'
            FROM good_quarter h JOIN lad USING (code)
            JOIN force_month f ON f.force = lad.force AND f.category = h.category
                              AND date_trunc('quarter', f.month) = h.quarter
           WHERE h.category <> 1 AND EXISTS (
                 SELECT FROM force_month b WHERE b.force = f.force AND b.category = f.category AND NOT b.usable
                    AND date_trunc('quarter', b.month) = h.quarter)
          ON CONFLICT (code, category, month) DO UPDATE SET n = excluded.n, source = excluded.source;

        -- A total that was usable but lacked one crime type gains that type's filled figure.
        UPDATE cell t SET n = t.n + d.extra, source = 'Home Office'
          FROM (SELECT c.code, c.month, sum(c.n - coalesce(m.n, 0)) extra
                  FROM cell c JOIN lad USING (code)
                  JOIN force_month f ON f.force = lad.force AND f.category = 0 AND f.month = c.month AND f.usable
                  LEFT JOIN lad_month m ON m.code = c.code AND m.category = c.category AND m.month = c.month
                 WHERE c.source IS NOT NULL AND c.category > 1 GROUP BY 1, 2) d
         WHERE t.category = 0 AND t.source IS NULL AND t.code = d.code AND t.month = d.month;

        -- The force's own monthly counts are better than a quarter spread over three months.
        INSERT INTO cell SELECT g.code, g.category, f.month, g.n, 'Greater Manchester Police'
          FROM gmp g JOIN force_month f ON f.force = 'greater-manchester' AND f.category = g.category AND f.month = g.month
         WHERE NOT f.usable
          ON CONFLICT (code, category, month) DO UPDATE SET n = excluded.n, source = excluded.source;
        ANALYZE cell;""")

    # Where fewer than nine months can be used, take the latest official year instead,
    # if it ends no more than a year before the period does: an ONS year, or four good Home Office
    # quarters in a row. ONS wins a tie, because it places more crimes in districts.
    cur.execute(f"""
        CREATE TEMP TABLE run AS
          SELECT code, category, quarter - interval '9 months' AS first, (quarter + interval '2 months')::date AS last,
                 sum(n) OVER w n, count(*) OVER w quarters, 'Home Office' AS source
            FROM good_quarter WHERE category <> 1
          WINDOW w AS (PARTITION BY code, category ORDER BY quarter RANGE BETWEEN interval '9 months' PRECEDING AND CURRENT ROW);
        INSERT INTO run SELECT code, category, last - interval '11 months', last, n, 4, 'ONS' FROM ons_year WHERE unassigned <= {MAX_UNASSIGNED};
        CREATE TABLE lad_rate AS
        WITH total AS (SELECT code, category, p.id period, sum(n) n, count(*)::int months, count(source)::int filled,
                              string_agg(DISTINCT source, ' and ') AS source
                         FROM cell JOIN period p ON month BETWEEN p.first AND p.last GROUP BY 1, 2, 3),
        best AS (SELECT DISTINCT ON (r.code, r.category, p.id) r.code, r.category, p.id period, r.n, r.first, r.last, r.source
                   FROM run r JOIN period p ON r.last <= p.last AND r.last > p.last - interval '1 year'
                  WHERE quarters = 4 ORDER BY r.code, r.category, p.id, r.last DESC, r.source = 'ONS' DESC),
        pick AS (SELECT l.code, l.population, p.id period, k.id category, coalesce(t.months, 0) >= {MIN_MONTHS} own, t.n, t.months, t.filled, t.source fill_source,
                        b.n bn, b.last, b.source
                   FROM lad l CROSS JOIN period p CROSS JOIN category k
                   LEFT JOIN total t ON t.code = l.code AND t.category = k.id AND t.period = p.id
                   LEFT JOIN best b ON b.code = l.code AND b.category = k.id AND b.period = p.id WHERE l.force IS NOT NULL)
        SELECT code, period, category, round(CASE WHEN own OR bn IS NULL THEN coalesce(n, 0) ELSE bn END)::int crimes,
               CASE WHEN own OR bn IS NULL THEN coalesce(months, 0) ELSE 12 END months,
               CASE WHEN own THEN filled WHEN bn IS NULL THEN 0 ELSE 12 END filled,
               CASE WHEN NOT own THEN last END year_end, CASE WHEN NOT own THEN source ELSE fill_source END source,
               (CASE WHEN own THEN n * 12000.0 / months / population WHEN bn IS NOT NULL THEN bn * 1000.0 / population END)::real rate
          FROM pick;
        ALTER TABLE lad_rate ADD PRIMARY KEY (category, period, code);

        CREATE TABLE lsoa_rate AS
        WITH cover AS (SELECT f.force, f.category, p.id period, count(*) FILTER (WHERE usable)::int months
                         FROM force_month f JOIN period p ON f.month BETWEEN p.first AND p.last GROUP BY 1, 2, 3),
        area AS (SELECT a.code, a.population, l.force FROM lsoa a JOIN lad l ON l.code = a.lad),
        total AS (SELECT a.code, p.id period, m.category, sum(m.n)::int n
                    FROM lsoa_month m JOIN area a USING (code)
                    JOIN force_month f ON f.force = a.force AND f.month = m.month AND f.category = m.category AND f.usable
                    JOIN period p ON m.month BETWEEN p.first AND p.last GROUP BY 1, 2, 3)
        SELECT a.code, c.period, c.category, coalesce(t.n, 0) crimes, c.months,
               (coalesce(t.n, 0) * 12000.0 / c.months / a.population)::real rate
          FROM area a JOIN cover c USING (force)
          LEFT JOIN total t ON t.code = a.code AND t.period = c.period AND t.category = c.category
         WHERE c.months >= {MIN_MONTHS} AND a.population > 0;
        ALTER TABLE lsoa_rate ADD PRIMARY KEY (category, period, code);""")

    # Year-on-year change compares only months that have a figure in both years. Districts shown on
    # an official year are compared with the year before from the same source.
    cur.execute(f"""
        CREATE TABLE lad_change AS
        WITH pair AS (SELECT a.code, a.category, p.id period, sum(a.n) n, sum(b.n) before, count(*) months
                        FROM cell a JOIN cell b ON b.code = a.code AND b.category = a.category AND b.month = a.month - interval '1 year'
                        JOIN period p ON a.month BETWEEN p.first AND p.last GROUP BY 1, 2, 3),
        both_ways AS (SELECT r.code, r.category, r.period, p.n::float8 n, p.before::float8 before
                        FROM lad_rate r JOIN pair p USING (code, category, period)
                       WHERE r.year_end IS NULL AND p.months >= {MIN_MONTHS}
                      UNION ALL
                      SELECT r.code, r.category, r.period, now.n, was.n FROM lad_rate r
                        JOIN run now ON now.code = r.code AND now.category = r.category AND now.last = r.year_end AND now.source = r.source AND now.quarters = 4
                        JOIN run was ON was.code = r.code AND was.category = r.category AND was.quarters = 4
                                    AND was.source = r.source AND was.last = (r.year_end - interval '1 year')::date)
        SELECT code, period, category, (100.0 * (n - before) / before)::real change FROM both_ways WHERE before >= 50;
        ALTER TABLE lad_change ADD PRIMARY KEY (category, period, code);

        -- One set of colour bands per category (fifths of districts, latest period), used for
        -- every zoom level and period so that a colour always means the same rate.
        CREATE TABLE band AS SELECT category, percentile_cont(ARRAY[0.2, 0.4, 0.6, 0.8]) WITHIN GROUP (ORDER BY rate) edges
          FROM lad_rate WHERE period = 0 AND rate IS NOT NULL GROUP BY 1;
        DROP TABLE lsoa_month;

        -- Crimes at each anonymous police.uk map point. Taken as published: gaps are not filled.
        CREATE TABLE spot AS
          SELECT p.id period, category, ST_X(g) x, ST_Y(g) y, min(name) AS name, sum(n)::int n
            FROM spot_month JOIN period p ON month BETWEEN p.first AND p.last,
                 LATERAL (SELECT ST_Transform(ST_SetSRID(ST_MakePoint(lng, lat), 4326), 3857) g) s
           GROUP BY 1, 2, 3, 4;
        DROP TABLE spot_month;""")


def main():
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS postgis WITH SCHEMA public")
        conn.execute("DROP SCHEMA IF EXISTS build CASCADE; CREATE SCHEMA build; SET search_path = build, public")
        with conn.cursor() as cur:
            year = load_areas(cur)
            built_from = sources()
            months = load_crimes(cur)
            load_home_office(cur, months)
            load_ons_years(cur)
            load_gmp(cur)
            load_scotland(cur)
            summarise(cur, months)
            cur.execute("CREATE TABLE about (population_year int, built timestamptz, sources jsonb)")
            cur.execute("INSERT INTO about VALUES (%s, now(), %s)", (year, json.dumps(built_from)))
            cur.execute("ANALYZE")
        conn.execute("DROP SCHEMA IF EXISTS crime CASCADE; ALTER SCHEMA build RENAME TO crime")
    print("Done")


def report_changed():
    record = Path(__file__).parent / "published.json"
    old = json.loads(record.read_text())["sources"] if record.exists() else None
    changed = sources() != old
    print("New data is available" if changed else "Nothing new since the last update")
    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"changed={str(changed).lower()}\n")


if __name__ == "__main__":
    report_changed() if "--changed" in sys.argv else main()

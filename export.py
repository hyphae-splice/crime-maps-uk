"""Turn the crime database into a static website in site/, then check it is safe to publish.

    DATABASE_URL=postgresql://... python export.py [--accept-changes]

It exits with an error if the figures look wrong compared with the last published update
(published.json). Use --accept-changes once you have confirmed that a big change is real.
"""
import csv, gzip, html, json, math, os, re, shutil, sys
from pathlib import Path

import psycopg
from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import Writer
from psycopg.rows import dict_row

ROOT = Path(__file__).parent
SITE = ROOT / "site"
WORLD = 20037508.342789244

# Limits for the safety check. All are changes since the last published update.
MAX_TOTAL_CHANGE = 0.10      # national rate, all crime
MAX_TYPE_CHANGE = 0.25       # national rate, any one crime type
MAX_FORCE_CHANGE = 0.25      # one force's rate, all crime
MAX_DISTRICTS_LOST = 5       # districts that had a rate and no longer do
MAX_LOCATED_CHANGE = 0.15    # crimes with a map point
MIN_DISTRICTS = 300
PLAUSIBLE_SCOTLAND = (35, 90)  # Scottish crimes per 1,000, excluding offences
MAX_SITE_MB = 900            # GitHub Pages allows 1 GB
PLAUSIBLE_RATE = (50, 120)   # national, all crime excluding anti-social behaviour


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, separators=(",", ":"), default=str), encoding="utf-8")


def slugs(rows):
    """{code: web address part}, such as leicester or st-helens."""
    out = {r["code"]: re.sub(r"[^a-z0-9]+", "-", r["name"].lower().replace("'", "")).strip("-") for r in rows}
    if len(set(out.values())) != len(out):
        raise RuntimeError("Two districts would share a web address")
    return out


def write_csv(path, header, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:     # the mark helps Excel read accents
        out = csv.writer(f)
        out.writerow(header)
        out.writerows(rows)


def write_page(slug, page, version):
    """One web page for one district, from templates/district.html."""
    text = (ROOT / "templates/district.html").read_text(encoding="utf-8")
    data = json.dumps(page, separators=(",", ":"), default=str).replace("<", "\\u003c")
    for key, value in {"name": html.escape(page["name"]), "summary": html.escape(page["summary"]), "version": str(version), "data": data}.items():
        text = text.replace("{{" + key + "}}", value)
    path = SITE / "district" / slug / "index.html"
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")


def summary_line(name, a, places, first, last):
    if a["rate"] is None:
        return f"Police-recorded crime in {name}: trends, crime types and downloads."
    return (f"{name} had {a['rate']:.1f} recorded crimes per 1,000 residents a year, ranked {a['rank']} of {places}. "
            f"Latest figures: {first:%B %Y} to {last:%B %Y}.")


def district_pages(rows, categories, periods, version, slug):
    """A page and a CSV for each district in England, Wales and Northern Ireland, and one CSV of them all."""
    latest = periods[0]
    figures = rows("""
        SELECT r.code, r.category, r.period, r.crimes, round(r.rate::numeric, 2)::float8 rate, r.months, r.filled, r.source, r.year_end,
               round(c.change::numeric, 1)::float8 change, CASE WHEN r.rate IS NOT NULL THEN rank() OVER (PARTITION BY r.category, r.period ORDER BY r.rate DESC NULLS LAST) END::int AS rank
          FROM lad_rate r LEFT JOIN lad_change c USING (code, category, period) ORDER BY r.code, r.category, r.period""")
    everywhere = {r["category"]: r["rate"] for r in rows("""
        SELECT category, round((sum(rate * population) / sum(population))::numeric, 2)::float8 rate
          FROM lad_rate JOIN lad USING (code) WHERE period = 0 AND rate IS NOT NULL GROUP BY 1""")}
    names = {r["code"]: r for r in rows("SELECT code, name, population FROM lad WHERE force IS NOT NULL")}
    label, order = {c["id"]: c["name"] for c in categories}, [c["id"] for c in categories]
    months = [r["month"] for r in rows("SELECT DISTINCT month FROM force_month ORDER BY 1")]
    cells = {}
    for r in rows("SELECT code, category, month, n, source FROM cell"):
        cells.setdefault(r["code"], {})[r["category"], r["month"]] = r["n"], r["source"]
    now = {}
    for f in figures:
        if f["period"] == 0:
            now.setdefault(f["code"], {})[f["category"]] = f
    for code, area in names.items():
        mine, people = cells.get(code, {}), area["population"]
        value = lambda c, m: round(mine[c, m][0] * 1000 / people, 3) if (c, m) in mine else None
        kind = lambda c, m: 0 if (c, m) not in mine or mine[c, m][1] is None else 1 if mine[c, m][1] == "Home Office" else 2
        write_page(slug[code], {
            "code": code, "name": area["name"], "region": "uk", "population": people, "places": len(names), "csv": slug[code] + ".csv",
            "first": latest["first"], "last": latest["last"], "months": months,
            "summary": summary_line(area["name"], now[code][0], len(names), latest["first"], latest["last"]),
            "types": [{"name": label[c], "all": everywhere.get(c), **{k: now[code][c][k] for k in ("crimes", "rate", "rank", "change", "months", "filled", "source", "year_end")},
                       "rates": [value(c, m) for m in months], "filledMonths": [kind(c, m) for m in months]} for c in order]}, version)
        write_csv(SITE / f"data/csv/{slug[code]}.csv", ["District", "Code", "Month", "Crime type", "Crimes", "Per 1,000 residents", "Source"],
                  [[area["name"], code, f"{m:%Y-%m}", label[c], round(mine[c, m][0], 1), value(c, m), mine[c, m][1] or "police.uk"]
                   for c in order for m in months if (c, m) in mine])
    span = {p["id"]: p for p in periods}
    write_csv(SITE / "data/csv/all-districts.csv",
              ["District", "Code", "From", "To", "Crime type", "Crimes", "Months of data", "Yearly rate per 1,000 residents", "Change on year before (%)", "Rank", "Source where not police.uk"],
              [[names[f["code"]]["name"], f["code"], *((f"{f['year_end'].year - 1}-{f['year_end'].month + 1:02}" if f["year_end"].month < 12 else f"{f['year_end'].year}-01", f"{f['year_end']:%Y-%m}")
                if f["year_end"] else (f"{span[f['period']]['first']:%Y-%m}", f"{span[f['period']]['last']:%Y-%m}")),
                label[f["category"]], f["crimes"], f["months"], f["rate"], f["change"], f["rank"], f["source"]] for f in figures])


def scotland(rows, version, slug):
    """The Scottish view: the same file layout as the main map, under data/scotland/."""
    folder = SITE / "data/scotland"
    categories = rows("""
        SELECT id, slug, name, (SELECT percentile_cont(ARRAY[0.2, 0.4, 0.6, 0.8]) WITHIN GROUP (ORDER BY n * 1000.0 / population) FROM scot
                                 WHERE category = id AND first = (SELECT max(first) FROM scot)) edges FROM scot_category ORDER BY id""")
    years = [r["first"] for r in rows("SELECT DISTINCT first FROM scot ORDER BY 1 DESC")]
    periods = [{"id": i, "first": y, "last": y.replace(year=y.year + 1, month=3)} for i, y in enumerate(years)]
    write(folder / "meta.json", {"version": version, "annual": True, "periods": periods, "categories": categories, "gaps": []})
    figures = {}
    for r in rows("""SELECT i.id, s.code, l.name, s.category, s.first, s.n crimes, (s.n * 1000.0 / s.population)::float8 exact,
                            round(s.n * 1000.0 / s.population, 2)::float8 rate, s.population, 12 AS months, 0 AS filled, NULL AS source, NULL AS year_end,
                            CASE WHEN b.n >= 50 THEN round(100.0 * (s.n - b.n) / b.n, 1)::float8 END change,
                            rank() OVER (PARTITION BY s.category, s.first ORDER BY s.n * 1.0 / s.population DESC)::int AS rank, false AS detail
                       FROM scot s JOIN lad l USING (code) JOIN lad_id i USING (code)
                       LEFT JOIN scot b ON b.code = s.code AND b.category = s.category AND b.first = s.first - interval '1 year'
                      ORDER BY s.n * 1.0 / s.population DESC, l.name"""):
        figures.setdefault((r["category"], r["first"]), []).append({**r, "slug": slug[r["code"]]})
    keep = ("id", "code", "name", "slug", "rate", "crimes", "months", "filled", "source", "year_end", "change", "detail")
    for c in categories:
        for p in periods:
            write(folder / f"areas/{c['slug']}-{p['id']}.json", [{k: a[k] for k in keep} for a in figures[c["id"], p["first"]]])
        series = {}
        for y in reversed(years):
            for a in figures[c["id"], y]:
                series.setdefault(a["code"], {"rates": []})["rates"].append(round(a["exact"], 3))
        write(folder / f"trend/{c['slug']}.json", {"months": list(reversed(years)), "areas": series})
    everywhere = {c["id"]: round(sum(a["crimes"] for a in figures[c["id"], years[0]]) * 1000 / sum(a["population"] for a in figures[c["id"], years[0]]), 2) for c in categories}
    councils = {a["code"]: a for a in figures[0, years[0]]}
    at = {(a["code"], c, y): a for (c, y), group in figures.items() for a in group}
    for code, area in councils.items():
        write_page(slug[code], {
            "code": code, "name": area["name"], "region": "scotland", "annual": True, "population": area["population"], "places": len(councils), "csv": slug[code] + ".csv",
            "first": periods[0]["first"], "last": periods[0]["last"], "months": list(reversed(years)),
            "summary": summary_line(area["name"], area, len(councils), periods[0]["first"], periods[0]["last"]),
            "types": [{"name": c["name"], "all": everywhere[c["id"]], **{k: at[code, c["id"], years[0]][k] for k in ("crimes", "rate", "rank", "change", "months", "filled", "source", "year_end")},
                       "rates": [round(at[code, c["id"], y]["exact"], 3) for y in reversed(years)], "filledMonths": []} for c in categories]}, version)
    line = lambda a, c, y: [a["name"], a["code"], f"{y.year}/{y.year % 100 + 1:02}", c["name"], a["crimes"], a["rate"], a["change"], a["rank"]]
    head = ["Council", "Code", "Year", "Crime type", "Crimes", "Per 1,000 residents", "Change on year before (%)", "Rank in Scotland"]
    for code in councils:
        write_csv(SITE / f"data/csv/{slug[code]}.csv", head, [line(at[code, c["id"], y], c, y) for c in categories for y in reversed(years)])
    write_csv(SITE / "data/csv/all-scottish-councils.csv", head, [line(at[code, c["id"], y], c, y) for code in councils for c in categories for y in reversed(years)])
    return {"councils": len(councils), "rate": everywhere[0], "year": f"{years[0]:%Y-%m}"}


def tiles(cur, table, zooms, low_until=0):
    """Write one PMTiles file: every map tile for a table, in a single file."""
    x0, y0, x1, y1 = cur.execute(f"SELECT ST_XMin(e), ST_YMin(e), ST_XMax(e), ST_YMax(e) FROM (SELECT ST_Extent(geom) e FROM {table}) s").fetchone().values()
    ids, blobs = [], {}
    for z in zooms:
        geom, size = "geom_low" if z < low_until else "geom", 2 * WORLD / 2 ** z
        cur.execute(f"""
            WITH spot AS (SELECT DISTINCT x, y FROM {table}, 
                            generate_series(floor((ST_XMin(geom) + {WORLD}) / {size})::int, floor((ST_XMax(geom) + {WORLD}) / {size})::int) x,
                            generate_series(floor(({WORLD} - ST_YMax(geom)) / {size})::int, floor(({WORLD} - ST_YMin(geom)) / {size})::int) y)
            SELECT x, y, (SELECT ST_AsMVT(q, '{table}', 4096, 'g', 'id') FROM (
                     SELECT id, code, name{", lad" if table == "lsoa" else ""}, ST_AsMVTGeom({geom}, ST_TileEnvelope({z}, x, y)) g
                       FROM {table} JOIN {table}_id USING (code) WHERE {geom} && ST_TileEnvelope({z}, x, y)) q WHERE g IS NOT NULL) mvt FROM spot""")
        for row in cur:
            if row["mvt"]:
                blobs[zxy_to_tileid(z, row["x"], row["y"])] = gzip.compress(bytes(row["mvt"]), mtime=0)
    write_map(table, blobs, zooms, (x0, y0, x1, y1), {"code": "String", "name": "String"})


def write_map(name, blobs, zooms, bounds, fields):
    x0, y0, x1, y1 = bounds
    lon = lambda x: int(x / WORLD * 180 * 1e7)
    lat = lambda y: int(math.degrees(2 * math.atan(math.exp(y / WORLD * math.pi)) - math.pi / 2) * 1e7)
    path = SITE / "data" / f"{name}.pmtiles"
    with open(path, "wb") as f:
        out = Writer(f)
        for tile_id in sorted(blobs):
            out.write_tile(tile_id, blobs[tile_id])
        out.finalize({"tile_type": TileType.MVT, "tile_compression": Compression.GZIP,
                      "min_zoom": min(zooms), "max_zoom": max(zooms), "center_zoom": min(zooms),
                      "min_lon_e7": lon(x0), "min_lat_e7": lat(y0), "max_lon_e7": lon(x1), "max_lat_e7": lat(y1),
                      "center_lon_e7": lon((x0 + x1) / 2), "center_lat_e7": lat((y0 + y1) / 2)},
                     {"vector_layers": [{"id": name.split("-")[0], "fields": fields}]})
    print(f"  {name} map: {len(blobs):,} tiles, largest {max(map(len, blobs.values())) // 1000} KB, {path.stat().st_size / 1e6:.0f} MB")


def spot_tiles(cur, period):
    """Crimes at each map point. Each point holds c0 (the total) and c1 to c14 (one per crime type).

    At zooms 10 and 11 nearby points are added together on a fine grid, to keep tiles small."""
    blobs = {}
    for z, grid in ((10, 128), (11, 256), (12, 4096), (13, 4096)):
        size, step = 2 * WORLD / 2 ** z, 4096 // grid
        name = "min(name)" if z == 13 else "NULL::text"
        cur.execute(f"""
            WITH at AS (SELECT category, n, name, (x + {WORLD}) / {size} u, ({WORLD} - y) / {size} v FROM spot WHERE period = {period}),
            cell AS (SELECT floor(u)::int tx, floor(v)::int ty, category, n, name,
                            floor((u - floor(u)) * {grid})::int * {step} + {step // 2} px, floor((v - floor(v)) * {grid})::int * {step} + {step // 2} py FROM at),
            kind AS (SELECT tx, ty, px, py, category, sum(n)::int n, {name} AS name FROM cell GROUP BY 1, 2, 3, 4, 5),
            merged AS (SELECT tx, ty, ST_MakePoint(px, py) g, min(name) AS name,
                              jsonb_object_agg('c' || category, n) || jsonb_build_object('c0', coalesce(sum(n) FILTER (WHERE category <> 1), 0)) props
                         FROM kind GROUP BY tx, ty, px, py)
            SELECT tx, ty, ST_AsMVT(row, 'spot', 4096, 'g') mvt
              FROM merged row GROUP BY tx, ty""")
        for r in cur:
            blobs[zxy_to_tileid(z, r["tx"], r["ty"])] = gzip.compress(bytes(r["mvt"]), mtime=0)
    bounds = cur.execute("SELECT min(x) x0, min(y) y0, max(x) x1, max(y) y1 FROM spot WHERE period = %s", (period,)).fetchone()
    write_map(f"spot-{period}", blobs, range(10, 14), tuple(bounds.values()), {f"c{i}": "Number" for i in range(15)} | {"name": "String"})


def export(cur):
    shutil.rmtree(SITE, ignore_errors=True)
    (SITE / "data").mkdir(parents=True)
    shutil.copytree(ROOT / "web", SITE, dirs_exist_ok=True)
    (SITE / ".nojekyll").touch()
    page = SITE / "index.html"
    page.write_text(page.read_text(encoding="utf-8").replace("{{version}}", str(cur.execute("SELECT extract(epoch FROM built)::bigint v FROM about").fetchone()["v"])), encoding="utf-8")

    def rows(sql, *args):
        return cur.execute(sql, args).fetchall()

    for table in ("lad", "lsoa"):    # small numeric ids let the page colour shapes without new tiles
        cur.execute(f"CREATE TEMP TABLE {table}_id AS SELECT code, (row_number() OVER (ORDER BY code) - 1)::int id FROM {table}")
        cur.execute(f"ALTER TABLE {table}_id ADD PRIMARY KEY (code); ANALYZE {table}_id")

    categories = rows("SELECT id, slug, name, edges FROM category JOIN band ON band.category = id ORDER BY id")
    periods = rows("SELECT id, first, last FROM period ORDER BY id")
    about = rows("SELECT population_year, extract(epoch FROM built)::bigint AS version, sources FROM about")[0]
    # Crimes with a map point, by type. The page uses these to give every type a readable heatmap.
    located = {r["category"]: r["n"] for r in rows("SELECT category, sum(n)::int n FROM spot WHERE period = 0 GROUP BY 1")}
    located[0] = sum(n for c, n in located.items() if c != 1)
    # Gaps in police.uk, and how many of the force's districts were filled from elsewhere.
    gaps = rows("""
        SELECT p.id period, f.force, k.slug category, to_char(f.month, 'YYYY-MM-DD') AS month,
               count(DISTINCT l.code)::int districts, count(DISTINCT c.code)::int filled, max(c.source) AS source
          FROM force_month f JOIN category k ON k.id = f.category JOIN period p ON f.month BETWEEN p.first AND p.last
          JOIN lad l USING (force)
          LEFT JOIN cell c ON c.code = l.code AND c.category = f.category AND c.month = f.month
         WHERE NOT f.usable GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 4""")
    write(SITE / "data/meta.json", {**{k: about[k] for k in ("population_year", "version")}, "periods": periods, "gaps": gaps,
                                    "categories": [{**{k: c[k] for k in ("id", "slug", "name", "edges")}, "located": located.get(c["id"], 0)} for c in categories]})

    slug = slugs(rows("SELECT code, name FROM lad"))
    cur.execute("CREATE TEMP TABLE lad_slug (code text PRIMARY KEY, slug text)")
    cur.executemany("INSERT INTO lad_slug VALUES (%s, %s)", list(slug.items()))
    district_pages(rows, categories, periods, about["version"], slug)
    scottish = scotland(rows, about["version"], slug)

    for c in categories:
        for p in periods:
            write(SITE / f"data/areas/{c['slug']}-{p['id']}.json", rows("""
                SELECT i.id, l.code, l.name, u.slug, l.force, round(r.rate::numeric, 2)::float8 rate, r.crimes, r.months, r.filled, r.year_end, r.source,
                       round(ch.change::numeric, 1)::float8 change,
                       EXISTS (SELECT FROM lsoa s JOIN lsoa_rate q ON q.code = s.code AND q.category = r.category AND q.period = r.period
                                WHERE s.lad = l.code) AS detail
                  FROM lad l JOIN lad_id i USING (code) JOIN lad_slug u USING (code) JOIN lad_rate r ON r.code = l.code AND r.category = %s AND r.period = %s
                  LEFT JOIN lad_change ch ON ch.code = l.code AND ch.category = r.category AND ch.period = r.period
                 ORDER BY r.rate DESC NULLS LAST, l.name""", c["id"], p["id"]))
            detail = rows("""SELECT round(r.rate::numeric, 1)::float8 rate, r.crimes, r.months FROM lsoa_id i
                               LEFT JOIN lsoa_rate r ON r.code = i.code AND r.category = %s AND r.period = %s ORDER BY i.id""", c["id"], p["id"])
            write(SITE / f"data/lsoa/{c['slug']}-{p['id']}.json", {k: [d[k] for d in detail] for k in ("rate", "crimes", "months")})
        trend = rows("""SELECT l.code, array_agg(round((c.n * 1000 / l.population)::numeric, 3)::float8 ORDER BY m) rates,
                               -- 1: a quarter spread over its months; 2: the force's own monthly count
                               array_agg(CASE WHEN c.source IS NULL THEN 0 WHEN c.source = 'Home Office' THEN 1 ELSE 2 END ORDER BY m) filled
                          FROM lad l CROSS JOIN (SELECT DISTINCT month m FROM force_month) s
                          LEFT JOIN cell c ON c.code = l.code AND c.month = m AND c.category = %s
                         WHERE l.force IS NOT NULL GROUP BY 1""", c["id"])
        write(SITE / f"data/trend/{c['slug']}.json", {"months": [r["month"] for r in rows("SELECT DISTINCT month FROM force_month ORDER BY 1")],
                                                      "areas": {t["code"]: {"rates": t["rates"], **({"filled": t["filled"]} if any(t["filled"]) else {})} for t in trend}})
    tiles(cur, "lad", range(4, 11), low_until=8)
    tiles(cur, "lsoa", range(10, 13))
    for p in periods:
        spot_tiles(cur, p["id"])

    national = {r["slug"]: r["rate"] for r in rows("""
        SELECT k.slug, round((sum(r.rate * l.population) / sum(l.population))::numeric, 3)::float8 rate FROM lad_rate r
          JOIN lad l USING (code) JOIN category k ON k.id = r.category WHERE period = 0 AND r.rate IS NOT NULL GROUP BY 1 ORDER BY 1""")}
    forces = {r["force"]: r["rate"] for r in rows("""
        SELECT l.force, round((sum(r.rate * l.population) / sum(l.population))::numeric, 1)::float8 rate FROM lad_rate r
          JOIN lad l USING (code) WHERE period = 0 AND category = 0 AND r.rate IS NOT NULL GROUP BY 1 ORDER BY 1""")}
    return {"version": about["version"], "scotland": scottish, "sources": about["sources"], "latest_month": str(periods[0]["last"])[:7], "national_rates": national, "force_rates": forces, "located": located[0],
            "districts": [r["code"] for r in rows("SELECT code FROM lad_rate WHERE period = 0 AND category = 0 AND rate IS NOT NULL ORDER BY 1")]}


def problems(new, old):
    """Plain-English reasons not to publish."""
    found = []
    rate = new["national_rates"]["all"]
    if not PLAUSIBLE_RATE[0] <= rate <= PLAUSIBLE_RATE[1]:
        found.append(f"The national rate is {rate:.1f} per 1,000, outside the plausible range {PLAUSIBLE_RATE}.")
    if len(new["districts"]) < MIN_DISTRICTS:
        found.append(f"Only {len(new['districts'])} districts have a rate; at least {MIN_DISTRICTS} are expected.")
    if new["scotland"]["councils"] != 32 or not PLAUSIBLE_SCOTLAND[0] <= new["scotland"]["rate"] <= PLAUSIBLE_SCOTLAND[1]:
        found.append(f"Scotland looks wrong: {new['scotland']['councils']} councils, {new['scotland']['rate']:.1f} crimes per 1,000.")
    if new["site_mb"] > MAX_SITE_MB:
        found.append(f"The site is {new['site_mb']} MB, too close to the 1 GB limit.")
    if not old:
        return found
    if new["latest_month"] < old["latest_month"]:
        found.append(f"The newest month went backwards, from {old['latest_month']} to {new['latest_month']}.")
    lost = set(old["districts"]) - set(new["districts"])
    if len(lost) > MAX_DISTRICTS_LOST:
        found.append(f"{len(lost)} districts lost their rate: {', '.join(sorted(lost)[:10])}.")

    def compare(label, before, after, limit):
        for key in before:
            if key not in after:
                found.append(f"{label} {key} is missing.")
            elif before[key] and abs(after[key] / before[key] - 1) > limit:
                found.append(f"{label} {key} moved {100 * (after[key] / before[key] - 1):+.0f}%, from {before[key]:.1f} to {after[key]:.1f} per 1,000.")
    compare("National rate for", {"all": old["national_rates"]["all"]}, new["national_rates"], MAX_TOTAL_CHANGE)
    compare("National rate for", {k: v for k, v in old["national_rates"].items() if k != "all"}, new["national_rates"], MAX_TYPE_CHANGE)
    if "located" in old and abs(new["located"] / old["located"] - 1) > MAX_LOCATED_CHANGE:
        found.append(f"Crimes with a map point went from {old['located']:,} to {new['located']:,}.")
    compare("Force", old["force_rates"], new["force_rates"], MAX_FORCE_CHANGE)
    return found


def main():
    print("Website files")
    with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row, options="-c search_path=crime,public") as conn:
        summary = export(conn.cursor())
    files = [f for f in SITE.rglob("*") if f.is_file()]
    summary["site_mb"] = round(sum(f.stat().st_size for f in files) / 1e6)
    print(f"  {len(files)} files, {summary['site_mb']} MB")
    (ROOT / "summary.json").write_text(json.dumps(summary, indent=1) + "\n")

    record = ROOT / "published.json"
    found = problems(summary, json.loads(record.read_text()) if record.exists() else None)
    if found:
        text = "The new figures need checking before they go live:\n\n" + "\n".join("- " + p for p in found)
        print(text)
        (ROOT / "problems.md").write_text(text + "\n")
        if "--accept-changes" not in sys.argv:
            sys.exit(1)
        print("Accepted by --accept-changes")
    else:
        print("Checks passed")


if __name__ == "__main__":
    main()

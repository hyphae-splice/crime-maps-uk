"""Open the published site in a real browser and check that it is this update, and that it works.

    python check_live.py https://name.github.io/repository/ [version]

GitHub can replace the site a minute or so after publishing if Pages is set to the wrong source,
so the workflow runs this after a pause.
"""
import json, os, sys, time, urllib.request

from playwright.sync_api import sync_playwright

SETTING = ("The address works but is not serving the map. In Settings > Pages, Source must be "
           "'GitHub Actions', not 'Deploy from a branch'.")


def fetch(url, headers=None):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "uk-crime-map-check", **(headers or {})}), timeout=60) as r:
        return r.status, r.read()


def files(base, version):
    """Check that the right files are there. Returns a problem, or None."""
    fresh = f"?check={time.time():.0f}"
    if b"common.js" not in fetch(base + fresh)[1]:
        return SETTING
    live = json.loads(fetch(base + "data/meta.json" + fresh)[1])["version"]
    if version and live != version:
        return f"The site is still showing an older update ({live}, expected {version})."
    for name in ("lad", "lsoa", "spot-0"):
        status, body = fetch(f"{base}data/{name}.pmtiles{fresh}", {"Range": "bytes=0-6"})
        if status != 206 or body != b"PMTiles":
            return f"The map file {name}.pmtiles cannot be read in parts."
    for page in ("data/scotland/meta.json", "data/csv/all-districts.csv"):
        fetch(base + page + fresh)
    return None


def browser(base):
    """Open the map and a district page as a visitor would."""
    errors = []
    with sync_playwright() as p:
        chrome = p.chromium.launch(channel=os.environ.get("BROWSER_CHANNEL", "chrome") or None,
                                   args=["--use-gl=swiftshader", "--enable-unsafe-swiftshader"])
        page = chrome.new_page(viewport={"width": 1200, "height": 800})
        page.on("pageerror", lambda e: errors.append(str(e)))
        for region, least in (("uk", 300), ("scotland", 32)):
            page.goto(f"{base}?region={region}")
            page.wait_for_selector("html[data-ready=yes]", timeout=90000)
            shown = page.locator("#rows tr").count()
            if shown < least:
                return f"The {region} table shows {shown} places; at least {least} are expected."
            page.wait_for_function("map.queryRenderedFeatures({layers: ['lad']}).some(f => f.state.rate != null)", timeout=60000)
        page.goto(base + "district/leicester/")
        page.wait_for_selector("#chart svg", timeout=30000)
        chrome.close()
    return f"The page reported an error: {errors[0]}" if errors else None


def main():
    base = sys.argv[1].rstrip("/") + "/"
    version = int(sys.argv[2]) if len(sys.argv) > 2 else None
    for attempt in range(8):            # new files can take a few minutes to reach every server
        try:
            problem = files(base, version) or browser(base)
        except Exception as err:        # any failure here means that a visitor could hit it too
            problem = f"{type(err).__name__}: {str(err).splitlines()[0]}"
        if not problem:
            print("The live site works")
            return
        print(f"Attempt {attempt + 1}: {problem}")
        time.sleep(45)
    with open("problems.md", "w") as f:
        f.write(f"The update was published, but the live site is not working:\n\n- {problem}\n")
    sys.exit(1)


if __name__ == "__main__":
    main()

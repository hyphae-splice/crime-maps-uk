# UK crime comparison map

**https://hyphae-splice.github.io/crime-maps-uk/**

Compares police-recorded crime per 1,000 residents across the UK. It is a static website that updates itself with GitHub Actions and is hosted free on GitHub Pages.

- **Rates** by district, and by neighbourhood (LSOA) when zoomed in
- **Change** on the year before, by district
- **Heatmap** of where crimes are recorded in a town, with dots at street level
- **Postcode search**
- **A page for each district**, with its trend, crime types, rank and a CSV download, such as `/district/leicester/`
- **Scotland** as a separate view, because it records crime differently

| File | Job |
|---|---|
| `load.py` | Downloads the data and builds a temporary database |
| `export.py` | Turns the database into website files in `site/`, and checks the figures |
| `web/` | The map page, and the chart and styles it shares with the district pages |
| `templates/district.html` | The page made for each district |
| `check_live.py` | Opens the published site in a browser to check that it works |
| `.github/workflows/update.yml` | Runs the update and publishes it |
| `manual/gmp-neighbourhood-crime.xlsx` | Greater Manchester Police's own figures, updated by hand |
| `serve.py` | Previews the site on your computer |
| `published.json` | Made by the first update. The figures last published, used by the safety check |
| `LATER.md` | Ideas saved for later |

## Put it online

1. Create a **public** GitHub repository with a `main` branch and add these files, including the `.github` folder.
2. Straight away, open **Settings > Pages** and set **Source** to **GitHub Actions**, not **Deploy from a branch**. With the wrong one, the map appears briefly and is then replaced by this README. The first build takes 10 minutes or more, so there is time to do this before it publishes.
3. Watch the run in the **Actions** tab. When it finishes, the site is at `https://<your-name>.github.io/<repository>/`.

If you missed step 2 and the run failed, set the source and choose **Re-run all jobs**.

GitHub Pages does not allow commercial sites. For one of those, host the `site/` folder elsewhere. The host must support range requests, because the map files are read in parts.

## How it updates

Every Wednesday it checks for a new police.uk archive, or a new Home Office, ONS or Scottish Government release. If none has changed, it stops. Otherwise it rebuilds, checks and publishes. It also rebuilds when you change the code.

**One file to update by hand.** Greater Manchester Police's website refuses automated downloads. About once a month, download the spreadsheet from its [Neighbourhood crime page](https://www.gmp.police.uk/police-forces/greater-manchester-police/areas/greater-manchester-force-content/sd/stats-and-data/neighbourhood-crime/), rename it `gmp-neighbourhood-crime.xlsx`, and upload it to the `manual` folder on GitHub, replacing the old one. The site then rebuilds itself. If you forget, nothing breaks: once fewer than 9 of the latest 12 months are covered, those rates go back to the ONS yearly figures. If the new file does not add up or disagrees with ONS by more than 5%, the update stops and opens an issue.

**Safety check.** It does not publish, and opens a GitHub issue, if compared with the last update:

- the national rate moves by more than 10%, or one crime type by more than 25%
- one force's rate moves by more than 25%
- the number of crimes with a map point moves by more than 15%
- the site grows past 900 MB (GitHub Pages allows 1 GB; it is about 157 MB now)
- more than 5 districts lose their rate
- the newest month goes backwards

The old site stays up. If the change is real, open **Actions > Update the crime map > Run workflow** and tick **Publish even if the safety check objects**. The limits are at the top of `export.py`.

**Live check.** After publishing, it waits a few minutes, then opens the real site in Chrome. It checks that the site is this update, that the maps draw for both parts of the UK, and that a district page works. If not, it opens an issue.

GitHub turns off schedules in public repositories after 60 days without activity. Each update saves `published.json` to the repository, which should prevent that. If updates stop, look for an **Enable workflow** button in the Actions tab.

## Build it on your computer

You need Docker and Python 3.11 or later.

```sh
docker compose up -d
pip install -r requirements.txt
export DATABASE_URL=postgresql://crime:crime@localhost/crime
python load.py       # about 8 minutes
python export.py
python serve.py      # then open http://localhost:8000
```

## How the figures are made

- **Rate** = crimes in 12 months per 1,000 residents. The latest Nomis mid-year estimate is used for every period.
- **Unusable months.** A force's month is dropped if its police.uk total is under 75% of that force's median. One crime type is dropped if it is under 40% of its median (tested where the median is 100 or more).
- **Filling gaps.** If a month is unusable, the Home Office count for that whole quarter replaces it, spread evenly over the three months. This is done only if the force placed at least 90% of that quarter's crimes in districts, and only where the two sources normally agree within 15%.
- **Fewer than 9 usable months.** The district shows the latest full official year instead, if it ends no more than a year before the period does. ONS yearly tables are used first, then four good Home Office quarters in a row.
- **Still missing.** Remaining usable months are scaled to a year.
- **The total** excludes anti-social behaviour, which forces record very differently and the Home Office does not count. If one crime type is missing and cannot be filled yet, the total runs slightly low. The page lists these cases.
- **Change** compares only months that have a figure in both years, and needs at least 50 crimes in the earlier one.
- **Colours** use one set of bands per crime type at every zoom and in every period.

These thresholds are this project's own, not official. They are at the top of `load.py`.

**How well do the sources match?** In quarters both cover fully (January 2024 to June 2026), Home Office totals were within 3% of police.uk nationally for every crime type except "Other crime", which was 8% lower. Individual forces vary more.

**Where locations come from.** For rates, police.uk gives each crime in England and Wales an LSOA code, and the map counts crimes by that code. Northern Ireland has no codes, so coordinates are used to find each crime's district.

**Heatmap and dots.** These use police.uk's latitude and longitude. To protect victims, police.uk moves every crime to the nearest of a fixed list of map points, such as the middle of a street or a shopping centre. So a dot is a group of crimes recorded nearby, not where any of them happened. Only counts per point are published, not individual crimes.

- They use police.uk only, as published. Gaps are not filled or scaled up.
- Districts with fewer than nine usable months are striped, so that missing data does not look like low crime. That includes all of Greater Manchester.
- The heat scale is relative. Rarer crime types are boosted so that each shows its own pattern, so do not compare colours between types or zoom levels.
- At zooms 10 and 11, nearby points are added together to keep the map quick to load.

**Scotland.** Official yearly counts by council, April to March, from the Scottish Government's open data. The build stops unless the 32 councils add up to the national figure for every crime type and year. Rates use the population in the middle of each year, and are within 2% of the published ones. Scotland has its own law and recording standard, so its figures have separate colours, crime types and ranking, and must not be compared with the rest of the UK.

## Known limits

- Scotland does not publish to police.uk, so it has no heatmap, neighbourhoods or monthly figures.
- **Greater Manchester** publishes nothing to police.uk while it replaces its records system, planned for spring 2027. Burglary, robbery, theft from the person and vehicle crime come from the force's own monthly spreadsheet. Everything else, including the total, comes from the ONS yearly tables, currently the year to June 2026, and those trend lines stop at December 2025. There is no neighbourhood detail, because neither source has locations smaller than a borough. Crimes at Manchester Airport are not counted in any district.
- Home Office figures arrive about four months after the quarter ends, so the newest gaps stay open until then.
- Some partnership areas cover several districts, so those districts cannot be filled.
- Northern Ireland has no Home Office figures or LSOA codes. Its crimes are matched to districts by location.
- British Transport Police is left out because it appears in only some months.
- Crimes without a location are left out. The share differs by force.
- If ONS or GOV.UK renames a file, the update stops and opens an issue. Update the names at the top of `load.py`.

## Licences

Code: MIT, see `LICENSE`. That does not cover the data below, including the spreadsheet in `manual/`.

Crime (police.uk, Home Office, ONS), boundary and population data: Open Government Licence v3.0. Contains OS data © Crown copyright and database right. Base map: OpenFreeMap, © OpenMapTiles, data from OpenStreetMap. Keep the credits on the page. Greater Manchester Police's page states no licence; its figures are used with permission reported by the project owner.

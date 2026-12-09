"""Collect download stats (npm, PyPI, GitHub) into history.json and render the profile card.

Runs daily from .github/workflows/stats.yml. Standard library only.
GitHub traffic (clones, views) needs STATS_TOKEN: a fine-grained token with
"Administration: read" on the owner's repositories. GitHub keeps traffic for
14 days only, so every run merges it into history.json.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
HISTORY = ROOT / "history.json"
CONFIG = json.loads((ROOT / "config.json").read_text())
TODAY = dt.datetime.now(dt.timezone.utc).date()
UA = "profile-stats/1.0 (+https://github.com/%s)" % CONFIG["user"]


def get(url: str, token: str | None = None):
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def safe(label: str, fn):
    try:
        return fn()
    except (urllib.error.URLError, TimeoutError, KeyError, ValueError) as e:
        print(f"warn: {label}: {e}", file=sys.stderr)
        return None


# ---------- collect ----------

def npm_packages() -> list[str]:
    names = set(CONFIG.get("npm_extra", []))
    m = CONFIG.get("npm_maintainer")
    if m:
        res = safe("npm search", lambda: get(
            f"https://registry.npmjs.org/-/v1/search?text=maintainer:{m}&size=100"))
        for o in (res or {}).get("objects", []):
            names.add(o["package"]["name"])
    return sorted(names)


def npm_daily(pkg: str) -> dict[str, int]:
    start = TODAY - dt.timedelta(days=540)  # npm serves up to 18 months per call
    q = urllib.parse.quote(pkg, safe="@")
    res = get(f"https://api.npmjs.org/downloads/range/{start}:{TODAY}/{q}")
    return {d["day"]: d["downloads"] for d in res.get("downloads", [])}


def pypi_daily(pkg: str) -> dict[str, int]:
    res = get(f"https://pypistats.org/api/packages/{pkg}/overall?mirrors=false")
    return {d["date"]: d["downloads"] for d in res["data"]
            if d["category"] == "without_mirrors"}


def gh_repos(token: str | None) -> list[dict]:
    user = CONFIG["user"]
    out, page = [], 1
    while True:
        batch = get(f"https://api.github.com/users/{user}/repos?type=owner&per_page=100&page={page}", token)
        out += batch
        if len(batch) < 100:
            break
        page += 1
    skip = set(CONFIG.get("exclude_repos", []))
    return [r for r in out if not r["fork"] and not r["private"] and not r["archived"]
            and r["name"] not in skip]


def gh_traffic(repo: str, kind: str, token: str) -> dict[str, dict]:
    res = get(f"https://api.github.com/repos/{CONFIG['user']}/{repo}/traffic/{kind}", token)
    return {x["timestamp"][:10]: {"count": x["count"], "uniques": x["uniques"]} for x in res[kind]}


def gh_release_downloads(repo: str, token: str | None) -> int:
    rel = get(f"https://api.github.com/repos/{CONFIG['user']}/{repo}/releases?per_page=100", token)
    return sum(a["download_count"] for r in rel for a in r.get("assets", []))


def collect(h: dict) -> None:
    token = os.environ.get("STATS_TOKEN") or None
    ro_token = token or os.environ.get("GITHUB_TOKEN") or None

    for pkg in npm_packages():
        days = safe(f"npm {pkg}", lambda: npm_daily(pkg))
        if days:
            h["npm"].setdefault(pkg, {}).update({k: v for k, v in days.items() if k < str(TODAY)})

    for pkg in CONFIG.get("pypi", []):
        days = safe(f"pypi {pkg}", lambda: pypi_daily(pkg))
        if days:
            h["pypi"].setdefault(pkg, {}).update({k: v for k, v in days.items() if k < str(TODAY)})

    repos = safe("github repos", lambda: gh_repos(ro_token)) or []
    snap = {"stars": 0, "release_downloads": 0, "repos": {}}
    for r in repos:
        name = r["name"]
        rd = safe(f"releases {name}", lambda: gh_release_downloads(name, ro_token)) or 0
        snap["stars"] += r["stargazers_count"]
        snap["release_downloads"] += rd
        snap["repos"][name] = {"stars": r["stargazers_count"], "release_downloads": rd}
        if token:
            for kind in ("clones", "views"):
                t = safe(f"{kind} {name}", lambda: gh_traffic(name, kind, token))
                if t:
                    repo_h = h["github"].setdefault(name, {})
                    # Today's bucket is partial: keep only finished days.
                    repo_h.setdefault(kind, {}).update({k: v for k, v in t.items() if k < str(TODAY)})
    if not token:
        print("warn: STATS_TOKEN not set, GitHub clones/views skipped", file=sys.stderr)
    h["snapshots"][str(TODAY)] = snap


# ---------- aggregate ----------

def day_sum(series: dict[str, dict[str, int]], start: dt.date, end: dt.date) -> int:
    s, e = str(start), str(end)
    return sum(v for days in series.values() for d, v in days.items() if s <= d <= e)


def clones_series(h: dict) -> dict[str, dict[str, int]]:
    # Daily unique cloners per repo: raw clone counts are mostly CI and own installs.
    return {repo: {d: x["uniques"] for d, x in v.get("clones", {}).items()}
            for repo, v in h["github"].items()}


def weekly(h: dict, weeks: int):
    end = TODAY - dt.timedelta(days=1)
    gh = clones_series(h)
    rows = []
    for i in range(weeks - 1, -1, -1):
        we = end - dt.timedelta(days=7 * i)
        ws = we - dt.timedelta(days=6)
        rows.append({
            "start": ws, "end": we,
            "npm": day_sum(h["npm"], ws, we),
            "pypi": day_sum(h["pypi"], ws, we),
            "github": day_sum(gh, ws, we),
        })
    return rows


def per_project(h: dict):
    end = TODAY - dt.timedelta(days=1)
    ws = end - dt.timedelta(days=6)
    snap = h["snapshots"].get(str(TODAY), {}).get("repos", {})
    gh = clones_series(h)
    proj: dict[str, dict] = {}

    def row(name):
        return proj.setdefault(name, {"name": name, "links": [], "dl_week": 0, "dl_total": 0,
                                      "clones_week": 0, "stars": 0})

    for reg, label, url in (("npm", "npm", "https://www.npmjs.com/package/{}"),
                            ("pypi", "PyPI", "https://pypi.org/project/{}/")):
        for pkg, days in h[reg].items():
            r = row(pkg.split("/")[-1])
            r["links"].append(f"[{label}]({url.format(pkg)})")
            r["dl_week"] += day_sum({pkg: days}, ws, end)
            r["dl_total"] += sum(days.values())
    for repo in set(gh) | set(snap):
        r = row(repo)
        r["repo"] = True
        r["clones_week"] = day_sum({repo: gh.get(repo, {})}, ws, end)
        r["stars"] = snap.get(repo, {}).get("stars", 0)

    shown, hidden = [], 0
    for r in proj.values():
        if r["dl_total"] or r["stars"] >= 2 or r["clones_week"] >= 10:
            shown.append(r)
        else:
            hidden += 1
    shown.sort(key=lambda r: (-(r["dl_week"] + r["clones_week"]), -r["stars"], r["name"]))
    return shown, hidden


# ---------- render ----------

THEMES = {
    "light": {"bg": "#ffffff", "border": "#d0d7de", "text": "#1f2328", "muted": "#656d76",
              "grid": "#eaeef2", "npm": "#cb3837", "pypi": "#3775a9", "github": "#8250df"},
    "dark": {"bg": "#0d1117", "border": "#30363d", "text": "#e6edf3", "muted": "#8d96a0",
             "grid": "#21262d", "npm": "#f0625f", "pypi": "#58a6ff", "github": "#a371f7"},
}
SERIES = (("npm", "npm"), ("pypi", "PyPI"), ("github", "GitHub unique clones"))


def fmt(n: int) -> str:
    return f"{n:,}"


def nice_max(v: int) -> int:
    if v <= 5:
        return 5
    mag = 10 ** (len(str(v)) - 1)
    for m in (1, 2, 2.5, 5, 10):
        if v <= m * mag:
            return int(m * mag)
    return v


def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render(h: dict, theme: str) -> str:
    c = THEMES[theme]
    rows = weekly(h, CONFIG.get("weeks", 12))
    last = rows[-1]
    prev = rows[-2] if len(rows) > 1 else None
    week_total = last["npm"] + last["pypi"] + last["github"]
    prev_total = (prev["npm"] + prev["pypi"] + prev["github"]) if prev else 0
    all_dl = sum(sum(d.values()) for reg in ("npm", "pypi") for d in h[reg].values())
    snap = h["snapshots"].get(str(TODAY), {})
    stars, n_repos = snap.get("stars", 0), len(snap.get("repos", {}))

    W, H = 840, 340
    px, top, bottom = 56, 132, 296
    plot_w, plot_h = W - px - 28, bottom - top
    ymax = nice_max(max((r["npm"] + r["pypi"] + r["github"]) for r in rows) or 1)
    n = len(rows)
    slot = plot_w / n
    bw = slot * 0.62

    if prev_total:
        ratio = week_total / prev_total
        if ratio >= 3:
            delta = f"×{ratio:.0f} vs previous week"
        else:
            ch = (ratio - 1) * 100
            delta = f"{'+' if ch >= 0 else ''}{ch:.0f}% vs previous week"
    else:
        delta = "first week"

    o = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" '
         f'font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif">',
         f'<rect x="0.5" y="0.5" width="{W-1}" height="{H-1}" rx="10" fill="{c["bg"]}" stroke="{c["border"]}"/>']

    # Header figures.
    stats = [
        (fmt(week_total), "downloads + clones, last 7 days", delta),
        (fmt(all_dl), "npm + PyPI downloads, all time", f"{len(h['npm']) + len(h['pypi'])} packages"),
        (fmt(stars), "GitHub stars", f"{n_repos} public repos"),
    ]
    for i, (big, label, sub) in enumerate(stats):
        x = 28 + i * 270
        o.append(f'<text x="{x}" y="52" font-size="30" font-weight="700" fill="{c["text"]}">{esc(big)}</text>')
        o.append(f'<text x="{x}" y="74" font-size="13" fill="{c["text"]}">{esc(label)}</text>')
        o.append(f'<text x="{x}" y="92" font-size="12" fill="{c["muted"]}">{esc(sub)}</text>')

    # Legend.
    lx = 28
    for key, name in SERIES:
        o.append(f'<rect x="{lx}" y="108" width="10" height="10" rx="2" fill="{c[key]}"/>')
        o.append(f'<text x="{lx + 15}" y="117" font-size="12" fill="{c["muted"]}">{esc(name)}</text>')
        lx += 30 + len(name) * 7.2
    o.append(f'<text x="{W - 28}" y="117" font-size="12" text-anchor="end" fill="{c["muted"]}">'
             f'weekly, updated {TODAY:%b %-d, %Y}</text>')

    # Grid.
    for k in range(5):
        v = ymax * k / 4
        y = bottom - plot_h * k / 4
        o.append(f'<line x1="{px}" y1="{y:.1f}" x2="{W - 28}" y2="{y:.1f}" stroke="{c["grid"]}"/>')
        o.append(f'<text x="{px - 8}" y="{y + 4:.1f}" font-size="11" text-anchor="end" fill="{c["muted"]}">'
                 f'{fmt(int(v))}</text>')

    # Stacked bars.
    for i, r in enumerate(rows):
        x = px + i * slot + (slot - bw) / 2
        y = bottom
        stack = [(k, r[k]) for k, _ in SERIES if r[k] > 0]
        for j, (key, val) in enumerate(stack):
            hgt = plot_h * val / ymax
            y -= hgt
            radius = 3 if j == len(stack) - 1 else 0
            o.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{hgt:.1f}" rx="{radius}" '
                     f'fill="{c[key]}"><title>{esc(r["end"].strftime("%b %-d"))}: {fmt(val)}</title></rect>')
        if i % 2 == (n - 1) % 2:
            o.append(f'<text x="{x + bw / 2:.1f}" y="{bottom + 17}" font-size="11" text-anchor="middle" '
                     f'fill="{c["muted"]}">{r["end"]:%b %-d}</text>')
    o.append("</svg>")
    return "\n".join(o)


def render_table(h: dict) -> str:
    user = CONFIG["user"]
    rows, hidden = per_project(h)
    lines = ["| Project | ★ | Downloads, 7 days | Downloads, all time | Unique clones, 7 days |",
             "|---|--:|--:|--:|--:|"]
    for r in rows:
        name = (f"[{r['name']}](https://github.com/{user}/{r['name']})" if r.get("repo")
                else r["name"])
        links = (" · " + " · ".join(r["links"])) if r["links"] else ""
        dash = lambda v, has: fmt(v) if has else "—"
        lines.append(f"| {name}{links} | {r['stars'] or ''} | {dash(r['dl_week'], r['links'])} | "
                     f"{dash(r['dl_total'], r['links'])} | {fmt(r['clones_week'])} |")
    if hidden:
        lines.append(f"| <sub>+ {hidden} smaller repos</sub> | | | | |")
    return "\n".join(lines)


def update_readme(h: dict) -> None:
    readme = REPO / "README.md"
    text = readme.read_text()
    block = (
        "<!-- STATS:START -->\n"
        "<picture>\n"
        '  <source media="(prefers-color-scheme: dark)" srcset="stats/card-dark.svg">\n'
        '  <img alt="Weekly downloads of my packages and repositories" src="stats/card-light.svg" width="100%">\n'
        "</picture>\n\n"
        f"{render_table(h)}\n\n"
        "<sub>Updated daily by a GitHub Action. GitHub counts are unique cloners per day "
        "(GitHub keeps traffic for 14 days; history is stored in <code>stats/history.json</code>).</sub>\n"
        "<!-- STATS:END -->"
    )
    if "<!-- STATS:START -->" in text:
        text = re.sub(r"<!-- STATS:START -->.*?<!-- STATS:END -->", lambda _: block, text, flags=re.S)
    else:
        text = text.rstrip() + "\n\n### 📈 Downloads\n\n" + block + "\n"
    readme.write_text(text)


def main() -> None:
    h = json.loads(HISTORY.read_text()) if HISTORY.exists() else {}
    for k in ("npm", "pypi", "github", "snapshots"):
        h.setdefault(k, {})
    if "--render-only" not in sys.argv:
        collect(h)
    HISTORY.write_text(json.dumps(h, indent=1, sort_keys=True) + "\n")
    for theme in THEMES:
        (ROOT / f"card-{theme}.svg").write_text(render(h, theme))
    update_readme(h)
    print("ok")


if __name__ == "__main__":
    main()

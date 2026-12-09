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

def daily_total(h: dict) -> dict[str, int]:
    """All downloads per day: npm + PyPI + every GitHub clone (raw count)."""
    out: dict[str, int] = {}
    for reg in ("npm", "pypi"):
        for days in h[reg].values():
            for d, v in days.items():
                out[d] = out.get(d, 0) + v
    for repo in h["github"].values():
        for d, x in repo.get("clones", {}).items():
            out[d] = out.get(d, 0) + x["count"]
    return out


WINDOW = 14  # days shown on the card


def cumulative(h: dict) -> list[tuple[dt.date, int]]:
    """Running total over the last WINDOW finished days, starting from zero."""
    days = daily_total(h)
    end = TODAY - dt.timedelta(days=1)
    d = end - dt.timedelta(days=WINDOW - 1)
    pts, run = [], 0
    while d <= end:
        run += days.get(str(d), 0)
        pts.append((d, run))
        d += dt.timedelta(days=1)
    return pts


# ---------- render ----------

THEMES = {
    "light": {"bg": "#ffffff", "border": "#d0d7de", "text": "#1f2328", "muted": "#656d76",
              "grid": "#d8dee4", "line": "#1a7f37", "fill": "#2da44e"},
    "dark": {"bg": "#0d1117", "border": "#30363d", "text": "#e6edf3", "muted": "#8d96a0",
             "grid": "#21262d", "line": "#3fb950", "fill": "#2ea043"},
}


def fmt(n: int) -> str:
    return f"{n:,}"


def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render(h: dict, theme: str) -> str:
    c = THEMES[theme]
    pts = cumulative(h)
    total = pts[-1][1] if pts else 0

    W, H = 840, 300
    left, right, top, bottom = 28, W - 28, 120, 262
    o = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" '
         f'font-family="-apple-system,BlinkMacSystemFont,&quot;Segoe UI&quot;,&quot;Noto Sans&quot;,Helvetica,Arial,sans-serif">',
         '<defs><linearGradient id="g" x1="0" y1="0" x2="0" y2="1">'
         f'<stop offset="0" stop-color="{c["fill"]}" stop-opacity="0.3"/>'
         f'<stop offset="1" stop-color="{c["fill"]}" stop-opacity="0"/></linearGradient></defs>',
         f'<rect x="0.5" y="0.5" width="{W-1}" height="{H-1}" rx="6" fill="{c["bg"]}" stroke="{c["border"]}"/>',
         # Download icon: tray with an arrow, drawn as vectors so it looks the same everywhere.
         # GitHub Octicon "download-24".
         f'<g transform="translate({left - 2},28) scale(1.7)" fill="{c["line"]}">'
         '<path d="M4.97 11.03a.75.75 0 1 1 1.06-1.06L11 14.94V2.75a.75.75 0 0 1 1.5 0v12.19l4.97-4.97a.75.75 0 1 1 '
         '1.06 1.06l-6.25 6.25a.75.75 0 0 1-1.06 0l-6.25-6.25Zm-.22 9.47a.75.75 0 0 0 0 1.5h14.5a.75.75 0 0 0 0-1.5H4.75Z"/></g>',
         f'<text x="{left + 54}" y="66" font-size="42" font-weight="600" fill="{c["text"]}">{fmt(total)}</text>',
         f'<text x="{left}" y="96" font-size="15" fill="{c["muted"]}">downloads of my open-source tools '
         f'in the last {WINDOW} days</text>']

    if len(pts) >= 2:
        n, vmax = len(pts) - 1, max(total, 1)
        xy = [(left + (right - left) * i / n, bottom - (bottom - top) * v / vmax)
              for i, (_, v) in enumerate(pts)]
        line = " ".join(f"{x:.1f},{y:.1f}" for x, y in xy)
        o.append(f'<line x1="{left}" y1="{bottom}" x2="{right}" y2="{bottom}" stroke="{c["grid"]}" stroke-dasharray="3 3"/>')
        o.append(f'<polygon points="{left},{bottom} {line} {right},{bottom}" fill="url(#g)"/>')
        o.append(f'<polyline points="{line}" fill="none" stroke="{c["line"]}" stroke-width="2.5" '
                 'stroke-linejoin="round" stroke-linecap="round"/>')
        x, y = xy[-1]
        o.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4.5" fill="{c["line"]}" stroke="{c["bg"]}" stroke-width="2"/>')
        # Date labels: every 3rd day, ending on the last one.
        for i, (d, _) in enumerate(pts):
            if (n - i) % 3 == 0 or i == n:
                px = left + (right - left) * i / n
                anchor = "end" if i == n else "start" if i == 0 else "middle"
                o.append(f'<text x="{px:.1f}" y="{bottom + 20}" font-size="12" text-anchor="{anchor}" '
                         f'fill="{c["muted"]}">{d:%b} {d.day}</text>')
    o.append("</svg>")
    return "\n".join(o)


def update_readme(h: dict) -> None:
    RUN = os.environ.get("GITHUB_RUN_NUMBER", "local")
    readme = REPO / "README.md"
    text = readme.read_text()
    block = (
        "<!-- STATS:START -->\n"
        "<picture>\n"
        f'  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/{CONFIG['user']}/{CONFIG['user']}/main/stats/card-dark.svg?v={TODAY}-{RUN}">\n'
        f'  <img alt="Downloads of my open-source tools in the last 14 days" src="https://raw.githubusercontent.com/{CONFIG['user']}/{CONFIG['user']}/main/stats/card-light.svg?v={TODAY}-{RUN}" width="100%">\n'
        "</picture>\n"
        "<!-- STATS:END -->"
    )
    if "<!-- STATS:START -->" in text:
        text = re.sub(r"<!-- STATS:START -->.*?<!-- STATS:END -->", lambda _: block, text, flags=re.S)
    else:
        text = text.rstrip() + "\n\n" + block + "\n"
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

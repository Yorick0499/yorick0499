#!/usr/bin/env python3
"""Update Retro-CRT GitHub telemetry SVG and recent activity logs in README.md.

Uses only the Python 3 standard library (zero pip dependencies).
Deterministic output: avoids wall-clock timestamps inside generated files so
scheduled CI workflows commit only when real GitHub metrics or events change.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

API_BASE = "https://api.github.com"
GRAPHQL_URL = "https://api.github.com/graphql"
LOG_START = "<!-- LOG:START -->"
LOG_END = "<!-- LOG:END -->"
DEFAULT_USERNAME = "Yorick0499"
USER_AGENT = "yorick0499-profile-telemetry/1.0"

LANG_PALETTE = [
    "#00FF41",  # Primary Phosphor Green
    "#3FB950",  # Matrix Green
    "#58A6FF",  # Telemetry Cyan
    "#FFB000",  # Amber Accent
    "#008F11",  # Deep Matrix Green
]


class RateLimitError(RuntimeError):
    """Raised when GitHub API rate limiting prevents data retrieval."""


def _headers(token: str | None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def api_get(path: str, token: str | None, timeout: int = 15) -> Any:
    url = path if path.startswith("http") else f"{API_BASE}{path}"
    req = urllib.request.Request(url, headers=_headers(token), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        remaining = exc.headers.get("X-RateLimit-Remaining", "")
        if exc.code in (403, 429) and (remaining == "0" or exc.code == 429):
            raise RateLimitError(
                f"GitHub API rate limit reached on {path} (HTTP {exc.code})."
            ) from exc
        raise RuntimeError(f"GitHub API HTTP {exc.code} on {path}: {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error contacting GitHub API ({path}): {exc.reason}") from exc


def fetch_graphql_contributions(username: str, token: str | None) -> dict[str, int] | None:
    """Fetch 1-year commit & contribution totals via GraphQL when a token is available."""
    if not token:
        return None
    query = """
    query($login: String!) {
      user(login: $login) {
        contributionsCollection {
          totalCommitContributions
          contributionCalendar {
            totalContributions
          }
        }
      }
    }
    """
    payload = json.dumps({"query": query, "variables": {"login": username}}).encode("utf-8")
    headers = _headers(token)
    headers["Content-Type"] = "application/json"
    req = urllib.request.Request(GRAPHQL_URL, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        user = (body.get("data") or {}).get("user")
        if not user:
            return None
        cc = user.get("contributionsCollection") or {}
        cal = cc.get("contributionCalendar") or {}
        return {
            "commits_1y": int(cc.get("totalCommitContributions", 0)),
            "contributions_1y": int(cal.get("totalContributions", 0)),
        }
    except Exception as exc:  # GraphQL is optional; fall back gracefully
        print(f"[warn] GraphQL contribution lookup unavailable: {exc}", file=sys.stderr)
        return None


def format_bytes(size: int) -> str:
    if size >= 1_048_576:
        return f"{size / 1_048_576:.2f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} B"


def short_text(text: str, max_len: int = 52) -> str:
    clean = " ".join(text.split())
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…"


def parse_iso(ts: str | None) -> datetime:
    if not ts:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def format_event_line(event: dict[str, Any]) -> str:
    created = parse_iso(event.get("created_at")).strftime("%Y-%m-%d %H:%M")
    etype = event.get("type", "Event")
    repo_full = (event.get("repo") or {}).get("name", "unknown")
    repo = repo_full.split("/", 1)[-1]
    payload = event.get("payload") or {}

    if etype == "PushEvent":
        ref = str(payload.get("ref") or "").replace("refs/heads/", "") or "main"
        commits = payload.get("commits") or []
        head = str(payload.get("head") or "")[:7]
        if commits:
            first_msg = short_text(str(commits[0].get("message", "")).splitlines()[0], 42)
            detail = f"{len(commits)} commit(s) to {ref} ({first_msg})"
        elif head:
            detail = f"pushed to {ref} @ {head}"
        else:
            detail = f"pushed to {ref}"
        tag = "PUSH"
    elif etype == "PullRequestEvent":
        action = str(payload.get("action") or "updated")
        pr = payload.get("pull_request") or {}
        number = payload.get("number") or pr.get("number")
        title = pr.get("title")
        head_ref = (pr.get("head") or {}).get("ref")
        ref_info = short_text(str(title), 38) if title else short_text(str(head_ref or ""), 38)
        num_str = f"#{number}" if number else "PR"
        detail = f"{action} {num_str}" + (f" ({ref_info})" if ref_info else "")
        tag = "PR  "
    elif etype == "CreateEvent":
        ref_type = str(payload.get("ref_type") or "ref")
        ref = str(payload.get("ref") or "")
        detail = f"created {ref_type}" + (f" '{short_text(ref, 34)}'" if ref else "")
        tag = "NEW "
    elif etype == "DeleteEvent":
        ref_type = str(payload.get("ref_type") or "ref")
        ref = str(payload.get("ref") or "")
        detail = f"deleted {ref_type}" + (f" '{short_text(ref, 34)}'" if ref else "")
        tag = "DEL "
    elif etype == "IssuesEvent":
        action = str(payload.get("action") or "updated")
        issue = payload.get("issue") or {}
        num = issue.get("number")
        title = short_text(str(issue.get("title") or ""), 36)
        detail = f"{action} #{num}" + (f" ({title})" if title else "")
        tag = "ISS "
    elif etype == "IssueCommentEvent":
        issue = payload.get("issue") or {}
        num = issue.get("number")
        detail = f"commented on #{num}" if num else "posted comment"
        tag = "CMT "
    elif etype == "ReleaseEvent":
        action = str(payload.get("action") or "published")
        rel = payload.get("release") or {}
        tag_name = rel.get("tag_name") or rel.get("name") or "release"
        detail = f"{action} {tag_name}"
        tag = "REL "
    elif etype == "WatchEvent":
        detail = "starred repository"
        tag = "STAR"
    elif etype == "ForkEvent":
        detail = "forked repository"
        tag = "FORK"
    else:
        detail = etype.replace("Event", "").lower()
        tag = "EVNT"

    return f"[{created}] {tag} -> {repo} :: {detail}"


def gather_telemetry(username: str, token: str | None) -> dict[str, Any]:
    user = api_get(f"/users/{username}", token)
    repos = api_get(f"/users/{username}/repos?per_page=100&type=owner&sort=pushed", token)
    events = api_get(f"/users/{username}/events/public?per_page=30", token)
    gql = fetch_graphql_contributions(username, token)

    owned_repos = [r for r in repos if not r.get("fork")]
    total_stars = sum(int(r.get("stargazers_count", 0)) for r in owned_repos)
    total_forks = sum(int(r.get("forks_count", 0)) for r in owned_repos)

    lang_bytes: dict[str, int] = {}
    for repo in owned_repos:
        name = repo.get("name")
        if not name:
            continue
        try:
            langs = api_get(f"/repos/{username}/{name}/languages", token)
            if isinstance(langs, dict):
                for lang, count in langs.items():
                    lang_bytes[lang] = lang_bytes.get(lang, 0) + int(count)
        except RateLimitError:
            raise
        except RuntimeError as exc:
            print(f"[warn] Skipping languages for {name}: {exc}", file=sys.stderr)

    total_bytes = sum(lang_bytes.values()) or 1
    sorted_langs = sorted(lang_bytes.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    top_languages = [
        {
            "name": lang,
            "bytes": b,
            "pct": (b / total_bytes) * 100.0,
            "size": format_bytes(b),
        }
        for lang, b in sorted_langs
    ]

    latest_repo = max(
        owned_repos,
        key=lambda r: parse_iso(r.get("pushed_at")),
        default=None,
    )
    latest_repo_name = latest_repo["name"] if latest_repo else "n/a"
    latest_push_dt = parse_iso(latest_repo.get("pushed_at")) if latest_repo else None
    latest_push_str = latest_push_dt.strftime("%Y-%m-%d") if latest_push_dt else "n/a"

    sorted_events = sorted(
        events if isinstance(events, list) else [],
        key=lambda e: parse_iso(e.get("created_at")),
        reverse=True,
    )
    recent_logs = [format_event_line(ev) for ev in sorted_events[:5]]
    latest_event_str = (
        parse_iso(sorted_events[0].get("created_at")).strftime("%Y-%m-%d %H:%M UTC")
        if sorted_events
        else (latest_push_dt.strftime("%Y-%m-%d %H:%M UTC") if latest_push_dt else "n/a")
    )

    created_year = parse_iso(user.get("created_at")).year

    return {
        "username": user.get("login", username),
        "public_repos": int(user.get("public_repos", len(owned_repos))),
        "followers": int(user.get("followers", 0)),
        "stars": total_stars,
        "forks": total_forks,
        "created_year": created_year,
        "commits_1y": gql["commits_1y"] if gql else None,
        "contributions_1y": gql["contributions_1y"] if gql else None,
        "recent_event_count": len(sorted_events),
        "top_languages": top_languages,
        "latest_repo": latest_repo_name,
        "latest_push": latest_push_str,
        "latest_activity": latest_event_str,
        "recent_logs": recent_logs,
    }


def render_telemetry_svg(data: dict[str, Any]) -> str:
    esc = html.escape

    kpi3_label = "COMMITS (1Y)" if data["commits_1y"] is not None else "PUBLIC EVENTS"
    kpi3_val = (
        f"{data['commits_1y']:,}"
        if data["commits_1y"] is not None
        else f"{data['recent_event_count']}"
    )
    kpi4_label = "CONTRIBS (1Y)" if data["contributions_1y"] is not None else "FOLLOWERS"
    kpi4_val = (
        f"{data['contributions_1y']:,}"
        if data["contributions_1y"] is not None
        else f"{data['followers']}"
    )

    kpis = [
        ("PUBLIC REPOS", str(data["public_repos"]), "#00FF41", "OWNED REPOS"),
        ("STARS / FORKS", f"{data['stars']} / {data['forks']}", "#FFB000", "COMMUNITY"),
        (kpi3_label, kpi3_val, "#00FF41", "CODE VELOCITY"),
        (kpi4_label, kpi4_val, "#58A6FF", "ANNUAL PULSE"),
    ]

    kpi_blocks: list[str] = []
    card_w = 198
    gap = 18
    start_x = 27
    for idx, (label, value, accent, sub) in enumerate(kpis):
        x = start_x + idx * (card_w + gap)
        kpi_blocks.append(
            f"""    <g transform="translate({x}, 54)">
      <rect x="0" y="0" width="{card_w}" height="74" rx="6" fill="#0B130E" stroke="#1B3B2B" stroke-width="1"/>
      <line x1="0" y1="0" x2="36" y2="0" stroke="{accent}" stroke-width="2"/>
      <text x="14" y="21" class="mono" font-size="10" font-weight="700" fill="#8B949E" letter-spacing="0.8">{esc(label)}</text>
      <text x="14" y="50" class="mono" font-size="24" font-weight="700" fill="{accent}">{esc(value)}</text>
      <text x="{card_w - 12}" y="64" text-anchor="end" class="mono" font-size="9.5" fill="#3FB950" opacity="0.75">{esc(sub)}</text>
    </g>"""
        )

    lang_rows: list[str] = []
    bar_max_w = 276
    top_langs = data["top_languages"]
    for idx, lang in enumerate(top_langs):
        y = 192 + idx * 26
        color = LANG_PALETTE[idx % len(LANG_PALETTE)]
        pct = lang["pct"]
        # Guarantee a tiny visible phosphor pip for small non-zero languages
        fill_w = max(4.0, (pct / 100.0) * bar_max_w)
        lang_name = esc(short_text(lang["name"], 12))
        pct_str = f"{pct:.1f}%"
        size_str = esc(lang["size"])
        lang_rows.append(
            f"""    <g class="mono">
      <text x="42" y="{y}" font-size="11.5" font-weight="600" fill="#D1FFE0">{lang_name}</text>
      <rect x="148" y="{y - 10}" width="{bar_max_w}" height="11" rx="2" fill="#0C1710" stroke="#1B3B2B" stroke-width="1"/>
      <rect x="149" y="{y - 9}" width="{fill_w:.1f}" height="9" rx="1.5" fill="{color}" class="bar-grow"/>
      <text x="480" y="{y}" text-anchor="end" font-size="11" font-weight="700" fill="{color}">{pct_str}</text>
      <text x="548" y="{y}" text-anchor="end" font-size="10.5" fill="#8B949E">{size_str}</text>
    </g>"""
        )

    if not lang_rows:
        lang_rows.append(
            '    <text x="42" y="196" class="mono" font-size="11.5" fill="#8B949E">No language telemetry available.</text>'
        )

    primary_lang = esc(top_langs[0]["name"]) if top_langs else "Python"
    latest_repo = esc(short_text(str(data["latest_repo"]), 19))
    latest_push = esc(str(data["latest_push"]))
    latest_activity = esc(str(data["latest_activity"]))
    created_year = esc(str(data["created_year"]))
    followers = esc(str(data["followers"]))

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="900" height="332" viewBox="0 0 900 332" role="img" aria-label="Yorick0499 Live GitHub Telemetry">
  <title>yorick@matrix:~$ htop --github-telemetry</title>
  <defs>
    <radialGradient id="telBg" cx="50%" cy="40%" r="72%">
      <stop offset="0%" stop-color="#0D1912"/>
      <stop offset="100%" stop-color="#080C0A"/>
    </radialGradient>
    <pattern id="telScan" width="4" height="4" patternUnits="userSpaceOnUse">
      <rect width="4" height="1" y="0" fill="#00FF41" fill-opacity="0.025"/>
      <rect width="4" height="1" y="2" fill="#000000" fill-opacity="0.22"/>
    </pattern>
    <clipPath id="telClip">
      <rect x="1" y="1" width="898" height="330" rx="10" ry="10"/>
    </clipPath>
  </defs>

  <style><![CDATA[
    .mono {{
      font-family: 'JetBrains Mono', 'Fira Code', 'Cascadia Code', ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }}
    .led-live {{
      animation: pulseLed 2.2s ease-in-out infinite;
    }}
    @keyframes pulseLed {{
      0%, 100% {{ opacity: 1; }}
      50%      {{ opacity: 0.3; }}
    }}
    .bar-grow {{
      transform-box: fill-box;
      transform-origin: left center;
      animation: growBar 0.9s ease-out both;
    }}
    @keyframes growBar {{
      from {{ transform: scaleX(0.05); opacity: 0.5; }}
      to   {{ transform: scaleX(1); opacity: 1; }}
    }}
    @media (prefers-reduced-motion: reduce) {{
      .led-live, .bar-grow {{ animation: none; }}
    }}
  ]]></style>

  <g clip-path="url(#telClip)">
    <rect x="0" y="0" width="900" height="332" fill="#0D1117"/>
    <rect x="0" y="34" width="900" height="298" fill="url(#telBg)"/>

    <!-- Window Bar -->
    <rect x="0" y="0" width="900" height="34" fill="#0B120E"/>
    <line x1="0" y1="34" x2="900" y2="34" stroke="#1B3B2B" stroke-width="1"/>
    <circle cx="22" cy="17" r="4.5" fill="none" stroke="#3FB950" stroke-width="1.2" opacity="0.65"/>
    <circle cx="38" cy="17" r="4.5" fill="none" stroke="#FFB000" stroke-width="1.2" opacity="0.65"/>
    <circle cx="54" cy="17" r="4.5" fill="#00FF41" opacity="0.85"/>
    <text x="76" y="21" class="mono" font-size="11.5" fill="#8B949E">
      <tspan fill="#00FF41">yorick@matrix</tspan>:<tspan fill="#58A6FF">~</tspan>$ <tspan fill="#D1FFE0">telemetry --source=github-api</tspan>
    </text>
    <circle cx="778" cy="17" r="3.5" fill="#00FF41" class="led-live"/>
    <text x="788" y="21" class="mono" font-size="10.5" fill="#3FB950">AUTO-SYNC</text>

    <!-- Top KPI Readouts -->
{chr(10).join(kpi_blocks)}

    <!-- Bottom Left: Language Distribution Gauges -->
    <rect x="27" y="146" width="538" height="166" rx="6" fill="#0A110D" stroke="#1B3B2B" stroke-width="1"/>
    <text x="42" y="164" class="mono" font-size="10.5" font-weight="700" fill="#3FB950" letter-spacing="0.8">LANGUAGE TELEMETRY // OWNED REPOS</text>
    <line x1="42" y1="170" x2="550" y2="170" stroke="#1B3B2B" stroke-width="1"/>
{chr(10).join(lang_rows)}

    <!-- Bottom Right: Node Diagnostics -->
    <rect x="583" y="146" width="290" height="166" rx="6" fill="#0A110D" stroke="#1B3B2B" stroke-width="1"/>
    <text x="598" y="164" class="mono" font-size="10.5" font-weight="700" fill="#3FB950" letter-spacing="0.8">NODE DIAGNOSTICS</text>
    <line x1="598" y1="170" x2="858" y2="170" stroke="#1B3B2B" stroke-width="1"/>
    <g class="mono" font-size="11">
      <text x="598" y="192" fill="#8B949E">PRIMARY</text>
      <text x="858" y="192" text-anchor="end" fill="#00FF41" font-weight="700">{primary_lang}</text>

      <text x="598" y="216" fill="#8B949E">ACTIVE REPO</text>
      <text x="858" y="216" text-anchor="end" fill="#D1FFE0">{latest_repo}</text>

      <text x="598" y="240" fill="#8B949E">LAST PUSH</text>
      <text x="858" y="240" text-anchor="end" fill="#FFB000">{latest_push}</text>

      <text x="598" y="264" fill="#8B949E">FOLLOWERS</text>
      <text x="858" y="264" text-anchor="end" fill="#58A6FF">{followers}</text>

      <text x="598" y="288" fill="#8B949E">UPTIME</text>
      <text x="858" y="288" text-anchor="end" fill="#3FB950">Since {created_year}</text>

      <line x1="598" y1="296" x2="858" y2="296" stroke="#1B3B2B" stroke-width="1"/>
      <text x="598" y="308" font-size="9.5" fill="#6E7681">LAST EVENT: {latest_activity}</text>
    </g>

    <!-- Scanline Overlay -->
    <rect x="0" y="34" width="900" height="298" fill="url(#telScan)"/>
  </g>

  <rect x="1" y="1" width="898" height="330" rx="10" ry="10" fill="none" stroke="#1B3B2B" stroke-width="1.5"/>
</svg>
"""
    # Strict XML validation before returning
    ET.fromstring(svg)
    return svg


def update_readme_logs(readme_text: str, log_lines: list[str]) -> str:
    if LOG_START not in readme_text or LOG_END not in readme_text:
        raise ValueError(f"Missing {LOG_START} / {LOG_END} markers in README.md")
    if not log_lines:
        return readme_text

    body = "\n".join(log_lines)
    replacement = f"{LOG_START}\n```log\n{body}\n```\n{LOG_END}"
    pattern = re.compile(
        re.escape(LOG_START) + r".*?" + re.escape(LOG_END),
        flags=re.DOTALL,
    )
    updated, count = pattern.subn(lambda _m: replacement, readme_text, count=1)
    if count != 1:
        raise ValueError("Failed to replace log block cleanly in README.md")
    return updated


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Regenerate assets/telemetry.svg and update README.md GitHub event logs."
    )
    parser.add_argument(
        "--username",
        default=os.environ.get("GITHUB_USERNAME", DEFAULT_USERNAME),
        help=f"GitHub username (default: {DEFAULT_USERNAME})",
    )
    parser.add_argument(
        "--readme",
        type=Path,
        default=Path("README.md"),
        help="Path to README.md (default: README.md)",
    )
    parser.add_argument(
        "--svg",
        type=Path,
        default=Path("assets/telemetry.svg"),
        help="Output path for telemetry SVG (default: assets/telemetry.svg)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch data, validate SVG & log diff, and print summary without writing files.",
    )
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")

    try:
        data = gather_telemetry(args.username, token)
    except RateLimitError as exc:
        print(f"[warn] {exc} Leaving existing files untouched.", file=sys.stderr)
        return 0
    except RuntimeError as exc:
        print(f"[error] {exc} Leaving existing files untouched.", file=sys.stderr)
        return 1

    svg_content = render_telemetry_svg(data)

    readme_updated: str | None = None
    if args.readme.exists():
        original_readme = args.readme.read_text(encoding="utf-8")
        if LOG_START in original_readme and LOG_END in original_readme:
            readme_updated = update_readme_logs(original_readme, data["recent_logs"])
        else:
            print(
                f"[warn] {LOG_START}/{LOG_END} markers not found in {args.readme}; skipping log update.",
                file=sys.stderr,
            )

    if args.dry_run:
        print(f"[dry-run] Telemetry collected for {data['username']}:")
        print(
            f"  repos={data['public_repos']} stars={data['stars']} forks={data['forks']} "
            f"commits_1y={data['commits_1y']} contribs_1y={data['contributions_1y']}"
        )
        print(
            "  top_languages="
            + ", ".join(f"{l['name']} ({l['pct']:.1f}%)" for l in data["top_languages"])
        )
        print(f"  svg_bytes={len(svg_content)} (XML valid)")
        print("  recent_logs:")
        for line in data["recent_logs"]:
            print(f"    {line}")
        return 0

    args.svg.parent.mkdir(parents=True, exist_ok=True)
    args.svg.write_text(svg_content, encoding="utf-8")
    print(f"[ok] Wrote {args.svg} ({len(svg_content)} bytes)")

    if readme_updated is not None:
        args.readme.write_text(readme_updated, encoding="utf-8")
        print(f"[ok] Updated {args.readme} with {len(data['recent_logs'])} log entries")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""
EV Game Line Daily Summary - Zero-credit Discord & GitHub Actions digest.

Reads ev_plays_log.csv and posts a prioritized summary of all qualifying plays
logged for a given Central Time date (default: today) to Discord, plus writes a
clean summary table to GitHub Actions Step Summary.

Uses ZERO Odds API credits (no ODDS_API_KEY required).
Manual workflow_dispatch only.
"""
import os
from datetime import datetime

import requests

from ev_common import (
    CT, american_to_decimal, american_to_prob, is_separator,
    now_ct, parse_odds, read_log,
)

DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
TARGET_DATE = os.environ.get("TARGET_DATE", "").strip()  # YYYY-MM-DD (CT); blank = today
PREGAME_ONLY = os.environ.get("PREGAME_ONLY", "0").strip().lower() in ("1", "true", "yes")
FLAT_STEPDOWN_AFTER = int(os.environ.get("FLAT_STEPDOWN_AFTER", "12"))

SPORT_LABELS = {
    "basketball_ncaab": "NCAAB",
    "icehockey_nhl": "NHL",
    "basketball_nba": "NBA",
    "americanfootball_nfl": "NFL",
    "americanfootball_ncaaf": "NCAAF",
}

MAX_EMBED_CHARS = 3800  # Safely below Discord's 4096-character embed description limit


def _float(val, default=None):
    try:
        s = str(val).replace("+", "").strip()
        return float(s) if s else default
    except (TypeError, ValueError):
        return default


def _parse_commence_ct(row):
    raw = (row.get("Commence CT") or "").strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=CT)
        except ValueError:
            continue
    return None


def _dec_to_american(dec):
    if dec >= 2.0:
        return f"+{round((dec - 1.0) * 100)}"
    return f"{round(-100.0 / (dec - 1.0))}"


def _format_play_name(row):
    market = (row.get("Market") or "").strip()
    player = (row.get("Player") or "").strip()
    side = (row.get("Side") or "").strip()
    line = (row.get("Line") or "").strip()
    if market == "Moneyline":
        return f"{player} ML"
    if market == "Spread":
        if line and not line.startswith(("+", "-")) and line != "---":
            line = f"+{line}"
        return f"{player} {line}"
    if market == "Total":
        return f"{side} {line}"
    return f"{player} {side} {line}".strip()


def _tier_key(row):
    """Priority tier: 0 = Soft Book, 1 = High-Edge/Consensus Novig, 2 = Standard Novig."""
    book = (row.get("Bookmaker") or "").strip().lower()
    if book != "novig":
        return 0
    edge = _float(row.get("Edge %"), 0.0)
    agree = (row.get("Agree") or "").strip().upper() == "Y"
    if edge >= 3.0 or agree:
        return 1
    return 2


def load_day_plays(rows, date_str, now_dt):
    """Filter log rows to non-excluded flat plays for date_str (CT)."""
    plays = []
    for r in rows:
        if is_separator(r):
            continue
        if (r.get("Flag") or "").strip().upper() == "EXCLUDE":
            continue
        day_ref = (r.get("Commence CT") or r.get("Timestamp") or "").strip()
        if not day_ref.startswith(date_str):
            continue
        stake = _float(r.get("Flat Bet"), 0.0)
        if not stake or stake <= 0:
            continue
        commence = _parse_commence_ct(r)
        result = (r.get("Result") or "PENDING").strip().upper()
        is_upcoming = (result == "PENDING") and (commence is None or commence > now_dt)
        plays.append({
            "row": r,
            "stake": stake,
            "odds": parse_odds(r["Odds"]),
            "edge": _float(r.get("Edge %"), 0.0),
            "w_edge": _float(r.get("Weighted Edge %"), None),
            "clv": _float(r.get("CLV %"), None),
            "commence": commence,
            "result": result,
            "is_upcoming": is_upcoming,
            "net_d": _float(r.get("Flat Net $"), None),
            "tier": _tier_key(r),
        })

    # Assign daily slot # in logged order (matching scanner step-down numbering)
    for idx, item in enumerate(plays, start=1):
        item["slot"] = idx
    return plays


def format_play_block(item):
    r = item["row"]
    edge = item["edge"]
    icon = "🔥" if edge >= 3.0 else ("💎" if edge >= 2.0 else "▫️")
    agree = "✅ " if (r.get("Agree") or "").strip().upper() == "Y" else ""
    imp_prob = american_to_prob(item["odds"]) * 100.0
    play_txt = _format_play_name(r)
    sport_lbl = SPORT_LABELS.get((r.get("Sport") or "").strip(), r.get("Sport") or "")
    tip_time = item["commence"].strftime("%I:%M %p").lstrip("0") + " CT" if item["commence"] else (r.get("Commence CT") or "")

    slot = item["slot"]
    step_tag = " step-down" if FLAT_STEPDOWN_AFTER > 0 and slot > FLAT_STEPDOWN_AFTER else ""
    stake_txt = f"**${item['stake']:g}** (#{slot}{step_tag})"

    # Status badge for started / settled plays
    if item["result"] == "WIN":
        net_str = f" (${item['net_d']:+.2f})" if item["net_d"] is not None else ""
        status_prefix = f"🟢 **WIN{net_str}** • "
    elif item["result"] == "LOSS":
        net_str = f" (${item['net_d']:+.2f})" if item["net_d"] is not None else ""
        status_prefix = f"🔴 **LOSS{net_str}** • "
    elif item["result"] == "PUSH":
        status_prefix = "⚪ **PUSH** • "
    elif not item["is_upcoming"]:
        status_prefix = "⏱️ **LIVE/STARTED** • "
    else:
        status_prefix = ""

    w_txt = (
        f"Weighted {item['w_edge']:+.2f}%"
        if item["w_edge"] is not None else "Weighted n/a"
    )
    clv_txt = (
        f" • Latest CLV {item['clv']:+.2f}%"
        if item["clv"] is not None and abs(item["clv"] - edge) >= 0.05 else ""
    )

    return (
        f"{status_prefix}{agree}{icon} **+{edge:.2f}%** | **{play_txt}** ({sport_lbl})\n"
        f"↳ **{r['Odds']} ({imp_prob:.1f}%)** @ {r['Bookmaker']} • {stake_txt} • *{r['Game']}* • {tip_time}\n"
        f"↳ Pinny +{edge:.2f}% • {w_txt}{clv_txt}"
    )


def build_header_summary(all_plays, shown_plays, date_str):
    total_n = len(all_plays)
    up_n = sum(1 for p in all_plays if p["is_upcoming"])
    started_n = total_n - up_n
    total_staked = sum(p["stake"] for p in all_plays)
    avg_edge = sum(p["edge"] for p in all_plays) / total_n
    avg_dec = sum(american_to_decimal(p["odds"]) for p in all_plays) / total_n
    avg_odds = _dec_to_american(avg_dec)

    # Stake breakdown (e.g., 12 × $35 + 5 × $20)
    stake_counts = {}
    for p in all_plays:
        stake_counts[p["stake"]] = stake_counts.get(p["stake"], 0) + 1
    stake_parts = [f"{cnt}×${amt:g}" for amt, cnt in sorted(stake_counts.items(), reverse=True)]
    stake_detail = " + ".join(stake_parts)

    # Sport & market counts
    sports = {}
    markets = {}
    books = {}
    for p in all_plays:
        sp = SPORT_LABELS.get(p["row"].get("Sport", ""), p["row"].get("Sport", ""))
        mk = p["row"].get("Market", "")
        bk = p["row"].get("Bookmaker", "")
        sports[sp] = sports.get(sp, 0) + 1
        markets[mk] = markets.get(mk, 0) + 1
        books[bk] = books.get(bk, 0) + 1

    sport_str = " • ".join(f"{k}: {v}" for k, v in sorted(sports.items()))
    market_str = " • ".join(f"{k}: {v}" for k, v in sorted(markets.items()))
    book_str = " • ".join(f"{k}: {v}" for k, v in sorted(books.items(), key=lambda x: (-x[1], x[0])))

    lines = [
        f"**Total Logged ({date_str}):** {total_n} play{'s' if total_n != 1 else ''} "
        f"({up_n} pregame • {started_n} started/graded)",
        f"**Staked:** ${total_staked:,.0f} ({stake_detail}) • **Avg Edge:** +{avg_edge:.2f}% • **Avg Odds:** {avg_odds}",
        f"**Sports:** {sport_str} | **Markets:** {market_str}",
        f"**Books:** {book_str}",
    ]

    settled = [p for p in all_plays if p["result"] in ("WIN", "LOSS", "PUSH")]
    if settled:
        w = sum(1 for p in settled if p["result"] == "WIN")
        l = sum(1 for p in settled if p["result"] == "LOSS")
        net_d = sum(p["net_d"] for p in settled if p["net_d"] is not None)
        lines.append(f"**Graded So Far:** {w}–{l} • **${net_d:+.2f}** ({net_d / 35.0:+.2f}u @ $35u)")

    if PREGAME_ONLY and len(shown_plays) < total_n:
        lines.append(f"*Filter active: showing {len(shown_plays)} pregame play(s) only*")

    return "\n".join(lines)


def build_embeds(all_plays, date_str, run_label):
    shown = [p for p in all_plays if p["is_upcoming"]] if PREGAME_ONLY else list(all_plays)

    if not all_plays:
        return [{
            "title": f"📋 Daily Play Summary — {date_str}",
            "description": f"No qualifying plays logged for **{date_str}** yet.\n🪙 **Odds API:** 0 credits (log read only)",
            "color": 9807270,
            "footer": {"text": f"Generated {run_label} CT • 0 API credits"},
        }]

    header_block = build_header_summary(all_plays, shown, date_str)
    if not shown:
        return [{
            "title": f"📋 Daily Play Summary — {date_str} (0 Pregame Left)",
            "description": header_block + "\n\n*All logged games for today have already tipped off.*\n🪙 **Odds API:** 0 credits (log read only)",
            "color": 9807270,
            "footer": {"text": f"Generated {run_label} CT • 0 API credits"},
        }]

    # Group shown plays: Upcoming prioritized by tier -> edge desc; Started/Graded below
    upcoming = [p for p in shown if p["is_upcoming"]]
    started = [p for p in shown if not p["is_upcoming"]]

    sections = []
    tier_headers = {
        0: "🏦 **Priority 1 — Soft Books (0% Fee)**",
        1: "🔥 **Priority 2 — Novig High-Edge (3%+) / ✅ Consensus**",
        2: "💎 **Priority 3 — Novig Standard (2.0–2.99%, Maker)**",
    }
    for t in (0, 1, 2):
        group = sorted([p for p in upcoming if p["tier"] == t], key=lambda x: x["edge"], reverse=True)
        if group:
            sections.append((tier_headers[t], [format_play_block(p) for p in group]))

    if started:
        started_sorted = sorted(started, key=lambda x: x["slot"])
        sections.append(("⏱️ **Already Started / Graded**", [format_play_block(p) for p in started_sorted]))

    # Flatten blocks into Discord-safe chunks (< MAX_EMBED_CHARS each)
    chunks = []
    current_blocks = [header_block]
    current_len = len(header_block)

    for sec_title, blocks in sections:
        for i, blk in enumerate(blocks):
            piece = f"{sec_title}\n{blk}" if i == 0 else blk
            sep_len = 2 if current_blocks else 0
            if current_blocks and (current_len + sep_len + len(piece) > MAX_EMBED_CHARS):
                chunks.append("\n\n".join(current_blocks))
                # Repeat section title on new page if continuing mid-section
                cont_piece = f"{sec_title} *(cont.)*\n{blk}" if i > 0 else piece
                current_blocks = [cont_piece]
                current_len = len(cont_piece)
            else:
                current_blocks.append(piece)
                current_len += sep_len + len(piece)

    footer_note = "🪙 **Odds API:** 0 credits (read from ev_plays_log.csv)"
    if current_len + 2 + len(footer_note) > MAX_EMBED_CHARS:
        chunks.append("\n\n".join(current_blocks))
        chunks.append(footer_note)
    else:
        current_blocks.append(footer_note)
        chunks.append("\n\n".join(current_blocks))

    total_parts = len(chunks)
    embeds = []
    for idx, desc in enumerate(chunks, start=1):
        part = f" (Part {idx}/{total_parts})" if total_parts > 1 else ""
        embeds.append({
            "title": f"📋 Daily Play Summary — {date_str} ({len(shown)} Play{'s' if len(shown) != 1 else ''}){part}",
            "description": desc,
            "color": 3447003,
            "footer": {
                "text": f"Generated {run_label} CT • 0 API credits • $35 first {FLAT_STEPDOWN_AFTER} / $20 after"
            },
        })
    return embeds


def write_github_step_summary(all_plays, date_str):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    lines = [f"## 📋 Daily Play Summary — {date_str}", ""]
    if not all_plays:
        lines.append("No qualifying plays logged for this date yet.")
    else:
        shown = [p for p in all_plays if p["is_upcoming"]] if PREGAME_ONLY else list(all_plays)
        lines.append(build_header_summary(all_plays, shown, date_str).replace("\n", "  \n"))
        lines.append("")
        lines.append("| # | Tip (CT) | Sport | Play | Odds | Book | Stake | Edge | Weighted | Status |")
        lines.append("| :-: | :---: | :---: | :--- | :---: | :--- | :---: | :---: | :---: | :---: |")
        for p in sorted(shown, key=lambda x: (not x["is_upcoming"], x["tier"], -x["edge"])):
            r = p["row"]
            tip = p["commence"].strftime("%I:%M %p").lstrip("0") if p["commence"] else ""
            sp = SPORT_LABELS.get(r.get("Sport", ""), r.get("Sport", ""))
            imp = american_to_prob(p["odds"]) * 100.0
            w_str = f"{p['w_edge']:+.2f}%" if p["w_edge"] is not None else "n/a"
            status = p["result"] if p["result"] != "PENDING" else ("PREGAME" if p["is_upcoming"] else "LIVE")
            lines.append(
                f"| #{p['slot']} | {tip} | {sp} | {_format_play_name(r)} | "
                f"{r['Odds']} ({imp:.1f}%) | {r['Bookmaker']} | ${p['stake']:g} | "
                f"+{p['edge']:.2f}% | {w_str} | {status} |"
            )
    with open(summary_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def post_embed(embed):
    if not DISCORD_WEBHOOK_URL:
        return
    try:
        res = requests.post(DISCORD_WEBHOOK_URL, json={"embeds": [embed]}, timeout=10)
        if res.status_code >= 400:
            print(f"Discord returned {res.status_code}: {res.text[:200]}")
    except requests.RequestException as e:
        print(f"Error sending Discord summary: {e}")


def run_summary():
    now_dt = now_ct()
    date_str = TARGET_DATE or now_dt.strftime("%Y-%m-%d")
    run_label = now_dt.strftime("%Y-%m-%d %H:%M:%S")

    rows = read_log()
    all_plays = load_day_plays(rows, date_str, now_dt)
    embeds = build_embeds(all_plays, date_str, run_label)

    for emb in embeds:
        print(f"\n=== {emb['title']} ===")
        print(emb["description"])
        post_embed(emb)

    write_github_step_summary(all_plays, date_str)
    print(f"\nDone. Posted {len(embeds)} embed(s) for {date_str} ({len(all_plays)} total logged plays). 0 API credits used.")


if __name__ == "__main__":
    run_summary()

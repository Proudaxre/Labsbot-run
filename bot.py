"""FyndBot v2: bevakar Vinted Sverige och skickar fynd till rätt Discord-kanal.

Märken, sökningar, maxpriser och kanaler står i brands.json.
Körs en gång per GitHub Actions-körning och avslutar sedan.
"""
import asyncio
import json
from collections import Counter
import os
import re
import time
from pathlib import Path
from urllib.parse import urljoin

import aiohttp
import discord
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
SERVER_ID = int(os.getenv("SERVER_ID") or "0")

MAPP = Path(__file__).parent
SEEN_FILE = MAPP / "seen_items.json"
STATE_FILE = MAPP / "state.json"
BRANDS = json.loads((MAPP / "brands.json").read_text(encoding="utf-8"))["brands"]

REQUEST_TIMEOUT_SECONDS = 20
PAUSE_BETWEEN_QUERIES = 1.5   # sekunder mellan sökningar, för att inte belasta Vinted
PAUSE_BETWEEN_POSTS = 0.7
MAX_POSTS_PER_RUN = 40        # resten tas nästa körning
MAX_SEEN = 20000              # behåll de senaste annons-ID:na
STATUS_COOLDOWN_SECONDS = 3 * 3600
STATUS_CHANNELS = ("status", "staff-chatt")  # första som finns används
MEN_CATALOG_ID = "5"          # Vinted: Herr

# ---------------------------------------------------------------- minne

def load_seen() -> set[str]:
    if not SEEN_FILE.exists():
        return set()
    try:
        data = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        return {str(v) for v in data} if isinstance(data, list) else set()
    except (OSError, json.JSONDecodeError):
        print("[FyndBot] Kunde inte läsa seen_items.json. Ingen automatisk nollställning.")
        raise


def save_seen(seen: set[str]) -> None:
    ordered = sorted(seen, key=lambda v: int(v) if v.isdigit() else 0)[-MAX_SEEN:]
    tmp = SEEN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(ordered, ensure_ascii=False), encoding="utf-8")
    tmp.replace(SEEN_FILE)


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        print("[FyndBot] Kunde inte läsa state.json. Ingen automatisk nollställning.")
        raise


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE_FILE)

# ---------------------------------------------------------------- text

def norm(text: str | None) -> str:
    t = re.sub(r"[^a-z0-9åäöéèëü]+", " ", (text or "").casefold())
    return " ".join(t.split())


def has(text_norm: str, phrase_norm: str) -> bool:
    return f" {phrase_norm} " in f" {text_norm} "


def _contains_any(text_norm: str, exact: list[str], sub: list[str]) -> bool:
    return any(has(text_norm, norm(w)) for w in exact) or any(s in text_norm for s in sub)


# (typ, exakta ord, delsträngar) i prioritetsordning
TYPE_RULES = [
    ("skor", ["skor", "sko", "shoes", "shoe", "boots", "boot", "trainers", "kängor", "känga", "loafers", "stövlar"],
     ["sneaker", "loafer"]),
    ("jacka", ["coat", "parka", "puffer", "bomber", "blazer", "kavaj", "trench"],
     ["jacka", "jackor", "jacket", "windbreaker", "overcoat"]),
    ("väst", ["väst", "vest", "gilet", "waistcoat"], []),
    ("tshirt", ["t shirt", "t shirts", "tshirt", "tee", "tees", "linne", "singlet"], ["tshirt"]),
    ("polo", ["polo", "piké", "pique", "polo shirt"], []),
    ("skjorta", ["skjorta", "skjortor", "shirt", "shirts", "overshirt"], ["skjorta"]),
    ("tröja", ["hoodie", "hoodies", "hooded", "sweatshirt", "sweatshirts", "sweater", "sweaters", "tröja", "tröjor",
               "troja", "stickad", "stickat", "cardigan", "kofta", "fleece", "pullover", "jumper", "crewneck",
               "half zip", "halfzip", "quarter zip", "1 4 zip", "knit", "knitwear", "huvtröja", "huvtroja", "genser"],
     ["tröja", "hoodie", "sweatshirt"]),
    ("jeans", ["jeans", "jean", "denim", "denimbyxa", "denimbyxor"], ["jeans"]),
    ("byxor", ["byxor", "byxa", "chinos", "chino", "shorts", "trousers", "pants", "joggers", "mjukisbyxor",
               "kostymbyxor", "cargo"], []),
]


def detect_type(text_norm: str) -> str | None:
    for typ, exact, sub in TYPE_RULES:
        if _contains_any(text_norm, exact, sub):
            return typ
    return None


def strip_brand(text_norm: str, aliases: list[str]) -> str:
    # Alias som innehåller "jeans" (t.ex. "Nudie Jeans") strippas inte, annars försvinner plaggtypen.
    usable = [a for a in aliases if "jeans" not in a]
    for alias in sorted((norm(a) for a in usable), key=len, reverse=True):
        text_norm = re.sub(rf"(?<!\S){re.escape(alias)}(?!\S)", " ", text_norm)
    return " ".join(text_norm.split())


HARD_BLOCK = {"replica", "replicas", "fake", "kopia", "aaa", "sökes", "köpes", "iso", "wtb"}
DAMAGE = {"trasig", "trasigt", "trasiga", "defekt", "defekta", "skadad", "skadade", "skada", "fläck", "fläckar",
          "fläckig", "fläckiga", "hål", "hole", "holes", "stain", "stains", "stained", "sliten", "slitna",
          "missfärgad", "reva", "sprucken", "rispad"}
NEGATIONS = {"utan", "inga", "ingen", "inget", "no", "without", "ej", "inte"}


def ar_skrap(text: str) -> bool:
    tokens = norm(text).split()
    if has(" ".join(tokens), "1 1"):
        return True
    for i, tok in enumerate(tokens):
        if tok in HARD_BLOCK:
            return True
        if tok in DAMAGE and (i == 0 or tokens[i - 1] not in NEGATIONS):
            return True
    return False

# ---------------------------------------------------------------- skick & storlek

def analysera_skick(text: str) -> tuple[float, str] | None:
    t = text.casefold()
    if any(k in t for k in ["ny med prislapp", "med prislapp", "med lapp", "nwt", "new with tags"]):
        return 5.0, "Ny med prislapp"
    if any(k in t for k in ["ny utan prislapp", "utan prislapp", "utan lapp", "nwot", "new without tags"]):
        return 4.5, "Ny utan prislapp"
    if any(k in t for k in ["mycket bra", "very good"]):
        return 4.0, "Mycket bra skick"
    return None  # bra, godkänt, okänt eller saknat skick skickas inte


LETTER_SIZE = re.compile(
    r"(?<![A-Z0-9])(XXXS|3XS|XXS|2XS|XS|S|M|L|XL|XXL|2XL|XXXL|3XL|4XL)(?![A-Z0-9])")


def check_size(details: str, typ: str) -> tuple[bool, str]:
    """Returnerar (godkänd, storlekstext). Jeans W28-W34, kläder S-L, skor 40-47."""
    up = (details or "").upper()
    if typ in ("jeans", "byxor"):
        m = re.search(r"(?<![A-Z0-9])W\s?(\d{2})(?!\d)", up)
        if m:
            w = int(m.group(1))
            return 28 <= w <= 34, f"W{w}"
        m = re.search(r"(?<![A-Z0-9])(2[89]|3[0-4])(?!\d)", up)
        if m:
            return True, f"W{m.group(1)}"
        if typ == "byxor":
            m = LETTER_SIZE.search(up)
            if m:
                return m.group(1) in {"S", "M", "L"}, m.group(1)
        return False, "Ej angiven"
    if typ == "skor":
        m = re.search(r"(?<![A-Z0-9])(\d{2})(?:[.,]5|\s?[12]/3)?(?!\d)", up)
        if m:
            n = int(m.group(1))
            return 40 <= n <= 47, f"EU {n}"
        return False, "Ej angiven"
    m = LETTER_SIZE.search(up)
    if m:
        return m.group(1) in {"S", "M", "L"}, m.group(1)
    m = re.search(r"(?<!\d)(\d{2})(?!\d)", up)
    if m and m.group(1) in {"46", "48", "50"}:  # herr EU: 46=S, 48=M, 50=L
        return True, {"46": "S", "48": "M", "50": "L"}[m.group(1)] + f" ({m.group(1)})"
    return False, "Ej angiven"

# ---------------------------------------------------------------- filter

def _reject(reason: str) -> tuple[bool, str, dict]:
    return False, reason, {}


def evaluate(brand_key: str, item: dict) -> tuple[bool, str, dict]:
    """Returnerar (godkänd, orsak, info). info har kanal, typ, storlek, poäng och skick."""
    cfg = BRANDS[brand_key]
    title = item.get("title", "") or ""
    details = item.get("details", "") or ""
    alt = item.get("image_alt", "") or ""
    url = item.get("url") or ""
    slug = url.rsplit("/", 1)[-1].split("?", 1)[0].replace("-", " ")
    price = int(item.get("pris") or 0)

    brand_text = norm(f"{title} {slug}")
    if not any(has(brand_text, norm(a)) for a in cfg["aliases"]):
        return _reject("varumärket kunde inte verifieras i annonsen")
    if not url or not item.get("photo_url"):
        return _reject("saknar länk eller bild")
    if price <= 10:
        return _reject("pris saknas eller är misstänkt lågt")

    combined = f"{title} {details} {alt} {slug}"
    if ar_skrap(combined):
        return _reject("blockerat ord / skaderisk")

    typ = (detect_type(strip_brand(norm(title), cfg["aliases"]))
           or detect_type(strip_brand(norm(f"{slug} {alt}"), cfg["aliases"])))
    if typ is None:
        return _reject("plaggtyp kunde inte avgöras")
    rule = next((c for c in cfg["kanaler"] if typ in c["typer"]), None)
    if rule is None:
        return _reject(f"plagg ({typ}) inte aktuellt för {cfg['namn']}")
    if rule.get("strikt"):
        if price >= rule["max"]:
            return _reject(f"priset måste vara under {rule['max']} kr")
    elif price > rule["max"]:
        return _reject(f"över maxpris {rule['max']} kr")

    size_ok, size_text = check_size(details, typ)
    if not size_ok:
        return _reject(f"storlek utanför gränsen eller saknas ({size_text})")

    condition = analysera_skick(combined)
    if condition is None:
        return _reject("skick är bra eller okänt, filtreras bort")
    score, label = condition
    return True, "godkänd", {"kanal": rule["namn"], "typ": typ, "storlek": size_text,
                             "poang": score, "skick": label}

# ---------------------------------------------------------------- Vinted

def _price_to_int(price_text: str | None) -> int:
    if not price_text:
        return 0
    match = re.search(r"(\d[\d\s ]*(?:[.,]\d{1,2})?)", price_text)
    if not match:
        return 0
    normalized = match.group(1).replace(" ", "").replace(" ", "").replace(",", ".")
    try:
        return int(round(float(normalized)))
    except ValueError:
        return 0


def parse_vinted_html(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    results = []
    seen_ids = set()
    cards = soup.find_all(attrs={"data-testid": re.compile(r"^product-item-id-\d+$")})

    for card in cards:
        testid = card.get("data-testid", "")
        item_id = testid.removeprefix("product-item-id-")
        if not item_id or item_id in seen_ids:
            continue
        seen_ids.add(item_id)

        def get_text(suffix: str) -> str:
            element = card.select_one(f'[data-testid="{testid}--{suffix}"]')
            return element.get_text(" ", strip=True) if element else ""

        image = card.select_one(f'[data-testid="{testid}--image--img"]')
        link = card.select_one(f'[data-testid="{testid}--overlay-link"]')
        href = link.get("href") if link else None
        title = get_text("description-title") or f"Vinted-annons #{item_id}"
        details = get_text("description-subtitle")
        image_alt = image.get("alt", "") if image else ""
        price = _price_to_int(get_text("price-text"))
        photo_url = (image.get("src") or image.get("data-src")) if image else None

        results.append({
            "id": item_id,
            "title": title,
            "details": details,
            "image_alt": image_alt,
            "url": urljoin("https://www.vinted.se", href) if href else None,
            "photo_url": photo_url,
            "pris": price,
        })
    return results


async def fetch_vinted_se_catalog(session: aiohttp.ClientSession, query: str) -> list[dict] | None:
    url = "https://www.vinted.se/catalog"
    params = {
        "search_text": query,
        "order": "newest_first",
        "currency": "SEK",
        "catalog[]": MEN_CATALOG_ID,
    }
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "sv-SE,sv;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
    }
    try:
        async with session.get(
            url, params=params, headers=headers,
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
        ) as response:
            print(f"[Vinted SE] {query}: HTTP {response.status}")
            if response.status != 200:
                return None
            html = await response.text(errors="ignore")
            items = parse_vinted_html(html)
            if not items:
                print(f"[Vinted SE] {query}: 0 annonser.")
            else:
                print(f"[Vinted SE] {query}: {len(items)} annonser hämtade")
            return items
    except asyncio.TimeoutError:
        print(f"[Vinted SE] Timeout vid '{query}'.")
        return None
    except aiohttp.ClientError as exc:
        print(f"[Vinted SE] Nätverksfel vid '{query}': {exc}")
        return None
    except Exception as exc:
        print(f"[Vinted SE] Fel vid '{query}': {type(exc).__name__}: {exc}")
        return None

# ---------------------------------------------------------------- Discord

def build_embed(brand_key: str, item: dict, info: dict) -> discord.Embed:
    cfg = BRANDS[brand_key]
    price = int(item["pris"])
    embed = discord.Embed(
        title=f"{cfg['namn']} – {price} kr",
        url=item.get("url"),
        description=(item.get("title") or "Vinted-annons")[:250],
        color=discord.Color.green(),
    )
    embed.add_field(name="Pris", value=f"**{price} kr**", inline=True)
    embed.add_field(name="Skick", value=f"**{info['poang']:g}/5**, {info['skick']}", inline=True)
    embed.add_field(name="Storlek", value=f"**{info['storlek']}**", inline=True)
    if item.get("details"):
        embed.add_field(name="Annonsinfo", value=item["details"][:250], inline=False)
    if cfg.get("aekthetsvarning"):
        embed.add_field(
            name="⚠️ Äkthet",
            value="Boten kan inte verifiera äkthet. Kontrollera själv innan du köper.",
            inline=False,
        )
    embed.add_field(name="Annons", value=f"[Öppna på Vinted]({item['url']})", inline=False)
    embed.set_footer(text=f"FyndBot • Annons-ID: {item['id']}")
    if item.get("photo_url"):
        embed.set_image(url=item["photo_url"])
    return embed


def find_status_channel(guild):
    for name in STATUS_CHANNELS:
        ch = discord.utils.get(guild.text_channels, name=name)
        if ch is not None:
            return ch
    return None


def check_channels(guild, channels: dict) -> list[str]:
    """Kontrollerar att alla kanaler i brands.json finns och att botten får skriva i dem."""
    issues = []
    for brand_key, cfg in BRANDS.items():
        for rule in cfg["kanaler"]:
            ch = channels.get(rule["namn"])
            if ch is None:
                issues.append(f"kanalen #{rule['namn']} finns inte")
                continue
            try:
                perms = ch.permissions_for(guild.me)
            except Exception:
                continue
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                issues.append(f"botten får inte skriva/bädda in i #{rule['namn']}")
    total = sum(len(c["kanaler"]) for c in BRANDS.values())
    if issues:
        print(f"[FyndBot] Kanalkontroll: {total - len(issues)}/{total} fungerar. Problem:")
        for i in issues:
            print(f"[FyndBot]   - {i}")
    else:
        print(f"[FyndBot] Kanalkontroll: alla {total} kanaler finns och botten får skriva i dem.")
    return issues


async def post_status(guild, problems: list[str], state: dict) -> None:
    if not problems:
        return
    now = time.time()
    if now - state.get("last_status", 0) < STATUS_COOLDOWN_SECONDS:
        return
    channel = find_status_channel(guild)
    if channel is None:
        print("[FyndBot] Ingen statuskanal (status eller staff-chatt), kan inte rapportera problem där.")
        return
    text = "⚠️ FyndBot: något behöver ses över\n" + "\n".join(f"• {p}" for p in problems[:10])
    try:
        await channel.send(text[:1900])
        state["last_status"] = now
        save_state(state)
    except discord.DiscordException as exc:
        print(f"[FyndBot] Kunde inte skriva i #{channel.name}: {exc}")


async def run_scan(guild, session, seen: set[str], state: dict) -> dict:
    channels = {c.name: c for c in guild.text_channels}
    baseline = set(state.get("baseline_brands", []))
    stats = {"queries": 0, "failed": 0, "posted": 0, "problems": [], "baselined": []}
    missing: set[str] = set()
    send_errors: set[str] = set()
    rejected: Counter = Counter()
    stats["kanalproblem"] = check_channels(guild, channels)

    for brand_key, cfg in BRANDS.items():
        collected: dict[str, dict] = {}
        failed_here = 0
        for query in cfg["queries"]:
            stats["queries"] += 1
            items = await fetch_vinted_se_catalog(session, query)
            await asyncio.sleep(PAUSE_BETWEEN_QUERIES)
            if items is None:
                stats["failed"] += 1
                failed_here += 1
                continue
            for it in items:
                collected.setdefault(str(it["id"]), it)

        if brand_key not in baseline:
            # Första gången för märket: registrera nuvarande annonser utan att skicka dem.
            if failed_here == 0:
                seen.update(collected)
                save_seen(seen)
                baseline.add(brand_key)
                state["baseline_brands"] = sorted(baseline)
                save_state(state)
                stats["baselined"].append(brand_key)
                print(f"[FyndBot] Startskanning klar för {cfg['namn']} ({len(collected)} annonser).")
            continue

        unseen = [i for i in collected.values() if str(i["id"]) not in seen]
        unseen.sort(key=lambda i: int(i["id"]) if str(i["id"]).isdigit() else 0)
        for item in unseen:
            ok, reason, info = evaluate(brand_key, item)
            if not ok:
                seen.add(str(item["id"]))
                rejected[reason.split(" (")[0]] += 1
                print(f"[FILTER] {brand_key} {item['id']}: {reason}")
                continue
            channel = channels.get(info["kanal"])
            if channel is None:
                missing.add(info["kanal"])
                continue  # inte markerad som sedd, tas när kanalen finns
            if stats["posted"] >= MAX_POSTS_PER_RUN:
                break
            try:
                await channel.send(embed=build_embed(brand_key, item, info))
            except discord.DiscordException as exc:
                send_errors.add(f"#{channel.name}: {type(exc).__name__}")
                print(f"[FyndBot] Sändningsfel i #{channel.name}: {exc}")
                continue  # lämnas osedd, nästa körning försöker igen
            seen.add(str(item["id"]))
            stats["posted"] += 1
            print(f"[FyndBot] Skickade {item['id']} till #{channel.name}")
            await asyncio.sleep(PAUSE_BETWEEN_POSTS)
        save_seen(seen)

    if rejected:
        print("[FyndBot] Avvisade annonser i den här körningen:")
        for reason, n in rejected.most_common():
            print(f"[FyndBot]   {n} st: {reason}")
    stats["rejected"] = sum(rejected.values())
    if stats["kanalproblem"]:
        stats["problems"].append("Kanaler: " + "; ".join(stats["kanalproblem"][:6]))
    if stats["queries"] and stats["failed"] * 2 >= stats["queries"]:
        stats["problems"].append(
            f"{stats['failed']} av {stats['queries']} sökningar misslyckades (Vinted svarar inte eller nekar)")
    if missing:
        stats["problems"].append("Saknar kanaler: " + ", ".join(sorted(missing)))
    if send_errors:
        stats["problems"].append("Kan inte skicka i: " + ", ".join(sorted(send_errors)))
    for p in stats["problems"]:
        print(f"[FyndBot] PROBLEM: {p}")
    if stats["baselined"]:
        info = find_status_channel(guild)
        if info is not None:
            try:
                await info.send(f"✅ FyndBot startskanning klar för {len(stats['baselined'])} märken. "
                                "Nya fynd som klarar filtren skickas från nästa körning.")
            except discord.DiscordException as exc:
                print(f"[FyndBot] Kunde inte skriva startmeddelande: {exc}")
    await post_status(guild, stats["problems"], state)
    return stats


client = discord.Client(intents=discord.Intents.default())


async def run_scheduled_scan() -> None:
    guild = client.get_guild(SERVER_ID) if SERVER_ID else None
    if guild is None and client.guilds:
        guild = client.guilds[0]
    if guild is None:
        raise RuntimeError("Hittar inte Discord-servern. Kontrollera SERVER_ID och att botten är inbjuden.")
    seen = load_seen()
    state = load_state()
    connector = aiohttp.TCPConnector(limit=5, ttl_dns_cache=300)
    async with aiohttp.ClientSession(connector=connector) as session:
        stats = await run_scan(guild, session, seen, state)
    save_seen(seen)
    print(f"[FyndBot] Klart: {stats['posted']} skickade, {stats['failed']}/{stats['queries']} sökningar misslyckades.")
    if stats["queries"] and stats["failed"] == stats["queries"]:
        client.scan_failed = True  # allt misslyckades, gör körningen röd


@client.event
async def on_ready():
    if getattr(client, "scan_started", False):
        return
    client.scan_started = True
    print(f"Inloggad som {client.user}")
    try:
        await run_scheduled_scan()
    except Exception as exc:
        print(f"[FyndBot] Körningen misslyckades: {type(exc).__name__}: {exc}")
        client.scan_failed = True
    finally:
        await client.close()


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN saknas. Lägg in den som GitHub Actions secret.")
    client.run(TOKEN)
    if getattr(client, "scan_failed", False):
        raise SystemExit(1)

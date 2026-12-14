#!/usr/bin/env python3
"""Pipeline de condensé de newsletters → post Jekyll pour thread.just-go.dev.

Deux modes :
  (défaut)   digest QUOTIDIEN : lit INBOX, condense, publie, archive les originaux.
             Les sources "weekly" (ex. Zeteo) sont écartées du quotidien et rangées
             sous un label Gmail pour l'édition hebdo.
  --weekly   digest HEBDO : lit le label des sources weekly, condense en une édition
             "Zeteo of the week", archive les originaux.

Basé sur le pipeline d'Andy (Docker + imap-tools + SDK anthropic + état SQLite).
"""

import argparse
import base64
import html
import http.client
import json
import logging
import os
import re
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request

import yaml
from dotenv import load_dotenv
from html2text import HTML2Text
from imap_tools import MailBox, AND, MailMessageFlags
from anthropic import Anthropic

MAX_TEXT_CHARS = 10000      # par newsletter
MAX_PROMPT_CHARS = 300000   # plafond global (reste sous les 100k tokens de Haiku 5.5)
MAX_MAILS = 60
DATA_DIR = Path("/app/data")
STATE_DB = DATA_DIR / "state.db"
POSTS_DIR = Path("/app/site/_posts")
CONFIG_FILE = Path(__file__).parent / "config.yaml"
PROMPT_FILE = Path(__file__).parent / "prompt.txt"

_MONTHS = ["", "January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December"]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)


def init_db(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE IF NOT EXISTS processed "
                 "(uid TEXT PRIMARY KEY, processed_at TEXT NOT NULL)")
    conn.commit()
    return conn


def find_folder(mailbox, flag):
    for folder in mailbox.folder.list():
        if flag in (folder.flags or []):
            return folder.name
    return None


def is_newsletter(msg, extra_senders):
    headers = {k.lower(): v for k, v in msg.headers.items()}
    if "list-unsubscribe" in headers:
        return True
    sender = (msg.from_ or "").lower()
    return any(s in sender for s in extra_senders)


def matches_weekly(msg, weekly_sources):
    sender = (msg.from_ or "").lower()
    return any(s in sender for s in weekly_sources)


def source_name(msg):
    name = (msg.from_values.name if msg.from_values else "") or ""
    if " - " in name:
        name = name.split(" - ", 1)[0]
    name = name.strip()
    if name:
        return name
    addr = (msg.from_ or "")
    return addr.split("@", 1)[1] if "@" in addr else (addr or "Unknown source")


_CANON_RE = re.compile(r"View this post on the web at\s+(https?://\S+)", re.I)
_HREF_RE = re.compile(r"<a\b[^>]*?href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", re.I | re.S)
_WEBVIEW_RE = re.compile(r"browser|navigateur|web.?version|version (web|en ligne)|en ligne|"
                         r"online|view (it|this|on)|read (it |this |the )?on|this issue|lire dans l", re.I)
_SUBSTACK_APP_RE = re.compile(r"https://open\.substack\.com/pub/([\w-]+)/p/([\w-]+)")
_POST_RE = re.compile(r"https?://[\w.-]+/p/[\w-]+")
# Liens de tracking / redirection : propres à l'abonné, jamais publiés.
_TRACKING_RE = re.compile(r"click|track|redirect|/ls/|/mk/|/m/ml/|civicrm|link\.e?mail|//url\d|"
                          r"list-manage|sendgrid|mailgun|brevo|sendibm|sendinblue|convertkit|"
                          r"/api/|/c/", re.I)


_EMBEDDED_RE = re.compile(r"https?(?::|%3A)%2F%2F[^&/\s]+|https?://[^&\s]+", re.I)  # TLDR…
_B64_URL_RE = re.compile(r"aHR0c[A-Za-z0-9+/_-]+=*")                        # ConvertKit
_NOTE_RE = re.compile(r"https://substack\.com/@[\w-]+/note/[\w-]+")
_UNSUB_RE = re.compile(r"unsub|d[ée]sinscri|opt.?out|preferences|profile", re.I)
LINK_OVERRIDES = {}   # config.yaml `links` : sous-chaîne d'expéditeur → URL de repli
_GENERIC_DOMAINS = {"substack.com", "gmail.com", "googlemail.com", "outlook.com", "beehiiv.com",
                    "mailchimp.com", "convertkit.com", "kit.com", "ghost.io"}


def _unwrap(url):
    """Lien de tracking qui embarque la vraie URL (encodée ou en base64) → cette URL."""
    m = _EMBEDDED_RE.search(url, 8)          # 8 : on saute le schéma du lien lui-même
    if m:
        return urllib.parse.unquote(m.group(0))
    for seg in _B64_URL_RE.findall(url):
        try:
            dec = base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4)).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            continue
        if re.match(r"https?://\S+$", dec):
            return dec
    return url


def _clean(url):
    """URL publiable : sans query/fragment, ou None si lien de tracking."""
    url = _unwrap(html.unescape(url.strip()).rstrip(">).,"))
    m = _SUBSTACK_APP_RE.match(url)
    if m:
        return f"https://{m.group(1)}.substack.com/p/{m.group(2)}"
    url = url.split("#", 1)[0].split("?", 1)[0]   # la query porte souvent l'id d'abonné
    if not url.startswith("http") or _TRACKING_RE.search(url):
        return None
    return url


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _resolve(url, max_hops=5):
    """Suit les redirections d'un lien de tracking jusqu'à la première URL publiable.

    N'est appelé que sur le lien « version web » (jamais un lien de désinscription) ;
    on lit l'en-tête Location sans charger la page finale."""
    for _ in range(max_hops):
        try:
            _OPENER.open(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}),
                         timeout=10).close()
            return None                       # 200 sur le tracker lui-même : rien à en tirer
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location") if 300 <= e.code < 400 else None
            if not loc:
                return None
            url = urllib.parse.urljoin(url, loc)
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
            return None
        clean = _clean(url)
        if clean:
            return clean
    return None


def _alive(url):
    """Faux seulement si le site répond clairement « introuvable / interdit sans session »."""
    try:
        urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}),
                               timeout=10).close()
    except urllib.error.HTTPError as e:
        return e.code not in (400, 401, 404, 410)
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        pass                                  # réseau capricieux : on garde le lien
    return True


def _reg_domain(host):
    parts = host.lower().split(".")
    n = 3 if len(parts) > 2 and len(parts[-1]) == 2 and parts[-2] in {"co", "org", "com", "ac", "gov", "net"} else 2
    return ".".join(parts[-n:])


def _sender_domain(msg):
    """Domaine réel de l'expéditeur (les alias SimpleLogin/Passinbox l'écrivent dans le nom)."""
    name = msg.from_values.name if msg.from_values else ""
    m = re.search(r"\bat\s+([\w-]+(?:\.[\w-]+)+)\s*$", name or "")
    addr = m.group(1) if m else (msg.from_ or "").rsplit("@", 1)[-1]
    return _reg_domain(addr) if "." in addr else ""


def _homepage(msg):
    """Repli : page d'accueil du site de l'expéditeur (lien direct présent dans le mail, sinon le domaine)."""
    sender = ((msg.from_ or "") + " " + (msg.from_values.name if msg.from_values else "")).lower()
    for key, url in LINK_OVERRIDES.items():
        if key.lower() in sender:
            return url
    dom = _sender_domain(msg)
    if not dom or dom in _GENERIC_DOMAINS or dom in ("simplelogin.co", "passinbox.com"):
        return ""
    hosts = []
    for href, _ in _HREF_RE.findall(msg.html or ""):
        url = _clean(href)
        host = url.split("/")[2].lower() if url else ""
        if host and _reg_domain(host) == dom and not _UNSUB_RE.search(url):
            hosts.append(host)
    best = min(hosts, key=lambda h: (h not in (dom, "www." + dom), len(h)), default="www." + dom)
    return f"https://{best}/"


def extract_text(msg):
    raw = ""
    if msg.text and msg.text.strip():
        raw = msg.text
    elif msg.html:
        h = HTML2Text()
        h.ignore_links = True
        h.ignore_images = True
        raw = h.handle(msg.html)
    return raw[:MAX_TEXT_CHARS]


def canonical_url(msg):
    """Lien public vers la newsletter (version web), sans paramètres de tracking."""
    for body in (msg.text or "", msg.html or ""):
        m = _CANON_RE.search(body)
        if m and _clean(m.group(1)):
            return _clean(m.group(1))
    links = _HREF_RE.findall(msg.html or "")
    webview = []
    for href, label in links:
        label = re.sub(r"<[^>]+>", " ", label)
        if _UNSUB_RE.search(label) or _UNSUB_RE.search(href):
            continue
        if _SUBSTACK_APP_RE.match(href):
            return _clean(href)
        if _WEBVIEW_RE.search(label):
            webview.append(html.unescape(href))
    # Lien « version web » : direct, encodé dans le tracker (TLDR, ConvertKit), ou caché
    # derrière une redirection (Nikkei, Intelligence Online…) qu'on suit alors.
    for href in webview[:3]:
        url = _clean(href) or _resolve(href)
        if url and _alive(url):
            return url
    # Digest de Substack Notes : lien vers la première note.
    m = _NOTE_RE.search(msg.html or msg.text or "")
    if m:
        return m.group(0)
    # Lien direct vers un post (format /p/<slug> : Substack, Beehiiv, Ghost).
    # On n'accepte que le domaine de l'expéditeur (pas un article d'un autre site cité).
    sender = re.sub(r"[^a-z0-9]", "", (msg.from_ or "").lower())
    for href in _POST_RE.findall((msg.text or "") + (msg.html or "")):
        url = _clean(href)
        host = url.split("/")[2].lower() if url else ""
        label = re.sub(r"[^a-z0-9]", "", re.sub(r"^www\.", "", host).split(".")[0])
        if url and len(label) >= 4 and label in sender:
            return url
    return _homepage(msg)


def _extract_json(raw):
    raw = raw.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", raw, re.S)
    if fence:
        raw = fence.group(1)
    start = raw.find("{")
    if start == -1:
        raise ValueError("Pas de JSON dans la réponse du modèle")
    try:
        obj, _ = json.JSONDecoder().raw_decode(raw[start:])
    except json.JSONDecodeError as e:
        raise ValueError(f"JSON invalide : {e}") from e
    return obj


def _build_prompt(prompt_tpl, items, numbers, date_label):
    """Prompt pour les newsletters `numbers` (numéros 1-based d'origine, conservés)."""
    # Plafond global : si trop de mails (jour de rattrapage), on réduit la part de chacun.
    per_item = min(MAX_TEXT_CHARS, MAX_PROMPT_CHARS // max(len(numbers), 1))
    sections = []
    for i in numbers:
        it = items[i - 1]
        head = f"--- Newsletter {i} ---\nSource : {it['source']}\nSujet : {it['subject']}"
        if it.get("url"):
            head += f"\nLien canonique : {it['url']}"
        sections.append(f"{head}\nContenu :\n{it['text'][:per_item]}")
    return (prompt_tpl
            .replace("{count}", str(len(numbers)))
            .replace("{date}", date_label)
            .replace("{newsletters}", "\n\n".join(sections)))


def _ask(client, model, prompt, n):
    """Un appel au modèle → dict JSON ; un nouvel essai si la réponse est inexploitable."""
    for attempt in (1, 2):
        msg = client.messages.create(model=model, max_tokens=min(32000, 4000 + 900 * n),
                                     messages=[{"role": "user", "content": prompt}])
        text = "".join(b.text for b in msg.content if getattr(b, "type", None) == "text")
        try:
            return _extract_json(text)
        except ValueError:
            if attempt == 1:
                log.warning("Réponse inexploitable (stop_reason=%s), nouvel essai…", msg.stop_reason)
                continue
            log.error("Réponse inexploitable (stop_reason=%s, %d tokens de sortie). Fin du texte :\n%s",
                      msg.stop_reason, msg.usage.output_tokens, text[-1500:])
            raise


def _nl(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def generate_edition(items, model, prompt_tpl, date_label, api_key):
    client = Anthropic(api_key=api_key, timeout=300.0, max_retries=2)
    all_nums = list(range(1, len(items) + 1))
    data = _ask(client, model, _build_prompt(prompt_tpl, items, all_nums, date_label), len(items))
    raw_items = list(data.get("items", []))
    skipped = {_nl(s.get("nl")): s.get("reason", "") for s in data.get("skipped", [])
               if isinstance(s, dict)}

    # Aucune newsletter ne doit être oubliée : on relance sur celles ni traitées ni écartées.
    covered = {_nl(it.get("nl")) for it in raw_items if isinstance(it, dict)} | set(skipped)
    missing = [i for i in all_nums if i not in covered]
    if missing:
        log.warning("Newsletter(s) oubliée(s) par le modèle : %s — nouvel appel.",
                    ", ".join(items[i - 1]["source"] for i in missing))
        extra = _ask(client, model, _build_prompt(prompt_tpl, items, missing, date_label), len(missing))
        raw_items += [it for it in extra.get("items", [])
                      if isinstance(it, dict) and _nl(it.get("nl")) in missing]
        skipped.update({_nl(s.get("nl")): s.get("reason", "") for s in extra.get("skipped", [])
                        if isinstance(s, dict) and _nl(s.get("nl")) in missing})
    for i, reason in sorted((k, v) for k, v in skipped.items() if k in all_nums):
        log.info("  écartée : %s (%s)", items[i - 1]["source"], reason)

    out = []
    for it in raw_items:
        if isinstance(it, dict) and it.get("title"):
            nl = _nl(it.get("nl"))
            out.append({"nl": nl if nl in all_nums else len(items) + 1,
                        "source": str(it.get("source", "")).strip(),
                        "title": str(it.get("title", "")).strip(),
                        "url": str(it.get("url", "")).strip(),
                        "why": str(it.get("why", "")).strip()})
    # Ordre d'arrivée des newsletters, promos en fin d'édition (tri stable).
    out.sort(key=lambda it: (it["why"].startswith("**Promo"), it["nl"]))
    return {"lede": str(data.get("lede", "")).strip(), "items": out}


def _yaml_q(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_post(title, lede, items):
    out = ["---", "layout: edition", f"title: {_yaml_q(title)}"]
    if lede:
        out.append(f"lede: {_yaml_q(lede)}")
    out.append("items:")
    for it in items:
        out.append(f"  - source: {_yaml_q(it.get('source', ''))}")
        out.append(f"    title: {_yaml_q(it.get('title', ''))}")
        if it.get("url"):
            out.append(f"    url: {_yaml_q(it['url'])}")
        if it.get("why"):
            out.append(f"    why: {_yaml_q(it['why'])}")
    out += ["---", ""]
    return "\n".join(out)


def collect(mb, extra_senders, done=None):
    """Lit les non-lus du dossier courant, renvoie [(msg, item)] pour les newsletters."""
    result = []
    for msg in mb.fetch(AND(seen=False), mark_seen=False):
        if len(result) >= MAX_MAILS:
            break
        uid = str(msg.uid)
        if done is not None and uid in done:
            continue
        if not is_newsletter(msg, extra_senders):
            continue
        text = extract_text(msg)
        if not text.strip():
            log.warning("Texte vide pour %r, ignoré", msg.subject)
            continue
        result.append((msg, {"source": source_name(msg), "subject": msg.subject or "(no subject)",
                             "url": canonical_url(msg), "text": text}))
        log.info("  + %r (%s)", msg.subject, msg.from_)
    return result


def run_weekly(mb, config, model, prompt_tpl, api_key, dry_run):
    label = config["weekly"]["label"]
    title_base = config["weekly"].get("title", f"{label.capitalize()} of the week")
    try:
        mb.folder.set(label)
    except Exception:
        log.error("Label %r introuvable — rien à faire.", label)
        return
    collected = collect(mb, set())
    if not collected:
        log.info("Aucun mail hebdo (%s) non lu — pas d'édition.", label)
        return
    uids = [str(m.uid) for m, _ in collected]
    items = [it for _, it in collected]

    today = datetime.now()
    date_label = f"{_MONTHS[today.month]} {today.day}, {today.year}"
    title = f"{title_base} — {_MONTHS[today.month]} {today.day}"
    post_path = POSTS_DIR / f"{today:%Y-%m-%d}-{label}-week.md"

    log.info("%d mail(s) hebdo, condensation…", len(items))
    edition = generate_edition(items, model, prompt_tpl, date_label, api_key)
    if not edition["items"]:
        log.info("Rien de marquant pour l'hebdo.")
        return
    post = render_post(title, edition["lede"], edition["items"])
    if dry_run:
        log.info("=== DRY RUN (weekly) — %s ===\n%s\n=== FIN ===", post_path.name, post)
        return
    POSTS_DIR.mkdir(parents=True, exist_ok=True)
    post_path.write_text(post, encoding="utf-8")
    log.info("Post hebdo écrit : %s (%d items)", post_path, len(edition["items"]))
    all_mail = find_folder(mb, "\\All") or "[Gmail]/All Mail"
    mb.flag(uids, MailMessageFlags.SEEN, True)
    mb.move(uids, all_mail)
    log.info("%d message(s) hebdo archivé(s).", len(uids))


def run_daily(mb, config, model, prompt_tpl, api_key, dry_run, conn):
    extra_senders = {s.lower() for s in config.get("newsletters", {}).get("extra_senders", [])}
    weekly_sources = [s.lower() for s in config.get("weekly", {}).get("sources", [])]
    weekly_label = config.get("weekly", {}).get("label")
    done = {row[0] for row in conn.execute("SELECT uid FROM processed")}

    collected = collect(mb, extra_senders, done)
    daily, weekly_uids = [], []
    for msg, item in collected:
        if weekly_sources and matches_weekly(msg, weekly_sources):
            weekly_uids.append(str(msg.uid))
        else:
            daily.append((str(msg.uid), item))

    # Ranger les sources hebdo sous leur label (hors boîte, non lues → pour --weekly).
    if weekly_uids and weekly_label and not dry_run:
        try:
            mb.move(weekly_uids, weekly_label)
            log.info("%d message(s) rangé(s) sous le label %r (édition hebdo).",
                     len(weekly_uids), weekly_label)
        except Exception as e:
            log.warning("Impossible de ranger sous %r (%s) — laissés en boîte.", weekly_label, e)

    if not daily:
        log.info("Aucune newsletter quotidienne aujourd'hui — pas d'édition.")
        return

    uids = [u for u, _ in daily]
    items = [it for _, it in daily]
    today = datetime.now()
    date_label = f"{_MONTHS[today.month]} {today.day}, {today.year}"
    title = f"Edition of {_MONTHS[today.month]} {today.day}"
    post_path = POSTS_DIR / f"{today:%Y-%m-%d}-edition.md"

    log.info("%d newsletter(s), condensation (%s)…", len(items), model)
    edition = generate_edition(items, model, prompt_tpl, date_label, api_key)
    if not edition["items"]:
        log.info("L'éditeur n'a rien retenu de marquant — pas d'édition.")
        return
    post = render_post(title, edition["lede"], edition["items"])
    if dry_run:
        log.info("=== DRY RUN — %s ===\n%s\n=== FIN ===", post_path.name, post)
        return
    POSTS_DIR.mkdir(parents=True, exist_ok=True)
    post_path.write_text(post, encoding="utf-8")
    log.info("Post écrit : %s (%d items)", post_path, len(edition["items"]))
    all_mail = find_folder(mb, "\\All") or "[Gmail]/All Mail"
    mb.flag(uids, MailMessageFlags.SEEN, True)
    mb.move(uids, all_mail)
    log.info("%d message(s) archivé(s).", len(uids))
    now = datetime.now(timezone.utc).isoformat()
    conn.executemany("INSERT OR IGNORE INTO processed VALUES (?, ?)", [(u, now) for u in uids])
    conn.commit()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--weekly", action="store_true", help="édition hebdo des sources weekly")
    parser.add_argument("--dry-run", action="store_true", help="n'écrit/ archive rien")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    load_dotenv()
    with open(CONFIG_FILE) as f:
        config = yaml.safe_load(f)
    LINK_OVERRIDES.update(config.get("links") or {})
    with open(PROMPT_FILE) as f:
        prompt_tpl = f.read()

    gmail_user = os.environ["GMAIL_USER"]
    gmail_pass = os.environ["GMAIL_APP_PASSWORD"]
    api_key = os.environ["ANTHROPIC_API_KEY"]
    model = os.environ.get("MODEL") or config.get("model", "claude-haiku-5-5")
    if "/" in model:
        model = model.split("/", 1)[1]

    conn = init_db(STATE_DB)
    with MailBox("imap.gmail.com", timeout=180).login(gmail_user, gmail_pass) as mb:
        log.info("IMAP connecté (%s)", "weekly" if args.weekly else "daily")
        if args.weekly:
            run_weekly(mb, config, model, prompt_tpl, api_key, args.dry_run)
        else:
            run_daily(mb, config, model, prompt_tpl, api_key, args.dry_run, conn)
    log.info("Pipeline terminé.")


if __name__ == "__main__":
    main()

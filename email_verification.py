"""Pre-send e-mail verification + suppression list.

Goal: never spend a send (and domain reputation) on an address that is
syntactically invalid, has no MX, is known not to exist, whose mailbox
is full / not accepting mail, or that already hard-bounced, complained
or was suppressed -- while never rejecting a good address just because
verification could not be completed.

Layers, cheapest first:
1. Suppression list (permanent: hard bounce / mailbox full / user
   unknown / complained / suppressed = never again; soft bounce =
   pause a few days, at most SOFT_BOUNCE_MAX_ATTEMPTS, then suppress).
2. Syntax validation (strict, RFC-flavoured).
3. MX lookup over DNS-over-HTTPS (dns.google), cached in-process.
4. SMTP probe: EHLO + MAIL FROM + RCPT TO against the best MX host,
   then RSET/QUIT -- no message is ever sent. A second RCPT with a
   random local part detects catch-all domains.

Important limitation: GitHub-hosted Actions runners frequently cannot
open outbound TCP port 25 (blocked/throttled by the platform and by many
receiving servers), and large providers (Gmail, Outlook, Yahoo...) often
refuse, greylist or answer RCPT probes unreliably. Every such case is
reported as ``unverified`` and the address stays sendable with lower
confidence -- it is never rejected on probe failure alone. Only a
definitive SMTP answer (user unknown / mailbox full) rejects an address.

Personal addresses (Gmail etc.) are welcome by design and are never
rejected for being personal. Role addresses (info@, contato@, ...) and
catch-all domains are flagged with lower confidence, not rejected.

Configuration (environment):
- EMAIL_VERIFICATION=0      disable verification + suppression checks
- EMAIL_SMTP_PROBE=0        disable the SMTP probe (syntax + MX only)
- EMAIL_SMTP_TIMEOUT=5      per-connection SMTP timeout, seconds
- EMAIL_PROBE_FROM=...      MAIL FROM used by the probe
                            (default: EMAIL_FROM/SMTP_FROM address, else
                            postmaster@serviceapp.mobi)
- EMAIL_PROBE_HELO=...      EHLO hostname (default serviceapp.mobi)
"""
import json
import os
import re
import secrets
import smtplib
import sqlite3
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from pathlib import Path

ROLE_LOCALS = {
    "contato", "contact", "comercial", "atendimento", "vendas", "info",
    "orcamento", "orçamento", "servicos", "service", "administrativo",
    "office", "hello", "suporte", "support", "sales", "admin",
    "recepcion", "atencion", "hola", "biuro", "sklep", "zamowienia",
}
PERSONAL_DOMAINS = {
    "gmail.com", "googlemail.com", "hotmail.com", "hotmail.com.br",
    "outlook.com", "outlook.com.br", "yahoo.com", "yahoo.com.br",
    "yahoo.pl", "wp.pl", "onet.pl", "o2.pl", "interia.pl", "gazeta.pl",
    "icloud.com", "me.com", "live.com", "live.com.br", "msn.com",
    "aol.com", "proton.me", "protonmail.com", "bol.com.br", "uol.com.br",
    "terra.com.br", "ig.com.br", "globo.com", "r7.com", "zipmail.com.br",
}

_LOCAL_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*$")
_LABEL_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")

_MX_CACHE = {}        # domain -> (expires_at, [mx hosts] | [] | None)
_PROBE_CACHE = {}     # email -> result dict
_CATCH_ALL_CACHE = {}  # domain -> True/False/None
_MX_TTL_SECONDS = 3600

# Reasons that mean "never send to this address again".
PERMANENT_REASONS = {"invalid_syntax", "no_mx", "user_unknown", "mailbox_full",
                     "hard_bounce", "complained", "suppressed"}


def verification_enabled():
    return os.getenv("EMAIL_VERIFICATION", "1").strip() != "0"


def normalize(email):
    return (email or "").strip().lower()


def syntax_ok(email):
    """Strict syntax check; returns True/False."""
    email = (email or "").strip()
    if not email or len(email) > 254 or email.count("@") != 1:
        return False
    local, domain = email.rsplit("@", 1)
    if not local or len(local) > 64 or not _LOCAL_RE.match(local):
        return False
    domain = domain.lower()
    if len(domain) > 253 or "." not in domain:
        return False
    labels = domain.split(".")
    if any(not _LABEL_RE.match(label) for label in labels):
        return False
    tld = labels[-1]
    return len(tld) >= 2 and tld.isalpha()


def email_domain(email):
    email = normalize(email)
    return email.rsplit("@", 1)[1] if "@" in email else ""


def is_personal(email):
    return email_domain(email) in PERSONAL_DOMAINS


def is_role(email):
    email = normalize(email)
    if "@" not in email or is_personal(email):
        return False
    local = email.split("@", 1)[0]
    squashed = re.sub(r"[^a-zà-ÿ]", "", local)
    return local in ROLE_LOCALS or squashed in ROLE_LOCALS


def mx_hosts(domain):
    """MX hostnames sorted by preference, via DNS-over-HTTPS.

    Returns a list (possibly empty = definitively no MX), or None when
    the DNS-over-HTTPS lookup itself failed (unknown, not "no MX").
    """
    domain = (domain or "").strip().lower()
    if not domain:
        return []
    cached = _MX_CACHE.get(domain)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    url = "https://dns.google/resolve?" + urllib.parse.urlencode(
        {"name": domain, "type": "MX"})
    try:
        request = urllib.request.Request(
            url, headers={"Accept": "application/dns-json"})
        with urllib.request.urlopen(request, timeout=8) as response:
            if response.status != 200:
                return None
            answers = json.loads(response.read().decode("utf-8")).get("Answer") or []
    except Exception:
        return None
    hosts = []
    for answer in answers:
        if answer.get("type") != 15:
            continue
        parts = str(answer.get("data", "")).strip().split()
        if len(parts) != 2:
            continue
        preference, host = parts
        host = host.rstrip(".").lower()
        # "0 ." is a null MX (RFC 7505): the domain accepts no mail.
        if host in ("", "."):
            hosts = []
            break
        try:
            hosts.append((int(preference), host))
        except ValueError:
            continue
    result = [host for _, host in sorted(hosts)]
    _MX_CACHE[domain] = (time.monotonic() + _MX_TTL_SECONDS, result)
    return result


def has_mx(domain):
    """True/False when DNS answers, None when the lookup itself fails."""
    hosts = mx_hosts(domain)
    return None if hosts is None else bool(hosts)


_MAILBOX_FULL_HINTS = (
    "mailbox full", "mailbox is full", "quota exceeded", "over quota",
    "insufficient storage", "storage full", "mailbox unavailable",
    "caixa de entrada cheia", "caixa postal cheia", "quota excedida",
    "skrzynka pełna", "przekroczono limit skrzynki",
)
_USER_UNKNOWN_HINTS = (
    "user unknown", "no such user", "no such mailbox", "mailbox not found",
    "recipient not found", "address not found", "does not exist",
    "unknown recipient", "invalid recipient", "no mailbox",
    "usuário desconhecido", "usuario desconhecido", "caixa postal inexistente",
    "destinatário não encontrado", "destinatario nao encontrado",
    "nie ma takiego", "adres nie istnieje",
)


def classify_smtp_reply(code, message):
    """Map an RCPT TO / send reply to a verdict.

    Returns one of: accepted, user_unknown, mailbox_full, temporary,
    rejected (definitive 5xx that is neither unknown-user nor full --
    treated as unverified by probe callers, because policy rejections
    of the probe itself say nothing reliable about the mailbox).
    """
    text = (message or b"").decode("utf-8", "replace").lower() \
        if isinstance(message, (bytes, bytearray)) else str(message or "").lower()
    if code in (250, 251):
        return "accepted"
    if any(hint in text for hint in _MAILBOX_FULL_HINTS) or code == 552:
        return "mailbox_full"
    if any(hint in text for hint in _USER_UNKNOWN_HINTS):
        return "user_unknown"
    if 400 <= code < 500:
        # Greylisting, rate limits, temporary local problems.
        return "temporary"
    if code in (550, 551, 553):
        return "user_unknown"
    return "rejected"


def _probe_sender():
    configured = os.getenv("EMAIL_PROBE_FROM", "").strip()
    if configured:
        return parseaddr(configured)[1] or configured
    for var in ("EMAIL_FROM", "SMTP_FROM"):
        sender = parseaddr(os.getenv(var, ""))[1]
        if sender:
            return sender
    return "postmaster@serviceapp.mobi"


def smtp_probe(email, hosts, smtp_factory=None):
    """RCPT TO probe against the best MX host; never sends a message.

    Returns a dict: verdict in {accepted, user_unknown, mailbox_full,
    unverified}, plus catch_all (True/False/None), smtp_code and detail.
    Any connection/protocol failure (including blocked port 25 in
    GitHub Actions) yields ``unverified``.
    """
    email = normalize(email)
    domain = email_domain(email)
    if domain in _CATCH_ALL_CACHE and email in _PROBE_CACHE:
        return dict(_PROBE_CACHE[email])
    result = {"verdict": "unverified", "catch_all": _CATCH_ALL_CACHE.get(domain),
              "smtp_code": None, "detail": ""}
    if os.getenv("EMAIL_SMTP_PROBE", "1").strip() == "0":
        result["detail"] = "probe_disabled"
        return result
    if not hosts:
        result["detail"] = "no_mx_host"
        return result
    try:
        timeout = float(os.getenv("EMAIL_SMTP_TIMEOUT", "5"))
    except ValueError:
        timeout = 5.0
    timeout = min(max(timeout, 1.0), 15.0)
    factory = smtp_factory or smtplib.SMTP
    helo = os.getenv("EMAIL_PROBE_HELO", "").strip() or "serviceapp.mobi"
    # Try at most two MX hosts so a dead primary cannot stall the run.
    for host in hosts[:2]:
        smtp = None
        try:
            smtp = factory(host, 25, timeout=timeout)
            smtp.ehlo(helo)
            code, message = smtp.mail(_probe_sender())
            if code >= 400:
                result["detail"] = f"mail_from_rejected_{code}"
                continue
            code, message = smtp.rcpt(email)
            result["smtp_code"] = code
            verdict = classify_smtp_reply(code, message)
            if verdict == "accepted":
                result["verdict"] = "accepted"
                if result["catch_all"] is None:
                    random_local = "serviceapp-verify-" + secrets.token_hex(8)
                    try:
                        probe_code, _ = smtp.rcpt(f"{random_local}@{domain}")
                        result["catch_all"] = probe_code in (250, 251)
                    except Exception:
                        result["catch_all"] = None
                    _CATCH_ALL_CACHE[domain] = result["catch_all"]
            elif verdict in ("user_unknown", "mailbox_full"):
                result["verdict"] = verdict
                result["detail"] = verdict
            else:
                # temporary / policy rejection of the probe: not evidence
                # against the mailbox.
                result["detail"] = f"smtp_{verdict}_{code}"
            break
        except Exception as exc:
            # Blocked port 25, timeout, TLS-only, banner refusal, ...
            result["detail"] = f"smtp_unreachable:{type(exc).__name__}"
            continue
        finally:
            if smtp is not None:
                try:
                    smtp.rset()
                except Exception:
                    pass
                try:
                    smtp.quit()
                except Exception:
                    try:
                        smtp.close()
                    except Exception:
                        pass
    _PROBE_CACHE[email] = dict(result)
    return result


def verify_email(email, smtp_factory=None, allow_unverified_mx=False):
    """Full pre-send verification.

    Returns a dict:
      sendable   bool -- False only on definitive evidence
      reason     ok | invalid_syntax | no_mx | mx_unverified |
                 user_unknown | mailbox_full
      status     valid | catch_all | role | unverified | invalid
      confidence 0..1 (role/catch-all/personal/unverified score lower)
      role, personal, catch_all flags; smtp_code/detail for logging

    ``allow_unverified_mx``: for transactional mail to a paying
    customer, a DNS-over-HTTPS outage on our side must not block
    delivery, so mx_unverified stays sendable (status unverified).
    Cold outreach should leave it False and retry on a later run.
    """
    email = normalize(email)
    base = {"sendable": False, "reason": "invalid_syntax", "status": "invalid",
            "confidence": 0.0, "role": is_role(email),
            "personal": is_personal(email), "catch_all": None,
            "smtp_code": None, "detail": ""}
    if not syntax_ok(email):
        return base
    hosts = mx_hosts(email_domain(email))
    if hosts is None:
        return {**base, "sendable": bool(allow_unverified_mx),
                "reason": "mx_unverified", "status": "unverified",
                "confidence": 0.3}
    if not hosts:
        return {**base, "reason": "no_mx"}
    probe = smtp_probe(email, hosts, smtp_factory=smtp_factory)
    base.update({"catch_all": probe.get("catch_all"),
                 "smtp_code": probe.get("smtp_code"),
                 "detail": probe.get("detail", "")})
    if probe["verdict"] in ("user_unknown", "mailbox_full"):
        return {**base, "reason": probe["verdict"]}
    if probe["verdict"] == "accepted" and probe.get("catch_all"):
        status, confidence = "catch_all", 0.5
    elif probe["verdict"] == "accepted":
        status, confidence = "valid", 0.95
    else:
        status, confidence = "unverified", 0.65
    if base["role"]:
        confidence = min(confidence, 0.65)
        if status == "valid":
            status = "role"
    if base["personal"]:
        # Welcome, never rejected for being personal; slightly lower
        # confidence because the mailbox owner is an individual.
        confidence = min(confidence, 0.75)
    return {**base, "sendable": True, "reason": "ok", "status": status,
            "confidence": round(confidence, 2)}


# --- Bounce classification -------------------------------------------------
# Permanent: the address must never receive mail again (suppression list).
# Soft: pause a few days, retry at most SOFT_BOUNCE_MAX_ATTEMPTS times in
# total, then suppress.
SOFT_BOUNCE_MAX_ATTEMPTS = 3
SOFT_BOUNCE_PAUSE_DAYS = (3, 7)  # after 1st, 2nd soft bounce

_PERMANENT_SUBTYPES = {
    "noemail", "suppressed", "onaccountsuppressionlist", "mailboxfull",
    "messagetoolarge", "contentrejected", "attachmentrejected",
}
_SOFT_HINTS = (
    "temporary", "temporarily", "greylist", "graylist", "try again",
    "rate limit", "throttl", "connection", "timed out", "timeout",
    "service unavailable", "server busy", "deferred", "421", "450",
    "451", "452", "temporário", "temporario", "tente novamente",
    "tymczasow", "spróbuj ponownie",
)


def classify_bounce(event, bounce):
    """Classify a Resend delivery event.

    ``event`` is Resend's last_event (bounced/complained/suppressed/...),
    ``bounce`` the optional bounce object/dict or message string.
    Returns "permanent", "soft" or None (not a bounce-like event).
    Unknown bounces with no type/message evidence are permanent: resending
    to a possibly-dead address is exactly what damages domain quality.
    """
    event = (event or "").lower()
    if event in ("complained", "suppressed"):
        return "permanent"
    if event != "bounced":
        return None
    bounce_type = subtype = message = ""
    if isinstance(bounce, dict):
        bounce_type = str(bounce.get("type") or "").lower()
        subtype = re.sub(r"[^a-z]", "", str(bounce.get("subType") or bounce.get("subtype") or "").lower())
        message = str(bounce.get("message") or "")
    elif bounce:
        message = str(bounce)
    text = message.lower()
    if subtype in _PERMANENT_SUBTYPES:
        return "permanent"
    if any(hint in text for hint in _MAILBOX_FULL_HINTS + _USER_UNKNOWN_HINTS):
        return "permanent"
    if bounce_type == "permanent":
        return "permanent"
    if bounce_type in ("transient", "undetermined") and subtype not in _PERMANENT_SUBTYPES:
        if bounce_type == "transient" or any(hint in text for hint in _SOFT_HINTS):
            return "soft"
    if any(hint in text for hint in _SOFT_HINTS):
        return "soft"
    return "permanent"


# --- Suppression list + delivery stats --------------------------------------

def _now():
    return datetime.now(timezone.utc)


class _BaseSuppressionStore:
    """Shared suppression/stats logic; subclasses persist the state dict:
    {"entries": {email: {status, reason, attempts, paused_until,
    updated_at}}, "stats": {attempted, sent, bounced, skipped}}.
    """

    def _load(self):  # pragma: no cover - overridden
        raise NotImplementedError

    def _save(self, state):  # pragma: no cover - overridden
        raise NotImplementedError

    def check(self, email):
        """(blocked, reason). Permanent entries block forever; soft
        entries block until their pause expires."""
        entry = self._load()["entries"].get(normalize(email))
        if not entry:
            return False, ""
        if entry.get("status") == "permanent":
            return True, f"suppressed_permanent:{entry.get('reason', '')}"
        paused_until = entry.get("paused_until") or ""
        if paused_until and paused_until > _now().isoformat():
            return True, f"suppressed_soft_pause_until:{paused_until}"
        return False, ""

    def record_permanent(self, email, reason):
        state = self._load()
        email = normalize(email)
        previous = state["entries"].get(email, {})
        state["entries"][email] = {
            "status": "permanent", "reason": reason,
            "attempts": previous.get("attempts", 0),
            "paused_until": "", "updated_at": _now().isoformat(),
        }
        self._save(state)

    def record_soft(self, email, reason):
        """Pause after a soft bounce; suppress permanently once the
        attempt budget is exhausted. Returns the resulting status."""
        state = self._load()
        email = normalize(email)
        attempts = state["entries"].get(email, {}).get("attempts", 0) + 1
        if attempts >= SOFT_BOUNCE_MAX_ATTEMPTS:
            state["entries"][email] = {
                "status": "permanent",
                "reason": f"soft_bounce_limit:{reason}",
                "attempts": attempts, "paused_until": "",
                "updated_at": _now().isoformat(),
            }
            self._save(state)
            return "permanent"
        pause_days = SOFT_BOUNCE_PAUSE_DAYS[min(attempts - 1,
                                                len(SOFT_BOUNCE_PAUSE_DAYS) - 1)]
        state["entries"][email] = {
            "status": "soft", "reason": reason, "attempts": attempts,
            "paused_until": (_now() + timedelta(days=pause_days)).isoformat(),
            "updated_at": _now().isoformat(),
        }
        self._save(state)
        return "soft"

    def record_event(self, email, event, bounce=None):
        """Record a provider delivery event (Resend last_event)."""
        kind = classify_bounce(event, bounce)
        if kind == "permanent":
            reason = (event or "bounced").lower()
            if isinstance(bounce, dict) and bounce.get("subType"):
                reason = f"{reason}:{bounce['subType']}"
            self.record_permanent(email, reason)
            self._bump("bounced")
        elif kind == "soft":
            self.record_soft(email, "soft_bounce")
            self._bump("bounced")
        return kind

    def remove(self, email):
        """Manual un-suppress (e.g. customer fixed their mailbox)."""
        state = self._load()
        state["entries"].pop(normalize(email), None)
        self._save(state)

    def _bump(self, key, amount=1):
        state = self._load()
        state["stats"][key] = state["stats"].get(key, 0) + amount
        self._save(state)

    def record_attempt(self, sent=False, bounced=False, skipped=False):
        state = self._load()
        stats = state["stats"]
        stats["attempted"] = stats.get("attempted", 0) + 1
        if sent:
            stats["sent"] = stats.get("sent", 0) + 1
        if bounced:
            stats["bounced"] = stats.get("bounced", 0) + 1
        if skipped:
            stats["skipped"] = stats.get("skipped", 0) + 1
        self._save(state)

    def stats(self):
        stats = dict(self._load()["stats"])
        attempted = stats.get("attempted", 0)
        stats["bounce_rate"] = round(stats.get("bounced", 0) / attempted, 4) \
            if attempted else 0.0
        return stats


def _empty_state():
    return {"entries": {},
            "stats": {"attempted": 0, "sent": 0, "bounced": 0, "skipped": 0}}


class JsonSuppressionStore(_BaseSuppressionStore):
    """Suppression list in a JSON file (path from EMAIL_SUPPRESSION_FILE,
    default ./email_suppression.json). In GitHub Actions persist it
    between runs with actions/cache."""

    def __init__(self, path=None):
        self.path = Path(path or os.getenv("EMAIL_SUPPRESSION_FILE",
                                           "email_suppression.json"))

    def _load(self):
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
            state.setdefault("entries", {})
            state.setdefault("stats", _empty_state()["stats"])
            return state
        except Exception:
            return _empty_state()

    def _save(self, state):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        tmp.replace(self.path)


class SqliteSuppressionStore(_BaseSuppressionStore):
    """Suppression list in SQLite (same database file as the app)."""

    def __init__(self, database_path):
        self.database_path = str(database_path)

    def _connect(self):
        path = Path(self.database_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.execute("""CREATE TABLE IF NOT EXISTS email_suppression (
            email TEXT PRIMARY KEY, status TEXT NOT NULL, reason TEXT,
            attempts INTEGER NOT NULL DEFAULT 0, paused_until TEXT,
            updated_at TEXT)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS email_delivery_stats (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            attempted INTEGER NOT NULL DEFAULT 0,
            sent INTEGER NOT NULL DEFAULT 0,
            bounced INTEGER NOT NULL DEFAULT 0,
            skipped INTEGER NOT NULL DEFAULT 0)""")
        conn.execute("INSERT OR IGNORE INTO email_delivery_stats (id) VALUES (1)")
        return conn

    def _load(self):
        with self._connect() as conn:
            entries = {
                row["email"]: {"status": row["status"], "reason": row["reason"],
                               "attempts": row["attempts"],
                               "paused_until": row["paused_until"] or "",
                               "updated_at": row["updated_at"] or ""}
                for row in conn.execute("SELECT * FROM email_suppression")
            }
            row = conn.execute(
                "SELECT * FROM email_delivery_stats WHERE id = 1").fetchone()
            stats = {key: row[key] for key in
                     ("attempted", "sent", "bounced", "skipped")}
        return {"entries": entries, "stats": stats}

    def _save(self, state):
        with self._connect() as conn:
            conn.execute("DELETE FROM email_suppression")
            conn.executemany(
                "INSERT INTO email_suppression VALUES (?, ?, ?, ?, ?, ?)",
                [(email, e.get("status", "permanent"), e.get("reason", ""),
                  e.get("attempts", 0), e.get("paused_until", ""),
                  e.get("updated_at", ""))
                 for email, e in state["entries"].items()])
            stats = state["stats"]
            conn.execute(
                """UPDATE email_delivery_stats SET attempted=?, sent=?,
                   bounced=?, skipped=? WHERE id=1""",
                (stats.get("attempted", 0), stats.get("sent", 0),
                 stats.get("bounced", 0), stats.get("skipped", 0)))


def pre_send_check(email, store, allow_unverified_mx=False, log=None):
    """Suppression + verification gate shared by senders.

    Returns (sendable, reason, verification_dict). Every skip is logged
    with its reason; definitive verification failures are added to the
    suppression list so the address is never tried again.
    """
    log = log or (lambda message: print(message))
    if not verification_enabled():
        return True, "verification_disabled", {}
    blocked, reason = store.check(email)
    if blocked:
        log(f"Email skipped for {normalize(email)}: {reason}")
        store.record_attempt(skipped=True)
        return False, reason, {}
    verification = verify_email(email, allow_unverified_mx=allow_unverified_mx)
    if not verification["sendable"]:
        reason = verification["reason"]
        log(f"Email skipped for {normalize(email)}: verification={reason} "
            f"status={verification['status']} detail={verification.get('detail', '')}")
        if reason in PERMANENT_REASONS:
            store.record_permanent(email, reason)
        store.record_attempt(skipped=True)
        return False, reason, verification
    if verification["status"] != "valid":
        log(f"Email to {normalize(email)}: verification status="
            f"{verification['status']} confidence={verification['confidence']} "
            f"role={verification['role']} personal={verification['personal']} "
            f"catch_all={verification['catch_all']} "
            f"detail={verification.get('detail', '')}")
    return True, "ok", verification

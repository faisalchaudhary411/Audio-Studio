"""
VoxCraft — Flask app.

This pass: real licensing (internal keys + Freemius), IP-based usage tracking,
manual pro-request queue, admin panel, ads, blog, and privacy/terms/contact
pages — ported from your Streamlit app's backend modules (see persistence.py,
licensing.py, usage_tracking.py, notifications.py, pro_requests.py).

Still NOT ported: Music tool, Denoise, Voice Changer, Video-to-Audio extractor.
Paddle is intentionally NOT ported (Freemius replaced it per your own history).

REQUIRED ENV VARS for this pass to actually work (see README):
- SECRET_KEY        — Flask session signing key (app refuses to start without it)
- ADMIN_EMAIL       — the only account email that may access /admin and is
                      auto-granted Pro+. Login is the normal /login page.
- ADMIN_PASSWORD    — used only to bootstrap that account's password the
                      first time (if the account has no password yet). After
                      first login, change password from /account.
- RESEND_API_KEY    — for pro-request / key notification emails
- FREEMIUS_API_TOKEN, FREEMIUS_PRODUCT_ID, FREEMIUS_SECRET_KEY — Freemius
  checkout + webhook (secret required for webhook processing)

GITHUB_TOKEN is no longer needed — persistence.py moved from GitHub-JSON to
a local SQLite database (see persistence.py's docstring and
deploy/migrate_to_sqlite.py if migrating existing data over).
"""

from flask import Flask, render_template, request, jsonify, session, send_file, redirect, url_for, flash, Response, g
import os
import re
import io
import time
import threading
import zipfile
import base64
import secrets
import datetime as dt
import traceback
import markdown as md_lib

from voices import (
    VOICES, FREE_VOICES, default_preview_text,
    LANGUAGE_FLAGS, language_label, ordered_languages,
    total_voice_count, total_language_count,
)
from tts_engine import tts_dispatch, apply_pronunciation_dict
from clone_engine import start_clone_job, get_job
import modal_client
import music_engine
import audio_tools
import redub_engine
import persistence
import tool_pages
import seo_pages
import licensing
import usage_tracking
import api_keys
import accounts
import pro_requests
import notifications
import promo
from errors import UserFacingError, UserInputError
import rbac
import features
from werkzeug.utils import secure_filename
from werkzeug.middleware.proxy_fix import ProxyFix
import hmac
import hashlib

CLONE_UPLOAD_DIR = "/tmp/voxcraft_clone_refs"
os.makedirs(CLONE_UPLOAD_DIR, exist_ok=True)
CLONE_CHAR_LIMIT = 6000  # aligned with Modal worker MAX_TOTAL_CHARS for stable commercial quality

# Per-license daily caps on GPU-cost generation (real billed Modal usage per
# job). Being Pro+ isn't itself a rate limit — without this, one leaked or
# shared license key could run unlimited paid GPU jobs with no circuit
# breaker. Env-var tunable (same pattern as FREE_CHAR_LIMIT etc.) rather
# than hardcoded, since the right number depends on real usage patterns
# you don't have data on yet — start generous, tighten later if needed.
CLONE_DAILY_LIMIT = int(os.environ.get("CLONE_DAILY_LIMIT", "30"))
MUSIC_DAILY_LIMIT = int(os.environ.get("MUSIC_DAILY_LIMIT", "20"))

# Monthly plan quotas — the ADVERTISED numbers shown to customers (pricing
# page copy, /account usage bars), replacing a bare "unlimited" claim for
# Pro/Pro+. The DAILY limits above stay as-is: a hidden circuit-breaker
# against burst abuse of a single leaked/shared key. These monthly figures
# are the real ceiling a normal customer should never actually hit — start
# generous, tighten/adjust once real Modal billing data comes in. Same
# env-var-tunable pattern as the daily limits.
#
# Deliberately NOT applied to the CPU-only tools (merge/trim/denoise/
# convert/voicechange/videoxtract/etc.) — those run on ffmpeg/pydub, cost
# nothing per-run, and "unlimited" there is an honest claim, not a marketing
# gap. Only the three GPU-billed surfaces get a stated monthly number.
CLONE_MONTHLY_LIMIT = int(os.environ.get("CLONE_MONTHLY_LIMIT", "60"))              # Pro+ only
MUSIC_MONTHLY_LIMIT = int(os.environ.get("MUSIC_MONTHLY_LIMIT", "40"))              # Pro+ only
TTS_CHAR_MONTHLY_LIMIT_PRO = int(os.environ.get("TTS_CHAR_MONTHLY_LIMIT_PRO", "100000"))
TTS_CHAR_MONTHLY_LIMIT_PRO_PLUS = int(os.environ.get("TTS_CHAR_MONTHLY_LIMIT_PRO_PLUS", "200000"))

# Persistent (survives redeploy/restart, unlike CLONE_UPLOAD_DIR's /tmp) home
# for reference clips a customer has explicitly chosen to save for reuse.
# Only ever populated via /api/clone/voices/save after the consent check —
# never write here directly from the plain upload/generate flow.
VOICE_REFS_DIR = os.environ.get("VOICE_REFS_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "voice_refs"))
os.makedirs(VOICE_REFS_DIR, exist_ok=True)
MAX_SAVED_VOICES_PER_LICENSE = 5

# Bump this if the consent wording materially changes, so old consent
# records in persistence.voice_consents stay attributable to the version of
# the text the customer actually agreed to.
VOICE_CONSENT_VERSION = "v1"
VOICE_CONSENT_TEXT = (
    "I confirm I own this voice or have the speaker's explicit permission to "
    "clone it, and I grant VoxCraft a license to store and use this voice "
    "sample to generate speech on my request."
)

# Separate, stronger consent for making a saved voice public — the initial
# save-time consent above only covers "on my request" (the uploader's own
# generations). Flipping a voice to public is a materially different grant
# (any signed-in user can generate speech with it), so it gets its own
# explicit consent screen and its own append-only record, rather than
# treating the original consent as if it already covered this.
VOICE_PUBLIC_CONSENT_VERSION = "public-v1"
VOICE_PUBLIC_CONSENT_TEXT = (
    "I understand that making this voice public means ANY VoxCraft user will "
    "be able to generate speech with it, not just me. I confirm I still have "
    "the right to allow this broader use, and I accept responsibility for "
    "having granted it."
)

# Reference clips uploaded to CLONE_UPLOAD_DIR (via /api/clone/upload) had no
# expiry at all — every clip ever uploaded sat on disk permanently, only
# cleared by a full service restart (PrivateTmp=true in voxcraft.service
# gives the service its own private /tmp, wiped on restart — so this was
# bounded, but only by however long the service happened to stay up between
# restarts, which with Restart=always could be weeks). A clip is only ever
# needed for the few minutes between upload and the matching /api/clone/
# generate call, so anything older than CLONE_REF_MAX_AGE_SECONDS is safe to
# delete — same sweep-thread pattern already used for the clone/music job
# databases in clone_engine.py / music_engine.py.
CLONE_REF_MAX_AGE_SECONDS = 3600  # 1 hour — generous vs. the actual few-minute usage window
_clone_ref_sweep_thread = None


def _start_clone_ref_sweep_thread():
    global _clone_ref_sweep_thread
    if _clone_ref_sweep_thread is not None and _clone_ref_sweep_thread.is_alive():
        return

    def _sweep_loop():
        while True:
            time.sleep(600)  # every 10 minutes — matches the job-DB sweep cadence
            try:
                cutoff = time.time() - CLONE_REF_MAX_AGE_SECONDS
                for fname in os.listdir(CLONE_UPLOAD_DIR):
                    fpath = os.path.join(CLONE_UPLOAD_DIR, fname)
                    try:
                        if os.path.isfile(fpath) and os.path.getmtime(fpath) < cutoff:
                            os.remove(fpath)
                    except OSError:
                        pass  # file could've been removed/replaced between listdir and stat — not fatal
            except Exception:
                pass  # never let the sweeper thread itself crash

    _clone_ref_sweep_thread = threading.Thread(target=_sweep_loop, daemon=True)
    _clone_ref_sweep_thread.start()


_start_clone_ref_sweep_thread()

app = Flask(__name__)


def _fill_placeholders(text: str, url_map: dict) -> str:
    """Substitute only exact known {token} placeholders (e.g. {privacy_url})
    with their url_map value, leaving any other "{" / "}" in the string
    untouched. Safe to run on admin-typed text (see tool_page below) —
    unlike str.format(**url_map), a stray or unmatched brace typed into an
    admin-edited field can never raise KeyError/ValueError here."""
    if not text:
        return text
    pattern = re.compile(r"\{(" + "|".join(re.escape(k) for k in url_map) + r")\}")
    return pattern.sub(lambda m: url_map[m.group(1)], text)


def api_error(e, action="process that request", status=500, category: str = None):
    """Log the full exception + traceback server-side. UserFacingError
    messages pass through; other exceptions are genericized for the client.
    Also records a row in the admin Site Errors panel."""
    if isinstance(e, UserInputError):
        # Expected rejection of what the visitor submitted (e.g. file too big):
        # tell them, but don't raise an error alert or fill the Site Errors panel.
        app.logger.info(f"[api] input rejected while trying to {action}: {e}")
        return jsonify({"error": str(e)}), (400 if int(status or 500) == 500 else status)
    tb = traceback.format_exc()
    app.logger.error(f"[api] failed to {action}: {e}\n{tb}")
    path = ""
    try:
        path = request.path or ""
    except Exception:
        path = ""
    cat = category
    if not cat:
        p = path.lower()
        if "/clone" in p:
            cat = "clone"
        elif "/music" in p:
            cat = "music"
        elif "/tts" in p or "generate" in p:
            cat = "tts"
        elif "/transcribe" in p:
            cat = "transcribe"
        elif "/tools" in p:
            cat = "tools"
        elif "/api/v1" in p:
            cat = "api"
        else:
            cat = "system"
    try:
        plan = ""
        try:
            plan = get_plan() or ("pro" if is_pro() else "free")
        except Exception:
            plan = ""
        msg = str(e) if isinstance(e, UserFacingError) else f"{type(e).__name__}: {e}"
        persistence.append_site_error(
            category=cat,
            action=action,
            message=msg[:400],
            detail=(tb or "")[-2000:],
            path=path,
            status=int(status or 500),
            plan=plan,
        )
    except Exception:
        pass
    if isinstance(e, UserFacingError):
        return jsonify({"error": str(e)}), status
    return jsonify({"error": f"Something went wrong trying to {action}. Please try again."}), status


def log_site_issue(category: str, action: str, message: str, status: int = 0, detail: str = ""):
    """Record non-exception issues (quota hits, rejected jobs) for admin."""
    try:
        path = ""
        try:
            path = request.path or ""
        except Exception:
            path = ""
        plan = ""
        try:
            plan = get_plan() or ("pro" if is_pro() else "free")
        except Exception:
            plan = ""
        persistence.append_site_error(
            category=category or "system",
            action=action,
            message=(message or "")[:400],
            detail=(detail or "")[:1500],
            path=path,
            status=int(status or 0),
            plan=plan,
        )
    except Exception:
        pass


# Single source of truth for the canonical domain — used by the canonical
# <link> tag, sitemap.xml, and robots.txt so they always point at the real
# site regardless of which hostname (www, app.voxcraft.site, etc.) a given
# request actually arrived on. Change here only.
CANONICAL_HOST = "https://voxcraft.site"

# Footer nav data for the SEO landing pages (see seo_landing_page() route
# below) — computed once at import time, not per-request, since
# seo_pages.SEO_PAGES doesn't change during the process's lifetime (admin
# edits land in the DB and get merged in at the next deploy's import, not
# live into this dict). Uses each page's short "eyebrow" field rather than
# its longer h1, since this renders as a compact footer link list.
_SEO_FOOTER_LINKS = [
    {"label": data.get("eyebrow") or slug, "slug": slug}
    for slug, data in seo_pages.SEO_PAGES.items()
]

# Grace-period auto-approvals (manual bank-transfer flow, see pro_requests.py)
# had no automated path back to admin's attention before they silently
# lapsed — this sweep is the fix. Runs independently of anyone opening
# /admin/requests, since that page is exactly what nobody was opening in
# time. Interval is short relative to GRACE_REMINDER_HOURS_BEFORE (12h) and
# MANUAL_GRACE_HOURS (default 72h) so a reminder/lapse notice never sits
# undetected for more than ~20 minutes past when it should have fired.
_grace_reminder_sweep_thread = None


def _start_grace_reminder_sweep_thread():
    global _grace_reminder_sweep_thread
    if _grace_reminder_sweep_thread is not None and _grace_reminder_sweep_thread.is_alive():
        return

    def _sweep_loop():
        while True:
            time.sleep(1200)  # 20 minutes
            try:
                pro_requests.sweep_grace_reminders(site_url=CANONICAL_HOST)
            except Exception:
                pass  # never let the sweeper thread itself crash the process

    _grace_reminder_sweep_thread = threading.Thread(target=_sweep_loop, daemon=True)
    _grace_reminder_sweep_thread.start()


_start_grace_reminder_sweep_thread()


def static_url(filename: str) -> str:
    """Cache-busted static asset URL: appends ?v=<file mtime> instead of a
    hand-typed version number.

    BUG THIS REPLACES: templates hardcoded ?v=2 on style.css/studio.js/
    clone_music.js (and nothing at all on ads.js/main.js/notifications.js/
    tools.js/music.js). clone_music.js was edited again later (character
    counter, language detection) without bumping v=2 -> v=3, so browsers
    that had already cached v=2 kept serving the stale file forever, since
    from the browser's point of view the URL never changed.

    Fix: derive the version from the file's actual last-modified time on
    disk instead of a manually-maintained number. Any edit to the file
    changes its mtime, which changes the query string, which forces a
    refetch -- there is no longer a number to forget to bump. Falls back to
    v=0 if the file can't be stat'd (e.g. missing) so a typo in the
    filename doesn't crash the page.
    """
    static_path = os.path.join(app.static_folder, filename)
    try:
        version = int(os.path.getmtime(static_path))
    except OSError:
        version = 0
    return url_for("static", filename=filename) + f"?v={version}"


app.jinja_env.globals["static_url"] = static_url

# HARDENING: no insecure fallback secret. A hardcoded SECRET_KEY means anyone
# can forge a session cookie — including admin_authed=True, which bypasses
# /admin login entirely. Fail loudly at startup instead of silently running
# with a public, guessable key. Set SECRET_KEY as a real env var on the VPS
# (e.g. `python3 -c "import secrets; print(secrets.token_hex(32))"`).
_secret_key = os.environ.get("SECRET_KEY", "")
if not _secret_key:
    raise RuntimeError(
        "SECRET_KEY environment variable is not set. Refusing to start with "
        "an insecure default — set SECRET_KEY before running the app."
    )
app.secret_key = _secret_key

# MONITORING: optional Sentry error tracking. Same graceful-degradation
# pattern as RESEND_API_KEY elsewhere — completely inert if SENTRY_DSN
# isn't set, so this is safe to deploy before you've actually signed up
# for Sentry. Once you do, every unhandled exception in the app gets a
# full traceback + request context sent there instead of only ever
# existing in a gunicorn log file nobody's watching in real time.
# traces_sample_rate is kept low (10%) since this is a small single-VPS
# app — full tracing on every request isn't needed to catch errors,
# just adds overhead. send_default_pii=False is deliberate: don't want
# customer emails/IPs flowing into a third-party dashboard by default.
_sentry_dsn = os.environ.get("SENTRY_DSN", "").strip()
if _sentry_dsn:
    import sentry_sdk
    from sentry_sdk.integrations.flask import FlaskIntegration
    def _sentry_before_send(event, hint):
        # Visitor-input rejections (file too big, bad option) are expected, not bugs.
        exc_info = (hint or {}).get("exc_info")
        if exc_info and isinstance(exc_info[1], UserInputError):
            return None
        msg = ((event.get("logentry") or {}).get("message") or event.get("message") or "")
        if "input rejected while trying to" in msg:
            return None
        return event

    sentry_sdk.init(dsn=_sentry_dsn, integrations=[FlaskIntegration()],
                     traces_sample_rate=0.1, send_default_pii=False,
                     before_send=_sentry_before_send)

# HARDENING: on the VPS, Flask sits behind Nginx as a reverse proxy. Without
# ProxyFix, Flask doesn't know the original request was HTTPS or came from
# the real client, which breaks secure cookies and url_for(..., _external=True).
# x_for/x_proto/x_host=1 means "trust exactly one hop" — i.e. trust Nginx,
# and only Nginx, to set these headers accurately (Nginx overwrites rather
# than blindly forwards client-supplied values — see deploy notes).
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# HARDENING: cap request body size globally (50 MB) so a single huge upload
# (clone reference audio, tool file uploads) can't exhaust RAM/disk on a
# single-worker VPS process — the same class of bug as the WealthThroughAges
# OOM crash. Nginx should also set client_max_body_size to match (see notes).
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024

# HARDENING: explicit session cookie flags. SECURE requires the app to only
# ever be reached over HTTPS (true once Nginx+certbot is set up) — browsers
# will simply refuse to send the cookie over plain HTTP, which is fine since
# Nginx will redirect http->https anyway.
app.config["SESSION_COOKIE_SECURE"] = True
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# BUG FIX (critical): sessions were never made permanent, so Flask's default
# session cookie had NO explicit expiry at all — a true browser "session"
# cookie, meant to last only until the browser fully closes. On mobile,
# Android (and iOS) routinely kill backgrounded browser tabs/apps to save
# memory/battery — very commonly overnight while the phone charges — which
# clears exactly this kind of cookie. That matches the "Pro resets around
# midnight" symptom far better than anything server-side/date-based, since
# there's no actual date-based reset logic touching license_key anywhere in
# this file. Making sessions permanent with an explicit long lifetime means
# the cookie gets a real expiry date, so it survives the browser/OS clearing
# out non-permanent session-scoped cookies.
app.config["PERMANENT_SESSION_LIFETIME"] = dt.timedelta(days=90)


@app.before_request
def _make_session_permanent():
    session.permanent = True


@app.before_request
def _ensure_csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(32)


@app.before_request
def _csrf_protect():
    """Rejects any POST that doesn't carry a matching csrf_token — closes
    the classic CSRF hole where a malicious page tricks a logged-in admin's
    browser into submitting a hidden form to voxcraft.site. SameSite=Lax on
    the session cookie already blocks most of this on modern browsers, but
    that's a browser behavior we're relying on rather than something the
    app itself enforces — this makes it explicit and doesn't depend on
    every visitor's browser getting SameSite right.

    Scoped to real HTML forms (admin pages, /activate, /upgrade,
    /fs-callback/activate) — NOT /api/* or /webhook/*. The /api/ tool
    endpoints are called via JS fetch(), not a <form>, and adding tokens
    there would mean also updating every JS file that calls them for
    comparatively low value (worst case is someone tricking a visitor into
    submitting an unwanted TTS generation, not an account/data compromise).
    /webhook/* uses its own HMAC signature verification instead, which is
    the correct mechanism for a server-to-server call with no session/
    cookie involved at all."""
    if request.method != "POST":
        return
    exempt_prefixes = ("/webhook/", "/api/")
    if request.path.startswith(exempt_prefixes):
        return
    token = session.get("csrf_token", "")
    submitted = request.form.get("csrf_token", "")
    if not token or not submitted or not hmac.compare_digest(token, submitted):
        # Prefer an HTML-friendly response for browser form posts so the
        # user sees a clear refresh hint instead of a raw JSON blob.
        wants_html = "text/html" in (request.headers.get("Accept") or "")
        msg = "Your session expired or the page was open too long. Please refresh and try again."
        if wants_html and not request.path.startswith("/api/"):
            return msg, 403, {"Content-Type": "text/plain; charset=utf-8"}
        return jsonify({"error": msg}), 403


@app.after_request
def _security_headers(response):
    """Baseline security headers for HTML and other app responses.

    Enforcing Content-Security-Policy is still deferred: AdSense, Plausible,
    Google Fonts, Freemius checkout, and external badge images need a wide
    allowlist. A guessed enforce-mode CSP can silently break ads or checkout.
    Phase 3 ships CSP *Report-Only* so browsers evaluate the policy without
    blocking; tighten to enforce after reviewing console/report data in prod.
    """
    # SAMEORIGIN, not DENY — the site iframes its own /ads/slot/<slot> route
    # for ad units (see templates/partials/ads_global.html and
    # ads_banner.html). DENY would refuse that self-framing too; SAMEORIGIN
    # still blocks the actual clickjacking risk (a third-party site framing
    # VoxCraft) while allowing voxcraft.site to frame its own pages.
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # Safe to set unconditionally — SESSION_COOKIE_SECURE=True above already
    # means the app assumes HTTPS-only; this just tells browsers to enforce
    # that for a year and skip the first insecure-HTTP round-trip on repeat
    # visits. Remove if you ever need to serve plain HTTP anywhere.
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    # Limit powerful browser features not used by the product UI.
    response.headers["Permissions-Policy"] = (
        "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
    )
    # Report-Only CSP — does not block; use browser console / future report-uri
    # to refine before switching to Content-Security-Policy enforce mode.
    response.headers["Content-Security-Policy-Report-Only"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval' "
        "https://pagead2.googlesyndication.com https://www.googletagmanager.com "
        "https://www.google-analytics.com https://www.google.com https://www.gstatic.com "
        "https://plausible.io https://*.freemius.com https://checkout.freemius.com "
        "https://js.stripe.com; "
        "style-src 'self' 'unsafe-inline'; "
        "font-src 'self' data:; "
        "img-src 'self' data: blob: https:; "
        "media-src 'self' blob: data:; "
        "connect-src 'self' https:; "
        "frame-src 'self' https://googleads.g.doubleclick.net "
        "https://tpc.googlesyndication.com https://*.googlesyndication.com "
        "https://*.freemius.com https://checkout.freemius.com https://js.stripe.com; "
        "object-src 'none'; base-uri 'self'; "
        "form-action 'self' https://checkout.freemius.com https://*.freemius.com"
    )
    return response


@app.before_request
def _auto_restore_pro_session():
    """DISABLED for Pro/Pro+ access.

    Pro and Pro+ are strictly bound to a logged-in account email (see
    _license_context). Restoring a license_key into the session from
    device fingerprint/IP alone previously let unpaid browsers show Pro+
    batch limits and gated features without login.

    Free-tier usage continues to use session / IP / fingerprint via
    usage_tracking — that path never depended on this restore.

    Kept as a no-op before_request so call sites and docs that mention
    the name still resolve; do not re-enable silent Pro restore.
    """
    return


# Prefixes deliberately excluded from the visitor counter: static assets
# (not a "visit"), the admin panel itself (so Faisal checking his own
# dashboard doesn't inflate his own traffic numbers), API/webhook calls
# (machine-to-machine, not a page view), and misc crawler/infra paths.
_TRAFFIC_EXCLUDED_PREFIXES = (
    "/static/", "/admin", "/api/", "/webhook/", "/ads/", "/ads.txt",
    "/robots.txt", "/sitemap", "/favicon", "/.well-known/", "/llms.txt",
)

# Substrings matched case-insensitively against User-Agent. Covers crawlers,
# SEO tools, AI scrapers, uptime monitors, and bare HTTP clients.
_BOT_USER_AGENT_MARKERS = (
    "bot", "spider", "crawl", "slurp", "crawler",
    "curl/", "wget", "python-requests", "python-urllib", "go-http-client",
    "java/", "libwww", "httpclient", "okhttp", "scrapy", "aiohttp",
    "headlesschrome", "phantomjs", "selenium", "puppeteer", "playwright",
    "facebookexternalhit", "facebot", "twitterbot", "linkedinbot", "whatsapp",
    "telegrambot", "discordbot", "slackbot", "embedly", "quora link preview",
    "monitor", "pingdom", "uptimerobot", "statuscake", "newrelic", "datadog",
    "ahrefs", "semrush", "mj12bot", "dotbot", "petalbot", "bytespider",
    "yandex", "baidu", "sogou", "exabot", "duckduckbot", "bingpreview",
    "google-inspectiontool", "googleother", "apis-google", "mediapartners-google",
    "gptbot", "chatgpt", "claudebot", "anthropic", "ccbot", "bytespider",
    "amazonbot", "applebot", "ia_archiver", "archive.org", "wayback",
    "preview", "validator", "checker", "scanner", "security",
)


def _looks_like_bot(request) -> bool:
    ua = (request.headers.get("User-Agent") or "").strip().lower()
    if not ua or len(ua) < 12:
        return True
    if any(marker in ua for marker in _BOT_USER_AGENT_MARKERS):
        return True
    # Browsers almost always send Accept-Language; many scanners omit it.
    al = (request.headers.get("Accept-Language") or "").strip()
    accept = (request.headers.get("Accept") or "").strip().lower()
    if not al and accept in ("", "*/*"):
        return True
    return False


@app.before_request
def _track_traffic():
    """Count real human pageviews separately from bots.
    Real → traffic_hits; bots → traffic_bot_hits (admin can compare both).
    GET-only; excluded prefixes; best-effort never blocks the page."""
    if request.method != "GET" or request.path.startswith(_TRAFFIC_EXCLUDED_PREFIXES):
        return
    try:
        ip_hash = usage_tracking.hash_ip(usage_tracking.get_client_ip(request))
        if _looks_like_bot(request):
            persistence.log_bot_visit(ip_hash)
        else:
            persistence.log_visit(ip_hash)
    except Exception:
        pass

# librosa's pitch_shift uses numba, which JIT-compiles on first call —
# ~20s the very first time, milliseconds after. Warming it up here (module
# level, so this runs under gunicorn too, not just `python app.py` directly)
# means the first real Voice Changer user doesn't eat that cost.
#
# BUG FIX: this used to fire in a background thread
# (threading.Thread(target=_warm_up_librosa, daemon=True).start()) so it
# wouldn't block startup. But under --preload, gunicorn's arbiter loads this
# module ONCE in the master process, then fork()s it into both workers —
# and fork() only carries over the state of the thread that CALLS fork(),
# not any other thread that happens to be running at that moment. If the
# arbiter forked while this background thread was still mid-import of
# numpy/librosa, both forked workers inherited numpy in a permanently
# half-initialized state — which surfaced as "partially initialized module
# 'numpy.core.numerictypes' has no attribute 'csingle' (most likely due to
# a circular import)" on every Denoise call in that worker from then on
# (Denoise lazily imports noisereduce, which pulls in numpy — if numpy's
# own state is already broken from the fork race, every subsequent import
# of it fails identically until that worker recycles).
#
# Fixed by calling this SYNCHRONOUSLY instead — it now fully completes in
# the master before gunicorn's arbiter forks, so there's no race window at
# all. Adds ~20s to `systemctl restart voxcraft` (paid once, not per
# worker), which is a fine trade for removing a bug that could silently
# break Denoise for an unpredictable stretch of a worker's lifetime.
def _warm_up_librosa():
    try:
        import numpy as _np
        import librosa as _librosa
        import noisereduce as _nr  # also warm Denoise's dependency, same reasoning
        _librosa.effects.pitch_shift(_np.zeros(2048, dtype=_np.float32), sr=22050, n_steps=1)
        _nr.reduce_noise(y=_np.zeros(4096, dtype=_np.float32), sr=22050)
    except Exception:
        pass  # non-fatal — worst case, the first real request just pays the JIT/import cost instead


_warm_up_librosa()

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "").strip().lower()

# Limits now come from persistence.load_limits() (GitHub-backed, editable in
# /admin/limits) instead of hardcoded constants. Cached briefly so we're not
# hitting the GitHub API on every single request — admin changes take effect
# within LIMITS_CACHE_TTL seconds, not instantly, which is a fine trade-off.
LIMITS_CACHE_TTL = 30
_limits_cache = {"data": None, "ts": 0}


def _emails_equal(a: str, b: str) -> bool:
    """Constant-time email compare. Never raises on different lengths
    (hmac.compare_digest would ValueError and break login for non-admins)."""
    a = (a or "").strip().lower()
    b = (b or "").strip().lower()
    if not a or not b or len(a) != len(b):
        return False
    try:
        return hmac.compare_digest(a, b)
    except Exception:
        return False


def is_site_admin() -> bool:
    """True only when the logged-in *account* email matches ADMIN_EMAIL.

    Admin is no longer a separate /admin/login password gate. Anyone who
    knows /admin but is not signed in as ADMIN_EMAIL is denied. We never
    trust a stale session['admin_authed'] flag alone — the email is
    re-checked every request.
    """
    if not ADMIN_EMAIL:
        return False
    return _emails_equal(session.get("account_email") or "", ADMIN_EMAIL)


def _ensure_admin_account():
    """Ensure ADMIN_EMAIL has a usable account password so the owner can
    log in via the normal /login page.

    - If no account exists and ADMIN_PASSWORD is set → create + set password.
    - If account exists but has no password_hash yet → set ADMIN_PASSWORD.
    - If ADMIN_FORCE_PASSWORD_RESET=1 → always re-apply ADMIN_PASSWORD
      (recovery when you forgot the account password). Unset after use.

    Does not overwrite an existing password unless force-reset is on.
    """
    if not ADMIN_EMAIL:
        return
    if not ADMIN_PASSWORD or len(ADMIN_PASSWORD) < 8:
        return
    user = accounts.find_user(ADMIN_EMAIL)
    force = os.environ.get("ADMIN_FORCE_PASSWORD_RESET", "").strip() in ("1", "true", "yes")
    if user and user.get("password_hash") and not force:
        return
    if not user:
        accounts.find_or_create_user(ADMIN_EMAIL, "Admin")
    accounts.set_password(ADMIN_EMAIL, ADMIN_PASSWORD)
    if force:
        app.logger.warning(
            "ADMIN_FORCE_PASSWORD_RESET applied for %s — unset that env var after login.",
            ADMIN_EMAIL,
        )


def _safe_next_url(candidate: str, *, default: str, allowed_prefix: str = "/") -> str:
    """Open-redirect hardening: only same-origin relative paths."""
    next_url = (candidate or "").strip()
    if (next_url.startswith(allowed_prefix)
            and not next_url.startswith("//")
            and "://" not in next_url
            and "\\" not in next_url
            and not next_url.startswith("/\\")):
        return next_url
    return default


def get_limits() -> dict:
    now = time.time()
    if _limits_cache["data"] is None or (now - _limits_cache["ts"]) > LIMITS_CACHE_TTL:
        _limits_cache["data"] = persistence.load_limits()
        _limits_cache["ts"] = now
    return _limits_cache["data"]


def _effective_license_key() -> str:
    """License key used for Pro/Pro+ quotas and ownership — account-bound only.

    Pro/Pro+ are strictly tied to a logged-in account email. A bare
    session['license_key'] (activate without login, or old device restore)
    does NOT grant a key identity for paid features.

    Order:
      1) Site admin → synthetic marker (no real key required)
      2) Logged-in account → live key via find_key_by_email (must be valid)
      3) Else → "" (free tier; IP/session quotas apply elsewhere)

    Cached on flask.g once per request.
    """
    cached = getattr(g, "effective_license_key", None)
    if cached is not None:
        return "" if cached == "__none__" else cached

    if is_site_admin():
        # Stable per-email id for admin quota buckets if anything keys off this
        email = (session.get("account_email") or "").strip().lower()
        marker = f"admin:{email}" if email else "admin:unknown"
        g.effective_license_key = marker
        return marker

    email = (session.get("account_email") or "").strip().lower()
    if not email:
        g.effective_license_key = "__none__"
        return ""

    acct_key = licensing.find_key_by_email(email) or ""
    if acct_key and licensing.check_vox_license(acct_key).get("valid"):
        g.effective_license_key = acct_key
        return acct_key

    # Optional: session key only counts if it belongs to this account email
    session_key = (session.get("license_key") or "").strip()
    if session_key:
        info = persistence.load_license_keys().get(session_key) or {}
        key_email = (info.get("customer_email") or "").strip().lower()
        if key_email and key_email == email and licensing.check_vox_license(session_key).get("valid"):
            g.effective_license_key = session_key
            return session_key

    g.effective_license_key = "__none__"
    return ""


def _effective_plan(plan: str) -> str:
    """Pro+ is retired while features.PRO_PLUS_ENABLED is off: existing Pro+
    licenses are honoured as plain Pro (same TTS quota, no ads, redub), so
    nobody loses access they paid for. Set PRO_PLUS_ENABLED=1 to restore."""
    if plan == "pro_plus" and not features.PRO_PLUS_ENABLED:
        return "pro"
    return plan


def _license_context() -> dict:
    """Single source of truth for paid plan status (Pro / Pro+).

    POLICY (strict account binding):
      • Pro and Pro+ require a logged-in account (session['account_email']).
      • The account email must own a valid, non-revoked, non-expired license
        (looked up live via licensing.find_key_by_email), OR be the site
        admin (ADMIN_EMAIL → always Pro+).
      • session['license_key'] alone never grants Pro — that blocked the
        "Pro+ batch without login" leak (device cookie / activate-only).
      • Free tier stays anonymous: session + IP + fingerprint via
        usage_tracking; no account required.

    Cached on flask.g once per request.
    """
    cached = getattr(g, "license_ctx", None)
    if cached is not None:
        return cached

    ctx = {"valid": False, "plan": "", "name": ""}

    # Site admin (ADMIN_EMAIL logged in via /login) → always Pro+
    if is_site_admin():
        email = (session.get("account_email") or "").strip().lower()
        user = accounts.find_user(email) if email else {}
        ctx = {
            "valid": True,
            "plan": "pro_plus" if features.PRO_PLUS_ENABLED else "pro",
            "name": (user.get("name") if user else "") or "Admin",
        }
        g.license_ctx = ctx
        return ctx

    # No account login → Free only (ignore any session license_key)
    email = (session.get("account_email") or "").strip().lower()
    if not email:
        g.license_ctx = ctx
        return ctx

    # Account login: resolve license by email (source of truth for paid)
    acct_key = licensing.find_key_by_email(email)
    if acct_key:
        result = licensing.check_vox_license(acct_key)
        if result.get("valid"):
            user = accounts.find_user(email)
            name = (user.get("name") if user else "") or result.get("name") or "Pro User"
            ctx = {
                "valid": True,
                "plan": _effective_plan(result.get("plan", "pro")),
                "name": name,
            }
            g.license_ctx = ctx
            return ctx

    # Session key only if it is registered to this same account email
    session_key = (session.get("license_key") or "").strip()
    if session_key:
        info = persistence.load_license_keys().get(session_key) or {}
        key_email = (info.get("customer_email") or "").strip().lower()
        if key_email and key_email == email:
            result = licensing.check_vox_license(session_key)
            if result.get("valid"):
                user = accounts.find_user(email)
                name = (user.get("name") if user else "") or result.get("name") or "Pro User"
                ctx = {
                    "valid": True,
                    "plan": _effective_plan(result.get("plan", "pro")),
                    "name": name,
                }

    g.license_ctx = ctx
    return ctx


def is_pro() -> bool:
    """True only for a logged-in account with a valid Pro/Pro+ license
    (or site admin). Never true from session cookie / IP alone."""
    return _license_context()["valid"]


def get_plan() -> str:
    """'', 'pro', or 'pro_plus' — '' means not Pro at all. Use this (not
    is_pro() alone) anywhere clone/music access is gated, since a valid
    Pro session doesn't automatically mean Pro+."""
    return _license_context()["plan"]


def get_license_name() -> str:
    """Customer name for the active session's license, or '' if not Pro.
    'Pro User' fallback for keys with no name attached (see
    _license_context() docstring)."""
    return _license_context()["name"]


def has_clone_and_music() -> bool:
    return features.PRO_PLUS_ENABLED and get_plan() == "pro_plus"


def current_roles():
    """Roles for this request (plan + optional admin).

    Admin is derived from is_site_admin() (logged-in account email ==
    ADMIN_EMAIL), not a standalone admin_authed cookie. Session may still
    carry admin_authed as a cache hint after login, but the live email
    check is what grants the role.
    """
    return rbac.roles_for(
        plan=get_plan() or "free",
        is_admin=is_site_admin(),
    )


def can(permission: str) -> bool:
    """True if the current session may perform `permission`."""
    return rbac.roles_grant(current_roles(), permission)


def require_permission(permission: str, *, api: bool = False):
    """Decorator: block the view unless can(permission).
    api=True → JSON 402/403; else redirect to upgrade or normal /login.
    """
    from functools import wraps

    def decorator(view_func):
        @wraps(view_func)
        def wrapper(*args, **kwargs):
            if can(permission):
                return view_func(*args, **kwargs)
            need = rbac.permission_min_role(permission)
            msg = rbac.upgrade_hint(permission)
            if need == rbac.ROLE_ADMIN:
                if api:
                    return jsonify({"error": "Admin access required."}), 403
                # Not signed in as ADMIN_EMAIL — send to normal site login.
                # If already logged in as someone else, still send to login
                # with next=/admin so they can switch accounts.
                return redirect(url_for("account_login", next=request.path))
            if api or request.path.startswith("/api/"):
                return jsonify({"error": msg, "required": need}), 402
            # HTML: send them to pricing/upgrade
            if need == rbac.ROLE_PRO_PLUS and features.PRO_PLUS_ENABLED:
                return redirect(url_for("upgrade", plan="pro_plus"))
            return redirect(url_for("upgrade", plan="pro"))
        return wrapper
    return decorator


def require_role(*roles: str, api: bool = False):
    """Decorator: require at least one of the named roles."""
    from functools import wraps
    wanted = set(roles)

    def decorator(view_func):
        @wraps(view_func)
        def wrapper(*args, **kwargs):
            have = current_roles()
            if have & wanted:
                return view_func(*args, **kwargs)
            if rbac.ROLE_ADMIN in wanted:
                if api:
                    return jsonify({"error": "Admin access required."}), 403
                return redirect(url_for("account_login", next=request.path))
            msg = "Your plan does not include this feature."
            if api or request.path.startswith("/api/"):
                return jsonify({"error": msg}), 402
            return redirect(url_for("upgrade"))
        return wrapper
    return decorator


def admin_required(view_func):
    """Back-compat: same as require_permission('admin.access').

    Only the account whose email equals ADMIN_EMAIL can pass. Visiting
    /admin while logged out or as any other user never grants access.
    """
    return require_permission("admin.access")(view_func)


def _account_user_context():
    """Builds the small dict base.html's nav/footer actually expects
    (account_user_ctx.email/name/avatar_url/initial/plan) for the avatar +
    plan-badge display. This was the missing piece — account_email_ctx
    (just the raw email string) was already being injected below, but
    nothing ever built account_user_ctx itself, so the nav's
    {% if account_user_ctx and account_user_ctx.email %} check was always
    false and it fell through to the logged-out Log in/Get Pro links
    regardless of session state. Cached on g so it only does its lookup
    once per request no matter how many times a template touches it.

    Plan comes from get_plan() (-> _license_context()) rather than its own
    separate licensing.find_key_by_email() call — that function already
    resolves the account's live license as part of fixing is_pro()/can()
    for account-only logins, so doing it again here would just be a second
    redundant lookup per request that could in principle disagree with
    what actually gates the site (e.g. a directly-activated session
    license_key taking priority there but not here)."""
    if "account_user_ctx" in g:
        return g.account_user_ctx
    email = session.get("account_email", "")
    if not email:
        g.account_user_ctx = None
        return None
    user = accounts.find_user(email)
    if not user:
        g.account_user_ctx = None
        return None
    plan = get_plan() or "free"
    name = (user.get("name") or "Customer").strip() or "Customer"
    first_char = (name[:1] or email[:1] or "?").upper()
    ctx = {
        "email": user.get("email") or email,
        "name": name,
        "avatar_url": user.get("avatar_url") or "",
        "initial": first_char,
        "plan": plan,
    }
    g.account_user_ctx = ctx
    return ctx


@app.context_processor
def inject_globals():
    # Canonical URL, one rule for the whole site: the current path, absolute,
    # with the query string dropped. This alone resolves the two duplicate-
    # content pairs currently on the site — /blog?tag=X (every tag chip on
    # every post links here) and /upgrade?plan=pro vs ?plan=pro_plus (linked
    # from pricing/landing CTAs) — without needing a per-route override,
    # since both should canonicalize to their bare path anyway. Any future
    # page can override this explicitly by passing canonical_url into its
    # own render_template() call if it ever needs to point elsewhere.
    canonical_url = CANONICAL_HOST + request.path
    return {
        "is_pro_ctx": is_pro(),
        "upload_limit_mb": audio_tools.MAX_UPLOAD_MB_PRO if is_pro() else audio_tools.MAX_UPLOAD_MB,
        "upload_free_mb": audio_tools.MAX_UPLOAD_MB,
        "upload_pro_mb": audio_tools.MAX_UPLOAD_MB_PRO,
        "plan_ctx": get_plan() or "free",
        "license_name_ctx": get_license_name(),
        "has_clone_music_ctx": has_clone_and_music(),
        # Feature switches (see features.py) — templates use these to show
        # "coming soon" banners instead of the Pro+ upsell.
        "pro_plus_enabled": features.PRO_PLUS_ENABLED,
        "voice_clone_enabled": features.VOICE_CLONE_ENABLED,
        "redub_whisper_enabled": features.REDUB_WHISPER_ENABLED,
        "roles_ctx": list(current_roles()),
        "can": can,
        "account_email_ctx": session.get("account_email", ""),
        "account_user_ctx": _account_user_context(),
        "is_admin_ctx": is_site_admin(),
        "canonical_url": canonical_url,
        "canonical_host": CANONICAL_HOST,
        "google_site_verification_code": os.environ.get("GOOGLE_SITE_VERIFICATION", ""),
        "adsense_publisher_id": os.environ.get("ADSENSE_PUBLISHER_ID", ""),
        "plausible_domain": os.environ.get("PLAUSIBLE_DOMAIN", ""),
        "ga4_measurement_id": os.environ.get("GA4_MEASUREMENT_ID", ""),
        # Popunder is OFF by default — deliberately paused while AdSense
        # reviews the site (popunders are on Google/Coalition for Better Ads'
        # disallowed list; running one during review risks rejection). Set
        # ENABLE_POPUNDER=1 in Render's env vars to switch it back on after
        # approval — no code change or redeploy needed beyond the env var.
        "enable_popunder_ctx": os.environ.get("ENABLE_POPUNDER", "") == "1",
        # Interstitials are disabled by default while preparing/reviewing the site for AdSense.
        # Re-enable only after approval with ENABLE_INTERSTITIAL=1.
        "enable_interstitial_ctx": os.environ.get("ENABLE_INTERSTITIAL", "") == "1",
        "csrf_token": session.get("csrf_token", ""),
        "voice_count_ctx": total_voice_count(),
        "language_count_ctx": total_language_count(),
        "seo_footer_links_ctx": _SEO_FOOTER_LINKS,
    }


def _today() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d")


def _this_month() -> str:
    return dt.datetime.now().strftime("%Y-%m")


def _under_limit(counter_key: str, limit: int) -> bool:
    """Read-only check — does NOT increment. Use this before doing the actual
    work, then call _bump_counter only if it succeeds.
    Backed by usage_tracking.py's combined IP+fingerprint store — see that
    module's docstring for why this replaced pure session-cookie tracking
    (which any free user could reset via private browsing or a different
    browser, no code exploit needed, just normal browser features)."""
    if is_pro():
        return True
    return usage_tracking.get_daily_counter(request, counter_key) < limit


def _bump_counter(counter_key: str):
    """Only call this AFTER the operation actually succeeds."""
    if is_pro():
        return
    usage_tracking.bump_daily_counter(request, counter_key)


def _check_and_bump(counter_key: str, limit: int) -> bool:
    """Atomic: True if under limit (and increments), False if limit hit.

    Single SQLite transaction so parallel free requests cannot all pass a
    read-only check and then overshoot the daily cap.
    """
    if is_pro():
        return True
    return usage_tracking.try_bump_daily_counter(request, counter_key, limit)


def _monthly_chars_used() -> int:
    return usage_tracking.get_monthly_chars(request)


def _would_exceed_monthly_quota(char_count: int, monthly_quota: int) -> bool:
    """Read-only check — does NOT bump the counter. Used before generating,
    so a failed generation (e.g. TTS engine error) never consumes quota."""
    if is_pro():
        return False
    return _monthly_chars_used() + char_count > monthly_quota


def _bump_monthly_chars(char_count: int):
    """Only call this AFTER a generation actually succeeds."""
    if is_pro():
        return
    usage_tracking.bump_monthly_chars(request, char_count)


# ---- Pro/Pro+ monthly TTS character quota (license-keyed) ----
# The two helpers above are free-tier-only (IP+fingerprint keyed, bypassed
# entirely for is_pro()). This is the Pro/Pro+ equivalent: a monthly
# character quota keyed on the license itself, replacing the previous
# "no tracking at all for Pro" behavior. Mirrors the clone/music
# license-keyed counters below (get_license_daily_counter et al.).
def _tts_monthly_quota_for_plan() -> int:
    plan = get_plan()
    lim = get_limits()
    if plan == "pro_plus":
        return int(lim.get("TTS_CHAR_MONTHLY_LIMIT_PRO_PLUS") or TTS_CHAR_MONTHLY_LIMIT_PRO_PLUS)
    if plan == "pro":
        return int(lim.get("TTS_CHAR_MONTHLY_LIMIT_PRO") or TTS_CHAR_MONTHLY_LIMIT_PRO)
    return 0


def _would_exceed_pro_tts_quota(char_count: int) -> bool:
    """Read-only check — does NOT bump. Free-tier quota is handled
    separately by _would_exceed_monthly_quota(); this only applies to a
    Pro/Pro+ session with an active license_key."""
    license_key = _effective_license_key()
    if not license_key or not is_pro():
        return False
    quota = _tts_monthly_quota_for_plan()
    if quota <= 0:
        return False
    used = usage_tracking.get_license_monthly_counter(license_key, "tts_chars")
    return used + char_count > quota


def _bump_pro_tts_chars(char_count: int):
    """Only call this AFTER a generation actually succeeds."""
    license_key = _effective_license_key()
    if not license_key or not is_pro():
        return
    usage_tracking.bump_license_monthly_counter(license_key, "tts_chars", char_count)


@app.route("/healthz")
def healthz():
    """For UptimeRobot (or any external uptime monitor) to ping — checks
    that the DB is actually reachable, not just that the Flask process is
    alive. A process can be running and still serving 500s on every real
    page if the SQLite file got corrupted/locked/deleted; pinging '/'
    wouldn't necessarily catch that the way a real DB round-trip does."""
    try:
        persistence.load_limits()
        return jsonify({"status": "ok"}), 200
    except Exception as e:
        return jsonify({"status": "error", "detail": str(e)}), 503


@app.route("/")
def landing():
    # Curated, real subset for the homepage voice library — South Asian
    # languages featured prominently per the differentiation strategy.
    # audio_slug matches the predictable /static/audio/previews/<slug>.mp3
    # naming convention the preview player (main.js initVoicePreviews)
    # expects — missing files degrade gracefully rather than erroring.
    featured_voices = [
        {"name": "Uzma", "gender": "Female", "language": "Urdu", "voice_id": "ur-PK-UzmaNeural"},
        {"name": "Asad", "gender": "Male", "language": "Urdu", "voice_id": "ur-PK-AsadNeural"},
        {"name": "Swara", "gender": "Female", "language": "Hindi", "voice_id": "hi-IN-SwaraNeural"},
        {"name": "Tanishaa", "gender": "Female", "language": "Bengali", "voice_id": "bn-IN-TanishaaNeural"},
        {"name": "Vaani", "gender": "Female", "language": "Punjabi", "voice_id": "pa-IN-VaaniNeural"},
        {"name": "Pallavi", "gender": "Female", "language": "Tamil", "voice_id": "ta-IN-PallaviNeural"},
        {"name": "Shruti", "gender": "Female", "language": "Telugu", "voice_id": "te-IN-ShrutiNeural"},
        {"name": "Jenny", "gender": "Female", "language": "US English", "voice_id": "en-US-JennyNeural"},
        {"name": "Ryan", "gender": "Male", "language": "UK English", "voice_id": "en-GB-RyanNeural"},
        {"name": "Zariyah", "gender": "Female", "language": "Arabic", "voice_id": "ar-SA-ZariyahNeural"},
        {"name": "Henri", "gender": "Male", "language": "French", "voice_id": "fr-FR-HenriNeural"},
        {"name": "Xiaoxiao", "gender": "Female", "language": "Chinese (Mandarin)", "voice_id": "zh-CN-XiaoxiaoNeural"},
    ]
    for v in featured_voices:
        v["audio_slug"] = v["voice_id"].lower()

    all_posts = persistence.load_blogs()
    recent_posts = [p for p in all_posts if _blog_is_public(p)][:3]
    for _rp in recent_posts:
        _rp["_slug"] = _blog_slug(_rp)

    # Keep marketing numbers in sync with voices.py (single source of truth).
    voice_count = sum(len(v) for v in VOICES.values())
    language_count = len(VOICES)

    # Real prices only, for the SoftwareApplication JSON-LD below — pulled
    # from the same admin-editable limits pricing.html itself uses, so
    # schema can never drift out of sync with what's actually charged.
    # Deliberately NOT adding aggregateRating: no verified review data
    # exists yet, and a fabricated rating is exactly the kind of structured
    # -data spam Google penalizes. Add it later only from a real source
    # (e.g. verified Product Hunt/G2 reviews), never a made-up number.
    _limits = persistence.load_limits()
    def _price_num(label, fallback):
        return re.sub(r"[^\d.]", "", str(label or fallback)) or "0"
    software_schema_offers = [
        {"name": "Free", "price": _price_num(_limits.get("FREE_PRICE_LABEL"), "$0")},
        {"name": "Pro", "price": _price_num(_limits.get("PRO_PRICE_USD_LABEL"), "$3")},
    ]
    if features.PRO_PLUS_ENABLED:
        software_schema_offers.append(
            {"name": "Pro+", "price": _price_num(_limits.get("PRO_PLUS_PRICE_USD_LABEL"), "$6")})

    return render_template(
        "landing.html",
        featured_voices=featured_voices,
        recent_posts=recent_posts,
        voice_count=voice_count,
        language_count=language_count,
        software_schema_offers=software_schema_offers,
    )


@app.route("/voices")
def voices_page():
    """Full voice catalogue — filterable by language. Replaces the old
    redirect to landing#voices so the page is indexable and useful on its own.

    Redesign note (2026-09): the old page rendered a bare golden "▶ Tap to
    preview" button on every one of the 133 voice cards, but only 3 preview
    mp3s actually exist on disk (static/audio/previews/). The other ~130
    looked identically interactive and only revealed they were dead after a
    tap (main.js's error handler disables them and shows "Preview coming
    soon", but only post-click). Now each card only gets the real play
    button if a preview file for it actually exists; every other card gets
    an honest "Try in Studio" link instead, deep-linking into
    /studio?lang=&voice= so it's functional on click.
    Stock neural voices are available on free (usage limits still apply);
    Pro/Pro+ unlock higher quotas and cloning/music — not a smaller voice list.
    """
    import os as _os
    preview_dir = _os.path.join(app.static_folder, "audio", "previews")
    try:
        available_previews = {
            f[:-4].lower() for f in _os.listdir(preview_dir) if f.lower().endswith(".mp3")
        }
    except OSError:
        available_previews = set()

    all_voices = []
    for lang, voices in VOICES.items():
        for name, voice_id in voices.items():
            parts = name.split(" — ")
            display = parts[0].strip()
            gender = parts[1].strip() if len(parts) > 1 else ""
            all_voices.append({
                "name": display,
                "gender": gender,
                "language": lang,
                "voice_id": voice_id,
                "audio_slug": voice_id.lower(),
                "has_preview": voice_id.lower() in available_previews,
                # Full catalogue is free-tier eligible; limits are chars/day/month only.
                "is_pro_only": False,
            })
    languages = list(VOICES.keys())
    voice_count = len(all_voices)
    language_count = len(languages)
    return render_template(
        "voices.html",
        all_voices=all_voices,
        languages=languages,
        voice_count=voice_count,
        language_count=language_count,
    )


def usage_summary() -> dict:
    """Surfaces the SAME counters that _under_limit / _monthly_chars_used
    actually enforce — now backed by usage_tracking.py's combined
    IP+fingerprint store, so what's displayed always matches what's
    enforced (this used to read session values while enforcement quietly
    ran on something else entirely — see usage_tracking.py's docstring for
    the full history). Limits themselves come from get_limits() (editable
    in /admin/limits)."""
    lim = get_limits()
    return {
        "singles": {"used": usage_tracking.get_daily_counter(request, "usage_singles"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "chars_monthly": {"used": _monthly_chars_used(), "limit": lim["FREE_MONTHLY_CHAR_QUOTA"]},
        "batches": {"used": usage_tracking.get_daily_counter(request, "usage_batches"), "limit": lim["FREE_BATCH_LIMIT"]},
        "previews": {"used": usage_tracking.get_daily_counter(request, "usage_previews"), "limit": lim["FREE_PREVIEW_LIMIT"]},
        "transcribe": {"used": usage_tracking.get_daily_counter(request, "usage_transcribe"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "convert": {"used": usage_tracking.get_daily_counter(request, "usage_convert"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "compress": {"used": usage_tracking.get_daily_counter(request, "usage_compress"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "decompress": {"used": usage_tracking.get_daily_counter(request, "usage_decompress"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "merge": {"used": usage_tracking.get_daily_counter(request, "usage_merge"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "cutter": {"used": usage_tracking.get_daily_counter(request, "usage_cutter"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "denoise": {"used": usage_tracking.get_daily_counter(request, "usage_denoise"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "voicechange": {"used": usage_tracking.get_daily_counter(request, "usage_voicechange"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "videoxtract": {"used": usage_tracking.get_daily_counter(request, "usage_videoxtract"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "normalize": {"used": usage_tracking.get_daily_counter(request, "usage_normalize"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "volume": {"used": usage_tracking.get_daily_counter(request, "usage_volume"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "speed": {"used": usage_tracking.get_daily_counter(request, "usage_speed"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "fade": {"used": usage_tracking.get_daily_counter(request, "usage_fade"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "split": {"used": usage_tracking.get_daily_counter(request, "usage_split"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "reverse": {"used": usage_tracking.get_daily_counter(request, "usage_reverse"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "mono": {"used": usage_tracking.get_daily_counter(request, "usage_mono"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "loop": {"used": usage_tracking.get_daily_counter(request, "usage_loop"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "eq": {"used": usage_tracking.get_daily_counter(request, "usage_eq"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "autotune": {"used": usage_tracking.get_daily_counter(request, "usage_autotune"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "mixer": {"used": usage_tracking.get_daily_counter(request, "usage_mixer"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "layers": {"used": usage_tracking.get_daily_counter(request, "usage_layers"), "limit": lim["FREE_DAILY_ACTIONS"]},
        "bpm": {"used": usage_tracking.get_daily_counter(request, "usage_bpm"), "limit": lim["FREE_DAILY_ACTIONS"]},
    }


def pro_usage_summary(license_key: str, plan: str) -> dict:
    """Pro/Pro+ equivalent of usage_summary() above — license-keyed monthly
    quotas instead of IP+fingerprint daily ones. Returns {} for a falsy
    license_key/plan (e.g. an expired or missing license) so callers can
    just check truthiness rather than plan-branching themselves. Used by
    /account today for the raw numbers; the UI/UX pass will turn this into
    the actual usage-bar display."""
    if not license_key or plan not in ("pro", "pro_plus"):
        return {}
    lim = get_limits()
    tts_cap = int(lim.get("TTS_CHAR_MONTHLY_LIMIT_PRO_PLUS") or TTS_CHAR_MONTHLY_LIMIT_PRO_PLUS) if plan == "pro_plus" else int(lim.get("TTS_CHAR_MONTHLY_LIMIT_PRO") or TTS_CHAR_MONTHLY_LIMIT_PRO)
    out = {
        "tts_chars": {
            "used": usage_tracking.get_license_monthly_counter(license_key, "tts_chars"),
            "limit": tts_cap,
        },
    }
    if plan == "pro_plus":
        out["clone_gen"] = {
            "used": usage_tracking.get_license_monthly_counter(license_key, "clone_gen"),
            "limit": int(lim.get("CLONE_MONTHLY_LIMIT") or CLONE_MONTHLY_LIMIT),
        }
        out["music_gen"] = {
            "used": usage_tracking.get_license_monthly_counter(license_key, "music_gen"),
            "limit": int(lim.get("MUSIC_MONTHLY_LIMIT") or MUSIC_MONTHLY_LIMIT),
        }
    return out


@app.route("/studio")
def studio():
    lim = get_limits()
    # Full catalogue for free and Pro. Free is limited by chars/day/month
    # (admin limits), not by hiding half the voices/languages.
    active_voices = VOICES
    # BUG FIX: this always passed the FREE tier's batch line cap to the
    # template, even for Pro/Pro+ sessions — so the Batch tab displayed
    # "up to 20 lines" (or whatever FREE_BATCH_MAX_LINES is set to) for
    # paying customers too, even though actual enforcement at generation
    # time (line ~1332) already correctly used PRO_BATCH_MAX for them.
    # Cosmetic-only bug, but confusing: the UI looked capped when it wasn't.
    batch_max = lim["PRO_BATCH_MAX"] if is_pro() else lim["FREE_BATCH_MAX_LINES"]
    # Pro/Pro+ monthly usage for the Studio strip (same source as /account).
    plan_usage = {}
    if is_pro():
        lk = _effective_license_key()
        plan_usage = pro_usage_summary(lk, get_plan())
    # Ordered list: primary languages first, then the rest (keeps dropdown scannable)
    lang_order = [l for l in ordered_languages() if l in active_voices]
    # Flat list for clone "Use a Studio voice" picker (Pro+ sees full catalogue)
    studio_voice_options = []
    for lang in lang_order:
        for name, vid in (active_voices.get(lang) or {}).items():
            studio_voice_options.append({
                "voice_id": vid,
                "name": name,
                "language": lang,
                "label": f"{name} · {language_label(lang) if callable(language_label) else lang}",
            })
    return render_template(
        "studio.html",
        voices=active_voices,
        language_order=lang_order,
        language_flags=LANGUAGE_FLAGS,
        language_label=language_label,
        pro=is_pro(),
        free_char_limit=lim["FREE_CHAR_LIMIT"],
        batch_max=batch_max,
        monthly_char_quota=lim["FREE_MONTHLY_CHAR_QUOTA"],
        daily_actions=lim["FREE_DAILY_ACTIONS"],
        batch_limit=lim["FREE_BATCH_LIMIT"],
        usage=usage_summary(),
        clone_char_limit=CLONE_CHAR_LIMIT,
        plan_usage=plan_usage,
        studio_voice_options=studio_voice_options,
    )


@app.route("/voice-cloning")
def voice_cloning():
    """Dedicated, indexable page for AI voice cloning — previously only
    reachable as one tab inside /studio (gated behind Pro+, with almost no
    surrounding written content). Reuses the exact same widget partial as
    the Clone tab on /studio (partials/tool_widgets/voiceclone.html) and
    the same clone_music.js — no duplicated cloning logic, just a second,
    content-rich entry point aimed at people searching for voice cloning
    specifically rather than the Studio as a whole."""
    active_voices = VOICES
    lang_order = [l for l in ordered_languages() if l in active_voices]
    studio_voice_options = []
    for lang in lang_order:
        for name, vid in (active_voices.get(lang) or {}).items():
            studio_voice_options.append({
                "voice_id": vid,
                "name": name,
                "language": lang,
                "label": f"{name} · {lang}",
            })
    return render_template(
        "voice_cloning.html",
        clone_char_limit=CLONE_CHAR_LIMIT,
        studio_voice_options=studio_voice_options,
    )


@app.route("/video-redub")
def video_redub():
    """Dedicated page for audio-only video redub (Pro). Same widget as the
    /tools/video-audio-redub tool page, with full marketing content and
    Studio-style voice picker."""
    active_voices = VOICES
    lang_order = [l for l in ordered_languages() if l in active_voices]
    return render_template(
        "redub.html",
        voices=active_voices,
        language_order=lang_order,
        language_flags=LANGUAGE_FLAGS,
    )


@app.route("/pricing")
def pricing():
    limits = persistence.load_limits()
    _voice_count = sum(len(v) for v in VOICES.values())
    _lang_count = len(VOICES)
    free_features = [f.strip() for f in (limits.get("FREE_FEATURES") or "").split("|") if f.strip()] or [
        f"{limits['FREE_DAILY_ACTIONS']} generations/day",
        f"{limits['FREE_CHAR_LIMIT']:,} chars/generation",
        f"All {_voice_count}+ voices · {_lang_count} languages",
        f"Audio tool uploads up to {audio_tools.MAX_UPLOAD_MB}MB",
        "Ads supported",
    ]
    _tts_pro = int(limits.get("TTS_CHAR_MONTHLY_LIMIT_PRO") or TTS_CHAR_MONTHLY_LIMIT_PRO)
    _tts_pp = int(limits.get("TTS_CHAR_MONTHLY_LIMIT_PRO_PLUS") or TTS_CHAR_MONTHLY_LIMIT_PRO_PLUS)
    _clone_mo = int(limits.get("CLONE_MONTHLY_LIMIT") or CLONE_MONTHLY_LIMIT)
    _music_mo = int(limits.get("MUSIC_MONTHLY_LIMIT") or MUSIC_MONTHLY_LIMIT)
    pro_features = [f.strip() for f in (limits.get("PRO_FEATURES") or "").split("|") if f.strip()] or [
        f"{_tts_pro:,} TTS characters/month",
        "All voices, all languages",
        "No ads",
        f"Batch up to {limits['PRO_BATCH_MAX']} lines",
        "Unlimited audio tools",
        f"Audio tool uploads up to {audio_tools.MAX_UPLOAD_MB_PRO}MB",
        "Video audio redub (translate + re-voice)",
    ]
    pro_plus_features = [f.strip() for f in (limits.get("PRO_PLUS_FEATURES") or "").split("|") if f.strip()] or [
        f"{_tts_pp:,} TTS characters/month",
        f"{_clone_mo} voice clone generations/month",
        f"{_music_mo} AI music tracks/month",
        "All voices, all languages",
        "No ads",
        f"Batch up to {limits['PRO_BATCH_MAX']} lines",
        "Unlimited audio tools",
        f"Audio tool uploads up to {audio_tools.MAX_UPLOAD_MB_PRO}MB",
        "Video audio redub (translate + re-voice)",
    ]

    # BUG FIX: "Current plan" was hardcoded onto the Free tier's card
    # regardless of the visitor's actual plan — so a Pro or Pro+ customer
    # would see Free marked as their current plan (confusing/wrong), while
    # their real plan showed the normal "Get Pro"/"Get Pro+" buy button as
    # if they weren't subscribed at all. Now it's driven by the session's
    # actual plan.
    current_plan = get_plan() or "free"
    # Annual display = 10× monthly (2 months free). PKR annual from PRO_PRICE_PKR * 10.
    pro_pkr = int(limits.get("PRO_PRICE_PKR", 840) or 840)
    pro_plus_pkr = int(limits.get("PRO_PLUS_PRICE_PKR", 1680) or 1680)
    plans = [
        {"id": "free", "name": "Free", "price": limits.get("FREE_PRICE_LABEL", "$0"), "period": "forever",
         "pkr": None, "price_annual": None, "pkr_annual": None,
         "limits": free_features,
         "cta": "Current plan" if current_plan == "free" else "Downgrade automatically at renewal",
         "cta_url": None},
        {"id": "pro", "name": "Pro", "price": limits.get("PRO_PRICE_USD_LABEL", "$3"), "period": "/month",
         "price_annual": limits.get("PRO_PRICE_ANNUAL_USD_LABEL", "$30"),
         "pkr": limits.get("PRO_PRICE_LABEL", "840 PKR"),
         "pkr_annual": f"{pro_pkr * 10} PKR",
         "limits": pro_features,
         "cta": "Current plan" if current_plan == "pro" else "Get Pro",
         "cta_url": None if current_plan == "pro" else url_for("upgrade", plan="pro")},
        {"id": "pro_plus", "name": "Pro+", "price": limits.get("PRO_PLUS_PRICE_USD_LABEL", "$6"), "period": "/month",
         "price_annual": limits.get("PRO_PLUS_PRICE_ANNUAL_USD_LABEL", "$60"),
         "pkr": limits.get("PRO_PLUS_PRICE_LABEL", "1680 PKR"),
         "pkr_annual": f"{pro_plus_pkr * 10} PKR",
         "limits": pro_plus_features, "featured": True,
         "cta": "Current plan" if current_plan == "pro_plus" else "Get Pro+",
         "cta_url": None if current_plan == "pro_plus" else url_for("upgrade", plan="pro_plus")},
    ]
    if not features.PRO_PLUS_ENABLED:
        # Pro+ retired for now (monthly AND annual) — code kept, card hidden.
        plans = [p for p in plans if p["id"] != "pro_plus"]
        for _p in plans:
            if _p["id"] == "pro":
                _p["featured"] = True  # Pro is now the headline plan
    compare = {
        "free_tts": f"{limits.get('FREE_DAILY_ACTIONS', 10)} gens/day · {int(limits.get('FREE_CHAR_LIMIT', 5000)):,} chars",
        "pro_tts": f"{_tts_pro:,} chars/mo",
        "pro_plus_tts": f"{_tts_pp:,} chars/mo",
        "free_tools": f"{limits.get('FREE_DAILY_ACTIONS', 10)} actions/day",
        "free_upload": f"{audio_tools.MAX_UPLOAD_MB}MB per file",
        "pro_upload": f"{audio_tools.MAX_UPLOAD_MB_PRO}MB per file",
        "clone_mo": f"{_clone_mo} gens/mo",
        "music_mo": f"{_music_mo} tracks/mo",
        "redub": "Video audio redub",
    }
    # Pricing structured data previously only existed on the homepage
    # (landing.html) — the page actually named /pricing, which is the one a
    # comparison shopper or an AI shopping assistant is most likely to land
    # on directly, had zero SoftwareApplication/Offer schema of its own.
    # Reuses the same plans list the page itself renders, so schema can
    # never drift out of sync with the real, admin-editable prices — same
    # principle as the landing page's offers, not a separate source of truth.
    software_schema_offers = [
        {"name": p["name"], "price": re.sub(r"[^\d.]", "", str(p["price"])) or "0"}
        for p in plans
    ]
    return render_template("pricing.html", plans=plans, compare=compare,
                            software_schema_offers=software_schema_offers)


def _developers_ctx(lim):
    """Shared context for /developers and /developers/signup (GET-error and
    POST-success/error re-renders) — was three separate copies of this same
    dict that had already drifted out of sync once (Starter/Pro annual
    price labels only existed in one of the three). One function means
    they can't drift again."""
    return dict(
        api_max_chars=API_MAX_CHARS_PER_REQUEST,
        api_free_quota=lim.get("API_FREE_QUOTA", 10000),
        api_starter_quota=lim.get("API_STARTER_QUOTA", 200000),
        api_starter_price=lim.get("API_STARTER_PRICE_USD_LABEL", "$9"),
        api_starter_price_annual=lim.get("API_STARTER_PRICE_ANNUAL_USD_LABEL", "$90"),
        checkout_url_api_starter=lim.get("CHECKOUT_URL_API_STARTER") or None,
        api_pro_quota=lim.get("API_PRO_QUOTA", 1000000),
        api_pro_price=lim.get("API_PRO_PRICE_USD_LABEL", "$29"),
        api_pro_price_annual=lim.get("API_PRO_PRICE_ANNUAL_USD_LABEL", "$290"),
        checkout_url_api_pro=lim.get("CHECKOUT_URL_API_PRO") or None,
    )


@app.route("/developers")
def developers():
    """Public marketing/landing page for the API product, now fully
    self-serve on both ends: Free signs up instantly on this page (see
    developers_signup below), Starter/Pro send the customer to their own
    Freemius checkout link and the key is auto-issued the moment payment
    succeeds (see fs_callback_api + the freemius webhook) — no admin step
    in either path anymore. /admin/api-keys still exists for manual
    issuance/overrides, it's just no longer required for a customer to get
    a key."""
    lim = persistence.load_limits()
    ctx = _developers_ctx(lim)
    # Mark which API plan the signed-in account already holds (if any).
    ctx["current_api_plan"] = _current_api_plan_for_session()
    return render_template("developers.html", **ctx)


def _current_api_plan_for_session() -> str:
    """Return api_free / api_starter / api_pro for the logged-in account email, or ''."""
    email = (session.get("account_email") or "").strip().lower()
    if not email:
        return ""
    try:
        keys = [k for k in persistence.load_api_keys()
                if (k.get("customer_email") or "").strip().lower() == email and k.get("active", True)]
    except Exception:
        return ""
    if not keys:
        return ""
    # Prefer highest tier if multiple keys exist
    rank = {"api_pro": 3, "api_starter": 2, "api_free": 1}
    keys.sort(key=lambda k: rank.get((k.get("plan") or "").lower(), 0), reverse=True)
    return (keys[0].get("plan") or "").lower()


@app.route("/developers/signup", methods=["POST"])
def developers_signup():
    """Free-tier self-serve signup — the only step in the whole API flow
    that still needs no payment at all. Instant key, emailed immediately,
    shown once inline on this page as a fallback if the email doesn't
    land. Deduped by email so re-submitting the form (or a curious repeat
    visitor) doesn't mint a fresh free-quota key every time — the existing
    one just isn't shown again, since the raw key can't be retrieved once
    it's hashed."""
    name = (request.form.get("customer_name") or "").strip()
    email = (request.form.get("customer_email") or "").strip()
    lim = persistence.load_limits()
    quota = int(lim.get("API_FREE_QUOTA", 10000))

    if not name or not email or "@" not in email:
        ctx = _developers_ctx(lim)
        ctx["current_api_plan"] = _current_api_plan_for_session()
        return render_template("developers.html", **ctx, signup_error="Enter a name and a valid email.")

    existing = api_keys.find_key_by_email(email, plan="api_free")
    if existing:
        signup_result = {"already_had_key": True, "customer_email": email}
    else:
        result = api_keys.create_api_key(name, email, "api_free", quota)
        notifications.send_api_key_email(email, name, result["raw_key"], "api_free", quota)
        signup_result = {"already_had_key": False, "raw_key": result["raw_key"], "customer_email": email}

    ctx = _developers_ctx(lim)
    ctx["current_api_plan"] = _current_api_plan_for_session()
    return render_template("developers.html", **ctx, signup_result=signup_result)


# ---------------------------------------------------------------------------
# Licensing: activate a key, submit a manual pro request
# ---------------------------------------------------------------------------
@app.route("/activate", methods=["GET", "POST"])
def activate():
    """Bind a license key to a device record, but Pro/Pro+ access only
    applies after the customer is logged into the account that owns the
    key (customer_email on the key must match session account_email).
    """
    if request.method == "GET":
        return render_template(
            "activate.html",
            needs_login=not bool(session.get("account_email")),
            logged_in=bool(session.get("account_email")),
        )
    key = (request.form.get("license_key") or "").strip()
    if not key:
        return render_template("activate.html", error="Enter a license key.",
                               needs_login=not bool(session.get("account_email")),
                               logged_in=bool(session.get("account_email")))

    # Prefer login first so we can stamp customer_email on the key
    account_email = (session.get("account_email") or "").strip().lower()
    if not account_email:
        # Still validate the key so we don't send people on a wild goose chase,
        # but do not grant Pro via session alone.
        result = licensing.activate_any_license(key, request)
        if result.get("valid"):
            internal = result.get("internal_key", key)
            session["license_key"] = internal
            # If key has no email yet, we cannot link it until they log in
            return render_template(
                "activate.html",
                success=True,
                name=result.get("name"),
                needs_login=True,
                logged_in=False,
                login_required_message=(
                    "Your key is valid. Log in with the email used for this purchase "
                    "to unlock Pro/Pro+ on this account. Paid plans are account-bound, "
                    "not cookie-only."
                ),
            )
        return render_template(
            "activate.html",
            error=result.get("error", "Invalid license key."),
            needs_unlock=result.get("needs_unlock", False),
            attempted_key=key if result.get("needs_unlock") else "",
            needs_login=True,
            logged_in=False,
        )

    result = licensing.activate_any_license(key, request)
    if result.get("valid"):
        internal = result.get("internal_key", key)
        session["license_key"] = internal
        # Ensure the key is linked to this account so find_key_by_email works
        try:
            info = persistence.load_license_keys().get(internal) or {}
            key_email = (info.get("customer_email") or "").strip().lower()
            if not key_email:
                licensing.update_key_customer(internal, customer_email=account_email)
            elif key_email != account_email:
                return render_template(
                    "activate.html",
                    error=(
                        f"This key is registered to a different email ({key_email}). "
                        "Log in with that account, or contact support."
                    ),
                    logged_in=True,
                    needs_login=False,
                )
        except Exception:
            pass
        # Clear cached license ctx so this request/next page sees Pro
        if hasattr(g, "license_ctx"):
            del g.license_ctx
        if hasattr(g, "effective_license_key"):
            del g.effective_license_key
        return render_template(
            "activate.html",
            success=True,
            name=result.get("name"),
            logged_in=True,
            needs_login=False,
        )
    return render_template(
        "activate.html",
        error=result.get("error", "Invalid license key."),
        needs_unlock=result.get("needs_unlock", False),
        attempted_key=key if result.get("needs_unlock") else "",
        logged_in=True,
        needs_login=False,
    )


@app.route("/upgrade", methods=["GET", "POST"])
def upgrade():
    lim = persistence.load_limits()
    # Two separate Freemius checkout links — one per plan. Previously a
    # single CHECKOUT_URL served both, so the "Pay with card" button always
    # sent people to whichever one URL was configured, ignoring which plan
    # they'd actually picked below it. See templates/upgrade.html for how
    # these two now get wired to the plan selector.
    checkout_url = lim.get("CHECKOUT_URL") or None
    checkout_url_pro_plus = lim.get("CHECKOUT_URL_PRO_PLUS") or None
    requested_plan = request.args.get("plan") if request.method == "GET" else request.form.get("plan")
    requested_plan = requested_plan if requested_plan in ("pro", "pro_plus") else "pro"
    if requested_plan == "pro_plus" and not features.PRO_PLUS_ENABLED:
        requested_plan = "pro"  # Pro+ retired — old links/forms fall back to Pro
    requested_billing = request.args.get("billing") if request.method == "GET" else request.form.get("billing")
    requested_billing = requested_billing if requested_billing == "annual" else "monthly"
    # Annual PKR = 10x monthly (2 months free), same math the pricing page
    # uses — kept in sync here so the manual-payment amount shown always
    # matches what pricing.html advertised.
    pro_price_pkr_annual = int(lim.get("PRO_PRICE_PKR", 840) or 840) * 10
    pro_plus_price_pkr_annual = int(lim.get("PRO_PLUS_PRICE_PKR", 1680) or 1680) * 10
    upgrade_ctx = dict(
        checkout_url=checkout_url, checkout_url_pro_plus=checkout_url_pro_plus,
        requested_plan=requested_plan, requested_billing=requested_billing,
        pro_price_usd=lim.get("PRO_PRICE_USD_LABEL", "$3"),
        pro_plus_price_usd=lim.get("PRO_PLUS_PRICE_USD_LABEL", "$6"),
        pro_price_annual_usd=lim.get("PRO_PRICE_ANNUAL_USD_LABEL", "$30"),
        pro_plus_price_annual_usd=lim.get("PRO_PLUS_PRICE_ANNUAL_USD_LABEL", "$60"),
        pro_price_pkr=lim.get("PRO_PRICE_PKR", 840),
        pro_plus_price_pkr=lim.get("PRO_PLUS_PRICE_PKR", 1680),
        pro_price_pkr_annual=pro_price_pkr_annual,
        pro_plus_price_pkr_annual=pro_plus_price_pkr_annual,
    )
    if request.method == "GET":
        # BUG FIX: this previously never read MANUAL_GRACE_HOURS at all on
        # the initial page load — only after submitting the form — so the
        # "access stops working after X hours" text was disconnected from
        # whatever was actually set in /admin/limits.
        grace_hours = lim.get("MANUAL_GRACE_HOURS", 72)
        return render_template("upgrade.html", grace_hours=grace_hours, **upgrade_ctx)
    name = (request.form.get("name") or "").strip()
    email = (request.form.get("email") or "").strip()
    phone = (request.form.get("phone") or "").strip()
    payment_method = (request.form.get("payment_method") or "").strip()
    txn_id = (request.form.get("txn_id") or "").strip()

    def _upgrade_error(msg):
        return render_template("upgrade.html", error=msg, **upgrade_ctx)

    if not name or not email:
        return _upgrade_error("Name and email are required.")
    # HARDENING: was only checked client-side (the form's `required`
    # attribute) — trivial to bypass with a direct POST, which is exactly
    # what someone trying to submit garbage/duplicate claims would do.
    if "@" not in email or "." not in email.split("@")[-1]:
        return _upgrade_error("Enter a valid email — your license key gets sent there.")
    if not txn_id or len(txn_id) < 6:
        return _upgrade_error("Enter the transaction/reference ID from your payment confirmation (at least 6 characters).")

    screenshot_b64 = ""
    file = request.files.get("screenshot")
    if file and file.filename:
        screenshot_b64 = base64.b64encode(file.read()).decode("ascii")

    # BUG FIX: check Pro status BEFORE processing the submission. Without
    # this, submitting a second payment request while already Pro (e.g. an
    # early renewal attempt, or just clicking submit twice) would
    # unconditionally overwrite the session's license_key with a brand-new
    # TEMPORARY grace key — silently swapping a permanent, already-valid key
    # for one on a 24-hour countdown. Combined with sweep_expired_keys(),
    # that meant a genuinely paying customer could lose Pro access after the
    # grace window, even though their real key was never actually invalid.
    already_pro = is_pro()

    # Optional one-time discount promo (manual PKR path). Freemius card
    # checkouts use the matching coupon configured in the Freemius dashboard.
    promo_code = (request.form.get("promo_code") or "").strip()
    promo_info = None
    if promo_code:
        ok, pmsg, prec = promo.validate_for_discount(promo_code, email, request)
        if not ok:
            return _upgrade_error(pmsg)
        # Consume now so a second simultaneous submit from another tab cannot
        # reuse the same code. If submit_pro_request later fails we still
        # keep the redemption (admin can reactivate the code if needed).
        cok, cmsg, _ = promo.consume_discount(
            promo_code, email, request,
            plan=requested_plan,
            amount_before=0,
        )
        if not cok:
            return _upgrade_error(cmsg)
        promo_info = {"code": promo_code, "discount_percent": prec.get("discount_percent", 0)}

    # Expected PKR for OCR amount gate (promo reduces it)
    base_pkr = int(lim.get("PRO_PLUS_PRICE_PKR" if requested_plan == "pro_plus" else "PRO_PRICE_PKR", 0) or 0)
    expected_pkr = base_pkr * 10 if requested_billing == "annual" else base_pkr
    if promo_info and promo_info.get("discount_percent"):
        expected_pkr = int(round(expected_pkr * (100 - int(promo_info["discount_percent"])) / 100))
    elif not promo_info:
        # Still pass full expected amount so OCR amount gate is consistent
        pass

    result = pro_requests.submit_pro_request(
        request, name, email, phone, payment_method, txn_id, screenshot_b64,
        plan=requested_plan, billing=requested_billing,
        expected_amount_override=expected_pkr,
    )
    if result.get("success"):
        # Attach promo metadata onto the request record for admin visibility
        if promo_info and result.get("id"):
            reqs = persistence.load_requests()
            for r in reqs:
                if r.get("id") == result["id"]:
                    r["promo_code"] = promo_info["code"]
                    r["promo_discount_percent"] = promo_info["discount_percent"]
                    break
            persistence.save_requests(reqs)
        if result.get("auto_rejected"):
            return render_template(
                "upgrade.html",
                error=result.get("reject_reason") or "This submission could not be accepted. Please fix and try again.",
                **upgrade_ctx,
            )
        if result.get("auto_approved") and result.get("license_key") and not already_pro:
            session["license_key"] = result["license_key"]  # instant unlock on this device
        return render_template("upgrade.html", submitted=True, req_id=result["id"],
                                auto_approved=result.get("auto_approved", False),
                                grace_hours=result.get("grace_hours"),
                                already_pro=already_pro, **upgrade_ctx)
    return render_template("upgrade.html", error=result.get("error", "Something went wrong. Please try again."),
                            **upgrade_ctx)


# ---------------------------------------------------------------------------
# About / trust pages
# ---------------------------------------------------------------------------
@app.route("/about")
def about():
    return render_template("about.html")


@app.route("/how-we-test")
def how_we_test():
    return render_template("how_we_test.html")


# ---------------------------------------------------------------------------
# Blog publication scheduling
# ---------------------------------------------------------------------------

def _slugify(text: str) -> str:
    """URL-safe slug from a title. Keeps it short and stable."""
    import re as _re
    s = (text or "").lower().strip()
    s = _re.sub(r"[^\w\s-]", "", s, flags=_re.UNICODE)
    s = _re.sub(r"[-\s]+", "-", s).strip("-")
    return (s[:90] or "post")


def _blog_slug(post) -> str:
    """Prefer explicit slug field, else derive from title, else fall back to id."""
    explicit = (post.get("slug") or "").strip()
    if explicit:
        return explicit
    title = (post.get("title") or "").strip()
    if title:
        return _slugify(title)
    return str(post.get("id") or "post")


def _blog_is_public(post):
    """A post is public only when published and its optional publish_date has arrived.
    Older posts without publish_date remain fully compatible.
    Dates use the server calendar (YYYY-MM-DD).
    """
    if not post.get("published"):
        return False
    publish_date = (post.get("publish_date") or "").strip()
    if not publish_date:
        return True
    return publish_date <= dt.datetime.now().strftime("%Y-%m-%d")

# ---------------------------------------------------------------------------
# Blog (public)
# ---------------------------------------------------------------------------
@app.route("/blog")
def blog_list():
    posts = [p for p in persistence.load_blogs() if _blog_is_public(p)]
    posts.sort(key=lambda p: p.get("date", ""), reverse=True)

    # Add lightweight presentation metadata without changing the stored
    # records. Older posts continue to work without a migration.
    for p in posts:
        body_text = re.sub(r"<[^>]+>", " ", md_lib.markdown(p.get("body", "")))
        word_count = len(re.findall(r"\b\w+\b", body_text))
        p["_reading_minutes"] = max(1, round(word_count / 220))
        p["_slug"] = _blog_slug(p)

    categories = []
    for p in posts:
        category = (p.get("category") or "General").strip()
        if category and category not in categories:
            categories.append(category)

    # All tags across every post, for the filter chip list — independent
    # of which tag (if any) is currently selected, so the full set of
    # options stays visible even while filtered down to one.
    all_tags = []
    for p in posts:
        for t in (p.get("tags") or []):
            if t not in all_tags:
                all_tags.append(t)
    all_tags.sort()

    active_tag = (request.args.get("tag") or "").strip().lower()
    if active_tag:
        posts = [p for p in posts if active_tag in (p.get("tags") or [])]

    return render_template("blog_list.html", posts=posts, categories=categories,
                            all_tags=all_tags, active_tag=active_tag)


# A small, explicit mapping keeps article-to-product links predictable.
# Each value is (endpoint, kwargs, label) — kwargs is passed to url_for()
# so entries can point at either a plain page (voice cloning, studio) or a
# specific /tools/<slug> page (tool_page endpoint takes a slug kwarg).
#
# BUG FIX: every non-TTS entry here used to point at the generic /tools
# hub ("tools_hub") rather than the specific dedicated page for that tool
# — e.g. a post about denoising linked to the whole tools directory
# instead of straight to /tools/remove-background-noise. That was fine
# back when /tools embedded every tool's widget on one page, but since the
# hub became a lightweight directory (tools_hub is no longer where the
# actual tool lives), these stale links meant a reader had to click
# through an extra page to reach the tool the article was actually about.
BLOG_TOOL_LINKS = {
    "tts": ("studio", {}, "Open Voice Studio"),
    "text-to-speech": ("studio", {}, "Open Voice Studio"),
    "voice": ("studio", {}, "Explore Voices"),
    # Route language-specific posts through their matching SEO landing page
    # (added once those pages got a real route — see seo_landing_page())
    # rather than straight to Studio, so the post reinforces that page's
    # topical authority instead of skipping past it.
    "urdu-tts": ("seo_landing_page", {"slug": "urdu-text-to-speech"}, "Try Urdu TTS"),
    "hindi-tts": ("seo_landing_page", {"slug": "hindi-text-to-speech"}, "Try Hindi TTS"),
    "punjabi-tts": ("seo_landing_page", {"slug": "punjabi-text-to-speech"}, "Try Punjabi TTS"),
    "bengali-tts": ("seo_landing_page", {"slug": "bengali-text-to-speech"}, "Try Bengali TTS"),
    "multilingual-voiceover": ("seo_landing_page", {"slug": "text-to-speech-for-youtube"}, "See the YouTube voiceover guide"),
    "arabic-tts": ("studio", {}, "Try Arabic TTS"),
    "voice cloning": ("voice_cloning", {}, "Try Voice Cloning"),
    "voice-cloning": ("voice_cloning", {}, "Try Voice Cloning"),
    "transcription": ("tool_page", {"slug": "transcribe-audio-to-text"}, "Open Transcribe"),
    "audio transcription": ("tool_page", {"slug": "transcribe-audio-to-text"}, "Open Transcribe"),
    "convert": ("tool_page", {"slug": "convert-audio-format"}, "Open Convert"),
    "audio converter": ("tool_page", {"slug": "convert-audio-format"}, "Open Convert"),
    "merge": ("tool_page", {"slug": "merge-audio-files"}, "Open Merge"),
    "audio merger": ("tool_page", {"slug": "merge-audio-files"}, "Open Merge"),
    "cutter": ("tool_page", {"slug": "trim-cut-audio"}, "Open Cutter"),
    "audio cutter": ("tool_page", {"slug": "trim-cut-audio"}, "Open Cutter"),
    "denoise": ("tool_page", {"slug": "remove-background-noise"}, "Open Denoise"),
    "noise removal": ("tool_page", {"slug": "remove-background-noise"}, "Open Denoise"),
    "voice changer": ("tool_page", {"slug": "voice-changer"}, "Open Voice Changer"),
    "autotune": ("tool_page", {"slug": "autotune-audio"}, "Open Autotune"),
    "auto-tune": ("tool_page", {"slug": "autotune-audio"}, "Open Autotune"),
    "pitch correction": ("tool_page", {"slug": "autotune-audio"}, "Open Autotune"),
    "pitch correct": ("tool_page", {"slug": "autotune-audio"}, "Open Autotune"),
    "mixer": ("tool_page", {"slug": "audio-mixer"}, "Open Audio Mixer"),
    "mix audio": ("tool_page", {"slug": "audio-mixer"}, "Open Audio Mixer"),
    "mix vocals": ("tool_page", {"slug": "audio-mixer"}, "Open Audio Mixer"),
    "mix music": ("tool_page", {"slug": "audio-mixer"}, "Open Audio Mixer"),
    "video to audio": ("tool_page", {"slug": "extract-audio-from-video"}, "Open Video-to-Audio"),
    "video extract": ("tool_page", {"slug": "extract-audio-from-video"}, "Open Video-to-Audio"),
    "music": ("tool_page", {"slug": "ai-music-generator"}, "Open Music Generator"),
    "api": ("developers", {}, "Explore the Developer API"),
    "developer-api": ("developers", {}, "Explore the Developer API"),
}


def _blog_tool_link(post):
    """Return a safe product link for a post's optional related_tool field."""
    key = (post.get("related_tool") or "").strip().lower()
    entry = BLOG_TOOL_LINKS.get(key)
    if not entry:
        return None
    endpoint, kwargs, label = entry
    return {"url": url_for(endpoint, **kwargs), "label": label}


@app.route("/blog/<path:identifier>")
def blog_detail(identifier):
    posts = persistence.load_blogs()
    # Match by slug first (preferred SEO URL), then by numeric/string id
    post = next(
        (p for p in posts if _blog_is_public(p) and _blog_slug(p) == identifier),
        None,
    )
    if post is None:
        post = next(
            (p for p in posts if _blog_is_public(p) and str(p.get("id")) == str(identifier)),
            None,
        )
        # Old numeric URL → permanent redirect to readable slug
        if post is not None:
            canonical_slug = _blog_slug(post)
            if canonical_slug != identifier:
                return redirect(url_for("blog_detail", identifier=canonical_slug), code=301)
    if not post:
        return render_template("blog_list.html", posts=[], not_found=True), 404

    post_html = md_lib.markdown(post.get("body", ""), extensions=["tables", "fenced_code"])
    body_text = re.sub(r"<[^>]+>", " ", post_html)
    word_count = len(re.findall(r"\b\w+\b", body_text))
    reading_minutes = max(1, round(word_count / 220))

    # Prefer explicitly related posts, then fall back to recent posts in the
    # same category. Never expose drafts.
    category = (post.get("category") or "").strip().lower()
    related_posts = [
        p for p in posts
        if str(p.get("id")) != str(post.get("id"))
        and _blog_is_public(p)
        and category
        and (p.get("category") or "").strip().lower() == category
    ][:3]
    if len(related_posts) < 3:
        for candidate in posts:
            if str(candidate.get("id")) == str(post.get("id")) or candidate in related_posts:
                continue
            if _blog_is_public(candidate):
                related_posts.append(candidate)
            if len(related_posts) >= 3:
                break

    for rp in related_posts:
        rp["_slug"] = _blog_slug(rp)

    return render_template(
        "blog_detail.html",
        post=post,
        post_html=post_html,
        reading_minutes=reading_minutes,
        author=post.get("author") or "Faisal",
        updated_date=post.get("updated_date") or post.get("date", ""),
        related_tool=_blog_tool_link(post),
        related_posts=related_posts,
    )


# ---------------------------------------------------------------------------
# Static content pages
# ---------------------------------------------------------------------------
@app.route("/sitemap.xml")
def sitemap():
    """Dynamically generated — includes every public page plus every
    published blog post, using whatever domain the request actually came in
    on (so it's correct whether you're on Render's default domain or your
    real one, without needing a hardcoded base URL).

    lastmod note (2026-09, SEO review follow-up): tool and language/use-case
    pages now get a real <lastmod> too, not just blog posts. Rather than
    inventing per-page dates we don't actually track, this uses the source
    file's own mtime (tool_pages.py / seo_pages.py) as an honest, self-
    maintaining proxy -- it updates automatically whenever that file is next
    edited and deployed, with zero manual upkeep, and never claims a more
    precise date than what's actually known. The other static pages
    (home, studio, pricing, etc.) still have no lastmod, deliberately --
    there's no single source file whose mtime would honestly represent
    "last content change" for a Jinja template, and a wrong/stale lastmod
    is worse for SEO than an absent one.
    """
    import os as _os
    base = CANONICAL_HOST

    def _file_lastmod(path):
        try:
            ts = _os.path.getmtime(path)
            return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%d")
        except OSError:
            return None

    tool_pages_lastmod = _file_lastmod(tool_pages.__file__)
    seo_pages_lastmod = _file_lastmod(seo_pages.__file__)

    static_paths = [
        ("/", "1.0", "weekly", None),
        ("/studio", "0.9", "weekly", None),
        ("/voice-cloning", "0.3", "monthly", None),  # parked "coming soon" page — low priority until it launches
        ("/video-redub", "0.85", "monthly", None),
        ("/voices", "0.8", "monthly", None),
        ("/tools", "0.9", "weekly", None),
        *[(f"/tools/{slug}", "0.75", "monthly", tool_pages_lastmod) for slug in tool_pages.TOOL_PAGES],
        *[(f"/{slug}", "0.75", "monthly", seo_pages_lastmod) for slug in seo_pages.SEO_PAGES],
        ("/pricing", "0.8", "monthly", None),
        ("/developers", "0.7", "monthly", None),
        ("/blog", "0.7", "weekly", None),
        # /activate and /upgrade intentionally omitted — utility pages, noindex
        ("/privacy", "0.3", "yearly", None),
        ("/cookies", "0.3", "yearly", None),
        ("/terms", "0.3", "yearly", None),
        ("/about", "0.4", "yearly", None),
        ("/how-we-test", "0.4", "yearly", None),
        ("/contact", "0.4", "yearly", None),
    ]
    urls = [{"loc": f"{base}{path}", "priority": priority, "changefreq": freq, "lastmod": lastmod}
            for path, priority, freq, lastmod in static_paths]

    for post in persistence.load_blogs():
        if _blog_is_public(post):
            urls.append({
                "loc": f"{base}/blog/{_blog_slug(post)}",
                "priority": "0.6",
                "changefreq": "monthly",
                "lastmod": post.get("date", ""),
            })

    xml_parts = ['<?xml version="1.0" encoding="UTF-8"?>',
                 '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for u in urls:
        xml_parts.append("  <url>")
        xml_parts.append(f"    <loc>{u['loc']}</loc>")
        if u.get("lastmod"):
            xml_parts.append(f"    <lastmod>{u['lastmod']}</lastmod>")
        xml_parts.append(f"    <changefreq>{u['changefreq']}</changefreq>")
        xml_parts.append(f"    <priority>{u['priority']}</priority>")
        xml_parts.append("  </url>")
    xml_parts.append("</urlset>")

    return app.response_class("\n".join(xml_parts), mimetype="application/xml")


@app.route("/robots.txt")
def robots_txt():
    base = CANONICAL_HOST
    content = f"""User-agent: *
Allow: /
Disallow: /admin/
Disallow: /api/

Sitemap: {base}/sitemap.xml
"""
    return app.response_class(content, mimetype="text/plain")


@app.route("/llms.txt")
def llms_txt():
    """
    llms.txt — an emerging (not yet formally standardized) convention
    that gives LLM-based crawlers and answer engines (ChatGPT, Gemini,
    Perplexity, Claude, etc.) a concise, structured summary of the site
    instead of making them infer one from rendered HTML. This is the
    concrete AEO/GEO gap identified in the SEO review: robots.txt already
    allows every crawler (`User-agent: *`), so nothing was ever blocking
    AI crawlers -- there just wasn't a purpose-built summary for them to
    read. Generated dynamically (like sitemap.xml/robots.txt) so it can't
    silently drift out of sync with the actual page/tool list.
    """
    base = CANONICAL_HOST
    lines = [
        "# VoxCraft",
        "",
        "> VoxCraft is a browser-based, multilingual text-to-speech and AI "
        "audio platform: 130+ neural voices across 40+ languages, voice "
        "cloning, AI music generation, and free audio editing tools. No "
        "signup required to start. Strong support for Urdu, Hindi, and "
        "other South Asian languages.",
        "",
        "## Core product",
        f"- [Studio]({base}/studio): text-to-speech, voice cloning, and AI music generation in one workspace",
        f"- [Voice Cloning]({base}/voice-cloning): coming soon — currently paused while audio tools are the focus",
        f"- [Pricing]({base}/pricing): free tier plus Pro plan (monthly or annual)",
        f"- [Developer API]({base}/developers): self-serve API keys, curl/Python/Node.js examples",
        "",
        "## Free audio tools",
    ]
    for slug, page in sorted(tool_pages.TOOL_PAGES.items()):
        h1 = page.get("h1", slug)
        lines.append(f"- [{h1}]({base}/tools/{slug})")

    lines += ["", "## Language & use-case guides"]
    for slug, page in sorted(seo_pages.SEO_PAGES.items()):
        h1 = page.get("h1", slug)
        lines.append(f"- [{h1}]({base}/{slug})")

    lines += [
        "",
        "## Other",
        f"- [Blog]({base}/blog): guides and updates on TTS, voice cloning, and audio production",
        f"- [About]({base}/about)",
        f"- [Contact]({base}/contact)",
        "",
        "## Notes for automated readers",
        "- All tools listed above are free and require no signup.",
        "- Pricing and plan details should be read from /pricing directly rather than assumed, since they change.",
        f"- Full page list: {base}/sitemap.xml",
    ]
    return app.response_class("\n".join(lines), mimetype="text/plain")


@app.route("/privacy")
def privacy():
    return render_template("privacy.html")


@app.route("/cookies")
def cookies():
    return render_template("cookies.html")


@app.route("/terms")
def terms():
    return render_template("terms.html")


# ---------------------------------------------------------------------------
# Contact form anti-spam
# ---------------------------------------------------------------------------
# In-memory rate limit (resets on process restart / new worker). Enough to
# stop bulk bots that rotate emails but reuse the same IP/proxy. Real users
# rarely hit more than a couple of messages per hour.
_CONTACT_RATE = {}  # ip_hash -> list of unix timestamps
_CONTACT_RATE_LOCK = threading.Lock()
CONTACT_RATE_MAX = 5
CONTACT_RATE_WINDOW_SEC = 3600
CONTACT_MIN_FILL_SEC = 3
CONTACT_MAX_FILL_SEC = 7200

_DISPOSABLE_EMAIL_DOMAINS = {
    "mailinator.com", "guerrillamail.com", "guerrillamail.net", "sharklasers.com",
    "tempmail.com", "temp-mail.org", "throwaway.email", "yopmail.com",
    "trashmail.com", "10minutemail.com", "getnada.com", "maildrop.cc",
    "dispostable.com", "mailnesia.com", "tempail.com", "fakeinbox.com",
    "emailondeck.com", "mohmal.com", "tmpmail.org", "tmpmail.net",
}


def _contact_rate_limited(ip_hash: str) -> bool:
    if not ip_hash:
        return False
    now = time.time()
    cutoff = now - CONTACT_RATE_WINDOW_SEC
    with _CONTACT_RATE_LOCK:
        stamps = [t for t in _CONTACT_RATE.get(ip_hash, []) if t >= cutoff]
        _CONTACT_RATE[ip_hash] = stamps
        return len(stamps) >= CONTACT_RATE_MAX


def _contact_rate_record(ip_hash: str) -> None:
    if not ip_hash:
        return
    now = time.time()
    cutoff = now - CONTACT_RATE_WINDOW_SEC
    with _CONTACT_RATE_LOCK:
        stamps = [t for t in _CONTACT_RATE.get(ip_hash, []) if t >= cutoff]
        stamps.append(now)
        _CONTACT_RATE[ip_hash] = stamps


def _is_disposable_email(email: str) -> bool:
    try:
        domain = email.rsplit("@", 1)[-1].lower().strip()
    except Exception:
        return False
    return domain in _DISPOSABLE_EMAIL_DOMAINS


def _make_contact_token() -> str:
    ts = str(int(time.time()))
    sig = hmac.new(app.secret_key.encode(), ts.encode(), hashlib.sha256).hexdigest()[:16]
    return f"{ts}.{sig}"


def _contact_token_ok(token: str) -> bool:
    if not token or "." not in token:
        return False
    ts_str, sig = token.rsplit(".", 1)
    try:
        ts = int(ts_str)
    except ValueError:
        return False
    expected = hmac.new(app.secret_key.encode(), ts_str.encode(), hashlib.sha256).hexdigest()[:16]
    if not hmac.compare_digest(sig, expected):
        return False
    age = time.time() - ts
    return CONTACT_MIN_FILL_SEC <= age <= CONTACT_MAX_FILL_SEC



@app.route("/contact", methods=["GET", "POST"])
def contact():
    contact_token = _make_contact_token()

    if request.method == "GET":
        # Lets other pages deep-link into a pre-selected topic — e.g. the
        # /developers page's "Request API access" button sends people here
        # with ?topic=API%20Access already chosen, instead of making them
        # find it in the dropdown themselves.
        topic = request.args.get("topic", "").strip()
        return render_template("contact.html", topic=topic if topic else None,
                               contact_token=contact_token)

    # True when the fetch()-based form submit in contact.html sent this —
    # everything below still runs exactly the same checks either way, this
    # only changes whether the RESULT comes back as a full page (no-JS
    # fallback, unchanged from before) or JSON for the page to render
    # inline without a reload. Every hardening check (honeypot, rate limit,
    # timing token, disposable-email) applies identically to both paths.
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    ip_hash = usage_tracking.hash_ip(usage_tracking.get_client_ip(request))

    # Honeypot: hidden fields real visitors never fill. Bots that blindly
    # fill every input trip this and get a silent success (no email sent).
    if (request.form.get("website") or "").strip() or (request.form.get("company_url") or "").strip():
        app.logger.info("CONTACT honeypot tripped ip=%s", ip_hash)
        if is_ajax:
            return jsonify({"submitted": True})
        return render_template("contact.html", submitted=True)

    # Rate limit by IP — stops bulk spam even when the bot rotates emails.
    if _contact_rate_limited(ip_hash):
        app.logger.warning("CONTACT rate-limited ip=%s", ip_hash)
        msg = "Too many messages from your network. Please try again in an hour."
        if is_ajax:
            return jsonify({"errors": {"form": msg}, "contact_token": contact_token}), 429
        return render_template(
            "contact.html",
            errors={"form": msg},
            contact_token=contact_token,
        )

    # Timing / signed token — form must have been loaded a few seconds ago.
    if not _contact_token_ok(request.form.get("contact_token", "")):
        app.logger.info("CONTACT bad/missing token ip=%s", ip_hash)
        msg = "Please reload the page and try again."
        if is_ajax:
            return jsonify({"errors": {"form": msg}, "contact_token": contact_token}), 400
        return render_template(
            "contact.html",
            errors={"form": msg},
            contact_token=contact_token,
        )

    name = (request.form.get("name") or "").strip()
    email = (request.form.get("email") or "").strip()
    topic = (request.form.get("topic") or "General").strip()
    message = (request.form.get("message") or "").strip()

    errors = {}
    if not name:
        errors["name"] = "Enter your name."
    if not email or "@" not in email or "." not in email.split("@")[-1]:
        errors["email"] = "Enter a valid email so we can reply."
    elif _is_disposable_email(email):
        errors["email"] = "Please use a permanent email address (temporary addresses are not accepted)."
    if not message or len(message) < 10:
        errors["message"] = "Message is too short — give us a bit more detail."

    if errors:
        if is_ajax:
            return jsonify({"errors": errors, "contact_token": contact_token}), 400
        return render_template("contact.html", errors=errors, name=name, email=email,
                                topic=topic, message=message, contact_token=contact_token)

    # Route common support topics to self-serve pages — no admin email.
    topic_l = topic.lower()
    self_serve_redirect = None
    if any(k in topic_l for k in ("missing key", "resend key", "lost key", "where is my key")):
        self_serve_redirect = url_for("resend_key")
    elif any(k in topic_l for k in ("device", "unlock", "another device", "new phone", "new device")):
        self_serve_redirect = url_for("unlock_device")
    elif any(k in topic_l for k in ("payment status", "request status", "pending payment", "not approved")):
        self_serve_redirect = url_for("request_status")
    elif any(k in topic_l for k in ("promo", "redeem code", "free trial")):
        self_serve_redirect = url_for("redeem_promo")

    if self_serve_redirect:
        if is_ajax:
            return jsonify({"redirect": self_serve_redirect})
        return redirect(self_serve_redirect)

    _contact_rate_record(ip_hash)

    req_id = secrets.token_hex(4)
    sent = notifications.notify_contact_message(name, email, topic, message, req_id=req_id,
                                                  site_url=request.host_url)
    # Even if email delivery fails (e.g. RESEND_API_KEY not set yet), don't
    # show the visitor an error — the message isn't lost from their side,
    # and a "something went wrong" screen after a real submission just
    # invites duplicate sends. Log server-side instead.
    if not sent:
        app.logger.warning(f"Contact form message not delivered (req {req_id}) — check RESEND_API_KEY/ADMIN_EMAIL.")

    if is_ajax:
        return jsonify({"submitted": True, "req_id": req_id})
    return render_template("contact.html", submitted=True, req_id=req_id)


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------
ADMIN_LOGIN_MAX_ATTEMPTS = 5
ADMIN_LOGIN_WINDOW_MINUTES = 15
ADMIN_LOGIN_LOCKOUT_MINUTES = 15


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    """Legacy URL — admin is now account-based.

    Only the user whose email equals ADMIN_EMAIL (env) gets admin after a
    normal /login. This route never accepts a password itself; it either
    sends an already-authenticated admin to the dashboard, or redirects
    everyone else to /login?next=/admin.
    """
    _ensure_admin_account()
    if is_site_admin():
        next_url = _safe_next_url(
            request.args.get("next") or "",
            default=url_for("admin_dashboard"),
            allowed_prefix="/admin",
        )
        return redirect(next_url)
    # Already logged in as a non-admin? Still force them through /login so
    # they can switch to the admin account (we don't reveal that this is
    # an admin gate beyond the next= target).
    return redirect(url_for("account_login", next=request.args.get("next") or url_for("admin_dashboard")))


@app.route("/admin/logout")
def admin_logout():
    """Clear the whole session (account + any legacy admin_authed flag)."""
    session.clear()
    session.permanent = True
    session["csrf_token"] = secrets.token_hex(32)
    return redirect(url_for("account_login"))


@app.route("/admin")
@admin_required
def admin_dashboard():
    licensing.sweep_expired_keys()  # mark any newly-expired keys as revoked before counting
    keys = persistence.load_license_keys()
    reqs = persistence.load_requests()
    posts = persistence.load_blogs()
    active_keys = sum(1 for k, v in keys.items() if licensing.is_subscription_active(v) and not v.get("revoked"))
    pending_reqs = sum(1 for r in reqs if r.get("status") in ("pending", "payment_pending"))
    # Grace auto-approvals awaiting finalization to a permanent key — these
    # don't show up in pending_reqs above (their status is already
    # "approved"), so without a separate count here they'd be invisible on
    # the dashboard too, same blind spot sweep_grace_reminders() fixes for
    # email. See pro_requests.sweep_grace_reminders / admin/requests.html.
    pending_grace = sum(1 for r in reqs if r.get("access_type") == "grace" and not r.get("grace_finalized"))
    anns = persistence.load_announcements()
    live_anns = sum(1 for a in anns if a.get("active"))
    today_visitors = persistence.get_daily_traffic(1)[0]["visitors"]
    try:
        errors_24h = persistence.count_site_errors(24)
    except Exception:
        errors_24h = 0
    return render_template("admin/dashboard.html",
                            total_keys=len(keys), active_keys=active_keys,
                            pending_reqs=pending_reqs, pending_grace=pending_grace,
                            total_posts=len(posts),
                            total_anns=len(anns), live_anns=live_anns,
                            today_visitors=today_visitors,
                            errors_24h=errors_24h,
                            db_path=persistence.DB_PATH)


def _safe_int(value, default, *, minimum=0, maximum=None):
    """Parse an admin form integer without raising; clamp to a sane range."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    if n < minimum:
        n = minimum
    if maximum is not None and n > maximum:
        n = maximum
    return n


def _safe_http_url(value: str) -> str:
    """Only allow http(s) checkout URLs — blocks javascript:/data: XSS vectors
    if a compromised admin session or bad paste lands in limits."""
    v = (value or "").strip()
    if not v:
        return ""
    lower = v.lower()
    if lower.startswith("https://") or lower.startswith("http://"):
        return v
    return ""


@app.route("/admin/limits", methods=["GET", "POST"])
@admin_required
def admin_limits():
    if request.method == "POST":
        limits = {
            "FREE_CHAR_LIMIT": _safe_int(request.form.get("FREE_CHAR_LIMIT"), 5000, minimum=0, maximum=10_000_000),
            "FREE_MONTHLY_CHAR_QUOTA": _safe_int(request.form.get("FREE_MONTHLY_CHAR_QUOTA"), 50000, minimum=0, maximum=100_000_000),
            "FREE_DAILY_ACTIONS": _safe_int(request.form.get("FREE_DAILY_ACTIONS"), 10, minimum=0, maximum=100_000),
            "FREE_BATCH_LIMIT": _safe_int(request.form.get("FREE_BATCH_LIMIT"), 5, minimum=0, maximum=10_000),
            "FREE_BATCH_MAX_LINES": _safe_int(request.form.get("FREE_BATCH_MAX_LINES"), 20, minimum=0, maximum=10_000),
            "FREE_PREVIEW_LIMIT": _safe_int(request.form.get("FREE_PREVIEW_LIMIT"), 5, minimum=0, maximum=10_000),
            "PRO_BATCH_MAX": _safe_int(request.form.get("PRO_BATCH_MAX"), 20, minimum=0, maximum=10_000),
            # Pro / Pro+ monthly quotas (TTS chars, clone gens, music tracks)
            "TTS_CHAR_MONTHLY_LIMIT_PRO": _safe_int(request.form.get("TTS_CHAR_MONTHLY_LIMIT_PRO"), 100000, minimum=0, maximum=100_000_000),
            "TTS_CHAR_MONTHLY_LIMIT_PRO_PLUS": _safe_int(request.form.get("TTS_CHAR_MONTHLY_LIMIT_PRO_PLUS"), 200000, minimum=0, maximum=100_000_000),
            "CLONE_MONTHLY_LIMIT": _safe_int(request.form.get("CLONE_MONTHLY_LIMIT"), 60, minimum=0, maximum=100_000),
            "MUSIC_MONTHLY_LIMIT": _safe_int(request.form.get("MUSIC_MONTHLY_LIMIT"), 40, minimum=0, maximum=100_000),
            "CLONE_DAILY_LIMIT": _safe_int(request.form.get("CLONE_DAILY_LIMIT"), 30, minimum=0, maximum=100_000),
            "MUSIC_DAILY_LIMIT": _safe_int(request.form.get("MUSIC_DAILY_LIMIT"), 20, minimum=0, maximum=100_000),
            "REDUB_DAILY_LIMIT_PRO": _safe_int(request.form.get("REDUB_DAILY_LIMIT_PRO"), 20, minimum=0, maximum=100_000),
            "REDUB_MONTHLY_LIMIT_PRO": _safe_int(request.form.get("REDUB_MONTHLY_LIMIT_PRO"), 100, minimum=0, maximum=100_000),
            # Informational only — free tier uses the full VOICES catalogue.
            "FREE_VOICES_COUNT": _safe_int(request.form.get("FREE_VOICES_COUNT"), 133, minimum=0, maximum=10_000),
            "PRO_PRICE_PKR": _safe_int(request.form.get("PRO_PRICE_PKR"), 840, minimum=0, maximum=10_000_000),
            "PRO_PRICE_LABEL": request.form.get("PRO_PRICE_LABEL", "840 PKR"),
            "PRO_PRICE_USD_LABEL": request.form.get("PRO_PRICE_USD_LABEL", "$3"),
            "PRO_PRICE_ANNUAL_USD_LABEL": request.form.get("PRO_PRICE_ANNUAL_USD_LABEL", "$30"),
            "PRO_PLUS_PRICE_PKR": _safe_int(request.form.get("PRO_PLUS_PRICE_PKR"), 1680, minimum=0, maximum=10_000_000),
            "PRO_PLUS_PRICE_LABEL": request.form.get("PRO_PLUS_PRICE_LABEL", "1680 PKR"),
            "PRO_PLUS_PRICE_USD_LABEL": request.form.get("PRO_PLUS_PRICE_USD_LABEL", "$6"),
            "PRO_PLUS_PRICE_ANNUAL_USD_LABEL": request.form.get("PRO_PLUS_PRICE_ANNUAL_USD_LABEL", "$60"),
            "FREE_PRICE_LABEL": request.form.get("FREE_PRICE_LABEL", "$0"),
            "CHECKOUT_URL": _safe_http_url(request.form.get("CHECKOUT_URL", "")),
            "CHECKOUT_URL_PRO_PLUS": _safe_http_url(request.form.get("CHECKOUT_URL_PRO_PLUS", "")),
            "FREE_FEATURES": request.form.get("FREE_FEATURES", ""),
            "PRO_FEATURES": request.form.get("PRO_FEATURES", ""),
            "PRO_PLUS_FEATURES": request.form.get("PRO_PLUS_FEATURES", ""),
            "AUTO_APPROVE_MANUAL": request.form.get("AUTO_APPROVE_MANUAL") == "on",
            "MANUAL_GRACE_HOURS": _safe_int(request.form.get("MANUAL_GRACE_HOURS"), 72, minimum=0, maximum=8760),
            "API_FREE_QUOTA": _safe_int(request.form.get("API_FREE_QUOTA"), 10000, minimum=0, maximum=100_000_000),
            "API_STARTER_QUOTA": _safe_int(request.form.get("API_STARTER_QUOTA"), 200000, minimum=0, maximum=100_000_000),
            "API_STARTER_PRICE_USD_LABEL": request.form.get("API_STARTER_PRICE_USD_LABEL", "$9"),
            "API_STARTER_PRICE_ANNUAL_USD_LABEL": request.form.get("API_STARTER_PRICE_ANNUAL_USD_LABEL", "$90"),
            "CHECKOUT_URL_API_STARTER": _safe_http_url(request.form.get("CHECKOUT_URL_API_STARTER", "")),
            "API_PRO_QUOTA": _safe_int(request.form.get("API_PRO_QUOTA"), 1000000, minimum=0, maximum=100_000_000),
            "API_PRO_PRICE_USD_LABEL": request.form.get("API_PRO_PRICE_USD_LABEL", "$29"),
            "API_PRO_PRICE_ANNUAL_USD_LABEL": request.form.get("API_PRO_PRICE_ANNUAL_USD_LABEL", "$290"),
            "CHECKOUT_URL_API_PRO": _safe_http_url(request.form.get("CHECKOUT_URL_API_PRO", "")),
        }
        ok, err = persistence.save_limits(limits)
        _limits_cache["data"] = None  # force refresh so the change is visible immediately
        if ok:
            flash("Limits saved. Clone/music/TTS monthly quotas and pricing labels are live now.", "ok")
            return redirect(url_for("admin_limits"))
        flash(err or "Could not save limits.", "error")
        return render_template("admin/limits.html", limits=limits, saved=False, error=err)
    limits = persistence.load_limits()
    return render_template("admin/limits.html", limits=limits)


@app.route("/admin/keys", methods=["GET", "POST"])
@admin_required
def admin_keys():
    if request.method == "POST":
        action = request.form.get("action")
        key = (request.form.get("key") or "").strip()
        known_keys = persistence.load_license_keys()

        if action == "create":
            plan = request.form.get("plan", "pro")
            if plan not in licensing.PLANS:
                plan = "pro"
            duration = request.form.get("duration", "monthly")
            if duration not in ("monthly", "annual"):
                duration = "monthly"
            new_key = licensing.create_new_key_manual(
                plan=plan,
                subscription_type=duration,
                customer_name=request.form.get("customer_name", "").strip() or "Manual",
                customer_email=request.form.get("customer_email", "").strip(),
            )
            flash(f"Created key {new_key[:20]}…", "ok")
            persistence.append_audit("admin_key_create", f"key={new_key[:16]}… plan={plan} duration={duration}",
                                     actor="admin")
        elif action in ("revoke", "unrevoke", "extend", "update_customer", "delete",
                        "reset_device", "toggle_plan"):
            if not key or key not in known_keys:
                flash("Key not found — action ignored.", "error")
            elif action == "revoke":
                licensing.revoke_key(key)
                flash("Key revoked.", "ok")
                persistence.append_audit("admin_key_revoke", f"key={key[:16]}…", actor="admin")
            elif action == "unrevoke":
                # extend_if_expired=True so an expired key becomes usable
                # again instead of being immediately re-revoked by sweep.
                duration = request.form.get("duration", "").strip() or None
                if duration and duration not in ("monthly", "annual"):
                    duration = "monthly"
                licensing.unrevoke_key(key, extend_if_expired=True, subscription_type=duration)
                flash("Key unrevoked (expiry extended if it was past).", "ok")
                persistence.append_audit("admin_key_unrevoke", f"key={key[:16]}…", actor="admin")
            elif action == "extend":
                duration = request.form.get("duration", "monthly").strip() or "monthly"
                if duration not in ("monthly", "annual"):
                    duration = "monthly"
                licensing.extend_key(key, subscription_type=duration)
                flash(f"Key extended ({duration}).", "ok")
                persistence.append_audit("admin_key_extend", f"key={key[:16]}… duration={duration}", actor="admin")
            elif action == "update_customer":
                email = (request.form.get("customer_email") or "").strip().lower()
                if email and "@" not in email:
                    flash("Invalid email — not saved.", "error")
                else:
                    licensing.update_key_customer(
                        key,
                        customer_name=request.form.get("customer_name"),
                        customer_email=email if email is not None else None,
                    )
                    flash("Customer name/email updated.", "ok")
                    persistence.append_audit("admin_key_update_customer", f"key={key[:16]}… email={email}",
                                             actor="admin")
            elif action == "delete":
                licensing.delete_key(key)
                flash("Key deleted permanently.", "ok")
                persistence.append_audit("admin_key_delete", f"key={key[:16]}…", actor="admin")
            elif action == "reset_device":
                licensing.reset_device_lock(key)
                flash("Device lock reset.", "ok")
                persistence.append_audit("admin_key_reset_device", f"key={key[:16]}…", actor="admin")
            elif action == "toggle_plan":
                licensing.set_plan(key)
                flash("Plan toggled.", "ok")
                persistence.append_audit("admin_key_toggle_plan", f"key={key[:16]}…", actor="admin")
        return redirect(url_for("admin_keys"))
    licensing.sweep_expired_keys()  # mark any newly-expired keys as revoked before displaying
    keys = persistence.load_license_keys()
    rows = [{"key": k, **v} for k, v in keys.items()]
    rows.sort(key=lambda r: r.get("created", ""), reverse=True)
    return render_template("admin/keys.html", rows=rows)


@app.route("/admin/requests", methods=["GET", "POST"])
@admin_required
def admin_requests():
    if request.method == "POST":
        action = request.form.get("action")
        req_id = request.form.get("req_id", "")
        if action == "approve":
            reqs = persistence.load_requests()
            target = next((r for r in reqs if r["id"] == req_id), None)
            if not target:
                flash("Request not found.", "error")
            elif target.get("status") == "approved" and target.get("key_assigned") and target.get("grace_finalized"):
                # Already fully approved — don't mint a second live key.
                flash("Request already approved — no new key created.", "error")
            else:
                plan = target.get("plan_requested", "pro")
                if plan not in licensing.PLANS:
                    plan = "pro"
                # Grant the duration the customer actually paid for — an
                # annual manual-payment request approved here previously got
                # the same hardcoded 30-day key as a monthly one, since
                # billing period was never captured or passed through.
                billing = target.get("billing_requested", "monthly")
                if billing not in ("monthly", "annual"):
                    billing = "monthly"
                new_key = licensing.create_subscription_key(
                    target.get("name", "Pro User"),
                    target.get("email", ""),
                    plan=plan,
                    subscription_type="annual" if billing == "annual" else "monthly",
                )
                pro_requests.approve_request(req_id, new_key)
                _provision_paid_account(
                    target.get("email", ""),
                    target.get("name", "Pro User"),
                    "VoxCraft Pro+" if plan == "pro_plus" else "VoxCraft Pro",
                )
                flash(f"Approved — key issued for {target.get('email', '')}.", "ok")
                persistence.append_audit(
                    "admin_request_approve",
                    f"req={req_id} email={target.get('email', '')} plan={plan}",
                    actor="admin",
                )
        elif action == "reject":
            if pro_requests.reject_request(req_id):
                flash("Request rejected.", "ok")
                persistence.append_audit("admin_request_reject", f"req={req_id}", actor="admin")
            else:
                flash("Request not found.", "error")
        return redirect(url_for("admin_requests"))
    reqs = persistence.load_requests()
    lim = persistence.load_limits()
    return render_template("admin/requests.html", reqs=reqs,
                            pro_price_pkr=lim.get("PRO_PRICE_PKR", 840),
                            pro_plus_price_pkr=lim.get("PRO_PLUS_PRICE_PKR", 1680))


@app.route("/admin/traffic")
@admin_required
def admin_traffic():
    days = int(request.args.get("days", 30))
    days = max(7, min(days, 90))
    daily = persistence.get_daily_traffic(days)
    bots = persistence.get_daily_bot_traffic(days)
    bot_by_date = {b["date"]: b for b in bots}
    # Merge bot columns onto each human row for the table
    for d in daily:
        b = bot_by_date.get(d["date"], {"visitors": 0, "pageviews": 0})
        d["bot_visitors"] = b.get("visitors", 0)
        d["bot_pageviews"] = b.get("pageviews", 0)
    chart_data = list(reversed(daily))
    today_stats = daily[0] if daily else {"visitors": 0, "pageviews": 0, "bot_visitors": 0, "bot_pageviews": 0}
    month_visitors = sum(d["visitors"] for d in daily[:30])
    month_pageviews = sum(d["pageviews"] for d in daily[:30])
    month_bot_visitors = sum(d.get("bot_visitors", 0) for d in daily[:30])
    max_visitors = max((d["visitors"] for d in chart_data), default=0) or 1
    return render_template(
        "admin/traffic.html",
        daily=daily,
        chart_data=chart_data,
        today_stats=today_stats,
        month_visitors=month_visitors,
        month_pageviews=month_pageviews,
        month_bot_visitors=month_bot_visitors,
        max_visitors=max_visitors,
        days=days,
    )


@app.route("/admin/blog", methods=["GET", "POST"])
@admin_required
def admin_blog():
    def parse_tags(raw: str) -> list:
        """'urdu, tts,  tutorial' -> ['urdu', 'tts', 'tutorial'] — trims
        whitespace, drops empties from stray commas, lowercases for
        consistent matching/display, and de-dupes while preserving order."""
        seen = set()
        out = []
        for t in (raw or "").split(","):
            t = t.strip().lower()
            if t and t not in seen:
                seen.add(t)
                out.append(t)
        return out

    def _save_blog_image(file_storage):
        """Save an uploaded screenshot into static/blog/ and return the
        public URL path, or None if the file is missing/invalid.
        Accepts PNG, JPG, WebP, GIF up to 4 MB."""
        if not file_storage or not getattr(file_storage, "filename", None):
            return None
        filename = secure_filename(file_storage.filename)
        if not filename:
            return None
        ext = os.path.splitext(filename)[1].lower()
        if ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
            return None
        data = file_storage.read()
        if not data or len(data) > 4 * 1024 * 1024:
            return None
        blog_dir = os.path.join(app.static_folder or "static", "blog")
        os.makedirs(blog_dir, exist_ok=True)
        unique = f"{int(time.time())}_{secrets.token_hex(4)}{ext}"
        dest = os.path.join(blog_dir, unique)
        with open(dest, "wb") as f:
            f.write(data)
        return f"/static/blog/{unique}"

    posts = persistence.load_blogs()
    uploaded_image_md = None

    if request.method == "POST":
        action = request.form.get("action")

        # Optional screenshot upload — works on both create and update.
        # The image Markdown is appended to the body so the author can
        # move it to the correct place after the form reloads.
        image_file = request.files.get("image")
        image_url = _save_blog_image(image_file)
        if image_url:
            alt = (request.form.get("image_alt") or "Screenshot").strip() or "Screenshot"
            uploaded_image_md = f"![{alt}]({image_url})"

        if action == "create":
            today = dt.datetime.now().strftime("%Y-%m-%d")
            body = request.form.get("body", "").strip()
            if uploaded_image_md:
                body = (body + "\n\n" + uploaded_image_md).strip()
            new_post = {
                "id": str(int(time.time() * 1000)),
                "title": request.form.get("title", "").strip(),
                "category": request.form.get("category", "").strip(),
                "tags": parse_tags(request.form.get("tags", "")),
                "excerpt": request.form.get("excerpt", "").strip(),
                "body": body,
                "author": request.form.get("author", "").strip() or "VoxCraft Team",
                "updated_date": request.form.get("updated_date", "").strip() or today,
                "related_tool": request.form.get("related_tool", "").strip().lower(),
                "date": today,
                "publish_date": request.form.get("publish_date", "").strip(),
                "published": request.form.get("published") == "on",
            }
            posts.insert(0, new_post)
            persistence.save_blogs(posts)
            # Stay on the edit screen so the author can place the new image
            if uploaded_image_md:
                return redirect(url_for("admin_blog", edit=new_post["id"]))
        elif action == "update":
            post_id = request.form.get("post_id")
            for p in posts:
                if str(p["id"]) == post_id:
                    body = request.form.get("body", "").strip()
                    if uploaded_image_md:
                        body = (body + "\n\n" + uploaded_image_md).strip()
                    p["title"] = request.form.get("title", "").strip()
                    p["category"] = request.form.get("category", "").strip()
                    p["tags"] = parse_tags(request.form.get("tags", ""))
                    p["excerpt"] = request.form.get("excerpt", "").strip()
                    p["body"] = body
                    p["author"] = request.form.get("author", "").strip() or p.get("author") or "VoxCraft Team"
                    p["updated_date"] = request.form.get("updated_date", "").strip() or dt.datetime.now().strftime("%Y-%m-%d")
                    p["related_tool"] = request.form.get("related_tool", "").strip().lower()
                    p["publish_date"] = request.form.get("publish_date", p.get("publish_date", "")).strip()
                    p["published"] = request.form.get("published") == "on"
                    # date intentionally left as the original publish date —
                    # editing content shouldn't bump a post back to the top
                    # of a date-sorted list as if it were brand new.
            persistence.save_blogs(posts)
            if uploaded_image_md and post_id:
                return redirect(url_for("admin_blog", edit=post_id))
        elif action == "toggle_publish":
            post_id = request.form.get("post_id")
            for p in posts:
                if str(p["id"]) == post_id:
                    p["published"] = not p.get("published", False)
            persistence.save_blogs(posts)
        elif action == "delete":
            post_id = request.form.get("post_id")
            posts = [p for p in posts if str(p["id"]) != post_id]
            persistence.save_blogs(posts)
        return redirect(url_for("admin_blog"))

    edit_id = request.args.get("edit")
    edit_post = None
    if edit_id:
        edit_post = next((p for p in posts if str(p["id"]) == edit_id), None)
    return render_template(
        "admin/blog.html",
        posts=posts,
        edit_post=edit_post,
        uploaded_image_md=uploaded_image_md,
    )



@app.route("/admin/seo", methods=["GET", "POST"])
@admin_required
def admin_seo():
    """Edit title / meta description / H1 (and full body sections for tool
    pages) without touching Python files. Live source of truth is the DB
    (page_content table). Code files remain safe defaults. Covered by the
    existing backup_db.py nightly job.
    """
    import tool_pages
    import seo_pages
    import json as _json

    pages = []
    for slug in tool_pages.TOOL_ORDER + tool_pages.FORMAT_PAGE_ORDER:
        pages.append({
            "id": f"tool:{slug}",
            "kind": "tool",
            "slug": slug,
            "label": tool_pages.TOOL_PAGES[slug].get("h1") or slug,
            "title": tool_pages.TOOL_PAGES[slug].get("title", slug),
        })
    for slug, data in seo_pages.SEO_PAGES.items():
        pages.append({
            "id": f"seo:{slug}",
            "kind": "seo",
            "slug": slug,
            "label": data.get("h1") or slug,
            "title": data.get("title", slug),
        })

    # Export all overrides as downloadable JSON (optional repo snapshot)
    if request.args.get("export") == "1":
        all_overrides = persistence.load_all_page_content()
        from flask import Response
        payload = _json.dumps(all_overrides, ensure_ascii=False, indent=2)
        return Response(
            payload,
            mimetype="application/json",
            headers={
                "Content-Disposition": "attachment; filename=page_content_overrides.json"
            },
        )

    selected_id = request.args.get("page") or (request.form.get("page_id") if request.method == "POST" else None)
    selected = next((p for p in pages if p["id"] == selected_id), None)
    message = None
    error = None

    defaults = {}
    override = {}
    if selected:
        if selected["kind"] == "tool":
            defaults = dict(tool_pages.TOOL_PAGES[selected["slug"]])
        else:
            defaults = dict(seo_pages.SEO_PAGES[selected["slug"]])
        override = persistence.load_page_content(selected["id"]) or {}

    if request.method == "POST":
        action = request.form.get("action")
        page_id = request.form.get("page_id")
        if action == "save" and page_id:
            data = {}
            for key in ("title", "meta_description", "eyebrow", "h1", "sub", "cta_label"):
                val = request.form.get(key)
                if val is not None:
                    data[key] = val.strip()
            for key in ("intro", "how_it_works", "steps", "tips"):
                raw = request.form.get(key)
                if raw is not None:
                    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
                    data[key] = lines
            for key in ("use_cases", "faq"):
                raw = request.form.get(key)
                if raw is not None:
                    pairs = []
                    for ln in raw.splitlines():
                        ln = ln.strip()
                        if not ln:
                            continue
                        if " | " in ln:
                            a, b = ln.split(" | ", 1)
                            pairs.append((a.strip(), b.strip()))
                        else:
                            pairs.append((ln, ""))
                    data[key] = pairs
            ok, msg = persistence.save_page_content(page_id, data)
            if ok:
                message = "Saved. Live pages now use these values."
                override = data
                selected = next((p for p in pages if p["id"] == page_id), selected)
                if selected and selected["kind"] == "tool":
                    defaults = dict(tool_pages.TOOL_PAGES[selected["slug"]])
                elif selected:
                    defaults = dict(seo_pages.SEO_PAGES[selected["slug"]])
            else:
                error = f"Save failed: {msg}"
        elif action == "reset" and page_id:
            ok, msg = persistence.delete_page_content(page_id)
            if ok:
                message = "Override removed. Page is back to the values in the code files."
                override = {}
            else:
                error = f"Reset failed: {msg}"
        elif action == "sync_repo":
            # Batched, manual by design (see github_sync.py docstring) —
            # pushes everything in page_content at once, only when Faisal
            # clicks the button, rather than committing on every save.
            import github_sync
            ok, msg = github_sync.push_overrides_to_repo(persistence.load_all_page_content())
            if ok:
                message = msg
            else:
                error = f"Sync to repo failed: {msg}"

    form = {}
    if selected:
        for key in ("title", "meta_description", "eyebrow", "h1", "sub", "cta_label"):
            form[key] = override.get(key, defaults.get(key, ""))
        for key in ("intro", "how_it_works", "steps", "tips"):
            val = override.get(key, defaults.get(key, []))
            form[key] = "\n".join(val) if isinstance(val, list) else (val or "")
        for key in ("use_cases", "faq"):
            val = override.get(key, defaults.get(key, []))
            if isinstance(val, list):
                lines = []
                for item in val:
                    if isinstance(item, (list, tuple)) and len(item) >= 2:
                        lines.append(f"{item[0]} | {item[1]}")
                    else:
                        lines.append(str(item))
                form[key] = "\n".join(lines)
            else:
                form[key] = val or ""

    has_override = bool(override)
    all_override_count = len(persistence.load_all_page_content())

    return render_template(
        "admin/seo.html",
        pages=pages,
        selected=selected,
        form=form,
        has_override=has_override,
        message=message,
        error=error,
        all_override_count=all_override_count,
    )


@app.route("/admin/notifications", methods=["GET", "POST"])
@admin_required
def admin_notifications():
    """Admin-authored notices — discounts or product updates — shown to
    every visitor via the bell dropdown in the nav, and optionally as a
    dismissible top banner. Same create/edit/toggle/delete shape as
    admin_blog above, plus an opt-in 'email me a copy on publish' checkbox
    that reuses the Resend pattern from notifications.py."""
    anns = persistence.load_announcements()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "create":
            new_ann = {
                "id": str(int(time.time() * 1000)),  # ms precision — two posts in the same second would otherwise collide
                "type": request.form.get("type", "update"),
                "title": request.form.get("title", "").strip(),
                "message": request.form.get("message", "").strip(),
                "link_url": _safe_http_url(request.form.get("link_url", "")),
                "link_text": request.form.get("link_text", "").strip() or "Learn more",
                "banner": request.form.get("banner") == "on",
                "active": request.form.get("active") == "on",
                "expires": request.form.get("expires", "").strip(),
                "created": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
            }
            anns.insert(0, new_ann)
            persistence.save_announcements(anns)
            if new_ann["active"] and request.form.get("email_me") == "on":
                notifications.notify_admin_announcement_published(
                    new_ann["title"], new_ann["type"], new_ann["message"],
                    site_url=request.url_root)
        elif action == "update":
            ann_id = request.form.get("ann_id")
            for a in anns:
                if str(a["id"]) == ann_id:
                    a["type"] = request.form.get("type", "update")
                    a["title"] = request.form.get("title", "").strip()
                    a["message"] = request.form.get("message", "").strip()
                    a["link_url"] = _safe_http_url(request.form.get("link_url", ""))
                    a["link_text"] = request.form.get("link_text", "").strip() or "Learn more"
                    a["banner"] = request.form.get("banner") == "on"
                    a["active"] = request.form.get("active") == "on"
                    a["expires"] = request.form.get("expires", "").strip()
                    # created intentionally untouched — editing shouldn't
                    # bump it back to the top of the newest-first list.
            persistence.save_announcements(anns)
        elif action == "toggle_active":
            ann_id = request.form.get("ann_id")
            for a in anns:
                if str(a["id"]) == ann_id:
                    a["active"] = not a.get("active", False)
            persistence.save_announcements(anns)
        elif action == "delete":
            ann_id = request.form.get("ann_id")
            anns = [a for a in anns if str(a["id"]) != ann_id]
            persistence.save_announcements(anns)
        return redirect(url_for("admin_notifications"))

    edit_id = request.args.get("edit")
    edit_ann = None
    if edit_id:
        edit_ann = next((a for a in anns if str(a["id"]) == edit_id), None)
    return render_template("admin/notifications.html", anns=anns, edit_ann=edit_ann)


@app.route("/admin/pronunciation", methods=["GET", "POST"])
@admin_required
def admin_pronunciation():
    """Global pronunciation dictionary — plain find/say word substitution
    applied to Studio TTS text right before it's sent to edge-tts. Same
    create/edit/delete shape as admin_blog/admin_notifications above.

    Deliberately global rather than per-language/per-voice: one word (a
    brand name, an acronym) is usually mispronounced the same way
    regardless of which voice reads it, so a single shared list avoids
    the same entry needing to be duplicated across every language."""
    entries = persistence.load_pronunciation_dict()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "create":
            new_entry = {
                "id": str(int(time.time() * 1000)),
                "find": request.form.get("find", "").strip(),
                "say": request.form.get("say", "").strip(),
                "match_case": request.form.get("match_case") == "on",
                "note": request.form.get("note", "").strip(),
            }
            if new_entry["find"] and new_entry["say"]:
                entries.insert(0, new_entry)
                persistence.save_pronunciation_dict(entries)
        elif action == "update":
            entry_id = request.form.get("entry_id")
            for e in entries:
                if str(e["id"]) == entry_id:
                    e["find"] = request.form.get("find", "").strip()
                    e["say"] = request.form.get("say", "").strip()
                    e["match_case"] = request.form.get("match_case") == "on"
                    e["note"] = request.form.get("note", "").strip()
            persistence.save_pronunciation_dict(entries)
        elif action == "delete":
            entry_id = request.form.get("entry_id")
            entries = [e for e in entries if str(e["id"]) != entry_id]
            persistence.save_pronunciation_dict(entries)
        return redirect(url_for("admin_pronunciation"))

    edit_id = request.args.get("edit")
    edit_entry = None
    if edit_id:
        edit_entry = next((e for e in entries if str(e["id"]) == edit_id), None)
    return render_template("admin/pronunciation.html", entries=entries, edit_entry=edit_entry)


@app.route("/admin/api-keys", methods=["GET", "POST"])
@admin_required
def admin_api_keys():
    """Issue/revoke developer API keys (see api_keys.py for the full
    design). Deliberately admin-issued rather than self-serve for now —
    the customer pays through the existing manual/Freemius flow, then the
    admin creates the key here, which both persists it (hashed) and emails
    the raw key to the customer in one action. A self-serve signup+billing
    flow can replace the manual creation step later without touching
    api_keys.py's core mechanics."""
    keys = persistence.load_api_keys()
    just_created = None

    if request.method == "POST":
        action = request.form.get("action")
        allowed_api_plans = ("api_free", "api_starter", "api_pro", "api_custom", "api_wholesale")
        if action == "create":
            name = request.form.get("customer_name", "").strip()
            email = request.form.get("customer_email", "").strip().lower()
            plan = request.form.get("plan", "").strip() or "api_starter"
            if plan not in allowed_api_plans:
                plan = "api_starter"
            quota = _safe_int(request.form.get("monthly_char_quota"), 200000, minimum=1, maximum=1_000_000_000)
            billing_mode = request.form.get("billing_mode", "monthly")
            initial_balance = _safe_int(request.form.get("initial_balance"), 0, minimum=0, maximum=10_000_000_000)
            if not name or not email or "@" not in email:
                flash("Name and a valid email are required to create an API key.", "error")
            else:
                result = api_keys.create_api_key(
                    name, email, plan, quota, billing_mode=billing_mode,
                    rpm_limit=_safe_int(request.form.get("rpm_limit"), 0, minimum=0, maximum=100000),
                    max_chars_per_request=_safe_int(request.form.get("max_chars_per_request"), 0, minimum=0,
                                                    maximum=api_keys.MAX_CHARS_PER_REQUEST_CEILING),
                    allowed_voices=request.form.get("allowed_voices", ""),
                    notes=request.form.get("notes", ""))
                if result["record"]["billing_mode"] == "prepaid" and initial_balance > 0:
                    api_keys.top_up_balance(result["record"]["key_hash"], initial_balance)
                just_created = result  # {"raw_key": ..., "record": ...} — shown ONCE on this response only
                sent = notifications.send_api_key_email(
                    email, name, result["raw_key"], plan, quota,
                    billing_mode=result["record"]["billing_mode"], balance=initial_balance)
                if not sent:
                    app.logger.warning(f"API key created for {email} but email delivery failed — raw key must be copied from this page now, it cannot be retrieved again.")
                    flash("Key created but email failed — copy the raw key from this page now.", "error")
                else:
                    flash(f"API key created for {email}.", "ok")
                persistence.append_audit(
                    "admin_api_key_create",
                    f"email={email} plan={plan} quota={quota} mode={result['record']['billing_mode']} "
                    f"rpm={result['record']['rpm_limit']} balance={initial_balance}", actor="admin")
                keys = persistence.load_api_keys()
        elif action == "update_limits":
            key_id = (request.form.get("key_id") or "").strip()
            ok = api_keys.update_key_settings(
                key_id,
                monthly_char_quota=_safe_int(request.form.get("monthly_char_quota"), 200000, minimum=1, maximum=1_000_000_000),
                billing_mode=request.form.get("billing_mode", "monthly"),
                rpm_limit=_safe_int(request.form.get("rpm_limit"), 0, minimum=0, maximum=100000),
                max_chars_per_request=_safe_int(request.form.get("max_chars_per_request"), 0, minimum=0,
                                                maximum=api_keys.MAX_CHARS_PER_REQUEST_CEILING),
                allowed_voices=request.form.get("allowed_voices", ""),
                notes=request.form.get("notes", ""))
            flash("Key settings saved." if ok else "Key not found or save failed.", "ok" if ok else "error")
            if ok:
                persistence.append_audit("admin_api_key_update", f"id={key_id}", actor="admin")
            keys = persistence.load_api_keys()
        elif action == "top_up":
            key_id = (request.form.get("key_id") or "").strip()
            chars = _safe_int(request.form.get("topup_chars"), 0, minimum=0, maximum=10_000_000_000)
            target = next((k for k in keys if str(k["id"]) == key_id), None)
            if not target or chars <= 0:
                flash("Pick a key and enter a positive number of characters.", "error")
            elif not api_keys.is_prepaid(target):
                flash("Top-ups only apply to prepaid keys — switch this key's billing mode to prepaid first.", "error")
            else:
                new_balance = api_keys.top_up_balance(target["key_hash"], chars)
                flash(f"Added {chars:,} characters. New balance: {new_balance:,}.", "ok")
                persistence.append_audit("admin_api_key_topup", f"id={key_id} chars={chars} balance={new_balance}",
                                         actor="admin")
        elif action in ("revoke", "unrevoke", "delete"):
            key_id = (request.form.get("key_id") or "").strip()
            if not key_id:
                flash("Missing key id.", "error")
            elif action == "revoke":
                ok = api_keys.revoke_key(key_id)
                flash("API key revoked." if ok else "Key not found or save failed.", "ok" if ok else "error")
                if ok:
                    persistence.append_audit("admin_api_key_revoke", f"id={key_id}", actor="admin")
            elif action == "unrevoke":
                ok = api_keys.unrevoke_key(key_id)
                flash("API key reactivated." if ok else "Key not found or save failed.", "ok" if ok else "error")
                if ok:
                    persistence.append_audit("admin_api_key_unrevoke", f"id={key_id}", actor="admin")
            elif action == "delete":
                ok = api_keys.delete_key(key_id)
                flash("API key deleted." if ok else "Key not found.", "ok" if ok else "error")
                if ok:
                    persistence.append_audit("admin_api_key_delete", f"id={key_id}", actor="admin")
            keys = persistence.load_api_keys()

    # Attach live usage to each key for display — read-only peek, no lock
    # needed here (see peek_api_key_usage's docstring).
    for k in keys:
        k["usage"] = api_keys.get_usage(k["key_hash"])

    return render_template("admin/api_keys.html", keys=keys, just_created=just_created)


@app.route("/admin/promos", methods=["GET", "POST"])
@admin_required
def admin_promos():
    """Create / enable / disable / delete promo codes and view redemptions."""
    error = success = None
    if request.method == "POST":
        action = request.form.get("action")
        code = request.form.get("code", "")
        if action == "create":
            # Multi-select plans (checkboxes name="plans"); fall back to single "plan"
            selected_plans = request.form.getlist("plans") or [request.form.get("plan", "pro")]
            ok, msg, rec = promo.create_promo(
                code=request.form.get("code", ""),
                promo_type=request.form.get("promo_type", "free"),
                plan=selected_plans,
                duration_months=request.form.get("duration_months", 1),
                discount_percent=request.form.get("discount_percent", 0),
                expires_at=request.form.get("expires_at", ""),
                max_uses=request.form.get("max_uses", 0),
                note=request.form.get("note", ""),
            )
            if ok:
                success = msg
                persistence.append_audit("promo_create", f"{rec.get('code')} type={rec.get('type')}")
            else:
                error = msg
        elif action == "deactivate":
            ok, msg = promo.deactivate_promo(code)
            success = msg if ok else None
            error = None if ok else msg
            if ok:
                persistence.append_audit("promo_deactivate", code)
        elif action == "activate":
            ok, msg = promo.activate_promo(code)
            success = msg if ok else None
            error = None if ok else msg
            if ok:
                persistence.append_audit("promo_activate", code)
        elif action == "delete":
            ok, msg = promo.delete_promo(code)
            success = msg if ok else None
            error = None if ok else msg
            if ok:
                persistence.append_audit("promo_delete", code)
    promos = promo.list_promos()
    redemptions = persistence.load_promo_redemptions()
    redemptions.sort(key=lambda r: r.get("redeemed_at", ""), reverse=True)
    today = dt.datetime.now().strftime("%Y-%m-%d")
    soon = (dt.datetime.now() + dt.timedelta(days=7)).strftime("%Y-%m-%d")
    return render_template(
        "admin/promos.html",
        promos=promos,
        redemptions=redemptions,
        today=today,
        soon=soon,
        error=error,
        success=success,
    )


@app.route("/redeem", methods=["GET", "POST"])
def redeem_promo():
    """Public page: redeem a free-plan promo code (one-time per email + device)."""
    if request.method == "GET":
        return render_template("redeem.html", code=request.args.get("code", ""))

    limited = promo.check_redeem_rate_limit(request)
    if limited:
        return render_template("redeem.html", error=limited,
                               code=request.form.get("code", ""),
                               name=request.form.get("name", ""),
                               email=request.form.get("email", ""))

    code = request.form.get("code", "")
    name = request.form.get("name", "")
    email = request.form.get("email", "")
    site_url = request.url_root.rstrip("/")
    ok, msg, result = promo.redeem_free(code, email, name, request, site_url=site_url)
    if ok:
        persistence.append_audit("promo_redeem_free", f"{code} → {email}", actor=email)
        return render_template("redeem.html", success=msg, result=result)
    return render_template(
        "redeem.html",
        error=msg,
        code=code,
        name=name,
        email=email,
    )


@app.route("/api/promo/validate", methods=["POST"])
def api_promo_validate():
    """Live discount validation for the upgrade page (AJAX). Does NOT consume the code."""
    data = request.get_json(silent=True) or {}
    code = data.get("code") or request.form.get("code", "")
    email = data.get("email") or request.form.get("email", "")
    ok, msg, rec = promo.validate_for_discount(code, email, request)
    if not ok:
        return jsonify({"ok": False, "message": msg})
    return jsonify({
        "ok": True,
        "message": msg,
        "discount_percent": rec.get("discount_percent", 0),
    })


@app.route("/resend-key", methods=["GET", "POST"])
def resend_key():
    """Self-serve: customer enters email + last 4 of txn ID (or full key prefix)
    to have their license / API key re-emailed."""
    if request.method == "GET":
        return render_template("resend_key.html")

    email = (request.form.get("email") or "").strip().lower()
    hint = (request.form.get("hint") or "").strip()
    if not email or "@" not in email:
        return render_template("resend_key.html", error="Enter a valid email.")
    if len(hint) < 4:
        return render_template("resend_key.html", error="Enter at least the last 4 characters of your transaction ID or license key.", email=email)

    # Look up license keys by email
    keys = persistence.load_license_keys()
    matched_keys = []
    for k, info in keys.items():
        if (info.get("customer_email") or "").strip().lower() != email:
            continue
        if not licensing.is_subscription_active(info) or info.get("revoked"):
            continue
        # Soft match: hint appears in key or in any stored txn-like field
        blob = (k + " " + str(info.get("freemius_license_id", ""))).upper()
        if hint.upper() in blob or blob.endswith(hint.upper()):
            matched_keys.append(k)

    # Also check pro requests for txn_id match
    if not matched_keys:
        for r in persistence.load_requests():
            if (r.get("email") or "").strip().lower() != email:
                continue
            txn = (r.get("txn_id") or "")
            if hint.lower() in txn.lower() or txn.lower().endswith(hint.lower()):
                # Find key created for this request if any
                for k, info in keys.items():
                    if (info.get("customer_email") or "").strip().lower() == email and licensing.is_subscription_active(info):
                        matched_keys.append(k)
                        break

    sent_any = False
    if matched_keys:
        name = "Customer"
        for k, info in keys.items():
            if k in matched_keys:
                name = info.get("customer_name") or name
                break
        for k in matched_keys[:3]:
            if notifications.send_key_email(email, name, k):
                sent_any = True
        persistence.append_audit("resend_key", f"{email} keys={len(matched_keys)}", actor=email)

    # API keys
    api_matched = False
    for ak in persistence.load_api_keys():
        if (ak.get("customer_email") or "").strip().lower() == email and ak.get("active"):
            # We cannot re-show the raw key (hashed at rest). Tell them to contact support
            # or we email a note that they already have an active key.
            api_matched = True
            break

    if sent_any:
        return render_template("resend_key.html", success="If a matching active license was found, the key has been re-sent to your email.")
    if api_matched and not matched_keys:
        return render_template("resend_key.html", success="You have an active API key on this email. For security the full key cannot be re-displayed; contact support if you lost it.")
    # Always show generic success to avoid email enumeration
    return render_template("resend_key.html", success="If a matching active license was found, the key has been re-sent to your email.")


@app.route("/request-status", methods=["GET", "POST"])
def request_status():
    """Self-serve: customer checks payment / pro-request status without emailing admin."""
    if request.method == "GET":
        return render_template("request_status.html")

    email = (request.form.get("email") or "").strip().lower()
    hint = (request.form.get("hint") or "").strip()
    if not email or "@" not in email:
        return render_template("request_status.html", error="Enter the email you used when paying.")
    if len(hint) < 4:
        return render_template(
            "request_status.html",
            error="Enter your request ID (REQ-…) or at least 4 characters of the transaction ID.",
            email=email,
        )

    matches = []
    for r in persistence.load_requests():
        if (r.get("email") or "").strip().lower() != email:
            continue
        rid = (r.get("id") or "")
        txn = (r.get("txn_id") or "")
        if hint.upper() in rid.upper() or hint.lower() in txn.lower() or txn.lower().endswith(hint.lower()):
            matches.append(r)

    if not matches:
        # Generic — avoid confirming whether email exists
        return render_template(
            "request_status.html",
            not_found=True,
            email=email,
        )

    # Newest first
    matches.sort(key=lambda x: x.get("date", ""), reverse=True)
    results = []
    for r in matches[:5]:
        status = r.get("status", "pending")
        if status == "approved":
            msg = "Approved — your license key was emailed. Activate it on the Activate page."
        elif status == "rejected":
            msg = r.get("reject_reason") or "Rejected. Fix the issue and submit a new payment request."
        elif status in ("pending", "payment_pending"):
            msg = "Under review. You’ll get an email when it’s approved (usually within a day)."
        else:
            msg = f"Status: {status}"
        results.append({
            "id": r.get("id"),
            "date": r.get("date"),
            "status": status,
            "plan": r.get("plan_requested", "pro"),
            "message": msg,
            "auto_approved": r.get("auto_approved"),
        })
    return render_template("request_status.html", results=results, email=email)


@app.route("/unlock-device", methods=["GET", "POST"])
def unlock_device():
    """Self-serve device unlock: prove you own the key (key + matching email)
    → we email a one-time link → clicking it clears the device lock so the
    key can be activated on the new device."""
    if request.method == "GET":
        return render_template(
            "unlock_device.html",
            prefill_key=request.args.get("key", ""),
        )

    key = (request.form.get("license_key") or "").strip()
    email = (request.form.get("email") or "").strip().lower()
    if not key or not email or "@" not in email:
        return render_template(
            "unlock_device.html",
            error="Enter your license key and the email on the license.",
            prefill_key=key,
            email=email,
        )

    # Resolve internal key (supports Freemius keys that wrap an internal one)
    keys = persistence.load_license_keys()
    info = keys.get(key)
    if not info:
        # Maybe they typed a Freemius id — find by freemius_license_id or email
        for k, v in keys.items():
            if (v.get("freemius_license_id") or "") == key:
                key, info = k, v
                break
            if (v.get("customer_email") or "").strip().lower() == email and licensing.is_subscription_active(v):
                # Don't auto-pick by email alone when key doesn't match — too loose
                pass

    # Generic response either way (no enumeration)
    generic_ok = (
        "If the key and email match an active license, we sent an unlock link. "
        "Check your inbox (and spam). The link works once and expires in 1 hour."
    )

    if not info or not licensing.is_subscription_active(info) or info.get("revoked"):
        return render_template("unlock_device.html", success=generic_ok)

    stored_email = (info.get("customer_email") or "").strip().lower()
    if stored_email != email:
        return render_template("unlock_device.html", success=generic_ok)

    # Create one-time unlock token (1 hour)
    token = secrets.token_urlsafe(32)
    expires = (dt.datetime.now() + dt.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    persistence.set_password_token(token, {
        "email": email,
        "key": key,
        "expires_at": expires,
        "purpose": "device_unlock",
    })
    unlock_url = request.url_root.rstrip("/") + url_for("confirm_unlock_device", token=token)
    name = info.get("customer_name") or "there"
    sent = notifications.send_device_unlock_email(email, name, unlock_url)
    if not sent:
        # Still show generic; log for admin
        app.logger.warning(f"Device unlock email failed for {email} key={key[:12]}…")
    persistence.append_audit("device_unlock_requested", f"{email} key={key[:16]}…", actor=email)
    return render_template("unlock_device.html", success=generic_ok)


@app.route("/unlock-device/confirm/<token>", methods=["GET"])
def confirm_unlock_device(token):
    """One-time link from email: clear device lock on the key."""
    record = persistence.get_password_token(token)
    if not record or record.get("purpose") != "device_unlock":
        return render_template("unlock_device.html", error="This unlock link is invalid or has already been used.")
    try:
        exp = dt.datetime.strptime(record.get("expires_at", ""), "%Y-%m-%d %H:%M:%S")
        if dt.datetime.now() > exp:
            persistence.delete_password_token(token)
            return render_template("unlock_device.html", error="This unlock link has expired. Request a new one.")
    except ValueError:
        persistence.delete_password_token(token)
        return render_template("unlock_device.html", error="This unlock link is invalid.")

    key = record.get("key", "")
    ok = licensing.reset_device_lock(key)
    persistence.delete_password_token(token)  # single-use
    if not ok:
        return render_template("unlock_device.html", error="Could not unlock that key. Contact support.")
    persistence.append_audit("device_unlock_confirmed", f"key={key[:16]}…", actor=record.get("email", ""))
    return render_template(
        "unlock_device.html",
        success=(
            "Device lock cleared. On this device, open Activate, enter your license key, "
            "and you should be good to go."
        ),
        show_activate=True,
    )


@app.route("/admin/audit")
@admin_required
def admin_audit():
    rows = persistence.load_audit_log(200)
    return render_template("admin/audit.html", rows=rows)


@app.route("/admin/errors", methods=["GET", "POST"])
@admin_required
def admin_errors():
    """Technical + generative failures recorded from the live site."""
    if request.method == "POST" and request.form.get("action") == "clear":
        n = persistence.clear_site_errors()
        flash(f"Cleared {n} error entries.", "ok")
        return redirect(url_for("admin_errors"))
    cat = (request.args.get("category") or "").strip() or None
    rows = persistence.load_site_errors(limit=200, category=cat)
    last24 = persistence.count_site_errors(24)
    return render_template(
        "admin/errors.html",
        rows=rows,
        category=cat or "",
        last24=last24,
        categories=["tts", "clone", "music", "transcribe", "tools", "api", "limit", "system"],
    )


@app.route("/api/announcements")
def api_announcements():
    """Public, unauthenticated — the bell dropdown and top banner fetch
    this on every page load. Deliberately returns only the fields the
    frontend needs, not the raw DB rows.

    BUG FIX: this never set Cache-Control, so a browser could legitimately
    serve a stale cached copy of this GET response on a later page load —
    e.g. testing Free, then activating Pro on the SAME device/browser
    minutes later, could still show the old response. Explicit no-store
    guarantees every page load gets the current announcement list."""
    live = persistence.load_active_announcements()
    resp = jsonify([{
        "id": a["id"],
        "type": a.get("type", "update"),
        "title": a.get("title", ""),
        "message": a.get("message", ""),
        "link_url": a.get("link_url", ""),
        "link_text": a.get("link_text", "Learn more"),
        "banner": bool(a.get("banner")),
        "created": a.get("created", ""),
    } for a in live])
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/ads.txt")
def ads_txt():
    """AdSense site-verification / IAB ads.txt. Defaults to Faisal's actual
    publisher ID so this works even if ADSENSE_PUBLISHER_ID isn't set on
    the server — that env-var gap is what caused AdSense to report
    'Not found' on Aug 7, 2026. Still override-able via env var if the
    publisher ID ever needs to change without a code deploy.
    Must be served at the domain root, exactly at /ads.txt — Google checks
    this exact path, not /static/ads.txt.
    """
    pub_id = os.environ.get("ADSENSE_PUBLISHER_ID", "pub-3088581560119805")
    content = f"google.com, {pub_id}, DIRECT, f08c47fec0942fa0\n"
    return Response(content, mimetype="text/plain")


@app.route("/ads/slot/<slot>")
def ads_slot(slot):
    """Standalone minimal HTML pages for each ad placement, embedded via
    <iframe>. This is the Flask equivalent of Streamlit's components.html()
    iframe isolation — necessary because Adsterra's invoke.js is hardcoded to
    look for one exact container ID (container-5b0c617f15e7e87967b22cafcc23e1b7)
    for every placement. Embedding that same ID directly in the page multiple
    times (banner + sticky footer + interstitial all at once) causes duplicate-ID
    conflicts and the ad script only finds the first one. Iframes give each
    placement its own document, exactly like the original's isolation."""
    if is_pro():
        return "", 204
    templates_map = {
        "banner": "ads/slot_banner.html",
        "sticky_footer": "ads/slot_sticky_footer.html",
        "native_banner": "ads/slot_banner.html",
        "interstitial": "ads/slot_interstitial.html",
    }
    tpl = templates_map.get(slot)
    if not tpl:
        return "", 404
    return render_template(tpl)


@app.route("/webhook/freemius", methods=["POST"])
def freemius_webhook():
    """Freemius server-to-server webhook — this is what actually keeps a
    recurring subscriber's access alive past the first 30 days. Complements
    fs_callback (which only handles the customer's browser landing back
    after the FIRST purchase) — this route handles every renewal after that,
    with no browser involved at all.

    Set up in Freemius: Developer Dashboard → your product → Webhooks →
    Listeners → Add Webhook → URL: https://<your-domain>/webhook/freemius →
    select at minimum: license.extended, license.cancelled, license.expired.

    SECURITY: FREEMIUS_SECRET_KEY must be set. Without it, anyone who can
    POST to this URL could extend/revoke arbitrary licenses. We refuse to
    process mutating events when the secret is missing (returns 503).
    """
    import hmac as _hmac
    import hashlib as _hashlib

    secret = (licensing.FREEMIUS_SECRET_KEY or "").strip()
    if not secret:
        app.logger.error("Freemius webhook received but FREEMIUS_SECRET_KEY is not set — refusing to process.")
        return jsonify({"error": "Webhook not configured (missing FREEMIUS_SECRET_KEY)."}), 503

    signature = request.headers.get("X-Signature", "")
    if not signature:
        return jsonify({"error": "Missing signature"}), 401
    expected = _hmac.new(secret.encode(), request.get_data(), _hashlib.sha256).hexdigest()
    if not _hmac.compare_digest(signature, expected):
        return jsonify({"error": "Invalid signature"}), 401

    data = request.get_json(silent=True) or {}
    event_type = data.get("event", data.get("type", ""))
    license_obj = (data.get("objects") or {}).get("license") or {}
    freemius_license_id = str(license_obj.get("id", ""))
    new_expiration = license_obj.get("expiration", "")

    if event_type not in ("license.extended", "license.cancelled", "license.expired"):
        return jsonify({"success": True, "ignored": event_type}), 200

    if not freemius_license_id:
        return jsonify({"error": "No license id in payload"}), 400

    # Try both product lines: this one freemius_license_id will only ever
    # match a record in ONE of them (browser Pro/Pro+ license vs. Developer
    # API key), so the other call is always a harmless not_an_api_key /
    # no-op — cheaper than branching on plan_id here to guess which one,
    # and keeps this webhook the single place both products stay in sync
    # on cancellation/renewal without any admin action.
    app_result = licensing.sync_license_from_freemius_event(freemius_license_id, event_type, new_expiration)
    api_result = api_keys.sync_key_from_freemius_event(freemius_license_id, event_type)
    success = app_result.get("success") or api_result.get("success")
    return jsonify({"app_license": app_result, "api_key": api_result}), (200 if success else 404)


def _provision_paid_account(email: str, name: str, product_label: str):
    """Shared by fs_callback, fs_callback_api, and the manual /upgrade
    admin approval below — the three places a customer becomes a paying
    customer. Creates the account if one doesn't exist yet (idempotent —
    a renewal or a second purchase just returns the existing account
    untouched) and, ONLY for a brand-new account, emails a 'set your
    password' link. Never called from the free tier (self-serve API
    signup, free voices) by design — those stay accountless."""
    email = (email or "").strip()
    if not email or "@" not in email:
        return
    record, is_new = accounts.find_or_create_user(email, name)
    if is_new:
        token = accounts.issue_token(email, "set")
        set_url = request.url_root.rstrip("/") + url_for("set_password", token=token)
        notifications.send_account_setup_email(email, record.get("name", name), set_url, product_label)


@app.route("/fs-callback")
def fs_callback():
    """Freemius redirects the customer's browser here after a successful
    checkout (appends ?license_id=X&email=Y as real query params — this is
    NOT a webhook, the customer's own browser lands on this page). Ported
    from the original app's fs_callback page: verify with Freemius, mint (or
    reuse) an internal key, show it with an inline Activate button.

    IMPORTANT — this only works if Freemius is configured to redirect here:
    in your Freemius checkout link settings, set the after-purchase redirect
    URL to https://<your-domain>/fs-callback. Without that, customers land
    on Freemius's own generic thank-you page instead of this one.
    """
    fs_license_id = request.args.get("license_id", "")
    fs_email = request.args.get("email", "")

    if not fs_license_id:
        return render_template("fs_callback.html", error="no_license_id")

    verify_result = licensing.verify_freemius_license(fs_license_id)

    if not verify_result.get("valid"):
        return render_template("fs_callback.html", error="not_verified",
                                license_id=fs_license_id,
                                verify_error=verify_result.get("error", "unknown"))

    # Reuse an existing internal key if this Freemius license was already
    # converted before (e.g. customer refreshed this page)
    keys = persistence.load_license_keys()
    existing_key = next((k for k, v in keys.items() if v.get("freemius_license_id") == fs_license_id), None)

    if existing_key:
        license_key = existing_key
    else:
        limits = persistence.load_limits()
        # BUG FIX: this used to hardcode subscription_type="monthly" (a
        # blind 30-day expiry) regardless of what the customer actually
        # bought. Freemius already knows the real billing cycle — verify_result
        # carries its actual `expires_at` — so an annual purchase was getting
        # cut off after 30 days instead of a year, until the next webhook
        # happened to correct it (which for an annual plan could be
        # ~11 months away). Passing that real expiry through directly fixes
        # both monthly and annual the same way, with no separate code path.
        license_key = licensing.create_subscription_key(
            customer_name=verify_result.get("customer_name") or "Pro User",
            customer_email=verify_result.get("customer_email") or fs_email,
            subscription_type="recurring",
            expires_at=verify_result.get("expires_at", ""),
            freemius_license_id=fs_license_id,
            amount_paid=limits.get("PRO_PRICE_PKR", 0),
            plan=verify_result.get("plan", "pro"),
        )

    _provision_paid_account(
        verify_result.get("customer_email") or fs_email,
        verify_result.get("customer_name") or "Pro User",
        "VoxCraft Pro+" if verify_result.get("plan") == "pro_plus" else "VoxCraft Pro",
    )

    return render_template("fs_callback.html", success=True, license_key=license_key)


@app.route("/fs-callback/activate", methods=["POST"])
def fs_callback_activate():
    """The inline 'Activate Pro Now' button on the fs_callback success page."""
    key = request.form.get("license_key", "").strip()
    result = licensing.activate_vox_license(key, request)
    if result.get("valid"):
        session["license_key"] = key
        return redirect(url_for("studio"))
    return render_template("fs_callback.html", success=True, license_key=key,
                            activate_error=result.get("error", "Activation failed."))


@app.route("/fs-callback/api")
def fs_callback_api():
    """The Developer API's equivalent of fs_callback — where a customer's
    browser lands after paying for API Starter or API Pro through Freemius.
    Verifies the license, mints (or reuses, if they refresh this page) an
    API key, emails it, and shows it once inline. This is the piece that
    makes the paid side of the API actually self-serve: previously a
    payment here still required Faisal to manually create the key in
    /admin/api-keys afterward — now that step is gone for the Starter/Pro
    tiers specifically (Custom/negotiated plans still go through admin).

    Requires a SECOND Freemius checkout link setup step, same as Pro+: in
    Freemius, the API Starter and API Pro plans each need their own
    checkout link configured to redirect here (?license_id=X&email=Y) after
    purchase, same as /fs-callback is for the app's Pro/Pro+ plans."""
    fs_license_id = request.args.get("license_id", "")
    fs_email = request.args.get("email", "")

    if not fs_license_id:
        return render_template("fs_callback_api.html", error="no_license_id")

    lim = persistence.load_limits()
    verify_result = licensing.verify_freemius_api_license(
        fs_license_id,
        api_starter_quota=int(lim.get("API_STARTER_QUOTA", 200000)),
        api_pro_quota=int(lim.get("API_PRO_QUOTA", 1000000)),
    )

    if not verify_result.get("valid"):
        return render_template("fs_callback_api.html", error="not_verified",
                                license_id=fs_license_id,
                                verify_error=verify_result.get("error", "unknown"))

    # Idempotent: if this Freemius license already minted a key (e.g. the
    # customer refreshed this page), don't mint a second one — the raw key
    # can't be shown again, so just confirm it was already sent.
    existing = api_keys.find_key_by_freemius_id(fs_license_id)
    if existing:
        _provision_paid_account(existing.get("customer_email", fs_email), existing.get("customer_name", "API Customer"),
                                 f"VoxCraft Developer API — {existing.get('plan', 'api')}")
        return render_template("fs_callback_api.html", success=True, already_issued=True,
                                customer_email=existing.get("customer_email", fs_email),
                                plan=existing.get("plan"), quota=existing.get("monthly_char_quota"))

    plan = verify_result["plan"]
    quota = verify_result["quota"]
    customer_email = verify_result.get("customer_email") or fs_email
    customer_name = verify_result.get("customer_name") or "API Customer"

    result = api_keys.create_api_key(customer_name, customer_email, plan, quota,
                                      freemius_license_id=fs_license_id)
    sent = notifications.send_api_key_email(customer_email, customer_name, result["raw_key"], plan, quota)
    if not sent:
        app.logger.warning(f"Auto-issued API key for {customer_email} but email delivery failed.")

    _provision_paid_account(customer_email, customer_name, f"VoxCraft Developer API — {plan}")

    return render_template("fs_callback_api.html", success=True, raw_key=result["raw_key"],
                            plan=plan, quota=quota, customer_email=customer_email)


CUSTOMER_LOGIN_MAX_ATTEMPTS = 8
CUSTOMER_LOGIN_WINDOW_MINUTES = 15
CUSTOMER_LOGIN_LOCKOUT_MINUTES = 15


def account_required(view_func):
    from functools import wraps

    @wraps(view_func)
    def wrapper(*args, **kwargs):
        if not session.get("account_email"):
            # next= only allows relative paths (open-redirect safe).
            next_path = request.path if request.path.startswith("/") else ""
            return redirect(url_for("account_login", next=next_path or None))
        return view_func(*args, **kwargs)

    return wrapper


@app.route("/login", methods=["GET", "POST"])
def account_login():
    """Site login for paid customers *and* the site admin.

    Admin is not a separate password gate: if ADMIN_EMAIL is configured and
    this login's email matches it, the session becomes admin + Pro+ (see
    is_site_admin / _license_context). Everyone else is a normal account.
    No self-serve sign-up — accounts are created by payment or by the
    ADMIN_EMAIL bootstrap (_ensure_admin_account).
    """
    _ensure_admin_account()

    if request.method == "GET":
        # Already admin? Honour next=/admin without re-prompting.
        if is_site_admin():
            next_url = _safe_next_url(
                request.args.get("next") or "",
                default=url_for("account_dashboard"),
            )
            return redirect(next_url)
        return render_template("account_login.html")

    ip_hash = "login:" + usage_tracking.hash_ip(usage_tracking.get_client_ip(request))
    now = dt.datetime.now()
    record = persistence.get_login_attempts(ip_hash)

    locked_until_str = record.get("locked_until")
    if locked_until_str:
        locked_until = dt.datetime.strptime(locked_until_str, "%Y-%m-%d %H:%M:%S")
        if now < locked_until:
            remaining_min = max(1, int((locked_until - now).total_seconds() // 60) + 1)
            return render_template("account_login.html",
                                    error=f"Too many failed attempts. Try again in {remaining_min} minute(s).")

    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    user = accounts.verify_login_identifier(email, password)

    # Admin recovery: if this is ADMIN_EMAIL and the submitted password
    # matches ADMIN_PASSWORD (env), accept login even when the stored
    # account hash is missing or different. Keeps the owner from being
    # locked out after switching to account-based admin. Also syncs the
    # account hash so subsequent logins work with the same password.
    if not user and ADMIN_EMAIL and ADMIN_PASSWORD and _emails_equal(email, ADMIN_EMAIL):
        # Length-safe constant-time compare (padding both sides avoids
        # compare_digest ValueError on different lengths).
        a = password.encode("utf-8")
        b = ADMIN_PASSWORD.encode("utf-8")
        pad = max(len(a), len(b))
        password_ok = hmac.compare_digest(a.ljust(pad, b"\0"), b.ljust(pad, b"\0")) and len(a) == len(b)
        if password_ok:
            accounts.find_or_create_user(ADMIN_EMAIL, "Admin")
            accounts.set_password(ADMIN_EMAIL, ADMIN_PASSWORD)
            user = accounts.find_user(ADMIN_EMAIL) or {"email": ADMIN_EMAIL, "name": "Admin"}

    if user:
        persistence.clear_login_attempts(ip_hash)
        # Session fixation hardening on privilege boundary (login).
        session.clear()
        session.permanent = True
        session["csrf_token"] = secrets.token_hex(32)
        session["account_email"] = (user.get("email") or email).strip().lower()
        # Mark admin only when email matches ADMIN_EMAIL — re-checked live
        # by is_site_admin() on every request; this flag is a convenience
        # for templates / audit, not the security boundary.
        if _emails_equal(session["account_email"], ADMIN_EMAIL):
            session["admin_authed"] = True
            try:
                persistence.append_audit("admin_login", f"email={session['account_email']}",
                                         actor=session["account_email"])
            except Exception:
                pass
        default_next = (
            url_for("admin_dashboard")
            if session.get("admin_authed")
            else url_for("account_dashboard")
        )
        next_url = _safe_next_url(request.args.get("next") or "", default=default_next)
        return redirect(next_url)

    first_attempt_str = record.get("first_attempt")
    if first_attempt_str:
        first_attempt = dt.datetime.strptime(first_attempt_str, "%Y-%m-%d %H:%M:%S")
        if (now - first_attempt).total_seconds() > CUSTOMER_LOGIN_WINDOW_MINUTES * 60:
            record = {}
    count = record.get("count", 0) + 1
    new_record = {"count": count, "first_attempt": record.get("first_attempt", now.strftime("%Y-%m-%d %H:%M:%S"))}
    if count >= CUSTOMER_LOGIN_MAX_ATTEMPTS:
        new_record["locked_until"] = (now + dt.timedelta(minutes=CUSTOMER_LOGIN_LOCKOUT_MINUTES)).strftime("%Y-%m-%d %H:%M:%S")
    persistence.set_login_attempts(ip_hash, new_record)

    if count >= CUSTOMER_LOGIN_MAX_ATTEMPTS:
        return render_template("account_login.html",
                                error=f"Too many failed attempts. Try again in {CUSTOMER_LOGIN_LOCKOUT_MINUTES} minutes.")
    # Deliberately identical whether the email doesn't exist, has no
    # password set yet, or the password is wrong — so this can't be used
    # to check which emails are customers.
    return render_template("account_login.html", error="Incorrect email or password.")


@app.route("/logout")
def account_logout():
    session.clear()
    session.permanent = True
    session["csrf_token"] = secrets.token_hex(32)
    return redirect(url_for("landing"))


@app.route("/account")
@account_required
def account_dashboard():
    email = session["account_email"]
    user = accounts.find_user(email)
    license_key = licensing.find_key_by_email(email)
    license_info = licensing.check_vox_license(license_key) if license_key else {"valid": False}
    # Site admin: always show Pro+ on the account page (matches nav / is_pro).
    if is_site_admin():
        license_info = {
            "valid": True,
            "plan": "pro_plus",
            "name": (user.get("name") if user else "") or "Admin",
        }
        if not license_key:
            license_key = "(admin — full Pro+ access, no license key required)"
    # Fallback: if the account has no key linked by email (common for
    # hand-created admin keys that left customer_email blank) but this
    # browser session has an activated license_key that is valid, show
    # that instead — matches what is_pro()/get_plan() already report in
    # the nav. Also opportunistically backfill the key's customer_email
    # so the next /account load resolves via the normal path.
    elif not license_info.get("valid"):
        session_key = (session.get("license_key") or "").strip()
        if session_key:
            session_info = licensing.check_vox_license(session_key)
            if session_info.get("valid"):
                license_key = session_key
                license_info = session_info
                try:
                    licensing.update_key_customer(session_key, customer_email=email)
                except Exception:
                    pass
    api_key_records = api_keys.find_keys_by_email(email)
    plan_usage = pro_usage_summary(license_key, license_info.get("plan", "")) if license_info.get("valid") else {}
    usage_near = False
    usage_full = False
    for bucket in (plan_usage or {}).values():
        lim = int(bucket.get("limit") or 0)
        used = int(bucket.get("used") or 0)
        if lim <= 0:
            continue
        if used >= lim:
            usage_full = True
        elif used * 100 >= lim * 80:
            usage_near = True
    return render_template("account.html", user=user, license_key=license_key,
                            license_info=license_info, api_key_records=api_key_records,
                            plan_usage=plan_usage, usage_near=usage_near, usage_full=usage_full)


def _save_account_avatar(file_storage):
    """Save an uploaded profile photo into static/avatars/ and return the
    public URL path, or None if missing/invalid. Same pattern as
    _save_blog_image in admin_blog, capped at 1 MB per the account.html
    hint text (vs. blog's 4 MB)."""
    if not file_storage or not getattr(file_storage, "filename", None):
        return None
    filename = secure_filename(file_storage.filename)
    if not filename:
        return None
    ext = os.path.splitext(filename)[1].lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        return None
    data = file_storage.read()
    if not data or len(data) > 1 * 1024 * 1024:
        return None
    avatar_dir = os.path.join(app.static_folder or "static", "avatars")
    os.makedirs(avatar_dir, exist_ok=True)
    unique = f"{int(time.time())}_{secrets.token_hex(4)}{ext}"
    dest = os.path.join(avatar_dir, unique)
    with open(dest, "wb") as f:
        f.write(data)
    return f"/static/avatars/{unique}"


@app.route("/account/profile", methods=["POST"])
@account_required
def account_profile():
    """Saves the profile panel on /account (display name, username, phone,
    avatar). Username uniqueness is enforced atomically in
    accounts.update_profile() -> persistence.reserve_username(), so this
    route just surfaces whatever error (if any) that call returns."""
    email = session["account_email"]

    avatar_url = None
    uploaded_url = _save_account_avatar(request.files.get("avatar"))
    if uploaded_url:
        avatar_url = uploaded_url
    else:
        typed_url = (request.form.get("avatar_url") or "").strip()
        if typed_url:
            avatar_url = typed_url

    record, username_error = accounts.update_profile(
        email,
        name=request.form.get("name"),
        username=request.form.get("username"),
        phone=request.form.get("phone"),
        avatar_url=avatar_url,
    )
    if not record:
        flash("Account not found.", "error")
    elif username_error:
        flash(username_error, "error")
    else:
        flash("Profile updated.", "ok")
    return redirect(url_for("account_dashboard"))


@app.route("/account/password", methods=["POST"])
@account_required
def account_password():
    """Saves the password panel on /account."""
    email = session["account_email"]
    current_password = request.form.get("current_password", "")
    new_password = request.form.get("new_password", "")
    new_password2 = request.form.get("new_password2", "")
    if new_password != new_password2:
        flash("New passwords do not match.", "error")
        return redirect(url_for("account_dashboard"))
    ok, error = accounts.change_password(email, current_password, new_password)
    flash("Password updated." if ok else (error or "Could not update password."),
          "ok" if ok else "error")
    return redirect(url_for("account_dashboard"))


@app.route("/account/rotate-api-key", methods=["POST"])
@account_required
def account_rotate_api_key():
    """Customer-initiated key rotation from their own dashboard — old key
    stops working immediately, new one is emailed the same way a freshly
    issued key is. Only allowed on a key that's actually theirs, checked
    by email match rather than trusting the posted key_id blindly."""
    email = session["account_email"]
    key_id = request.form.get("key_id", "")
    owned = [k for k in api_keys.find_keys_by_email(email) if str(k["id"]) == key_id]
    if not owned:
        return redirect(url_for("account_dashboard"))
    result = api_keys.rotate_key(key_id)
    if result:
        _rot_usage = api_keys.get_usage(result["record"]["key_hash"])
        notifications.send_api_key_email(email, owned[0].get("customer_name", "Customer"),
                                          result["raw_key"], result["record"]["plan"],
                                          result["record"]["monthly_char_quota"],
                                          billing_mode=result["record"].get("billing_mode"),
                                          balance=_rot_usage.get("balance", 0))
    return redirect(url_for("account_dashboard"))


@app.route("/set-password/<token>", methods=["GET", "POST"])
def set_password(token):
    """Handles the initial 'welcome, set your password' link sent by
    _provision_paid_account. GET only PEEKS at the token (doesn't mark it
    used) — email clients and security scanners routinely pre-fetch links
    via GET, and a single-use token consumed by that automated fetch
    would lock the real customer out before they ever clicked it. Only
    the actual POST (submitting the password) consumes it, mirroring
    reset_password below."""
    if request.method == "GET":
        record = persistence.get_password_token(token)
        if not record or record.get("used") or record.get("purpose") != "set":
            return render_template("set_password.html", error="This link is invalid or has expired.", mode="set")
        try:
            expired = dt.datetime.fromisoformat(record["expires_at"]) < dt.datetime.now()
        except Exception:
            expired = True
        if expired:
            return render_template("set_password.html", error="This link is invalid or has expired.", mode="set")
        return render_template("set_password.html", email=record["email"], mode="set", token=token)

    token_info = accounts.consume_token(token)
    if not token_info or token_info.get("purpose") != "set":
        return render_template("set_password.html", error="This link is invalid or has expired.", mode="set")
    password = request.form.get("password", "")
    if len(password) < 8:
        return render_template("set_password.html", email=token_info["email"], mode="set", token=token,
                                error="Password must be at least 8 characters.")
    accounts.set_password(token_info["email"], password)
    session["account_email"] = token_info["email"]
    return redirect(url_for("account_dashboard"))


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "GET":
        return render_template("forgot_password.html")
    email = request.form.get("email", "").strip().lower()
    user = accounts.find_user(email)
    if user:
        token = accounts.issue_token(email, "reset")
        reset_url = request.url_root.rstrip("/") + url_for("reset_password", token=token)
        notifications.send_password_reset_email(email, user.get("name", "Customer"), reset_url)
    # Same message whether or not the email has an account — avoids
    # confirming to an outside guesser which emails are paying customers.
    return render_template("forgot_password.html", submitted=True)


@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    if request.method == "GET":
        record = persistence.get_password_token(token)
        if not record or record.get("used") or record.get("purpose") != "reset":
            return render_template("set_password.html", error="This link is invalid or has expired.", mode="reset")
        try:
            expired = dt.datetime.fromisoformat(record["expires_at"]) < dt.datetime.now()
        except Exception:
            expired = True
        if expired:
            return render_template("set_password.html", error="This link is invalid or has expired.", mode="reset")
        return render_template("set_password.html", email=record["email"], mode="reset", token=token)

    token_info = accounts.consume_token(token)
    if not token_info or token_info.get("purpose") != "reset":
        return render_template("set_password.html", error="This link is invalid or has expired.", mode="reset")
    password = request.form.get("password", "")
    if len(password) < 8:
        return render_template("set_password.html", email=token_info["email"], mode="reset", token=token,
                                error="Password must be at least 8 characters.")
    accounts.set_password(token_info["email"], password)
    session["account_email"] = token_info["email"]
    return redirect(url_for("account_dashboard"))


@app.route("/tools")
def tools_hub():
    """Directory page — lists all 8 tools as preview cards linking to their
    own dedicated /tools/<slug> page, which is where the actual widget
    lives now. Previously this page embedded every tool's full working
    widget itself (behind tabs), which meant a visitor's need was already
    met right here — nobody had a reason to click through to the richer,
    more indexable dedicated pages that actually rank in search. Directory
    + dedicated-page-does-the-work keeps each tool's functionality in
    exactly one place (the tool_widgets partials, unchanged) while giving
    search traffic a real reason to land on, and stay on, the specific
    page that matches their query."""
    ordered_tools = [dict(slug=s, **(tool_pages.get_tool_page(s) or tool_pages.TOOL_PAGES[s]))
                     for s in tool_pages.TOOL_ORDER + tool_pages.FORMAT_PAGE_ORDER]
    # The WebSite's SearchAction schema (base.html) advertises
    # https://voxcraft.site/tools?q={search_term_string} as a working search
    # endpoint. Previously `q` was never read at all — the query string was
    # silently ignored and the same full page rendered regardless, which
    # made that structured data invalid (Google requires a SearchAction's
    # target to actually resolve to real search results). Rather than
    # duplicate the client-side filter logic in tools.html (already
    # verified: chip counts, search index, empty state), just pass the
    # query through — tools.html prefills the search box with it and runs
    # the exact same filter it already runs on every keystroke.
    q = (request.args.get("q") or "").strip()
    return render_template("tools.html", ordered_tools=ordered_tools, search_query=q,
                            format_slugs=list(tool_pages.FORMAT_PAGE_ORDER),
                            filedesk_url=(os.environ.get("FILEDESK_URL") or "https://filedesk.site.je/").strip())


@app.route("/tools/<slug>")
def tool_page(slug):
    """Each tool's own indexable page — full write-up (how it works, use
    cases, tips, FAQ) plus the same widget used on the /tools hub, via the
    shared partials/tool_widgets/ include. See tool_pages.py for why this
    exists: individual URLs with real content instead of one tabbed page
    with almost no unique text per tool."""
    tool = tool_pages.get_tool_page(slug)
    if not tool:
        return render_template("404.html") if os.path.exists(os.path.join(app.root_path, "templates", "404.html")) \
            else (f"Tool '{slug}' not found.", 404)

    related_tools = [dict(slug=s, **(tool_pages.get_tool_page(s) or tool_pages.TOOL_PAGES[s])) for s in tool.get("related_tools", [])
                      if s in tool_pages.TOOL_PAGES]

    # Related blog posts: cheap keyword match against title/category/excerpt
    # so each tool page pulls in relevant articles without hand-maintaining
    # a per-tool post list that goes stale as new posts get published.
    related_posts = []
    keywords = [k.lower() for k in tool.get("blog_keywords", [])]
    if keywords:
        for post in persistence.load_blogs():
            if not _blog_is_public(post):
                continue
            haystack = f"{post.get('title', '')} {post.get('category', '')} {post.get('excerpt', '')}".lower()
            if any(k in haystack for k in keywords):
                related_posts.append(post)
        related_posts = related_posts[:3]
        for _rp in related_posts:
            _rp["_slug"] = _blog_slug(_rp)

    # A couple of the content strings above reference other tool/page URLs
    # via {placeholder} tokens — fill them in here rather than hardcoding
    # url_for() calls inside tool_pages.py, which doesn't have app context.
    url_map = {
        "denoise_url": url_for("tool_page", slug="remove-background-noise"),
        "cutter_url": url_for("tool_page", slug="trim-cut-audio"),
        "transcribe_url": url_for("tool_page", slug="transcribe-audio-to-text"),
        "privacy_url": url_for("privacy"),
        "upgrade_url": url_for("upgrade"),
        "voiceclone_url": url_for("voice_cloning"),
    }
    # NOTE: tool dict may now contain admin-edited text (see
    # tool_pages.get_tool_page, which merges page_content overrides on top
    # of the code defaults). A blind str.format(**url_map) call is only
    # safe on the hardcoded defaults, which are guaranteed to contain only
    # the placeholders we wrote. Once this text is admin-editable via
    # /admin/seo, any stray "{" or "}" typed into Tips/FAQ/Intro/Use cases
    # (e.g. "use braces like {this}") would raise KeyError/ValueError here
    # and 500 the live tool page for every visitor. _fill_placeholders only
    # substitutes the exact known tokens below and leaves any other brace
    # text untouched, so admin content can never crash this route.
    tool = dict(tool)
    tool["intro"] = [_fill_placeholders(p, url_map) for p in tool.get("intro", [])]
    tool["tips"] = [_fill_placeholders(t, url_map) for t in tool.get("tips", [])]
    tool["use_cases"] = [(n, _fill_placeholders(d, url_map)) for n, d in tool.get("use_cases", [])]
    tool["faq"] = [(q, _fill_placeholders(a, url_map)) for q, a in tool.get("faq", [])]

    return render_template(
        "tool_page.html",
        tool=tool,
        related_tools=related_tools,
        related_posts=related_posts,
        lang_options=audio_tools.LANG_OPTIONS,
        usage=usage_summary(),
        voices=VOICES,  # full catalogue for redub (and any future tool that needs Studio voices)
        language_order=ordered_languages(),
        language_flags=LANGUAGE_FLAGS,
    )


# Slugs that already belong to another route (so the catch-all below can
# never shadow them) plus a couple of reserved path segments Flask/the
# browser request automatically. Werkzeug matches static rules like
# "/about" before variable rules like "/<slug>" regardless of registration
# order, so this isn't strictly required for correctness — it's a second,
# explicit guard so a typo'd SEO_PAGES slug can never silently swallow a
# real route instead of showing "unknown page" in testing.
#
# Cross-checked against every single-segment @app.route(...) actually
# registered in this file (grep -oP '(?<=@app\.route\(")[^"]+' app.py) —
# the first pass at this list was hand-written and missed a few
# (ads.txt, fs-callback, healthz, request-status, resend-key,
# forgot-password, voices). Re-run that grep and diff against this set
# whenever a new top-level route is added.
_RESERVED_ROOT_SLUGS = {
    "about", "account", "activate", "admin", "ads.txt", "blog", "contact",
    "developers", "favicon.ico", "forgot-password", "fs-callback",
    "healthz", "how-we-test", "login", "logout", "pricing", "privacy",
    "cookies", "redeem", "request-status", "resend-key", "robots.txt", "sitemap.xml",
    "llms.txt", "static", "studio", "terms", "tools", "unlock-device",
    "upgrade", "voice-cloning", "voices",
    # not actual @app.route paths, but reserve them anyway since a slug
    # here would be confusing/wrong even though Werkzeug wouldn't collide:
    "api",
}


@app.route("/<slug>")
def seo_landing_page(slug):
    """Public route for the standalone SEO landing pages in seo_pages.py
    (Urdu/Hindi/Punjabi/Bengali TTS, YouTube-voiceover guides, etc).

    These existed as data + a finished template (seo_page.html) with no
    route ever wired to them — every one of these pages was unreachable
    and unindexable until this route existed. Lives at the domain root
    (not /guides/<slug> or similar) so each page's URL is the exact
    keyword phrase it targets, e.g. voxcraft.site/urdu-text-to-speech.
    """
    if slug in _RESERVED_ROOT_SLUGS:
        return render_template("404.html") if os.path.exists(os.path.join(app.root_path, "templates", "404.html")) \
            else (f"Page '{slug}' not found.", 404)

    page = seo_pages.get_seo_page(slug)
    if not page:
        return render_template("404.html") if os.path.exists(os.path.join(app.root_path, "templates", "404.html")) \
            else (f"Page '{slug}' not found.", 404)

    # Same reasoning as tool_page() above: page content may include
    # admin-edited text from /admin/seo, so any {placeholder} substitution
    # has to tolerate stray braces rather than crash on them.
    url_map = {
        "studio_url": url_for("studio"),
        "tools_url": url_for("tools_hub"),
        "privacy_url": url_for("privacy"),
        "upgrade_url": url_for("upgrade"),
        "voiceclone_url": url_for("voice_cloning"),
    }
    page = dict(page)
    page["intro"] = [_fill_placeholders(p, url_map) for p in page.get("intro", [])]
    page["steps"] = [_fill_placeholders(s, url_map) for s in page.get("steps", [])]
    page["use_cases"] = [(n, _fill_placeholders(d, url_map)) for n, d in page.get("use_cases", [])]
    page["faq"] = [(q, _fill_placeholders(a, url_map)) for q, a in page.get("faq", [])]

    # Route the primary CTA by page intent rather than sending everything
    # to Studio. Speech-to-text landings open the transcribe tool; the tools
    # round-up goes to the tools hub; noise pages go to denoise; everything
    # else defaults to Voice Studio.
    if slug in ("urdu-speech-to-text", "hindi-speech-to-text", "punjabi-speech-to-text"):
        cta_url = url_for("tool_page", slug="transcribe-audio-to-text")
    elif slug == "remove-noise-from-audio":
        cta_url = url_for("tool_page", slug="remove-background-noise")
    elif slug == "audio-tools-for-youtubers":
        cta_url = url_for("tools_hub")
    else:
        cta_url = url_for("studio")

    return render_template("seo_page.html", page=page, page_slug=slug, cta_url=cta_url)


@app.route("/api/tools/transcribe", methods=["POST"])
def api_transcribe():
    lim = get_limits()
    if not _under_limit("usage_transcribe", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    lang_code = request.form.get("lang_code", "en-US")
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        # Google Speech is always primary. Whisper (GPU) is a Pro-only fallback
        # and is OFF unless features.REDUB_WHISPER_ENABLED (use_gpu=False never
        # hits GPU). Code kept so it can be switched back on without a rewrite.
        result = audio_tools.transcribe(file.read(), file.filename, lang_code,
                                        use_gpu=(features.REDUB_WHISPER_ENABLED and is_pro()))
        _bump_counter("usage_transcribe")
        resp = jsonify(result)
        # Explicit charset so clients never treat Urdu/Hindi JSON as Latin-1
        resp.headers["Content-Type"] = "application/json; charset=utf-8"
        return resp
    except Exception as e:
        return api_error(e, "transcribe this file")


@app.route("/api/tools/convert", methods=["POST"])
def api_convert():
    lim = get_limits()
    if not _under_limit("usage_convert", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    output_format = request.form.get("output_format", "mp3")
    quality = int(request.form.get("quality", 192))
    preset = (request.form.get("preset") or "").strip() or None
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        out_bytes = audio_tools.convert(file.read(), file.filename, output_format, quality, preset=preset)
        if preset and preset in audio_tools.CONVERT_PRESETS:
            output_format = audio_tools.CONVERT_PRESETS[preset][0]
        _bump_counter("usage_convert")
        return jsonify({"audio_b64": base64.b64encode(out_bytes).decode("ascii"),
                         "filename": f"VoxCraft-Converted-{int(time.time())}.{output_format}",
                         "format": output_format})
    except Exception as e:
        return api_error(e, "convert this file")


@app.route("/api/tools/compress", methods=["POST"])
def api_compress():
    """Shrink a file's size for sharing/upload limits. Deliberately its own
    endpoint rather than pointing users at /tools/convert-audio-format with
    a low bitrate preselected — "compress this" and "convert to a specific
    format" are different intents/search terms even though they share the
    same underlying encode step (audio_tools.convert_with_meta), and each
    gets its own indexable page for that reason (see tool_pages.py)."""
    lim = get_limits()
    if not _under_limit("usage_compress", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    level = (request.form.get("level") or "medium").strip().lower()
    # Always re-encodes to MP3 regardless of input format — the point of
    # this tool is "make the file smaller," and MP3 at these bitrates is
    # the standard target for that regardless of what came in (a WAV, a
    # FLAC, even an already-MP3 file at a higher bitrate).
    bitrate = {"light": 128, "medium": 96, "max": 64}.get(level, 96)
    try:
        original_mb = round(len(file.read()) / (1024 * 1024), 3)
        file.seek(0)
        result = audio_tools.convert_with_meta(file.read(), file.filename, "mp3", bitrate)
        _bump_counter("usage_compress")
        saved_pct = round((1 - (result["output_size_mb"] / original_mb)) * 100) if original_mb > 0 else 0
        return jsonify({
            "audio_b64": base64.b64encode(result["bytes"]).decode("ascii"),
            "filename": f"VoxCraft-Compressed-{int(time.time())}.mp3",
            "format": "mp3",
            "original_size_mb": original_mb,
            "output_size_mb": result["output_size_mb"],
            "saved_pct": max(0, saved_pct),
        })
    except Exception as e:
        return api_error(e, "compress this file")


@app.route("/api/tools/decompress", methods=["POST"])
def api_decompress():
    """Turns a lossy file (MP3/OGG/M4A/etc) into an uncompressed WAV —
    useful for feeding into editors/DAWs that want (or work better with) an
    uncompressed source. Deliberately does NOT claim to restore quality lost
    during the original lossy encode — decoding to WAV just stops further
    quality loss from re-encoding, it can't recover detail that's already
    gone. That caveat lives in the page copy/FAQ, not just here.

    Optional form field `preset`: full | voice | speech
    (controls channels + sample rate so speech can stay small)."""
    lim = get_limits()
    if not _under_limit("usage_decompress", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    preset = (request.form.get("preset") or "full").strip().lower()
    try:
        original_mb = round(len(file.read()) / (1024 * 1024), 3)
        file.seek(0)
        result = audio_tools.decompress_to_wav(file.read(), file.filename, preset=preset)
        _bump_counter("usage_decompress")
        return jsonify({
            "audio_b64": base64.b64encode(result["bytes"]).decode("ascii"),
            "filename": f"VoxCraft-Decompressed-{int(time.time())}.wav",
            "format": "wav",
            "original_size_mb": original_mb,
            "output_size_mb": result["output_size_mb"],
            "channels": result.get("channels"),
            "sample_rate": result.get("sample_rate"),
            "preset": result.get("preset"),
        })
    except Exception as e:
        return api_error(e, "decompress this file")


@app.route("/api/tools/merge", methods=["POST"])
def api_merge():
    lim = get_limits()
    if not _under_limit("usage_merge", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    files = request.files.getlist("files")
    gap_ms = int(request.form.get("gap_ms", 500))
    crossfade_ms = int(request.form.get("crossfade_ms", 0))
    output_format = request.form.get("output_format", "mp3")
    if len(files) < 2:
        return jsonify({"error": "Add at least 2 files to merge."}), 400
    try:
        pairs = [(f.read(), f.filename) for f in files]
        out_bytes = audio_tools.merge(pairs, gap_ms, output_format, crossfade_ms=crossfade_ms)
        _bump_counter("usage_merge")
        return jsonify({"audio_b64": base64.b64encode(out_bytes).decode("ascii"),
                         "filename": f"VoxCraft-Merged-{int(time.time())}.{output_format}",
                         "format": output_format})
    except Exception as e:
        return api_error(e, "merge these files")


@app.route("/api/tools/cutter/duration", methods=["POST"])
def api_cutter_duration():
    file = request.files.get("file")
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        data = file.read()
        duration = audio_tools.get_duration_sec(data, file.filename)
        return jsonify({"duration_sec": duration})
    except Exception as e:
        return api_error(e, "read this file's duration")


@app.route("/api/tools/cutter/trim", methods=["POST"])
def api_cutter_trim():
    lim = get_limits()
    if not _under_limit("usage_cutter", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    start_sec = float(request.form.get("start_sec", 0))
    end_sec = float(request.form.get("end_sec", 0))
    out_fmt = (request.form.get("output_format") or "mp3").lower()
    if out_fmt not in ("mp3", "m4r"):
        out_fmt = "mp3"
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        out_bytes = audio_tools.trim(file.read(), file.filename, start_sec, end_sec, output_format=out_fmt)
        _bump_counter("usage_cutter")
        return jsonify({"audio_b64": base64.b64encode(out_bytes).decode("ascii"),
                         "filename": f"VoxCraft-Trimmed-{int(time.time())}.{out_fmt}",
                         "format": out_fmt})
    except Exception as e:
        return api_error(e, "trim this file")


@app.route("/api/tools/cutter/split", methods=["POST"])
def api_cutter_split():
    lim = get_limits()
    if not _under_limit("usage_cutter", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    split_sec = float(request.form.get("split_sec", 0))
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        part1, part2 = audio_tools.split(file.read(), file.filename, split_sec)
        _bump_counter("usage_cutter")
        return jsonify({
            "part1_b64": base64.b64encode(part1).decode("ascii"),
            "part2_b64": base64.b64encode(part2).decode("ascii"),
            "filename_base": f"VoxCraft-Part-{int(time.time())}",
        })
    except Exception as e:
        return api_error(e, "split this file")


@app.route("/api/tools/denoise", methods=["POST"])
def api_denoise():
    lim = get_limits()
    if not _under_limit("usage_denoise", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    strength = float(request.form.get("strength", 0.5))
    stationary = request.form.get("stationary", "1") not in ("0", "false", "False")
    preserve_stereo = request.form.get("preserve_stereo", "0") in ("1", "true", "True")
    engine = request.form.get("engine", "standard")
    if engine not in ("standard", "studio"):
        engine = "standard"
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        if engine == "studio":
            # DeepFilterNet AI enhancement is a real per-request compute
            # cost on the VPS (a model forward pass, not just an FFT) --
            # gated to Pro/Pro+ the same way GPU Whisper is gated in
            # api_transcribe, so free-tier traffic can't spend it.
            if not is_pro():
                return jsonify({"error": "Studio-quality denoise (AI speech enhancement) is a Pro feature. Upgrade, or use standard Denoise."}), 402
            out_bytes = audio_tools.denoise_studio(file.read(), file.filename)
        else:
            out_bytes = audio_tools.denoise(file.read(), file.filename, strength,
                                            stationary=stationary, preserve_stereo=preserve_stereo)
        _bump_counter("usage_denoise")
        return jsonify({"audio_b64": base64.b64encode(out_bytes).decode("ascii"),
                         "filename": f"VoxCraft-Denoised-{int(time.time())}.mp3",
                         "engine": engine})
    except Exception as e:
        return api_error(e, "denoise this file")


@app.route("/api/tools/voicechange", methods=["POST"])
def api_voicechange():
    lim = get_limits()
    if not _under_limit("usage_voicechange", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    effect = request.form.get("effect", "pitch_shift")
    dry_wet = float(request.form.get("dry_wet", 1.0))
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        params = {"dry_wet": dry_wet}
        if effect == "pitch_shift":
            params["semitones"] = int(request.form.get("semitones", 0))
        elif effect == "robot":
            params["intensity"] = float(request.form.get("intensity", 0.5))
        elif effect == "echo":
            params["delay_ms"] = int(request.form.get("delay_ms", 200))
            params["decay"] = float(request.form.get("decay", 0.5))
        out_bytes = audio_tools.voice_change(file.read(), file.filename, effect, **params)
        _bump_counter("usage_voicechange")
        return jsonify({"audio_b64": base64.b64encode(out_bytes).decode("ascii"),
                         "filename": f"VoxCraft-VoiceChange-{effect}-{int(time.time())}.mp3"})
    except Exception as e:
        return api_error(e, "change this voice")


@app.route("/api/tools/videoxtract", methods=["POST"])
def api_videoxtract():
    lim = get_limits()
    if not _under_limit("usage_videoxtract", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    output_format = request.form.get("output_format", "mp3")
    quality = int(request.form.get("quality", 192))
    start_sec = request.form.get("start_sec")
    end_sec = request.form.get("end_sec")
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        ss = float(start_sec) if start_sec not in (None, "") else None
        es = float(end_sec) if end_sec not in (None, "") else None
        out_bytes = audio_tools.video_to_audio(
            file.read(), file.filename, output_format, quality,
            start_sec=ss, end_sec=es,
        )
        _bump_counter("usage_videoxtract")
        return jsonify({"audio_b64": base64.b64encode(out_bytes).decode("ascii"),
                         "filename": f"VoxCraft-Extracted-{int(time.time())}.{output_format}",
                         "format": output_format, "size_kb": round(len(out_bytes) / 1024, 1)})
    except Exception as e:
        return api_error(e, "extract audio from this video")


@app.route("/api/tools/cutter/auto-trim", methods=["POST"])
def api_cutter_auto_trim():
    lim = get_limits()
    if not _under_limit("usage_cutter", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        out_bytes = audio_tools.auto_trim_silence(file.read(), file.filename)
        _bump_counter("usage_cutter")
        return jsonify({"audio_b64": base64.b64encode(out_bytes).decode("ascii"),
                         "filename": f"VoxCraft-AutoTrim-{int(time.time())}.mp3"})
    except Exception as e:
        return api_error(e, "auto-trim this file")



@app.route("/api/tools/normalize", methods=["POST"])
def api_normalize():
    lim = get_limits()
    if not _under_limit("usage_normalize", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    target = float(request.form.get("target_dbfs", -3.0))
    output_format = request.form.get("output_format", "mp3")
    mode = request.form.get("mode", "peak")
    if mode not in ("peak", "lufs"):
        mode = "peak"
    target_lufs = float(request.form.get("target_lufs", -16.0))
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        file_bytes = file.read()
        before_lufs = None
        try:
            before_lufs = audio_tools.measure_lufs(file_bytes, file.filename)
            if before_lufs == float("-inf"):
                before_lufs = None
        except Exception:
            pass  # measurement is a nice-to-have; never block the actual normalize on it
        out_bytes = audio_tools.normalize(file_bytes, file.filename, target_dbfs=target,
                                           output_format=output_format, mode=mode,
                                           target_lufs=target_lufs)
        _bump_counter("usage_normalize")
        return jsonify({
            "audio_b64": base64.b64encode(out_bytes).decode("ascii"),
            "filename": f"VoxCraft-Normalized-{int(time.time())}.{output_format}",
            "format": output_format,
            "size_kb": round(len(out_bytes) / 1024, 1),
            "mode": mode,
            "before_lufs": round(before_lufs, 1) if before_lufs is not None else None,
            "target_lufs": target_lufs if mode == "lufs" else None,
        })
    except Exception as e:
        return api_error(e, "normalize this file")


@app.route("/api/tools/volume", methods=["POST"])
def api_volume():
    lim = get_limits()
    if not _under_limit("usage_volume", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    gain_db = float(request.form.get("gain_db", 0))
    output_format = request.form.get("output_format", "mp3")
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        out_bytes = audio_tools.change_volume(file.read(), file.filename, gain_db=gain_db, output_format=output_format)
        _bump_counter("usage_volume")
        return jsonify({
            "audio_b64": base64.b64encode(out_bytes).decode("ascii"),
            "filename": f"VoxCraft-Volume-{int(time.time())}.{output_format}",
            "format": output_format,
            "size_kb": round(len(out_bytes) / 1024, 1),
        })
    except Exception as e:
        return api_error(e, "adjust this file's volume")


@app.route("/api/tools/speed", methods=["POST"])
def api_speed():
    lim = get_limits()
    if not _under_limit("usage_speed", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    speed = float(request.form.get("speed", 1.0))
    output_format = request.form.get("output_format", "mp3")
    preserve_pitch = request.form.get("preserve_pitch", "1") not in ("0", "false", "False")
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        out_bytes = audio_tools.change_speed(
            file.read(), file.filename, speed=speed, output_format=output_format, preserve_pitch=preserve_pitch,
        )
        _bump_counter("usage_speed")
        return jsonify({
            "audio_b64": base64.b64encode(out_bytes).decode("ascii"),
            "filename": f"VoxCraft-Speed-{int(time.time())}.{output_format}",
            "format": output_format,
            "size_kb": round(len(out_bytes) / 1024, 1),
        })
    except Exception as e:
        return api_error(e, "change this file's speed")


@app.route("/api/tools/fade", methods=["POST"])
def api_fade():
    lim = get_limits()
    if not _under_limit("usage_fade", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    fade_in_ms = int(request.form.get("fade_in_ms", 0))
    fade_out_ms = int(request.form.get("fade_out_ms", 0))
    output_format = request.form.get("output_format", "mp3")
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        out_bytes = audio_tools.fade_audio(
            file.read(), file.filename,
            fade_in_ms=fade_in_ms, fade_out_ms=fade_out_ms, output_format=output_format,
        )
        _bump_counter("usage_fade")
        return jsonify({
            "audio_b64": base64.b64encode(out_bytes).decode("ascii"),
            "filename": f"VoxCraft-Fade-{int(time.time())}.{output_format}",
            "format": output_format,
            "size_kb": round(len(out_bytes) / 1024, 1),
        })
    except Exception as e:
        return api_error(e, "apply fade to this file")


@app.route("/api/tools/split-silence", methods=["POST"])
def api_split_silence():
    lim = get_limits()
    if not _under_limit("usage_split", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    min_silence_ms = int(request.form.get("min_silence_ms", 500))
    silence_thresh_db = int(request.form.get("silence_thresh_db", -40))
    keep_silence_ms = int(request.form.get("keep_silence_ms", 200))
    output_format = request.form.get("output_format", "mp3")
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        parts = audio_tools.split_by_silence(
            file.read(), file.filename,
            min_silence_ms=min_silence_ms,
            silence_thresh_db=silence_thresh_db,
            keep_silence_ms=keep_silence_ms,
            output_format=output_format,
        )
        _bump_counter("usage_split")
        clips = []
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for p in parts:
                clips.append({
                    "idx": p["idx"],
                    "filename": p["filename"],
                    "duration_sec": p["duration_sec"],
                    "audio_b64": base64.b64encode(p["bytes"]).decode("ascii"),
                    "size_kb": round(len(p["bytes"]) / 1024, 1),
                })
                zf.writestr(p["filename"], p["bytes"])
        zip_buf.seek(0)
        return jsonify({
            "clips": clips,
            "count": len(clips),
            "zip_b64": base64.b64encode(zip_buf.getvalue()).decode("ascii"),
            "zip_filename": f"VoxCraft-Split-{int(time.time())}.zip",
        })
    except Exception as e:
        return api_error(e, "split this file on silence")



@app.route("/api/tools/reverse", methods=["POST"])
def api_reverse():
    lim = get_limits()
    if not _under_limit("usage_reverse", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    output_format = request.form.get("output_format", "mp3")
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        out_bytes = audio_tools.reverse_audio(file.read(), file.filename, output_format=output_format)
        _bump_counter("usage_reverse")
        return jsonify({"audio_b64": base64.b64encode(out_bytes).decode("ascii"),
                        "filename": f"VoxCraft-Reverse-{int(time.time())}.{output_format}",
                        "format": output_format, "size_kb": round(len(out_bytes)/1024, 1)})
    except Exception as e:
        return api_error(e, "reverse this file")


@app.route("/api/tools/mono", methods=["POST"])
def api_mono():
    lim = get_limits()
    if not _under_limit("usage_mono", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    output_format = request.form.get("output_format", "mp3")
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        out_bytes = audio_tools.to_mono(file.read(), file.filename, output_format=output_format)
        _bump_counter("usage_mono")
        return jsonify({"audio_b64": base64.b64encode(out_bytes).decode("ascii"),
                        "filename": f"VoxCraft-Mono-{int(time.time())}.{output_format}",
                        "format": output_format, "size_kb": round(len(out_bytes)/1024, 1)})
    except Exception as e:
        return api_error(e, "convert this file to mono")


@app.route("/api/tools/loop", methods=["POST"])
def api_loop():
    lim = get_limits()
    if not _under_limit("usage_loop", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    loops = int(request.form.get("loops", 2))
    output_format = request.form.get("output_format", "mp3")
    target_sec = (request.form.get("target_sec") or "").strip() or None
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        out_bytes = audio_tools.loop_audio(file.read(), file.filename, loops=loops, output_format=output_format,
                                            target_sec=target_sec)
        _bump_counter("usage_loop")
        return jsonify({"audio_b64": base64.b64encode(out_bytes).decode("ascii"),
                        "filename": f"VoxCraft-Loop-{int(time.time())}.{output_format}",
                        "format": output_format, "size_kb": round(len(out_bytes)/1024, 1)})
    except Exception as e:
        return api_error(e, "loop this file")


@app.route("/api/tools/bpm", methods=["POST"])
def api_bpm():
    lim = get_limits()
    if not _under_limit("usage_bpm", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        result = audio_tools.analyze_bpm_key(file.read(), file.filename)
        _bump_counter("usage_bpm")
        return jsonify(result)
    except Exception as e:
        return api_error(e, "analyse this file")


@app.route("/api/tools/eq", methods=["POST"])
def api_eq():
    lim = get_limits()
    if not _under_limit("usage_eq", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    bass_db = float(request.form.get("bass_db", 0))
    treble_db = float(request.form.get("treble_db", 0))
    output_format = request.form.get("output_format", "mp3")
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    try:
        out_bytes = audio_tools.simple_eq(
            file.read(), file.filename, bass_db=bass_db, treble_db=treble_db, output_format=output_format,
        )
        _bump_counter("usage_eq")
        return jsonify({"audio_b64": base64.b64encode(out_bytes).decode("ascii"),
                        "filename": f"VoxCraft-EQ-{int(time.time())}.{output_format}",
                        "format": output_format, "size_kb": round(len(out_bytes)/1024, 1)})
    except Exception as e:
        return api_error(e, "apply EQ to this file")


@app.route("/api/tools/autotune", methods=["POST"])
def api_autotune():
    """Professional pitch-correction Autotune (key/scale, strength, retune speed, humanize)."""
    lim = get_limits()
    if not _under_limit("usage_autotune", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    file = request.files.get("file")
    if not file:
        return jsonify({"error": "No file uploaded."}), 400
    key = request.form.get("key", "auto")
    scale = request.form.get("scale", "major")
    try:
        strength = float(request.form.get("strength", 1.0))
    except (TypeError, ValueError):
        strength = 1.0
    try:
        retune_speed = float(request.form.get("retune_speed", 1.0))
    except (TypeError, ValueError):
        retune_speed = 1.0
    try:
        humanize = float(request.form.get("humanize", 0.0))
    except (TypeError, ValueError):
        humanize = 0.0
    # Clamp
    strength = max(0.0, min(1.0, strength))
    retune_speed = max(0.0, min(1.0, retune_speed))
    humanize = max(0.0, min(1.0, humanize))
    # If client sent preset=hard, force full lock (guards against slider/JS glitches)
    preset = (request.form.get("preset") or "").strip().lower()
    if preset == "hard":
        strength = 1.0
        retune_speed = 1.0
        humanize = 0.0
    output_format = request.form.get("output_format", "mp3")
    path_used = "hard" if (retune_speed >= 0.65 and strength >= 0.5) else "soft"
    ref_file = request.files.get("reference")
    harmony = (request.form.get("harmony") or "none").strip().lower()
    try:
        harmony_level_db = float(request.form.get("harmony_level_db", -6))
    except (TypeError, ValueError):
        harmony_level_db = -6.0
    try:
        out_bytes = audio_tools.autotune(
            file.read(), file.filename,
            key=key, scale=scale,
            strength=strength, retune_speed=retune_speed,
            humanize=humanize, output_format=output_format,
            reference_bytes=ref_file.read() if ref_file else None,
            reference_name=(ref_file.filename if ref_file else "") or "",
            harmony=harmony, harmony_level_db=harmony_level_db,
        )
        _bump_counter("usage_autotune")
        return jsonify({
            "audio_b64": base64.b64encode(out_bytes).decode("ascii"),
            "filename": f"VoxCraft-Autotune-{int(time.time())}.{output_format}",
            "format": output_format,
            "size_kb": round(len(out_bytes) / 1024, 1),
            "path": path_used,
            "strength": strength,
            "retune_speed": retune_speed,
            "humanize": humanize,
        })
    except Exception as e:
        return api_error(e, "autotune this file")


@app.route("/api/tools/vocal-layers", methods=["POST"])
def api_vocal_layers():
    """Align and pitch-tighten 2-4 takes of the same vocal line into one stack."""
    lim = get_limits()
    if not _under_limit("usage_layers", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    files = [f for f in request.files.getlist("files") if f and f.filename]
    if len(files) < 2:
        return jsonify({"error": "Add at least 2 takes of the same line."}), 400
    if len(files) > audio_tools.MAX_LAYER_TAKES:
        return jsonify({"error": f"At most {audio_tools.MAX_LAYER_TAKES} takes at a time."}), 400
    def _f(name, default):
        try:
            return float(request.form.get(name, default))
        except (TypeError, ValueError):
            return float(default)
    output_format = request.form.get("output_format", "mp3")
    align = str(request.form.get("align", "1")).lower() in ("1", "true", "yes", "on")
    try:
        out_bytes = audio_tools.tighten_layers(
            [(f.read(), f.filename) for f in files],
            key=request.form.get("key", "auto"),
            scale=request.form.get("scale", "major"),
            strength=max(0.0, min(1.0, _f("strength", 1.0))),
            retune_speed=max(0.0, min(1.0, _f("retune_speed", 0.7))),
            align=align,
            spread=max(0.0, min(1.0, _f("spread", 0.6))),
            output_format=output_format,
        )
        _bump_counter("usage_layers")
        return jsonify({
            "audio_b64": base64.b64encode(out_bytes).decode("ascii"),
            "filename": f"VoxCraft-Layers-{int(time.time())}.{output_format}",
            "format": output_format,
            "size_kb": round(len(out_bytes) / 1024, 1),
        })
    except Exception as e:
        return api_error(e, "tighten these takes")


@app.route("/api/tools/mixer", methods=["POST"])
def api_mixer():
    """Mix vocals (e.g. Autotuned) with music / instrumental bed."""
    lim = get_limits()
    if not _under_limit("usage_mixer", lim["FREE_DAILY_ACTIONS"]):
        return jsonify({"error": f"Free daily limit reached ({lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    vocal = request.files.get("vocal") or request.files.get("file_a") or request.files.get("file")
    music = request.files.get("music") or request.files.get("file_b")
    if not vocal or not music:
        return jsonify({"error": "Upload both a vocal track and a music track."}), 400
    try:
        vocal_gain_db = float(request.form.get("vocal_gain_db", 0))
    except (TypeError, ValueError):
        vocal_gain_db = 0.0
    try:
        music_gain_db = float(request.form.get("music_gain_db", -6))
    except (TypeError, ValueError):
        music_gain_db = -6.0
    try:
        offset_ms = int(float(request.form.get("offset_ms", 0)))
    except (TypeError, ValueError):
        offset_ms = 0
    music_loop = str(request.form.get("music_loop", "1")).lower() in ("1", "true", "yes", "on")
    duck_music = str(request.form.get("duck_music", "0")).lower() in ("1", "true", "yes", "on")
    try:
        duck_amount_db = float(request.form.get("duck_amount_db", 6))
    except (TypeError, ValueError):
        duck_amount_db = 6.0
    output_format = request.form.get("output_format", "mp3")
    lofi = (request.form.get("lofi") or "").strip().lower()
    try:
        lofi_amount = max(0.0, min(1.0, float(request.form.get("lofi_amount", 0.7))))
    except (TypeError, ValueError):
        lofi_amount = 0.7
    try:
        out_bytes = audio_tools.mix_tracks(
            vocal.read(), vocal.filename or "vocal.wav",
            music.read(), music.filename or "music.wav",
            vocal_gain_db=vocal_gain_db,
            music_gain_db=music_gain_db,
            music_loop=music_loop,
            offset_ms=offset_ms,
            duck_music=duck_music,
            duck_amount_db=duck_amount_db,
            output_format=output_format,
            lofi=lofi,
            lofi_amount=lofi_amount,
        )
        _bump_counter("usage_mixer")
        return jsonify({
            "audio_b64": base64.b64encode(out_bytes).decode("ascii"),
            "filename": f"VoxCraft-Mix-{int(time.time())}.{output_format}",
            "format": output_format,
            "size_kb": round(len(out_bytes) / 1024, 1),
        })
    except Exception as e:
        return api_error(e, "mix these tracks")



@app.route("/api/tools/redub", methods=["POST"])
def api_redub():
    """Audio-only video redub: extract → transcribe → translate → edge-tts → mux.
    Pro plan only (not free, not gated behind Pro+). Uses stock edge-tts voices.
    Daily/monthly redub counts are admin-editable via /admin/limits."""
    if not can("redub.use"):
        return jsonify({
            "error": "Video redub is a Pro feature. Upgrade to Pro to redub videos with any of the 88 stock voices.",
            "upgrade_url": "/pricing",
        }), 402

    lim = get_limits()
    daily_limit = int(lim.get("REDUB_DAILY_LIMIT_PRO") or 0)
    monthly_limit = int(lim.get("REDUB_MONTHLY_LIMIT_PRO") or 0)
    if daily_limit > 0:
        used_d = usage_tracking.get_daily_counter(request, "usage_redub")
        if used_d >= daily_limit:
            return jsonify({
                "error": f"Daily redub limit reached ({daily_limit}/day). Try again tomorrow, or contact support if you need more.",
            }), 429
    if monthly_limit > 0:
        lk = _effective_license_key()
        used_m = usage_tracking.get_license_monthly_counter(lk, "usage_redub") if lk else 0
        if used_m >= monthly_limit:
            return jsonify({
                "error": f"Monthly redub limit reached ({monthly_limit}/month). Resets next billing cycle.",
            }), 429

    file = request.files.get("file")
    if not file:
        return jsonify({"error": "No video file uploaded."}), 400

    source_lang = (request.form.get("source_lang") or "auto").strip()
    target_lang = (request.form.get("target_lang") or "US English").strip()
    voice_id = (request.form.get("voice_id") or "").strip()
    voice_id_b = (request.form.get("voice_id_b") or "").strip()
    asr_engine = (request.form.get("asr_engine") or "auto").strip().lower()
    if asr_engine not in ("auto", "whisper", "google"):
        asr_engine = "auto"
    try:
        speed_pct = int(request.form.get("speed_pct") or 100)
    except (TypeError, ValueError):
        speed_pct = 100
    match_length = (request.form.get("match_length") or "1").strip().lower() not in ("0", "false", "off", "no")
    denoise_audio = (request.form.get("denoise_audio") or "0").strip().lower() in ("1", "true", "on", "yes")
    music = (request.form.get("music") or "normal").strip().lower()
    if music not in ("off", "low", "normal"):
        music = "normal"

    if not voice_id:
        return jsonify({"error": "Pick a target voice."}), 400

    # Validate voice_id is one of the known stock voices
    known = {vid for lang_voices in VOICES.values() for vid in lang_voices.values()}
    if voice_id not in known:
        return jsonify({"error": "Unknown voice. Choose a voice from the list."}), 400
    if voice_id_b and voice_id_b not in known:
        return jsonify({"error": "Unknown second voice. Choose a voice from the list, or leave it empty."}), 400

    if target_lang not in VOICES:
        return jsonify({"error": "Unknown target language."}), 400

    video_bytes = file.read()
    if not video_bytes:
        return jsonify({"error": "Empty file."}), 400

    # Soft pre-check against TTS monthly quota using a rough estimate
    # (actual char count comes from translated text after the job runs).
    lim = get_limits()
    # We'll charge the real translated length after success via _would_exceed / bump below.

    try:
        result = redub_engine.redub_video(
            video_bytes,
            file.filename or "video.mp4",
            source_lang=source_lang,
            target_studio_lang=target_lang,
            voice_id=voice_id,
            voice_id_b=voice_id_b or None,
            speed_pct=speed_pct,
            match_length=match_length,
            asr_engine=asr_engine,
            denoise_audio=denoise_audio,
            music=music,
        )
    except Exception as e:
        return api_error(e, "redub this video")

    _bump_counter("usage_redub")
    lk = _effective_license_key()
    if lk:
        usage_tracking.bump_license_monthly_counter(lk, "usage_redub", 1)

    char_count = int(result.get("char_count") or 0)
    if char_count and _would_exceed_pro_tts_quota(char_count):
        return jsonify({
            "error": f"This redub would use {char_count:,} characters and exceed your monthly TTS quota "
                     f"({_tts_monthly_quota_for_plan():,}/month). Quota resets next month."
        }), 429

    # Count toward Pro TTS monthly character quota (same bucket as Studio)
    if char_count:
        try:
            _bump_monthly_chars(char_count)
            _bump_pro_tts_chars(char_count)
        except Exception:
            pass

    return jsonify({
        "download_video_url": result.get("download_video_url"),
        "download_audio_url": result.get("download_audio_url"),
        "video_token": result.get("video_token"),
        "audio_token": result.get("audio_token"),
        "filename": result["filename"],
        "audio_filename": result["audio_filename"],
        "transcript": result["transcript"],
        "translated": result["translated"],
        "length_matched": result.get("length_matched", False),
        "original_duration_sec": result.get("original_duration_sec"),
        "silent_tail_sec": result.get("silent_tail_sec", 0),
        "trimmed_sec": result.get("trimmed_sec", 0),
        "length_note": result.get("length_note"),
        "voice_note": result.get("voice_note"),
        "translation_note": result.get("translation_note"),
        "char_count": char_count,
        "size_kb": result["size_kb"],
        "audio_size_kb": result["audio_size_kb"],
        "skipped_translation": result.get("skipped_translation", False),
        "target_lang": result.get("target_lang"),
        "voice_id": result.get("voice_id"),
        "timed_segments": result.get("timed_segments", 0),
        "engine": result.get("engine", "google_timed"),
    })


# ---------------------------------------------------------------------------
# Redub with a review step: analyze (transcribe + translate) -> user edits the
# lines -> render (voice + mux). Counters are bumped when analysis succeeds
# (that is the expensive part); re-rendering with another voice only uses TTS
# characters.
# ---------------------------------------------------------------------------
_REDUB_ENGINE_LABELS = {
    "hybrid": "Whisper timing + Google text",
    "local_whisper": "Whisper (CPU)",
    "whisper": "Whisper (GPU)",
    "google": "Google Speech",
}


def _redub_gate_error():
    """Pro + daily/monthly limit checks shared by the review flow. Returns a
    (response, status) tuple to send, or None when the request may proceed."""
    if not can("redub.use"):
        return jsonify({
            "error": "Video redub is a Pro feature. Upgrade to Pro to redub videos with any of the 88 stock voices.",
            "upgrade_url": "/pricing",
        }), 402
    lim = get_limits()
    daily_limit = int(lim.get("REDUB_DAILY_LIMIT_PRO") or 0)
    monthly_limit = int(lim.get("REDUB_MONTHLY_LIMIT_PRO") or 0)
    if daily_limit > 0:
        if usage_tracking.get_daily_counter(request, "usage_redub") >= daily_limit:
            return jsonify({
                "error": f"Daily redub limit reached ({daily_limit}/day). Try again tomorrow, or contact support if you need more.",
            }), 429
    if monthly_limit > 0:
        lk = _effective_license_key()
        used_m = usage_tracking.get_license_monthly_counter(lk, "usage_redub") if lk else 0
        if used_m >= monthly_limit:
            return jsonify({
                "error": f"Monthly redub limit reached ({monthly_limit}/month). Resets next billing cycle.",
            }), 429
    return None


@app.route("/api/tools/redub/analyze", methods=["POST"])
def api_redub_analyze():
    """Phase 1: transcribe + translate, return editable lines (nothing is voiced)."""
    gate = _redub_gate_error()
    if gate:
        return gate

    file = request.files.get("file")
    if not file:
        return jsonify({"error": "No video file uploaded."}), 400
    source_lang = (request.form.get("source_lang") or "auto").strip()
    target_lang = (request.form.get("target_lang") or "US English").strip()
    asr_engine = (request.form.get("asr_engine") or "auto").strip().lower()
    if asr_engine not in ("auto", "whisper", "google"):
        asr_engine = "auto"
    denoise_audio = (request.form.get("denoise_audio") or "0").strip().lower() in ("1", "true", "on", "yes")
    music = (request.form.get("music") or "normal").strip().lower()
    if music not in ("off", "low", "normal"):
        music = "normal"
    if target_lang not in VOICES:
        return jsonify({"error": "Unknown target language."}), 400
    video_bytes = file.read()
    if not video_bytes:
        return jsonify({"error": "Empty file."}), 400

    try:
        analysis = redub_engine.redub_analyze(
            video_bytes, file.filename or "video.mp4",
            source_lang=source_lang, target_studio_lang=target_lang,
            asr_engine=asr_engine, denoise_audio=denoise_audio,
        )
        job_id = redub_engine.save_redub_job(
            video_bytes, file.filename or "video.mp4", analysis, _resume_owner()
        )
    except Exception as e:
        return api_error(e, "transcribe this video")

    _bump_counter("usage_redub")
    lk = _effective_license_key()
    if lk:
        usage_tracking.bump_license_monthly_counter(lk, "usage_redub", 1)

    return jsonify({
        "job_id": job_id,
        "segments": [
            {
                "i": i,
                "start": round(float(sg["start_sec"]), 2),
                "end": round(float(sg["end_sec"]), 2),
                "text": sg.get("text") or "",
                "translated": sg.get("translated") or "",
            }
            for i, sg in enumerate(analysis["segments"])
        ],
        "duration_sec": round(float(analysis.get("original_dur") or 0), 2),
        "same_lang": bool(analysis.get("same_lang")),
        "source_lang": analysis.get("source_lang"),
        "target_lang": target_lang,
        "engine_label": _REDUB_ENGINE_LABELS.get(analysis.get("used_engine"), "Google Speech"),
        "notes": [n for n in (analysis.get("translation_note"),) if n],
    })


@app.route("/api/tools/redub/translate-line", methods=["POST"])
def api_redub_translate_line():
    """Re-translate one edited line (only for an active review session)."""
    if not can("redub.use"):
        return jsonify({"error": "Video redub is a Pro feature.", "upgrade_url": "/pricing"}), 402
    data = request.get_json(silent=True) or {}
    if not redub_engine.check_redub_job(str(data.get("job_id") or ""), _resume_owner()):
        return jsonify({"error": "This review session has expired. Transcribe the video again."}), 410
    text = str(data.get("text") or "").strip()[:1000]
    target_lang = str(data.get("target_lang") or "US English").strip()
    if target_lang not in VOICES:
        return jsonify({"error": "Unknown target language."}), 400
    if not text:
        return jsonify({"translated": ""})
    try:
        out = redub_engine.translate_line(text, str(data.get("source_lang") or "auto"), target_lang)
    except Exception as e:
        return api_error(e, "translate this line")
    return jsonify({"translated": out})


@app.route("/api/tools/redub/render", methods=["POST"])
def api_redub_render():
    """Phase 2: voice the (edited) lines and mux onto the original video."""
    if not can("redub.use"):
        return jsonify({
            "error": "Video redub is a Pro feature. Upgrade to Pro to redub videos with any of the 88 stock voices.",
            "upgrade_url": "/pricing",
        }), 402
    data = request.get_json(silent=True) or {}
    voice_id = str(data.get("voice_id") or "").strip()
    voice_id_b = str(data.get("voice_id_b") or "").strip()
    try:
        speed_pct = int(data.get("speed_pct") or 100)
    except (TypeError, ValueError):
        speed_pct = 100
    match_length = bool(data.get("match_length", True))
    music = str(data.get("music") or "normal").strip().lower()
    if music not in ("off", "low", "normal"):
        music = "normal"

    try:
        video_bytes, filename, state = redub_engine.load_redub_job(
            str(data.get("job_id") or ""), _resume_owner()
        )
    except redub_engine.UserFacingError as e:
        return jsonify({"error": str(e)}), 410

    if not voice_id:
        return jsonify({"error": "Pick a target voice."}), 400
    lang_voices = set((VOICES.get(state.get("target_studio_lang")) or {}).values())
    if voice_id not in lang_voices or (voice_id_b and voice_id_b not in lang_voices):
        return jsonify({
            "error": "That voice doesn't match the language this transcript was translated into. "
                     "Choose a voice for the same language, or press Redub video again after changing the language."
        }), 400

    # Merge the user's edits into the stored lines
    edits = {}
    for e in (data.get("segments") or []):
        if isinstance(e, dict):
            try:
                edits[int(e.get("i"))] = e
            except (TypeError, ValueError):
                continue
    total_chars = 0
    for i, seg in enumerate(state.get("segments") or []):
        e = edits.get(i)
        if e is not None:
            if e.get("skip"):
                seg["translated"] = ""
            else:
                seg["translated"] = str(e.get("translated") or "").strip()[:1500]
            new_text = str(e.get("text") or "").strip()[:1000]
            if new_text:
                seg["text"] = new_text
            # Optional timing fix from the review screen (seconds)
            try:
                st_v, en_v = float(e.get("start")), float(e.get("end"))
                dur_v = float(state.get("original_dur") or 0)
                if 0 <= st_v < en_v and (dur_v <= 0 or en_v <= dur_v + 0.5):
                    seg["start_sec"], seg["end_sec"] = round(st_v, 3), round(en_v, 3)
            except (TypeError, ValueError):
                pass
        total_chars += len((seg.get("translated") or "").strip())
    # Skipped / merged-away lines are voiced as nothing, so they must not squeeze
    # the lines that remain: sanitize only the lines that will actually be voiced.
    state["segments"] = redub_engine.sanitize_segments(
        [sg for sg in (state.get("segments") or []) if (sg.get("translated") or "").strip()]
    )
    if total_chars <= 0:
        return jsonify({"error": "Nothing to voice: every line is empty or skipped."}), 400
    if total_chars > 20000:
        return jsonify({"error": "That is too much text for one redub (20,000 characters max)."}), 400
    if _would_exceed_pro_tts_quota(total_chars):
        return jsonify({
            "error": f"This redub would use {total_chars:,} characters and exceed your monthly TTS quota "
                     f"({_tts_monthly_quota_for_plan():,}/month). Quota resets next month."
        }), 429

    try:
        result = redub_engine.redub_render(
            video_bytes, filename, state,
            voice_id=voice_id, voice_id_b=voice_id_b or None,
            speed_pct=speed_pct, match_length=match_length, edited=True,
            music=music,
            bed_cache_path=os.path.join(redub_engine.REDUB_JOB_DIR, str(data.get("job_id") or ""), "bed.wav"),
        )
    except Exception as e:
        return api_error(e, "redub this video")

    char_count = int(result.get("char_count") or 0)
    if char_count:
        try:
            _bump_monthly_chars(char_count)
            _bump_pro_tts_chars(char_count)
        except Exception:
            pass

    return jsonify({
        "download_video_url": result.get("download_video_url"),
        "download_audio_url": result.get("download_audio_url"),
        "video_token": result.get("video_token"),
        "audio_token": result.get("audio_token"),
        "filename": result["filename"],
        "audio_filename": result["audio_filename"],
        "transcript": result["transcript"],
        "translated": result["translated"],
        "length_matched": result.get("length_matched", False),
        "original_duration_sec": result.get("original_duration_sec"),
        "length_note": result.get("length_note"),
        "voice_note": result.get("voice_note"),
        "translation_note": result.get("translation_note"),
        "char_count": char_count,
        "size_kb": result["size_kb"],
        "audio_size_kb": result["audio_size_kb"],
        "skipped_translation": result.get("skipped_translation", False),
        "target_lang": result.get("target_lang"),
        "voice_id": result.get("voice_id"),
        "timed_segments": result.get("timed_segments", 0),
        "engine": result.get("engine", "google_timed"),
        "job_id": str(data.get("job_id") or ""),
    })


@app.route("/api/tools/redub/source/<job_id>", methods=["GET"])
def api_redub_source(job_id):
    """Serve the uploaded video back to its owner so the review screen can play
    one line at a time. Range requests are supported (seeking)."""
    if not can("redub.use"):
        return jsonify({"error": "Video redub is a Pro feature."}), 402
    path = redub_engine.redub_job_video_path(job_id, _resume_owner())
    if not path:
        return jsonify({"error": "This review session has expired."}), 410
    import mimetypes
    try:
        _, fname, _st = redub_engine.load_redub_job(job_id, _resume_owner())
    except Exception:
        fname = "video.mp4"
    mime = mimetypes.guess_type(fname)[0] or "video/mp4"
    resp = send_file(path, mimetype=mime, conditional=True, max_age=0)
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@app.route("/api/tools/redub/download/<token>", methods=["GET"])
def api_redub_download(token):
    """Serve a short-lived redub output file (video or audio). Tokens expire in ~10 min."""
    import re as _re
    if not token or not _re.match(r"^[0-9]+_[a-f0-9]+\.(mp4|mp3)$", token):
        return jsonify({"error": "Invalid download token."}), 400
    redub_engine.sweep_redub_outputs()
    path = os.path.join(redub_engine.REDUB_OUT_DIR, token)
    if not os.path.isfile(path):
        return jsonify({"error": "File expired or not found. Please run redub again."}), 404
    mime = "video/mp4" if token.endswith(".mp4") else "audio/mpeg"
    download_name = "VoxCraft-Redub.mp4" if token.endswith(".mp4") else "VoxCraft-Redub-Audio.mp3"
    return send_file(path, mimetype=mime, as_attachment=True, download_name=download_name)


@app.route("/api/tts/preview", methods=["POST"])
def api_preview():
    data = request.get_json(force=True) or {}
    language = data.get("language", "US English")
    voice_id = data.get("voice_id")
    speed_pct = int(data.get("speed_pct", 100))

    if not voice_id:
        return jsonify({"error": "No voice selected."}), 400

    lim = get_limits()
    if not _under_limit("usage_previews", lim["FREE_PREVIEW_LIMIT"]):
        return jsonify({"error": f"Free preview limit reached ({lim['FREE_PREVIEW_LIMIT']}/day). Upgrade to Pro for unlimited previews."}), 402

    # Prefer user's first-line sample when provided (Studio "Preview my first line")
    custom = (data.get("text") or "").strip()
    text = custom[:200] if custom else default_preview_text(language)
    rate_str = f"{speed_pct - 100:+d}%"
    try:
        audio = tts_dispatch(text, voice_id, rate=rate_str, speed_pct=speed_pct)
    except Exception as e:
        return api_error(e, "generate this preview")

    _bump_counter("usage_previews")
    return send_file(io.BytesIO(audio), mimetype="audio/mpeg", download_name="VoxCraft-Preview.mp3")


@app.route("/api/tts/generate", methods=["POST"])
def api_generate():
    data = request.get_json(force=True) or {}
    text = (data.get("text") or "").strip()
    voice_id = data.get("voice_id")
    speed_pct = int(data.get("speed_pct", 100))
    ssml_mode = bool(data.get("ssml_mode", False))

    if not text:
        return jsonify({"error": "Please enter some text first."}), 400
    if not voice_id:
        return jsonify({"error": "No voice selected."}), 400

    lim = get_limits()
    char_limit_widget = None if is_pro() else lim["FREE_CHAR_LIMIT"]
    if char_limit_widget and len(text) > char_limit_widget:
        return jsonify({"error": f"Free plan allows up to {char_limit_widget:,} characters per generation. Shorten the script, or upgrade to Pro for longer generations."}), 429

    if _would_exceed_monthly_quota(len(text), lim["FREE_MONTHLY_CHAR_QUOTA"]):
        return jsonify({"error": f"Monthly free quota ({lim['FREE_MONTHLY_CHAR_QUOTA']:,} characters) is used up. It resets next month — or upgrade to Pro for a much higher monthly quota."}), 429

    if _would_exceed_pro_tts_quota(len(text)):
        return jsonify({"error": f"Monthly character quota reached for your plan ({_tts_monthly_quota_for_plan():,} characters/month). It resets at the start of next month — contact support if you need more."}), 429

    # Atomic reserve so parallel free tabs cannot each pass a read-only
    # check and overshoot the daily cap. Refund if TTS itself fails.
    if not is_pro():
        if not usage_tracking.try_bump_daily_counter(request, "usage_singles", lim["FREE_DAILY_ACTIONS"]):
            return jsonify({"error": f"Daily free limit reached ({lim['FREE_DAILY_ACTIONS']} generations/day). Resets at midnight UTC — or upgrade to Pro to remove the daily generation cap."}), 429

    rate_str = f"{speed_pct - 100:+d}%"
    text = apply_pronunciation_dict(text, persistence.load_pronunciation_dict())
    do_normalize = bool(data.get("normalize", False))
    tts_meta: dict = {}
    try:
        auto_pause = bool(data.get("auto_pause", False)) and not ssml_mode
        audio = tts_dispatch(
            text, voice_id, rate=rate_str, ssml_mode=ssml_mode,
            speed_pct=speed_pct, auto_pause=auto_pause, _meta=tts_meta,
        )
        if do_normalize and audio:
            try:
                audio = audio_tools.normalize(audio, "gen.mp3", target_dbfs=-3.0)
            except Exception:
                pass
    except Exception as e:
        if not is_pro():
            usage_tracking.refund_daily_counter(request, "usage_singles")
        # Don't leak internal stack traces to the client
        return jsonify({"error": "Could not generate audio right now. Please try again in a moment."}), 500

    _bump_monthly_chars(len(text))
    _bump_pro_tts_chars(len(text))

    timestamp = int(time.time())
    filename = f"VoxCraft-TTS-{timestamp}.mp3"
    voice_note = None
    if tts_meta.get("engine") == "gtts_fallback":
        # Same honest notice redub already returns — selected neural voice was
        # unavailable (e.g. newer locales like Punjabi on the free endpoint).
        voice_note = (
            "Your selected voice was temporarily unavailable, so a substitute voice was used instead "
            "(gender/accent may not match what you picked). Try generating again, or pick another voice."
        )
    return jsonify({
        "audio_b64": base64.b64encode(audio).decode("ascii"),
        "filename": filename,
        "size_kb": round(len(audio) / 1024, 1),
        "voice_note": voice_note,
        "engine": tts_meta.get("engine") or "edge-tts",
    })


@app.route("/api/tts/batch", methods=["POST"])
def api_batch():
    data = request.get_json(force=True) or {}
    lines = [ln.strip() for ln in (data.get("lines") or []) if ln.strip()]
    voice_id = data.get("voice_id")
    speed_pct = int(data.get("speed_pct", 100))

    if not lines:
        return jsonify({"error": "No lines to generate."}), 400
    if not voice_id:
        return jsonify({"error": "No voice selected."}), 400

    lim = get_limits()
    max_lines = lim["PRO_BATCH_MAX"] if is_pro() else lim["FREE_BATCH_MAX_LINES"]
    if len(lines) > max_lines:
        return jsonify({"error": f"{'Pro' if is_pro() else 'Free'} plan limit is {max_lines} lines."}), 402

    if not is_pro():
        if not usage_tracking.try_bump_daily_counter(request, "usage_batches", lim["FREE_BATCH_LIMIT"]):
            return jsonify({"error": f"Free batch limit reached ({lim['FREE_BATCH_LIMIT']}/day). Upgrade to Pro for more batch runs."}), 402

    total_chars = sum(len(ln) for ln in lines)
    if _would_exceed_monthly_quota(total_chars, lim["FREE_MONTHLY_CHAR_QUOTA"]):
        return jsonify({"error": f"This batch would exceed your monthly free quota of {lim['FREE_MONTHLY_CHAR_QUOTA']:,} characters. Upgrade to Pro for a higher monthly quota, or wait until next month."}), 402

    if _would_exceed_pro_tts_quota(total_chars):
        return jsonify({"error": f"This batch would exceed your monthly quota of {_tts_monthly_quota_for_plan():,} characters for your plan. It resets at the start of next month — contact support if you need more."}), 402

    rate_str = f"{speed_pct - 100:+d}%"
    results = []
    errors = []
    timestamp_base = int(time.time())
    pron_dict = persistence.load_pronunciation_dict()  # loaded once per batch, not once per line

    for idx, line in enumerate(lines):
        try:
            audio = tts_dispatch(apply_pronunciation_dict(line, pron_dict), voice_id, rate=rate_str, speed_pct=speed_pct)
            fname = f"VoxCraft-TTS-{idx + 1:02d}-{timestamp_base}.mp3"
            results.append({"idx": idx + 1, "text": line, "filename": fname, "audio": audio})
            _bump_monthly_chars(len(line))  # only bump for lines that actually succeeded
            _bump_pro_tts_chars(len(line))
        except Exception as e:
            app.logger.error(f"[api] batch line {idx + 1} failed: {e}\n{traceback.format_exc()}")
            errors.append(f"Line {idx + 1}: could not be generated.")

    if not results:
        if not is_pro():
            usage_tracking.refund_daily_counter(request, "usage_batches")
        return jsonify({"error": "All lines failed to generate.", "details": errors}), 500

    # Daily batch slot already reserved atomically above (try_bump).

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for item in results:
            zf.writestr(item["filename"], item["audio"])
    zip_buf.seek(0)

    # Optional one-file merge of all batch clips (short crossfade)
    merged_b64 = None
    merged_filename = None
    try:
        if len(results) >= 2:
            from pydub import AudioSegment
            combined = None
            for item in results:
                seg = AudioSegment.from_file(io.BytesIO(item["audio"]), format="mp3")
                if combined is None:
                    combined = seg
                else:
                    cf = min(40, len(combined) // 4, len(seg) // 4)
                    if cf > 5:
                        combined = combined.append(seg, crossfade=cf)
                    else:
                        combined += AudioSegment.silent(duration=120)
                        combined += seg
            mbuf = io.BytesIO()
            combined.export(mbuf, format="mp3", bitrate="192k")
            merged_b64 = base64.b64encode(mbuf.getvalue()).decode("ascii")
            merged_filename = f"VoxCraft-TTS-Batch-Merged-{timestamp_base}.mp3"
        elif len(results) == 1:
            merged_b64 = base64.b64encode(results[0]["audio"]).decode("ascii")
            merged_filename = results[0]["filename"]
    except Exception:
        merged_b64 = None

    return jsonify({
        "clips": [
            {"idx": r["idx"], "text": r["text"], "filename": r["filename"],
             "audio_b64": base64.b64encode(r["audio"]).decode("ascii")}
            for r in results
        ],
        "zip_b64": base64.b64encode(zip_buf.getvalue()).decode("ascii"),
        "zip_filename": f"VoxCraft-TTS-Batch-{timestamp_base}.zip",
        "merged_b64": merged_b64,
        "merged_filename": merged_filename,
        "errors": errors,
    })


# ---------------------------------------------------------------------------
# Public developer API (/api/v1/...) — the paid, metered API product.
# Distinct from every /api/... route above: those are called by VoxCraft's
# own frontend JS using session/CSRF auth; these are called by external
# developers' own code using a Bearer API key. See api_keys.py for the
# full design rationale (fixed monthly quota rather than true metered
# billing, hashed-at-rest keys, the concurrency-safe usage counter).
# ---------------------------------------------------------------------------
API_MAX_CHARS_PER_REQUEST = 5000  # generous single-request cap — mainly to stop one oversized request from being the ONLY thing standing between a customer and their whole month's quota in one shot


def _api_v1_authenticate():
    """Returns (record, error_response_or_None). Shared by every /api/v1/
    route so auth/active-check logic lives in exactly one place."""
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None, (jsonify({"error": "Missing or malformed Authorization header. Expected: Bearer <api_key>"}), 401)
    raw_key = auth_header[len("Bearer "):].strip()
    record = api_keys.find_key_record(raw_key)
    if not record:
        return None, (jsonify({"error": "Invalid API key."}), 401)
    if not record.get("active", True):
        return None, (jsonify({"error": "This API key has been revoked."}), 403)
    return record, None


@app.route("/api/v1/voices", methods=["GET"])
def api_v1_voices():
    """Lets a developer discover valid voice_id values without needing to
    read separate docs first — small addition, meaningfully better
    first-run experience. Requires a valid key (even though the data
    itself isn't sensitive) so an unauthenticated key-tester can't be used
    as a free discovery/scraping endpoint."""
    record, err = _api_v1_authenticate()
    if err:
        return err
    return jsonify({
        "voices": [
            {"language": lang, "name": name, "voice_id": vid}
            for lang, voice_map in VOICES.items()
            for name, vid in voice_map.items()
            if api_keys.voice_allowed(record, vid)
        ]
    })


@app.route("/api/v1/usage", methods=["GET"])
def api_v1_usage():
    """Self-service usage report for the key holder: remaining quota or
    prepaid balance, limits, and a per-day history (last 31 days) — what a
    wholesale/reseller partner needs to reconcile against their own billing
    without emailing us."""
    record, err = _api_v1_authenticate()
    if err:
        return err
    return jsonify(api_keys.usage_report(record))


@app.route("/api/v1/tts", methods=["POST"])
def api_v1_tts():
    """POST { "text": "...", "voice_id": "en-US-AvaNeural", "rate": "+0%" }
    Header: Authorization: Bearer <api_key>
    Returns: audio/mpeg binary on success, JSON error otherwise.

    Deducts from the key's monthly character quota only on SUCCESSFUL
    generation — mirrors the browser-side _bump_monthly_chars() pattern,
    for the same reason: a customer shouldn't pay quota for a request
    that failed on VoxCraft's end (a bad voice_id, an engine error)."""
    record, err = _api_v1_authenticate()
    if err:
        return err

    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    voice_id = (data.get("voice_id") or "").strip()
    rate = (data.get("rate") or "+0%").strip()

    if not text:
        return jsonify({"error": "'text' is required."}), 400
    max_chars = api_keys.effective_max_chars(record, API_MAX_CHARS_PER_REQUEST)
    if len(text) > max_chars:
        return jsonify({"error": f"'text' exceeds the {max_chars}-character limit per request. Split into multiple calls."}), 400
    if not voice_id:
        return jsonify({"error": "'voice_id' is required. See GET /api/v1/voices for valid values."}), 400

    valid_voice_ids = {vid for voice_map in VOICES.values() for vid in voice_map.values()}
    if voice_id not in valid_voice_ids:
        return jsonify({"error": f"Unknown voice_id '{voice_id}'. See GET /api/v1/voices for valid values."}), 400
    if not api_keys.voice_allowed(record, voice_id):
        return jsonify({"error": f"voice_id '{voice_id}' is not enabled for this API key. See GET /api/v1/voices for the voices you can use."}), 403

    # Per-key requests-per-minute limit (0 = unlimited). Checked after cheap
    # validation so a malformed request doesn't burn the customer's window.
    rate_ok, retry_after, rate_left = api_keys.check_rate_limit(record)
    if not rate_ok:
        resp = jsonify({"error": "Rate limit exceeded for this API key.",
                        "rpm_limit": record.get("rpm_limit"), "retry_after_seconds": retry_after})
        resp.status_code = 429
        resp.headers["Retry-After"] = str(retry_after)
        return resp

    prepaid = api_keys.is_prepaid(record)
    if api_keys.would_exceed_quota(record, len(text)):
        usage = api_keys.get_usage(record["key_hash"])
        if prepaid:
            return jsonify({
                "error": "Insufficient prepaid balance for this API key. Please top up.",
                "prepaid_balance": usage.get("balance", 0),
                "requested_characters": len(text),
            }), 402
        return jsonify({
            "error": "Monthly character quota exceeded for this API key.",
            "quota": record["monthly_char_quota"],
            "used_this_period": usage["chars_used"],
        }), 429

    processed_text = apply_pronunciation_dict(text, persistence.load_pronunciation_dict())
    try:
        audio = tts_dispatch(processed_text, voice_id, rate=rate)
    except Exception as e:
        return api_error(e, "generate this audio")

    api_keys.bump_usage(record["key_hash"], len(text), prepaid=prepaid)
    usage_after = api_keys.get_usage(record["key_hash"])

    resp = send_file(io.BytesIO(audio), mimetype="audio/mpeg", download_name="VoxCraft-Speech.mp3")
    # Informational headers so a developer's own client code can proactively
    # back off before hitting 429/402 (enforcement already happened above).
    # X-Quota-Remaining is the prepaid balance for prepaid keys.
    if not prepaid:
        resp.headers["X-Quota-Limit"] = str(record["monthly_char_quota"])
    resp.headers["X-Quota-Used"] = str(usage_after["chars_used"])
    resp.headers["X-Quota-Remaining"] = str(api_keys.remaining_chars(record, usage_after))
    if int(record.get("rpm_limit") or 0) > 0:
        resp.headers["X-RateLimit-Limit"] = str(record["rpm_limit"])
        resp.headers["X-RateLimit-Remaining"] = str(max(0, rate_left))
    return resp


@app.before_request
def _voice_clone_coming_soon():
    """Voice cloning is parked ("coming soon") while features.VOICE_CLONE_ENABLED
    is off. One guard covers every /api/clone/* endpoint; the route code below
    is untouched so setting VOICE_CLONE_ENABLED=1 brings it straight back."""
    if not features.VOICE_CLONE_ENABLED and request.path.startswith("/api/clone/"):
        return jsonify({"error": features.VOICE_CLONE_COMING_SOON, "coming_soon": True}), 503


@app.route("/api/clone/upload", methods=["POST"])
def api_clone_upload():
    """Pro+-only: upload a reference clip (~10s+) to clone a voice from.
    TODO: this saves to /tmp, which is wiped on every VPS redeploy/restart —
    fine for a same-session clone-then-generate flow, but if you want cloned
    voices to persist across sessions, save the reference clip to your
    GitHub-persisted storage (same pattern as your other config data) instead.
    """
    if not can("clone.use"):
        return jsonify({"error": "Voice cloning is a Pro+ feature."}), 402

    file = request.files.get("reference_audio")
    if not file or not file.filename:
        return jsonify({"error": "No file uploaded."}), 400

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in (".wav", ".mp3", ".m4a", ".ogg"):
        return jsonify({"error": "Please upload a WAV, MP3, M4A, or OGG clip."}), 400

    ref_id = f"{int(time.time())}_{secure_filename(file.filename)}"
    path = os.path.join(CLONE_UPLOAD_DIR, ref_id)
    file.save(path)

    # Lightweight reference quality hints (duration + level) — non-blocking warnings
    quality = {"ok": True, "warnings": []}
    try:
        from pydub import AudioSegment
        seg = AudioSegment.from_file(path)
        dur = len(seg) / 1000.0
        if dur < 3:
            quality["warnings"].append("Reference is very short (<3s). 5–15 seconds of clear speech works best.")
            quality["ok"] = False
        elif dur < 5:
            quality["warnings"].append("Reference is under 5s — results may be weaker. Aim for 5–15s.")
        elif dur > 45:
            quality["warnings"].append("Reference is long (>45s). Consider using a clean 10–20s section for better match.")
        if seg.dBFS < -40:
            quality["warnings"].append("Reference is very quiet. Record closer to the mic or raise input level.")
        if seg.dBFS > -3:
            quality["warnings"].append("Reference may be clipping. Use a slightly quieter recording.")
        quality["duration_sec"] = round(dur, 2)
        quality["dbfs"] = round(seg.dBFS, 1)
    except Exception:
        pass

    return jsonify({"reference_id": ref_id, "quality": quality})


# Longer than Studio previews — clone engines want ~5–15s of clear speech.
_CLONE_TTS_REF_SAMPLES = {
    "en": (
        "Hello, this is a short sample for voice cloning. "
        "I am speaking clearly in a quiet setting so the model can learn my tone and pace. "
        "Please use this reference only for authorized synthesis."
    ),
    "hi": (
        "नमस्ते, यह वॉइस क्लोनिंग के लिए एक छोटा नमूना है। "
        "मैं साफ़ आवाज़ में बोल रहा हूँ ताकि मॉडल मेरी आवाज़ समझ सके।"
    ),
    "ur": (
        "السلام علیکم، یہ وائس کلوننگ کے لیے ایک مختصر نمونہ ہے۔ "
        "میں صاف آواز میں بول رہا ہوں تاکہ ماڈل میری آواز سیکھ سکے۔"
    ),
}


def _clone_ref_sample_for_voice(voice_id: str, custom_text: str = "") -> tuple:
    """Return (text, language_label) for a TTS-as-clone-reference sample."""
    custom = (custom_text or "").strip()
    if custom:
        # Cap so we stay near 5–15s, not a full chapter
        return custom[:400], "custom"
    vid = (voice_id or "").lower()
    if vid.startswith("ur-") or "urdu" in vid:
        return _CLONE_TTS_REF_SAMPLES["ur"], "Urdu"
    if vid.startswith("hi-") or "hindi" in vid:
        return _CLONE_TTS_REF_SAMPLES["hi"], "Hindi"
    return _CLONE_TTS_REF_SAMPLES["en"], "English"


@app.route("/api/clone/from-tts-voice", methods=["POST"])
def api_clone_from_tts_voice():
    """Pro+-only: synthesize a short Studio (stock TTS) clip and register it
    as a clone reference_id — same shape as /api/clone/upload, so the rest
    of the clone UI (generate / save) needs no special path.

    This is the 'Use a Studio voice' option: pick a neural voice + optional
    sample line → server runs tts_dispatch → writes into CLONE_UPLOAD_DIR.
    """
    if not can("clone.use"):
        return jsonify({"error": "Voice cloning is a Pro+ feature."}), 402

    data = request.get_json(force=True) or {}
    voice_id = (data.get("voice_id") or "").strip()
    if not voice_id:
        return jsonify({"error": "Select a Studio voice."}), 400

    known = {vid for lang_voices in VOICES.values() for vid in lang_voices.values()}
    if voice_id not in known:
        return jsonify({"error": "Unknown voice."}), 400

    # Free-tier-only voices vs Pro catalogue: clone is Pro+, so all VOICES ok
    text, lang_label = _clone_ref_sample_for_voice(voice_id, data.get("text") or "")
    if len(text) < 20:
        return jsonify({"error": "Sample text is too short — use at least a full sentence."}), 400

    try:
        audio = tts_dispatch(text, voice_id, rate="+0%", speed_pct=100)
    except Exception as e:
        return api_error(e, "generate a Studio voice reference")

    if not audio:
        return jsonify({"error": "TTS returned empty audio."}), 500

    safe_vid = secure_filename(voice_id) or "voice"
    ref_id = f"{int(time.time())}_tts_{safe_vid}.mp3"
    path = os.path.join(CLONE_UPLOAD_DIR, ref_id)
    with open(path, "wb") as f:
        f.write(audio)

    quality = {"ok": True, "warnings": [], "source": "studio_tts", "voice_id": voice_id}
    try:
        from pydub import AudioSegment
        seg = AudioSegment.from_file(path)
        dur = len(seg) / 1000.0
        quality["duration_sec"] = round(dur, 2)
        quality["dbfs"] = round(seg.dBFS, 1)
        if dur < 3:
            quality["warnings"].append("Generated reference is very short (<3s). Try a longer sample line.")
            quality["ok"] = False
        elif dur < 5:
            quality["warnings"].append("Generated reference is under 5s — cloning may be weaker.")
        # Soft product note: cloning stock TTS is often similar to using TTS directly
        quality["warnings"].append(
            "Studio voices are synthetic. Cloning them is useful for testing; "
            "best results usually come from a real human recording."
        )
    except Exception:
        pass

    return jsonify({
        "reference_id": ref_id,
        "quality": quality,
        "ref_text": text[:300],
        "voice_id": voice_id,
        "language": lang_label,
    })


def _voice_usable_by(voice: dict, license_key: str) -> bool:
    """
    A voice is usable by a given license if they own it, OR if it's been
    explicitly made public (access="public"). Missing/legacy voices with
    no "access" key at all default to private -- same as before this
    feature existed, nothing becomes public just by omission.
    """
    if not voice:
        return False
    if voice.get("license_key") == license_key:
        return True
    return voice.get("access") == "public"


@app.route("/api/clone/voices/save", methods=["POST"])
def api_clone_voice_save():
    """Pro+-only: permanently save a just-uploaded reference clip as a
    reusable voice, gated on the customer explicitly checking the consent
    popup (they own/have permission for this voice and license it to us).
    Without consent == true this refuses outright — no partial save."""
    if not can("clone.use"):
        return jsonify({"error": "Voice cloning is a Pro+ feature."}), 402

    license_key = _effective_license_key()
    if not license_key:
        return jsonify({"error": "Session expired — please re-activate your license."}), 401

    data = request.get_json(force=True) or {}
    reference_id = data.get("reference_id")
    name = (data.get("name") or "").strip()
    consent = data.get("consent") is True
    ref_text = (data.get("ref_text") or "").strip()[:300]

    if not reference_id:
        return jsonify({"error": "Upload a reference clip first."}), 400
    if not name:
        return jsonify({"error": "Give this voice a name."}), 400
    if not consent:
        return jsonify({"error": "You must confirm the consent statement to save a voice."}), 400

    src_path = os.path.join(CLONE_UPLOAD_DIR, reference_id)
    if not os.path.exists(src_path):
        return jsonify({"error": "Reference clip not found — please re-upload."}), 400

    if persistence.count_voices_for_license(license_key) >= MAX_SAVED_VOICES_PER_LICENSE:
        return jsonify({"error": f"You can save up to {MAX_SAVED_VOICES_PER_LICENSE} voices. Delete one first."}), 400

    import uuid
    import shutil
    ext = os.path.splitext(reference_id)[1].lower() or ".wav"
    voice_id = uuid.uuid4().hex
    dest_filename = f"{voice_id}{ext}"
    dest_path = os.path.join(VOICE_REFS_DIR, dest_filename)
    shutil.copy2(src_path, dest_path)

    now_iso = dt.datetime.utcnow().isoformat() + "Z"
    persistence.save_voice(voice_id, license_key, {
        "name": name[:80],
        "filename": dest_filename,
        "created_at": now_iso,
        "ref_text": ref_text,
        "access": "private",
    })

    # Permanent, never-pruned evidence trail — kept even if the voice is
    # later deleted by the customer.
    ip_hash = usage_tracking.hash_ip(usage_tracking.get_client_ip(request))
    persistence.record_voice_consent({
        "voice_id": voice_id,
        "license_key": license_key,
        "ip_hash": ip_hash,
        "consented_at": now_iso,
        "consent_version": VOICE_CONSENT_VERSION,
        "consent_text": VOICE_CONSENT_TEXT,
    })

    return jsonify({"id": voice_id, "name": name[:80], "created_at": now_iso})


@app.route("/api/clone/voices", methods=["GET"])
def api_clone_voices_list():
    """Pro+-only: list the current license's saved voices for a picker UI."""
    if not can("clone.use"):
        return jsonify({"error": "Voice cloning is a Pro+ feature."}), 402
    license_key = _effective_license_key()
    if not license_key:
        return jsonify({"error": "Session expired — please re-activate your license."}), 401

    voices = persistence.load_voices_for_license(license_key)
    return jsonify({
        "voices": [
            {
                "id": v["id"],
                "name": v.get("name", "Untitled voice"),
                "created_at": v.get("created_at", ""),
                "ref_text": v.get("ref_text", ""),
                "access": v.get("access", "private"),
            }
            for v in voices
        ]
    })


@app.route("/api/clone/voices/public", methods=["GET"])
def api_clone_voices_public():
    """
    Pro+-only: the shared community library -- voices any user has
    explicitly opted into making public (see /api/clone/voices/<id>/access).
    Deliberately omits filename/license_key so a caller can't reach the
    raw audio file path or learn whose account a voice belongs to; usage
    still goes through /api/clone/generate like any saved voice, which
    resolves the id server-side.
    """
    if not can("clone.use"):
        return jsonify({"error": "Voice cloning is a Pro+ feature."}), 402
    if not _effective_license_key():
        return jsonify({"error": "Session expired — please re-activate your license."}), 401

    voices = persistence.load_public_voices()
    return jsonify({
        "voices": [
            {
                "id": v["id"],
                "name": v.get("name", "Untitled voice"),
                "ref_text": v.get("ref_text", ""),
            }
            for v in voices
        ]
    })


@app.route("/api/clone/voices/<voice_id>/access", methods=["POST"])
def api_clone_voice_set_access(voice_id):
    """
    Owner-only: flip a saved voice between private and public. Going
    public requires a fresh, explicit consent check on THIS request (see
    VOICE_PUBLIC_CONSENT_TEXT) -- the original save-time consent doesn't
    cover this, it only ever granted generation "on my request". Going
    back to private needs no consent, only ownership.
    """
    if not can("clone.use"):
        return jsonify({"error": "Voice cloning is a Pro+ feature."}), 402
    license_key = _effective_license_key()
    if not license_key:
        return jsonify({"error": "Session expired — please re-activate your license."}), 401

    data = request.get_json(force=True) or {}
    access = (data.get("access") or "").strip().lower()
    if access not in ("public", "private"):
        return jsonify({"error": "access must be \"public\" or \"private\"."}), 400

    voice = persistence.get_voice(voice_id)
    if not voice or voice.get("license_key") != license_key:
        return jsonify({"error": "Saved voice not found."}), 404

    now_iso = dt.datetime.utcnow().isoformat() + "Z"

    if access == "public":
        if data.get("consent") is not True:
            return jsonify({"error": "You must confirm the public-sharing consent statement first.",
                             "consent_text": VOICE_PUBLIC_CONSENT_TEXT}), 400
        ok = persistence.set_voice_access(voice_id, license_key, "public", made_public_at=now_iso)
        if ok:
            ip_hash = usage_tracking.hash_ip(usage_tracking.get_client_ip(request))
            persistence.record_voice_consent({
                "voice_id": voice_id,
                "license_key": license_key,
                "ip_hash": ip_hash,
                "consented_at": now_iso,
                "consent_version": VOICE_PUBLIC_CONSENT_VERSION,
                "consent_text": VOICE_PUBLIC_CONSENT_TEXT,
                "action": "made_public",
            })
    else:
        ok = persistence.set_voice_access(voice_id, license_key, "private")

    if not ok:
        return jsonify({"error": "Could not update this voice."}), 400

    return jsonify({"id": voice_id, "access": access})


@app.route("/api/clone/voices/<voice_id>", methods=["DELETE"])
def api_clone_voice_delete(voice_id):
    """Pro+-only: delete a saved voice. Ownership-checked — deleting someone
    else's voice_id (or a stale/mistyped one) is a no-op 404, not a leak."""
    if not can("clone.use"):
        return jsonify({"error": "Voice cloning is a Pro+ feature."}), 402
    license_key = _effective_license_key()
    if not license_key:
        return jsonify({"error": "Session expired — please re-activate your license."}), 401

    voice = persistence.get_voice(voice_id)
    if not voice or voice.get("license_key") != license_key:
        return jsonify({"error": "Saved voice not found."}), 404

    deleted = persistence.delete_voice(voice_id, license_key)
    if deleted:
        path = os.path.join(VOICE_REFS_DIR, voice["filename"])
        if os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass  # DB row is already gone; an orphaned file isn't harmful, just wasted disk
    return jsonify({"deleted": deleted})


@app.route("/api/clone/reference/transcribe", methods=["POST"])
def api_clone_reference_transcribe():
    """Auto-fill the F5-TTS ref_text box by running the reference clip
    through the same ASR already used by the standalone Transcribe tool
    (audio_tools.transcribe), forced to hi-IN. This is intentionally NOT
    routed through Whisper or through language=None auto-detect — both of
    those are what mis-detected Hindi/Urdu as English in the original
    "voice-shaped noise" bug. Forcing hi-IN makes Google's ASR return
    Devanagari directly, which is exactly what F5's ref_text needs.

    This is a convenience default, not a source of truth — Google's ASR
    still makes ordinary mistakes (named entities, homophones), so the
    result is always returned as an editable pre-fill, never auto-submitted
    for generation without the option to review it.
    """
    if not can("clone.use"):
        return jsonify({"error": "Voice cloning is a Pro+ feature."}), 402

    data = request.get_json(force=True) or {}
    reference_id = data.get("reference_id")
    saved_voice_id = data.get("saved_voice_id")
    if not reference_id and not saved_voice_id:
        return jsonify({"error": "No reference clip specified."}), 400

    if saved_voice_id:
        license_key = _effective_license_key()
        voice = persistence.get_voice(saved_voice_id)
        if not _voice_usable_by(voice, license_key):
            return jsonify({"error": "Saved voice not found."}), 404
        path = os.path.join(VOICE_REFS_DIR, voice["filename"])
        filename = voice["filename"]
    else:
        path = os.path.join(CLONE_UPLOAD_DIR, reference_id)
        filename = reference_id

    if not os.path.exists(path):
        return jsonify({"error": "Reference clip not found — try re-uploading it."}), 404

    try:
        with open(path, "rb") as f:
            file_bytes = f.read()
        result = audio_tools.transcribe(file_bytes, filename, "hi-IN")
    except Exception as e:
        return api_error(e, "auto-transcribe this clip", status=502)

    return jsonify({"text": result["text"]})


@app.route("/api/clone/generate", methods=["POST"])
def api_clone_generate():
    if not can("clone.use"):
        return jsonify({"error": "Voice cloning is a Pro+ feature."}), 402

    license_key = _effective_license_key()
    # In-flight jobs (queued/generating, not yet billed) count toward both
    # limits too — otherwise a burst of requests fired before any of them
    # completes would each see the billed count as still low and all get
    # dispatched. See clone_engine.count_active_jobs_for_license().
    _clone_in_flight = 0
    if license_key:
        from clone_engine import count_active_jobs_for_license as _clone_in_flight_fn
        _clone_in_flight = _clone_in_flight_fn(license_key)
    _clone_day = int(get_limits().get("CLONE_DAILY_LIMIT") or CLONE_DAILY_LIMIT)
    if license_key and usage_tracking.get_license_daily_counter(license_key, "clone_gen") + _clone_in_flight >= _clone_day:
        log_site_issue("limit", "clone daily backstop", f"Daily voice-cloning limit reached ({_clone_day}/day, {_clone_in_flight} in progress)", status=429)
        return jsonify({"error": f"Daily voice-cloning limit reached ({_clone_day}/day). "
                                  f"This resets at midnight — contact support if you need a higher limit."}), 429
    _clone_mo = int(get_limits().get("CLONE_MONTHLY_LIMIT") or CLONE_MONTHLY_LIMIT)
    if license_key and usage_tracking.get_license_monthly_counter(license_key, "clone_gen") + _clone_in_flight >= _clone_mo:
        log_site_issue("limit", "clone monthly quota", f"Monthly voice-cloning limit reached ({_clone_mo}/month, {_clone_in_flight} in progress)", status=429)
        return jsonify({"error": f"Monthly voice-cloning limit reached ({_clone_mo}/month) for your plan. "
                                  f"It resets at the start of next month — contact support if you need more."}), 429

    data = request.get_json(force=True) or {}
    text = (data.get("text") or "").strip()
    reference_id = data.get("reference_id")
    saved_voice_id = data.get("saved_voice_id")
    language_id = (data.get("language_id") or "en").strip().lower()
    engine = (data.get("engine") or "chatterbox").strip().lower()

    if not text:
        return jsonify({"error": "Please enter some text first."}), 400
    if len(text) > CLONE_CHAR_LIMIT:
        return jsonify({"error": f"Cloned-voice generations are capped at {CLONE_CHAR_LIMIT} characters."}), 400
    if not reference_id and not saved_voice_id:
        return jsonify({"error": "Upload a reference clip or pick a saved voice first."}), 400
    if engine not in modal_client.VALID_ENGINES:
        return jsonify({"error": f"Unknown engine '{engine}'."}), 400

    if saved_voice_id:
        voice = persistence.get_voice(saved_voice_id)
        license_key = _effective_license_key()
        if not _voice_usable_by(voice, license_key):
            return jsonify({"error": "Saved voice not found."}), 404
        path = os.path.join(VOICE_REFS_DIR, voice["filename"])
        if not os.path.exists(path):
            return jsonify({"error": "Saved voice's audio file is missing — please re-save it."}), 400
    else:
        path = os.path.join(CLONE_UPLOAD_DIR, reference_id)
        if not os.path.exists(path):
            return jsonify({"error": "Reference clip not found — please re-upload."}), 400

    # Language ID is passed through to clone_engine, which handles
    # Urdu transliteration internally via urdu_transliteration.prepare_text_for_tts().
    # The Modal worker only accepts "en" or "hi" — clone_engine resolves this.
    if language_id not in ("en", "hi", "ur"):
        language_id = "en"

    ref_text = (data.get("ref_text") or "").strip()
    # If the caller didn't type one this time but the saved voice already
    # has a ref_text attached from when it was saved, reuse it — this is
    # what makes ref_text "cached" per voice instead of needing retyping
    # on every generation.
    if not ref_text and saved_voice_id:
        ref_text = (voice.get("ref_text") or "").strip()

    try:
        job_id = start_clone_job(
            text,
            path,
            language_id=language_id,
            engine=engine,
            ref_text=ref_text,
            license_key=license_key or "",
        )
    except Exception as e:
        # Full traceback goes server-side only — it was previously returned
        # straight in the JSON response, which leaked file paths and
        # internal structure to anyone who could trigger an error here
        # (any Pro+ user, intentionally or not).
        import traceback
        app.logger.error(f"Failed to start clone job: {e}\n{traceback.format_exc()}")
        return jsonify({"error": "Failed to start the clone job — please try again."}), 500

    if not job_id:
        return jsonify({"error": "Failed to create clone job — no job ID returned."}), 500

    # Quota charged only when status becomes done (see api_clone_status).
    return jsonify({"job_id": job_id})


@app.route("/api/clone/status/<job_id>")
def api_clone_status(job_id):
    # No ownership/session check by design: job_id is a uuid4() (122 bits
    # of randomness — not guessable or brute-forceable) and jobs expire
    # after JOB_MAX_AGE_SECONDS (20 min, see clone_engine.py's sweep
    # thread). This is the same "capability URL" pattern as an unlisted
    # video link or a password-reset link — possession of the ID is the
    # authorization, deliberately, not an oversight. If that assumption
    # ever changes (e.g. job_ids become shorter/sequential/predictable),
    # this needs a real ownership check tied to the session that started
    # the job.
    if not job_id or not isinstance(job_id, str):
        return jsonify({"error": "Invalid job ID."}), 400

    job = get_job(job_id)
    if not job:
        # BUG FIX: "Unknown job." was too vague. Distinguish between:
        # - Job never existed (bad ID from frontend)
        # - Job expired/cleaned up (normal for old jobs)
        # - Job exists on a different worker (gunicorn multi-worker issue)
        return jsonify({
            "error": "Job not found. It may have expired, been cleaned up, or the job ID is invalid. Please try generating again."
        }), 404

    if job["status"] == "done":
        # Charge quota once, only on successful completion.
        try:
            from clone_engine import claim_quota_bill
            bill_key = claim_quota_bill(job_id)
            if bill_key:
                usage_tracking.bump_license_daily_counter(bill_key, "clone_gen")
                usage_tracking.bump_license_monthly_counter(bill_key, "clone_gen")
        except Exception:
            app.logger.exception("clone quota bill failed")
        return jsonify({
            "status": "done",
            "audio_b64": base64.b64encode(job["audio"]).decode("ascii"),
            "chunks_generated": job.get("chunks_generated", 1),
            "duration_seconds": job.get("duration_seconds", 0.0)
        })
    if job["status"] == "error":
        return jsonify({
            "status": "error",
            "error": job.get("error", "Unknown error during voice cloning."),
            "detail": job.get("error_detail", "")
        })
    return jsonify({
        "status": job["status"],
        "progress": job.get("progress", 0),
        "message": job.get("message", "Processing...")
    })


# ---------------------------------------------------------------------------
# Music generation (Replicate-hosted ACE-Step) — Pro+-only, real $ cost per run
# ---------------------------------------------------------------------------
MUSIC_MAX_DURATION_SEC = 120  # keep runs (and cost) bounded — tune in admin later if you add a limits field


@app.route("/api/music/generate", methods=["POST"])
def api_music_generate():
    # The built-in code-based generator is CPU-only, so it is open to everyone
    # (free tier uses the shared daily-action counter; Pro is unlimited apart
    # from the backstop below). The Pro+/GPU gate only applies if the ACE-Step
    # backend is switched back on (features.MUSIC_GPU_ENABLED).
    if features.MUSIC_GPU_ENABLED and not can("music.use"):
        return jsonify({"error": "Music generation is a Pro+ feature."}), 402

    license_key = _effective_license_key()
    if not features.MUSIC_GPU_ENABLED and not is_pro():
        _lim = get_limits()
        if not _check_and_bump("usage_music", int(_lim["FREE_DAILY_ACTIONS"])):
            return jsonify({"error": f"Free daily limit reached ({_lim['FREE_DAILY_ACTIONS']}/day). Upgrade to Pro for unlimited."}), 402
    _music_in_flight = 0
    if license_key:
        _music_in_flight = music_engine.count_active_jobs_for_license(license_key)
    _music_day = int(get_limits().get("MUSIC_DAILY_LIMIT") or MUSIC_DAILY_LIMIT)
    if license_key and usage_tracking.get_license_daily_counter(license_key, "music_gen") + _music_in_flight >= _music_day:
        log_site_issue("limit", "music daily backstop", f"Daily music-generation limit reached ({_music_day}/day, {_music_in_flight} in progress)", status=429)
        return jsonify({"error": f"Daily music-generation limit reached ({_music_day}/day). "
                                  f"This resets at midnight — contact support if you need a higher limit."}), 429
    _music_mo = int(get_limits().get("MUSIC_MONTHLY_LIMIT") or MUSIC_MONTHLY_LIMIT)
    if features.MUSIC_GPU_ENABLED and license_key and usage_tracking.get_license_monthly_counter(license_key, "music_gen") + _music_in_flight >= _music_mo:
        log_site_issue("limit", "music monthly quota", f"Monthly music-generation limit reached ({_music_mo}/month, {_music_in_flight} in progress)", status=429)
        return jsonify({"error": f"Monthly music-generation limit reached ({_music_mo}/month) for your plan. "
                                  f"It resets at the start of next month — contact support if you need more."}), 429

    data = request.get_json(force=True) or {}
    tags = (data.get("tags") or "").strip()
    lyrics = (data.get("lyrics") or "").strip()
    duration = int(data.get("duration", 60))
    instrumental = bool(data.get("instrumental", True))
    if not features.MUSIC_GPU_ENABLED:
        instrumental = True  # code-based generator is instrumental-only
    # Fast path: instrumental beds with user-written tags skip LM CoT
    # (thinking=False). Sung tracks still use thinking so structure/BPM help.
    # Client can force either way via "thinking": true/false.
    if "thinking" in data:
        thinking = bool(data.get("thinking"))
    else:
        thinking = not instrumental

    if not tags:
        return jsonify({"error": "Describe the style (e.g. 'lofi, chill, piano, 90 bpm')."}), 400
    if duration < 10 or duration > MUSIC_MAX_DURATION_SEC:
        return jsonify({"error": f"Duration must be between 10 and {MUSIC_MAX_DURATION_SEC} seconds."}), 400

    result = music_engine.start_music_job(
        tags, "" if instrumental else lyrics, duration,
        license_key=license_key or "", thinking=thinking,
    )
    if result.get("error"):
        return jsonify(result), 503
    # Quota charged only when status becomes done (see api_music_status).
    return jsonify(result)


@app.route("/api/music/status/<job_id>")
def api_music_status(job_id):
    # Same capability-URL reasoning as api_clone_status above — uuid4()
    # job_id, short auto-expiry (music_engine.JOB_MAX_AGE_SECONDS), no
    # separate ownership check by design.
    job = music_engine.get_job(job_id)
    if not job:
        return jsonify({"error": "Unknown job."}), 404
    if job["status"] == "done":
        try:
            bill_key = music_engine.claim_quota_bill(job_id)
            if bill_key:
                usage_tracking.bump_license_daily_counter(bill_key, "music_gen")
                usage_tracking.bump_license_monthly_counter(bill_key, "music_gen")
        except Exception:
            app.logger.exception("music quota bill failed")
        return jsonify({"status": "done", "audio_format": job.get("audio_format") or "wav",
                        "audio_b64": base64.b64encode(job["audio"]).decode("ascii")})
    if job["status"] == "error":
        return jsonify({"status": "error", "error": job["error"]})
    return jsonify({"status": job["status"]})



# ---------------------------------------------------------------------------
# Network-drop recovery for /api/tools/* (see resume_cache.py)
# The page tags each tool POST with X-Request-Key. If the browser loses the
# connection while the server is still working, the finished response is kept
# for a few minutes and the page fetches it from /api/tools/result/<key>
# instead of showing an error / re-running the job (no double usage counting).
# Registered last so every earlier before_request guard still runs first.
# ---------------------------------------------------------------------------
import resume_cache

_RESUME_PREFIXES = ("/api/tools/",)


def _resume_owner() -> str:
    return resume_cache.owner_id(session.get("csrf_token"))


@app.before_request
def _upload_limit_before():
    """Pro visitors may upload larger audio files (see audio_tools.MAX_UPLOAD_MB_PRO)."""
    if request.method == "POST" and (request.mimetype or "").startswith("multipart/"):
        try:
            g._upload_limit_token = audio_tools.set_upload_limit(is_pro())
        except Exception:
            pass
    return None


@app.teardown_request
def _upload_limit_teardown(_exc):
    tok = getattr(g, "_upload_limit_token", None)
    if tok is not None:
        audio_tools.reset_upload_limit(tok)


_last_housekeeping = [0.0]


@app.before_request
def _housekeeping():
    """Delete expired temporary files (redub review sessions, generated redub
    files, connection-recovery results) at most once a minute per worker, on
    ANY request, so the retention times in the Privacy Policy hold even when
    nobody is using redub."""
    now = time.time()
    if now - _last_housekeeping[0] < 60:
        return None
    _last_housekeeping[0] = now
    try:
        redub_engine.sweep_redub_jobs()
        redub_engine.sweep_redub_outputs()
        resume_cache.sweep()
    except Exception:
        pass
    return None


@app.before_request
def _resume_before():
    if request.method != "POST" or not request.path.startswith(_RESUME_PREFIXES):
        return None
    key = request.headers.get("X-Request-Key", "")
    if not resume_cache.valid_key(key):
        return None
    owner = _resume_owner()
    state = resume_cache.claim(key, owner)
    if state == "claimed":
        g.resume_key = key
        g.resume_owner = owner
        return None
    if state == "pending":
        return jsonify({"pending": True}), 202
    if state == "forbidden":
        return None
    status, ctype, body = state
    return Response(body, status=status, content_type=ctype)


@app.after_request
def _resume_after(response):
    key = getattr(g, "resume_key", None)
    if key and not response.direct_passthrough:
        try:
            resume_cache.store(
                key, g.resume_owner, response.status_code,
                response.headers.get("Content-Type", "application/json"),
                response.get_data(),
            )
        except Exception:
            resume_cache.release(key)
    return response


@app.teardown_request
def _resume_teardown(_exc):
    key = getattr(g, "resume_key", None)
    if key:
        resume_cache.release(key)


@app.route("/api/tools/result/<key>", methods=["GET"])
def api_tools_result(key):
    """Polled by the page after a dropped connection."""
    if not resume_cache.valid_key(key):
        return jsonify({"error": "Bad key."}), 400
    state = resume_cache.lookup(key, _resume_owner())
    if state is None or state == "forbidden":
        return jsonify({"error": "No result found."}), 404
    if state == "pending":
        resp = jsonify({"pending": True})
        resp.status_code = 202
        resp.headers["Cache-Control"] = "no-store"
        return resp
    status, ctype, body = state
    resp = Response(body, status=200, content_type=ctype)
    resp.headers["X-Original-Status"] = str(status)
    resp.headers["Cache-Control"] = "no-store"
    return resp


if __name__ == "__main__":
    # HARDENING: debug=True enables the Werkzeug interactive debugger, which
    # allows arbitrary remote code execution if the debug console is ever
    # reachable. Gunicorn (the real entrypoint on the VPS) never runs this
    # __main__ block, but keeping debug=True here is a landmine if this file
    # is ever run directly with `python app.py` on the server as a quick test.
    # Set FLASK_DEBUG=1 explicitly on your own machine if you need it locally.
    port = int(os.environ.get("PORT", 5000))
    debug_mode = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(host="0.0.0.0", port=port, debug=debug_mode)

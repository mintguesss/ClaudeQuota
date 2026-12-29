"""Checks that run without a Claude login: translations and the opt-in defaults.

Usage: python tests/test_basics.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import i18n  # noqa: E402
import claude_state  # noqa: E402
import quota_source  # noqa: E402

failed = 0


def check(ok, what):
    global failed
    failed += not ok
    print(("ok   " if ok else "FAIL ") + what)


missing = [k for k, v in i18n.STRINGS.items() if not v.get("zh") or not v.get("en")]
check(not missing, f"every string has zh and en {missing or ''}")

for lang in ("zh", "en"):
    i18n.set_lang(lang)
    check(i18n.t("left.hm", h=2, m=5) != "", f"formatting works in {lang}")

check(quota_source.ALLOW_REFRESH is True, "token refresh is on by default")

with open(os.path.join(os.path.dirname(__file__), "..", "widget.py"), encoding="utf-8") as f:
    src = f.read()
check('st.get("auto_poke", False)' in src, "auto-start after reset is off by default")
check('st.get("token_refresh", True)' in src, "token refresh setting defaults to on")

# Auto-start must bill the subscription: with ANTHROPIC_API_KEY in the environment,
# `claude -p` uses the API key instead, so the 5-hour window never starts.
import subprocess  # noqa: E402
from types import SimpleNamespace  # noqa: E402

# Weekly pace: 3.5 days into the week, extrapolate the average rate to the reset.
from datetime import datetime, timedelta, timezone  # noqa: E402

now = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
mid = now + timedelta(days=3.5)


def pace(used, resets=mid):
    return quota_source.Quota(0, None, week_used=used, week_resets_at=resets).week_pace(now)


check(pace(20) == ("plenty", None), "20% at mid-week is plenty")
check(pace(45) == ("on_track", None), "45% at mid-week is on track")
kind, finish = pace(70)
check(kind == "short" and now < finish < mid, "70% at mid-week runs out before reset")
check(pace(30, now + timedelta(days=6.9)) is None, "no pace in the first hours of the week")
check(pace(30, None) is None, "no pace without a reset time")

# The desktop cache of a different account must not stand in for Claude Code's.
real_org = quota_source._code_org
quota_source._code_org = lambda: "org-a"
check(quota_source._other_account({"org": "org-b"}), "desktop cache of another account is skipped")
check(not quota_source._other_account({"org": "org-a"}), "desktop cache of the same account is used")
check(not quota_source._other_account({"org": None}), "desktop cache without an account id is used")
quota_source._code_org = real_org

try:
    import widget  # noqa: E402
except ImportError as e:  # Pillow / Tk missing: skip, the CI job installs them
    print(f"skip poke test ({e})")
else:
    seen = {}
    real_run, real_find = subprocess.run, widget.find_claude_cli
    os.environ["ANTHROPIC_API_KEY"] = "sk-test"
    subprocess.run = lambda args, **kw: seen.update(args=args, env=kw.get("env"), cwd=kw.get("cwd")) or         SimpleNamespace(returncode=0, stderr=b"")
    widget.find_claude_cli = lambda: "claude"
    try:
        widget.poke_window()
    finally:
        subprocess.run, widget.find_claude_cli = real_run, real_find
        del os.environ["ANTHROPIC_API_KEY"]
    check(seen.get("env") is not None and "ANTHROPIC_API_KEY" not in seen["env"],
          "auto-start runs without ANTHROPIC_API_KEY")
    check("haiku" in seen.get("args", []), "auto-start uses the Haiku model")
    check("--no-session-persistence" in seen.get("args", []), "auto-start leaves no session behind")
    check(seen.get("cwd") == claude_state.POKE_DIR, "auto-start runs outside your projects")

# refresh token 本身過期：說要重新登入，而且不再拿同一個去試
import io  # noqa: E402
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402

calls = []
expired = {"accessToken": "a", "expiresAt": 1, "refreshToken": "dead", "scopes": ["user:inference"]}
real_read, real_open = quota_source._read_oauth, urllib.request.urlopen


def fake_open(req, timeout=None):
    calls.append(req)
    raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {},
                                 io.BytesIO(b'{"error": "invalid_grant", "error_description": "Refresh token expired"}'))


quota_source._read_oauth = lambda: ({"claudeAiOauth": dict(expired)}, dict(expired))
urllib.request.urlopen = fake_open
try:
    quota_source._refresh_muted_until = 0.0
    check(quota_source._refresh_token() is None, "expired refresh token gives no token")
    check(quota_source._api_last_error == i18n.t("api.login_expired"), "expired refresh token says to sign in again")
    quota_source._refresh_muted_until = 0.0
    quota_source._refresh_token()
    check(len(calls) == 1, "the same dead refresh token is not sent again")
    expired["refreshToken"] = "new-after-login"
    quota_source._refresh_token()
    check(len(calls) == 2, "a new refresh token (after signing in) is tried")
finally:
    quota_source._read_oauth, urllib.request.urlopen = real_read, real_open
    quota_source._dead_refresh = ""

# API 執行緒卡死（網路呼叫一直不回來）：過一陣子要放棄它、重開一條，不能從此不再更新
import threading  # noqa: E402
import time as _time  # noqa: E402

block = threading.Event()
started = []
real_refresh = quota_source.refresh_api


def hang(force=False):
    started.append(force)
    block.wait(5)


fake = SimpleNamespace(_api_busy=False, _api_busy_since=0.0, _api_gen=0, _api_next=0.0,
                       root=SimpleNamespace(after=lambda ms, fn: None), _after_pull=lambda: None)
quota_source.refresh_api = hang
try:
    widget.App._pull_api(fake)
    _time.sleep(0.1)
    widget.App._pull_api(fake)
    _time.sleep(0.1)
    check(len(started) == 1, "a running API call is not doubled")
    fake._api_busy_since -= widget.API_STUCK_SEC + 1
    widget.App._pull_api(fake)
    _time.sleep(0.1)
    check(len(started) == 2, "a stuck API call is given up and a new one starts")
    old_gen = fake._api_gen
    block.set()
    _time.sleep(0.2)
    check(fake._api_gen == old_gen and not fake._api_busy, "the newest call finishing clears busy")
finally:
    quota_source.refresh_api = real_refresh
    block.set()

# 登入：什麼時候算「需要重新登入」、到期日格式、快到期的提醒
import claude_login  # noqa: E402

good = {"accessToken": "a", "refreshToken": "r", "expiresAt": (_time.time() + 3600) * 1000}
cases = [
    ("valid token", good, False),
    ("blanked by Claude Code", {"accessToken": "", "refreshToken": "", "expiresAt": 0}, True),
    ("access token expired but refreshable", dict(good, expiresAt=0), False),
    ("refresh token rejected", dict(good, expiresAt=0, refreshToken="dead"), True),
]
real_read, real_exp = quota_source._read_oauth, claude_login._expires
quota_source._dead_refresh = "dead"
try:
    for name, oauth, want in cases:
        quota_source._read_oauth = lambda o=oauth: ({"claudeAiOauth": o}, o)
        check(claude_login.needed() is want, f"login needed ({name}) = {want}")
    quota_source._read_oauth = lambda: ({"claudeAiOauth": good}, good)
    check(claude_login.parse_expiry("2026-11-23T17:04:11.000Z") == 1795453451, "login end date: ISO")
    check(claude_login.parse_expiry(1795453451000) == 1795453451, "login end date: milliseconds")
    check(claude_login.parse_expiry(None) is None and claude_login.parse_expiry("?") is None, "login end date: unknown")
    claude_login._expires = _time.time() + 5.5 * 3600
    check("5" in (widget.login_note() or ""), "sign-in ending soon is shown on the card")
    claude_login._expires = _time.time() + 5 * 86400
    check(widget.login_note() is None, "a sign-in with days left shows nothing")

    # 到期只通知一次；重新登入後馬上解除暫停
    told, now_oauth = [], dict(good)
    quota_source._read_oauth = lambda: ({"claudeAiOauth": now_oauth}, now_oauth)
    real_m, real_u = claude_login._mtime, claude_login.update_expiry
    claude_login.update_expiry, stamp = lambda: None, [1]
    claude_login._mtime = lambda: stamp[0]
    app = SimpleNamespace(_cred_seen=1, _login_was=None, _login_warned=None, _api_next=9e9,
                          icon=SimpleNamespace(notify=lambda text, title: told.append(text)))
    widget.App._check_login(app)
    check(not told, "a working sign-in is not announced")
    now_oauth = dict(good, accessToken="", refreshToken="", expiresAt=0)
    quota_source._api_muted_until = _time.time() + 900
    widget.App._check_login(app)
    widget.App._check_login(app)
    check(len(told) == 1, "an expired sign-in is announced once")
    now_oauth, stamp[0] = dict(good), 2
    widget.App._check_login(app)
    check(app._api_next == 0.0 and quota_source._api_muted_until == 0.0, "signing in again resumes at once")
    claude_login._expires = _time.time() + 3 * 3600
    widget.App._check_login(app)
    widget.App._check_login(app)
    check(len(told) == 2, "a sign-in ending soon is announced once")
    claude_login._mtime, claude_login.update_expiry = real_m, real_u
finally:
    quota_source._read_oauth, claude_login._expires = real_read, real_exp
    quota_source._dead_refresh = ""

print(f"\n{'all passed' if not failed else f'{failed} failed'}")
sys.exit(1 if failed else 0)

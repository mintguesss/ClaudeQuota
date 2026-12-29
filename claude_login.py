"""Claude Code 的登入：需不需要重新登入、什麼時候到期、直接在這裡登入。

登入本身有期限，一直在用也不會延長，到期就只能重新登入。登入完全交給官方的
`claude auth login`：它自己開瀏覽器、自己收結果、自己存憑證，不需要終端機視窗。
這裡不經手密碼，也不記錄它的輸出（裡面有一次性的登入網址）。
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from typing import Optional

import quota_source

WARN_SEC = 24 * 3600        # 到期前多久開始提醒
STATUS_EVERY = 6 * 3600     # 憑證沒變的話多久重問一次到期日
LOGIN_TIMEOUT = 600         # 使用者沒在瀏覽器完成的話，等這麼久就放棄

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_lock = threading.Lock()
_proc: Optional[subprocess.Popen] = None
_expires: Optional[float] = None   # 登入到期時間（epoch 秒）；舊版 CLI 不會回報就是 None
_asked: tuple = (None, 0.0)        # 上次問到期日時（憑證檔的修改時間, 時刻）
_asking = False


def find_cli() -> Optional[str]:
    """找最新的 Claude Code。桌面版自帶的會自動更新，通常比 npm 裝的新，也才會回報到期日。"""
    def version(path):
        m = re.search(r"claude-code[\\/](\d+(?:\.\d+)+)[\\/]", path)
        return tuple(int(x) for x in m[1].split(".")) if m else ()

    root = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Claude-Data", "*", "claude-code", "*")
    found = [p for p in glob.glob(os.path.join(root, "claude.exe")) + glob.glob(os.path.join(root, "*", "claude.exe"))
             if version(p)]
    if found:
        return max(found, key=version)
    npm = os.path.join(os.environ.get("APPDATA", ""), "npm", "claude.cmd")
    return npm if os.path.isfile(npm) else shutil.which("claude")


def _command(cli: str, *args: str) -> list[str]:
    if cli.lower().endswith((".cmd", ".bat")):
        return [os.environ.get("COMSPEC", "cmd.exe"), "/c", cli, *args]
    return [cli, *args]


def _env() -> dict:
    # 這些變數會蓋掉訂閱登入，查到的、登入的就不是 ClaudeQuota 用的那一份
    drop = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
    return {k: v for k, v in os.environ.items() if k not in drop}


# ── 狀態 ──
def needed() -> bool:
    """只能靠重新登入解決了嗎：沒有登入過、登入被清空，或 refresh token 已經被伺服器拒絕。"""
    data, oauth = quota_source._read_oauth()
    if data is None and os.path.exists(quota_source.CREDENTIALS):
        return False  # 剛好讀到寫一半的檔案，不要亂報
    if quota_source._valid_token(oauth):
        return False
    refresh = oauth.get("refreshToken")
    return not refresh or refresh == quota_source._dead_refresh


def parse_expiry(value) -> Optional[float]:
    """CLI 回報的到期時間：ISO 字串，或 epoch 的秒／毫秒。看不懂就當作不知道。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value / 1000 if value > 1e11 else float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def seconds_left(now: Optional[float] = None) -> Optional[float]:
    """登入還剩幾秒；不知道就是 None。"""
    return None if _expires is None or needed() else _expires - (now or time.time())


def _mtime() -> Optional[float]:
    try:
        return os.path.getmtime(quota_source.CREDENTIALS)
    except OSError:
        return None


def update_expiry() -> None:
    """憑證檔變了或隔很久了，就在背景問一次到期日。每次更新畫面都可以叫，平常什麼都不做。"""
    global _asked, _asking
    stamp = _mtime()
    if _asking or stamp is None or (stamp == _asked[0] and time.time() - _asked[1] < STATUS_EVERY):
        return
    _asking, _asked = True, (stamp, time.time())

    def work():
        global _expires, _asking
        try:
            cli = find_cli()
            if cli:
                r = subprocess.run(_command(cli, "auth", "status", "--json"), capture_output=True, timeout=60,
                                   stdin=subprocess.DEVNULL, env=_env(), creationflags=_NO_WINDOW)
                _expires = parse_expiry(json.loads(r.stdout.decode("utf-8", "ignore")).get("loginExpiresAt"))
        except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
            pass  # 問不到就沿用上次的；只是少了提醒，不影響用量
        finally:
            _asking = False

    threading.Thread(target=work, daemon=True).start()


# ── 登入 ──
def _kill(p: subprocess.Popen) -> None:
    if p.poll() is None:  # 連同 cmd 底下真正的 claude 一起結束，不然它會一直佔著等結果
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True, creationflags=_NO_WINDOW)


def cancel() -> None:
    """結束還在等瀏覽器的登入（程式要關掉時）。"""
    with _lock:
        if _proc is not None:
            _kill(_proc)


def login() -> str:
    """開瀏覽器登入並等到完成，會阻塞，請在背景執行緒呼叫。

    回傳 ok / no_cli / timeout / failed；又按了一次登入時，舊的那次回傳 replaced
    （瀏覽器分頁可能被關掉了，所以再按一次要能重來）。
    """
    global _proc
    cli = find_cli()
    if not cli:
        return "no_cli"
    before = _mtime()
    with _lock:
        if _proc is not None:
            _kill(_proc)
        try:
            p = _proc = subprocess.Popen(_command(cli, "auth", "login", "--claudeai"), stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         env=_env(), creationflags=_NO_WINDOW)
        except OSError:
            return "failed"
    try:
        p.wait(LOGIN_TIMEOUT)
        result = "ok" if p.returncode == 0 and _mtime() != before and not needed() else "failed"
    except subprocess.TimeoutExpired:
        _kill(p)
        result = "timeout"
    with _lock:
        if _proc is not p:
            return "replaced"
        _proc = None
    return result

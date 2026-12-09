#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
拓元（tixcraft）票券監測器
==========================

功能：
  1. 首次執行時開啟瀏覽器，讓使用者手動完成「購票驗證 / 登入」。
  2. 之後每隔 N 秒抓取一次區域頁，解析指定票種的「剩餘 N / 熱賣中 / 已售完」。
  3. 只在「售完 -> 有票」或「剩餘數量增加」時發出通知。
  4. 不自動購買、不破解驗證碼、不大量掃票。

指令：
  python monitor.py watch          開始監測（第一次會請你輸入 CODE）
  python monitor.py list           抓一次並列出所有區域（除錯用）
  python monitor.py login          只開瀏覽器讓你完成驗證
  python monitor.py test-notify    測試通知
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import random
import re
import sys
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import yaml
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from playwright.sync_api import (
    BrowserContext,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

# ---------------------------------------------------------------------------
# 基本路徑與常數
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.yaml"
STATE_PATH = BASE_DIR / "state.json"
LOG_DIR = BASE_DIR / "logs"

AREA_STATUS_WORDS = ("剩餘", "熱賣中", "已售完", "選購一空", "已完售")
REMAINING_RE = re.compile(r"剩餘\s*(\d+)")

# Ticketmaster / tixcraft 偶發的「請證明你是人類」頁面
IDENTITY_MARKERS = ("Identity Verified", "identity-verified", "identity_verified")

DEFAULT_CONFIG: dict[str, Any] = {
    "event_name": "2027 大港開唱",
    "url": "https://tixcraft.com/ticket/area/27_megaport/24352",
    "interval_seconds": 10,
    "jitter_seconds": 3,
    "notify_on_start": True,
    "notify_cooldown_seconds": 60,
    "verify_wait_seconds": 600,
    "targets": [
        {"name": "雙日聯票", "match": ["雙日聯票", "雙日"]},
        {"name": "船鳴套票", "match": ["船鳴套票", "船鳴"]},
    ],
    "notify": {
        "windows_toast": True,
        "sound": True,
        "telegram": {"enabled": False, "chat_id": ""},
        "ntfy": {"enabled": False, "server": "https://ntfy.sh", "topic": ""},
        "discord": {"enabled": False, "webhook_url": "", "mention": ""},
    },
    "browser": {
        "channel": "msedge",
        "headless": False,
        "profile_dir": "browser-profile",
    },
}


class NeedsAuth(Exception):
    """頁面需要登入或輸入 CODE，但程式無法自動完成。"""


class ConfigLoader(yaml.SafeLoader):
    """拒絕重複鍵，避免 config.yaml 同一層寫了兩次 match 而默默蓋掉。"""


def _no_duplicate_mapping(loader: yaml.SafeLoader, node: yaml.nodes.MappingNode, deep: bool = False) -> dict:
    mapping: dict = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ValueError(f"重複的設定鍵「{key}」")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


ConfigLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _no_duplicate_mapping,
)
_ConfigLoader = ConfigLoader


class PageGone(Exception):
    """使用者關閉了瀏覽器視窗。"""


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def setup_console() -> None:
    """讓 Windows 終端機正確輸出 UTF-8。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def setup_logging() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("tixcraft")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if logger.handlers:
        return logger

    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    logger.addHandler(console)

    file_handler = RotatingFileHandler(
        LOG_DIR / "monitor.log",
        maxBytes=2_000_000,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    )
    logger.addHandler(file_handler)
    return logger


def deep_merge(base: dict, override: dict) -> dict:
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise SystemExit(f"找不到設定檔：{path}")
    try:
        with path.open("r", encoding="utf-8-sig") as fh:
            raw = yaml.load(fh, Loader=_ConfigLoader) or {}
    except Exception as exc:
        raise SystemExit(f"config.yaml 格式有誤：{exc}")
    cfg = deep_merge(copy.deepcopy(DEFAULT_CONFIG), raw)

    for index, target in enumerate(cfg.get("targets", [])):
        unknown = set(target) - {"name", "match"}
        if unknown:
            raise SystemExit(
                f"config.yaml 第 {index + 1} 個 target 有無法辨識的欄位："
                f"{', '.join(sorted(unknown))}（只能使用 name 與 match）"
            )
        if not target.get("name"):
            raise SystemExit("config.yaml 的 targets 每一項都必須有 name")
        if "match" not in target:
            target["match"] = target["name"]
    if not cfg.get("targets"):
        raise SystemExit("config.yaml 至少需要一個 target")

    cfg["interval_seconds"] = max(3, float(cfg.get("interval_seconds", 10)))
    cfg["jitter_seconds"] = max(0.0, float(cfg.get("jitter_seconds", 3)))
    return cfg


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


_LOCK_HANDLE: Any = None


def acquire_single_instance_lock() -> bool:
    """確保同時間只有一個監測器在使用 browser-profile。"""
    global _LOCK_HANDLE
    if sys.platform != "win32":
        return True
    try:
        import msvcrt

        handle = (BASE_DIR / ".monitor.lock").open("a+")
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        _LOCK_HANDLE = handle
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


def parse_areas(html: str) -> tuple[str, list[dict[str, Any]]]:
    """從區域頁 HTML 取出每一列的狀態。

    回傳 (頁面標題, rows)。row 結構：
      text       該列文字
      available  是否可購買（有 <a>）
      remaining  剩餘數量（沒有顯示則 None）
      sold_out   是否已售完
    """
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""

    rows: list[dict[str, Any]] = []

    def add_li(li: Any) -> None:
        text = " ".join(li.get_text(" ", strip=True).split())
        if not text:
            return
        has_status = any(word in text for word in AREA_STATUS_WORDS)
        match = REMAINING_RE.search(text)
        rows.append(
            {
                "text": text,
                "is_header": not has_status,
                "available": has_status and li.find("a") is not None,
                "remaining": int(match.group(1)) if (has_status and match) else None,
                "sold_out": has_status
                and (("已售完" in text) or ("已完售" in text) or ("選購一空" in text)),
            }
        )

    def add_header(element: Any) -> None:
        text = " ".join(element.get_text(" ", strip=True).split())
        if not text:
            return
        rows.append(
            {
                "text": text,
                "is_header": True,
                "available": False,
                "remaining": None,
                "sold_out": False,
            }
        )

    # 真實結構：<div class="zone area-list">
    #             <div class="zone-label">分類標題</div>
    #             <ul class="area-list"><li>…</li></ul>
    #           </div>
    container = soup.select_one(".zone.area-list")
    if container is not None:
        for child in container.find_all(recursive=False):
            classes = child.get("class") or []
            if child.name == "div" and "zone-label" in classes:
                add_header(child)
            elif child.name == "ul":
                for li in child.find_all("li", recursive=False):
                    add_li(li)
            elif child.name == "li":
                add_li(child)
    else:
        for li in soup.select(".zone.area-list li"):
            add_li(li)

    return title, rows


def target_snapshot(rows: list[dict[str, Any]], spec: dict[str, Any]) -> dict[str, Any]:
    patterns = spec.get("match") or spec["name"]
    if isinstance(patterns, str):
        patterns = [patterns]
    patterns = [str(p) for p in patterns if str(p).strip()]

    # 找出命中的列。若命中「分類標題」（例如「雙日聯票 $4,600」），
    # 就把標題底下、下一個標題之前的區域列全部算進來。
    hits: list[dict[str, Any]] = []
    seen: set[int] = set()
    for index, row in enumerate(rows):
        if not any(pattern in row["text"] for pattern in patterns):
            continue
        if row.get("is_header"):
            for sub_index in range(index + 1, len(rows)):
                if rows[sub_index].get("is_header"):
                    break
                if sub_index not in seen:
                    seen.add(sub_index)
                    hits.append(rows[sub_index])
        elif index not in seen:
            seen.add(index)
            hits.append(row)

    if not hits:
        return {
            "name": spec["name"],
            "found": False,
            "available": False,
            "remaining": None,
            "rows": [],
        }

    available_rows = [row for row in hits if row["available"]]
    available = bool(available_rows)

    if available:
        if all(row["remaining"] is not None for row in available_rows):
            remaining: int | None = sum(int(row["remaining"]) for row in available_rows)
        else:
            remaining = None  # 有「熱賣中」等未顯示數量的列
    else:
        remaining = 0

    return {
        "name": spec["name"],
        "found": True,
        "available": available,
        "remaining": remaining,
        "rows": [row["text"] for row in hits],
    }


def build_snapshot(rows: list[dict[str, Any]], cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {spec["name"]: target_snapshot(rows, spec) for spec in cfg["targets"]}


def status_text(snap: dict[str, Any]) -> str:
    if not snap.get("found"):
        return "找不到（頁面可能改版）"
    if snap.get("available"):
        if snap.get("remaining") is not None:
            return f"剩餘 {snap['remaining']}"
        return "熱賣中（未顯示數量）"
    return "已售完"


def summary_line(snapshot: dict[str, dict[str, Any]]) -> str:
    return " | ".join(f"{name}：{status_text(snap)}" for name, snap in snapshot.items())


# ---------------------------------------------------------------------------
# 通知
# ---------------------------------------------------------------------------


def send_windows_toast(title: str, message: str, url: str, logger: logging.Logger) -> bool:
    if sys.platform != "win32":
        return False
    try:
        from winotify import Notification, audio  # type: ignore

        toast = Notification(
            app_id="拓元票券監測",
            title=title,
            msg=message,
            duration="long",
        )
        toast.set_audio(audio.LoopingAlarm, loop=False)
        toast.add_actions(label="開啟購票頁", launch=url)
        toast.show()
        return True
    except Exception as exc:  # pragma: no cover - 依系統環境而異
        logger.warning("Windows 通知失敗：%s", exc)
        return False


def play_sound(logger: logging.Logger) -> None:
    if sys.platform != "win32":
        return
    try:
        import winsound

        winsound.PlaySound(
            "SystemExclamation",
            winsound.SND_ALIAS | winsound.SND_ASYNC,
        )
    except Exception as exc:  # pragma: no cover
        logger.debug("播放音效失敗：%s", exc)


def send_telegram(cfg: dict[str, Any], message: str, logger: logging.Logger) -> bool:
    tg = cfg["notify"].get("telegram", {})
    if not tg.get("enabled"):
        return False
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = str(tg.get("chat_id", "")).strip()
    if not token or not chat_id:
        logger.warning("Telegram 已啟用，但缺少 TELEGRAM_BOT_TOKEN 或 chat_id")
        return False
    try:
        import requests

        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": message,
                "disable_web_page_preview": False,
            },
            timeout=10,
        )
        if resp.status_code != 200:
            logger.warning("Telegram 通知失敗：HTTP %s %s", resp.status_code, resp.text[:200])
            return False
        return True
    except Exception as exc:
        logger.warning("Telegram 通知失敗：%s", exc)
        return False


def send_ntfy(cfg: dict[str, Any], title: str, message: str, url: str, logger: logging.Logger) -> bool:
    ntfy = cfg["notify"].get("ntfy", {})
    if not ntfy.get("enabled"):
        return False
    topic = str(ntfy.get("topic", "")).strip()
    server = str(ntfy.get("server", "https://ntfy.sh")).strip().rstrip("/")
    if not topic:
        logger.warning("ntfy 已啟用，但沒有設定 topic")
        return False
    try:
        import requests

        resp = requests.post(
            server,
            json={
                "topic": topic,
                "title": title,
                "message": message,
                "priority": 5,
                "tags": ["ticket"],
                "click": url,
            },
            timeout=10,
        )
        if resp.status_code >= 300:
            logger.warning("ntfy 通知失敗：HTTP %s %s", resp.status_code, resp.text[:200])
            return False
        return True
    except Exception as exc:
        logger.warning("ntfy 通知失敗：%s", exc)
        return False


def send_discord(
    cfg: dict[str, Any],
    title: str,
    message: str,
    url: str,
    logger: logging.Logger,
) -> bool:
    discord = cfg["notify"].get("discord", {})
    if not discord.get("enabled"):
        return False

    webhook = str(
        discord.get("webhook_url") or os.getenv("DISCORD_WEBHOOK_URL", "")
    ).strip()
    if not webhook:
        logger.warning("Discord 已啟用，但缺少 webhook_url 或 DISCORD_WEBHOOK_URL")
        return False
    if "discord.com/api/webhooks/" not in webhook and "discordapp.com/api/webhooks/" not in webhook:
        logger.warning("Discord webhook 網址格式看起來不對，請確認")
        return False

    mention = str(discord.get("mention", "")).strip()
    content = f"{mention}\n**{title}**" if mention else f"**{title}**"
    payload: dict[str, Any] = {
        "username": "拓元票券監測",
        "content": content,
        "embeds": [
            {
                "description": message,
                "url": url,
                "color": 0xE74C3C,
            }
        ],
        "allowed_mentions": {
            "parse": ["users", "roles", "everyone"] if mention else []
        },
    }

    try:
        import requests

        resp = requests.post(webhook, json=payload, timeout=10)
        if resp.status_code >= 300:
            logger.warning("Discord 通知失敗：HTTP %s %s", resp.status_code, resp.text[:200])
            return False
        return True
    except Exception as exc:
        logger.warning("Discord 通知失敗：%s", exc)
        return False


def send_notifications(
    cfg: dict[str, Any],
    title: str,
    message: str,
    url: str,
    logger: logging.Logger,
) -> None:
    notify_cfg = cfg.get("notify", {})
    results: list[str] = []

    if notify_cfg.get("windows_toast", True):
        results.append("Windows" if send_windows_toast(title, message, url, logger) else "Windows(失敗)")
    if notify_cfg.get("sound", True):
        play_sound(logger)
    if notify_cfg.get("telegram", {}).get("enabled"):
        results.append("Telegram" if send_telegram(cfg, message, logger) else "Telegram(失敗)")
    if notify_cfg.get("ntfy", {}).get("enabled"):
        results.append("ntfy" if send_ntfy(cfg, title, message, url, logger) else "ntfy(失敗)")
    if notify_cfg.get("discord", {}).get("enabled"):
        results.append("Discord" if send_discord(cfg, title, message, url, logger) else "Discord(失敗)")

    logger.info("已發出通知（%s）：%s", ", ".join(results) or "無啟用管道", title)


# ---------------------------------------------------------------------------
# 瀏覽器
# ---------------------------------------------------------------------------


class BrowserSession:
    """包裝 Playwright 的持久化瀏覽器。"""

    FETCH_JS = """async (u) => {
        const r = await fetch(u, {credentials: 'include', cache: 'no-store'});
        return {status: r.status, url: r.url, text: await r.text()};
    }"""

    def __init__(self, cfg: dict[str, Any], headless_override: bool | None = None) -> None:
        self.cfg = cfg
        browser_cfg = cfg.get("browser", {})
        profile_dir = Path(browser_cfg.get("profile_dir", "browser-profile"))
        if not profile_dir.is_absolute():
            profile_dir = BASE_DIR / profile_dir
        self.profile_dir = profile_dir
        self.headless = (
            bool(browser_cfg.get("headless", False))
            if headless_override is None
            else bool(headless_override)
        )
        self.playwright: Playwright | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None

    def __enter__(self) -> "BrowserSession":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def start(self) -> None:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.playwright = sync_playwright().start()

        kwargs: dict[str, Any] = {
            "user_data_dir": str(self.profile_dir),
            "headless": self.headless,
            "locale": "zh-TW",
            "timezone_id": "Asia/Taipei",
            "viewport": {"width": 1366, "height": 900},
        }
        channel = self.cfg.get("browser", {}).get("channel")
        if channel:
            kwargs["channel"] = channel

        self.context = self.playwright.chromium.launch_persistent_context(**kwargs)
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        self.page.set_default_timeout(15_000)

    def close(self) -> None:
        try:
            if self.context is not None:
                self.context.close()
        except Exception:
            pass
        try:
            if self.playwright is not None:
                self.playwright.stop()
        except Exception:
            pass
        self.context = None
        self.page = None
        self.playwright = None

    # -- 頁面操作 ---------------------------------------------------------

    def _ensure_page(self) -> Page:
        if self.page is None or self.page.is_closed():
            raise PageGone("瀏覽器視窗已關閉")
        return self.page

    def open_area(self, url: str, timeout: int = 45_000) -> tuple[str, str]:
        page = self._ensure_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        except PlaywrightTimeoutError:
            pass  # 頁面可能已載入，只是廣告拖慢
        return page.url, page.content()

    def fetch_html(self, url: str) -> tuple[str, str]:
        """用頁面內的 fetch 抓 HTML，比整頁重新載入輕很多。"""
        page = self._ensure_page()
        if "tixcraft.com" not in page.url:
            self.open_area(url)
        result = page.evaluate(self.FETCH_JS, url)
        return str(result.get("url", url)), str(result.get("text", ""))

    # -- 驗證 -------------------------------------------------------------

    @staticmethod
    def needs_auth(url: str, html: str) -> bool:
        return (
            "/ticket/verify/" in url
            or "/user/login" in url
            or 'name="checkCode"' in html
            or 'name="LoginForm"' in html
        )

    @staticmethod
    def needs_attention(url: str, html: str) -> bool:
        """需要人工處理的頁面：登入、CODE，或身分驗證挑戰。"""
        return BrowserSession.needs_auth(url, html) or any(
            marker in html for marker in IDENTITY_MARKERS
        )

    def ensure_auth(self, url: str, logger: logging.Logger, allow_wait: bool = True) -> str:
        """開啟頁面；若需要驗證就嘗試自動填 CODE，否則等待使用者手動完成。"""
        page = self._ensure_page()
        cur_url, html = self.open_area(url)
        if not self.needs_attention(cur_url, html):
            logger.info("頁面已就緒，不需重新驗證")
            return html

        logger.warning("頁面需要購票驗證 / 登入 / 身分驗證")

        # 1) 若 .env 有 CODE，嘗試自動填入
        code = os.getenv("TIXCRAFT_CHECK_CODE", "").strip()
        if code and 'name="checkCode"' in html:
            logger.info("偵測到 .env 的 TIXCRAFT_CHECK_CODE，嘗試自動驗證...")
            try:
                page.fill('input[name="checkCode"]', code)
                page.click('button[type="submit"]')
                page.wait_for_timeout(2500)
                cur_url, html = page.url, page.content()
                if not self.needs_attention(cur_url, html):
                    logger.info("自動驗證成功")
                    return html
                logger.warning("自動驗證未成功，可能需要更新 CODE")
            except Exception as exc:
                logger.warning("自動驗證失敗：%s", exc)

        if not allow_wait:
            raise NeedsAuth("需要手動完成登入 / CODE / 身分驗證")

        # 2) 等待使用者在瀏覽器內完成
        send_notifications(
            self.cfg,
            "🔐 需要人工驗證",
            "請在監測瀏覽器視窗完成登入 / 輸入大港人 CODE / 身分驗證。\n"
            "程式會自動偵測，完成後繼續監測。\n\n"
            f"{url}",
            url,
            logger,
        )
        print()
        print("=" * 62)
        print("  請在剛開啟的瀏覽器視窗完成登入 / 輸入 CODE / 身分驗證")
        print("  完成後不用按任何鍵，程式會自動偵測（按 Ctrl+C 可停止）")
        print("=" * 62)
        print()

        last_reminder = time.time()
        while True:
            time.sleep(3)
            page = self._ensure_page()
            try:
                cur_url, html = page.url, page.content()
            except Exception:
                continue
            if not self.needs_attention(cur_url, html):
                logger.info("驗證完成，開始監測")
                return html
            if time.time() - last_reminder > max(60, int(self.cfg.get("verify_wait_seconds", 600))):
                last_reminder = time.time()
                send_notifications(
                    self.cfg,
                    "🔐 仍在等待驗證",
                    "監測器尚未完成登入 / CODE / 身分驗證。\n"
                    "請回到監測瀏覽器視窗完成後，程式會自動繼續。",
                    url,
                    logger,
                )

    def get_area_html(self, url: str, logger: logging.Logger) -> str:
        """取得區域頁 HTML；必要時處理驗證。"""
        try:
            final_url, html = self.fetch_html(url)
            if (
                html
                and not self.needs_attention(final_url, html)
                and "area-list" in html
            ):
                return html
            if self.needs_attention(final_url, html):
                logger.warning("Session 失效或需要人工驗證")
        except Exception as exc:
            logger.warning("快速抓取失敗（%s），改用頁面導航", exc)

        return self.ensure_auth(url, logger)


# ---------------------------------------------------------------------------
# 狀態與差異
# ---------------------------------------------------------------------------


def load_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return {}
    try:
        with STATE_PATH.open("r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(snapshot: dict[str, dict[str, Any]], notify_times: dict[str, float]) -> None:
    targets: dict[str, Any] = {}
    for name, snap in snapshot.items():
        targets[name] = {
            "found": bool(snap.get("found")),
            "available": bool(snap.get("available")),
            "remaining": snap.get("remaining"),
            "last_notify": notify_times.get(name, 0),
        }
    state = {"updated_at": now_text(), "targets": targets}
    tmp = STATE_PATH.with_suffix(".json.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    tmp.replace(STATE_PATH)


def compute_events(
    previous: dict[str, Any],
    current: dict[str, dict[str, Any]],
    first_run: bool,
    cfg: dict[str, Any],
) -> list[dict[str, str]]:
    events: list[dict[str, str]] = []
    for name, cur in current.items():
        prev = previous.get(name)

        # 這個票種在頁面上找不到
        if not cur.get("found"):
            if prev and prev.get("found"):
                events.append({"kind": "lost", "name": name})
            continue

        # 第一次執行，或先前沒有紀錄
        if first_run or not prev:
            if cur.get("available") and cfg.get("notify_on_start", True):
                events.append({"kind": "start", "name": name})
            continue

        # 之前找不到，現在找到了
        if not prev.get("found"):
            if cur.get("available"):
                events.append({"kind": "restock", "name": name})
            continue

        was_available = bool(prev.get("available"))
        is_available = bool(cur.get("available"))

        if not was_available and is_available:
            events.append({"kind": "restock", "name": name})
        elif was_available and is_available:
            prev_remaining = prev.get("remaining")
            cur_remaining = cur.get("remaining")
            if (
                prev_remaining is not None
                and cur_remaining is not None
                and int(cur_remaining) > int(prev_remaining)
            ):
                events.append({"kind": "increase", "name": name})

    return events


KIND_TITLES = {
    "restock": "🎫 有票了！",
    "increase": "🎫 釋票增加",
    "start": "🎫 目前有票",
    "lost": "⚠️ 找不到票種",
}


def build_message(cfg: dict[str, Any], snapshot: dict[str, dict[str, Any]]) -> str:
    lines = [cfg.get("event_name") or "拓元票券監測"]
    for name, snap in snapshot.items():
        lines.append(f"{name}：{status_text(snap)}")
    lines.append("")
    lines.append(f"時間：{now_text()}")
    lines.append(str(cfg["url"]))
    return "\n".join(lines)


def notify_events(
    cfg: dict[str, Any],
    snapshot: dict[str, dict[str, Any]],
    events: list[dict[str, str]],
    previous: dict[str, Any],
    logger: logging.Logger,
    notify_times: dict[str, float],
) -> None:
    if not events:
        return

    now = time.time()
    cooldown = float(cfg.get("notify_cooldown_seconds", 60))
    eligible: list[dict[str, str]] = []
    for event in events:
        name = event["name"]
        last = max(
            float(previous.get(name, {}).get("last_notify", 0) or 0),
            notify_times.get(name, 0),
        )
        if now - last < cooldown:
            logger.info("略過通知（冷卻中）：%s %s", name, event["kind"])
            continue
        eligible.append(event)

    if not eligible:
        return

    kinds = {event["kind"] for event in eligible}
    title = KIND_TITLES.get(next(iter(kinds)), "🎫 票券狀態變化") if len(kinds) == 1 else "🎫 票券狀態變化"
    message = build_message(cfg, snapshot)

    logger.info(
        "狀態變化：%s",
        ", ".join(f"{event['name']}({event['kind']})" for event in eligible),
    )
    send_notifications(cfg, title, message, str(cfg["url"]), logger)

    for event in eligible:
        notify_times[event["name"]] = now


# ---------------------------------------------------------------------------
# 指令
# ---------------------------------------------------------------------------


def cmd_list(cfg: dict[str, Any], args: argparse.Namespace, logger: logging.Logger) -> int:
    url = args.url or cfg["url"]
    with BrowserSession(cfg, headless_override=args.headless) as session:
        final_url, html = session.open_area(url)
        if not BrowserSession.needs_attention(final_url, html) and "area-list" not in html:
            # 頁面可能還在載入，再給它一次機會
            time.sleep(2)
            final_url, html = session.open_area(url)

        if BrowserSession.needs_attention(final_url, html):
            logger.warning("這個頁面需要登入 / 購票驗證 / 身分驗證")
            if args.wait:
                html = session.ensure_auth(url, logger)
            else:
                code = os.getenv("TIXCRAFT_CHECK_CODE", "").strip()
                if code:
                    try:
                        html = session.ensure_auth(url, logger, allow_wait=False)
                    except NeedsAuth:
                        pass
                if BrowserSession.needs_attention(
                    session.page.url, session.page.content()
                ):
                    print()
                    print("此頁需要大港人 CODE 或人工驗證。請先執行：")
                    print("  run.bat  (watch 模式會讓你直接輸入)")
                    print("或執行：")
                    print("  python monitor.py list --wait")
                    print("或在 .env 設定 TIXCRAFT_CHECK_CODE 後再試。")
                    return 2

        title, rows = parse_areas(html)
        print()
        print(f"頁面：{title or '(無標題)'}")
        print(f"網址：{session.page.url}")
        print(f"找到 {len(rows)} 列（含分類標題）：")
        for row in rows:
            if row.get("is_header"):
                print(f"  [分類] {row['text']}")
                continue
            if row["available"]:
                if row["remaining"] is not None:
                    state = f"剩餘 {row['remaining']:>3}"
                else:
                    state = "熱賣中  "
            else:
                state = "已售完  "
            print(f"  [{state}] {row['text']}")

        snapshot = build_snapshot(rows, cfg)
        print()
        print("目標票種：")
        for name, snap in snapshot.items():
            if not snap["found"]:
                print(f"  {name}：找不到符合的列（請調整 config.yaml 的 match）")
                continue
            extra = f"，符合 {len(snap['rows'])} 列" if len(snap["rows"]) > 1 else ""
            print(f"  {name}：{status_text(snap)}{extra}")
            for row_text in snap["rows"]:
                print(f"      - {row_text}")
        print()
        return 0


def cmd_login(cfg: dict[str, Any], args: argparse.Namespace, logger: logging.Logger) -> int:
    url = args.url or cfg["url"]
    with BrowserSession(cfg, headless_override=args.headless) as session:
        final_url, html = session.open_area(url)
        if BrowserSession.needs_attention(final_url, html):
            print()
            print("=" * 62)
            print("  請在瀏覽器視窗完成登入 / 輸入大港人 CODE / 身分驗證")
            print("=" * 62)
            try:
                input("完成後按 Enter 繼續...")
            except (EOFError, KeyboardInterrupt):
                return 1
            page = session.page
            time.sleep(1.5)
            cur_url, html = page.url, page.content()
            if BrowserSession.needs_attention(cur_url, html):
                logger.warning("尚未完成驗證，請再執行一次")
                return 2
        print("驗證狀態：完成（瀏覽器設定已保存在 browser-profile/）")
        return 0


def cmd_test_notify(cfg: dict[str, Any], args: argparse.Namespace, logger: logging.Logger) -> int:
    title = "🎫 測試通知"
    message = (
        f"{cfg.get('event_name') or '拓元票券監測'}\n"
        "這是一則測試通知。\n"
        "如果你有看到這個訊息，代表通知設定正常。\n\n"
        f"時間：{now_text()}\n"
        f"{cfg['url']}"
    )
    send_notifications(cfg, title, message, str(cfg["url"]), logger)
    return 0


def cmd_watch(cfg: dict[str, Any], args: argparse.Namespace, logger: logging.Logger) -> int:
    url = str(getattr(args, "url", None) or cfg["url"])
    cfg["url"] = url
    state = load_state()
    previous = state.get("targets", {}) if isinstance(state.get("targets"), dict) else {}
    first_run = not bool(previous)

    print()
    print("=" * 62)
    print("  拓元票券監測器")
    print(f"  活動：{cfg.get('event_name') or '(未命名)'}")
    print(f"  票種：{' / '.join(t['name'] for t in cfg['targets'])}")
    print(f"  間隔：約 {cfg['interval_seconds']} 秒")
    print("  按 Ctrl+C 停止")
    print("=" * 62)
    print()

    notify_times: dict[str, float] = {}
    failures = 0
    last_error_notify = 0.0

    with BrowserSession(cfg, headless_override=args.headless) as session:
        # 啟動時先確認已通過驗證；必要時會停在這裡等使用者輸入 CODE
        try:
            session.ensure_auth(url, logger)
        except PageGone:
            logger.error("瀏覽器視窗已關閉，程式結束")
            return 1

        while True:
            try:
                html = session.get_area_html(url, logger)
                title, rows = parse_areas(html)

                if not rows:
                    LOG_DIR.mkdir(parents=True, exist_ok=True)
                    dump_path = LOG_DIR / f"dump-{datetime.now():%Y%m%d-%H%M%S}.html"
                    dump_path.write_text(html, encoding="utf-8")
                    logger.warning("找不到任何區域列，已儲存 HTML：%s", dump_path)
                    failures += 1
                    if time.time() - last_error_notify > 300:
                        last_error_notify = time.time()
                        send_notifications(
                            cfg,
                            "⚠️ 監測異常",
                            "頁面上找不到區域列表，可能頁面改版或需要重新驗證。\n"
                            f"已儲存除錯檔：logs/{dump_path.name}\n\n{url}",
                            url,
                            logger,
                        )
                else:
                    snapshot = build_snapshot(rows, cfg)
                    logger.info(summary_line(snapshot))

                    if first_run:
                        missing = [name for name, snap in snapshot.items() if not snap["found"]]
                        if missing:
                            logger.warning(
                                "找不到設定的票種：%s（以下是頁面實際列文字，供除錯）",
                                "、".join(missing),
                            )
                            for row in rows[:40]:
                                logger.info("  列：%s", row["text"])
                            try:
                                dump_path = (
                                    LOG_DIR
                                    / f"dump-missing-{datetime.now():%Y%m%d-%H%M%S}.html"
                                )
                                LOG_DIR.mkdir(parents=True, exist_ok=True)
                                dump_path.write_text(html, encoding="utf-8")
                                logger.info("已儲存頁面 HTML：%s", dump_path)
                            except Exception:
                                pass
                        if not any(snap["found"] for snap in snapshot.values()):
                            logger.warning(
                                "設定的票種名稱在頁面上找不到。請執行 list 指令確認實際名稱。"
                            )
                            if time.time() - last_error_notify > 300:
                                last_error_notify = time.time()
                                send_notifications(
                                    cfg,
                                    "⚠️ 找不到設定的票種",
                                    "程式已在區域頁上抓到資料，但找不到 config.yaml "
                                    "設定的票種名稱。\n"
                                    "請執行 list.bat 查看實際列文字，再調整 match。\n\n"
                                    f"{url}",
                                    url,
                                    logger,
                                )

                    events = compute_events(previous, snapshot, first_run, cfg)
                    notify_events(cfg, snapshot, events, previous, logger, notify_times)

                    previous = snapshot
                    save_state(snapshot, notify_times)
                    first_run = False
                    failures = 0

                if args.once:
                    break

                delay = cfg["interval_seconds"] + random.uniform(
                    -cfg["jitter_seconds"], cfg["jitter_seconds"]
                )
                time.sleep(max(3.0, delay))

            except KeyboardInterrupt:
                print()
                logger.info("收到停止指令，結束監測")
                break
            except PageGone:
                logger.error("瀏覽器視窗已關閉，程式結束")
                break
            except Exception as exc:
                failures += 1
                logger.exception("監測失敗（連續 %d 次）：%s", failures, exc)
                if failures in (1, 5) and time.time() - last_error_notify > 120:
                    last_error_notify = time.time()
                    send_notifications(
                        cfg,
                        "⚠️ 監測異常",
                        f"抓取頁面時發生錯誤（連續 {failures} 次）。\n"
                        f"{type(exc).__name__}: {exc}\n\n"
                        "程式會自動重試；若持續失敗，請查看 logs/monitor.log。",
                        url,
                        logger,
                    )
                delay = min(cfg["interval_seconds"] * (2 ** min(failures, 4)), 180)
                time.sleep(max(5.0, delay))

    return 0


# ---------------------------------------------------------------------------
# 進入點
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="拓元票券監測器")
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG_PATH),
        help="設定檔路徑（預設 config.yaml）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="抓一次並列出所有區域")
    p_list.add_argument("--url", help="覆寫監測網址（除錯用）")
    p_list.add_argument("--wait", action="store_true", help="需要驗證時等待手動輸入")
    p_list.add_argument("--headless", action="store_true", help="使用無頭瀏覽器（不建議）")
    p_list.set_defaults(func=cmd_list)

    p_login = sub.add_parser("login", help="只開啟瀏覽器完成驗證")
    p_login.add_argument("--url", help="覆寫網址")
    p_login.add_argument("--headless", action="store_true")
    p_login.set_defaults(func=cmd_login)

    p_watch = sub.add_parser("watch", help="開始監測")
    p_watch.add_argument("--url", help="覆寫監測網址（除錯用）")
    p_watch.add_argument("--once", action="store_true", help="只檢查一次就結束")
    p_watch.add_argument("--headless", action="store_true", help="使用無頭瀏覽器（不建議）")
    p_watch.set_defaults(func=cmd_watch)

    p_test = sub.add_parser("test-notify", help="發送測試通知")
    p_test.set_defaults(func=cmd_test_notify)

    return parser


def main() -> int:
    setup_console()
    load_dotenv(BASE_DIR / ".env")
    parser = build_parser()
    args = parser.parse_args()

    logger = setup_logging()
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = BASE_DIR / config_path
    cfg = load_config(config_path)

    if args.command in ("watch", "login", "list") and not acquire_single_instance_lock():
        print()
        print("偵測到監測器已經在執行中（或上一個視窗還沒完全關閉）。")
        print("請先關掉原本的監測視窗，等 2 秒後再啟動。")
        print("要停止目前這一個，請到它的視窗按 Ctrl+C。")
        return 3

    try:
        return int(args.func(cfg, args, logger))
    except KeyboardInterrupt:
        print()
        logger.info("已停止")
        return 0
    except Exception as exc:
        logger.exception("程式發生未預期錯誤：%s", exc)
        print()
        print("程式結束。若監測用的瀏覽器還開著，請先關閉該 Edge 視窗再重新執行。")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

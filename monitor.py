#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ZgoVPS（HostBill 购物车页面）补货监控脚本。
仅使用 Python 标准库，无需安装任何第三方依赖。
遇到反爬/验证码（如 Cloudflare 验证页、403/429）时会主动停止并提示，绝不尝试绕过。
"""

from __future__ import annotations

import argparse
import datetime as dt
import html as html_lib
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    try:
        import winsound
    except ImportError:
        winsound = None
else:
    winsound = None

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_LOCAL_SECRETS_PATH = BASE_DIR / "local_secrets.json"
DEFAULT_STATE_PATH = BASE_DIR / "state.json"
DEFAULT_LOG_PATH = BASE_DIR / "monitor.log"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

OUT_OF_STOCK_RE = re.compile(
    r"out\s+of\s+stock|sold\s+out|unavailable|no\s+stock|缺货|无货|售罄|已售完",
    re.IGNORECASE,
)

# 注意：不能匹配单纯的 "captcha"，因为 HostBill 正常页面里隐藏的登录弹窗自带图片验证码字段。
CHALLENGE_MARKERS = (
    "just a moment...",
    "attention required! | cloudflare",
    "cf-browser-verification",
    "cf_chl_opt",
    "cf-turnstile",
    "/cdn-cgi/challenge-platform",
    "checking your browser before accessing",
    "verify you are human",
    "please verify that you are a human",
    "enable javascript and cookies to continue",
)


@dataclass
class PlanStatus:
    """单个套餐的解析结果。"""

    product_id: str
    name: str
    status: str  # "in_stock" | "out_of_stock" | "unknown"
    button_text: str
    specs: list[str] = field(default_factory=list)
    prices: list[str] = field(default_factory=list)

    @property
    def status_label(self) -> str:
        return {
            "in_stock": "有货",
            "out_of_stock": "无货",
            "unknown": "未知",
        }.get(self.status, self.status)

    @property
    def key(self) -> str:
        return self.product_id or self.name


class HostBillCartParser(HTMLParser):
    """解析 HostBill 购物车分类页面（如 ZgoVPS 的 bordered-section 商品卡片）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.plans: list[PlanStatus] = []

        self._form_depth = 0
        self._current_form: dict[str, Any] | None = None

        self._in_strong = False
        self._strong_buf: list[str] = []

        self._in_li = False
        self._li_buf: list[str] = []

        self._in_cycle_select = False
        self._in_option = False
        self._option_buf: list[str] = []

        self._in_button = False
        self._button_buf: list[str] = []
        self._current_button: dict[str, Any] | None = None

        self._in_anchor = False
        self._anchor_buf: list[str] = []
        self._current_anchor: dict[str, Any] | None = None

    @staticmethod
    def _clean_text(parts: list[str]) -> str:
        raw = "".join(parts)
        return re.sub(r"\s+", " ", html_lib.unescape(raw)).strip()

    @staticmethod
    def _attrs_dict(attrs: list[tuple[str, str | None]]) -> dict[str, str]:
        result: dict[str, str] = {}
        for k, v in attrs:
            result[k.lower()] = "" if v is None else v
        return result

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = self._attrs_dict(attrs)
        classes = attr_map.get("class", "").lower().split()

        if t == "form":
            if self._current_form is None and "bordered-section" in classes:
                self._current_form = {
                    "action": "",
                    "product_id": "",
                    "name": "",
                    "specs": [],
                    "prices": [],
                    "buttons": [],
                    "anchors": [],
                }
                self._form_depth = 1
                return
            if self._current_form is not None:
                self._form_depth += 1
            return

        if self._current_form is None:
            return

        if t == "input":
            name = attr_map.get("name", "").lower()
            value = attr_map.get("value", "").strip()
            input_type = attr_map.get("type", "").lower()
            if name == "action" and not self._current_form["action"]:
                self._current_form["action"] = value.lower()
            elif name == "id" and not self._current_form["product_id"]:
                self._current_form["product_id"] = value
            elif input_type == "submit":
                disabled_attr = any(k.lower() == "disabled" for k, _ in attrs)
                self._current_form["buttons"].append(
                    {
                        "text": value,
                        "type": "submit",
                        "classes": classes,
                        "disabled_attr": disabled_attr,
                    }
                )
        elif t == "strong" and not self._current_form["name"]:
            self._in_strong = True
            self._strong_buf = []
        elif t == "li":
            self._in_li = True
            self._li_buf = []
        elif t == "select" and attr_map.get("name", "").lower() == "cycle":
            self._in_cycle_select = True
        elif t == "option" and self._in_cycle_select:
            self._in_option = True
            self._option_buf = []
        elif t == "button":
            disabled_attr = any(k.lower() == "disabled" for k, _ in attrs)
            self._in_button = True
            self._button_buf = []
            self._current_button = {
                "type": attr_map.get("type", "").lower(),
                "classes": classes,
                "disabled_attr": disabled_attr,
            }
        elif t == "a" and "btn" in classes:
            disabled_attr = any(k.lower() == "disabled" for k, _ in attrs)
            self._in_anchor = True
            self._anchor_buf = []
            self._current_anchor = {
                "type": "link",
                "classes": classes,
                "disabled_attr": disabled_attr,
            }

    def handle_data(self, data: str) -> None:
        if self._current_form is None:
            return
        if self._in_strong:
            self._strong_buf.append(data)
        if self._in_li:
            self._li_buf.append(data)
        if self._in_option:
            self._option_buf.append(data)
        if self._in_button:
            self._button_buf.append(data)
        if self._in_anchor:
            self._anchor_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._current_form is None:
            return

        if t == "strong" and self._in_strong:
            text = self._clean_text(self._strong_buf)
            if text and not self._current_form["name"]:
                self._current_form["name"] = text
            self._in_strong = False
        elif t == "li" and self._in_li:
            text = self._clean_text(self._li_buf)
            if text:
                self._current_form["specs"].append(text)
            self._in_li = False
        elif t == "option" and self._in_option:
            text = self._clean_text(self._option_buf)
            if text:
                self._current_form["prices"].append(text)
            self._in_option = False
        elif t == "select" and self._in_cycle_select:
            self._in_cycle_select = False
        elif t == "button" and self._in_button:
            if self._current_button is not None:
                self._current_button["text"] = self._clean_text(self._button_buf)
                self._current_form["buttons"].append(self._current_button)
            self._in_button = False
            self._current_button = None
        elif t == "a" and self._in_anchor:
            if self._current_anchor is not None:
                self._current_anchor["text"] = self._clean_text(self._anchor_buf)
                self._current_form["anchors"].append(self._current_anchor)
            self._in_anchor = False
            self._current_anchor = None
        elif t == "form":
            self._form_depth -= 1
            if self._form_depth <= 0:
                self._finalize_form(self._current_form)
                self._current_form = None
                self._form_depth = 0
                self._in_strong = False
                self._in_li = False
                self._in_cycle_select = False
                self._in_option = False
                self._in_button = False
                self._in_anchor = False

    def _finalize_form(self, form: dict[str, Any]) -> None:
        # 过滤掉非商品表单
        if form["action"] != "add" and not form["product_id"]:
            return
        if not form["name"]:
            return

        candidates = form["buttons"] or form["anchors"]
        primary_btn = None
        for btn in candidates:
            if btn.get("type") == "submit":
                primary_btn = btn
                break
        if primary_btn is None and candidates:
            primary_btn = candidates[0]

        if primary_btn is None:
            status = "unknown"
            btn_text = ""
        else:
            btn_text = primary_btn.get("text", "").strip()
            classes = primary_btn.get("classes", [])
            is_disabled = bool(primary_btn.get("disabled_attr")) or ("disabled" in classes)
            is_oos_text = bool(OUT_OF_STOCK_RE.search(btn_text))
            if is_disabled or is_oos_text:
                status = "out_of_stock"
            elif btn_text:
                status = "in_stock"
            else:
                status = "unknown"

        self.plans.append(
            PlanStatus(
                product_id=form["product_id"],
                name=form["name"],
                status=status,
                button_text=btn_text,
                specs=form["specs"],
                prices=form["prices"],
            )
        )


def detect_challenge(status_code: int, body: str) -> str | None:
    """检测是否遇到反爬、限流或验证码页面。"""
    if status_code in (403, 429, 503):
        return f"服务器返回 HTTP {status_code}（可能触发限流或安全校验）"
    lower = body.lower()
    for marker in CHALLENGE_MARKERS:
        if marker in lower:
            return f"检测到页面安全校验特征（{marker}）"
    return None


def parse_cart_html(html_text: str) -> list[PlanStatus]:
    """解析 ZgoVPS HostBill 购物车 HTML，返回各套餐库存状态列表。"""
    parser = HostBillCartParser()
    parser.feed(html_text)
    parser.close()
    return parser.plans


def filter_plans(plans: list[PlanStatus], watch_plans: list[str]) -> list[PlanStatus]:
    """按配置过滤关注的套餐；watch_plans 为空时监控全部套餐。"""
    if not watch_plans:
        return plans
    wanted = {item.strip().lower() for item in watch_plans if item.strip()}
    return [
        p for p in plans if p.name.lower() in wanted or p.product_id.lower() in wanted
    ]


def build_opener(proxy: str = "") -> urllib.request.OpenerDirector:
    handlers: list[Any] = []
    if proxy:
        handlers.append(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
    return urllib.request.build_opener(*handlers)


def fetch_page(url: str, timeout: int = 15, proxy: str = "") -> tuple[int, str]:
    opener = build_opener(proxy)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        },
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
            charset = resp.headers.get_content_charset() or "utf-8"
            return resp.status, raw.decode(charset, errors="replace")
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        return exc.code, body


def apply_env_overrides(cfg: dict[str, Any], secrets_path: Path = DEFAULT_LOCAL_SECRETS_PATH) -> dict[str, Any]:
    """
    从本地 local_secrets.json（已加入 .gitignore）或环境变量注入敏感推送密钥，
    避免把密钥写进公开仓库的 config.json。
    在 CI 环境中自动关闭本地桌面弹窗、蜂鸣器和打开浏览器。
    """
    notify = cfg.setdefault("notify", {})
    local_secrets: dict[str, str] = {}
    if secrets_path.exists():
        try:
            loaded = load_json(secrets_path, {})
            if isinstance(loaded, dict):
                local_secrets = {str(k): str(v) for k, v in loaded.items() if v is not None}
        except Exception:
            pass

    def get_secret(name: str) -> str:
        return (os.environ.get(name) or local_secrets.get(name) or "").strip()

    if os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get("CI") == "true":
        notify["console_beep"] = False
        notify["desktop_popup"] = False
        notify["open_browser_on_restock"] = False

    pushplus_token = get_secret("PUSHPLUS_TOKEN")
    if pushplus_token:
        notify["pushplus"] = {"enabled": True, "token": pushplus_token}

    serverchan_key = get_secret("SERVERCHAN_SENDKEY")
    if serverchan_key:
        notify["serverchan"] = {"enabled": True, "sendkey": serverchan_key}

    bark_url = get_secret("BARK_URL")
    if bark_url:
        notify["bark"] = {"enabled": True, "url": bark_url}

    tg_token = get_secret("TELEGRAM_BOT_TOKEN")
    tg_chat = get_secret("TELEGRAM_CHAT_ID")
    if tg_token and tg_chat:
        notify["telegram"] = {
            "enabled": True,
            "bot_token": tg_token,
            "chat_id": tg_chat,
        }

    wh_url = get_secret("WEBHOOK_URL")
    if wh_url:
        wh_type = get_secret("WEBHOOK_TYPE").lower()
        if not wh_type:
            lower_url = wh_url.lower()
            if "qyapi.weixin.qq.com" in lower_url:
                wh_type = "wecom"
            elif "oapi.dingtalk.com" in lower_url:
                wh_type = "dingtalk"
            elif "open.feishu.cn" in lower_url or "open.larksuite.com" in lower_url:
                wh_type = "feishu"
            else:
                wh_type = (notify.get("webhook") or {}).get("type", "generic")
        notify["webhook"] = {"enabled": True, "type": wh_type, "url": wh_url}

    watch_env = get_secret("WATCH_PLANS")
    if watch_env:
        watch_list = [item.strip() for item in watch_env.split(",") if item.strip()]
        for target in cfg.get("targets") or []:
            target["watch_plans"] = watch_list

    return cfg


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json_atomic(path: Path, data: Any) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)


def log_message(message: str, log_path: Path = DEFAULT_LOG_PATH) -> None:
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {message}"
    print(line, flush=True)
    try:
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def compute_restock_events(
    prev_target_state: dict[str, str],
    plans: list[PlanStatus],
    now_ts: float,
    last_notified: dict[str, float],
    repeat_notify_seconds: int = 0,
) -> tuple[list[PlanStatus], dict[str, str]]:
    """
    对比前后状态，返回需要提醒的补货套餐列表以及最新状态字典。
    - 只要状态变为 in_stock 且之前不是 in_stock，立即提醒。
    - 若之前已是 in_stock：仅在 repeat_notify_seconds > 0 且超过冷却时间时重复提醒。
    """
    to_notify: list[PlanStatus] = []
    new_state: dict[str, str] = {}

    for plan in plans:
        key = plan.key
        new_state[key] = plan.status
        prev_status = prev_target_state.get(key)

        if plan.status == "in_stock":
            if prev_status != "in_stock":
                to_notify.append(plan)
                last_notified[key] = now_ts
            elif (
                repeat_notify_seconds > 0
                and now_ts - last_notified.get(key, 0.0) >= repeat_notify_seconds
            ):
                to_notify.append(plan)
                last_notified[key] = now_ts
        elif plan.status == "out_of_stock":
            last_notified.pop(key, None)

    return to_notify, new_state


def format_restock_message(target_name: str, url: str, plans: list[PlanStatus]) -> tuple[str, str]:
    title = f"ZgoVPS 补货提醒：{target_name}"
    lines = [f"检测到以下套餐可能已补货（{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}）：", ""]
    for p in plans:
        price_str = " / ".join(p.prices) if p.prices else "未解析到价格"
        spec_str = " | ".join(p.specs) if p.specs else "未解析到配置"
        lines.append(f"• {p.name} (ID: {p.product_id})")
        lines.append(f"  配置: {spec_str}")
        lines.append(f"  价格: {price_str}")
        lines.append(f"  按钮: {p.button_text}")
        lines.append("")
    lines.append(f"直达链接: {url}")
    lines.append("提醒：下单时请保持国内直连 IP 与账单国家一致，避免触发 MaxMind 防欺诈砍单。")
    return title, "\n".join(lines)


def _play_beep() -> None:
    if winsound is not None:
        try:
            for freq, dur in ((880, 180), (1175, 180), (1397, 300)):
                winsound.Beep(freq, dur)
            return
        except RuntimeError:
            pass
    print("\a", end="", flush=True)


def _show_windows_popup(title: str, body: str) -> None:
    if sys.platform != "win32":
        return

    def _run() -> None:
        env = os.environ.copy()
        env["ZGOVPS_ALERT_TITLE"] = title
        env["ZGOVPS_ALERT_BODY"] = body
        ps_cmd = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "[System.Windows.Forms.MessageBox]::Show("
            "$env:ZGOVPS_ALERT_BODY, $env:ZGOVPS_ALERT_TITLE, "
            "[System.Windows.Forms.MessageBoxButtons]::OK, "
            "[System.Windows.Forms.MessageBoxIcon]::Information, "
            "[System.Windows.Forms.MessageBoxDefaultButton]::Button1, "
            "[System.Windows.Forms.MessageBoxOptions]::DefaultDesktopOnly) | Out-Null"
        )
        try:
            subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass

    threading.Thread(target=_run, daemon=True).start()


def _http_post_json(url: str, payload: dict[str, Any], timeout: int = 10, proxy: str = "") -> str:
    opener = build_opener(proxy)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": DEFAULT_USER_AGENT},
        method="POST",
    )
    with opener.open(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _http_get(url: str, timeout: int = 10, proxy: str = "") -> None:
    opener = build_opener(proxy)
    req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_USER_AGENT})
    with opener.open(req, timeout=timeout) as resp:
        resp.read()


def send_notifications(
    notify_cfg: dict[str, Any],
    title: str,
    body: str,
    open_url: str = "",
    proxy: str = "",
    timeout: int = 10,
) -> None:
    if notify_cfg.get("console_beep", True):
        _play_beep()

    if notify_cfg.get("desktop_popup", True):
        _show_windows_popup(title, body)

    if notify_cfg.get("open_browser_on_restock", False) and open_url:
        try:
            webbrowser.open(open_url)
        except Exception as exc:
            log_message(f"自动打开浏览器失败: {exc}")

    # PushPlus（国内微信推送，免代理）
    pushplus = notify_cfg.get("pushplus") or {}
    if pushplus.get("enabled") and pushplus.get("token"):
        try:
            _http_post_json(
                "https://www.pushplus.plus/send",
                {
                    "token": pushplus["token"],
                    "title": title,
                    "content": body.replace("\n", "<br>"),
                    "template": "html",
                },
                timeout=timeout,
                proxy=proxy,
            )
            log_message("已发送 PushPlus 通知")
        except Exception as exc:
            log_message(f"PushPlus 发送失败: {exc}")

    # Server酱（国内微信推送，免代理）
    serverchan = notify_cfg.get("serverchan") or {}
    if serverchan.get("enabled") and serverchan.get("sendkey"):
        try:
            sendkey = urllib.parse.quote(str(serverchan["sendkey"]), safe="")
            _http_post_json(
                f"https://sctapi.ftqq.com/{sendkey}.send",
                {"title": title, "desp": body},
                timeout=timeout,
                proxy=proxy,
            )
            log_message("已发送 Server酱 通知")
        except Exception as exc:
            log_message(f"Server酱 发送失败: {exc}")

    # Bark（iOS 推送）
    bark = notify_cfg.get("bark") or {}
    if bark.get("enabled") and bark.get("url"):
        try:
            base = str(bark["url"]).rstrip("/")
            t_enc = urllib.parse.quote(title, safe="")
            b_enc = urllib.parse.quote(body, safe="")
            bark_url = f"{base}/{t_enc}/{b_enc}"
            if open_url:
                bark_url += f"?url={urllib.parse.quote(open_url, safe='')}"
            _http_get(bark_url, timeout=timeout, proxy=proxy)
            log_message("已发送 Bark 通知")
        except Exception as exc:
            log_message(f"Bark 发送失败: {exc}")

    # Telegram Bot
    tg = notify_cfg.get("telegram") or {}
    if tg.get("enabled") and tg.get("bot_token") and tg.get("chat_id"):
        try:
            _http_post_json(
                f"https://api.telegram.org/bot{tg['bot_token']}/sendMessage",
                {"chat_id": tg["chat_id"], "text": f"{title}\n\n{body}"},
                timeout=timeout,
                proxy=proxy,
            )
            log_message("已发送 Telegram 通知")
        except Exception as exc:
            log_message(f"Telegram 发送失败: {exc}")

    # Webhook（飞书 / 钉钉 / 企业微信 / 通用 JSON）
    wh = notify_cfg.get("webhook") or {}
    if wh.get("enabled") and wh.get("url"):
        wh_type = str(wh.get("type", "generic")).lower()
        text = f"{title}\n\n{body}"
        if wh_type == "feishu":
            payload: dict[str, Any] = {"msg_type": "text", "content": {"text": text}}
        elif wh_type in ("dingtalk", "wecom"):
            payload = {"msgtype": "text", "text": {"content": text}}
        else:
            payload = {"title": title, "content": body, "url": open_url}
        try:
            resp_text = _http_post_json(str(wh["url"]), payload, timeout=timeout, proxy=proxy)
            err_detail = ""
            try:
                resp_obj = json.loads(resp_text)
                if isinstance(resp_obj, dict):
                    code = resp_obj.get("errcode", resp_obj.get("code", 0))
                    if code not in (0, "0", None):
                        err_detail = f"code={code}, msg={resp_obj.get('errmsg', resp_obj.get('msg', resp_text))}"
            except json.JSONDecodeError:
                pass
            if err_detail:
                log_message(f"Webhook({wh_type}) 接口返回错误: {err_detail}")
            else:
                log_message(f"已发送 Webhook({wh_type}) 通知")
        except Exception as exc:
            log_message(f"Webhook 发送失败: {exc}")


def check_target_once(
    target: dict[str, Any],
    cfg: dict[str, Any],
    state: dict[str, Any],
    html_override: str | None = None,
    notify_on_restock: bool = True,
) -> tuple[bool, bool]:
    """
    检查单个目标。
    返回 (是否遇到反爬/拦截, 是否检测到补货事件)。
    """
    name = target.get("name") or target["url"]
    url = target["url"]
    watch_plans = target.get("watch_plans") or []
    timeout = int(cfg.get("timeout_seconds", 15))
    proxy = str(cfg.get("proxy", "") or "")
    repeat_notify = int(cfg.get("repeat_notify_seconds", 0))
    notify_cfg = cfg.get("notify") or {}

    if html_override is not None:
        status_code, body = 200, html_override
    else:
        try:
            status_code, body = fetch_page(url, timeout=timeout, proxy=proxy)
        except Exception as exc:
            log_message(f"[{name}] 请求失败: {exc}")
            return False, False

    reason = detect_challenge(status_code, body)
    if reason:
        log_message(f"[{name}] 停止本次检测：{reason}")
        return True, False

    plans = parse_cart_html(body)
    if not plans:
        log_message(
            f"[{name}] 未解析到商品卡片（HTTP {status_code}，可能页面改版或暂时异常），本次跳过。"
        )
        return False, False

    filtered = filter_plans(plans, watch_plans)
    if not filtered:
        log_message(
            f"[{name}] 页面共解析到 {len(plans)} 个套餐，但未匹配到 watch_plans={watch_plans}"
        )
        return False, False

    summary = " | ".join(f"{p.name}:{p.status_label}" for p in filtered)
    log_message(f"[{name}] {summary}")

    target_states = state.setdefault("targets", {})
    notify_times = state.setdefault("last_notified", {})
    prev_map = target_states.get(url, {})
    last_map = notify_times.setdefault(url, {})

    restocked, new_map = compute_restock_events(
        prev_target_state=prev_map,
        plans=filtered,
        now_ts=time.time(),
        last_notified=last_map,
        repeat_notify_seconds=repeat_notify,
    )
    target_states[url] = new_map

    if restocked and notify_on_restock:
        title, msg = format_restock_message(name, url, restocked)
        log_message(f"[{name}] 发现补货！\n{msg}")
        send_notifications(notify_cfg, title, msg, open_url=url, proxy=proxy, timeout=timeout)
        return False, True

    return False, False


def print_detailed_report(plans: list[PlanStatus], target_name: str, url: str) -> None:
    print(f"\n=== {target_name} ===")
    print(f"链接: {url}")
    if not plans:
        print("（未解析到套餐信息）")
        return
    for p in plans:
        specs = " | ".join(p.specs) if p.specs else "-"
        prices = " / ".join(p.prices) if p.prices else "-"
        print(f"- [{p.status_label}] {p.name} (ID={p.product_id}) | 按钮: {p.button_text}")
        print(f"    配置: {specs}")
        print(f"    价格: {prices}")


def run_once(cfg: dict[str, Any], html_file: str | None = None) -> int:
    targets = [t for t in (cfg.get("targets") or []) if t.get("enabled", True)]
    if not targets:
        print("config.json 中没有启用的监控目标。")
        return 1

    timeout = int(cfg.get("timeout_seconds", 15))
    proxy = str(cfg.get("proxy", "") or "")
    has_block = False

    for target in targets:
        name = target.get("name") or target["url"]
        url = target["url"]
        if html_file:
            body = Path(html_file).read_text(encoding="utf-8")
            status_code = 200
        else:
            try:
                status_code, body = fetch_page(url, timeout=timeout, proxy=proxy)
            except Exception as exc:
                print(f"[{name}] 请求失败: {exc}")
                return 2

        reason = detect_challenge(status_code, body)
        if reason:
            print(f"[{name}] {reason}，已中止。")
            has_block = True
            continue

        plans = filter_plans(parse_cart_html(body), target.get("watch_plans") or [])
        print_detailed_report(plans, name, url)

    return 3 if has_block else 0


def run_check_and_notify(
    cfg: dict[str, Any],
    state_path: Path = DEFAULT_STATE_PATH,
    html_file: str | None = None,
) -> int:
    """
    执行单轮检测并持久化状态，状态从无货变为有货时发送提醒。
    适合 GitHub Actions / 定时任务调用。
    """
    targets = [t for t in (cfg.get("targets") or []) if t.get("enabled", True)]
    if not targets:
        log_message("config.json 中没有启用的监控目标。")
        return 1

    state = load_json(state_path, {"targets": {}, "last_notified": {}})
    html_override = Path(html_file).read_text(encoding="utf-8") if html_file else None
    has_block = False

    for target in targets:
        blocked, _ = check_target_once(
            target,
            cfg,
            state,
            html_override=html_override,
            notify_on_restock=True,
        )
        if blocked:
            has_block = True

    try:
        save_json_atomic(state_path, state)
    except OSError as exc:
        log_message(f"保存状态文件失败: {exc}")

    if has_block:
        log_message("本次定时检测遇到安全校验或限流，已安全跳过，等待下一次调度。")
    return 0


def run_loop(cfg: dict[str, Any], state_path: Path = DEFAULT_STATE_PATH) -> int:
    targets = [t for t in (cfg.get("targets") or []) if t.get("enabled", True)]
    if not targets:
        log_message("config.json 中没有启用的监控目标，程序退出。")
        return 1

    interval = max(15, int(cfg.get("check_interval_seconds", 60)))
    jitter = max(0, int(cfg.get("jitter_seconds", 10)))
    max_blocks = max(1, int(cfg.get("max_consecutive_blocks", 3)))
    notify_cfg = cfg.get("notify") or {}
    proxy = str(cfg.get("proxy", "") or "")
    timeout = int(cfg.get("timeout_seconds", 15))

    state = load_json(state_path, {"targets": {}, "last_notified": {}})
    consecutive_blocks = 0

    log_message(
        f"监控已启动：共 {len(targets)} 个目标，基础间隔 {interval}s（随机浮动 0~{jitter}s）。按 Ctrl+C 停止。"
    )
    for t in targets:
        watch = t.get("watch_plans") or []
        watch_desc = "全部套餐" if not watch else ", ".join(watch)
        log_message(f"  目标: {t.get('name', t['url'])} | 监控范围: {watch_desc}")

    try:
        while True:
            round_blocked = False
            for target in targets:
                blocked, _ = check_target_once(target, cfg, state)
                if blocked:
                    round_blocked = True

            try:
                save_json_atomic(state_path, state)
            except OSError as exc:
                log_message(f"保存状态文件失败: {exc}")

            if round_blocked:
                consecutive_blocks += 1
                if consecutive_blocks >= max_blocks:
                    msg = (
                        f"已连续 {consecutive_blocks} 次遇到安全校验或 HTTP 403/429/503 拦截，"
                        "为避免触发风控，程序已自动停止。请稍后手动打开浏览器查看或关注官方 Telegram 频道。"
                    )
                    log_message(msg)
                    if notify_cfg.get("notify_on_block", True):
                        send_notifications(
                            notify_cfg,
                            "ZgoVPS 监控已暂停（触发校验）",
                            msg,
                            proxy=proxy,
                            timeout=timeout,
                        )
                    return 3
                wait_s = interval * 2
                log_message(f"检测到拦截（{consecutive_blocks}/{max_blocks}），拉长等待至 {wait_s}s。")
            else:
                consecutive_blocks = 0
                wait_s = interval + (random.randint(0, jitter) if jitter else 0)

            time.sleep(wait_s)
    except KeyboardInterrupt:
        log_message("收到 Ctrl+C，监控已正常停止。")
        return 0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="ZgoVPS 补货监控脚本")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="配置文件路径")
    parser.add_argument("--state-file", default=str(DEFAULT_STATE_PATH), help="状态文件路径")
    parser.add_argument("--once", action="store_true", help="只检测一次并打印所有套餐详情（不发提醒）")
    parser.add_argument(
        "--check-and-notify",
        action="store_true",
        help="执行单次检测并在状态变为有货时发提醒（适合 GitHub Actions / 定时任务）",
    )
    parser.add_argument("--test-notify", action="store_true", help="发送一条测试提醒")
    parser.add_argument("--html-file", default=None, help="配合 --once 或 --check-and-notify 解析本地 HTML 快照")
    args = parser.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        print(f"找不到配置文件: {cfg_path}")
        return 1
    cfg = apply_env_overrides(load_json(cfg_path, {}))
    state_path = Path(args.state_file)

    if args.test_notify:
        target_url = ""
        targets = cfg.get("targets") or []
        if targets:
            target_url = targets[0].get("url", "")
        title = "ZgoVPS 补货监控：测试提醒"
        body = (
            f"这是一条测试通知（{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}）。\n"
            "如果你听到了提示音、看到了弹窗或收到了手机推送，说明提醒通道已正常工作。"
        )
        send_notifications(
            cfg.get("notify") or {},
            title,
            body,
            open_url=target_url,
            proxy=str(cfg.get("proxy", "") or ""),
            timeout=int(cfg.get("timeout_seconds", 10)),
        )
        print("测试提醒已触发。")
        return 0

    if args.check_and_notify:
        return run_check_and_notify(cfg, state_path=state_path, html_file=args.html_file)

    if args.once:
        return run_once(cfg, html_file=args.html_file)

    return run_loop(cfg, state_path=state_path)


if __name__ == "__main__":
    raise SystemExit(main())

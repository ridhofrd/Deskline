"""The hands: the only part of Deskline that touches the web (and later files and a terminal).

In deployment the hands run as their own Linux user, with no keys, no task history and no
access to the brain's files, and the brain talks to them over a Unix socket (hands_rpc.py).
In development and tests they run inside the brain's process. Either way the brain sees the
same small interface, Hands, and treats everything it returns as untrusted.

Safety enforced here, where the browser is:
- Only http(s) pages; requests to localhost and private networks are blocked.
- Password and payment-card fields are never filled.
- Downloads are off. The browser profile is the agent's own, never yours.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import json
import logging
import os
import re
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast
from urllib.parse import urlsplit

from playwright.async_api import BrowserContext, Page, Playwright, Route, async_playwright
from playwright.async_api import Error as PlaywrightError

from deskline.files_hands import FileError, FileHands
from deskline.mcp_hands import McpError, McpHands
from deskline.terminal_hands import TerminalError, TerminalHands

log = logging.getLogger(__name__)

type ContextHook = Callable[[BrowserContext], Awaitable[None]]

MAX_ELEMENTS = 150


class Hands(Protocol):
    """What the brain can ask the hands to do. Results are plain JSON-style data."""

    async def observe(self) -> dict[str, Any]:
        """The current page: url, title, numbered elements, text, scroll position."""
        ...

    async def describe(self, element_id: int) -> dict[str, Any] | None:
        """What an element is (to judge the risk of acting on it); None if it's gone."""
        ...

    async def act(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Do one action: {"outcome": for the model, "note": for the log, "screenshot"}."""
        ...

    async def frame(self) -> bytes | None:
        """A JPEG of the screen for the dashboard, or None when there's nothing to show."""
        ...

    async def call(self, tool: str, args: dict[str, Any]) -> object:
        """Run a tool other than the browser, such as "files.list". Raises ToolError with a
        message for the model when the tool refuses or fails."""
        ...

    async def aclose(self) -> None: ...


class ToolError(Exception):
    """A tool refused or failed. The message goes back to the model; the task carries on."""


# Numbers every visible interactive element (data-dl-id) and returns a text view of the page.
OBSERVE_JS = r"""
() => {
  const SEL = 'a[href],button,input,select,textarea,summary,[role=button],[role=link],' +
    '[role=checkbox],[role=tab],[role=menuitem],[role=option],[contenteditable=true]';
  for (const el of document.querySelectorAll('[data-dl-id]')) el.removeAttribute('data-dl-id');
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const out = [];
  let n = 0;
  for (const el of document.querySelectorAll(SEL)) {
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    if (r.width < 1 || r.height < 1 || st.visibility === 'hidden' || st.display === 'none') continue;
    if (r.bottom < -innerHeight || r.top > innerHeight * 3) continue;
    const tag = el.tagName.toLowerCase();
    if (tag === 'input' && el.type === 'hidden') continue;
    n += 1;
    el.setAttribute('data-dl-id', String(n));
    let label = clean(el.getAttribute('aria-label') || el.innerText || el.getAttribute('placeholder')
      || el.getAttribute('title') || el.getAttribute('alt') || el.getAttribute('name')
      || (tag === 'input' && ['submit', 'button'].includes(el.type) ? el.value : ''));
    if (el.id && ['input', 'select', 'textarea'].includes(tag)) {
      const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      if (l) label = clean(l.innerText + ' ' + label);
    }
    const item = { id: n, tag, type: tag === 'input' ? (el.type || 'text') : '', label: label.slice(0, 80) };
    if (tag === 'select') item.options = [...el.options].slice(0, 20).map(o => clean(o.text));
    const secret = el.type === 'password' || /^(cc-|one-time-code)/.test((el.getAttribute('autocomplete') || '').toLowerCase())
      || /(card.?number|cardnum|cvv|cvc|security.?code|expir|otp)/.test(((el.getAttribute('name') || '') + ' ' + (el.id || '')).toLowerCase());
    if ((tag === 'input' || tag === 'textarea') && !secret) item.value = (el.value || '').slice(0, 60);
    if (tag === 'a') item.href = (el.getAttribute('href') || '').slice(0, 100);
    if (el.type === 'checkbox' || el.type === 'radio') item.checked = el.checked;
    out.push(item);
    if (n >= MAX) break;
  }
  const text = document.body ? document.body.innerText.replace(/\n\s*\n+/g, '\n').trim() : '';
  const max = Math.max(0, document.documentElement.scrollHeight - innerHeight);
  return { url: location.href, title: document.title, elements: out, text,
           scroll: max ? Math.round(100 * scrollY / max) : 100 };
}
""".replace("MAX", str(MAX_ELEMENTS))

# True when the element is a password or payment-card field, which the agent must never fill.
SENSITIVE_JS = r"""
el => {
  const a = n => (el.getAttribute(n) || '').toLowerCase();
  if (el.type === 'password') return true;
  if (a('autocomplete').startsWith('cc-')) return true;
  return /(card.?number|cardnum|cvv|cvc|security.?code|expir)/.test(a('name') + ' ' + a('id'));
}
"""

# What an element is, to judge how risky clicking or typing into it would be.
DESCRIBE_JS = r"""
el => {
  const a = n => (el.getAttribute(n) || '').toLowerCase();
  const tag = el.tagName.toLowerCase();
  const form = el.form || el.closest('form');
  const link = el.closest('a[href]');
  const words = [a('name'), a('id'), a('aria-label'), a('placeholder'), a('title')].join(' ');
  const searchy = el.type === 'search' || a('role') === 'searchbox' || a('role') === 'combobox'
    || /(^|[\s_-])(q|query|search|keywords?)([\s_-]|$)/.test(words)
    || (form && (form.getAttribute('role') === 'search'
        || /search/.test((form.getAttribute('action') || '').toLowerCase())));
  return {
    tag,
    type: (el.type || '').toLowerCase(),
    link: Boolean(link) && !['button', 'input'].includes(tag),
    submits: tag === 'button' ? (el.type || 'submit') === 'submit' && Boolean(form)
      : tag === 'input' && ['submit', 'image'].includes(el.type),
    formMethod: form ? (form.getAttribute('method') || 'get').toLowerCase() : '',
    searchy: Boolean(searchy),
    label: (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().slice(0, 80),
  };
}
"""


def is_private_host(host: str) -> bool:
    """True for localhost and private-network addresses the agent must not reach.

    Names that resolve to private addresses through public DNS aren't caught here;
    the hands user's firewall rule is the second line of defence.
    """
    h = host.strip("[]").lower().rstrip(".")
    if not h:
        return True
    if h == "localhost" or h.endswith((".localhost", ".local", ".lan", ".internal", ".home.arpa")):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?)+")
OWNER_KEYS = frozenset(
    {
        "Enter",
        "Tab",
        "Backspace",
        "Escape",
        "ArrowUp",
        "ArrowDown",
        "ArrowLeft",
        "ArrowRight",
        "PageUp",
        "PageDown",
    }
)


def _cookie_matches(cookie_domain: str, host: str) -> bool:
    """Whether a cookie belongs to a site the owner logged in to (host), or its parent."""
    domain = cookie_domain.lstrip(".").lower()
    base = host.removeprefix("www.")
    return bool(domain) and (
        domain in (host, base) or host.endswith("." + domain) or domain.endswith("." + base)
    )


def _fraction(value: object) -> float:
    if not isinstance(value, int | float) or isinstance(value, bool):
        raise ToolError("x and y must be numbers between 0 and 1")
    return max(0.0, min(1.0, float(value)))


def _items(value: object) -> list[Any]:
    return cast(list[Any], value) if isinstance(value, list) else []


def short_error(exc: Exception) -> str:
    return str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__


@dataclass(frozen=True, slots=True)
class BrowserOptions:
    profile_dir: Path
    headless: bool = False
    browser_path: str = ""
    allow_private_hosts: bool = False


class BrowserHands:
    """Operates one Chromium window (a persistent profile, one tab) with Playwright."""

    def __init__(self, options: BrowserOptions, *, on_context: ContextHook | None = None) -> None:
        self._options = options
        self._on_context = on_context
        self._pw: Playwright | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        # Element labels from the last observation, for the action log.
        self._labels: dict[int, str] = {}

    # --- lifecycle ---

    async def _get_page(self) -> Page:
        if self._context is None:
            headless = self._options.headless
            no_screen = sys.platform.startswith("linux") and not (
                os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
            )
            if not headless and no_screen:
                log.warning("no screen (DISPLAY) found; running the browser headless")
                headless = True
            self._pw = await async_playwright().start()
            self._context = await self._pw.chromium.launch_persistent_context(
                user_data_dir=str(self._options.profile_dir),
                headless=headless,
                executable_path=self._options.browser_path or None,
                viewport={"width": 1280, "height": 800},
                accept_downloads=False,
                locale="en-US",
            )
            await self._context.route("**/*", self._guard)
            if self._on_context is not None:
                await self._on_context(self._context)
        if self._page is None or self._page.is_closed():
            pages = self._context.pages
            self._page = pages[0] if pages else await self._context.new_page()
        return self._page

    async def aclose(self) -> None:
        # The browser may already be gone: on Windows, Ctrl+C in the terminal also stops
        # Playwright's driver process. Closing should still finish quietly.
        context, pw = self._context, self._pw
        self._context = self._pw = self._page = None
        if context is not None:
            with contextlib.suppress(PlaywrightError):
                await context.close()
        if pw is not None:
            with contextlib.suppress(PlaywrightError):
                await pw.stop()

    def _blocked(self, url: str) -> bool:
        parts = urlsplit(url)
        return parts.scheme not in ("http", "https") or (
            not self._options.allow_private_hosts and is_private_host(parts.hostname or "")
        )

    async def _guard(self, route: Route) -> None:
        url = route.request.url
        if self._blocked(url):
            log.warning("blocked request to %s", url[:120])
            await route.abort("blockedbyclient")
        else:
            await route.fallback()

    # --- Hands ---

    async def observe(self) -> dict[str, Any]:
        page = await self._get_page()
        try:
            data: dict[str, Any] = await page.evaluate(OBSERVE_JS)
        except PlaywrightError as exc:
            # Usually a navigation in progress; wait and try once more.
            log.info("observe failed (%s); retrying", short_error(exc))
            await page.wait_for_timeout(800)
            data = await page.evaluate(OBSERVE_JS)
        self._labels = {}
        for el in data.get("elements", []):
            with contextlib.suppress(KeyError, TypeError, ValueError):
                self._labels[int(el["id"])] = str(el.get("label") or el.get("tag") or el["id"])
        return data

    async def describe(self, element_id: int) -> dict[str, Any] | None:
        page = await self._get_page()
        loc = page.locator(f'[data-dl-id="{int(element_id)}"]').first
        try:
            if await loc.count() == 0:
                return None
            info: dict[str, Any] = await loc.evaluate(DESCRIBE_JS)
            info["sensitive"] = bool(await loc.evaluate(SENSITIVE_JS))
        except PlaywrightError:
            return {}  # unknown element: the brain treats it as risky
        return info

    async def frame(self) -> bytes | None:
        page = self._page
        if page is None or page.is_closed():
            return None
        try:
            return await page.screenshot(type="jpeg", quality=55, timeout=5000)
        except PlaywrightError as exc:  # mid-navigation, closed page, etc.
            log.debug("screenshot for the dashboard failed: %s", exc)
            return None

    async def act(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        page = await self._get_page()
        try:
            outcome, note, shot = await self._act(page, name, args)
        except (PlaywrightError, ValueError, TypeError) as exc:
            outcome, note, shot = f"error: {short_error(exc)}", f"{name} failed", None
        return {"outcome": outcome, "note": note, "screenshot": shot}

    def _label(self, element_id: int) -> str:
        return self._labels.get(element_id, f"element {element_id}")

    # --- the owner's take-over and kept logins ---

    @property
    def _logins_file(self) -> Path:
        return self._options.profile_dir.parent / "kept-logins.json"

    def _kept(self) -> list[str]:
        try:
            data = json.loads(self._logins_file.read_text())
        except (OSError, ValueError):
            return []
        items = cast(list[Any], data) if isinstance(data, list) else []
        return [h for h in items if isinstance(h, str) and HOST_RE.fullmatch(h)]

    def _save_kept(self, hosts: list[str]) -> None:
        self._logins_file.parent.mkdir(parents=True, exist_ok=True)
        self._logins_file.write_text(json.dumps(sorted(set(hosts))))

    async def call(self, op: str, args: dict[str, Any]) -> object:
        """The owner's actions during take-over, and the list of sites to stay logged in to.

        Unlike the agent's actions, the owner's typing goes into any field, passwords
        included: that is how the owner logs in without the model seeing the password.
        """
        if op == "logins":
            return {"hosts": self._kept()}
        if op == "keep":
            hosts = [str(h).lower() for h in _items(args.get("hosts"))]
            good = [h for h in hosts if HOST_RE.fullmatch(h) and not is_private_host(h)]
            self._save_kept([*self._kept(), *good])
            return {"hosts": self._kept()}
        if op == "forget":
            host = str(args.get("host", "")).lower()
            self._save_kept([h for h in self._kept() if h != host])
            await self._clear_cookies(lambda domain: _cookie_matches(domain, host))
            return {"hosts": self._kept()}
        if op == "tidy":
            kept = self._kept()
            if self._context is not None:
                await self._clear_cookies(
                    lambda domain: not any(_cookie_matches(domain, h) for h in kept)
                )
            return {"hosts": kept}
        page = await self._get_page()
        try:
            await self._owner(page, op, args)
        except PlaywrightError as exc:
            raise ToolError(short_error(exc)) from exc
        return {"url": page.url, "host": urlsplit(page.url).hostname or ""}

    async def _owner(self, page: Page, op: str, args: dict[str, Any]) -> None:
        match op:
            case "where":
                return
            case "click":
                x, y = _fraction(args.get("x")), _fraction(args.get("y"))
                size = page.viewport_size or {"width": 1280, "height": 800}
                await page.mouse.click(x * size["width"], y * size["height"])
            case "type":
                text = str(args.get("text", ""))
                if len(text) > 500:
                    raise ToolError("type at most 500 characters at a time")
                await page.keyboard.type(text)
            case "key":
                key = str(args.get("key", ""))
                if key not in OWNER_KEYS:
                    raise ToolError("unknown key")
                await page.keyboard.press(key)
            case "scroll":
                dy = args.get("dy", 0)
                amount = max(-3000, min(3000, int(dy))) if isinstance(dy, int | float) else 0
                await page.mouse.wheel(0, amount)
            case "goto":
                url = str(args.get("url", "")).strip()
                if "://" not in url:
                    url = "https://" + url
                if self._blocked(url):
                    raise ToolError("that address is blocked")
                await page.goto(url, wait_until="domcontentloaded", timeout=20_000)
            case "back":
                await page.go_back(wait_until="domcontentloaded", timeout=10_000)
            case _:
                raise ToolError(f"unknown browser operation {op}")
        await page.wait_for_timeout(250)

    async def _clear_cookies(self, drop: Callable[[str], bool]) -> None:
        context = self._context
        if context is None:
            await self._get_page()
            context = self._context
        if context is None:
            return
        cookies = await context.cookies()
        keep = [c for c in cookies if not drop(c.get("domain", ""))]
        if len(keep) == len(cookies):
            return
        await context.clear_cookies()
        if keep:
            await context.add_cookies(cast(Any, keep))

    async def _settle(self, page: Page) -> None:
        with contextlib.suppress(PlaywrightError):
            await page.wait_for_load_state("domcontentloaded", timeout=8000)
        await page.wait_for_timeout(500)

    async def _act(
        self, page: Page, name: str, args: dict[str, Any]
    ) -> tuple[str, str, str | None]:
        match name:
            case "goto":
                url = str(args.get("url", "")).strip()
                if "://" not in url:
                    url = "https://" + url
                parts = urlsplit(url)
                if parts.scheme not in ("http", "https"):
                    return (
                        "blocked: only http and https pages are allowed",
                        "Blocked a non-web address",
                        None,
                    )
                if self._blocked(url):
                    return (
                        "blocked: local and private-network addresses are not allowed",
                        "Blocked a private-network address",
                        None,
                    )
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                await self._settle(page)
                return f"opened {page.url}", f"Opened {parts.hostname}", None

            case "click" | "type" | "select":
                element_id = int(args.get("id", -1))
                loc = page.locator(f'[data-dl-id="{element_id}"]').first
                if await loc.count() == 0:
                    return (
                        f"error: no element [{element_id}]; the page may have changed",
                        f"Missed element {element_id}",
                        None,
                    )
                label = self._label(element_id)
                if name == "click":
                    # Keep everything in this tab, so the agent doesn't lose track of pages.
                    await loc.evaluate("el => el.closest('a')?.removeAttribute('target')")
                    await loc.click(timeout=5000)
                    await self._settle(page)
                    return f'clicked [{element_id}] "{label}"', f'Clicked "{label}"', None
                if name == "type":
                    if await loc.evaluate(SENSITIVE_JS):
                        return (
                            "refused: this is a password or payment field; stop and ask the owner",
                            f'Refused to fill "{label}" (sensitive field)',
                            None,
                        )
                    text = str(args.get("text", ""))
                    await loc.fill(text, timeout=5000)
                    if args.get("submit"):
                        await loc.press("Enter")
                        await self._settle(page)
                    shown = text if len(text) <= 40 else text[:40] + "…"
                    return f"typed into [{element_id}]", f'Typed "{shown}" into "{label}"', None
                option = str(args.get("option", ""))
                await loc.select_option(label=option, timeout=5000)
                await self._settle(page)
                return f'selected "{option}"', f'Chose "{option}" in "{label}"', None

            case "scroll":
                down = args.get("direction", "down") != "up"
                await page.mouse.wheel(0, 700 if down else -700)
                await page.wait_for_timeout(400)
                return "scrolled", "Scrolled " + ("down" if down else "up"), None

            case "back":
                await page.go_back(wait_until="domcontentloaded", timeout=15000)
                await self._settle(page)
                return f"went back to {page.url}", "Went back", None

            case "screenshot":
                shot = await page.screenshot(type="jpeg", quality=60)
                return (
                    "screenshot attached to the next message",
                    "Took a screenshot",
                    base64.b64encode(shot).decode(),
                )

            case _:
                return f"error: unknown action {name}", f"Unknown action {name}", None


class LocalHands:
    """All the hands' tools in one object: the browser, the files and the terminal."""

    def __init__(
        self,
        browser: BrowserHands,
        files: FileHands | None = None,
        terminal: TerminalHands | None = None,
        mcp: McpHands | None = None,
    ) -> None:
        self.browser = browser
        self.files = files
        self.terminal = terminal
        self.mcp = mcp

    async def observe(self) -> dict[str, Any]:
        return await self.browser.observe()

    async def describe(self, element_id: int) -> dict[str, Any] | None:
        return await self.browser.describe(element_id)

    async def act(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        return await self.browser.act(name, args)

    async def frame(self) -> bytes | None:
        return await self.browser.frame()

    async def call(self, tool: str, args: dict[str, Any]) -> object:
        group, _, op = tool.partition(".")
        if group == "files":
            if self.files is None:
                raise ToolError("no shared folders are set up")
            files = self.files
            try:
                return await asyncio.to_thread(files.call, op, args)
            except FileError as exc:
                raise ToolError(str(exc)) from exc
        if group == "browser":
            try:
                return await self.browser.call(op, args)
            except PlaywrightError as exc:
                raise ToolError(short_error(exc)) from exc
        if group == "mcp":
            if self.mcp is None:
                raise ToolError("no MCP servers are set up")
            try:
                return await self.mcp.call(op, args)
            except McpError as exc:
                raise ToolError(str(exc)) from exc
        if group == "terminal":
            if self.terminal is None:
                raise ToolError("the terminal isn't set up")
            terminal = self.terminal
            try:
                return await asyncio.to_thread(terminal.call, op, args)
            except TerminalError as exc:
                raise ToolError(str(exc)) from exc
        raise ToolError(f"unknown tool {tool}")

    async def aclose(self) -> None:
        if self.mcp is not None:
            await self.mcp.aclose()
        if self.terminal is not None:
            await asyncio.to_thread(self.terminal.close)
        await self.browser.aclose()

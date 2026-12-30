"""
Отримання графіка відключень з сайту ДТЕК КЕМ.

Якщо сайт недоступний (таймаут, captcha, блокування), fetch() кидає Unavailable,
а графік заданих ліній можна взяти з дзеркала outage-data-ua через fetch_fallback().
"""

import re
from dataclasses import dataclass
from datetime import datetime

import requests
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, sync_playwright

from render import KYIV

URL = "https://www.dtek-kem.com.ua/ua/shutdowns"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0 Safari/537.36"
)

FALLBACK_NAME = "outage-data-ua"
FALLBACK_URL = "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/{}.json"

# Чекаємо або на графік, або на сторінку захисту Imperva (captcha / відмова)
_JS_READY = """() => {
    if (typeof DisconSchedule !== 'undefined' && DisconSchedule.fact) return 'ok';
    if (document.querySelector('iframe#main-iframe[src*="_Incapsula_Resource"]')) return 'blocked';
    return false;
}"""

_JS_FETCH = """async ([street, house]) => {
    const csrf = document.querySelector('meta[name=csrf-token]')?.content;
    const body = new URLSearchParams();
    body.append('method', 'getHomeNum');
    body.append('data[0][name]', 'street');
    body.append('data[0][value]', street);
    body.append('data[1][name]', 'updateFact');
    body.append('data[1][value]', DisconSchedule.fact?.update ?? '');
    const r = await fetch('/ua/ajax', {
        method: 'POST',
        body,
        headers: {'X-CSRF-Token': csrf, 'X-Requested-With': 'XMLHttpRequest'},
    });
    const homes = await r.json();
    return {
        home: homes.data?.[house] ?? null,
        houses: Object.keys(homes.data ?? {}),
        outageUpdated: homes.updateTimestamp ?? '',
        fact: DisconSchedule.fact,
        names: DisconSchedule.preset?.sch_names ?? {},
    };
}"""


class Unavailable(RuntimeError):
    """Джерело не віддало придатних даних."""


@dataclass
class Schedule:
    lines: list[str]  # sub_type_reason, напр. ["GPV35.1", "GPV29.1"]
    names: dict[str, str]  # GPV35.1 -> "Черга 35.1"
    today: int  # unix-час початку сьогоднішньої доби
    tomorrow: int | None
    days: dict[int, dict[str, dict[str, str]]]  # день -> лінія -> {"1".."24": стан}
    updated: str  # "08.10.2026 08:01"
    home: dict  # запис будинку з getHomeNum (sub_type, start_date, end_date, ...)
    outage_updated: str = ""  # "03:17 09.10.2026" - час оновлення даних про поточне відключення
    fallback: bool = False  # дані з дзеркала: лінії задані вручну, поточне відключення невідоме
    emergency: bool = False  # дзеркало повідомляє про аварійні відключення

    @property
    def outage(self) -> dict | None:
        """Поточне відключення за адресою або None, якщо світло є."""
        h = self.home
        if not (h.get("sub_type") and h.get("start_date")):
            return None
        return {
            "type": h["sub_type"],
            "start": h["start_date"],
            "end": h.get("end_date") or "",
        }

    def slots(self, day: int | None, line: str) -> dict[str, str] | None:
        if day is None:
            return None
        return self.days.get(day, {}).get(line)


def _block_reason(page: Page) -> str:
    """Чому захист сайту не пустив. Текст сторінки не логуємо: у ньому є IP."""
    for frame in page.frames:
        try:
            text = frame.content()
        except PlaywrightError:
            continue
        if m := re.search(r"Error \d+", text):
            return f"сайт заблокував запит ({m[0]})"
    if any("hcaptcha" in f.url for f in page.frames):
        return "сайт вимагає captcha"
    return "сайт заблокував запит"


def fetch(street: str, house: str, timeout: int = 60) -> Schedule:
    """timeout - скільки секунд чекати на графік після завантаження сторінки."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(user_agent=USER_AGENT, locale="uk-UA")
            page.goto(URL, wait_until="networkidle", timeout=90_000)
            ready = page.wait_for_function(_JS_READY, timeout=timeout * 1000).json_value()
            if ready == "blocked":
                raise Unavailable(_block_reason(page))
            res = page.evaluate(_JS_FETCH, [street, house])
        except PlaywrightError as e:
            raise Unavailable(e.message.splitlines()[0]) from e
        finally:
            browser.close()

    if res["home"] is None:
        raise RuntimeError(f"Будинок {house!r} не знайдено на {street!r}. Є: {res['houses']}")

    fact = res["fact"]
    if not isinstance(fact.get("data"), dict):  # порожній графік сайт віддає як []
        raise Unavailable("на сайті немає графіка")
    days = {int(k): v for k, v in fact["data"].items()}
    today = int(fact["today"])
    later = sorted(d for d in days if d > today)
    return Schedule(
        lines=list(res["home"].get("sub_type_reason") or []),
        names=res["names"],
        today=today,
        tomorrow=later[0] if later else None,
        days=days,
        updated=fact.get("update", ""),
        home=res["home"],
        outage_updated=res.get("outageUpdated") or "",
    )


def fetch_fallback(region: str, lines: list[str]) -> Schedule:
    """Графік заданих ліній (напр. ["GPV1.1"]) з дзеркала outage-data-ua."""
    try:
        r = requests.get(FALLBACK_URL.format(region), timeout=30)
        r.raise_for_status()
        res = r.json()
        days = {int(k): v for k, v in res["fact"]["data"].items()}
        names = res["preset"]["sch_names"]
        updated = datetime.fromisoformat(res["lastUpdated"]).astimezone(KYIV)
    except (requests.RequestException, KeyError, TypeError, ValueError, AttributeError) as e:
        raise Unavailable(f"{FALLBACK_NAME} ({region}): {type(e).__name__}: {e}") from e

    # Добу беремо з годинника, а не з fact.today: дзеркало може відставати
    midnight = datetime.now(KYIV).replace(hour=0, minute=0, second=0, microsecond=0)
    today = int(midnight.timestamp())
    if missing := [ln for ln in lines if not days.get(today, {}).get(ln)]:
        raise Unavailable(
            f"{FALLBACK_NAME} ({region}): немає графіка на сьогодні для {', '.join(missing)}"
        )
    return Schedule(
        lines=lines,
        names=names,
        today=today,
        tomorrow=min((d for d in days if d > today), default=None),
        days=days,
        updated=f"{updated:%d.%m.%Y %H:%M}",
        home={},
        fallback=True,
        emergency=bool((res.get("meta") or {}).get("emergency")),
    )

#!/usr/bin/env python3
"""Монитор афиши Белорусского государственного театра кукол.

Скачивает https://puppet-minsk.by/afisha, сравнивает с состоянием
в seen.json и шлёт в Telegram сообщения о новых месяцах и новых спектаклях.
Только стандартная библиотека Python 3.

Переменные окружения:
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID  — куда слать; без любой из них локально
                                          включается dry-run (печать в stdout)
  AFISHA_URL   — адрес афиши (для тестов годится file://...)
  STATE_FILE   — путь к файлу состояния (по умолчанию seen.json рядом со скриптом)
  RETRY_PAUSE  — пауза между попытками, секунды (по умолчанию 10)

Код выхода: 0 — всё отправлено (в том числе алерт о сбое страницы);
1 — Telegram не принял сообщение или непредвиденная ошибка.
"""

import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# 20.12.2026 афиша переехала с /bilety/afisha (теперь 404) на /afisha.
DEFAULT_AFISHA_URL = "https://puppet-minsk.by/afisha"
# Ссылки в сообщениях всегда ведут на настоящую афишу, даже если AFISHA_URL
# переопределён для тестов.
PUBLIC_URL = "https://puppet-minsk.by/afisha"
TELEGRAM_API = "https://api.telegram.org"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
FETCH_TIMEOUT = 30
FETCH_ATTEMPTS = 3
TG_TIMEOUT = 30
TG_ATTEMPTS = 3
TG_LIMIT = 4000          # у Telegram 4096, оставляем запас
FAIL_THRESHOLD = 3       # столько сбоев подряд — и шлём алерт

MONTH_NAMES = {
    1: "Январь", 2: "Февраль", 3: "Март", 4: "Апрель", 5: "Май", 6: "Июнь",
    7: "Июль", 8: "Август", 9: "Сентябрь", 10: "Октябрь", 11: "Ноябрь",
    12: "Декабрь",
}

# Кнопка месяца: <a href="#item_mounth-2027-01" ... data-m="2027-01">Январь</a>
MONTH_BTN_RE = re.compile(
    r"<[a-z]+\b[^>]*?\bdata-m\s*=\s*[\"'](\d{4}-\d{2})[\"'][^>]*>([^<]*)<", re.I)
# Вёрстка с 20.12.2026 — карточка на каждый показ:
#   <div class="afisha_item item_mounth-2027-01">
#     <p class="afisha-day">31 Января, Вс</p><p class="afisha-time">14:00</p>
#     <p class="afisha-title">Проданный смех</p> ... </div>
DIV_CLASS_RE = re.compile(r"<div\b[^>]*?\bclass\s*=\s*([\"'])(.*?)\1[^>]*>", re.I | re.S)
MONTH_CLASS_RE = re.compile(r"^item_mou?nth-(\d{4}-\d{2})$", re.I)
# Старая вёрстка (до 20.12.2026) — таблица со ссылками на tce.by:
# контейнер месяца <div class="afisha_listcontainer" id="item_mounth-2027-01">
# (опечатка mounth — как на сайте; если её исправят, month тоже подойдёт)
CONTAINER_RE = re.compile(r"\bid\s*=\s*[\"']item_mou?nth-(\d{4}-\d{2})[\"']", re.I)
ROW_SPLIT_RE = re.compile(r"<tr\b", re.I)
TABLE_END_RE = re.compile(r"</table\s*>", re.I)
LINK_RE = re.compile(
    r"<a\b[^>]*?\bhref\s*=\s*([\"'])(.*?)\1[^>]*>(.*?)</a\s*>", re.I | re.S)
DATA_ID_RE = re.compile(r"[?&;]data=(\d+)")
DATE_RE = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})(?:\s+(\d{1,2}):(\d{2}))?")
TAG_RE = re.compile(r"<[^>]+>")

_SECRETS = []


# ---------------------------------------------------------------- утилиты

def log(msg):
    print(msg, flush=True)


def redact(text):
    """Вырезает токен из любого текста (urllib кладёт URL в ошибки)."""
    text = str(text)
    for secret in _SECRETS:
        if secret:
            text = text.replace(secret, "***")
    return text


def describe(exc):
    return redact("%s: %s" % (type(exc).__name__, exc))


def env_float(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        log("Некорректное значение %s=%r, беру %s" % (name, raw, default))
        return default


def plural_shows(n):
    if n % 10 == 1 and n % 100 != 11:
        word = "спектакль"
    elif 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        word = "спектакля"
    else:
        word = "спектаклей"
    return "%d %s" % (n, word)


def text_of(fragment):
    text = html.unescape(TAG_RE.sub(" ", fragment))
    return " ".join(text.split())


# ---------------------------------------------------------------- загрузка

class PageError(Exception):
    pass


def fetch_page(url, pause):
    last_error = None
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                "Accept-Language": "ru,be;q=0.9,en;q=0.8",
            })
            with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
                raw = resp.read()
                charset = resp.headers.get_content_charset() or "utf-8"
            try:
                return raw.decode(charset, errors="replace")
            except LookupError:
                return raw.decode("utf-8", errors="replace")
        except Exception as exc:  # сеть, HTTP 4xx/5xx, таймаут, обрыв
            last_error = describe(exc)
            log("Загрузка афиши: попытка %d/%d не удалась: %s"
                % (attempt, FETCH_ATTEMPTS, last_error))
            if attempt < FETCH_ATTEMPTS and pause > 0:
                time.sleep(pause)
    raise PageError("страница не скачалась за %d попытки: %s"
                    % (FETCH_ATTEMPTS, last_error))


# ---------------------------------------------------------------- разбор

def valid_month(ym):
    return 1 <= int(ym[5:7]) <= 12


def show_id(href):
    href = html.unescape(href)
    values = urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get("data")
    if values and values[0].isdigit():
        return values[0]
    m = DATA_ID_RE.search(href)
    return m.group(1) if m else None


def iso_date(m):
    day, month, year, hour, minute = m.groups()
    out = "%s-%02d-%02d" % (year, int(month), int(day))
    if hour is not None:
        out += " %02d:%s" % (int(hour), minute)
    return out


def parse_afisha(page):
    """Возвращает (названия месяцев {YYYY-MM: имя}, показы {id: {date, title, month}})."""
    names = {}
    for m in MONTH_BTN_RE.finditer(page):
        ym = m.group(1)
        if valid_month(ym):
            names.setdefault(ym, text_of(m.group(2)))

    shows = parse_cards(page) or parse_table(page)
    for s in shows.values():
        names.setdefault(s["month"], "")
    return names, shows


def p_text(fragment, cls):
    """Текст первого <p class="… cls …"> во фрагменте."""
    m = re.search(
        r"<p\b[^>]*?\bclass\s*=\s*[\"'](?:[^\"']*\s)?%s(?:\s[^\"']*)?[\"'][^>]*>(.*?)</p\s*>"
        % re.escape(cls), fragment, re.I | re.S)
    return text_of(m.group(1)) if m else ""


def parse_cards(page):
    """Вёрстка с 20.12.2026: карточки <div class="afisha_item item_mounth-YYYY-MM">.

    Ссылок на tce.by в афише больше нет, поэтому id показа — «дата время|название».
    """
    items = []
    for m in DIV_CLASS_RE.finditer(page):
        classes = m.group(2).split()
        if "afisha_item" not in classes:
            continue
        for c in classes:
            mm = MONTH_CLASS_RE.match(c)
            if mm and valid_month(mm.group(1)):
                items.append((m, mm.group(1)))
                break
    shows = {}
    for idx, (m, ym) in enumerate(items):
        end = items[idx + 1][0].start() if idx + 1 < len(items) else len(page)
        block = page[m.end():end]
        title = p_text(block, "afisha-title")
        day_text = p_text(block, "afisha-day")      # «31 Января, Вс»
        time_text = p_text(block, "afisha-time")    # «14:00»
        dm = re.search(r"\d{1,2}", day_text)
        tm = re.search(r"(\d{1,2}):(\d{2})", time_text)
        if dm and 1 <= int(dm.group()) <= 31:
            date = "%s-%02d" % (ym, int(dm.group()))
            if tm:
                date += " %02d:%s" % (int(tm.group(1)), tm.group(2))
        else:
            date = " ".join(x for x in (day_text, time_text) if x)
        if not title and not date:
            continue
        title = title or "(без названия)"
        shows["%s|%s" % (date, title)] = {"date": date, "title": title, "month": ym}
    return shows


def parse_table(page):
    """Вёрстка до 20.12.2026: таблицы со ссылками tce.by (id показа — data=NNNN)."""
    containers = [c for c in CONTAINER_RE.finditer(page) if valid_month(c.group(1))]
    shows = {}
    for idx, cont in enumerate(containers):
        ym = cont.group(1)
        end = containers[idx + 1].start() if idx + 1 < len(containers) else len(page)
        segment = page[cont.end():end]
        table_end = TABLE_END_RE.search(segment)
        if table_end:
            segment = segment[:table_end.start()]
        # Делим по <tr, а не по <tr>…</tr>: закрывающий тег в HTML необязателен.
        for row in ROW_SPLIT_RE.split(segment)[1:]:
            sid = link = None
            for lm in LINK_RE.finditer(row):
                sid = show_id(lm.group(2))
                if sid:
                    link = lm
                    break
            if not link:
                continue  # шапка таблицы или строка без ссылки на билеты
            title = text_of(link.group(3)) or "(без названия)"
            before = text_of(row[:link.start()])
            dm = DATE_RE.search(before) or DATE_RE.search(text_of(row))
            date = iso_date(dm) if dm else before
            shows[sid] = {"date": date, "title": title, "month": ym}
    return shows


def month_label(ym, names):
    year, month = ym[:4], int(ym[5:7])
    name = (names.get(ym) or "").strip()
    if not name or name.isdigit():
        name = MONTH_NAMES[month]
    return name if year in name else "%s %s" % (name, year)


def show_line(show):
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})(?: (\d{2}:\d{2}))?$", show["date"])
    if m:
        when = "%s.%s" % (m.group(3), m.group(2))
        if m.group(4):
            when += " " + m.group(4)
    else:
        when = show["date"] or "дата ?"
    return "%s — %s" % (when, show["title"])


def sorted_ids(shows, ids):
    return sorted(ids, key=lambda sid: (shows[sid]["date"], shows[sid]["title"], sid))


# ---------------------------------------------------------------- состояние

def default_state():
    return {"months": [], "shows": {}, "fail_count": 0, "broken_alerted": False}


def load_state(path):
    """Возвращает (состояние, заметка). Заметка непуста, если файл был испорчен."""
    if not os.path.exists(path):
        return default_state(), None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("ожидался JSON-объект")
        state = default_state()
        state["months"] = sorted({m for m in data.get("months", [])
                                  if isinstance(m, str) and re.match(r"\d{4}-\d{2}$", m)})
        shows = data.get("shows", {})
        if not isinstance(shows, dict):
            raise ValueError("shows должен быть объектом")
        for sid, s in shows.items():
            if isinstance(s, dict):
                state["shows"][str(sid)] = {
                    "date": str(s.get("date", "")),
                    "title": str(s.get("title", "")),
                    "month": str(s.get("month", "")),
                }
        fc = data.get("fail_count", 0)
        state["fail_count"] = fc if isinstance(fc, int) and fc >= 0 else 0
        state["broken_alerted"] = data.get("broken_alerted") is True
        return state, None
    except Exception as exc:
        return default_state(), "файл состояния был повреждён (%s) и создан заново" % describe(exc)


def save_state(path, state):
    content = json.dumps(state, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == content:
                return False
    except OSError:
        pass
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    os.replace(tmp, path)
    return True


# ---------------------------------------------------------------- Telegram

def tg_len(s):
    # Telegram считает длину в UTF-16 (эмодзи = 2 единицы)
    return len(s.encode("utf-16-le")) // 2


def split_message(text, limit=TG_LIMIT):
    if tg_len(text) <= limit:
        return [text]
    parts, cur = [], ""
    for line in text.split("\n"):
        while tg_len(line) > limit:  # одна строка длиннее лимита — режем жёстко
            cut = limit
            while tg_len(line[:cut]) > limit:
                cut -= 1
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:cut])
            line = line[cut:]
        candidate = cur + "\n" + line if cur else line
        if tg_len(candidate) <= limit:
            cur = candidate
        else:
            parts.append(cur)
            cur = line
    if cur:
        parts.append(cur)
    return [p.strip("\n") for p in parts if p.strip()]


class Telegram:
    def __init__(self, token, chat_id, pause):
        self.token = token
        self.chat_id = chat_id
        self.pause = pause
        self.dry_run = not (token and chat_id)
        self.failed = False

    def send(self, text):
        """True — сообщение доставлено целиком (в dry-run — напечатано)."""
        if self.failed:
            log("Пропускаю отправку: Telegram уже не ответил в этом запуске")
            return False
        for part in split_message(text):
            if self.dry_run:
                print("[DRY-RUN] " + part, flush=True)
                continue
            if not self._post(part):
                self.failed = True
                return False
        return True

    def _post(self, text):
        url = "%s/bot%s/sendMessage" % (TELEGRAM_API, self.token)
        data = urllib.parse.urlencode({
            "chat_id": self.chat_id,
            "text": text,
            "disable_web_page_preview": "true",
        }).encode("utf-8")
        for attempt in range(1, TG_ATTEMPTS + 1):
            wait = self.pause
            try:
                req = urllib.request.Request(url, data=data, method="POST")
                with urllib.request.urlopen(req, timeout=TG_TIMEOUT) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                if body.get("ok"):
                    return True
                log("Telegram ответил ошибкой: %s" % redact(body.get("description")))
            except urllib.error.HTTPError as exc:
                try:
                    body = json.loads(exc.read().decode("utf-8"))
                except Exception:
                    body = {}
                log("Telegram: HTTP %s: %s" % (exc.code, redact(body.get("description") or exc.reason)))
                if exc.code == 429:
                    try:
                        wait = min(float((body.get("parameters") or {}).get("retry_after", 5)), 60.0)
                    except (TypeError, ValueError):
                        wait = 5.0
                elif 400 <= exc.code < 500:
                    return False  # неверный токен/chat_id — повтор не поможет
            except Exception as exc:
                log("Telegram недоступен (попытка %d/%d): %s" % (attempt, TG_ATTEMPTS, describe(exc)))
            if attempt < TG_ATTEMPTS and wait > 0:
                time.sleep(wait)
        return False


# ---------------------------------------------------------------- логика

def handle_failure(state, reason, tg):
    # Счётчик не растёт выше порога: иначе при долгом простое seen.json
    # менялся бы (и коммитился) каждые 5 минут.
    state["fail_count"] = min(state["fail_count"] + 1, FAIL_THRESHOLD)
    log("СБОЙ %d/%d: %s" % (state["fail_count"], FAIL_THRESHOLD, reason))
    if state["fail_count"] >= FAIL_THRESHOLD and not state["broken_alerted"]:
        text = (
            "⚠️ Мониторинг афиши театра кукол не работает: %d проверки подряд с ошибкой.\n"
            "Причина: %s\n\n"
            "Пока это не починится, новые билеты не отслеживаются. "
            "Когда заработает — пришлю сообщение.\n"
            "Афиша: %s" % (FAIL_THRESHOLD, reason[:1000], PUBLIC_URL)
        )
        if tg.send(text):
            state["broken_alerted"] = True


def handle_success(state, names, shows, tg, note):
    if state["broken_alerted"]:
        if tg.send("✅ Мониторинг афиши театра кукол снова работает.\n" + PUBLIC_URL):
            state["broken_alerted"] = False
    state["fail_count"] = 0

    page_months = sorted({s["month"] for s in shows.values()})
    first_run = not state["months"] and not state["shows"]

    if first_run:
        summary = ", ".join(
            "%s — %s" % (month_label(ym, names),
                         plural_shows(sum(1 for s in shows.values() if s["month"] == ym)))
            for ym in page_months)
        text = "🎭 Мониторинг афиши театра кукол запущен. Сейчас на афише: %s." % summary
        if note:
            text += "\n(%s)" % note
        text += "\n\nПришлю сообщение, когда появится новый месяц или новые спектакли.\n" + PUBLIC_URL
        if tg.send(text):
            state["months"] = page_months
            state["shows"] = {sid: dict(s) for sid, s in shows.items()}
        log("Первый запуск: месяцев %d, показов %d" % (len(page_months), len(shows)))
        return

    known_months = set(state["months"])
    new_months = [ym for ym in page_months if ym not in known_months]

    # Сайт сменил вёрстку, и id показов теперь другого вида (data=NNNN из
    # tce.by против «дата|название»). Старые id с новыми не сравнить, поэтому
    # показы уже известных месяцев принимаем молча; новые месяцы — как обычно.
    def id_kinds(ids):
        return {sid.isdigit() for sid in ids}
    if state["shows"] and id_kinds(state["shows"]) != id_kinds(shows):
        log("Формат id показов сменился: показы известных месяцев принимаю без алерта")
        state["shows"] = {sid: dict(s) for sid, s in shows.items() if s["month"] in known_months}

    # Пропавшее (прошедшие даты, отмены) убираем молча; у известных показов
    # молча обновляем дату/название, если они поменялись.
    removed_months = sorted(known_months - set(page_months))
    removed_shows = sorted(sid for sid in state["shows"] if sid not in shows)
    state["months"] = sorted(known_months & set(page_months))
    for sid in removed_shows:
        del state["shows"][sid]
    for sid in state["shows"]:
        state["shows"][sid] = dict(shows[sid])

    for ym in new_months:
        ids = sorted_ids(shows, [sid for sid, s in shows.items() if s["month"] == ym])
        text = (
            "🎟 Появились билеты: %s — %s\n\n%s\n\n%s" % (
                month_label(ym, names), plural_shows(len(ids)),
                "\n".join(show_line(shows[sid]) for sid in ids), PUBLIC_URL)
        )
        if tg.send(text):
            state["months"] = sorted(set(state["months"]) | {ym})
            for sid in ids:
                state["shows"][sid] = dict(shows[sid])

    # Показы новых месяцев сюда не попадают — даже если отправка про месяц
    # не удалась (тогда месяц целиком повторится в следующий запуск).
    new_ids = sorted_ids(shows, [sid for sid, s in shows.items()
                                 if sid not in state["shows"] and s["month"] not in new_months])
    if new_ids:
        text = "➕ Добавили спектакли:\n\n%s\n\n%s" % (
            "\n".join(show_line(shows[sid]) for sid in new_ids), PUBLIC_URL)
        if tg.send(text):
            for sid in new_ids:
                state["shows"][sid] = dict(shows[sid])

    log("Новых месяцев: %d, новых показов: %d, убрано месяцев: %d, убрано показов: %d"
        % (len(new_months), len(new_ids), len(removed_months), len(removed_shows)))


def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    _SECRETS[:] = [token] if token else []
    url = os.environ.get("AFISHA_URL", "").strip() or DEFAULT_AFISHA_URL
    state_path = os.environ.get("STATE_FILE", "").strip() or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "seen.json")
    pause = env_float("RETRY_PAUSE", 10.0)

    tg = Telegram(token, chat_id, pause)
    if tg.dry_run and os.environ.get("GITHUB_ACTIONS") == "true":
        # В Actions без секретов dry-run пометил бы всё увиденным, и алерты
        # молча ушли бы в лог. Лучше упасть красным.
        log("::error::Не заданы секреты TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID")
        return 1
    if tg.dry_run:
        log("DRY-RUN: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID не заданы, сообщения печатаются сюда")

    state, note = load_state(state_path)
    if note:
        log("ВНИМАНИЕ: " + note)

    try:
        page = fetch_page(url, pause)
        names, shows = parse_afisha(page)
        if not names:
            raise PageError("на странице не найдено ни одного месяца (кнопки data-m / блоки item_mounth-…)")
        if not shows:
            raise PageError("на странице не найдено ни одного спектакля (карточки afisha_item / строки таблиц со ссылкой data=…)")
    except Exception as exc:
        reason = str(exc) if isinstance(exc, PageError) else describe(exc)
        handle_failure(state, redact(reason), tg)
    else:
        log("Афиша: %s" % ", ".join(
            "%s=%d" % (ym, sum(1 for s in shows.values() if s["month"] == ym))
            for ym in sorted({s["month"] for s in shows.values()})))
        handle_success(state, names, shows, tg, note)

    changed = save_state(state_path, state)
    log("Состояние %s: %s" % ("обновлено" if changed else "без изменений", state_path))
    if tg.failed:
        log("::error::Telegram не принял сообщение — повторю в следующий запуск")
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as exc:  # чтобы токен не утёк через traceback
        print("Непредвиденная ошибка: %s" % describe(exc), file=sys.stderr, flush=True)
        sys.exit(1)

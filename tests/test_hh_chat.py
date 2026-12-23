import re
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup

from applypilot import hh_chat
from applypilot.chat_journal import ChatJournal
from applypilot.chat_safety import latest_inbound_key


def thread(messages=None, **changes):
    result = {
        "thread_id": "10", "vacancy_id": "20", "company": "Company",
        "complete": True,
        "messages": messages or [
            {"id": "100", "direction": "inbound", "text": "Question"}
        ],
    }
    result.update(changes)
    result["latest_inbound_key"] = latest_inbound_key(result["messages"], result["complete"])
    return result


@pytest.fixture
def browser(monkeypatch):
    state = SimpleNamespace(clicks=0, fills=[], fail_click=False)

    class Control:
        def fill(self, text):
            state.fills.append(text)

        def click(self):
            state.clicks += 1
            if state.fail_click:
                raise RuntimeError("uncertain transport after click")

    frame = SimpleNamespace(locator=lambda _: Control())
    page = SimpleNamespace(wait_for_timeout=lambda _: None)

    @contextmanager
    def open_page(_):
        yield page

    monkeypatch.setattr(hh_chat, "browser_page", open_page)
    monkeypatch.setattr(hh_chat, "open_thread", lambda *_a, **_k: frame)
    before = thread()
    monkeypatch.setattr(hh_chat, "read_stable", lambda _: deepcopy(before))
    tick = iter(range(1000))
    monkeypatch.setattr(hh_chat.time, "monotonic", lambda: next(tick))
    state.before = before
    state.key = before["latest_inbound_key"]
    return state


def send(journal, browser):
    return hh_chat.send_chat(
        None, journal, "account", "10", "20", "Company", browser.key, "Reply"
    )


@pytest.mark.parametrize("change", [
    {"thread_id": "11"}, {"vacancy_id": "21"}, {"company": "Other"},
    {"messages": [{"id": "101", "direction": "inbound", "text": "New question"}]},
])
def test_stale_after_fill_never_clicks(tmp_path, monkeypatch, browser, change):
    journal = ChatJournal(tmp_path / "chat.sqlite")
    changed = thread(**change)
    reads = iter([browser.before, changed])
    monkeypatch.setattr(hh_chat, "read_stable", lambda _: next(reads))
    result = send(journal, browser)
    assert result["status"] == "stale" and result["retry"] is False
    assert browser.fills == ["Reply"] and browser.clicks == 0
    assert journal.status("account", "10", browser.key) == "stale"


def test_ambiguous_click_persists_unknown_and_restart_blocks_duplicate(tmp_path, browser):
    path = tmp_path / "chat.sqlite"
    browser.fail_click = True
    result = send(ChatJournal(path), browser)
    assert result["status"] == "unknown" and result["sent"] is False
    assert browser.clicks == 1
    result = send(ChatJournal(path), browser)
    assert result["status"] == "unknown" and result["retry"] is False
    assert browser.clicks == 1 and browser.fills == ["Reply"]


@pytest.mark.parametrize("after", [
    thread([
        {"id": "99", "direction": "outbound", "text": "Reply"},
        {"id": "100", "direction": "inbound", "text": "Question"},
    ]),
    thread([{"id": "99", "direction": "outbound", "text": "Reply"}]),
    thread([{"id": "101", "direction": "outbound", "text": "Reply"}], thread_id="11"),
    thread([{"id": "101", "direction": "outbound", "text": "Reply"}], vacancy_id="21"),
    thread([{"id": "101", "direction": "outbound", "text": "Reply"}], company="Other"),
    thread([{"id": "101", "direction": "inbound", "text": "Reply"}]),
    thread([{"id": "101", "direction": "outbound", "text": "Reply changed"}]),
])
def test_old_or_wrong_recipient_message_never_confirms(tmp_path, monkeypatch, browser, after):
    monkeypatch.setattr(hh_chat, "read_frame", lambda _: deepcopy(after))
    journal = ChatJournal(tmp_path / "chat.sqlite")
    result = send(journal, browser)
    assert result["status"] == "unknown" and result["sent"] is False
    assert result["retry"] is False and browser.clicks == 1
    assert journal.status("account", "10", browser.key) == "unknown"


def test_exact_new_outbound_and_recipient_confirms(tmp_path, monkeypatch, browser):
    after = thread([{"id": "101", "direction": "outbound", "text": "Reply"}])
    monkeypatch.setattr(hh_chat, "read_frame", lambda _: after)
    journal = ChatJournal(tmp_path / "chat.sqlite")
    result = send(journal, browser)
    assert result == {"status": "sent", "sent": True, "retry": False}
    assert journal.status("account", "10", browser.key) == "sent"


def test_wrong_recipient_before_fill_does_not_reserve(tmp_path, monkeypatch, browser):
    monkeypatch.setattr(hh_chat, "read_stable", lambda _: thread(company="Other"))
    journal = ChatJournal(tmp_path / "chat.sqlite")
    with pytest.raises(ValueError):
        send(journal, browser)
    assert browser.clicks == 0 and browser.fills == []
    assert journal.status("account", "10", browser.key) is None


def test_dry_run_validates_without_fill_click_or_reserve(tmp_path, monkeypatch, browser):
    result = hh_chat.preview_chat(None, "10", "20", "Company", browser.key)
    assert result["thread_id"] == "10"
    assert result["latest_inbound_key"] == browser.key
    assert browser.fills == [] and browser.clicks == 0


def test_dry_run_rejects_changed_binding(monkeypatch, browser):
    monkeypatch.setattr(hh_chat, "read_stable", lambda _: thread(company="Other"))
    with pytest.raises(ValueError):
        hh_chat.preview_chat(None, "10", "20", "Company", browser.key)


@pytest.mark.parametrize("url", [
    "https://evil.example/chat/10",
    "https://chatik.hh.ru.evil/chat/10",
    "http://chatik.hh.ru/chat/10",
    "https://chatik.hh.ru/chat/-1",
    "https://chatik.hh.ru/chat/10/evil",
])
def test_exact_chat_origin(url):
    assert hh_chat.frame_thread(url) is None


def test_real_dom_wrapper_classes_classify_without_private_text():
    fixture = Path(__file__).parent / "fixtures" / "hh_chat_anonymized.html"
    soup = BeautifulSoup(fixture.read_text(encoding="utf-8"), "html.parser")
    directions = []
    for node in soup.select('[data-qa^="chatik-chat-message-"]'):
        qa = node.get("data-qa") or ""
        if not re.fullmatch(r"chatik-chat-message-[0-9]+", qa):
            continue
        classes = " ".join(
            " ".join(item.get("class") or [])
            for item in [node, *node.select("[class]")]
        )
        directions.append(hh_chat.message_direction(classes))
    assert directions == ["inbound", "outbound", "inbound"]


def test_message_direction_is_positive_and_ambiguous_is_unknown():
    assert hh_chat.message_direction(
        "magritte-message___x magritte-outgoing___x message-my--x"
    ) == "outbound"
    assert hh_chat.message_direction(
        "magritte-message___x magritte-with-avatar___x chat-bubble-label___x"
    ) == "inbound"
    assert hh_chat.message_direction("magritte-message___x") == "unknown"
    assert hh_chat.message_direction(
        "magritte-outgoing___x magritte-with-avatar___x"
    ) == "unknown"


def test_virtual_scroll_is_bounded():
    class EmptyText:
        first = None

        def __init__(self):
            self.first = self

        def count(self):
            return 0

    class Anchor:
        def get_attribute(self, _):
            return "/chat/10"

        def locator(self, _):
            return EmptyText()

        def wait_for(self, **_):
            pass

        def evaluate(self, _):
            scrolls.append(1)
            return True

    class Anchors:
        first = Anchor()

        def count(self):
            return 1

        def nth(self, _):
            return self.first

    scrolls = []
    frame = SimpleNamespace(
        locator=lambda _: Anchors(),
        page=SimpleNamespace(wait_for_timeout=lambda _: None),
    )
    result = hh_chat.walk_chat_links(frame, 20)
    assert len(result) == 1 and result[0]["thread_id"] == "10"
    assert len(scrolls) <= 3
    assert hh_chat.walk_chat_links(frame, 1)[0]["thread_id"] == "10"


@pytest.mark.parametrize("href,navigated", [
    ("/chat/11", "https://chatik.hh.ru/chat/10"),
    ("https://evil.example/chat/10", "https://chatik.hh.ru/chat/10"),
    ("/chat/10", "https://chatik.hh.ru/chat/11"),
])
def test_open_thread_does_not_return_wrong_navigation(monkeypatch, href, navigated):
    class Node:
        first = None

        def __init__(self, kind="normal"):
            self.first = self
            self.kind = kind

        def count(self):
            return 1

        def nth(self, _):
            return self

        def inner_text(self):
            return "Мои отклики Резюме"

        def get_attribute(self, _):
            return href if self.kind == "anchor" else "/vacancy/20"

        def locator(self, selector):
            return Node("anchor" if "chatik-open-chat" in selector else "normal")

        def click(self):
            if self.kind == "anchor":
                frame.url = navigated

        def wait_for(self, **_):
            pass

    frame = SimpleNamespace(
        url="https://chatik.hh.ru/chat/11",
        locator=lambda s: Node("anchor" if "chatik-open-chat" in s else "normal"),
        wait_for_url=lambda _: None,
    )
    page = SimpleNamespace(
        url="https://hh.ru/applicant/negotiations",
        frames=[frame],
        locator=lambda _: Node(),
        goto=lambda *_a, **_k: None,
        wait_for_timeout=lambda _: None,
    )
    monkeypatch.setattr(hh_chat, "walk_chat_links", lambda *_a, **_k: [])
    with pytest.raises(hh_chat.ChatUnavailable):
        hh_chat.open_thread(page, thread_id="10")


def test_triage_flags_unanswered_invitation_even_after_the_chat_was_read():
    from applypilot.hh_chat import classify_thread

    invite = classify_thread([
        {"direction": "outbound", "text": "Без сопроводительного письма"},
        {"direction": "inbound", "text": "Пишу по поводу Вашего отклика. Предлагаю обсудить вакансию. "
                                         "Вам удобно сейчас созвониться на 10-15 минут?"},
    ])
    assert invite["waiting_for_us"] and invite["kind"] == "invite" and invite["needs_owner"]


def test_triage_kinds_and_answered_threads():
    from applypilot.hh_chat import classify_thread

    def kind(text):
        return classify_thread([{"direction": "outbound", "text": "отклик"},
                                {"direction": "inbound", "text": text}])

    assert kind("Пришлите, пожалуйста, решение тестового задания до пятницы")["kind"] == "test_task"
    assert kind("Заполните анкету https://forms.gle/abc")["kind"] == "form"
    rejected = kind("К сожалению, мы не готовы предложить вам работу")
    assert rejected["kind"] == "rejection" and not rejected["waiting_for_us"]
    closed = kind("Спасибо за интерес к вакансии! Мы ценим ваше желание работать с нами, "
                  "но уже закрыли эту позицию. Возможно, скоро снова появится подходящая позиция.")
    assert closed["kind"] == "rejection" and not closed["waiting_for_us"]
    assert kind("Добрый день, вакансия уже закрыта")["kind"] == "rejection"
    declined = kind("Большое спасибо за интерес, проявленный к нашей вакансии. К сожалению, "
                    "в настоящий момент мы не готовы пригласить вас на интервью.")
    assert declined["kind"] == "rejection" and not declined["needs_owner"]
    assert kind("Готовы пригласить вас на интервью, когда удобно?")["kind"] == "invite"
    after_interview = kind("После внимательного ознакомления с вашим резюме и проведённого "
                           "собеседования мы приняли решение продолжить поиски специалиста.")
    assert after_interview["kind"] == "rejection" and not after_interview["needs_owner"]
    hold = kind("Мы продолжаем рассматривать кандидатов и анализировать результаты "
                "собеседований. Ваша кандидатура остается в числе тех, кто нас заинтересовал.")
    assert hold["kind"] == "handed_over" and not hold["waiting_for_us"]
    stopped = kind("На данный момент подбор на данную позицию остановлен, так как ожидается "
                   "трудоустройство финального кандидата.")
    assert stopped["kind"] == "rejection" and not stopped["waiting_for_us"]
    taken = kind("Добрый день! Спасибо, что откликнулись на нашу вакансию. Мы взяли Ваше резюме "
                 "в работу, в случае положительного решения - вернемся с обратной связью.")
    assert taken["kind"] == "handed_over" and not taken["waiting_for_us"]
    passing = kind("Зафиксировал, спасибо. Передаю информацию работодателю. Если ваши ответы "
                   "будут соответствовать ожиданиям, представитель обсудит с вами детали.")
    assert passing["kind"] == "handed_over" and not passing["waiting_for_us"]
    bot_done = kind("Спасибо! На этом работа ИИ-помощника завершена. Ваши данные уже есть у "
                    "представителя работодателя, и если они подойдут, он продолжит общение.")
    assert bot_done["kind"] == "handed_over" and not bot_done["waiting_for_us"]
    nudge = kind("Здравствуйте. К сожалению, не дождалась вашего ответа. "
                 "Мы можем продолжить наше общение по вакансии?")
    assert nudge["kind"] == "question" and nudge["waiting_for_us"]
    assert kind("Какой у вас опыт с PostgreSQL?")["kind"] == "question"
    answered = classify_thread([{"direction": "inbound", "text": "Есть опыт с Docker?"},
                                {"direction": "outbound", "text": "Да, постоянно."}])
    assert answered["kind"] == "answered" and not answered["waiting_for_us"]
    assert classify_thread([])["kind"] == "empty"


def test_triage_does_not_flag_bot_hand_over_or_old_bot_questions():
    from applypilot.hh_chat import classify_thread

    bot = classify_thread([
        {"direction": "outbound", "text": "отклик"},
        {"direction": "inbound", "text": "Есть ли у вас опыт с тестовыми фреймворками?"},
        {"direction": "inbound", "text": "Спасибо за ответы! Мы передали их работодателю."},
    ])
    assert bot["kind"] == "handed_over" and not bot["waiting_for_us"] and not bot["needs_owner"]
    survey = classify_thread([
        {"direction": "outbound", "text": "отклик"},
        {"direction": "inbound", "text": "Пройти опрос: https://t.me/hr_screen_bot"},
    ])
    assert survey["kind"] == "form" and survey["needs_owner"]


class _FakeBotPage:
    def __init__(self, body, options):
        self.body, self.options = body, options

    def locator(self, _selector):
        page = self

        class _Body:
            def inner_text(self):
                return page.body
        return _Body()

    def evaluate(self, _script):
        return list(self.options)


def test_bot_state_reads_latest_robot_question_and_buttons():
    from applypilot.hh_chat import _bot_state

    page = _FakeBotPage(
        "Робот-рекрутер\nСтарый вопрос?\n02:40\nДа\nРобот-рекрутер\n\nКакой формат подходит?\n02:45\n"
        "Проект\nПолная занятость", ["Проект", "Полная занятость"])
    state = _bot_state(page)
    assert state == {"question": "Какой формат подходит?", "options": ["Проект", "Полная занятость"]}
    hh_bot_page = _FakeBotPage(
        "hh.ru\nЗдравствуйте!\nЕсть ли у вас опыт работы Fullstack Engineer от 4х лет?\n\n09:35\nДа\nНет",
        ["Да", "Нет"],
    )
    assert _bot_state(hh_bot_page) == {
        "question": "Есть ли у вас опыт работы Fullstack Engineer от 4х лет?",
        "options": ["Да", "Нет"],
    }
    assert _bot_state(_FakeBotPage("Обычный чат без бота", []))["question"] == ""


def test_chat_choose_requires_send_flag_and_confirm(tmp_path):
    import pytest

    from applypilot.mcp_server import Service

    service = Service.__new__(Service)
    service.enable_chat_send = False
    with pytest.raises(ValueError):
        service.chat_choose("1", "Вопрос?", "Да", confirm=True)
    service.enable_chat_send = True
    with pytest.raises(ValueError):
        service.chat_choose("1", "Вопрос?", "Да", confirm=False)
    with pytest.raises(ValueError):
        service.chat_choose("1", "", "", confirm=True)


def test_chat_choose_allows_empty_question_when_bot_question_is_empty(monkeypatch):
    from applypilot import hh_chat
    from applypilot.mcp_server import Service

    seen = {}

    def fake_choose(_config, thread_id, question, option):
        seen["args"] = (thread_id, question, option)
        return {"status": "success", "clicked": True}

    monkeypatch.setattr(hh_chat, "chat_choose", fake_choose)
    service = Service.__new__(Service)
    service.enable_chat_send = True
    service.config = object()
    import threading
    service.lock = threading.Lock()
    result = service.chat_choose("5820480307", "", "Нет", confirm=True)
    assert result == {"status": "success", "clicked": True}
    assert seen["args"] == ("5820480307", "", "Нет")


def test_inline_chatik_surface_is_supported_without_iframe():
    class Node:
        def __init__(self, qa="", count=1):
            self.qa = qa
            self._count = count
            self.first = self

        def count(self):
            return self._count

        def get_attribute(self, name):
            return self.qa if name == "data-qa" else None

        def inner_text(self):
            return "Мои отклики Резюме"

        def click(self):
            pass

        def wait_for(self, **_):
            pass

    class InlinePage:
        url = "https://krasnoyarsk.hh.ru/applicant/negotiations"
        frames = ()

        def locator(self, selector):
            if "chatik-opened-chat-" in selector:
                return Node("chatik-opened-chat-5886666758", count=1)
            return Node()

        def goto(self, *_a, **_k):
            pass

        def wait_for_timeout(self, _):
            pass

    page = InlinePage()
    surface = hh_chat.open_first_thread(page)
    assert surface is page
    assert hh_chat._surface_thread(surface) == "5886666758"
    assert hh_chat._page_of(surface) is page

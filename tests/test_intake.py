"""Multimodal intake (R-05 to R-09): contacts, pins, photos, forwards and quick ideas become
typed notes and follow-ups. No network: the vision and gist reads are fakes, and so is the
Telegram file download."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest
from anthropic.lib._parse._transform import transform_schema
from pydantic import TypeAdapter
from telegram import (
    Chat,
    Contact,
    Document,
    Location,
    Message,
    MessageOriginChannel,
    MessageOriginHiddenUser,
    MessageOriginUser,
    PhotoSize,
    Update,
    User,
    Venue,
)
from telegram.error import NetworkError
from telegram.ext import Application, MessageHandler

from second_brain.bot.budget import Budget, BudgetExhaustedError
from second_brain.bot.claude import ClaudeReader, FixtureParser, ParseError
from second_brain.bot.dispatch import Dispatcher
from second_brain.bot.handlers import (
    PHOTO_TOO_BIG_TEXT,
    PHOTO_TYPE_TEXT,
    forward_sender,
    register,
)
from second_brain.bot.intake import UNREAD_BUDGET, UNREAD_FAILED, Intake, follow_up_energy
from second_brain.config import ConfigError, load_config
from second_brain.core.intake import (
    ContactIn,
    ForwardIn,
    ForwardRead,
    LocationIn,
    NoteDraft,
    PhotoIn,
    PhotoRead,
    PhotoSizeIn,
    WireForwardRead,
    WirePhotoRead,
    best_photo_size,
    parse_idea,
    parse_vcard,
)
from second_brain.store.repo import Store
from tests.conftest import TODAY, Clock
from tests.wire import wire_note

ALLOWED = 1001
VCARD = (
    "BEGIN:VCARD\nVERSION:3.0\nFN:Raj Mehta\nN:Mehta;Raj;;;\nORG:Acme Realty;Sales\n"
    "TITLE:Broker\nEMAIL;TYPE=INTERNET:raj@acme.in\nTEL;TYPE=CELL:+91 98765 43210\nEND:VCARD"
)
CARD = PhotoRead(
    kind="business_card",
    seen="a business card: Raj Mehta, broker at Acme Realty",
    person_name="Raj Mehta",
    phone="+91 98765 43210",
    email="raj@acme.in",
    org="Acme Realty",
    role="Broker",
    notes=[
        # A person note from the model is dropped: code writes the card's person note.
        NoteDraft(kind="person", text="Raj Mehta is a broker"),
        NoteDraft(kind="place", text="Acme Realty's office is on MG Road, Bhopal", place="MG Road"),
    ],
    follow_up="Call Raj about the Kolar plot",
    follow_up_due=date(2026, 11, 13),
)
RECEIPT = PhotoRead(
    kind="receipt",
    seen="a receipt from Croma: 54,990 for a laptop on 3 Nov",
    notes=[NoteDraft(kind="fact", text="Laptop from Croma cost 54,990 on 3 Nov")],
    follow_up="Submit the laptop receipt for reimbursement",
)
GIST = ForwardRead(
    gist="Priya needs the signed KYC form for the forex licence by Friday 13 Nov",
    kind="fact",
    person="Priya",
    project_slug="shankhanadha",
    follow_up="Send the signed KYC form to Priya",
    follow_up_due=date(2026, 11, 13),
)
FORWARDED = "Hi! Can you send the signed KYC form by Friday? Need it for the licence. - Priya"


@dataclass
class FakeReader:
    """Stands in for the vision and gist reads; `fail` makes every read fail that way."""

    photo: PhotoRead = CARD
    forward: ForwardRead = GIST
    fail: Exception | None = None
    calls: list[tuple[str, Any, str]] = field(default_factory=list)

    async def read_photo(self, photo: PhotoIn, context: str) -> PhotoRead:
        self.calls.append(("photo", photo, context))
        if self.fail is not None:
            raise self.fail
        return self.photo

    async def read_forward(self, forward: ForwardIn, context: str) -> ForwardRead:
        self.calls.append(("forward", forward, context))
        if self.fail is not None:
            raise self.fail
        return self.forward


@pytest.fixture
def reader() -> FakeReader:
    return FakeReader()


@pytest.fixture
def intake(bot: Dispatcher, reader: FakeReader, tmp_path: Path) -> Intake:
    return Intake(bot, reader, tmp_path / "photos", photo_max_bytes=5_000_000)


def _log(store: Store) -> list[dict[str, Any]]:
    return [dict(r) for r in store.conn.execute("SELECT * FROM intake_log ORDER BY id")]


def _photo(caption: str | None = "met him at the site", data: bytes = b"jpeg-bytes") -> PhotoIn:
    return PhotoIn(data, "image/jpeg", "AQADxyz", caption=caption, width=1280, height=960)


# -- contacts (R-05): code only ----------------------------------------------------------


async def test_a_shared_contact_becomes_a_person_note_with_no_model_call(
    intake: Intake, reader: FakeReader, store: Store, parser: FixtureParser
) -> None:
    contact = ContactIn("Raj", "Mehta", "+91 98765 43210", user_id=42, vcard=VCARD)
    [reply] = intake.contact(contact, telegram_message_id=11)
    [note] = store.notes.recall("raj")
    assert (note.kind, note.person, note.source) == ("person", "Raj Mehta", "contact")
    assert note.text == (
        "Raj Mehta, Broker at Acme Realty, Sales; phone +91 98765 43210; raj@acme.in"
    )
    assert note.facts == {
        "phone": "+91 98765 43210",
        "email": "raj@acme.in",
        "org": "Acme Realty, Sales",
        "role": "Broker",
        "telegram_user_id": 42,
    }
    assert reply.text.startswith("Saved Raj Mehta as a person.\nNoted: Raj Mehta, Broker")
    assert [b.label for row in reply.buttons for b in row] == ["Undo"]
    assert reader.calls == [] and parser.calls == []
    [row] = _log(store)
    assert (row["kind"], row["status"]) == ("contact", "filed")
    msg = store.conn.execute("SELECT * FROM messages WHERE id = ?", (row["message_id"],)).fetchone()
    assert msg["text"] == "[contact] Raj Mehta, +91 98765 43210"
    assert msg["telegram_message_id"] == 11
    assert note.source_message_id == row["message_id"]


async def test_a_contact_with_only_a_phone_is_still_a_person(intake: Intake, store: Store) -> None:
    intake.contact(ContactIn("", None, "+91 90000 00000"))
    [note] = store.notes.recent()
    assert (note.kind, note.person) == ("person", "+91 90000 00000")


async def test_undo_under_a_contact_forgets_its_note(
    intake: Intake, bot: Dispatcher, store: Store
) -> None:
    [reply] = intake.contact(ContactIn("Raj", "Mehta", "+91 98765 43210"))
    [[undo]] = reply.buttons
    [undone] = await bot.handle_tap(undo.data)
    assert undone.text.startswith("Forgotten: Raj Mehta")
    assert store.notes.recall("raj") == []


def test_vcard_fields_are_read_with_folded_lines_and_escapes() -> None:
    card = "BEGIN:VCARD\nORG:Big\\, Co;Ops\nitem1.EMAIL:a@b.c\nNOTE:met at\n  the expo\nEND:VCARD"
    assert parse_vcard(card) == {"org": "Big, Co, Ops", "email": "a@b.c", "note": "met at the expo"}
    assert parse_vcard(None) == {} and parse_vcard("garbage") == {}


# -- locations (R-06): code only ---------------------------------------------------------


async def test_a_venue_becomes_a_place_note_with_its_map_link(
    intake: Intake, reader: FakeReader, store: Store
) -> None:
    venue = LocationIn(23.2599, 77.4126, accuracy_m=12.4, title="Kolar plot", address="Kolar Rd")
    [reply] = intake.location(venue, telegram_message_id=12)
    [note] = store.notes.recall("kolar")
    assert (note.kind, note.place, note.source) == ("place", "Kolar plot", "location")
    assert note.text == "Kolar plot, Kolar Rd (23.25990, 77.41260)"
    assert note.facts == {
        "lat": 23.2599,
        "lon": 77.4126,
        "map": "https://maps.google.com/?q=23.259900,77.412600",
        "accuracy_m": 12,
        "address": "Kolar Rd",
    }
    assert "https://maps.google.com/?q=23.259900,77.412600" in reply.text
    assert reader.calls == []
    assert [r["kind"] for r in _log(store)] == ["location"]


async def test_a_bare_pin_is_a_place_named_by_its_coordinates(intake: Intake, store: Store) -> None:
    [reply] = intake.location(LocationIn(12.9716, 77.5946, live=True))
    [note] = store.notes.recent()
    assert note.text == "A pinned location at 12.97160, 77.59460"
    assert note.place == "pin 12.97160, 77.59460"
    assert note.facts["live"] is True
    assert reply.text.startswith("Saved where you are right now as a place.")


# -- photos (R-07): one vision read, filed by code ----------------------------------------


async def test_a_business_card_photo_files_a_person_and_its_follow_up(
    intake: Intake, reader: FakeReader, store: Store, tmp_path: Path
) -> None:
    echo, receipt = await intake.photo(_photo(), telegram_message_id=13)
    assert echo.text == "Saw: a business card: Raj Mehta, broker at Acme Realty"
    person, place = store.notes.recent()[::-1]
    assert (person.kind, person.person, person.source) == ("person", "Raj Mehta", "photo")
    assert person.text == "Raj Mehta, Broker at Acme Realty; phone +91 98765 43210; raj@acme.in"
    assert (place.kind, place.place) == ("place", "MG Road")
    saved = Path(person.facts["photo"])
    assert saved.read_bytes() == b"jpeg-bytes"
    assert saved.parent == tmp_path / "photos" / "2026-11"
    assert person.facts["photo_kind"] == "business_card"
    [item] = store.open_items()
    assert (item.title, item.project_slug, item.soft_deadline, item.priority, item.energy) == (
        "Call Raj about the Kolar plot",
        "inbox",
        date(2026, 11, 13),
        1,
        "social",
    )
    assert f"To do: #{item.id} Call Raj about the Kolar plot, in inbox" in receipt.text
    assert [b.label for row in receipt.buttons for b in row] == ["Undo"]
    # The read saw his caption and the local time.
    [(_, photo, context)] = reader.calls
    assert photo.caption == "met him at the site"
    assert "his caption: met him at the site" in context
    assert "now: 2026-11-11T09:14+05:30 Wednesday" in context
    [row] = _log(store)
    assert (row["kind"], row["status"], row["file_path"]) == ("photo", "filed", str(saved))
    assert json.loads(row["payload"])["read"]["kind"] == "business_card"


async def test_undo_under_a_photo_takes_back_its_notes_and_its_follow_up(
    intake: Intake, bot: Dispatcher, store: Store
) -> None:
    _, receipt = await intake.photo(_photo())
    [[undo]] = receipt.buttons
    [undone] = await bot.handle_tap(undo.data)
    assert "filing removed" in undone.text and "Forgotten: Raj Mehta" in undone.text
    assert store.notes.count() == 0 and store.open_items() == []


async def test_a_receipt_photo_files_a_fact_and_a_follow_up(
    intake: Intake, reader: FakeReader, store: Store
) -> None:
    reader.photo = RECEIPT
    echo, _ = await intake.photo(_photo(caption=None))
    assert echo.text.startswith("Saw: a receipt from Croma")
    [note] = store.notes.recent()
    assert (note.kind, note.text) == ("fact", "Laptop from Croma cost 54,990 on 3 Nov")
    [item] = store.open_items()
    assert (item.title, item.priority, item.energy) == (
        "Submit the laptop receipt for reimbursement",
        3,
        "admin",
    )


async def test_code_caps_and_filters_what_a_photo_files(
    intake: Intake, reader: FakeReader, store: Store
) -> None:
    reader.photo = PhotoRead(
        kind="whiteboard",
        seen="whiteboard notes",
        notes=[
            NoteDraft(kind="feeling", text="He felt great about it"),
            *(NoteDraft(kind="idea", text=f"Idea number {n}") for n in range(8)),
        ],
    )
    await intake.photo(_photo())
    kept = store.notes.recent(20)
    assert len(kept) == 5 and {n.kind for n in kept} == {"idea"}
    assert store.open_items() == []


async def test_a_photo_with_nothing_to_keep_is_still_findable(
    intake: Intake, reader: FakeReader, store: Store
) -> None:
    reader.photo = PhotoRead(kind="photo", seen="a sunset over the lake")
    await intake.photo(_photo())
    [note] = store.notes.recall("sunset")
    assert (note.kind, note.text) == ("fact", "Photo: a sunset over the lake")


@pytest.mark.parametrize(
    ("fail", "said"),
    [
        (BudgetExhaustedError("spent $20.00 of $20.00"), UNREAD_BUDGET),
        (ParseError("stop_reason=refusal"), UNREAD_FAILED),
        (
            anthropic.APIConnectionError(
                request=httpx2.Request("POST", "https://api.anthropic.com")
            ),
            UNREAD_FAILED,
        ),
    ],
)
async def test_an_unreadable_photo_is_kept_with_its_caption(
    intake: Intake, reader: FakeReader, store: Store, fail: Exception, said: str
) -> None:
    reader.fail = fail
    [reply] = await intake.photo(_photo(caption="the Kolar plot boundary stone"))
    [note] = store.notes.recall("boundary stone")
    assert (note.kind, note.text) == ("fact", "Photo: the Kolar plot boundary stone")
    assert Path(note.facts["photo"]).exists()
    assert reply.text.startswith("Saved the photo.") and said in reply.text
    assert store.open_items() == []
    [row] = _log(store)
    assert row["status"] == "unread"


async def test_without_a_reader_or_caption_the_photo_is_only_saved(
    bot: Dispatcher, store: Store, tmp_path: Path
) -> None:
    intake = Intake(bot, None, tmp_path / "photos", photo_max_bytes=5_000_000)
    [reply] = await intake.photo(_photo(caption=None))
    assert reply.text.startswith("Saved the photo, but I couldn't read it just now.")
    assert reply.buttons == [] and store.notes.count() == 0
    [row] = _log(store)
    assert row["status"] == "unread" and Path(row["file_path"]).exists()


def test_the_read_uses_the_largest_photo_size_that_fits() -> None:
    sizes = [
        PhotoSizeIn("a", "ua", 90, 68),
        PhotoSizeIn("b", "ub", 1280, 960),
        PhotoSizeIn("c", "uc", 2560, 1920),
    ]
    assert best_photo_size(sizes) == sizes[1]
    assert best_photo_size([sizes[2]]) == sizes[2]
    assert best_photo_size([]) is None


# -- forwards (R-08): the gist, under the sender ------------------------------------------


async def test_a_forward_is_kept_with_its_gist_sender_and_follow_up(
    intake: Intake, reader: FakeReader, store: Store
) -> None:
    sent = datetime(2026, 11, 10, 18, 0)
    forward = ForwardIn(FORWARDED, sender="Priya Sharma", sent_at=sent)
    [reply] = await intake.forward(forward, telegram_message_id=14)
    [note] = store.notes.recall("kyc")
    assert (note.kind, note.source, note.person, note.project_slug) == (
        "fact",
        "forward",
        "Priya Sharma",
        "shankhanadha",
    )
    assert note.text == GIST.gist
    assert note.facts == {
        "original": FORWARDED,
        "sender": "Priya Sharma",
        "sent_at": "2026-11-10T18:00:00",
    }
    [item] = store.open_items()
    assert (item.title, item.project_slug, item.soft_deadline) == (
        "Send the signed KYC form to Priya",
        "shankhanadha",
        date(2026, 11, 13),
    )
    assert reply.text.startswith("Kept the message from Priya Sharma.\nNoted: Priya needs")
    assert "To do: #" in reply.text
    [(_, seen, context)] = reader.calls
    assert seen is forward and "shankhanadha: Shankhanadha platform" in context
    msg = store.conn.execute("SELECT text FROM messages WHERE direction = 'in'").fetchone()
    assert msg["text"] == f"[forwarded from Priya Sharma] {FORWARDED}"


async def test_a_forward_that_asks_nothing_files_no_to_do(
    intake: Intake, reader: FakeReader, store: Store
) -> None:
    reader.forward = ForwardRead(gist="The RBI cut the repo rate by 25 bps", project_slug="nope")
    await intake.forward(ForwardIn("RBI cuts repo rate 25bps", sender="Mint"))
    [note] = store.notes.recent()
    assert (note.text, note.project_slug) == ("The RBI cut the repo rate by 25 bps", None)
    assert store.open_items() == []


async def test_an_unread_forward_keeps_the_text_itself(
    intake: Intake, reader: FakeReader, store: Store
) -> None:
    reader.fail = BudgetExhaustedError("spent")
    [reply] = await intake.forward(ForwardIn(FORWARDED, sender="Priya"))
    [note] = store.notes.recent()
    assert (note.kind, note.text, note.person) == ("fact", FORWARDED, "Priya")
    assert UNREAD_BUDGET in reply.text and store.open_items() == []
    assert _log(store)[0]["status"] == "unread"


def test_the_sender_of_a_forward_is_named_from_its_origin() -> None:
    when = datetime(2026, 11, 10)
    user = User(id=5, first_name="Priya", last_name="Sharma", is_bot=False)
    assert forward_sender(MessageOriginUser(when, user)) == "Priya Sharma"
    assert forward_sender(MessageOriginHiddenUser(when, "Raj")) == "Raj"
    channel = Chat(id=-100, type="channel", title="Mint")
    assert forward_sender(MessageOriginChannel(when, channel, 3, "Anil")) == "Mint (Anil)"
    assert forward_sender(None) is None


# -- ideas (R-09): code only -------------------------------------------------------------


async def test_a_quick_idea_is_an_idea_note_with_no_model_call(
    bot: Dispatcher, store: Store, parser: FixtureParser
) -> None:
    [reply] = await bot.handle_text("idea: a newsletter on Indian market microstructure")
    [note] = store.notes.recent()
    assert (note.kind, note.text, note.resurface_on, note.source) == (
        "idea",
        "A newsletter on Indian market microstructure",
        None,
        "chat",
    )
    assert reply.text == "Idea kept: A newsletter on Indian market microstructure (idea)"
    assert [b.label for row in reply.buttons for b in row] == ["Undo", "Make it a task"]
    assert parser.calls == []


async def test_an_idea_becomes_a_someday_task_with_one_tap(
    bot: Dispatcher, store: Store, clock: Clock
) -> None:
    [reply] = await bot.handle_text("💡 tiny CLI for the RBI rate feed, next week")
    [[_, to_task]] = reply.buttons
    assert "see again Mon 16 Nov" in reply.text
    [filed] = await bot.handle_tap(to_task.data)
    [item] = store.open_items()
    assert (item.title, item.project_slug, item.priority) == (
        "Tiny CLI for the RBI rate feed",
        "inbox",
        4,
    )
    assert filed.text.startswith(f"Filed #{item.id} in inbox")
    [again] = await bot.handle_tap(to_task.data)
    assert again.text == f"Already on the table: #{item.id} Tiny CLI for the RBI rate feed"
    assert len(store.open_items()) == 1
    assert store.notes.count() == 1  # the idea stays kept


async def test_an_undone_idea_cannot_be_made_a_task(bot: Dispatcher, store: Store) -> None:
    [reply] = await bot.handle_text("idea - podcast with traders")
    [[undo, to_task]] = reply.buttons
    await bot.handle_tap(undo.data)
    [late] = await bot.handle_tap(to_task.data)
    assert late.text == "That idea is no longer kept." and store.open_items() == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("idea: a reel on lock-free queues", ("A reel on lock-free queues", None)),
        ("Idea - podcast, tomorrow", ("Podcast", date(2026, 11, 12))),
        ("idea: blog, look at it next week", ("Blog", date(2026, 11, 16))),
        ("💡idea: app (next month)", ("App", date(2026, 12, 1))),
        ("idea: next week", ("Next week", None)),
        ("ideas for content?", None),
        ("an idea: something", None),
        ("idea:", None),
    ],
)
def test_parse_idea(text: str, expected: tuple[str, date | None] | None) -> None:
    got = parse_idea(text, TODAY)
    assert (None if got is None else (got.text, got.resurface_on)) == expected


# -- the reads go through the budget gate and the ledger ----------------------------------


@dataclass
class FakeUsage:
    def model_dump(self, **_: Any) -> dict[str, Any]:
        return {"input_tokens": 1700, "output_tokens": 300}


@dataclass
class FakeResponse:
    parsed_output: Any
    stop_reason: str = "end_turn"
    usage: FakeUsage = field(default_factory=FakeUsage)


@dataclass
class FakeMessages:
    response: FakeResponse
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def parse(self, **kwargs: Any) -> FakeResponse:
        self.calls.append(kwargs)
        return self.response


def _wire_photo(**overrides: Any) -> WirePhotoRead:
    fields: dict[str, Any] = {
        "kind": "receipt",
        "seen": "a receipt",
        "person_name": "",
        "phone": "",
        "email": "",
        "org": "",
        "role": "",
        "notes": [wire_note(kind="fact", text="Paid 540 for parking", project_slug="")],
        "follow_up": "",
        "follow_up_due": "",
    }
    fields.update(overrides)
    return WirePhotoRead(**fields)


def _wire_forward(**overrides: Any) -> WireForwardRead:
    fields: dict[str, Any] = {
        "gist": "Raj moved the site visit to Saturday",
        "kind": "fact",
        "person": "Raj",
        "place": "",
        "project_slug": "",
        "follow_up": "Confirm Saturday with Raj",
        "follow_up_due": "2026-11-14",
    }
    fields.update(overrides)
    return WireForwardRead(**fields)


async def test_a_photo_read_sends_the_image_and_books_the_cost(store: Store, clock: Clock) -> None:
    messages = FakeMessages(FakeResponse(_wire_photo()))
    client = SimpleNamespace(messages=messages)
    budget = Budget(store, 20.0, clock=clock)
    reader = ClaudeReader(client, "claude-haiku-5-5", "claude-haiku-5-5", budget)  # type: ignore[arg-type]
    read = await reader.read_photo(_photo(), "now: x")
    assert read.kind == "receipt" and read.notes[0].text == "Paid 540 for parking"
    assert read.follow_up is None and read.person_name is None
    [call] = messages.calls
    assert call["output_format"] is WirePhotoRead and call["model"] == "claude-haiku-5-5"
    image, text = call["messages"][0]["content"]
    assert image["source"] == {
        "type": "base64",
        "media_type": "image/jpeg",
        "data": "anBlZy1ieXRlcw==",
    }
    assert text == {"type": "text", "text": "now: x"}
    row = store.conn.execute("SELECT model, purpose, cost_usd FROM spend_ledger").fetchone()
    assert (row["model"], row["purpose"]) == ("claude-haiku-5-5", "vision")
    assert row["cost_usd"] == pytest.approx((1700 * 0.10 + 300 * 0.50) / 1e6)


async def test_a_forward_read_uses_the_cheap_model_and_books_a_gist(
    store: Store, clock: Clock
) -> None:
    messages = FakeMessages(FakeResponse(_wire_forward()))
    budget = Budget(store, 20.0, clock=clock)
    reader = ClaudeReader(
        SimpleNamespace(messages=messages),  # type: ignore[arg-type]
        "claude-haiku-5-5",
        "claude-sonnet-5-5",
        budget,
    )
    read = await reader.read_forward(ForwardIn("moved to sat", sender="Raj"), "now: x")
    assert (read.follow_up, read.follow_up_due) == ("Confirm Saturday with Raj", date(2026, 11, 14))
    [call] = messages.calls
    assert call["model"] == "claude-haiku-5-5"
    assert "forwarded from: Raj" in call["messages"][0]["content"]
    row = store.conn.execute("SELECT purpose FROM spend_ledger").fetchone()
    assert row["purpose"] == "gist"


async def test_an_exhausted_budget_stops_a_read_before_it_is_made(
    store: Store, clock: Clock
) -> None:
    messages = FakeMessages(FakeResponse(_wire_photo()))
    reader = ClaudeReader(
        SimpleNamespace(messages=messages),  # type: ignore[arg-type]
        "claude-haiku-5-5",
        budget=Budget(store, 0.0, clock=clock),
    )
    with pytest.raises(BudgetExhaustedError):
        await reader.read_photo(_photo(), "now: x")
    with pytest.raises(BudgetExhaustedError):
        await reader.read_forward(ForwardIn("x"), "now: x")
    assert messages.calls == []


async def test_a_refused_read_is_a_parse_error_and_is_still_paid_for(
    store: Store, clock: Clock
) -> None:
    messages = FakeMessages(FakeResponse(None, stop_reason="refusal"))
    reader = ClaudeReader(
        SimpleNamespace(messages=messages),  # type: ignore[arg-type]
        "claude-haiku-5-5",
        budget=Budget(store, 20.0, clock=clock),
    )
    with pytest.raises(ParseError):
        await reader.read_forward(ForwardIn("x"), "now: x")
    assert store.conn.execute("SELECT count(*) FROM spend_ledger").fetchone()[0] == 1


@pytest.mark.parametrize("schema", [WirePhotoRead, WireForwardRead])
def test_the_read_schemas_are_flat(schema: type[Any]) -> None:
    text = json.dumps(transform_schema(TypeAdapter(schema).json_schema()))
    assert "anyOf" not in text and "oneOf" not in text and '"null"' not in text


def test_wire_sentinels_become_none() -> None:
    read = _wire_forward(person="", follow_up="", follow_up_due="soon").to_read()
    assert (read.person, read.follow_up, read.follow_up_due) == (None, None, None)


def test_a_follow_up_gets_its_energy_from_its_verb() -> None:
    assert follow_up_energy("Call Raj") == "social"
    assert follow_up_energy("Pay the bill") == "admin"
    assert follow_up_energy("Look over the draft") == "light"


# -- the Telegram handlers ---------------------------------------------------------------


@dataclass
class Sent:
    message_id: int


@dataclass
class FakeTelegram:
    sent: list[str] = field(default_factory=list)

    async def send_message(self, chat_id: int, text: str, **_: Any) -> Sent:
        self.sent.append(text)
        return Sent(900 + len(self.sent))

    async def send_chat_action(self, chat_id: int, action: str) -> None:
        return None


def _message(**fields: Any) -> Message:
    return Message(
        message_id=7,
        date=datetime(2026, 11, 11),
        chat=Chat(id=ALLOWED, type="private"),
        from_user=User(id=ALLOWED, first_name="Sid", is_bot=False),
        **fields,
    )


def _handler_for(app: Any, message: Message) -> MessageHandler:  # type: ignore[type-arg]
    update = Update(update_id=1, message=message)
    for handler in app.handlers[0]:
        if isinstance(handler, MessageHandler) and handler.check_update(update):
            return handler
    raise AssertionError("no handler matched")


def _app(bot: Dispatcher, intake: Intake | None) -> Any:
    app = Application.builder().token("123:TEST").build()
    register(app, bot, ALLOWED, intake=intake)
    return app


async def _run(app: Any, message: Message, fake: Any | None = None) -> FakeTelegram:
    telegram = FakeTelegram()
    handler = _handler_for(app, message)
    update = SimpleNamespace(effective_message=fake or message, effective_chat=message.chat)
    await handler.callback(update, SimpleNamespace(bot=telegram))  # type: ignore[arg-type]
    return telegram


async def test_a_contact_message_reaches_the_contact_intake(
    bot: Dispatcher, intake: Intake, store: Store
) -> None:
    contact = Contact("+91 98765 43210", "Raj", last_name="Mehta", vcard=VCARD)
    telegram = await _run(_app(bot, intake), _message(contact=contact))
    assert telegram.sent[0].startswith("Saved Raj Mehta as a person.")
    assert store.notes.recall("raj")[0].source == "contact"


async def test_a_venue_message_reaches_the_location_intake(
    bot: Dispatcher, intake: Intake, store: Store
) -> None:
    where = Location(longitude=77.4126, latitude=23.2599)
    venue = Venue(where, "Kolar plot", "Kolar Rd")
    telegram = await _run(_app(bot, intake), _message(venue=venue, location=where))
    assert telegram.sent[0].startswith("Saved the place.")
    assert store.notes.recall("kolar")[0].place == "Kolar plot"


async def test_a_forwarded_text_is_captured_not_read_as_his_words(
    bot: Dispatcher, intake: Intake, store: Store, parser: FixtureParser
) -> None:
    origin = MessageOriginUser(datetime(2026, 11, 10), User(5, "Priya", False, "Sharma"))
    message = _message(text=FORWARDED, forward_origin=origin)
    telegram = await _run(_app(bot, intake), message)
    assert telegram.sent[0].startswith("Kept the message from Priya Sharma.")
    assert parser.calls == []
    assert store.notes.recent()[0].source == "forward"


async def test_without_intake_a_forwarded_text_is_plain_text(
    bot: Dispatcher, reader: FakeReader
) -> None:
    origin = MessageOriginUser(datetime(2026, 11, 10), User(5, "Priya", False))
    handler = _handler_for(_app(bot, None), _message(text="x", forward_origin=origin))
    assert handler.callback.__name__ == "on_text"


@dataclass
class FakeFile:
    data: bytes
    fail: bool = False

    async def download_as_bytearray(self) -> bytearray:
        if self.fail:
            raise NetworkError("download failed")
        return bytearray(self.data)


@dataclass
class FakeSize:
    file_id: str
    file_unique_id: str
    width: int
    height: int
    file_size: int | None = None
    fail: bool = False
    fetched: list[str] = field(default_factory=list)

    async def get_file(self) -> FakeFile:
        self.fetched.append(self.file_id)
        return FakeFile(b"jpeg-" + self.file_id.encode(), self.fail)


def _photo_message(sizes: list[FakeSize], **fields: Any) -> tuple[Message, Any]:
    real = _message(
        photo=tuple(PhotoSize(s.file_id, s.file_unique_id, s.width, s.height) for s in sizes)
    )
    fake = SimpleNamespace(
        photo=sizes,
        document=None,
        caption=fields.get("caption"),
        forward_origin=fields.get("forward_origin"),
        chat_id=ALLOWED,
        message_id=7,
    )
    return real, fake


async def test_a_photo_message_downloads_the_right_size_and_is_read(
    bot: Dispatcher, intake: Intake, reader: FakeReader, store: Store
) -> None:
    sizes = [FakeSize("small", "us", 90, 68), FakeSize("mid", "um", 1280, 960, 120_000)]
    sizes.append(FakeSize("big", "ub", 2560, 1920))
    real, fake = _photo_message(sizes, caption="card from the expo")
    telegram = await _run(_app(bot, intake), real, fake)
    assert [s.fetched for s in sizes] == [[], ["mid"], []]
    [(_, photo, _)] = reader.calls
    assert (photo.data, photo.file_unique_id, photo.caption) == (b"jpeg-mid", "um", fake.caption)
    assert telegram.sent[0] == "Saw: a business card: Raj Mehta, broker at Acme Realty"
    assert telegram.sent[1].startswith("Noted 2 things:")


async def test_a_too_large_photo_is_refused_before_it_is_downloaded(
    bot: Dispatcher, reader: FakeReader, store: Store, tmp_path: Path
) -> None:
    intake = Intake(bot, reader, tmp_path / "photos", photo_max_bytes=100_000)
    size = FakeSize("mid", "um", 1280, 960, 120_000)
    real, fake = _photo_message([size])
    telegram = await _run(_app(bot, intake), real, fake)
    assert telegram.sent == [PHOTO_TOO_BIG_TEXT.format(limit="0.1")]
    assert size.fetched == [] and reader.calls == []
    [row] = _log(store)
    assert (row["status"], row["detail"]) == ("refused", "120000 bytes")


async def test_an_image_file_of_another_type_is_refused(
    bot: Dispatcher, intake: Intake, reader: FakeReader
) -> None:
    doc = SimpleNamespace(mime_type="image/heic", file_size=10, file_unique_id="d")
    fake = SimpleNamespace(
        photo=(), document=doc, caption=None, forward_origin=None, chat_id=ALLOWED, message_id=7
    )
    real = _message(document=Document("d", "d", mime_type="image/heic"))
    telegram = await _run(_app(bot, intake), real, fake)
    assert telegram.sent == [PHOTO_TYPE_TEXT] and reader.calls == []


# -- config ------------------------------------------------------------------------------

BASE_ENV = {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_ALLOWED_CHAT_ID": "1", "ANTHROPIC_API_KEY": "k"}


def test_photo_config_defaults() -> None:
    config = load_config({**BASE_ENV, "SB_DB_PATH": "/srv/sb/data/sb.sqlite"})
    assert config.model_vision == "claude-haiku-5-5"
    assert config.photo_dir == Path("/srv/sb/data/photos")
    assert config.photo_max_mb == 5.0


def test_photo_config_is_read_from_the_environment() -> None:
    env = {
        **BASE_ENV,
        "SB_MODEL_CHEAP": "claude-sonnet-5-5",
        "SB_PHOTO_DIR": "/tmp/p",
        "SB_PHOTO_MAX_MB": "2.5",
    }
    config = load_config(env)
    assert (config.model_vision, config.photo_dir, config.photo_max_mb) == (
        "claude-sonnet-5-5",
        Path("/tmp/p"),
        2.5,
    )
    assert load_config({**env, "SB_MODEL_VISION": "claude-haiku-5-5"}).model_vision == (
        "claude-haiku-5-5"
    )


@pytest.mark.parametrize("bad", ["big", "0", "-1", "6"])
def test_a_bad_photo_limit_is_a_config_error(bad: str) -> None:
    with pytest.raises(ConfigError):
        load_config({**BASE_ENV, "SB_PHOTO_MAX_MB": bad})

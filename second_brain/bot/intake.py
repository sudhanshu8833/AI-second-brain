"""Intake at run time: a contact, a pin, a photo or a forward -> notes and a follow-up -> reply.

Telegram-free, like the dispatcher, so it is tested end to end: `bot.handlers` turns each
Telegram message into a `ContactIn`, `LocationIn`, `PhotoIn` or `ForwardIn` and calls one
method here. Each one records the message, logs the intake (migration 005), files what code
decided through `Notes.add_note` and the items store, and returns the receipt with one Undo
for all of it. A contact and a pin never call Claude. A photo and a forward get one read each,
through the budget gate; when the read cannot run, the intake is still kept, without it.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import asdict, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from second_brain.bot.budget import BudgetExhaustedError
from second_brain.bot.claude import READ_FAILURES
from second_brain.bot.dispatch import Dispatcher, priority_from_deadline
from second_brain.core.intake import (
    ContactIn,
    Filing,
    FollowUp,
    ForwardIn,
    IntakeKind,
    LocationIn,
    NoteDraft,
    PhotoIn,
    Reader,
    contact_note,
    coords,
    forward_filing,
    forward_label,
    full_name,
    location_note,
    map_url,
    photo_filing,
    read_context,
    unread_forward_filing,
    unread_photo_filing,
)
from second_brain.core.model import DEFAULT_ESTIMATE, Energy, Item
from second_brain.core.notes import Note
from second_brain.core.parse import clip, project_lines
from second_brain.core.render import Button, Reply, intake_receipt
from second_brain.core.timeutil import local_date
from second_brain.store.repo import Store

log = logging.getLogger(__name__)

# Said when a read could not run, under the receipt.
UNREAD_BUDGET = "(This month's AI budget is used up, so I kept it without reading it.)"
UNREAD_FAILED = "(I couldn't read it just now, so I kept it as it is.)"
PHOTO_UNREAD_TEXT = "Saved the photo, but I couldn't read it just now."
PHOTO_UNREAD_HINT = 'Send a line about it ("note: ...") and I\'ll keep that with it.'
CONTACT_HINT = "Tell me anything about them and I'll keep it with them."
LOCATION_HINT = 'Tell me what it is ("note: the Bhopal plot is at this pin") to keep that too.'
LIVE_LOCATION_TEXT = "Saved where you are right now as a place."


class Intake:
    """Files contacts, pins, photos and forwards for the dispatcher's store and clock."""

    def __init__(
        self,
        dispatcher: Dispatcher,
        reader: Reader | None,
        photo_dir: Path,
        photo_max_bytes: int,
    ) -> None:
        self.dispatcher = dispatcher
        self.reader = reader
        self.photo_dir = photo_dir
        self.photo_max_bytes = photo_max_bytes

    @property
    def store(self) -> Store:
        return self.dispatcher.store

    # -- contacts and pins: code only -------------------------------------------------

    def contact(self, contact: ContactIn, telegram_message_id: int | None = None) -> list[Reply]:
        """A shared contact -> one person note. No model call."""
        now = self.dispatcher.clock()
        draft = contact_note(contact)
        name = draft.person or "the contact"
        label = f"[contact] {full_name(contact.first_name, contact.last_name)}"
        if contact.phone:
            label += f", {contact.phone}"
        op = self._record(label, "contact", now, telegram_message_id)
        with self.store.tx():
            self.store.log_intake("contact", op, dict(draft.facts), now, status="filed")
            notes = self._add(Filing("contact", [draft]), now, op)
        text = intake_receipt(f"Saved {name} as a person", notes, None, [CONTACT_HINT])
        return [Reply(text, _undo(op))]

    def location(self, loc: LocationIn, telegram_message_id: int | None = None) -> list[Reply]:
        """A pin or a venue -> one place note, with its map link. No model call."""
        now = self.dispatcher.clock()
        draft = location_note(loc)
        where = coords(loc.latitude, loc.longitude)
        label = f"[location] {loc.title}, {where}" if loc.title else f"[location] {where}"
        op = self._record(label, "location", now, telegram_message_id)
        with self.store.tx():
            self.store.log_intake("location", op, dict(draft.facts), now, status="filed")
            notes = self._add(Filing("location", [draft]), now, op)
        head = LIVE_LOCATION_TEXT if loc.live else "Saved the place"
        lines = [map_url(loc.latitude, loc.longitude), LOCATION_HINT]
        return [Reply(intake_receipt(head, notes, None, lines), _undo(op))]

    # -- photos and forwards: one read each -------------------------------------------

    def refuse(
        self, kind: IntakeKind, why: str, reply: str, telegram_message_id: int | None = None
    ) -> list[Reply]:
        """Something not taken (too large, not an image): logged, and he is told why."""
        now = self.dispatcher.clock()
        op = self._record(f"[{kind}] (not taken: {why})", kind, now, telegram_message_id)
        self.store.log_intake(kind, op, {}, now, status="refused", detail=why)
        return [Reply(reply)]

    async def photo(self, photo: PhotoIn, telegram_message_id: int | None = None) -> list[Reply]:
        """A photo is kept on disk, read once by the vision model, and filed by code: notes of
        the kinds a photo can carry and at most one follow-up. Unreadable, it is still kept."""
        now = self.dispatcher.clock()
        path = self._save_photo(photo, now)
        label = f"[photo] {clip(photo.caption, 300)}" if photo.caption else "[photo]"
        if photo.forward is not None and photo.forward.sender:
            label = f"[forwarded photo from {photo.forward.sender}]" + label[len("[photo]") :]
        op = self._record(label, "photo", now, telegram_message_id)
        facts: dict[str, Any] = {"photo": str(path)}
        if photo.forward is not None and photo.forward.sender:
            facts["sender"] = photo.forward.sender
        read_note: str | None = None
        try:
            if self.reader is None:
                raise _NoReader
            read = await self.reader.read_photo(photo, self._context(now, photo.caption))
        except (BudgetExhaustedError, _NoReader, *READ_FAILURES) as exc:
            log.warning("photo kept unread: %s", exc)
            read_note = UNREAD_BUDGET if isinstance(exc, BudgetExhaustedError) else UNREAD_FAILED
            filing = unread_photo_filing(photo.caption, facts)
            payload: dict[str, Any] = {**facts, "caption": photo.caption}
            status = "unread"
        else:
            filing = photo_filing(read, facts)
            payload = {**facts, "caption": photo.caption, "read": _plain(read)}
            status = "filed"
        with self.store.tx():
            self.store.log_intake(
                "photo",
                op,
                payload,
                now,
                status=status,
                file_path=str(path),
                file_unique_id=photo.file_unique_id,
            )
            notes = self._add(filing, now, op)
            item = self._follow_up(filing.follow_up, now, op)
        if status == "unread":
            if not notes:
                return [Reply(f"{PHOTO_UNREAD_TEXT} {PHOTO_UNREAD_HINT}\n{read_note}")]
            return [
                Reply(intake_receipt("Saved the photo", notes, None, [read_note or ""]), _undo(op))
            ]
        replies = [Reply(filing.echo)] if filing.echo else []
        replies.append(Reply(intake_receipt(None, notes, item), _undo(op)))
        return replies

    async def forward(
        self, forward: ForwardIn, telegram_message_id: int | None = None
    ) -> list[Reply]:
        """A forwarded text -> a note with its gist, under the sender, and the follow-up it
        asks for. Without the read, the text itself is kept as a note."""
        now = self.dispatcher.clock()
        op = self._record(forward_label(forward), "forward", now, telegram_message_id)
        read_note: str | None = None
        try:
            if self.reader is None:
                raise _NoReader
            read = await self.reader.read_forward(forward, self._context(now))
        except (BudgetExhaustedError, _NoReader, *READ_FAILURES) as exc:
            log.warning("forward kept unread: %s", exc)
            read_note = UNREAD_BUDGET if isinstance(exc, BudgetExhaustedError) else UNREAD_FAILED
            filing = unread_forward_filing(forward)
            payload: dict[str, Any] = {"sender": forward.sender}
            status = "unread"
        else:
            filing = forward_filing(read, forward)
            payload = {"sender": forward.sender, "read": _plain(read)}
            status = "filed"
        with self.store.tx():
            self.store.log_intake("forward", op, payload, now, status=status)
            notes = self._add(filing, now, op)
            item = self._follow_up(filing.follow_up, now, op)
        head = f"Kept the message from {forward.sender}" if forward.sender else None
        extra = [read_note] if read_note else []
        return [Reply(intake_receipt(head, notes, item, extra), _undo(op))]

    # -- filing -------------------------------------------------------------------------

    def _record(
        self, label: str, kind: IntakeKind, now: datetime, telegram_message_id: int | None
    ) -> int:
        return self.store.record_message(
            "in", label, now, telegram_message_id, parsed_intent={"intent": "intake", "kind": kind}
        )

    def _add(self, filing: Filing, now: datetime, op: int) -> list[Note]:
        return [self._add_one(d, filing, now, op) for d in filing.notes]

    def _add_one(self, d: NoteDraft, filing: Filing, now: datetime, op: int) -> Note:
        return self.store.notes.add_note(
            d.kind,
            d.text,
            now=now,
            project_slug=d.project_slug,
            person=d.person,
            place=d.place,
            resurface_on=d.resurface_on,
            source=filing.source,
            facts=d.facts,
            source_message_id=op,
        )

    def _follow_up(self, follow_up: FollowUp | None, now: datetime, op: int) -> Item | None:
        """File the one to-do an intake implies, like a dump: in its project or the inbox."""
        if follow_up is None:
            return None
        project = None
        if follow_up.project_slug:
            project = self.store.project_by_slug(follow_up.project_slug)
        if project is None or project.status != "active":
            project = self.store.project_by_slug("inbox")
        assert project is not None, "the inbox system project is seeded by migration 001"
        today = local_date(now, self.store.tz)
        item_id = self.store.create_item(
            title=follow_up.title,
            project_id=project.id,
            priority=priority_from_deadline(follow_up.due, today),
            estimate_min=DEFAULT_ESTIMATE,
            energy=follow_up_energy(follow_up.title),
            soft_deadline=follow_up.due,
            tag_confidence=1.0 if project.slug != "inbox" else 0.5,
            source_message_id=op,
            now=now,
            op=op,
        )
        return self.store.get_item(item_id)

    def _context(self, now: datetime, caption: str | None = None) -> str:
        projects = project_lines(self.store.projects(active_only=True), self.store.areas())
        return read_context(now.astimezone(self.store.tz), projects, caption)

    def _save_photo(self, photo: PhotoIn, now: datetime) -> Path:
        """Keep the image under photo_dir/YYYY-MM/, named by Telegram's stable file id."""
        ext = {"image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}.get(
            photo.media_type, ".jpg"
        )
        local = now.astimezone(self.store.tz)
        folder = self.photo_dir / f"{local:%Y-%m}"
        folder.mkdir(parents=True, exist_ok=True)
        safe = "".join(c for c in photo.file_unique_id if c.isalnum() or c in "-_") or "photo"
        path = folder / f"{local:%Y%m%d-%H%M%S}-{safe}{ext}"
        path.write_bytes(photo.data)
        return path


class _NoReader(Exception):  # noqa: N818 - a control-flow signal, not a failure class
    """No reader is configured: file without the read."""


_SOCIAL = frozenset({"call", "reply", "text", "message", "meet", "email", "ask", "ping", "tell"})
_ADMIN = frozenset({"pay", "submit", "send", "book", "renew", "file", "claim", "transfer"})


def follow_up_energy(title: str) -> Energy:
    """The energy of a follow-up from its first word, as the parse rules have it."""
    first = title.split(maxsplit=1)[0].lower() if title.split() else ""
    if first in _SOCIAL:
        return "social"
    if first in _ADMIN:
        return "admin"
    return "light"


def _undo(op: int) -> list[list[Button]]:
    return [[Button("Undo", f"undo:{op}")]]


def _plain(read: object) -> Mapping[str, Any]:
    """A read as JSON-ready data for the intake log."""
    assert is_dataclass(read) and not isinstance(read, type)
    return asdict(read)

"""Multimodal intake: what a shared contact, a location pin, a photo, a forwarded message or a
quick idea becomes. Pure: no Telegram, no database, no network.

The split holds here as everywhere. Code owns capture and filing: a contact or a pin is read
entirely by code (no model call), and so is "idea: ...". Claude is asked only where a message
needs understanding, a photo (one vision read) or a forwarded text (its gist), and only to
fill a flat structured form. Code then decides what of that form is kept: which notes, of which
kinds, how many, and at most one follow-up to-do.

    draft = contact_note(ContactIn("Raj", "Mehta", "+91 98765 43210"))
    draft = location_note(LocationIn(23.2599, 77.4126, title="Kolar plot"))
    idea = parse_idea("idea: a reel on lock-free queues, next week", today)
    filing = photo_filing(read, caption, ...)    # read: PhotoRead from the vision call
    filing = forward_filing(read, forward)       # read: ForwardRead from the gist call
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from second_brain.core.notes import NAME_CHARS, NOTE_CHARS, NoteKind, NoteSource, clean_text
from second_brain.core.parse import WireNote, clip
from second_brain.core.timeutil import next_monday

IntakeKind = Literal["contact", "location", "photo", "forward"]
# What the photo shows, as the vision read classifies it.
PhotoKind = Literal[
    "business_card", "whiteboard", "receipt", "document", "screenshot", "photo", "other"
]
PHOTO_KIND_WORDS: dict[PhotoKind, str] = {
    "business_card": "a business card",
    "whiteboard": "handwritten or whiteboard notes",
    "receipt": "a receipt",
    "document": "a document",
    "screenshot": "a screenshot",
    "photo": "a photo",
    "other": "an image",
}
# Image types the vision read accepts.
IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
# Telegram sends a photo in several sizes; the read uses the largest whose long edge is at most
# this. The model downscales anything larger anyway, so a bigger one only costs download time.
PHOTO_EDGE_PX = 1600
# The most notes one photo or one forward files, and the kinds a photo may carry (a photo is
# never his feeling).
MAX_INTAKE_NOTES = 5
PHOTO_NOTE_KINDS: frozenset[NoteKind] = frozenset({"person", "place", "idea", "fact", "decision"})
# A follow-up's title is cut to this; the forwarded text kept with its note to this.
FOLLOW_UP_CHARS = 120
FORWARD_KEEP_CHARS = 2000
# How much of the forwarded text the gist read sees (and the parser history shows).
FORWARD_READ_CHARS = 6000
CAPTION_CHARS = 500

# "idea: ...", "Idea - ...", "💡 ..." at the start of a message. The capture is code only.
_IDEA = re.compile(
    r"^\s*(?:💡\s*(?:idea\b\s*[:\-–—]?)?|idea\s*[:\-–—])\s*(?P<body>.+)$", re.I | re.S
)
# A trailing "see again" phrase on an idea: ", next week", "(tomorrow)", ", look at it next
# month", "- revisit next week".
_WHEN = re.compile(
    r"[\s,;.\-–—(]*(?:\b(?:look at it|revisit(?: it)?|see it(?: again)?|remind me|"
    r"bring it (?:back|up)|come back to it)\s+)?\b(?:for\s+|by\s+|on\s+)?"
    r"(?P<when>next week|tomorrow|next month)\)?[\s.!]*$",
    re.I,
)


# -- what arrives -----------------------------------------------------------------------


@dataclass(frozen=True)
class ContactIn:
    """A shared Telegram contact: the card's fields, and its vCard when the sender attached one."""

    first_name: str
    last_name: str | None = None
    phone: str | None = None
    user_id: int | None = None
    vcard: str | None = None


@dataclass(frozen=True)
class LocationIn:
    """A location pin, or a venue (a pin with a name and address)."""

    latitude: float
    longitude: float
    accuracy_m: float | None = None
    title: str | None = None
    address: str | None = None
    live: bool = False


@dataclass(frozen=True)
class ForwardIn:
    """A forwarded message: its text (or caption) and where it came from, when Telegram says."""

    text: str
    sender: str | None = None
    sent_at: datetime | None = None


@dataclass(frozen=True)
class PhotoIn:
    """An image to read: the bytes code downloaded, and what Telegram said about it."""

    data: bytes
    media_type: str
    file_unique_id: str
    caption: str | None = None
    width: int | None = None
    height: int | None = None
    forward: ForwardIn | None = None


# -- what code files --------------------------------------------------------------------


@dataclass(frozen=True)
class NoteDraft:
    """One note code decided to keep, before it is stored with `add_note`."""

    kind: NoteKind
    text: str
    person: str | None = None
    place: str | None = None
    project_slug: str | None = None
    resurface_on: date | None = None
    facts: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FollowUp:
    """The one to-do an intake may imply: filed into the project (or the inbox)."""

    title: str
    due: date | None = None
    project_slug: str | None = None


@dataclass(frozen=True)
class Filing:
    """Everything one intake files: its notes and at most one follow-up."""

    source: NoteSource
    notes: list[NoteDraft]
    follow_up: FollowUp | None = None
    # One line saying what was understood, shown before the receipt (like voice's "Heard:").
    echo: str | None = None


@dataclass(frozen=True)
class IdeaCapture:
    text: str
    resurface_on: date | None = None


# -- contacts (R-05) --------------------------------------------------------------------


def full_name(first: str | None, last: str | None) -> str:
    return " ".join(p.strip() for p in (first or "", last or "") if p and p.strip())


def parse_vcard(vcard: str | None) -> dict[str, str]:
    """The organisation, job title, email and website of a vCard, when it carries them.

    A vCard is lines of `NAME;PARAMS:value`; folded lines start with a space. Only the first of
    each field is kept.
    """
    if not vcard:
        return {}
    unfolded = re.sub(r"\r?\n[ \t]", "", vcard)
    out: dict[str, str] = {}
    wanted = {"ORG": "org", "TITLE": "role", "EMAIL": "email", "URL": "website", "NOTE": "note"}
    for line in unfolded.splitlines():
        head, sep, value = line.partition(":")
        if not sep:
            continue
        name = head.split(";", 1)[0].split(".")[-1].strip().upper()
        key = wanted.get(name)
        value = value.replace("\\,", ",").replace("\\;", ";").replace("\\n", " ").strip(" ;")
        if key and value and key not in out:
            out[key] = value.replace(";", ", ")
    return out


def person_note(
    name: str,
    *,
    phone: str | None = None,
    email: str | None = None,
    org: str | None = None,
    role: str | None = None,
    website: str | None = None,
    facts: Mapping[str, Any] | None = None,
) -> NoteDraft:
    """A person note, written by code from contact fields: 'Raj Mehta, broker at Acme Realty;
    phone +91 98765 43210; raj@acme.in'. Shared by contacts and business cards."""
    who = clean_text(name, NAME_CHARS) or "Unnamed contact"
    work = f"{role} at {org}" if role and org else role or org
    parts = [f"{who}, {work}" if work else who]
    if phone:
        parts.append(f"phone {phone}")
    parts.extend(p for p in (email, website) if p)
    fields = {"phone": phone, "email": email, "org": org, "role": role, "website": website}
    found = {k: v for k, v in fields.items() if v}
    return NoteDraft(
        kind="person",
        text="; ".join(parts),
        person=who,
        facts={**found, **(facts or {})},
    )


def contact_note(contact: ContactIn) -> NoteDraft:
    """A shared contact becomes one person note. Code only: no model call."""
    card = parse_vcard(contact.vcard)
    extra: dict[str, Any] = {}
    if contact.user_id is not None:
        extra["telegram_user_id"] = contact.user_id
    if card.get("note"):
        extra["vcard_note"] = card["note"]
    return person_note(
        full_name(contact.first_name, contact.last_name) or contact.phone or "",
        phone=contact.phone,
        email=card.get("email"),
        org=card.get("org"),
        role=card.get("role"),
        website=card.get("website"),
        facts=extra,
    )


# -- locations (R-06) -------------------------------------------------------------------


def map_url(latitude: float, longitude: float) -> str:
    return f"https://maps.google.com/?q={latitude:.6f},{longitude:.6f}"


def coords(latitude: float, longitude: float) -> str:
    return f"{latitude:.5f}, {longitude:.5f}"


def location_note(loc: LocationIn) -> NoteDraft:
    """A pin or venue becomes one place note. Code only: no model call, no geocoding."""
    title = clean_text(loc.title or "", NAME_CHARS)
    address = clean_text(loc.address or "", NOTE_CHARS)
    at = coords(loc.latitude, loc.longitude)
    if title:
        text = f"{title}, {address} ({at})" if address else f"{title} ({at})"
    else:
        text = f"A pinned location at {at}"
    facts: dict[str, Any] = {
        "lat": round(loc.latitude, 6),
        "lon": round(loc.longitude, 6),
        "map": map_url(loc.latitude, loc.longitude),
    }
    if loc.accuracy_m is not None:
        facts["accuracy_m"] = round(loc.accuracy_m)
    if address:
        facts["address"] = address
    if loc.live:
        facts["live"] = True
    return NoteDraft(kind="place", text=text, place=title or f"pin {at}", facts=facts)


# -- ideas (R-09) -----------------------------------------------------------------------


def _first_of_next_month(day: date) -> date:
    return date(day.year + 1, 1, 1) if day.month == 12 else date(day.year, day.month + 1, 1)


def parse_idea(text: str, today: date) -> IdeaCapture | None:
    """'idea: a reel on lock-free queues, next week' -> the idea, to see again next Monday.

    None when the message is not a quick idea. Code only: no model call. The see-again phrases
    are "tomorrow", "next week" (that Monday) and "next month" (the 1st).
    """
    match = _IDEA.match(text)
    if match is None:
        return None
    body = match.group("body").strip()
    resurface: date | None = None
    when = _WHEN.search(body)
    if when is not None and when.start() > 0:
        phrase = when.group("when").lower()
        if phrase == "tomorrow":
            resurface = date.fromordinal(today.toordinal() + 1)
        elif phrase == "next week":
            resurface = next_monday(today)
        else:
            resurface = _first_of_next_month(today)
        body = body[: when.start()].strip()
    body = body.strip(" \t\n,;-–—")
    if not body:
        return None
    return IdeaCapture(text=body[0].upper() + body[1:], resurface_on=resurface)


# -- photos (R-07) ----------------------------------------------------------------------


@dataclass(frozen=True)
class PhotoSizeIn:
    file_id: str
    file_unique_id: str
    width: int
    height: int
    file_size: int | None = None


def best_photo_size(sizes: Sequence[PhotoSizeIn]) -> PhotoSizeIn | None:
    """The largest size whose long edge is at most PHOTO_EDGE_PX, else the smallest one."""
    if not sizes:
        return None
    fits = [s for s in sizes if max(s.width, s.height) <= PHOTO_EDGE_PX]
    if fits:
        return max(fits, key=lambda s: s.width * s.height)
    return min(sizes, key=lambda s: s.width * s.height)


class WirePhotoRead(BaseModel):
    """The vision read as Claude writes it: flat, every field required, "" or [] for nothing."""

    kind: PhotoKind
    seen: str
    person_name: str
    phone: str
    email: str
    org: str
    role: str
    notes: list[WireNote]
    follow_up: str
    follow_up_due: str

    def to_read(self) -> PhotoRead:
        notes = [n for n in (w.to_spec() for w in self.notes) if n is not None]
        return PhotoRead(
            kind=self.kind,
            seen=clean_text(self.seen, 300) or PHOTO_KIND_WORDS[self.kind],
            person_name=_opt(self.person_name),
            phone=_opt(self.phone),
            email=_opt(self.email),
            org=_opt(self.org),
            role=_opt(self.role),
            notes=[
                NoteDraft(
                    kind=n.kind,
                    text=n.text,
                    person=n.person,
                    place=n.place,
                    project_slug=n.project_slug,
                    resurface_on=n.resurface_on,
                )
                for n in notes
            ],
            follow_up=_opt(self.follow_up),
            follow_up_due=_iso(self.follow_up_due),
        )


@dataclass(frozen=True)
class PhotoRead:
    """What the model read in a photo, after the sentinels are mapped to None."""

    kind: PhotoKind
    seen: str
    person_name: str | None = None
    phone: str | None = None
    email: str | None = None
    org: str | None = None
    role: str | None = None
    notes: list[NoteDraft] = field(default_factory=list)
    follow_up: str | None = None
    follow_up_due: date | None = None


def photo_filing(read: PhotoRead, photo_facts: Mapping[str, Any]) -> Filing:
    """What code keeps from a vision read.

    A business card with a name is one person note written by code from the card's fields (the
    model's own person notes are dropped, so the card is never filed twice). Every other note
    must be a kind a photo can carry; at most MAX_INTAKE_NOTES are kept. A photo that yields no
    note still gets one fact note saying what it shows, so it can be found again. Every note
    carries `photo_facts` (where the image is kept). At most one follow-up.
    """
    notes: list[NoteDraft] = []
    card = read.kind == "business_card" and read.person_name
    if card:
        assert read.person_name is not None
        notes.append(
            person_note(
                read.person_name,
                phone=read.phone,
                email=read.email,
                org=read.org,
                role=read.role,
                facts={"photo_kind": read.kind, **photo_facts},
            )
        )
    for n in read.notes:
        if len(notes) >= MAX_INTAKE_NOTES:
            break
        if n.kind not in PHOTO_NOTE_KINDS or (card and n.kind == "person"):
            continue
        notes.append(
            NoteDraft(
                kind=n.kind,
                text=n.text,
                person=n.person,
                place=n.place,
                project_slug=n.project_slug,
                resurface_on=n.resurface_on,
                facts={"photo_kind": read.kind, **photo_facts},
            )
        )
    if not notes:
        notes.append(
            NoteDraft(
                kind="fact",
                text=f"Photo: {read.seen}",
                facts={"photo_kind": read.kind, **photo_facts},
            )
        )
    return Filing(
        source="photo",
        notes=notes,
        follow_up=_follow_up(read.follow_up, read.follow_up_due, None),
        echo=f"Saw: {read.seen}",
    )


def unread_photo_filing(caption: str | None, photo_facts: Mapping[str, Any]) -> Filing:
    """The photo could not be read (no budget, the API failed): it is kept, and a caption he
    wrote becomes a fact note so the photo can be found by it. No caption, no note."""
    text = clean_text(caption or "", NOTE_CHARS)
    notes = [NoteDraft(kind="fact", text=f"Photo: {text}", facts=dict(photo_facts))] if text else []
    return Filing(source="photo", notes=notes)


# -- forwards (R-08) --------------------------------------------------------------------


class WireForwardRead(BaseModel):
    """The gist read as Claude writes it: flat, every field required, "" for nothing."""

    gist: str
    kind: NoteKind
    person: str
    place: str
    project_slug: str
    follow_up: str
    follow_up_due: str

    def to_read(self) -> ForwardRead:
        return ForwardRead(
            gist=clean_text(self.gist, NOTE_CHARS) or "",
            kind=self.kind,
            person=_opt(self.person),
            place=_opt(self.place),
            project_slug=_opt(self.project_slug.lower().lstrip("#")),
            follow_up=_opt(self.follow_up),
            follow_up_due=_iso(self.follow_up_due),
        )


@dataclass(frozen=True)
class ForwardRead:
    gist: str
    kind: NoteKind = "fact"
    person: str | None = None
    place: str | None = None
    project_slug: str | None = None
    follow_up: str | None = None
    follow_up_due: date | None = None


def forward_facts(forward: ForwardIn) -> dict[str, Any]:
    facts: dict[str, Any] = {"original": clip(forward.text, FORWARD_KEEP_CHARS)}
    if forward.sender:
        facts["sender"] = forward.sender
    if forward.sent_at is not None:
        facts["sent_at"] = forward.sent_at.isoformat()
    return facts


def forward_filing(read: ForwardRead, forward: ForwardIn) -> Filing:
    """One note with the gist, tied to the sender Telegram named (else the person the gist is
    about), the original text kept in its facts; and the follow-up it asks for, if any."""
    text = read.gist or clean_text(forward.text, NOTE_CHARS) or "A forwarded message"
    note = NoteDraft(
        kind=read.kind,
        text=text,
        person=forward.sender or read.person,
        place=read.place,
        project_slug=read.project_slug,
        facts=forward_facts(forward),
    )
    return Filing(
        source="forward",
        notes=[note],
        follow_up=_follow_up(read.follow_up, read.follow_up_due, read.project_slug),
        echo=f"Gist: {text}",
    )


def unread_forward_filing(forward: ForwardIn) -> Filing:
    """No gist (no budget, the API failed): the forwarded text itself is kept as a fact note."""
    text = clean_text(forward.text, NOTE_CHARS) or "A forwarded message"
    return Filing(
        source="forward",
        notes=[
            NoteDraft(kind="fact", text=text, person=forward.sender, facts=forward_facts(forward))
        ],
    )


def forward_label(forward: ForwardIn) -> str:
    """How the forward is recorded in the conversation: '[forwarded from Raj] the text'."""
    who = f" from {forward.sender}" if forward.sender else ""
    return f"[forwarded{who}] {clip(forward.text, FORWARD_READ_CHARS)}"


# -- the reads Claude does --------------------------------------------------------------


class Reader(Protocol):
    """The two reads that need understanding. Both raise BudgetExhaustedError past the cap and
    one of claude.READ_FAILURES when the call fails; the caller then files without them."""

    async def read_photo(self, photo: PhotoIn, context: str) -> PhotoRead: ...

    async def read_forward(self, forward: ForwardIn, context: str) -> ForwardRead: ...


PHOTO_SYSTEM = """\
You read one photo the captain sent to his second brain over Telegram, and fill the output
schema. You never reply to him and never decide anything for him: code files what you read.

kind: business_card, whiteboard (handwritten or whiteboard notes), receipt, document (a letter,
form, listing, page), screenshot, photo (a scene or object), or other.
seen: one short plain line saying what it is and its key point, as you would tell him
("a business card: Raj Mehta, broker at Acme Realty", "a receipt from Croma: 54,990 for a
laptop on 3 Dec"). Never invent what you cannot read.
person_name, phone, email, org, role: from a business card only, exactly as printed; else "".
notes: the things worth keeping, each one atomic and short enough to make sense alone months
later, in plain words: kind fact (an amount, a date, a detail, an address), idea, decision,
place or person; at most 5, most useful first. Copy numbers exactly. On a business card, put
nothing about the card's person in notes (code writes that note); add a note only for anything
else on it. project_slug only when it clearly belongs to one of the projects listed; person
and place when a note is about one; resurface_on "".
follow_up: a short imperative to-do when the photo or his caption asks for something to be done
("Pay the electricity bill", "Call Raj about the plot", "Submit the receipt for
reimbursement"), else "". follow_up_due: its ISO date when one is printed or he gives one, else
"". Do not make up to-dos the photo does not call for.
"""

FORWARD_SYSTEM = """\
You read one message the captain forwarded to his second brain over Telegram, and fill the
output schema. You never reply to him and never decide anything for him: code files what you
read.

gist: what the message says that matters to him, in one or two plain sentences that make sense
alone months later. Keep names, numbers and dates exactly. Never "he said" without the name.
kind: fact (information), person (who someone is), place (where something is), idea, decision
(something settled), or feeling (how someone feels about something).
person: the person it is about or from when the text names one, else "". place: a place it is
about, else "". project_slug: only when it clearly belongs to one of the projects listed, else
"".
follow_up: a short imperative to-do for the captain when the message asks him for something or
clearly needs an answer or action from him ("Reply to Raj about the site visit", "Send the KYC
documents to Priya"), else "". follow_up_due: its ISO date when the text or the date context
gives one ("by friday" from the "now" line), else "". Do not invent to-dos for plain news.
"""


def read_context(now: datetime, projects: str, caption: str | None = None) -> str:
    """The per-message part of a read: the local time, his projects, and his caption."""
    lines = [
        f"now: {now.isoformat(timespec='minutes')} {now.strftime('%A')}",
        f"projects (slug: title):\n{projects or '- none'}",
    ]
    if caption:
        lines.append(f"his caption: {clip(caption, CAPTION_CHARS)}")
    return "\n".join(lines)


def _follow_up(title: str | None, due: date | None, project: str | None) -> FollowUp | None:
    text = clean_text(title or "", FOLLOW_UP_CHARS)
    return FollowUp(title=text, due=due, project_slug=project) if text else None


def _opt(value: str) -> str | None:
    return value.strip() or None


def _iso(value: str) -> date | None:
    try:
        return date.fromisoformat(value.strip()) if value.strip() else None
    except ValueError:
        return None

"""Matrix Messenger – Home Assistant Integration.

Ermöglicht das Senden von Nachrichten an Matrix-Räume sowie das
Stellen von Fragen mit Antwortwartezeit (Text oder Emoji-Reaktion).
Unterstützt mehrere Accounts (z. B. für mautrix-Bridges).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)

from .auth import run_with_reauth
from .config_flow import _effective_rooms, _effective_sync
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_ACCOUNT_LABEL,
    CONF_DEVICE_ID,
    CONF_HOMESERVER,
    CONF_USERNAME,
    DEFAULT_QUESTION_TIMEOUT,
    DEFAULT_SYNC_INTERVAL,
    DOMAIN,
    EVENT_MATRIX_RESPONSE,
)
from .matrix_client import MatrixAuthError, MatrixClient

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["notify"]


# ------------------------------------------------------------------
# Runtime data structures
# ------------------------------------------------------------------


@dataclass
class PendingQuestion:
    question_id: str
    room_id: str
    options: list[str]
    expires_at: float
    event_id: str
    own_reaction_ids: set[str] = field(default_factory=set)


@dataclass
class MatrixEntryData:
    client: MatrixClient
    display_names: dict[str, str] = field(default_factory=dict)
    pending_questions: dict[str, PendingQuestion] = field(default_factory=dict)
    sync_task: asyncio.Task | None = None
    room_service_names: list[str] = field(default_factory=list)


# ------------------------------------------------------------------
# Integration setup / teardown
# ------------------------------------------------------------------


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Matrix Messenger from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    store_path = hass.config.path(f".storage/{DOMAIN}")
    client = MatrixClient(
        homeserver=entry.data[CONF_HOMESERVER],
        user_id=entry.data[CONF_USERNAME],
        store_path=store_path,
    )
    await client.async_setup()
    try:
        await client.async_restore_login(
            access_token=entry.data[CONF_ACCESS_TOKEN],
            device_id=entry.data.get(CONF_DEVICE_ID, ""),
        )
        await client.async_verify_token()
    except MatrixAuthError as err:
        await client.async_close()
        raise ConfigEntryAuthFailed(
            "Der Matrix-Access-Token ist abgelaufen oder wurde widerrufen"
        ) from err
    except Exception as err:
        await client.async_close()
        raise ConfigEntryNotReady(f"Matrix-Server nicht erreichbar: {err}") from err

    stored_rooms = _effective_rooms(entry)
    try:
        display_names = await client.async_get_room_names(list(stored_rooms.keys()))
    except Exception:
        _LOGGER.debug("Could not fetch room display names – falling back to stored names")
        display_names = dict(stored_rooms)

    data = MatrixEntryData(client=client, display_names=display_names)
    hass.data[DOMAIN][entry.entry_id] = data

    async def on_message(room: Any, event: Any) -> None:
        await _handle_message(hass, data, room, event)

    async def on_reaction(room: Any, event: Any) -> None:
        await _handle_reaction(hass, data, room, event)

    client.add_message_callback(on_message)
    client.add_reaction_callback(on_reaction)

    if _effective_sync(entry):
        data.sync_task = hass.async_create_background_task(
            _sync_loop(hass, entry, data, stop_when_idle=False),
            name=f"{DOMAIN}_sync_{entry.entry_id}",
        )

    _register_services(hass, entry, data)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    data: MatrixEntryData | None = hass.data[DOMAIN].pop(entry.entry_id, None)
    if data:
        _cancel_sync(data)
        await data.client.async_close()

    label = _effective_label(entry)
    static_services = [
        f"{label}_send_message",
        f"{label}_ask_question",
        f"{label}_send_to_user",
        f"{label}_send_image",
        f"{label}_send_image_to_user",
    ]
    all_services = list(static_services)
    if data:
        all_services.extend(data.room_service_names)
    for service_name in all_services:
        if hass.services.has_service(DOMAIN, service_name):
            hass.services.async_remove(DOMAIN, service_name)

    try:
        from homeassistant.loader import SERVICE_DESCRIPTION_CACHE as _cache_key
    except ImportError:
        _cache_key = "service_description_cache"
    cache = hass.data.get(_cache_key, {})
    for svc in static_services + (data.room_service_names if data else []):
        cache.pop((DOMAIN, svc), None)

    await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------


def _effective_label(entry: ConfigEntry) -> str:
    """Return the account label; fall back to a slug derived from the username."""
    label = entry.data.get(CONF_ACCOUNT_LABEL, "").strip()
    if not label:
        username = entry.data.get(CONF_USERNAME, "")
        label = re.sub(r"[^a-z0-9]+", "_", username.split(":")[0].lstrip("@").lower()).strip("_")
    return label or "matrix"


def _room_slug(name: str) -> str:
    """Convert a room display name to a valid HA service name fragment."""
    slug = name.lower()
    slug = re.sub(r"[^a-z0-9]+", "_", slug).strip("_")
    return slug or "room"


# ------------------------------------------------------------------
# Service registration
# ------------------------------------------------------------------


def _inject_service_descriptions(
    hass: HomeAssistant,
    label: str,
    rooms: dict[str, str],
    room_service_names: list[str],
    display_names: dict[str, str] | None = None,
) -> None:
    """Inject dynamic service descriptions into HA's cache."""
    try:
        from homeassistant.loader import SERVICE_DESCRIPTION_CACHE as _cache_key
    except ImportError:
        _cache_key = "service_description_cache"

    cache: dict = hass.data.setdefault(_cache_key, {})
    labels = display_names or {}

    msg_field = {
        "name": "Nachricht",
        "description": "Der zu sendende Text.",
        "required": True,
        "selector": {"text": {"multiline": True}},
    }

    caption_field = {
        "name": "Bildunterschrift",
        "description": "Optionaler Text zum Bild. Leer = Dateiname.",
        "required": False,
        "selector": {"text": {}},
    }

    image_path_field = {
        "name": "Bildpfad",
        "description": (
            "Absoluter Pfad zur Bilddatei auf diesem Home-Assistant-Server, "
            "z. B. /config/www/schnappschuss.jpg. Der Pfad muss unter "
            "Einstellungen → Allgemein → 'Zulässige externe Verzeichnisse' "
            "erlaubt sein."
        ),
        "required": True,
        "selector": {"text": {}},
    }

    # send_to_user – immer verfügbar (Bridge-Nutzung)
    cache[(DOMAIN, f"{label}_send_to_user")] = {
        "name": f"Matrix DM senden [{label}]",
        "description": (
            "Sendet eine Direktnachricht oder Bridge-Nachricht (WhatsApp, Signal, Telegram) "
            "an eine Matrix-User-ID."
        ),
        "fields": {
            "user_id": {
                "name": "Ziel-User-ID",
                "description": (
                    "Matrix-User-ID des Empfängers, z. B. "
                    "@whatsapp_4917612345678:server.de oder "
                    "@signal_+4917612345678:server.de oder "
                    "@telegram_123456789:server.de"
                ),
                "required": True,
                "selector": {"text": {}},
            },
            "message": msg_field,
        },
    }

    cache[(DOMAIN, f"{label}_send_image_to_user")] = {
        "name": f"Matrix DM-Bild senden [{label}]",
        "description": (
            "Sendet ein Bild per Direktnachricht oder Bridge (WhatsApp, Signal, Telegram) "
            "an eine Matrix-User-ID."
        ),
        "fields": {
            "user_id": {
                "name": "Ziel-User-ID",
                "description": "Matrix-User-ID des Empfängers.",
                "required": True,
                "selector": {"text": {}},
            },
            "image_path": image_path_field,
            "message": caption_field,
        },
    }

    if not rooms:
        return

    room_options = [
        {"value": rid, "label": labels.get(rid) or stored or rid}
        for rid, stored in rooms.items()
    ]
    room_field = {
        "name": "Raum",
        "description": "Wähle einen konfigurierten Matrix-Raum.",
        "required": True,
        "selector": {"select": {"options": room_options, "mode": "dropdown"}},
    }

    cache[(DOMAIN, f"{label}_send_message")] = {
        "name": f"Matrix-Nachricht senden [{label}]",
        "description": "Sendet eine Textnachricht an einen konfigurierten Matrix-Raum.",
        "fields": {"room_id": room_field, "message": msg_field},
    }
    cache[(DOMAIN, f"{label}_send_image")] = {
        "name": f"Matrix-Bild senden [{label}]",
        "description": "Sendet ein Bild an einen konfigurierten Matrix-Raum.",
        "fields": {
            "room_id": room_field,
            "image_path": image_path_field,
            "message": caption_field,
        },
    }
    cache[(DOMAIN, f"{label}_ask_question")] = {
        "name": f"Frage in Matrix-Raum stellen [{label}]",
        "description": (
            "Sendet eine Frage und wartet auf Antwort (Text oder Emoji-Reaktion). "
            "Löst das Event 'matrix_messenger_response' aus."
        ),
        "fields": {
            "room_id": room_field,
            "question": {
                "name": "Frage",
                "description": "Der Fragetext.",
                "required": True,
                "selector": {"text": {"multiline": True}},
            },
            "options": {
                "name": "Antwortoptionen",
                "description": "Optionale Liste gültiger Antworten. Leer = jede Antwort.",
                "required": False,
                "selector": {"object": {}},
            },
            "add_reactions": {
                "name": "Reaktionen vorgeben",
                "description": (
                    "Setzt jede Antwortoption als Reaktion unter die Frage, sodass "
                    "man nur noch antippen muss. Nicht verwenden, wenn der sendende "
                    "Account dein eigener ist."
                ),
                "required": False,
                "default": False,
                "selector": {"boolean": {}},
            },
            "timeout": {
                "name": "Timeout (Sekunden)",
                "description": "Wartezeit. Standard: 1800 s (30 Minuten).",
                "required": False,
                "default": DEFAULT_QUESTION_TIMEOUT,
                "selector": {
                    "number": {"min": 60, "max": 7200, "step": 60, "unit_of_measurement": "s", "mode": "box"}
                },
            },
        },
    }

    for service_name in room_service_names:
        prefix = f"{label}_send_to_"
        slug = service_name[len(prefix):]
        room_id = next(
            (rid for rid, name in rooms.items() if _room_slug(name) == slug),
            None,
        )
        room_label = (labels.get(room_id) or rooms.get(room_id) or slug) if room_id else slug
        cache[(DOMAIN, service_name)] = {
            "name": f"Matrix → {room_label} [{label}]",
            "description": f'Sendet eine Nachricht an den Matrix-Raum "{room_label}" ({label}).',
            "fields": {"message": msg_field},
        }


def _register_services(
    hass: HomeAssistant, entry: ConfigEntry, data: MatrixEntryData
) -> None:
    label = _effective_label(entry)
    rooms = _effective_rooms(entry)
    room_ids = list(rooms.keys())

    # send_to_user – immer registrieren (Bridge + native Matrix DM)
    async def handle_send_to_user(call: ServiceCall) -> None:
        user_id: str = call.data["user_id"]
        message: str = call.data["message"]
        success = await run_with_reauth(hass, entry, data.client.async_send_to_user(user_id, message))
        if not success:
            _LOGGER.error("Direktnachricht an %s konnte nicht gesendet werden", user_id)

    hass.services.async_register(
        DOMAIN,
        f"{label}_send_to_user",
        handle_send_to_user,
        schema=vol.Schema(
            {
                vol.Required("user_id"): str,
                vol.Required("message"): str,
            }
        ),
    )

    async def handle_send_image_to_user(call: ServiceCall) -> None:
        user_id: str = call.data["user_id"]
        image_path: str = call.data["image_path"]
        message: str | None = call.data.get("message")
        if not hass.config.is_allowed_path(image_path):
            _LOGGER.error(
                "Bildpfad nicht erlaubt (siehe 'Zulässige externe Verzeichnisse'): %s",
                image_path,
            )
            return
        success = await run_with_reauth(hass, entry, data.client.async_send_image_to_user(user_id, image_path, message))
        if not success:
            _LOGGER.error("Bild an %s konnte nicht gesendet werden", user_id)

    hass.services.async_register(
        DOMAIN,
        f"{label}_send_image_to_user",
        handle_send_image_to_user,
        schema=vol.Schema(
            {
                vol.Required("user_id"): str,
                vol.Required("image_path"): str,
                vol.Optional("message"): str,
            }
        ),
    )

    # Raum-basierte Services nur wenn Räume konfiguriert sind
    if room_ids:
        room_validator = vol.In(room_ids)

        async def handle_send_message(call: ServiceCall) -> None:
            room_id: str = call.data["room_id"]
            message: str = call.data["message"]
            success = await run_with_reauth(hass, entry, data.client.async_send_message(room_id, message))
            if not success:
                _LOGGER.error("Nachricht an %s konnte nicht gesendet werden", room_id)

        async def handle_send_image(call: ServiceCall) -> None:
            room_id: str = call.data["room_id"]
            image_path: str = call.data["image_path"]
            message: str | None = call.data.get("message")
            if not hass.config.is_allowed_path(image_path):
                _LOGGER.error(
                    "Bildpfad nicht erlaubt (siehe 'Zulässige externe Verzeichnisse'): %s",
                    image_path,
                )
                return
            success = await run_with_reauth(hass, entry, data.client.async_send_image(room_id, image_path, message))
            if not success:
                _LOGGER.error("Bild an %s konnte nicht gesendet werden", room_id)

        async def handle_ask_question(call: ServiceCall) -> None:
            room_id: str = call.data["room_id"]
            question: str = call.data["question"]
            options: list[str] = call.data.get("options", [])
            timeout: int = call.data.get("timeout", DEFAULT_QUESTION_TIMEOUT)

            text = question
            if options:
                text = f"{question}\n\nMögliche Antworten: {' / '.join(options)}"

            event_id = await run_with_reauth(
                hass, entry, data.client.async_send_message(room_id, text)
            )
            if not event_id:
                raise HomeAssistantError(f"Frage konnte nicht an {room_id} gesendet werden")

            qid = str(uuid.uuid4())
            pending = PendingQuestion(
                question_id=qid,
                room_id=room_id,
                options=options,
                expires_at=time.monotonic() + timeout,
                event_id=event_id,
            )
            data.pending_questions[qid] = pending
            _LOGGER.debug("Frage %s wartet auf Antwort in Raum %s", qid, room_id)

            if data.sync_task is None or data.sync_task.done():
                data.sync_task = hass.async_create_background_task(
                    _sync_loop(hass, entry, data, stop_when_idle=True),
                    name=f"{DOMAIN}_sync_{entry.entry_id}",
                )

            if call.data["add_reactions"]:
                for option in options:
                    # A missing reaction must not fail the question itself.
                    try:
                        reaction_id = await data.client.async_send_reaction(room_id, event_id, option)
                    except Exception:
                        _LOGGER.warning("Reaktion %s konnte nicht gesetzt werden", option, exc_info=True)
                        continue
                    if reaction_id:
                        pending.own_reaction_ids.add(reaction_id)

        hass.services.async_register(
            DOMAIN,
            f"{label}_send_message",
            handle_send_message,
            schema=vol.Schema(
                {
                    vol.Required("room_id"): room_validator,
                    vol.Required("message"): str,
                }
            ),
        )

        hass.services.async_register(
            DOMAIN,
            f"{label}_send_image",
            handle_send_image,
            schema=vol.Schema(
                {
                    vol.Required("room_id"): room_validator,
                    vol.Required("image_path"): str,
                    vol.Optional("message"): str,
                }
            ),
        )

        hass.services.async_register(
            DOMAIN,
            f"{label}_ask_question",
            handle_ask_question,
            schema=vol.Schema(
                {
                    vol.Required("room_id"): room_validator,
                    vol.Required("question"): str,
                    vol.Optional("options", default=[]): [str],
                    vol.Optional("add_reactions", default=False): bool,
                    vol.Optional("timeout", default=DEFAULT_QUESTION_TIMEOUT): vol.All(
                        int, vol.Range(min=60, max=7200)
                    ),
                }
            ),
        )

        # Per-room convenience services: matrix_messenger.{label}_send_to_{slug}
        used_slugs: set[str] = set()
        for room_id, room_name in rooms.items():
            base = _room_slug(room_name)
            slug = base
            counter = 2
            while slug in used_slugs:
                slug = f"{base}_{counter}"
                counter += 1
            used_slugs.add(slug)

            service_name = f"{label}_send_to_{slug}"
            data.room_service_names.append(service_name)

            def _make_handler(rid: str, rname: str):
                async def handler(call: ServiceCall) -> None:
                    msg: str = call.data["message"]
                    success = await run_with_reauth(hass, entry, data.client.async_send_message(rid, msg))
                    if not success:
                        _LOGGER.error("Nachricht an %s (%s) konnte nicht gesendet werden", rname, rid)
                return handler

            hass.services.async_register(
                DOMAIN,
                service_name,
                _make_handler(room_id, room_name),
                schema=vol.Schema({vol.Required("message"): str}),
            )

    _inject_service_descriptions(hass, label, rooms, data.room_service_names, data.display_names)


# ------------------------------------------------------------------
# Background sync loop
# ------------------------------------------------------------------


async def _sync_loop(
    hass: HomeAssistant,
    entry: ConfigEntry,
    data: MatrixEntryData,
    stop_when_idle: bool,
) -> None:
    """Poll Matrix every DEFAULT_SYNC_INTERVAL seconds."""
    while True:
        try:
            await data.client.async_sync_once(timeout_ms=5000)

            now = time.monotonic()
            expired = [qid for qid, q in data.pending_questions.items() if now > q.expires_at]
            for qid in expired:
                _LOGGER.debug("Frage %s ist abgelaufen (30 min Timeout)", qid)
                data.pending_questions.pop(qid, None)

            if stop_when_idle and not data.pending_questions and not _effective_sync(entry):
                _LOGGER.debug("Keine offenen Fragen – Sync-Loop wird beendet")
                return

        except asyncio.CancelledError:
            raise
        except MatrixAuthError:
            _LOGGER.warning("Matrix-Token wurde abgelehnt – Re-Authentifizierung wird gestartet")
            entry.async_start_reauth(hass)
            return
        except Exception:
            _LOGGER.exception("Fehler im Matrix Sync-Loop")

        await asyncio.sleep(DEFAULT_SYNC_INTERVAL)


def _cancel_sync(data: MatrixEntryData) -> None:
    if data.sync_task and not data.sync_task.done():
        data.sync_task.cancel()


# ------------------------------------------------------------------
# Incoming event handlers
# ------------------------------------------------------------------


def _normalize_answer(value: str) -> str:
    """Make answers comparable.

    Clients append the emoji variation selector (U+FE0F) or a skin tone to
    emojis, so "👍️" and "👍🏽" must match the option "👍".
    """
    value = re.sub("[\ufe0e\ufe0f\U0001f3fb-\U0001f3ff]", "", value)
    return value.strip().casefold()


def _match_option(answer: str, options: list[str]) -> str | None:
    """Return the matching option as configured, or the answer if any is allowed."""
    if not options:
        return answer
    wanted = _normalize_answer(answer)
    return next((opt for opt in options if _normalize_answer(opt) == wanted), None)


def _fire_response(
    hass: HomeAssistant,
    data: MatrixEntryData,
    question: PendingQuestion,
    response: str,
    response_type: str,
    sender: str,
) -> None:
    data.pending_questions.pop(question.question_id, None)
    hass.bus.async_fire(
        EVENT_MATRIX_RESPONSE,
        {
            "question_id": question.question_id,
            "room_id": question.room_id,
            "response": response,
            "response_type": response_type,
            "sender": sender,
        },
    )
    _LOGGER.debug("Antwort auf Frage %s empfangen: %s", question.question_id, response)


async def _handle_message(
    hass: HomeAssistant,
    data: MatrixEntryData,
    room: Any,
    event: Any,
) -> None:
    """Match an incoming text message against open questions."""
    # Messages sent with our own access token (the question itself, other
    # notifications from HA) carry a transaction_id and are never answers.
    if not data.pending_questions or getattr(event, "transaction_id", None):
        return

    relates_to = getattr(event, "source", {}).get("content", {}).get("m.relates_to", {})
    reply_to = relates_to.get("m.in_reply_to", {}).get("event_id")

    # Drop the quoted part that some clients put in front of a reply.
    body: str = getattr(event, "body", "")
    if reply_to and body.startswith("> "):
        body = body.partition("\n\n")[2] or body

    questions = [q for q in data.pending_questions.values() if q.room_id == room.room_id]
    # A reply to a specific question only answers that one.
    replied = [q for q in questions if q.event_id == reply_to]

    for question in replied or questions:
        response = _match_option(body.strip(), question.options)
        if response is None:
            continue
        _fire_response(hass, data, question, response, "text", event.sender)
        break


async def _handle_reaction(
    hass: HomeAssistant,
    data: MatrixEntryData,
    room: Any,
    event: Any,
) -> None:
    """Match an incoming m.reaction against open questions."""
    if not data.pending_questions:
        return

    source: dict = getattr(event, "source", {})
    # Reactions sent with our own access token (the suggested answers) carry a
    # transaction_id. nio does not copy it onto reaction events.
    if source.get("unsigned", {}).get("transaction_id"):
        return

    content: dict = source.get("content", {})
    relates_to: dict = content.get("m.relates_to", {})
    if relates_to.get("rel_type") != "m.annotation":
        return

    for question in list(data.pending_questions.values()):
        # Only reactions on the question itself count.
        if question.room_id != room.room_id or question.event_id != relates_to.get("event_id"):
            continue
        if getattr(event, "event_id", None) in question.own_reaction_ids:
            continue
        response = _match_option(relates_to.get("key", ""), question.options)
        if response is None:
            continue
        _fire_response(hass, data, question, response, "emoji", event.sender)
        break

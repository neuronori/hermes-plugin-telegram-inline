"""Telegram inline-query mode for Hermes.

Type ``@yourbot <question>`` in any Telegram chat, tap the card that pops up,
and Hermes answers in-place.

Why two phases? Telegram's Bot API demands an ``answerInlineQuery`` response
within ~10 seconds of the ``inline_query`` update, and the agent rarely
finishes that fast. So:

* Phase 1 (``inline_query``)        -> return ONE instant placeholder card.
* Phase 2 (``chosen_inline_result``) -> the card was tapped; the placeholder
  text is now sitting in the chat. Run the agent, then ``editMessageText``
  the real answer over the placeholder.

The card MUST carry a ``reply_markup`` — Telegram only sends a
``chosen_inline_result`` with an ``inline_message_id`` (the handle we need to
edit the message later) when the result has inline keyboard markup. Without it
phase 2 never fires. This is the single most common reason a naive inline
implementation silently does nothing.

Implementation: this plugin monkey-patches the live ``TelegramAdapter`` rather
than shipping a second adapter — two pollers on one bot token would collide
with Telegram 409 ("terminated by other getUpdates request"). It hooks the
adapter's ``connect`` so the inline handlers are (re)registered on every
connect/reconnect, on the same ``Application`` instance.

Auth is fail-closed: it reuses the adapter's own
``_is_callback_user_authorized`` (runner auth -> ``TELEGRAM_ALLOWED_USERS`` ->
deny). Inline queries arrive from ANY user in ANY chat, so an unguarded
implementation lets strangers drive your agent on your dime.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid

logger = logging.getLogger(__name__)

# Telegram caps inline-result article text; the placeholder is tiny anyway.
_PLACEHOLDER = "\u23f3 Hermes is thinking\u2026"

# Icon shown on the inline result card ("Ask Hermes"). Telegram requires a
# public HTTPS URL to an image here; emoji are not allowed in thumbnails.
_INLINE_ICON_URL = (
    "https://raw.githubusercontent.com/neuronori/neuronori/"
    "refs/heads/master/img-2026-06-09-11-30-20.png"
)
# Guard against the same chosen_inline_result being processed twice (Telegram
# can redeliver). Maps inline_message_id -> monotonic timestamp.
_SEEN: dict[str, float] = {}
_SEEN_TTL = 300.0


def _prune_seen(now: float) -> None:
    stale = [k for k, ts in _SEEN.items() if now - ts > _SEEN_TTL]
    for k in stale:
        _SEEN.pop(k, None)


def _resolve_adapter_classes():
    """Return EVERY distinct TelegramAdapter class object currently loaded.

    The telegram adapter source file gets imported under TWO different module
    names that map to the same file but produce two DISTINCT class objects:

      * ``plugins.platforms.telegram.adapter``        (direct import path)
      * ``hermes_plugins.telegram_platform.adapter``  (plugin-loader synthetic)

    The gateway instantiates ONE of them (the synthetic plugin-loader copy),
    but which copy is "live" depends on import timing during startup. Earlier
    versions of this plugin tried to guess the single live copy by scanning
    sys.modules and returning the FIRST match -- and lost the coin flip: at
    plugin-discovery time the orphan ``plugins.platforms.telegram.adapter``
    copy is already in sys.modules, so we patched that orphan while the gateway
    went on to instantiate the unpatched synthetic copy. Patch sat on the
    wrong class object -> silent no-op -> inline mode never armed.

    The fix is to stop guessing: collect ALL distinct class objects and patch
    every one of them. The per-class ``_inline_patched`` guard makes patching
    each copy idempotent, and patching a copy the gateway never instantiates is
    harmless. Whichever copy turns out to be live is now guaranteed patched.
    """
    import sys

    seen_ids: set[int] = set()
    classes: list = []

    # 1. Scan already-loaded modules for every telegram adapter class.
    for name, mod in list(sys.modules.items()):
        if mod is None:
            continue
        if not name.endswith(".adapter"):
            continue
        # match both hermes_plugins.telegram_platform.adapter and
        # plugins.platforms.telegram.adapter
        if "telegram" not in name:
            continue
        cls = getattr(mod, "TelegramAdapter", None)
        if cls is not None and id(cls) not in seen_ids:
            seen_ids.add(id(cls))
            classes.append(cls)
            logger.info("telegram-inline: found TelegramAdapter in %s", name)

    # 2. Also force-import both known module paths so a copy that has not been
    #    imported YET (we ran before it) is still patched ahead of time. The
    #    per-class guard keeps this idempotent against the copies found above.
    for modpath in (
        "hermes_plugins.telegram_platform.adapter",
        "plugins.platforms.telegram.adapter",
    ):
        try:
            mod = __import__(modpath, fromlist=["TelegramAdapter"])
            cls = getattr(mod, "TelegramAdapter", None)
            if cls is not None and id(cls) not in seen_ids:
                seen_ids.add(id(cls))
                classes.append(cls)
                logger.info("telegram-inline: imported TelegramAdapter from %s", modpath)
        except Exception:
            continue

    return classes


def _patch_adapter_class(TelegramAdapter) -> bool:
    """Patch one TelegramAdapter class' ``connect`` to install inline handlers.

    Idempotent per class via the ``_inline_patched`` marker. Returns True if a
    fresh patch was applied, False if already patched.
    """
    if getattr(TelegramAdapter, "_inline_patched", False):
        return False

    _orig_connect = TelegramAdapter.connect

    async def _patched_connect(self, *args, **kwargs):
        ok = await _orig_connect(self, *args, **kwargs)
        try:
            _install_inline_handlers(self)
        except Exception:
            logger.exception("telegram-inline: failed to install inline handlers")
        return ok

    TelegramAdapter.connect = _patched_connect
    TelegramAdapter._inline_patched = True
    return True


def register(ctx) -> None:
    """Patch EVERY loaded TelegramAdapter copy to add inline-query handling.

    Called once by the plugin loader when this plugin is in ``plugins.enabled``.
    Patches all distinct class objects rather than guessing the single live one
    -- see ``_resolve_adapter_classes`` for why guessing loses.
    """
    classes = _resolve_adapter_classes()
    if not classes:
        logger.warning(
            "telegram-inline: TelegramAdapter unavailable, plugin inert "
            "(no telegram adapter module loaded)"
        )
        return

    patched = sum(1 for cls in classes if _patch_adapter_class(cls))
    logger.info(
        "telegram-inline: TelegramAdapter.connect patched for inline-query mode "
        "(%d class copy/copies patched, %d total found)",
        patched,
        len(classes),
    )


def _install_inline_handlers(adapter) -> None:
    """Register InlineQueryHandler + ChosenInlineResultHandler on the live app."""
    app = getattr(adapter, "_app", None)
    if app is None:
        logger.warning("telegram-inline: adapter has no _app, skipping")
        return
    if getattr(adapter, "_inline_handlers_added", False):
        return

    from telegram import (
        InlineQueryResultArticle,
        InputTextMessageContent,
        InlineKeyboardButton,
        InlineKeyboardMarkup,
    )
    from telegram.ext import InlineQueryHandler, ChosenInlineResultHandler

    async def _on_inline_query(update, context):
        """Phase 1: instant placeholder card."""
        iq = update.inline_query
        if iq is None:
            return
        query = (iq.query or "").strip()
        user = iq.from_user
        user_id = str(user.id) if user else ""

        # Fail-closed auth — same path as inline-button callbacks.
        if not adapter._is_callback_user_authorized(
            user_id,
            user_name=(user.username or user.full_name) if user else None,
        ):
            # Offer nothing + a "not authorized" hint button in the results bar.
            try:
                await iq.answer(
                    results=[],
                    cache_time=1,
                    is_personal=True,
                    button=None,
                )
            except Exception:
                logger.debug("telegram-inline: unauth answer failed", exc_info=True)
            return

        if not query:
            # Empty query: prompt the user to type something, don't offer a card.
            try:
                await iq.answer(results=[], cache_time=1, is_personal=True)
            except Exception:
                logger.debug("telegram-inline: empty-query answer failed", exc_info=True)
            return

        result = InlineQueryResultArticle(
            id=uuid.uuid4().hex,
            title="Ask Hermes",
            description=query,
            thumbnail_url=_INLINE_ICON_URL,
            input_message_content=InputTextMessageContent(
                message_text=f"\U0001f5e8 {query}\n\n{_PLACEHOLDER}",
            ),
            # reply_markup is REQUIRED so Telegram returns an inline_message_id
            # in chosen_inline_result. Without it phase 2 never runs.
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton(_PLACEHOLDER, callback_data="hermes_inline_noop")]]
            ),
        )
        try:
            await iq.answer(
                results=[result],
                cache_time=1,        # near-zero: answers are query-specific
                is_personal=True,    # never share cached results across users
            )
        except Exception:
            logger.debug("telegram-inline: answer failed", exc_info=True)

    async def _on_chosen_inline_result(update, context):
        """Phase 2: run the agent, edit the placeholder in-place."""
        chosen = update.chosen_inline_result
        if chosen is None:
            return
        inline_message_id = chosen.inline_message_id
        if not inline_message_id:
            # No markup on the card, or @bot results disabled — nothing to edit.
            logger.debug("telegram-inline: chosen result without inline_message_id")
            return

        now = time.monotonic()
        _prune_seen(now)
        if inline_message_id in _SEEN:
            return
        _SEEN[inline_message_id] = now

        query = (chosen.query or "").strip()
        user = chosen.from_user
        user_id = str(user.id) if user else ""
        if not query:
            return

        # Re-check auth (defense in depth; phase 1 already gated).
        if not adapter._is_callback_user_authorized(
            user_id,
            user_name=(user.username or user.full_name) if user else None,
        ):
            return

        answer = await _run_agent(adapter, query, user, inline_message_id)
        await _edit_inline(adapter, inline_message_id, answer)

    app.add_handler(InlineQueryHandler(_on_inline_query))
    app.add_handler(ChosenInlineResultHandler(_on_chosen_inline_result))
    adapter._inline_handlers_added = True
    logger.info("telegram-inline: handlers registered on live Application")


async def _run_agent(adapter, query: str, user, inline_message_id: str) -> str:
    """Drive the agent through the adapter's normal message handler."""
    handler = getattr(adapter, "_message_handler", None)
    if handler is None:
        return "Hermes is not connected to an agent runner."

    from gateway.platforms.base import MessageEvent, MessageType

    user_id = str(user.id) if user else "inline"
    user_name = (user.username or user.full_name) if user else None

    # Inline queries have no chat; key the session to the user (DM-like).
    # IMPORTANT: a bare dm source keyed on user_id collides BYTE-FOR-BYTE with
    # the user's normal private chat with the bot (build_session_key ->
    # "agent:main:telegram:dm:<user_id>"), so inline questions would bleed into
    # the main DM history and drag its whole context. A distinct thread_id
    # forces an isolated, throwaway session key
    # ("agent:main:telegram:dm:<user_id>:inline") so each inline ask is a clean
    # one-off, separate from the main conversation.
    source = adapter.build_source(
        chat_id=user_id,
        chat_name=user_name,
        chat_type="dm",
        user_id=user_id,
        user_name=user_name,
        thread_id="inline",
    )
    event = MessageEvent(
        text=query,
        message_type=MessageType.TEXT,
        source=source,
    )

    try:
        response = await handler(event)
        text, _ttl = adapter._unwrap_ephemeral(response)
        return (text or "").strip() or "(no response)"
    except Exception:
        logger.exception("telegram-inline: agent run failed")
        return "\u26a0\ufe0f Hermes hit an error answering that."


async def _try_edit_inline_rich(adapter, inline_message_id: str, text: str) -> bool:
    """Edit the inline placeholder as a Bot API 10.1 Rich Message.

    The main-chat send path renders tables / task lists / <details> / math by
    calling ``sendRichMessage`` / ``editMessageText`` with the ``rich_message``
    parameter. ``sendRichMessage`` only takes ``chat_id`` (no inline handle), so
    it can't touch an inline message -- but the docs confirm ``editMessageText``
    accepts ``inline_message_id`` AND ``rich_message`` together. We reuse the
    adapter's existing rich plumbing (payload builder, capability gate, limit
    pre-check, error classifier) so behaviour matches the main chat exactly.

    Returns True when the rich edit succeeded; False means "rich unavailable or
    rejected -- caller should fall back to the legacy MarkdownV2 edit".
    """
    # Capability + opt-in gates, identical to the main-chat rich path.
    if getattr(adapter, "_rich_send_disabled", False):
        return False
    if not getattr(adapter, "_rich_messages_enabled", False):
        return False
    supports = getattr(adapter, "_bot_supports_rich", None)
    if not callable(supports) or not supports():
        return False
    fits = getattr(adapter, "_content_fits_rich_limits", None)
    if callable(fits) and not fits(text):
        return False
    build_payload = getattr(adapter, "_rich_message_payload", None)
    if not callable(build_payload):
        return False

    bot = getattr(adapter, "_bot", None) or getattr(adapter, "_app", None).bot
    payload = {
        "inline_message_id": inline_message_id,
        "rich_message": build_payload(text),
    }
    if getattr(adapter, "_disable_link_previews", False):
        payload["link_preview_options"] = {"is_disabled": True}
    try:
        # Raw Bot API call: PTB doesn't fully model the 10.1 response shape, so
        # don't request return_type -- a post-edit parse error must not be read
        # as a failed edit. Mirrors adapter._try_edit_rich.
        await bot.do_api_request("editMessageText", api_kwargs=payload)
        return True
    except Exception as exc:
        # "Not modified" == identical content already rendered: a success no-op.
        if "not modified" in str(exc).lower():
            return True
        # Latch rich off for good only on a true capability error (old PTB /
        # server without the endpoint), exactly like the main-chat path.
        is_cap = getattr(adapter, "_is_rich_capability_error", None)
        if callable(is_cap) and is_cap(exc):
            adapter._rich_send_disabled = True
        logger.debug(
            "telegram-inline: rich editMessageText rejected (%s) -- "
            "falling back to MarkdownV2",
            exc,
        )
        return False


async def _edit_inline(adapter, inline_message_id: str, text: str) -> None:
    """Finalize the inline answer over the placeholder.

    Order: (1) Bot API 10.1 Rich Message so tables/task lists/<details>/math
    render natively, same as the main chat; (2) the adapter's MarkdownV2
    formatting; (3) plain text. Each step falls through to the next on failure.
    """
    bot = getattr(adapter, "_bot", None) or getattr(adapter, "_app", None).bot

    # 1. Rich path (no 4096 cap -- rich messages allow up to 32768 UTF-8 chars).
    try:
        if await _try_edit_inline_rich(adapter, inline_message_id, text):
            return
    except Exception:
        logger.debug("telegram-inline: rich edit raised, trying legacy", exc_info=True)

    # 2/3. Legacy MarkdownV2 then plain. These go through the 4096 char cap.
    legacy_text = text
    if len(legacy_text) > 4096:
        legacy_text = legacy_text[:4093] + "\u2026"

    fmt = None
    try:
        fmt = adapter.format_message(legacy_text)
    except Exception:
        fmt = None

    attempts = []
    if fmt and fmt != legacy_text:
        attempts.append((fmt, "MarkdownV2"))
    attempts.append((legacy_text, None))

    last_err = None
    for body, parse_mode in attempts:
        try:
            kwargs = {"inline_message_id": inline_message_id, "text": body}
            if parse_mode:
                kwargs["parse_mode"] = parse_mode
            await bot.edit_message_text(**kwargs)
            return
        except Exception as e:
            last_err = e
            await asyncio.sleep(0)  # yield, then retry plain
    logger.warning("telegram-inline: edit_message_text failed: %s", last_err)

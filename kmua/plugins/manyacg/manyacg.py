import asyncio
import html
import io
import random

import aiofiles
import httpx
import pyrogram
import pyrogram.errors
from pyrogram.client import Client as PyrogramClient

from kmua import common, database, i18n
from kmua.common.http import get_external_http_client, get_shared_http_client
from kmua.common.utils import GROUP_CHAT_TYPES
from kmua.config import app_config
from kmua.logger import logger
from kmua.services import aniobjcut
from kmua.services import manyacg as manyacg_service
from kmua.services.manyacg import (
    FetchedPicture,
    FetchedUgoira,
    FetchedVideo,
    manyacg_client,
)

from . import utils

httpx_client = httpx.AsyncClient(
    base_url=app_config.manyacg_api_url, timeout=30, headers={"User-Agent": "KMUA Bot"}
)

_URL_FETCH_RETRY_ERRORS = (
    pyrogram.errors.WebpageMediaEmpty,
    pyrogram.errors.WebpageCurlFailed,
    pyrogram.errors.PhotoInvalidDimensions,
)

_EXPECTED_SEND_RESTRICTIONS = (
    pyrogram.errors.TopicClosed,
    pyrogram.errors.ChatWriteForbidden,
    pyrogram.errors.ChatSendPlainForbidden,
    pyrogram.errors.ChatSendMediaForbidden,
)


@PyrogramClient.on_message(
    pyrogram.filters.regex(
        "|".join([r.pattern for r in manyacg_service.ARTWORK_ALL_REGEX])
    ),
    group=0,
)
async def parse_artwork(client: PyrogramClient, message: pyrogram.types.Message):
    if not app_config.manyacg_api_key or not manyacg_client:
        return
    chat = message.chat
    user = message.from_user or message.sender_chat
    if not user or not user.id:
        return
    if not chat or not chat.type or not chat.id:
        return
    if not message.matches or not message.text:
        return
    artwork_url = message.matches[0].group()
    if not artwork_url:
        return
    is_group = chat.type in GROUP_CHAT_TYPES
    if is_group:
        chat_config = await database.get_chat_config(chat.id)
        if not chat_config.parse_links_enabled or not chat_config.parse_artwork_enabled:
            return
        site = manyacg_service.match_artwork_site(artwork_url)
        if site and not chat_config.parse_sites_enabled.get(
            site, chat_config.parse_artwork_enabled
        ):
            return
        lang = chat_config.lang
    else:
        user_config = await database.get_user_config(user.id)
        lang = user_config.lang
    try:
        await message.reply_chat_action(pyrogram.enums.ChatAction.UPLOAD_PHOTO)
    except Exception:
        pass
    artwork_url = utils.normalize_artwork_url(artwork_url)
    try:
        resp = await manyacg_client.fetch_artwork(artwork_url)
    except Exception as e:
        logger.warning(
            f"manyacg: fetch_artwork request error for {artwork_url}: "
            f"{e.__class__.__name__}: {e}"
        )
        return
    if resp.status != 200:
        logger.warning(
            f"manyacg: fetch_artwork failed for {artwork_url}: "
            f"{resp.status} {resp.message}"
        )
        return
    artwork = resp.data
    if artwork is None:
        return
    try:
        medias: list[FetchedVideo | FetchedPicture] = []
        if artwork.pictures:
            pictures = sorted(artwork.pictures, key=lambda x: x.index)
            medias += pictures
        if artwork.videos and len(medias) < 10:
            videos = sorted(artwork.videos, key=lambda x: x.index)
            medias += videos
        if not medias:
            return
        caption = utils.build_artwork_caption(artwork, len(medias), lang)
        async with aiofiles.tempfile.TemporaryDirectory() as tmpdir:
            sem = asyncio.Semaphore(4)
            media_slice = medias[:10]

            async def _prep(idx: int, media: FetchedVideo | FetchedPicture):
                async with sem:
                    target_url = (
                        media.original
                        if isinstance(media, FetchedPicture)
                        else media.url
                    )
                    http_client = get_external_http_client(target_url)
                    return await utils.prepare_media(
                        http_client, media, tmpdir + f"/media_{idx}"
                    )

            prepared = await asyncio.gather(
                *(_prep(idx, media) for idx, media in enumerate(media_slice)),
                return_exceptions=True,
            )
            inputs = []
            sent_sources: list[FetchedVideo | FetchedPicture] = []
            for idx, (media, im) in enumerate(zip(media_slice, prepared)):
                if isinstance(im, BaseException):
                    logger.warning(
                        f"manyacg: media {idx} prepare failed for {artwork_url}: "
                        f"{im.__class__.__name__}: {im}"
                    )
                    continue
                item_caption = caption if not inputs else ""
                if isinstance(media, (FetchedVideo, FetchedUgoira)):
                    input_media = pyrogram.types.InputMediaVideo(
                        media=im,
                        caption=item_caption,
                        parse_mode=pyrogram.enums.ParseMode.HTML,
                        supports_streaming=True,
                        has_spoiler=artwork.r18,
                    )
                else:
                    input_media = pyrogram.types.InputMediaPhoto(
                        media=im,
                        caption=item_caption,
                        parse_mode=pyrogram.enums.ParseMode.HTML,
                        has_spoiler=artwork.r18,
                    )
                inputs.append(input_media)
                sent_sources.append(media)
            if not inputs:
                return
            try:
                msgs = await message.reply_media_group(inputs)
            except _URL_FETCH_RETRY_ERRORS as e:
                logger.warning(
                    f"manyacg: Telegram rejected media URL for {artwork_url}: "
                    f"{e.__class__.__name__}"
                )
                return
        for msg, m in zip(msgs, sent_sources):
            media_url = ""
            file_id = ""
            if isinstance(m, FetchedPicture):
                media_url = m.original
                file_id = msg.photo.file_id if msg.photo else ""
            elif isinstance(m, FetchedUgoira):
                media_url = m.data.original_zip
                file_id = msg.video.file_id if msg.video else ""
            elif isinstance(m, FetchedVideo):
                media_url = m.url
                file_id = msg.video.file_id if msg.video else ""
            if not media_url or not file_id:
                continue
            await common.memttlcache.set(
                f"artwork:media_file_id:{media_url}",
                file_id,
                ttl=app_config.cachettl_artwork_pic_file_id,
            )
    except _EXPECTED_SEND_RESTRICTIONS as e:
        logger.warning(
            f"manyacg: send skipped in chat {chat.id}: {e.__class__.__name__}"
        )
    except Exception as e:
        logger.error(f"parse_artwork error for {artwork_url}: {e.__class__.__name__}:{e}")


@PyrogramClient.on_message(pyrogram.filters.command("setu"), group=0)
async def setu_command(client: PyrogramClient, message: pyrogram.types.Message):
    if not manyacg_client:
        return
    chat = message.chat
    user = message.sender_chat or message.from_user
    if not user or not user.id:
        return
    if not chat or not chat.type or not chat.id:
        return
    if chat.type in GROUP_CHAT_TYPES:
        chat_config = await database.get_chat_config(chat.id)
        if not chat_config.setu_enabled:
            await message.reply(
                i18n.t("bot.msg.manyacg.chat_setu_disabled", locale=chat_config.lang)
            )
            return
        lang = chat_config.lang
    else:
        user_config = await database.get_user_config(user.id)
        lang = user_config.lang
    if await common.memttlcache.get(
        f"setu_cd:{user.id}",
        default=False,
    ):
        await message.reply(
            i18n.t("bot.msg.manyacg.setu_cd", locale=lang),
        )
        return
    await common.memttlcache.set(
        f"setu_cd:{user.id}",
        True,
        ttl=app_config.manyacg_setu_cd,
    )
    try:
        try:
            resp = await manyacg_client.random_artwork(limit=1, r18=2)
        except httpx.TimeoutException:
            resp = await manyacg_client.random_artwork(limit=1, r18=2)
        if resp.status != 200 or not resp.data:
            await message.reply(
                i18n.t("bot.msg.manyacg.setu_error", locale=lang),
            )
            return
        artwork = resp.data[0]
        picture = artwork.pictures[random.randint(0, len(artwork.pictures) - 1)]
        detail_link = artwork.source_url
        caption = utils.build_setu_caption(artwork.source_url, artwork.title)
        markup = pyrogram.types.InlineKeyboardMarkup(
            [
                [
                    pyrogram.types.InlineKeyboardButton(
                        text=i18n.t("bot.button.manyacg.detail", locale=lang),
                        url=detail_link,
                    ),
                    pyrogram.types.InlineKeyboardButton(
                        text=i18n.t("bot.button.manyacg.original", locale=lang),
                        url=f"https://t.me/{app_config.manyacg_bot}/?start=file_{picture.id}",
                    ),
                ]
            ]
        )
        try:
            await message.reply_photo(
                photo=picture.regular,
                caption=caption,
                parse_mode=pyrogram.enums.ParseMode.HTML,
                reply_markup=markup,
                has_spoiler=artwork.r18,
            )
        except _URL_FETCH_RETRY_ERRORS as e:
            logger.info(
                f"setu_command: Telegram URL fetch failed ({e.__class__.__name__}) "
                f"for {picture.regular}; retrying with local download"
            )
            photo_buf = await utils.download_setu_photo(
                get_shared_http_client(), picture.regular, picture.id
            )
            await message.reply_photo(
                photo=photo_buf,
                caption=caption,
                parse_mode=pyrogram.enums.ParseMode.HTML,
                reply_markup=markup,
                has_spoiler=artwork.r18,
            )
    except pyrogram.errors.SlowmodeWait as e:
        logger.warning(f"setu_command skipped due to slowmode in {chat.id}: {e}")
    except _EXPECTED_SEND_RESTRICTIONS as e:
        logger.warning(
            f"setu_command skipped in chat {chat.id}: {e.__class__.__name__}"
        )
    except Exception as e:
        logger.error(f"setu_command error: {e.__class__.__name__}:{e}")
        try:
            await message.reply(
                i18n.t("bot.msg.manyacg.setu_error", locale=lang),
            )
        except Exception:
            pass
        return


@PyrogramClient.on_message(pyrogram.filters.command("randavatar"), group=0)
async def randavatar_command(client: PyrogramClient, message: pyrogram.types.Message):
    if not manyacg_client or not aniobjcut.aniobjcut_client:
        return
    chat = message.chat
    user = message.sender_chat or message.from_user
    if not user or not user.id:
        return
    if not chat or not chat.type or not chat.id:
        return
    if chat.type in GROUP_CHAT_TYPES:
        chat_config = await database.get_chat_config(chat.id)
        if not chat_config.setu_enabled:
            await message.reply(
                i18n.t("bot.msg.manyacg.chat_setu_disabled", locale=chat_config.lang)
            )
            return
        lang = chat_config.lang
    else:
        user_config = await database.get_user_config(user.id)
        lang = user_config.lang
    if await common.memttlcache.get(
        f"setu_cd:{user.id}",
        default=False,
    ):
        await message.reply(
            i18n.t("bot.msg.manyacg.setu_cd", locale=lang),
        )
        return
    await common.memttlcache.set(
        f"setu_cd:{user.id}",
        True,
        ttl=app_config.manyacg_randavatar_cd,
    )
    try:
        resp = await manyacg_client.random_artwork(limit=1, r18=2)
        if resp.status != 200:
            await message.reply(
                i18n.t("bot.msg.manyacg.setu_error", locale=lang),
            )
            return
        assert resp.data is not None, "Random artwork data is None but status is 200"
        artwork = resp.data[0]
        picture = artwork.pictures[random.randint(0, len(artwork.pictures) - 1)]
        detail_link = artwork.source_url
        fileresp = await get_shared_http_client().get(
            f"{app_config.manyacg_api_url}/picture/file/{picture.id}",
            timeout=30,
        )
        fileresp.raise_for_status()
        avatar = await aniobjcut.aniobjcut_client.cut_avatar(fileresp.content)
        await message.reply_photo(
            photo=io.BytesIO(avatar),
            caption=f"<a href='{artwork.source_url}'>{html.escape(artwork.title)}</a>",
            parse_mode=pyrogram.enums.ParseMode.HTML,
            reply_markup=pyrogram.types.InlineKeyboardMarkup(
                [
                    [
                        pyrogram.types.InlineKeyboardButton(
                            text=i18n.t("bot.button.manyacg.detail", locale=lang),
                            url=detail_link,
                        ),
                        pyrogram.types.InlineKeyboardButton(
                            text=i18n.t("bot.button.manyacg.original", locale=lang),
                            url=f"https://t.me/{app_config.manyacg_bot}/?start=file_{picture.id}",
                        ),
                    ]
                ]
            ),
            has_spoiler=artwork.r18,
        )
    except Exception as e:
        logger.error(f"error: {e.__class__.__name__}:{e}")
        await message.reply(
            i18n.t("bot.msg.manyacg.setu_error", locale=lang),
        )
        return

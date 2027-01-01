import asyncio
import io
import json
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

import store
import websearch
import wiki
from search import excerpt

BASE_DIR = Path(__file__).resolve().parent
MAX_FIELD_CHARS = 1000


def _load_env() -> None:
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env()

intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)
bot.rules = store.load_rules()
bot.index = store.build_index(bot.rules)
bot.threads: set[int] = set()
bot.thread_authors: dict[int, int] = {}
bot.answer_context: dict[int, list[str]] = {}
bot.channel_context: dict[int, list[str]] = {}
ALLOWED_CHANNELS = {
    int(x) for x in os.getenv("ALLOWED_CHANNELS", "").replace(" ", "").split(",") if x.strip().isdigit()
}
OWNER_ID = int(os.getenv("OWNER_ID", "0").strip() or "0")
def _pick_data_dir() -> Path:
    env = os.getenv("BOT_DATA_DIR", "").strip()
    if env:
        return Path(env)
    if os.name != "nt" and Path("/data").is_dir():
        return Path("/data")
    return BASE_DIR / "data"


DATA_DIR = _pick_data_dir()
CONTEXT_FILE = DATA_DIR / "context.json"


def _load_context() -> None:
    try:
        if not CONTEXT_FILE.exists():
            return
        data = json.loads(CONTEXT_FILE.read_text(encoding="utf-8"))
        answers = data.get("answers") or {}
        channels = data.get("channels") or {}
        bot.answer_context = {int(k): list(v) for k, v in answers.items() if str(k).lstrip("-").isdigit() and v}
        bot.channel_context = {int(k): list(v) for k, v in channels.items() if str(k).lstrip("-").isdigit() and v}
    except Exception:
        pass


def _save_context() -> None:
    try:
        CONTEXT_FILE.parent.mkdir(parents=True, exist_ok=True)
        if len(bot.answer_context) > 500:
            for k in list(bot.answer_context.keys())[:-500]:
                bot.answer_context.pop(k, None)
        if len(bot.channel_context) > 300:
            for k in list(bot.channel_context.keys())[:-300]:
                bot.channel_context.pop(k, None)
        data = {
            "answers": {str(k): v for k, v in bot.answer_context.items()},
            "channels": {str(k): v for k, v in bot.channel_context.items()},
        }
        tmp = CONTEXT_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(CONTEXT_FILE)
    except Exception:
        pass


_load_context()

THREAD_AUTHORS_FILE = DATA_DIR / "thread_authors.json"


def _load_thread_authors() -> None:
    try:
        if THREAD_AUTHORS_FILE.exists():
            data = json.loads(THREAD_AUTHORS_FILE.read_text(encoding="utf-8"))
            bot.thread_authors = {
                int(k): int(v) for k, v in data.items() if str(k).isdigit() and str(v).isdigit()
            }
    except Exception:
        bot.thread_authors = {}


def _save_thread_authors() -> None:
    try:
        THREAD_AUTHORS_FILE.parent.mkdir(parents=True, exist_ok=True)
        if len(bot.thread_authors) > 1000:
            for k in list(bot.thread_authors.keys())[:-1000]:
                bot.thread_authors.pop(k, None)
        tmp = THREAD_AUTHORS_FILE.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({str(k): v for k, v in bot.thread_authors.items()}), encoding="utf-8"
        )
        tmp.replace(THREAD_AUTHORS_FILE)
    except Exception:
        pass


_load_thread_authors()


def _rebuild() -> None:
    bot.index = store.build_index(bot.rules)


def _is_admin(interaction: discord.Interaction) -> bool:
    if OWNER_ID and interaction.user.id == OWNER_ID:
        return True
    if interaction.guild is None:
        return False
    perms = interaction.permissions
    return perms.administrator or perms.manage_guild


# Ниже этого качества локальный поиск считается неуверенным — добавляем результаты из интернета.
_WEB_WEAK_SCORE = 7.5
_WEB_INTENT_WORDS = (
    "интернет", "гугл", "google", "погугл", "поищи", "найди", "в сети", "онлайн",
    "новости", "что нового", "обновлен", "сайт", "вики", "wiki",
    "majestic", "маджестик", "орландо", "orlando",
)


def _wants_web(question: str) -> bool:
    low = question.lower()
    return any(word in low for word in _WEB_INTENT_WORDS)


_WIKI_PHOTO_WORDS = (
    "фото", "фотк", "фотограф", "картинк", "скрин", "покажи", "покаж", "выглядит",
    "карт", "map", "вики", "wiki",
)


def _wants_wiki_photo(question: str) -> bool:
    low = question.lower()
    return any(word in low for word in _WIKI_PHOTO_WORDS)


def _attach_photo(embed: discord.Embed, photo) -> list[discord.File]:
    """Прикрепляет фото из вики к эмбеду: качает, переводит в JPEG и кладёт картинкой."""
    raw = None
    try:
        raw = wiki.get_image_bytes(photo)
    except Exception:
        raw = None
    prepared = wiki.prepare_for_discord(raw) if raw else None
    caption = f"[Открыть в Маджестик Вики]({photo.page_url})"
    if photo.snippet:
        caption = f"{photo.snippet[:200]}\n\n{caption}"
    if prepared is None:
        embed.add_field(name=f"🖼 {photo.title}"[:250], value=caption[:MAX_FIELD_CHARS], inline=False)
        return []
    data, ext = prepared
    filename = f"wiki-photo.{ext}"
    embed.set_image(url=f"attachment://{filename}")
    embed.add_field(name=f"🖼 {photo.title}"[:250], value=caption[:MAX_FIELD_CHARS], inline=False)
    return [discord.File(io.BytesIO(data), filename=filename)]


def _answer_embed(
    question: str, limit: int = 3, context: list | None = None
) -> tuple[discord.Embed | None, list[str], list[discord.File]]:
    photo_intent = _wants_wiki_photo(question)
    search_question = question
    if photo_intent and not context:
        cleaned = wiki.clean_query(question)
        if cleaned:
            search_question = cleaned
    hits = bot.index.search(search_question, limit, context)
    web_results: list = []
    weak = False
    low_local = False
    if not context:
        low_local = not hits or hits[0][1] < _WEB_WEAK_SCORE
        weak = low_local or _wants_web(question)
    want_wiki = (not context) and (photo_intent or (low_local and not _wants_web(question)))
    photos: list = []
    if want_wiki:
        try:
            photos = wiki.find_photos(question, limit=1)
        except Exception:
            photos = []
    if photos:
        web_results = []  # фото с вики уже есть — ссылки из интернета не нужны
    elif weak and not context:
        try:
            web_results = websearch.search_web(search_question, limit=2 if hits else 3)
        except Exception:
            web_results = []
    if not hits and not web_results and not photos:
        return None, [], []
    ids = [rule.id for rule, _ in hits]
    if hits:
        title = "Ответ по правилам Majestic RP · Orlando"
    elif photos:
        title = "Маджестик Вики · Majestic RP · Orlando"
    else:
        title = "Majestic RP · Orlando — поиск в интернете"
    embed = discord.Embed(
        title=title,
        description=f"**Вопрос:** {question[:500]}"[:1024],
        color=0xB91C1C,
    )
    for rule, score in hits:
        if "утратила силу" in rule.title.lower():
            continue
        if len(rule.text) <= 600:
            body = rule.text
        elif score >= 6.0:
            body = rule.text[:900].rstrip() + "…"
        else:
            body = excerpt(rule.text, search_question, width=480)
        field_value = body
        if rule.url:
            field_value = f"{body}\n\n[Открыть статью на форуме]({rule.url})"
        embed.add_field(name=rule.title[:250], value=field_value[:MAX_FIELD_CHARS] or "—", inline=False)
    for item in web_results:
        name = f"🌐 {item.title or item.url}"[:250]
        value = (f"{item.snippet[:380].rstrip()}\n\n" if item.snippet else "") + f"[Открыть сайт]({item.url})"
        embed.add_field(name=name, value=value[:MAX_FIELD_CHARS], inline=False)
    files: list[discord.File] = []
    if photos:
        files = _attach_photo(embed, photos[0])
    if context:
        embed.set_footer(text="Ответ по статье из контекста · переспросить можно ответом на сообщение")
    elif photos and not hits:
        embed.set_footer(text="Маджестик Вики (wiki.majestic-rp.ru) · картинка и статья из вики")
    elif web_results and not hits:
        embed.set_footer(text="В локальной базе точного ответа нет — искал в интернете (Majestic RP Orlando)")
    elif web_results:
        embed.set_footer(text=f"Поиск по {len(bot.rules)} правилам + интернет · сервер Orlando")
    else:
        embed.set_footer(
            text=f"Поиск по {len(bot.rules)} правилам: УК, АК, ДК, ПК, закон об оружии, устав LSPD, гос. организации, ограбления и похищения · сервер Orlando"
        )
    return embed, ids, files


def _rules_by_ids(ids: list[str]) -> list:
    by_id = {r.id: r for r in bot.rules}
    return [by_id[i] for i in ids if i in by_id]


def _context_from_message(message: discord.Message | None) -> list:
    if message is None:
        return []
    ids = bot.answer_context.get(message.id)
    if ids:
        return _rules_by_ids(ids)
    result = []
    if getattr(message, "embeds", None):
        by_title = {r.title[:250]: r for r in bot.rules}
        for emb in message.embeds:
            for field in (getattr(emb, "fields", None) or []):
                rule = by_title.get((field.name or "")[:250])
                if rule is not None and rule not in result:
                    result.append(rule)
    return result


def _clean_question(content: str, mentions: list[discord.Member | discord.User]) -> str:
    text = content
    for user in mentions:
        text = text.replace(f"<@{user.id}>", " ").replace(f"<@!{user.id}>", " ")
    return " ".join(text.split())


def _thread_name(question: str) -> str:
    name = " ".join(question.split())
    if len(name) > 90:
        name = name[:89].rstrip() + "…"
    return name or "Вопрос к боту"


async def _send_answer(target: discord.abc.Messageable, question: str, mention: str, context: list | None = None) -> None:
    embed, ids, files = await asyncio.to_thread(_answer_embed, question, 3, context)
    view = ClearThreadView() if isinstance(target, discord.Thread) else None
    if embed is None:
        sent = await target.send(
            f"{mention}, ни в правилах, ни в интернете ничего не нашлось. "
            "Попробуйте спросить иначе — например, «можно ли задерживать адвоката», «как правильно задерживать», "
            "«выкуп за лидера фракции», «карта маджестика».",
            view=view,
        )
    else:
        kwargs: dict = {"content": f"{mention}, вот что нашлось:", "embed": embed, "view": view}
        if files:
            kwargs["files"] = files
        sent = await target.send(**kwargs)
    if sent is not None and ids:
        bot.answer_context[sent.id] = ids
        bot.channel_context[target.id] = ids
        _save_context()


async def _resolve_reply_context(message: discord.Message) -> list:
    """Контекст переспроса: статьи из сообщения бота, на которое ответил пользователь."""
    if message.reference is None or not message.reference.message_id:
        return []
    try:
        ref = getattr(message.reference, "resolved", None)
        if ref is None or isinstance(ref, discord.DeletedReferencedMessage):
            ref = await message.channel.fetch_message(message.reference.message_id)
        if ref is None or isinstance(ref, discord.DeletedReferencedMessage):
            return []
        return _context_from_message(ref)
    except Exception:
        return []


@bot.event
async def on_message(message: discord.Message) -> None:
    if message.author.bot or message.guild is None:
        return

    # Ветка тикета: там общение с техническим специалистом — бот на сообщения не отвечает
    if isinstance(message.channel, discord.Thread) and _ticket_by_thread(message.channel.id) is not None:
        return

    # Контекст переспроса: ответ (reply) на сообщение бота
    ref_context = await _resolve_reply_context(message)

    # Ответ в ветке бота: упоминание не нужно, контекст — из reply или последнего ответа в ветке
    in_bot_thread = isinstance(message.channel, discord.Thread) and (
        message.channel.id in bot.threads
        or message.channel.owner_id == bot.user.id
        or message.channel.id in bot.channel_context
    )
    if in_bot_thread:
        question = _clean_question(message.content, list(message.mentions))
        if not question or question.startswith("/"):
            return
        context = ref_context
        if not context:
            ids = bot.channel_context.get(message.channel.id)
            if ids:
                context = _rules_by_ids(ids)
        await _send_answer(message.channel, question, message.author.mention, context)
        return

    # Ответ (reply) на сообщение бота в обычном канале — тоже переспрос
    if ref_context:
        question = _clean_question(message.content, list(message.mentions))
        if not question:
            return
        await _send_answer(message.channel, question, message.author.mention, ref_context)
        return

    if bot.user is None or bot.user not in message.mentions:
        return
    if ALLOWED_CHANNELS and message.channel.id not in ALLOWED_CHANNELS:
        return
    question = _clean_question(message.content, message.mentions)
    if not question:
        await message.reply("Упомяните меня и напишите вопрос, например: «что делать, если меня оскорбили при исполнении?»")
        return
    try:
        await message.add_reaction("⏳")
    except discord.HTTPException:
        pass

    thread_target: discord.Thread | None = None
    hide_question = False
    # Приватная ветка: её видит только автор вопроса (и модераторы), чат остаётся чистым
    try:
        private_thread = await message.channel.create_thread(
            name=_thread_name(question),
            type=discord.ChannelType.private_thread,
            auto_archive_duration=1440,
        )
        await private_thread.add_user(message.author)
        thread_target = private_thread
        hide_question = True
    except (discord.Forbidden, discord.HTTPException, TypeError):
        thread_target = None

    if thread_target is None:
        existing_thread = getattr(message, "thread", None)
        if existing_thread is not None:
            thread_target = existing_thread
        else:
            try:
                thread_target = await message.create_thread(name=_thread_name(question), auto_archive_duration=1440)
            except (discord.Forbidden, discord.HTTPException):
                # Ветка могла уже существовать (например, её успела создать другая копия бота) —
                # ищем её, чтобы не дублировать ответ в основном канале.
                try:
                    fresh = await message.channel.fetch_message(message.id)
                    thread_target = getattr(fresh, "thread", None)
                except (discord.Forbidden, discord.HTTPException):
                    thread_target = None

    target: discord.abc.Messageable = thread_target or message.channel
    if isinstance(target, discord.Thread):
        bot.threads.add(target.id)
        bot.thread_authors[target.id] = message.author.id
        _save_thread_authors()
    await _send_answer(target, question, message.author.mention)
    if hide_question:
        try:
            await message.delete()
        except (discord.Forbidden, discord.HTTPException):
            pass
    try:
        await message.remove_reaction("⏳", bot.user)
    except discord.HTTPException:
        pass


@app_commands.describe(question="Например: что делать если меня оскорбили при исполнении")
@bot.tree.command(name="ask", description="Найти ответ в правилах Majestic RP (Orlando)")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def ask(interaction: discord.Interaction, question: str) -> None:
    await interaction.response.defer(thinking=True)
    embed, _, files = await asyncio.to_thread(_answer_embed, question)
    if embed is None:
        await interaction.followup.send(
            "Ни в правилах, ни в интернете ничего не нашлось. Спросите иначе, либо добавьте правило через /rules_add.",
            ephemeral=True,
        )
        return
    if files:
        await interaction.followup.send(embed=embed, files=files)
    else:
        await interaction.followup.send(embed=embed)


@app_commands.describe(query="Что найти в интернете («Majestic RP Orlando» добавится сам, если не указано)")
@bot.tree.command(name="web", description="Поиск в интернете: Google-выдача по Majestic RP Orlando и не только")
async def web_cmd(interaction: discord.Interaction, query: str) -> None:
    await interaction.response.defer(thinking=True)
    try:
        results = await asyncio.to_thread(websearch.search_web, query, 5)
    except Exception:
        results = []
    if not results:
        await interaction.followup.send("В интернете ничего не нашлось (или поисковик временно недоступен).")
        return
    embed = discord.Embed(
        title=f"🌐 Поиск в интернете: {query[:200]}",
        description=f"Запрос: `{websearch.build_query(query)[:300]}`",
        color=0xB91C1C,
    )
    for item in results:
        name = (f"🌐 {item.title}" if item.title else item.url)[:250]
        value = (f"{item.snippet[:400]}\n\n" if item.snippet else "") + f"[Открыть сайт]({item.url})"
        embed.add_field(name=name, value=value[:MAX_FIELD_CHARS], inline=False)
    embed.set_footer(text="Веб-поиск: DuckDuckGo / Bing · Majestic RP Orlando")
    await interaction.followup.send(embed=embed)


@app_commands.describe(query="Что показать из Маджестик Вики (например: карта, автосалон, рыбак)")
@bot.tree.command(name="wiki", description="Маджестик Вики: статья и фото (карта мира, автосалон и т.д.)")
async def wiki_cmd(interaction: discord.Interaction, query: str) -> None:
    await interaction.response.defer(thinking=True)
    try:
        photos = await asyncio.to_thread(wiki.find_photos, query, 3)
    except Exception:
        photos = []
    if not photos:
        await interaction.followup.send("В Маджестик Вики ничего не нашлось по этому запросу.")
        return
    embed = discord.Embed(title=f"📖 Маджестик Вики: {query[:200]}", color=0xB91C1C)
    files = await asyncio.to_thread(_attach_photo, embed, photos[0])
    for extra in photos[1:3]:
        embed.add_field(
            name=f"📄 {extra.title}"[:250],
            value=f"[Открыть в Маджестик Вики]({extra.page_url})",
            inline=False,
        )
    if files:
        await interaction.followup.send(embed=embed, files=files)
    else:
        await interaction.followup.send(embed=embed)


@app_commands.command(name="rules_add", description="Добавить правило в локальную базу (админы)")
@app_commands.describe(title="Название правила или статьи", url="Ссылка на тему форума", text="Текст правила")
async def rules_add(interaction: discord.Interaction, title: str, text: str, url: str = "") -> None:
    if not _is_admin(interaction):
        await interaction.response.send_message("Нужны права управлять сервером.", ephemeral=True)
        return
    try:
        rule = await asyncio.to_thread(store.add_rule, bot.rules, title, url, text)
    except ValueError as exc:
        await interaction.response.send_message(f"Не добавлено: {exc}", ephemeral=True)
        return
    await asyncio.to_thread(_rebuild)
    await interaction.response.send_message(f"Правило «{rule.title}» добавлено, id: `{rule.id}`", ephemeral=True)


@app_commands.command(name="rules_import", description="Загрузить .md/.txt с правилами (админы)")
@app_commands.describe(file="Файл, где каждая статья начинается с «# Название»", url="Ссылка на тему форума для всех статей")
async def rules_import(interaction: discord.Interaction, file: discord.Attachment, url: str = "") -> None:
    if not _is_admin(interaction):
        await interaction.response.send_message("Нужны права управлять сервером.", ephemeral=True)
        return
    if not file.filename.lower().endswith((".md", ".txt")):
        await interaction.response.send_message("Нужен .md или .txt файл.", ephemeral=True)
        return
    if file.size > 5 * 1024 * 1024:
        await interaction.response.send_message("Файл больше 5 МБ.", ephemeral=True)
        return
    text = (await file.read()).decode("utf-8", errors="replace")
    count = await asyncio.to_thread(store.import_markdown, bot.rules, text, url)
    if not count:
        await interaction.response.send_message(
            "Не нашёл ни одной статьи. Формат: строка «# Заголовок», затем текст до следующего заголовка.",
            ephemeral=True,
        )
        return
    await asyncio.to_thread(_rebuild)
    await interaction.response.send_message(f"Импортировано статей: {count}. Всего в базе: {len(bot.rules)}.", ephemeral=True)


@app_commands.command(name="rules_delete", description="Удалить правило по id (админы)")
async def rules_delete(interaction: discord.Interaction, rule_id: str) -> None:
    if not _is_admin(interaction):
        await interaction.response.send_message("Нужны права управлять сервером.", ephemeral=True)
        return
    ok = await asyncio.to_thread(store.delete_rule, bot.rules, rule_id)
    if ok:
        await asyncio.to_thread(_rebuild)
        await interaction.response.send_message(f"Правило `{rule_id}` удалено.", ephemeral=True)
    else:
        await interaction.response.send_message("Такого id нет.", ephemeral=True)


@app_commands.command(name="rules_stats", description="Сколько правил в базе")
async def rules_stats(interaction: discord.Interaction) -> None:
    await interaction.response.send_message(f"Правил в базе: {len(bot.rules)}", ephemeral=True)


SETUP_PERMISSIONS = (
    discord.Permissions(
        view_channel=True,
        send_messages=True,
        embed_links=True,
        read_message_history=True,
        create_public_threads=True,
        send_messages_in_threads=True,
        manage_threads=True,
    ).value
)
COMMAND_SCOPES = ["bot", "applications.commands"]


def _setup_url(client_id: int, guild_id: int | None = None) -> str:
    query = {
        "client_id": str(client_id),
        "permissions": str(SETUP_PERMISSIONS),
        "scope": " ".join(COMMAND_SCOPES),
    }
    if guild_id is not None:
        query["guild_id"] = str(guild_id)
    return "https://discord.com/oauth2/authorize?" + urllib.parse.urlencode(query)


def _user_install_url(client_id: int) -> str:
    query = {
        "client_id": str(client_id),
        "integration_type": "1",
        "scope": "applications.commands",
    }
    return "https://discord.com/oauth2/authorize?" + urllib.parse.urlencode(query)


@bot.tree.command(name="setup", description="Установить бота: на свой аккаунт или на любой сервер")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def setup(interaction: discord.Interaction) -> None:
    client_id = interaction.client.user.id
    user_url = _user_install_url(client_id)
    guild_url = _setup_url(client_id)
    embed = discord.Embed(
        title="Установка Majestic RP Helper",
        description=(
            "**Вариант 1 — на аккаунт (проще всего).** Нажмите «Установить себе»: бот появится "
            "в вашем списке приложений, и команда `/ask` будет работать в **любом чате и в личных "
            "сообщениях** — на серверах, где бота нет, тоже. Права администратора не нужны.\n\n"
            "**Вариант 2 — на сервер.** Нажмите «Добавить на сервер» и выберите любой свой сервер, "
            "где у вас есть право «Управлять сервером». Тогда бот будет отвечать на упоминания "
            "и сам создавать ветки в этом сервере."
        ),
        color=0xB91C1C,
    )
    embed.add_field(name="Ссылка для установки на аккаунт (любой чат)", value=f"[Установить себе]({user_url})", inline=False)
    embed.add_field(name="Ссылка для установки на сервер", value=f"[Добавить на сервер]({guild_url})", inline=False)
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Установить себе (любой чат)", url=user_url, style=discord.ButtonStyle.link))
    view.add_item(discord.ui.Button(label="Добавить на сервер", url=guild_url, style=discord.ButtonStyle.link))
    await interaction.response.send_message(
        content=f"{interaction.user.mention}, выберите способ установки:",
        embed=embed,
        view=view,
    )


@bot.event
async def on_guild_join(guild: discord.Guild) -> None:
    try:
        bot.tree.copy_global_to(guild=guild)
        await bot.tree.sync(guild=guild)
        print(f"Бот добавлен на сервер {guild.name} ({guild.id}), команды синхронизированы")
    except (discord.Forbidden, discord.HTTPException) as exc:
        print(f"Не удалось синхронизировать команды для {guild.name}: {exc}")


@bot.tree.command(name="rules_list", description="Показать до 20 названий правил")
async def rules_list(interaction: discord.Interaction) -> None:
    await interaction.response.defer(ephemeral=True)
    if not bot.rules:
        await interaction.followup.send("База пуста.", ephemeral=True)
        return
    lines = [f"`{r.id}` — {r.title}" for r in bot.rules[:20]]
    tail = f"\n…и ещё {len(bot.rules) - 20}" if len(bot.rules) > 20 else ""
    await interaction.followup.send("\n".join(lines) + tail, ephemeral=True)


# ===== Заявки на ассистента =====
ASSISTANT_ROLE_NAME = "Ассистент"
MODERATOR_ROLE_NAME = "Модератор"
APPLY_CHANNEL_NAME = "заявка"
APPLY_LOG_CHANNEL_NAME = "заявки-лог"
APPLICATIONS_FILE = DATA_DIR / "applications.json"

SERVERS: list[tuple[str, str]] = [
    ("Orlando", "Orl"),
    ("Boston", "Bos"),
    ("New York", "NY"),
    ("Detroit", "Det"),
    ("Chicago", "Chi"),
    ("San Francisco", "SF"),
    ("Atlanta", "Atl"),
    ("San Diego", "SD"),
    ("Los Angeles", "LA"),
    ("Miami", "Mia"),
    ("Las Vegas", "LV"),
    ("Washington", "Was"),
    ("Dallas", "Dal"),
    ("Houston", "Hou"),
    ("Seattle", "Sea"),
    ("Phoenix", "Pho"),
    ("Denver", "Den"),
    ("Portland", "Por"),
    ("Memphis", "Mem"),
]
SERVER_TAGS = dict(SERVERS)


def _format_application_nick(server: str, nick: str, static: str) -> str:
    tag = SERVER_TAGS.get(server, server[:3].capitalize())
    nick_clean = " ".join(word[:1].upper() + word[1:].lower() for word in nick.split())
    digits = "".join(ch for ch in static if ch.isdigit())
    return f"{tag} | {nick_clean} | {digits}"[:32]


async def _ensure_role(guild: discord.Guild, name: str, reason: str) -> discord.Role:
    role = discord.utils.get(guild.roles, name=name)
    if role is None:
        role = await guild.create_role(name=name, reason=reason)
    return role


def _load_applications() -> dict[str, dict]:
    try:
        if APPLICATIONS_FILE.exists():
            data = json.loads(APPLICATIONS_FILE.read_text(encoding="utf-8"))
            apps = data.get("applications") if isinstance(data, dict) else None
            if isinstance(apps, dict):
                return {str(k): v for k, v in apps.items() if isinstance(v, dict)}
    except Exception:
        pass
    return {}


def _save_applications() -> None:
    try:
        APPLICATIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
        apps = bot.applications
        if len(apps) > 500:
            ordered = sorted(apps.items(), key=lambda kv: kv[1].get("created_ts", 0))
            for key, _ in ordered[: len(apps) - 500]:
                apps.pop(key, None)
        tmp = APPLICATIONS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"applications": apps}, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(APPLICATIONS_FILE)
    except Exception:
        pass


bot.applications = _load_applications()


def _get_application(message_id: int | None) -> dict | None:
    """Заявка хранится по id сообщения в канале «заявки-лог» с кнопками решения."""
    if message_id is None:
        return None
    app = bot.applications.get(str(message_id))
    return app if isinstance(app, dict) else None


def _can_review(interaction: discord.Interaction) -> bool:
    """Решение по заявке: владелец бота, администратор сервера или роль «Модератор»."""
    if _is_admin(interaction):
        return True
    member = interaction.user
    if not isinstance(member, discord.Member):
        return False
    return any(role.name.strip().lower() == MODERATOR_ROLE_NAME.lower() for role in member.roles)


def _already_decided_text(app: dict) -> str:
    who = f"<@{app['decided_by']}>" if app.get("decided_by") else "модератор"
    if app.get("status") == "approved":
        return f"Заявка уже одобрена ({who})."
    if app.get("status") == "rejected":
        return f"Заявка уже отклонена ({who}). Причина: {app.get('reason') or '—'}"
    return "Заявка уже рассмотрена."


def _fmt_dt(ts: float | None) -> str:
    if not ts:
        return "—"
    return discord.utils.format_dt(datetime.fromtimestamp(ts, tz=timezone.utc), style="f")


def _application_log_embed(app: dict) -> discord.Embed:
    embed = discord.Embed(title="Новая заявка на ассистента", color=0xB91C1C)
    user = bot.get_user(int(app.get("user_id", 0)))
    if user is not None and user.display_avatar is not None:
        embed.set_thumbnail(url=user.display_avatar.url)
    embed.add_field(name="Участник", value=f"<@{app['user_id']}> (`{app['user_id']}`)", inline=False)
    embed.add_field(
        name="Сервер",
        value=f"{app['server']} (тег `{SERVER_TAGS.get(app['server'], '')}`)",
        inline=True,
    )
    embed.add_field(name="Ник после одобрения", value=f"`{app['formatted']}`", inline=True)
    embed.add_field(name="Почему хочет стать ассистентом", value=app.get("why") or "—", inline=False)
    embed.add_field(name="Опыт (фракции, должности)", value=app.get("experience") or "—", inline=False)
    embed.add_field(
        name="Статус",
        value="⏳ Ожидает решения модератора — нажмите «Принять» или «Отклонить».",
        inline=False,
    )
    embed.timestamp = datetime.fromtimestamp(app.get("created_ts", time.time()), tz=timezone.utc)
    return embed


def _application_decision_embed(
    app: dict, moderator: discord.abc.User, *, approved: bool, details: list[str]
) -> discord.Embed:
    embed = discord.Embed(
        title="Заявка на ассистента — принята" if approved else "Заявка на ассистента — отклонена",
        color=0x16A34A if approved else 0xDC2626,
    )
    user = bot.get_user(int(app.get("user_id", 0)))
    if user is not None and user.display_avatar is not None:
        embed.set_thumbnail(url=user.display_avatar.url)
    embed.add_field(name="Участник", value=f"<@{app['user_id']}> (`{app['user_id']}`)", inline=False)
    embed.add_field(
        name="Сервер",
        value=f"{app['server']} (тег `{SERVER_TAGS.get(app['server'], '')}`)",
        inline=True,
    )
    embed.add_field(name="Ник", value=f"`{app['formatted']}`", inline=True)
    embed.add_field(name="Почему хочет стать ассистентом", value=app.get("why") or "—", inline=False)
    embed.add_field(name="Опыт (фракции, должности)", value=app.get("experience") or "—", inline=False)
    lines = [f"{'✅ Принята' if approved else '❌ Отклонена'} • {moderator.mention} • {_fmt_dt(app.get('decided_ts'))}"]
    lines.extend(details)
    embed.add_field(name="Решение модератора", value="\n".join(lines)[:1024], inline=False)
    embed.timestamp = datetime.fromtimestamp(app.get("decided_ts", time.time()), tz=timezone.utc)
    return embed


def _application_dm_embed(
    app: dict, *, approved: bool, reason: str = "", nick_note: str = "", guild_name: str = ""
) -> discord.Embed:
    if approved:
        embed = discord.Embed(
            title="✅ Заявка на ассистента одобрена",
            description="Роль ассистента и роль вашего сервера выданы, ник изменён. Добро пожаловать в команду!",
            color=0x16A34A,
        )
        embed.add_field(name="Сервер", value=app["server"], inline=True)
        embed.add_field(name="Ваш ник на сервере", value=f"`{app['formatted']}`", inline=True)
        embed.add_field(
            name="Выданы роли",
            value=f"{app['server']}, «{ASSISTANT_ROLE_NAME}»",
            inline=False,
        )
        if nick_note:
            embed.add_field(
                name="Ник автоматически не изменён",
                value=f"Discord не даёт боту менять ник в этом случае — попросите администрацию сменить его вручную на `{app['formatted']}`.",
                inline=False,
            )
    else:
        embed = discord.Embed(
            title="❌ Заявка на ассистента отклонена",
            description="Роли и ник не изменены. Если считаете отказ ошибочным — обратитесь к администрации сервера.",
            color=0xDC2626,
        )
        embed.add_field(name="Сервер", value=app["server"], inline=True)
        embed.add_field(name="Причина отказа", value=reason or "не указана", inline=False)
    if guild_name:
        embed.set_footer(text=guild_name)
    embed.timestamp = discord.utils.utcnow()
    return embed


async def _send_dm(user_id: int, embed: discord.Embed) -> bool:
    try:
        user = bot.get_user(int(user_id)) or await bot.fetch_user(int(user_id))
    except (discord.NotFound, discord.HTTPException):
        return False
    if user is None:
        return False
    try:
        await user.send(embed=embed)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


def _disabled_review_view() -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label="Принять",
            emoji="✅",
            style=discord.ButtonStyle.success,
            custom_id="assistant_apply_approve",
            disabled=True,
        )
    )
    view.add_item(
        discord.ui.Button(
            label="Отклонить",
            emoji="❌",
            style=discord.ButtonStyle.danger,
            custom_id="assistant_apply_reject",
            disabled=True,
        )
    )
    return view


async def _update_log_message(app: dict, embed: discord.Embed) -> None:
    channel = bot.get_channel(int(app.get("channel_id", 0)))
    message_id = app.get("message_id")
    if channel is None or message_id is None:
        return
    try:
        message = await channel.fetch_message(int(message_id))
        await message.edit(embed=embed, view=_disabled_review_view())
    except (discord.Forbidden, discord.HTTPException, AttributeError):
        pass


async def _handle_application_approve(interaction: discord.Interaction) -> None:
    if not _can_review(interaction):
        await interaction.response.send_message(
            "Решение по заявке может принять только модератор (роль «Модератор») или администратор.",
            ephemeral=True,
        )
        return
    message = interaction.message
    app = _get_application(message.id if message is not None else None)
    if app is None:
        await interaction.response.send_message("Заявка не найдена в базе бота.", ephemeral=True)
        return
    if app.get("status") != "pending":
        await interaction.response.send_message(_already_decided_text(app), ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    guild = bot.get_guild(int(app.get("guild_id", 0))) or interaction.guild
    if guild is None:
        await interaction.followup.send("Сервер заявки недоступен.", ephemeral=True)
        return
    member: discord.Member | None = guild.get_member(int(app["user_id"]))
    if member is None:
        try:
            member = await guild.fetch_member(int(app["user_id"]))
        except (discord.NotFound, discord.HTTPException):
            member = None
    if member is None:
        await interaction.followup.send(
            "Участник больше не на сервере — одобрить заявку нельзя. Её можно только отклонить.",
            ephemeral=True,
        )
        return
    try:
        server_role = await _ensure_role(guild, app["server"], "Одобрение заявки на ассистента")
        assistant_role = await _ensure_role(guild, ASSISTANT_ROLE_NAME, "Одобрение заявки на ассистента")
        await member.add_roles(server_role, assistant_role, reason="Заявка на ассистента одобрена")
    except (discord.Forbidden, discord.HTTPException) as exc:
        await interaction.followup.send(f"Не удалось выдать роли участнику: {exc}", ephemeral=True)
        return
    nick_note = ""
    try:
        await member.edit(nick=app["formatted"], reason="Формат никнейма ассистента (заявка одобрена)")
    except discord.Forbidden:
        nick_note = (
            "Discord не позволяет боту менять ник владельцу сервера (или не хватает прав). "
            f"Смените вручную: {app['formatted']}"
        )
    except discord.HTTPException as exc:
        nick_note = f"Ник не изменён: {exc}. Смените вручную: {app['formatted']}"
    app["status"] = "approved"
    app["decided_by"] = interaction.user.id
    app["decided_ts"] = time.time()
    app["reason"] = None
    _save_applications()
    dm_sent = await _send_dm(
        int(app["user_id"]),
        _application_dm_embed(app, approved=True, nick_note=nick_note, guild_name=guild.name),
    )
    details = [
        f"Роли: {server_role.mention}, {assistant_role.mention}",
        f"Ник: `{app['formatted']}`",
    ]
    if nick_note:
        details.append(f"⚠️ {nick_note}")
    details.append("ЛС участнику: отправлено" if dm_sent else "ЛС участнику: не доставлено (закрыты личные сообщения)")
    await _update_log_message(app, _application_decision_embed(app, interaction.user, approved=True, details=details))
    text = "✅ Заявка одобрена: роли выданы, ник изменён."
    if nick_note:
        text += f"\n⚠️ {nick_note}"
    text += (
        "\nУчастнику отправлено уведомление в личные сообщения."
        if dm_sent
        else "\n⚠️ Написать участнику в ЛС не удалось (закрыты личные сообщения) — сообщите ему решение сами."
    )
    await interaction.followup.send(text, ephemeral=True)


async def _handle_application_reject(interaction: discord.Interaction) -> None:
    if not _can_review(interaction):
        await interaction.response.send_message(
            "Решение по заявке может принять только модератор (роль «Модератор») или администратор.",
            ephemeral=True,
        )
        return
    message = interaction.message
    app = _get_application(message.id if message is not None else None)
    if app is None:
        await interaction.response.send_message("Заявка не найдена в базе бота.", ephemeral=True)
        return
    if app.get("status") != "pending":
        await interaction.response.send_message(_already_decided_text(app), ephemeral=True)
        return
    await interaction.response.send_modal(RejectReasonModal(message.id))


class RejectReasonModal(discord.ui.Modal, title="Отклонить заявку"):
    reason = discord.ui.TextInput(
        label="Причина отказа (придёт участнику в ЛС)",
        style=discord.TextStyle.paragraph,
        placeholder="Например: не указан опыт, неверный статик…",
        min_length=2,
        max_length=500,
    )

    def __init__(self, message_id: int) -> None:
        super().__init__(timeout=300)
        self.message_id = message_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not _can_review(interaction):
            await interaction.response.send_message(
                "Решение по заявке может принять только модератор (роль «Модератор») или администратор.",
                ephemeral=True,
            )
            return
        app = _get_application(self.message_id)
        if app is None:
            await interaction.response.send_message("Заявка не найдена в базе бота.", ephemeral=True)
            return
        if app.get("status") != "pending":
            await interaction.response.send_message(_already_decided_text(app), ephemeral=True)
            return
        reason = " ".join(str(self.reason).split())
        await interaction.response.defer(ephemeral=True, thinking=True)
        app["status"] = "rejected"
        app["decided_by"] = interaction.user.id
        app["decided_ts"] = time.time()
        app["reason"] = reason
        _save_applications()
        guild = bot.get_guild(int(app.get("guild_id", 0))) or interaction.guild
        guild_name = getattr(guild, "name", "") or ""
        dm_sent = await _send_dm(
            int(app["user_id"]), _application_dm_embed(app, approved=False, reason=reason, guild_name=guild_name)
        )
        details = [
            f"**Причина:** {reason}",
            "ЛС участнику: отправлено" if dm_sent else "ЛС участнику: не доставлено (закрыты личные сообщения)",
        ]
        await _update_log_message(app, _application_decision_embed(app, interaction.user, approved=False, details=details))
        text = "❌ Заявка отклонена."
        text += (
            "\nУчастнику отправлено уведомление с причиной в личные сообщения."
            if dm_sent
            else "\n⚠️ Написать участнику в ЛС не удалось (закрыты личные сообщения) — сообщите ему причину сами."
        )
        await interaction.followup.send(text, ephemeral=True)


class ApplicationReviewView(discord.ui.View):
    """Кнопки решения под заявкой в канале «заявки-лог». Права проверяются в обработчиках."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Принять",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="assistant_apply_approve",
    )
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await _handle_application_approve(interaction)

    @discord.ui.button(
        label="Отклонить",
        emoji="❌",
        style=discord.ButtonStyle.danger,
        custom_id="assistant_apply_reject",
    )
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await _handle_application_reject(interaction)


class ApplicationModal(discord.ui.Modal, title="Заявка на ассистента"):
    nick = discord.ui.TextInput(
        label="Ник и фамилия (IC)",
        placeholder="Например: Jonir Everhart",
        min_length=2,
        max_length=40,
    )
    static = discord.ui.TextInput(
        label="Статик",
        placeholder="Например: 166084",
        min_length=3,
        max_length=10,
    )
    why = discord.ui.TextInput(
        label="Почему хотите стать ассистентом?",
        style=discord.TextStyle.paragraph,
        min_length=5,
        max_length=500,
    )
    experience = discord.ui.TextInput(
        label="Опыт (фракции, должности)",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=500,
    )

    def __init__(self, server: str) -> None:
        super().__init__(timeout=600)
        self.server = server

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message("Заявку можно подать только на сервере.", ephemeral=True)
            return
        nick_value = str(self.nick).strip()
        static_digits = "".join(ch for ch in str(self.static) if ch.isdigit())
        if len(static_digits) < 3:
            await interaction.response.send_message(
                "Статик должен состоять из цифр (например, 166084). Нажмите «Подать заявку» ещё раз.",
                ephemeral=True,
            )
            return
        log_channel = discord.utils.get(guild.text_channels, name=APPLY_LOG_CHANNEL_NAME)
        if log_channel is None:
            await interaction.response.send_message(
                f"Не найден канал «#{APPLY_LOG_CHANNEL_NAME}» для рассмотрения заявок. Сообщите администрации.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        formatted = _format_application_nick(self.server, nick_value, static_digits)
        app = {
            "guild_id": guild.id,
            "channel_id": log_channel.id,
            "user_id": member.id,
            "server": self.server,
            "nick": nick_value,
            "static": static_digits,
            "formatted": formatted,
            "why": str(self.why)[:1000],
            "experience": str(self.experience)[:1000] or "",
            "status": "pending",
            "created_ts": time.time(),
            "decided_by": None,
            "decided_ts": None,
            "reason": None,
        }
        try:
            log_message = await log_channel.send(embed=_application_log_embed(app), view=ApplicationReviewView())
        except discord.HTTPException as exc:
            await interaction.followup.send(f"Не удалось отправить заявку модератору: {exc}", ephemeral=True)
            return
        app["message_id"] = log_message.id
        bot.applications[str(log_message.id)] = app
        _save_applications()
        await interaction.followup.send(
            "✅ Заявка отправлена на рассмотрение модератору.\n"
            f"• Сервер: **{self.server}**\n"
            f"• Желаемый ник: **{formatted}**\n\n"
            "Роли и ник будут изменены только после одобрения. Решение придёт вам в личные сообщения от бота.",
            ephemeral=True,
        )


class ServerSelect(discord.ui.Select):
    def __init__(self) -> None:
        options = [
            discord.SelectOption(label=name, value=name, description=f"Тег в нике: {tag}")
            for name, tag in SERVERS
        ]
        super().__init__(
            placeholder="Выберите сервер Majestic RP…",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="assistant_apply_server",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(ApplicationModal(self.values[0]))


class ServerSelectView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=300)
        self.add_item(ServerSelect())


class ApplicationView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Подать заявку",
        emoji="📝",
        style=discord.ButtonStyle.primary,
        custom_id="assistant_apply_start",
    )
    async def apply(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            "**Шаг 1 из 2.** Выберите сервер Majestic RP, на котором вы играете:",
            view=ServerSelectView(),
            ephemeral=True,
        )


class ClearThreadView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Очистить",
        emoji="🧹",
        style=discord.ButtonStyle.secondary,
        custom_id="assistant_clear_thread",
    )
    async def clear(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        thread = interaction.channel
        if not isinstance(thread, discord.Thread):
            await interaction.response.send_message("Кнопка работает только в ветке с ответом.", ephemeral=True)
            return
        author_id = bot.thread_authors.get(thread.id)
        allowed = (
            author_id == interaction.user.id
            or thread.owner_id == interaction.user.id
            or _is_admin(interaction)
        )
        if not allowed:
            await interaction.response.send_message("Очистить ветку может только её автор.", ephemeral=True)
            return
        await interaction.response.send_message("🧹 Очищаю ветку…", ephemeral=True)
        bot.threads.discard(thread.id)
        bot.thread_authors.pop(thread.id, None)
        bot.channel_context.pop(thread.id, None)
        _save_thread_authors()
        _save_context()
        try:
            await thread.delete()
        except (discord.Forbidden, discord.HTTPException) as exc:
            try:
                await interaction.followup.send(f"Не удалось удалить ветку: {exc}", ephemeral=True)
            except discord.HTTPException:
                pass


# ===== Тикеты об ошибках =====
TICKET_ROLE_NAME = "Технический"
TICKET_CHANNEL_NAME = "тикеты"
TICKET_PANEL_CHANNEL_NAME = "ошибки"
TICKETS_FILE = DATA_DIR / "tickets.json"


def _load_tickets() -> dict:
    empty = {"next_number": 1, "tickets": {}}
    try:
        if TICKETS_FILE.exists():
            data = json.loads(TICKETS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                raw = data.get("tickets")
                tickets = (
                    {str(k): v for k, v in raw.items() if isinstance(v, dict)}
                    if isinstance(raw, dict)
                    else {}
                )
                try:
                    next_number = max(1, int(data.get("next_number") or 1))
                except (TypeError, ValueError):
                    next_number = 1
                if tickets:
                    biggest = max(int(t.get("number") or 0) for t in tickets.values())
                    next_number = max(next_number, biggest + 1)
                return {"next_number": next_number, "tickets": tickets}
    except Exception:
        pass
    return empty


def _save_tickets() -> None:
    try:
        TICKETS_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = bot.tickets
        tickets = data.get("tickets", {})
        if len(tickets) > 500:
            ordered = sorted(tickets.items(), key=lambda kv: kv[1].get("created_ts", 0))
            for key, _ in ordered[: len(tickets) - 500]:
                tickets.pop(key, None)
        tmp = TICKETS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(TICKETS_FILE)
    except Exception:
        pass


bot.tickets = _load_tickets()


def _ticket_by_message(message_id: int | None) -> dict | None:
    if message_id is None:
        return None
    ticket = bot.tickets.get("tickets", {}).get(str(message_id))
    return ticket if isinstance(ticket, dict) else None


def _ticket_by_thread(thread_id: int | None) -> dict | None:
    if thread_id is None:
        return None
    for ticket in bot.tickets.get("tickets", {}).values():
        if isinstance(ticket, dict) and int(ticket.get("thread_id") or 0) == int(thread_id):
            return ticket
    return None


def _find_ticket_role(guild: discord.Guild) -> discord.Role | None:
    for role in guild.roles:
        if role.name.strip().lower() == TICKET_ROLE_NAME.lower():
            return role
    return None


def _find_ticket_channel(guild: discord.Guild) -> discord.TextChannel | None:
    for channel in guild.text_channels:
        if channel.name.strip().lower() == TICKET_CHANNEL_NAME.lower():
            return channel
    return None


def _ticket_thread_channel(guild: discord.Guild) -> discord.TextChannel | None:
    """Канал, в котором создаётся приватная ветка тикета.

    Это канал с кнопкой «Создать тикет» (его видят авторы): Discord не даёт добавить в
    приватную ветку участника, у которого нет доступа к родительскому каналу.
    """
    panel_id = int(bot.tickets.get("panel_channel_id") or 0)
    if panel_id:
        channel = guild.get_channel(panel_id)
        if isinstance(channel, discord.TextChannel):
            return channel
    by_name = discord.utils.get(guild.text_channels, name=TICKET_PANEL_CHANNEL_NAME)
    if by_name is not None:
        return by_name
    return _find_ticket_channel(guild)


def _has_tech_role(member: discord.abc.User | discord.Member | None) -> bool:
    if not isinstance(member, discord.Member):
        return False
    return any(role.name.strip().lower() == TICKET_ROLE_NAME.lower() for role in member.roles)


def _can_handle_tickets(interaction: discord.Interaction) -> bool:
    """Принимать и закрывать тикеты может владелец/админ или участник с ролью «Технический»."""
    return _is_admin(interaction) or _has_tech_role(interaction.user)


def _ticket_status_line(ticket: dict) -> str:
    status = ticket.get("status")
    if status == "accepted":
        who = f"<@{ticket['accepted_by']}>" if ticket.get("accepted_by") else "сотрудник"
        line = f"✅ Принят: {who} • {_fmt_dt(ticket.get('accepted_ts'))}"
        if ticket.get("thread_id"):
            line += f" • ветка: <#{ticket['thread_id']}>"
        return line
    if status == "closed":
        who = f"<@{ticket['closed_by']}>" if ticket.get("closed_by") else "сотрудник"
        return f"🟢 Закрыт: {who} • {_fmt_dt(ticket.get('closed_ts'))}"
    return "⏳ Ожидает принятия — нажмите «Принять тикет» (роль «Технический»)."


def _ticket_embed(ticket: dict) -> discord.Embed:
    status = ticket.get("status")
    color = 0xF59E0B if status == "pending" else (0x16A34A if status == "accepted" else 0x64748B)
    embed = discord.Embed(
        title=f"🎫 Тикет #{ticket.get('number', '?')} — сообщение об ошибке",
        description=(ticket.get("details") or "—")[:4000],
        color=color,
    )
    user = bot.get_user(int(ticket.get("user_id", 0)))
    if user is not None and user.display_avatar is not None:
        embed.set_thumbnail(url=user.display_avatar.url)
    embed.add_field(name="Автор", value=f"<@{ticket['user_id']}> (`{ticket['user_id']}`)", inline=False)
    embed.add_field(name="Кратко", value=(ticket.get("summary") or "—")[:1000], inline=False)
    embed.add_field(name="Статус", value=_ticket_status_line(ticket), inline=False)
    embed.timestamp = datetime.fromtimestamp(ticket.get("created_ts", time.time()), tz=timezone.utc)
    return embed


def _ticket_accepted_dm_embed(
    ticket: dict, tech: discord.abc.User, thread_url: str, guild_name: str = ""
) -> discord.Embed:
    embed = discord.Embed(
        title=f"✅ Ваш тикет #{ticket.get('number', '?')} принят",
        description=(
            f"Тикет принял сотрудник **{tech.display_name}**. Открыта приватная ветка — "
            "перейдите в неё по кнопке ниже и опишите, что нужно сделать."
        ),
        color=0x16A34A,
    )
    embed.add_field(
        name="Тикет",
        value=f"#{ticket.get('number')} — {(ticket.get('summary') or '')[:200]}",
        inline=False,
    )
    embed.add_field(name="Принял", value=f"{tech.display_name} (`{tech.name}`)", inline=False)
    if thread_url:
        embed.add_field(name="Ветка тикета", value=f"[Открыть ветку]({thread_url})", inline=False)
    if guild_name:
        embed.set_footer(text=guild_name)
    embed.timestamp = discord.utils.utcnow()
    return embed


def _ticket_closed_dm_embed(
    ticket: dict, closer: discord.abc.User, guild_name: str = ""
) -> discord.Embed:
    embed = discord.Embed(
        title=f"Тикет #{ticket.get('number', '?')} закрыт",
        description=f"Ваш тикет закрыт сотрудником **{closer.display_name}**. Ветка и тикет удалены.",
        color=0x64748B,
    )
    embed.add_field(
        name="Тикет",
        value=f"#{ticket.get('number')} — {(ticket.get('summary') or '')[:200]}",
        inline=False,
    )
    if guild_name:
        embed.set_footer(text=guild_name)
    embed.timestamp = discord.utils.utcnow()
    return embed


def _ticket_thread_name(ticket: dict) -> str:
    summary = " ".join(str(ticket.get("summary") or "ошибка").split())
    slug = re.sub(r"[^\w\- ]", "", summary, flags=re.UNICODE)
    slug = "-".join(slug.split())[:50].strip("-").lower() or "ошибка"
    return f"тикет-{ticket.get('number', '?')}-{slug}"[:90]


def _disabled_ticket_view(label: str = "Принят") -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label=label,
            emoji="✅",
            style=discord.ButtonStyle.success,
            custom_id="ticket_accept",
            disabled=True,
        )
    )
    return view


class TicketModal(discord.ui.Modal, title="Сообщить об ошибке"):
    summary = discord.ui.TextInput(
        label="Кратко: что за ошибка",
        placeholder="Например: бот не отвечает в ветке",
        min_length=3,
        max_length=100,
    )
    details = discord.ui.TextInput(
        label="Опишите ошибку",
        style=discord.TextStyle.paragraph,
        placeholder="Что вы делали, что ожидали и что произошло…",
        min_length=5,
        max_length=1500,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message("Тикет можно создать только на сервере.", ephemeral=True)
            return
        channel = _find_ticket_channel(guild)
        if channel is None:
            await interaction.response.send_message(
                f"Не найден канал «#{TICKET_CHANNEL_NAME}» для тикетов. Попросите администратора выполнить /tickets_setup.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        summary = " ".join(str(self.summary).split())[:200]
        details = str(self.details).strip()[:1500]
        number = int(bot.tickets.get("next_number", 1))
        ticket = {
            "number": number,
            "guild_id": guild.id,
            "channel_id": channel.id,
            "user_id": member.id,
            "summary": summary,
            "details": details,
            "status": "pending",
            "created_ts": time.time(),
            "message_id": None,
            "thread_id": None,
            "accepted_by": None,
            "accepted_ts": None,
            "closed_by": None,
            "closed_ts": None,
        }
        role = _find_ticket_role(guild)
        ping = f"{role.mention} — " if role is not None else ""
        try:
            message = await channel.send(
                content=f"{ping}новый тикет #{number}",
                embed=_ticket_embed(ticket),
                view=TicketReviewView(),
                allowed_mentions=discord.AllowedMentions(roles=True, users=True),
            )
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.followup.send(f"Не удалось отправить тикет: {exc}", ephemeral=True)
            return
        ticket["message_id"] = message.id
        bot.tickets.setdefault("tickets", {})[str(message.id)] = ticket
        bot.tickets["next_number"] = number + 1
        _save_tickets()
        await interaction.followup.send(
            f"✅ Тикет #{number} создан.\n"
            "Он отправлен техническим специалистам. Когда его примут, вам придёт уведомление в личные сообщения "
            "от бота и откроется приватная ветка.",
            ephemeral=True,
        )


class TicketPanelView(discord.ui.View):
    """Кнопка «Создать тикет» в канале «ошибки»."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Создать тикет",
        emoji="📝",
        style=discord.ButtonStyle.primary,
        custom_id="ticket_create",
    )
    async def create(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Тикет можно создать только на сервере.", ephemeral=True)
            return
        await interaction.response.send_modal(TicketModal())


class TicketReviewView(discord.ui.View):
    """Кнопка «Принять тикет» под тикетом в канале «тикеты»."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Принять тикет",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="ticket_accept",
    )
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await _handle_ticket_accept(interaction)


class TicketThreadView(discord.ui.View):
    """Кнопка «Решено» в приватной ветке тикета."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Решено",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="ticket_resolve",
    )
    async def resolve(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await _handle_ticket_resolve(interaction)


async def _handle_ticket_accept(interaction: discord.Interaction) -> None:
    if not _can_handle_tickets(interaction):
        await interaction.response.send_message(
            f"Принимать тикеты может только сотрудник с ролью «{TICKET_ROLE_NAME}» или администратор.",
            ephemeral=True,
        )
        return
    message = interaction.message
    ticket = _ticket_by_message(message.id if message is not None else None)
    if ticket is None:
        await interaction.response.send_message("Тикет не найден в базе бота.", ephemeral=True)
        return
    status = ticket.get("status")
    if status == "accepted":
        await interaction.response.send_message(
            f"Тикет уже принят: <@{ticket.get('accepted_by')}>.", ephemeral=True
        )
        return
    if status == "closed":
        await interaction.response.send_message("Тикет уже закрыт.", ephemeral=True)
        return
    try:
        await interaction.response.defer(ephemeral=True, thinking=True)
    except discord.NotFound:
        return
    guild = bot.get_guild(int(ticket.get("guild_id", 0))) or interaction.guild
    if guild is None:
        await interaction.followup.send("Сервер недоступен.", ephemeral=True)
        return
    thread_parent = _ticket_thread_channel(guild)
    if thread_parent is None:
        await interaction.followup.send(
            f"Не найден канал для ветки тикета («#{TICKET_PANEL_CHANNEL_NAME}» или «#{TICKET_CHANNEL_NAME}»).",
            ephemeral=True,
        )
        return
    author: discord.Member | None = guild.get_member(int(ticket["user_id"]))
    if author is None:
        try:
            author = await guild.fetch_member(int(ticket["user_id"]))
        except (discord.NotFound, discord.HTTPException):
            author = None
    tech = interaction.user
    try:
        thread = await thread_parent.create_thread(
            name=_ticket_thread_name(ticket),
            type=discord.ChannelType.private_thread,
            auto_archive_duration=1440,
            invitable=False,
            reason=f"Тикет #{ticket.get('number')} принят",
        )
    except (discord.Forbidden, discord.HTTPException, TypeError) as exc:
        await interaction.followup.send(f"Не удалось создать приватную ветку: {exc}", ephemeral=True)
        return
    author_added = False
    if author is not None:
        try:
            await thread.add_user(author)
            author_added = True
        except (discord.Forbidden, discord.HTTPException):
            author_added = False
    try:
        await thread.add_user(tech)
    except (discord.Forbidden, discord.HTTPException):
        pass
    ticket["status"] = "accepted"
    ticket["accepted_by"] = tech.id
    ticket["accepted_ts"] = time.time()
    ticket["thread_id"] = thread.id
    _save_tickets()
    try:
        await message.edit(embed=_ticket_embed(ticket), view=_disabled_ticket_view())
    except (discord.Forbidden, discord.HTTPException):
        pass
    try:
        await thread.send(
            content=(
                f"<@{ticket['user_id']}> {tech.mention} — тикет #{ticket.get('number')} принят. "
                "Напишите здесь, что нужно сделать; когда вопрос решён, нажмите «Решено»."
            ),
            embed=_ticket_embed(ticket),
            view=TicketThreadView(),
            allowed_mentions=discord.AllowedMentions(users=True),
        )
    except (discord.Forbidden, discord.HTTPException):
        pass
    thread_url = f"https://discord.com/channels/{guild.id}/{thread.id}"
    dm_sent = False
    if author is not None:
        dm_sent = await _send_dm(
            author.id,
            _ticket_accepted_dm_embed(ticket, tech, thread_url, guild.name),
        )
    text = f"✅ Тикет #{ticket.get('number')} принят. Приватная ветка: {thread.mention}."
    if not author_added:
        text += "\n⚠️ Автора нет на сервере или его не удалось добавить в ветку — напишите ему сами."
    text += (
        "\nАвтору отправлено уведомление в личные сообщения."
        if dm_sent
        else "\n⚠️ Автору не удалось написать в ЛС (закрыты личные сообщения) — сообщите ему сами."
    )
    await interaction.followup.send(text, ephemeral=True)


async def _handle_ticket_resolve(interaction: discord.Interaction) -> None:
    channel = interaction.channel
    if not isinstance(channel, discord.Thread):
        await interaction.response.send_message("Кнопка работает только в ветке тикета.", ephemeral=True)
        return
    ticket = _ticket_by_thread(channel.id)
    if ticket is None:
        await interaction.response.send_message("Тикет не найден в базе бота.", ephemeral=True)
        return
    if ticket.get("status") != "accepted":
        await interaction.response.send_message("Тикет уже закрыт.", ephemeral=True)
        return
    member = interaction.user
    is_author = member.id == int(ticket.get("user_id", 0))
    if not (is_author or _can_handle_tickets(interaction)):
        await interaction.response.send_message(
            "Закрыть тикет может его автор или сотрудник с ролью «Технический».", ephemeral=True
        )
        return
    try:
        await interaction.response.defer(ephemeral=True, thinking=True)
    except discord.NotFound:
        return
    ticket["status"] = "closed"
    ticket["closed_by"] = member.id
    ticket["closed_ts"] = time.time()
    _save_tickets()
    guild = bot.get_guild(int(ticket.get("guild_id", 0))) or interaction.guild
    guild_name = getattr(guild, "name", "") or ""
    if not is_author:
        await _send_dm(int(ticket["user_id"]), _ticket_closed_dm_embed(ticket, member, guild_name))
    try:
        await interaction.followup.send(
            f"✅ Тикет #{ticket.get('number')} закрыт. Ветка и тикет удаляются…", ephemeral=True
        )
    except (discord.Forbidden, discord.HTTPException):
        pass
    ticket_channel = bot.get_channel(int(ticket.get("channel_id", 0)))
    try:
        await channel.delete(reason=f"Тикет #{ticket.get('number')} решён")
    except (discord.Forbidden, discord.HTTPException) as exc:
        try:
            await interaction.followup.send(f"Не удалось удалить ветку: {exc}", ephemeral=True)
        except (discord.Forbidden, discord.HTTPException):
            pass
    if isinstance(ticket_channel, discord.TextChannel) and ticket.get("message_id"):
        try:
            ticket_message = await ticket_channel.fetch_message(int(ticket["message_id"]))
            await ticket_message.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass


async def _ensure_ticket_role(guild: discord.Guild) -> discord.Role:
    role = _find_ticket_role(guild)
    if role is None:
        role = await guild.create_role(
            name=TICKET_ROLE_NAME,
            colour=discord.Colour.from_rgb(155, 89, 182),
            mentionable=True,
            reason="Роль для работы с тикетами об ошибках",
        )
    return role


async def _setup_ticket_channel(guild: discord.Guild, role: discord.Role) -> discord.TextChannel:
    channel = _find_ticket_channel(guild)
    me = guild.me
    if channel is None:
        category = discord.utils.get(guild.categories, name="🆘 ПОМОЩНИК")
        overwrites: dict = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            role: discord.PermissionOverwrite(
                view_channel=True,
                read_message_history=True,
                send_messages=True,
                embed_links=True,
                attach_files=True,
                add_reactions=True,
                use_external_emojis=True,
                create_private_threads=True,
                send_messages_in_threads=True,
            ),
        }
        if me is not None:
            overwrites[me] = discord.PermissionOverwrite(
                view_channel=True,
                read_message_history=True,
                send_messages=True,
                embed_links=True,
                attach_files=True,
                add_reactions=True,
                manage_messages=True,
                create_private_threads=True,
                manage_threads=True,
                send_messages_in_threads=True,
            )
        channel = await guild.create_text_channel(
            TICKET_CHANNEL_NAME,
            category=category,
            overwrites=overwrites,
            topic="Тикеты об ошибках: новый тикет ждёт, пока сотрудник с ролью «Технический» нажмёт «Принять тикет».",
            reason="Канал для тикетов об ошибках",
        )
    else:
        try:
            await channel.set_permissions(
                guild.default_role,
                view_channel=False,
                reason="Тикеты видят только сотрудники с ролью «Технический»",
            )
            await channel.set_permissions(
                role,
                view_channel=True,
                read_message_history=True,
                send_messages=True,
                embed_links=True,
                attach_files=True,
                add_reactions=True,
                use_external_emojis=True,
                create_private_threads=True,
                send_messages_in_threads=True,
                reason="Сотрудникам с ролью «Технический» нужен доступ к тикетам",
            )
            if me is not None:
                await channel.set_permissions(
                    me,
                    view_channel=True,
                    read_message_history=True,
                    send_messages=True,
                    embed_links=True,
                    attach_files=True,
                    add_reactions=True,
                    manage_messages=True,
                    create_private_threads=True,
                    manage_threads=True,
                    send_messages_in_threads=True,
                    reason="Боту нужны права для веток тикетов",
                )
        except (discord.Forbidden, discord.HTTPException):
            pass
    return channel


@app_commands.describe(member="Кому выдать роль «Технический» (необязательно)")
@bot.tree.command(name="tickets_setup", description="Создать роль «Технический» и канал «тикеты» для ошибок (админы)")
async def tickets_setup(interaction: discord.Interaction, member: discord.Member | None = None) -> None:
    if not _is_admin(interaction):
        await interaction.response.send_message("Нужны права управлять сервером.", ephemeral=True)
        return
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        role = await _ensure_ticket_role(guild)
        channel = await _setup_ticket_channel(guild, role)
        if member is not None:
            await member.add_roles(role, reason="Роль «Технический» для работы с тикетами")
    except (discord.Forbidden, discord.HTTPException) as exc:
        await interaction.followup.send(f"Не удалось настроить тикеты: {exc}", ephemeral=True)
        return
    text = (
        f"Тикеты готовы: роль {role.mention}, канал {channel.mention}.\n"
        f"Опубликуйте кнопку «Создать тикет» командой `/ticket_panel` в канале «#{TICKET_PANEL_CHANNEL_NAME}» или любом другом."
    )
    if member is not None:
        text += f"\nРоль выдана участнику {member.mention}."
    await interaction.followup.send(text, ephemeral=True)


@app_commands.describe(channel="Канал, в который отправить кнопку «Создать тикет» (по умолчанию — текущий)")
@bot.tree.command(name="ticket_panel", description="Опубликовать кнопку «Создать тикет» для сообщений об ошибках (админы)")
async def ticket_panel(interaction: discord.Interaction, channel: discord.TextChannel | None = None) -> None:
    if not _is_admin(interaction):
        await interaction.response.send_message("Нужны права управлять сервером.", ephemeral=True)
        return
    target = channel or interaction.channel
    if not isinstance(target, discord.TextChannel):
        await interaction.response.send_message("Нужен текстовый канал для публикации.", ephemeral=True)
        return
    embed = discord.Embed(
        title="🐞 Нашли ошибку?",
        description=(
            "Нажмите «Создать тикет» и опишите ошибку в форме.\n\n"
            "После отправки тикет появится у технических специалистов. Когда сотрудник с ролью «Технический» нажмёт "
            "«Принять тикет», вам придёт уведомление в личные сообщения и откроется приватная ветка, где вы вдвоём "
            "разберётесь с проблемой. Когда всё решено — нажмите в ветке «Решено»: тикет и ветка закроются и удалятся."
        ),
        color=0xB91C1C,
    )
    await target.send(embed=embed, view=TicketPanelView())
    bot.tickets["panel_channel_id"] = target.id
    _save_tickets()
    await interaction.response.send_message(f"Кнопка «Создать тикет» опубликована в {target.mention}.", ephemeral=True)


@app_commands.describe(member="Кому выдать роль «Технический»")
@bot.tree.command(name="ticket_role", description="Выдать роль «Технический» участнику (админы)")
async def ticket_role(interaction: discord.Interaction, member: discord.Member) -> None:
    if not _is_admin(interaction):
        await interaction.response.send_message("Нужны права управлять сервером.", ephemeral=True)
        return
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        role = await _ensure_ticket_role(guild)
        await member.add_roles(role, reason="Роль «Технический» для работы с тикетами")
    except (discord.Forbidden, discord.HTTPException) as exc:
        await interaction.followup.send(f"Не удалось выдать роль: {exc}", ephemeral=True)
        return
    await interaction.followup.send(
        f"Роль {role.mention} выдана участнику {member.mention}.", ephemeral=True
    )


async def _setup_hook() -> None:
    bot.add_view(ApplicationView())
    bot.add_view(ApplicationReviewView())
    bot.add_view(ClearThreadView())
    bot.add_view(TicketPanelView())
    bot.add_view(TicketReviewView())
    bot.add_view(TicketThreadView())


bot.setup_hook = _setup_hook


@app_commands.describe(channel="Канал, в который отправить кнопку заявки (по умолчанию — текущий)")
@bot.tree.command(name="apply_panel", description="Опубликовать форму «Подать заявку» (админы)")
async def apply_panel(interaction: discord.Interaction, channel: discord.TextChannel | None = None) -> None:
    if not _is_admin(interaction):
        await interaction.response.send_message("Нужны права управлять сервером.", ephemeral=True)
        return
    target = channel or interaction.channel
    embed = discord.Embed(
        title="📝 Заявка на ассистента",
        description=(
            "Нажмите кнопку ниже и заполните короткую форму:\n"
            "• выбор сервера Majestic RP (Orlando, Boston, …);\n"
            "• ник и статик;\n"
            "• ответы на вопросы.\n\n"
            "После отправки заявка попадёт к модератору. Если её одобрят, бот выдаст роль вашего сервера "
            "и роль «Ассистент», а ник на сервере станет вида `Orl | Jonir Everhart | 166084`. "
            "Если отклонят — причина придёт вам в личные сообщения от бота."
        ),
        color=0xB91C1C,
    )
    await target.send(embed=embed, view=ApplicationView())
    await interaction.response.send_message(f"Кнопка заявки опубликована в {target.mention}.", ephemeral=True)


async def _ensure_moderator_role(guild: discord.Guild) -> discord.Role:
    role = await _ensure_role(guild, MODERATOR_ROLE_NAME, "Роль для рассмотрения заявок")
    log_channel = discord.utils.get(guild.text_channels, name=APPLY_LOG_CHANNEL_NAME)
    if log_channel is not None and role not in log_channel.overwrites:
        try:
            await log_channel.set_permissions(
                role,
                view_channel=True,
                read_message_history=True,
                send_messages=True,
                embed_links=True,
                add_reactions=True,
                reason="Модератору нужен доступ к заявкам в логе",
            )
        except (discord.Forbidden, discord.HTTPException):
            pass
    return role


@app_commands.describe(member="Кому выдать роль «Модератор» (необязательно)")
@bot.tree.command(name="moderator", description="Создать роль «Модератор» и выдать её участнику (админы)")
async def moderator_cmd(interaction: discord.Interaction, member: discord.Member | None = None) -> None:
    if not _is_admin(interaction):
        await interaction.response.send_message("Нужны права управлять сервером.", ephemeral=True)
        return
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        role = await _ensure_moderator_role(guild)
        if member is not None:
            await member.add_roles(role, reason="Роль модератора заявок")
    except (discord.Forbidden, discord.HTTPException) as exc:
        await interaction.followup.send(f"Не удалось выдать роль: {exc}", ephemeral=True)
        return
    text = (
        f"Роль {role.mention} готова: модераторы с ней могут принимать и отклонять заявки "
        f"в канале «#{APPLY_LOG_CHANNEL_NAME}»."
    )
    if member is not None:
        text += f"\nРоль выдана участнику {member.mention}."
    else:
        text += "\nЧтобы выдать её — вызовите `/moderator` и выберите участника (или назначьте роль в настройках сервера)."
    await interaction.followup.send(text, ephemeral=True)


WEB_DIR = Path(os.getenv("WEB_DIR", str(BASE_DIR.parent / "majestic-rp-web"))).resolve()
WEB_PORT = int(os.getenv("WEB_PORT", "3000"))
WEB_LOG = BASE_DIR / "web-server.log"
web_proc: subprocess.Popen | None = None
web_started_at: float | None = None


def _port_open(port: int = WEB_PORT) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def _pid_on_port(port: int = WEB_PORT) -> int | None:
    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True, text=True, timeout=10,
            encoding="cp866", errors="replace",
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[3].upper() == "LISTENING":
            local = parts[1]
            if local.endswith(f":{port}"):
                try:
                    return int(parts[4])
                except ValueError:
                    continue
    return None


def _web_rules_count() -> int | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{WEB_PORT}/api/chat", timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            val = data.get("rules")
            return int(val) if isinstance(val, (int, float)) else None
    except Exception:
        return None


def _start_web() -> tuple[bool, str]:
    global web_proc, web_started_at
    if _port_open():
        pid = _pid_on_port()
        return False, f"Сервер уже запущен (PID {pid or 'неизвестен'}): http://localhost:{WEB_PORT}"
    if not WEB_DIR.exists():
        return False, f"Папка сайта не найдена: {WEB_DIR}"
    if not (WEB_DIR / ".next").exists():
        return False, "Сайт не собран: выполните `npm run build` в папке majestic-rp-web."
    npm = shutil.which("npm.cmd") or shutil.which("npm") or "npm"
    log_file = WEB_LOG.open("a", encoding="utf-8")
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(
            ["cmd", "/c", "npm run start"],
            cwd=str(WEB_DIR),
            stdout=log_file,
            stderr=subprocess.STDOUT,
            creationflags=flags,
            stdin=subprocess.DEVNULL,
        )
    except OSError as exc:
        log_file.close()
        return False, f"Не удалось запустить процесс: {exc}"
    web_proc = proc
    web_started_at = time.time()
    for _ in range(40):
        time.sleep(0.5)
        if _port_open():
            return True, f"Сайт запущен: http://localhost:{WEB_PORT} (PID {proc.pid})"
        if proc.poll() is not None:
            return False, "Процесс завершился с ошибкой. Смотрите web-server.log."
    return False, "Процесс запущен, но порт пока не отвечает. Проверьте /server status."


def _stop_web() -> tuple[bool, str]:
    global web_proc, web_started_at
    pid = _pid_on_port()
    if pid is None and web_proc is not None and web_proc.poll() is None:
        pid = web_proc.pid
    if pid is None:
        web_proc = None
        web_started_at = None
        return False, "Сервер не запущен."
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15)
    for _ in range(20):
        time.sleep(0.3)
        if not _port_open():
            break
    alive = _port_open()
    web_proc = None
    web_started_at = None
    if alive:
        return False, f"Не удалось остановить процесс PID {pid}."
    return True, f"Сервер остановлен (PID {pid})."


def _web_status_text() -> str:
    pid = _pid_on_port()
    if not _port_open():
        return f"Сервер не запущен. Порт {WEB_PORT} свободен."
    rules = _web_rules_count()
    uptime = ""
    if web_started_at is not None and pid is not None:
        secs = int(time.time() - web_started_at)
        uptime = f", запущен {secs // 3600} ч {secs % 3600 // 60} мин назад"
    rules_part = f", статей в базе: {rules}" if rules is not None else ", API пока не отвечает"
    return f"Сервер работает: http://localhost:{WEB_PORT} (PID {pid}{uptime}{rules_part})."


server_group = app_commands.Group(
    name="server",
    description="Запускатель веб-сервера сайта (админы и владелец бота)",
    allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
    allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
)


@server_group.command(name="start", description="Запустить веб-сервер сайта")
async def server_start(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await interaction.response.send_message("Нужны права управлять сервером.", ephemeral=True)
        return
    await interaction.response.defer(thinking=True)
    ok, text = await asyncio.to_thread(_start_web)
    await interaction.followup.send(("Сервер запущен. " if ok else "") + text)


@server_group.command(name="stop", description="Остановить веб-сервер сайта")
async def server_stop(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await interaction.response.send_message("Нужны права управлять сервером.", ephemeral=True)
        return
    await interaction.response.defer(thinking=True)
    ok, text = await asyncio.to_thread(_stop_web)
    await interaction.followup.send(text)


@server_group.command(name="restart", description="Перезапустить веб-сервер сайта")
async def server_restart(interaction: discord.Interaction) -> None:
    if not _is_admin(interaction):
        await interaction.response.send_message("Нужны права управлять сервером.", ephemeral=True)
        return
    await interaction.response.defer(thinking=True)
    await asyncio.to_thread(_stop_web)
    ok, text = await asyncio.to_thread(_start_web)
    await interaction.followup.send(("Перезапуск. " if ok else "") + text)


@server_group.command(name="status", description="Статус веб-сервера сайта")
async def server_status(interaction: discord.Interaction) -> None:
    text = await asyncio.to_thread(_web_status_text)
    await interaction.response.send_message(text, ephemeral=True)


for _extra_cmd in (rules_add, rules_import, rules_delete, rules_stats):
    bot.tree.add_command(_extra_cmd)

if WEB_DIR.exists():
    bot.tree.add_command(server_group)


@bot.event
async def on_ready() -> None:
    try:
        await bot.tree.sync()
        print("Глобальные команды синхронизированы (user install)")
    except Exception as exc:
        print(f"Не удалось синхронизировать глобальные команды: {exc}")
    for guild in bot.guilds:
        try:
            bot.tree.copy_global_to(guild=guild)
            await bot.tree.sync(guild=guild)
            print(f"Команды синхронизированы для сервера {guild.name} ({guild.id})")
        except Exception as exc:
            print(f"Не удалось синхронизировать команды для {guild.name}: {exc}")
    print(f"Бот запущен как {bot.user} (id {bot.user.id}), правил в базе: {len(bot.rules)}")


def main() -> None:
    token = (os.getenv("DISCORD_TOKEN") or os.getenv("DISCORD_BOT_TOKEN") or "").strip()
    if not token:
        raise SystemExit("Нет DISCORD_TOKEN (или DISCORD_BOT_TOKEN). Скопируй .env.example в .env и вставь токен бота.")
    bot.run(token)


if __name__ == "__main__":
    main()

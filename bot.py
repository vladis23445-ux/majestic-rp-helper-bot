import asyncio
import json
import os
import shutil
import socket
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

import store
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


def _answer_embed(question: str, limit: int = 3, context: list | None = None) -> tuple[discord.Embed | None, list[str]]:
    hits = bot.index.search(question, limit, context)
    if not hits:
        return None, []
    ids = [rule.id for rule, _ in hits]
    embed = discord.Embed(
        title="Ответ по правилам Majestic RP · Orlando",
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
            body = excerpt(rule.text, question, width=480)
        field_value = body
        if rule.url:
            field_value = f"{body}\n\n[Открыть статью на форуме]({rule.url})"
        embed.add_field(name=rule.title[:250], value=field_value[:MAX_FIELD_CHARS] or "—", inline=False)
    if context:
        embed.set_footer(text="Ответ по статье из контекста · переспросить можно ответом на сообщение")
    else:
        embed.set_footer(
            text=f"Поиск по {len(bot.rules)} правилам: УК, АК, ДК, ПК, гос. организации, ограбления и похищения · сервер Orlando"
        )
    return embed, ids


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
    embed, ids = await asyncio.to_thread(_answer_embed, question, 3, context)
    view = ClearThreadView() if isinstance(target, discord.Thread) else None
    if embed is None:
        sent = await target.send(
            f"{mention}, в базе не нашлось подходящей статьи. "
            "Попробуйте назвать статью или термин иначе — например, «оскорбление представителя власти», "
            "«порядок задержания», «кража».",
            view=view,
        )
    else:
        sent = await target.send(content=f"{mention}, вот что нашлось:", embed=embed, view=view)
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
    embed, _ = await asyncio.to_thread(_answer_embed, question)
    if embed is None:
        await interaction.followup.send(
            "В локальной базе ничего не нашлось. Назовите статью или термин иначе, либо добавьте правило через /rules_add.",
            ephemeral=True,
        )
        return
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
APPLY_CHANNEL_NAME = "заявка"
APPLY_LOG_CHANNEL_NAME = "заявки-лог"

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
        await interaction.response.defer(ephemeral=True, thinking=True)
        formatted = _format_application_nick(self.server, nick_value, static_digits)
        try:
            server_role = await _ensure_role(guild, self.server, "Заявка на ассистента")
            assistant_role = await _ensure_role(guild, ASSISTANT_ROLE_NAME, "Заявка на ассистента")
            await member.add_roles(server_role, assistant_role, reason="Заявка на ассистента")
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.followup.send(
                f"Не удалось выдать роли: {exc}. Сообщите администрации.", ephemeral=True
            )
            return

        nick_note = ""
        try:
            await member.edit(nick=formatted, reason="Формат никнейма ассистента")
        except discord.Forbidden:
            nick_note = (
                "\n\n⚠️ Ник автоматически изменить не получилось: Discord не позволяет ботам менять ник "
                f"владельцу сервера (или не хватает прав). Смените его вручную в профиле сервера: `{formatted}`"
            )
        except discord.HTTPException as exc:
            nick_note = f"\n\n⚠️ Ник не изменён: {exc}. Попробуйте вручную: `{formatted}`"

        embed = discord.Embed(title="Новая заявка на ассистента", color=0xB91C1C)
        embed.set_thumbnail(url=member.display_avatar.url)
        embed.add_field(name="Участник", value=f"{member.mention} (`{member.id}`)", inline=False)
        embed.add_field(name="Сервер", value=f"{self.server} (тег `{SERVER_TAGS.get(self.server, '')}`)", inline=True)
        embed.add_field(name="Ник на сервере", value=formatted, inline=True)
        embed.add_field(name="Почему хочет стать ассистентом", value=str(self.why)[:1000] or "—", inline=False)
        embed.add_field(name="Опыт (фракции, должности)", value=str(self.experience)[:1000] or "—", inline=False)
        embed.timestamp = discord.utils.utcnow()
        log_channel = discord.utils.get(guild.text_channels, name=APPLY_LOG_CHANNEL_NAME)
        if log_channel is not None:
            try:
                await log_channel.send(embed=embed)
            except discord.HTTPException:
                pass

        await interaction.followup.send(
            "✅ Заявка принята!\n"
            f"• Сервер: **{self.server}**\n"
            f"• Ник на сервере: **{formatted}**\n"
            f"• Выданы роли: {server_role.mention} и {assistant_role.mention}"
            + nick_note,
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


async def _setup_hook() -> None:
    bot.add_view(ApplicationView())
    bot.add_view(ClearThreadView())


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
            "После отправки бот сам выдаст роль вашего сервера и доступ, "
            "а ник на сервере станет вида `Orl | Jonir Everhart | 166084`."
        ),
        color=0xB91C1C,
    )
    await target.send(embed=embed, view=ApplicationView())
    await interaction.response.send_message(f"Кнопка заявки опубликована в {target.mention}.", ephemeral=True)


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
    except (discord.Forbidden, discord.HTTPException) as exc:
        print(f"Не удалось синхронизировать глобальные команды: {exc}")
    for guild in bot.guilds:
        bot.tree.copy_global_to(guild=guild)
        await bot.tree.sync(guild=guild)
        print(f"Команды синхронизированы для сервера {guild.name} ({guild.id})")
    print(f"Бот запущен как {bot.user} (id {bot.user.id}), правил в базе: {len(bot.rules)}")


def main() -> None:
    token = (os.getenv("DISCORD_TOKEN") or os.getenv("DISCORD_BOT_TOKEN") or "").strip()
    if not token:
        raise SystemExit("Нет DISCORD_TOKEN (или DISCORD_BOT_TOKEN). Скопируй .env.example в .env и вставь токен бота.")
    bot.run(token)


if __name__ == "__main__":
    main()

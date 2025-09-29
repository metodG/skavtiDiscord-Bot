# bot.py
# --------------------------------
# Funkcija:
# - Ko je bot omenjen, zbere cilje: @user + vsi člani @role (brez botov, brez avtorja in bota).
# - Velja KATERIKOLI emoji na TVOJEM (sprožilnem) sporočilu.
# - Pošilja DM opomnike 1x na dan ob isti uri (iz .env), dokler ne reagirajo.
# - VSE pomembne akcije in VSA poslana sporočila logira v KONZOLO (python logging).
#
# Namestitev paketov:
#   pip install discord.py python-dotenv
# (po potrebi na Windows)
#   pip install tzdata
#
# .env primer:
#   DISCORD_TOKEN=TV0J_B0T_T0KEN
#   NUDGE_DAILY_HOUR=9
#   NUDGE_DAILY_MINUTE=0
#   NUDGE_TIMEZONE=Europe/Ljubljana

import asyncio
import logging
import os
from datetime import datetime, timedelta, time
from typing import Dict, Set, List, Optional, Union

import discord
from discord import Message, RawReactionActionEvent, Role
from dotenv import load_dotenv
from zoneinfo import ZoneInfo

# ---------- Logging nastavitev (konzola) ----------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("nudger")

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")

# ---- Samo časovne nastavitve iz .env ----
def to_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except Exception:
        return default

NUDGE_DAILY_HOUR   = to_int("NUDGE_DAILY_HOUR", 9)      # 0-23
NUDGE_DAILY_MINUTE = to_int("NUDGE_DAILY_MINUTE", 0)     # 0-59
NUDGE_TIMEZONE     = os.getenv("NUDGE_TIMEZONE", "Europe/Ljubljana")

HINT_EMOJI = "👍"  # vizualni namig na tvojem sporočilu

# ---- Intents ----
intents = discord.Intents.default()
intents.message_content = True
intents.members = True          # za @role -> člani (vklopi tudi v Developer Portalu)
if hasattr(intents, "reactions"):
    intents.reactions = True
else:
    if hasattr(intents, "guild_reactions"):
        intents.guild_reactions = True
    if hasattr(intents, "dm_reactions"):
        intents.dm_reactions = True

client = discord.Client(intents=intents)

ChannelType = Union[discord.TextChannel, discord.Thread]

# ---- Model kampanje ----
class NudgeCampaign:
    """Reakcije veljajo na 'trigger' (uporabnikovo) sporočilo."""
    def __init__(self, trigger_message: Message, targets: Set[int]):
        self.trigger_message_id: int = trigger_message.id
        self.channel_id: int = trigger_message.channel.id
        self.guild_id: int = trigger_message.guild.id if isinstance(trigger_message.channel, discord.abc.GuildChannel) else 0
        self.targets: Set[int] = set(targets)
        self.reacted: Set[int] = set()
        self.stop_event: asyncio.Event = asyncio.Event()
        self.task: Optional[asyncio.Task] = None

    @property
    def all_done(self) -> bool:
        return len(self.reacted) >= len(self.targets)

    def mark_reacted(self, user_id: int) -> None:
        if user_id in self.targets:
            self.reacted.add(user_id)

    def pending_targets(self) -> Set[int]:
        return {uid for uid in self.targets if uid not in self.reacted}

campaigns: Dict[int, NudgeCampaign] = {}  # ključ = trigger_message_id

# ---- Pomožne ----
async def safe_send(channel: ChannelType, content: str) -> Optional[Message]:
    """Pošlji sporočilo v kanal/thread in zalogiraj v konzolo."""
    try:
        msg = await channel.send(content)
        log.info(
            "Sent CHANNEL message | guild=%s channel=%s msg_id=%s len=%s",
            getattr(channel.guild, "id", None) if hasattr(channel, "guild") else None,
            channel.id,
            msg.id,
            len(content),
        )
        return msg
    except Exception as ex:
        log.exception("CHANNEL send error: %s", ex)
        return None

async def try_add_reaction(msg: Message, emoji: str) -> None:
    try:
        await msg.add_reaction(emoji)
        log.info("Added reaction '%s' to trigger message_id=%s", emoji, msg.id)
    except Exception as ex:
        log.exception("Add reaction error: %s", ex)

async def dm_user(user_id: int, text: str) -> bool:
    """Pošlji DM in zalogiraj v konzolo (success/fail)."""
    try:
        user = client.get_user(user_id) or await client.fetch_user(user_id)
        sent = await user.send(text)
        log.info("Sent DM | to_user=%s dm_msg_id=%s len=%s", user_id, sent.id, len(text))
        return True
    except discord.Forbidden:
        log.warning("DM forbidden | to_user=%s (morda onemogočen DM)", user_id)
        return False
    except Exception as ex:
        log.exception("DM error to_user=%s: %s", user_id, ex)
        return False

def mention_from_id(uid: int) -> str:
    return f"<@{uid}>"

def jump_link(guild_id: int, channel_id: int, message_id: int) -> str:
    return f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"

def seconds_until_next_run(hour: int, minute: int, tz: ZoneInfo) -> int:
    """Koliko sekund do naslednjega termina 'danes ob HH:MM' ali 'jutri', v dani časovni coni."""
    now = datetime.now(tz)
    target_today = datetime.combine(now.date(), time(hour=hour, minute=minute), tzinfo=tz)
    if now >= target_today:
        target_today = target_today + timedelta(days=1)
    delta = target_today - now
    return max(1, int(delta.total_seconds()))

async def collect_role_member_ids_via_fetch(guild: discord.Guild, roles: List[Role],
                                            exclude_ids: Set[int]) -> Set[int]:
    role_ids = {r.id for r in roles}
    result: Set[int] = set()
    async for m in guild.fetch_members(limit=None):
        if m.bot or m.id in exclude_ids:
            continue
        if any(role.id in role_ids for role in m.roles):
            result.add(m.id)
    return result

async def collect_targets_from_message(message: Message) -> Set[int]:
    """@user + člani @role; brez botov, brez avtorja in bota; brez duplikatov."""
    assert message.guild is not None
    author_id = message.author.id
    bot_id = client.user.id

    users: Set[int] = {
        u.id for u in message.mentions
        if (not getattr(u, "bot", False)) and u.id not in {author_id, bot_id}
    }

    roles: List[Role] = list(message.role_mentions)
    if roles:
        try:
            fetched = await collect_role_member_ids_via_fetch(message.guild, roles, exclude_ids={author_id, bot_id})
            users |= fetched
        except Exception as ex:
            log.warning("Role fetch warning: %s; fallback role.members", ex)
            for role in roles:
                for m in role.members:
                    if not m.bot and m.id not in {author_id, bot_id}:
                        users.add(m.id)

    return users

# ---- DNEVNI DM opomniki (log v konzolo) ----
async def run_campaign(c: NudgeCampaign):
    tz = ZoneInfo(NUDGE_TIMEZONE)
    step_sec = 5
    reminder_count = 0

    try:
        log.info(
            "Campaign start | guild=%s channel=%s trigger_id=%s targets=%s schedule=%02d:%02d %s",
            c.guild_id, c.channel_id, c.trigger_message_id, len(c.targets),
            NUDGE_DAILY_HOUR, NUDGE_DAILY_MINUTE, NUDGE_TIMEZONE
        )

        while not c.all_done and not c.stop_event.is_set():
            secs = seconds_until_next_run(NUDGE_DAILY_HOUR, NUDGE_DAILY_MINUTE, tz)
            log.info("Sleeping until next daily reminder in ~%s seconds", secs)

            waited = 0
            while waited < secs:
                if c.all_done or c.stop_event.is_set():
                    break
                to_sleep = min(step_sec, secs - waited)
                await asyncio.sleep(to_sleep)
                waited += to_sleep
            if c.all_done or c.stop_event.is_set():
                break

            pending_ids = list(c.pending_targets())
            log.info("Reminder tick | pending=%s", len(pending_ids))
            if not pending_ids:
                break

            reminder_count += 1
            link = jump_link(c.guild_id, c.channel_id, c.trigger_message_id)

            failed: List[int] = []
            for uid in pending_ids:
                ok = await dm_user(
                    uid,
                    (
                        f"Opomnik #{reminder_count}: prosim reagiraj z emojijem "
                        f"na to sporočilo v kanalu:\n{link}\n\n"
                        "Ko reagiraš, opomnikov ne bo več."
                    )
                )
                if not ok:
                    failed.append(uid)

            if failed:
                channel = client.get_channel(c.channel_id)
                if isinstance(channel, (discord.TextChannel, discord.Thread)):
                    text = (
                        "Nekaterim ne morem poslati DM (verjetno onemogočen DM za ta strežnik): "
                        + " ".join(mention_from_id(uid) for uid in failed)
                        + "\nProsimo, omogočite DM-je ali reagirajte z emojijem na sprožilno sporočilo."
                    )
                    await safe_send(channel, text)
                log.warning("DM failed for %s users: %s", len(failed), failed)

        channel = client.get_channel(c.channel_id)
        if isinstance(channel, (discord.TextChannel, discord.Thread)):
            if c.all_done:
                await safe_send(channel, "🎉 Vsi so reagirali. Končano.")
                log.info("Campaign end | ALL DONE")
            else:
                await safe_send(channel, "🛑 Opominjanje zaključeno.")
                log.info("Campaign end | STOPPED (not all reacted)")
    except asyncio.CancelledError:
        log.info("Campaign cancelled")
    except Exception as ex:
        channel = client.get_channel(c.channel_id)
        if isinstance(channel, (discord.TextChannel, discord.Thread)):
            await safe_send(channel, f"⚠️ Napaka pri opominjanju: {ex}")
        log.exception("Campaign error: %s", ex)
    finally:
        campaigns.pop(c.trigger_message_id, None)

# ---- Eventi ----
@client.event
async def on_ready():
    log.info("Prijavljen kot %s (id=%s)", client.user, client.user.id)
    log.info("Trenutni čas: %s", datetime.now(ZoneInfo(NUDGE_TIMEZONE)).strftime("%Y-%m-%d %H:%M:%S %Z"))


@client.event
async def on_message(message: Message):
    # ignoriraj bota; dovolimo TextChannel in Thread
    if message.author.bot:
        return
    if not isinstance(message.channel, (discord.TextChannel, discord.Thread)):
        return

    # sprožimo, ko je bot omenjen v sporočilu uporabnika
    if client.user not in message.mentions:
        return

    # zberi cilje
    targets = await collect_targets_from_message(message)
    log.info("Trigger received | channel=%s message_id=%s targets=%s", message.channel.id, message.id, len(targets))

    if not targets:
        await safe_send(message.channel, "Nisi omenil nobenega uporabnika ali vloge (razen mene) – komu naj pošiljam opomnike? 🙂")
        log.info("No targets – aborting campaign.")
        return

    # dodaj vizualni namig (emoji) NA TVOJE (TRIGGER) SPOROČILO
    await try_add_reaction(message, HINT_EMOJI)

    # informativno sporočilo
    when_str = f"{NUDGE_DAILY_HOUR:02d}:{NUDGE_DAILY_MINUTE:02d} ({NUDGE_TIMEZONE})"
    info = (
        "Spremljam reakcije na *to* sporočilo (katerikoli emoji šteje).\n"
        f"Če kdo ne reagira, pošiljam **DM opomnik vsak dan ob {when_str}**.\n\n"
        f"Ciljnih uporabnikov/v vlogah skupaj: {len(targets)}"
    )
   # await safe_send(message.channel, info)

    # ustvari in registriraj kampanjo
    camp = NudgeCampaign(trigger_message=message, targets=targets)
    campaigns[camp.trigger_message_id] = camp
    camp.task = asyncio.create_task(run_campaign(camp))
    log.info("Campaign created | trigger_id=%s targets=%s", camp.trigger_message_id, len(targets))

@client.event
async def on_raw_reaction_add(payload: RawReactionActionEvent):
    # ignoriraj reakcije bota
    if payload.user_id == client.user.id:
        return

    # reakcije štejejo samo na TRIGGER sporočilu
    camp = campaigns.get(payload.message_id)
    if not camp:
        return

    # šteje katerikoli emoji; samo, če je uporabnik med tarčami
    if payload.user_id not in camp.targets:
        return

    camp.mark_reacted(payload.user_id)
    log.info("Reaction received | trigger_id=%s from_user=%s emoji=%s pending=%s",
             camp.trigger_message_id, payload.user_id, payload.emoji, len(camp.pending_targets()))

    if camp.all_done:
        camp.stop_event.set()
        log.info("All targets reacted — stopping campaign.")

# ---- Zagon ----
if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("Manjka DISCORD_TOKEN v .env")
    log.info("Starting bot...")
    client.run(TOKEN)

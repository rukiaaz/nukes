import discord
import asyncio
import aiohttp


class client(discord.Client):
    async def on_ready(self):
        print(f"Logged in as {self.user}")
        print("------")

intents = discord.Intents.default()
intents.message_content = True  # Allows reading message content in commands
intents.members = True          # Allows member management
intents.guilds = True           # Guild (server) data
intents.dm_messages = True      # Direct messages
intents.presences = True        # Presence updates

client = client(intents=intents)
client.run("YOUR_BOT_TOKEN_HERE")
"""Temporary voice channels extension for discord.py 2.x.

Install by adding `await bot.load_extension("temp_voice")` to the bot's setup_hook.
The /setup_tempvoice command creates a generator voice channel; members join it to
receive a private temporary voice channel, which is deleted when empty.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

logger = logging.getLogger(__name__)
CONFIG_FILE = Path(os.getenv("TEMP_VOICE_CONFIG_FILE", "temp_voice_config.json"))
_CONFIG_LOCK = threading.Lock()
_KNOCK_COOLDOWN_SECONDS = 60
_knock_cooldowns: dict[int, float] = {}


def _load_config() -> dict[int, dict[str, Any]]:
    try:
        with CONFIG_FILE.open("r", encoding="utf-8") as file:
            raw = json.load(file)
        return {
            int(guild_id): {
                **{
                    key: int(value)
                    for key, value in data.items()
                    if key in {"generator_channel_id", "category_id"} and value
                },
                "temporary_channel_ids": [
                    int(channel_id)
                    for channel_id in data.get("temporary_channel_ids", [])
                    if str(channel_id).isdigit()
                ],
            }
            for guild_id, data in raw.items()
            if isinstance(data, dict)
        }
    except (OSError, ValueError, TypeError):
        return {}

def _save_config(config: dict[int, dict[str, Any]]) -> None:
    with _CONFIG_LOCK:
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = CONFIG_FILE.with_suffix(CONFIG_FILE.suffix + ".tmp")
        with temporary.open("w", encoding="utf-8") as file:
            json.dump(
                {str(guild_id): data for guild_id, data in config.items()},
                file,
                ensure_ascii=False,
                indent=2,
            )
        temporary.replace(CONFIG_FILE)


class TemporaryVoice(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.config: dict[int, dict[str, Any]] = _load_config()
        # Only explicitly persisted IDs are eligible for automatic deletion.
        self.temporary_channel_ids: set[int] = {
            channel_id
            for settings in self.config.values()
            for channel_id in settings.get("temporary_channel_ids", [])
        }
        self._creating_for: set[int] = set()

    @app_commands.command(
        name="setup_tempvoice",
        description="إنشاء نظام الرومات الصوتية المؤقتة",
    )
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.describe(category="الفئة التي ستظهر فيها الرومات المؤقتة (اختياري)")
    async def setup_tempvoice(
        self,
        interaction: discord.Interaction,
        category: discord.CategoryChannel | None = None,
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "هذا الأمر يعمل داخل السيرفر فقط.", ephemeral=True
            )
            return

        bot_member = guild.me
        if (
            bot_member is None
            or not bot_member.guild_permissions.manage_channels
            or not bot_member.guild_permissions.move_members
        ):
            await interaction.response.send_message(
                "أحتاج صلاحيات **Manage Channels** و**Move Members** لإنشاء الرومات ونقلك إليها.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        if category is None and isinstance(interaction.channel, discord.abc.GuildChannel):
            category = interaction.channel.category

        # Create the generator channel in the chosen category.
        try:
            existing = self.config.get(guild.id, {})
            existing_id = existing.get("generator_channel_id")
            old_generator = guild.get_channel(existing_id) if existing_id else None

            # Create and persist the replacement first. Never delete the working
            # generator before the new one has been created and saved successfully.
            generator = await guild.create_voice_channel(
                name="➕・ادخل لإنشاء روم",
                category=category,
                reason=f"إعداد الرومات المؤقتة بواسطة {interaction.user}",
            )
            previous_config = self.config.get(guild.id)
            self.config[guild.id] = {
                "generator_channel_id": generator.id,
                "category_id": category.id if category else 0,
                "temporary_channel_ids": list(
                    previous_config.get("temporary_channel_ids", [])
                    if previous_config else []
                ),
            }
            try:
                await asyncio.to_thread(_save_config, self.config)
            except OSError:
                if previous_config is None:
                    self.config.pop(guild.id, None)
                else:
                    self.config[guild.id] = previous_config
                try:
                    await generator.delete(reason="التراجع عن إعداد تعذر حفظه")
                except discord.DiscordException:
                    logger.exception("Could not clean up generator after config-save failure")
                raise

            if isinstance(old_generator, discord.VoiceChannel) and old_generator.id != generator.id:
                try:
                    await old_generator.delete(reason="استبدال روم إنشاء الرومات المؤقتة")
                except discord.DiscordException:
                    logger.warning(
                        "New generator is active, but old generator %s could not be deleted",
                        old_generator.id,
                    )
        except discord.Forbidden:
            await interaction.followup.send(
                "ما عندي صلاحيات كافية لإنشاء القناة. تحقق من **Manage Channels** و**Move Members**.",
                ephemeral=True,
            )
            return
        except OSError:
            logger.exception("Could not save temporary voice channel configuration")
            await interaction.followup.send(
                "تعذر حفظ إعدادات الرومات. أبقيت الروم السابق دون حذف إن كان موجودًا.",
                ephemeral=True,
            )
            return
        except discord.DiscordException:
            logger.exception("Failed setting up temporary voice channels")
            await interaction.followup.send(
                "صار خطأ أثناء إعداد النظام. تأكد من صلاحيات البوت وحاول مرة ثانية.",
                ephemeral=True,
            )
            return

        embed = discord.Embed(
            title="نظام الرومات الصوتية المؤقتة",
            description=(
                f"ادخل إلى {generator.mention} وسيُنشأ لك روم صوتي خاص تلقائيًا.\n\n"
                "- تنتقل إلى الروم الجديد مباشرة.\n"
                "- تقدر تغيّر اسم الروم وتتحكم بمن يدخل إليه.\n"
                "- يُحذف الروم تلقائيًا عندما يصبح فارغًا."
            ),
            color=discord.Color.from_rgb(220, 20, 60),
        )
        embed.set_footer(text="إعداد النظام مرة واحدة فقط")
        await interaction.followup.send(embed=embed, ephemeral=True)


    @app_commands.command(
        name="setup_voice_panel",
        description="إرسال لوحة التحكم بالرومات الصوتية المؤقتة",
    )
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(manage_guild=True)
    async def setup_voice_panel(self, interaction: discord.Interaction) -> None:
        embed = discord.Embed(
            title="لوحة التحكم | الرومات المؤقتة",
            description=(
                "**طريقة الاستخدام**\n"
                "1. ادخل الروم المؤقت الذي تملكه.\n"
                "2. اختر الزر المناسب؛ ستظهر لك رسالة خاصة بنتيجة العملية.\n\n"
                "**إعدادات الروم**\n"
                "تغيير الاسم، حد الأعضاء، الخصوصية، الدردشة، المنطقة، جودة الصوت، والقفل والفتح.\n\n"
                "**إدارة الأعضاء**\n"
                "الدعوة، الوثوق، طلب الدخول، الإخراج، الحظر، رفع الحظر، ونقل الملكية.\n\n"
                "**إدارة الروم**\n"
                "إعادة الضبط تعيد الإعدادات الأساسية وتحذف الاستثناءات الخاصة، "
                "وحذف الروم إجراء نهائي.\n\n"
                "تعمل أدوات الإدارة لمالك الروم فقط. لا توجد مهام دورية إضافية؛ "
                "تعمل اللوحة عند ضغط الأزرار فقط لتجنب استهلاك موارد بلا حاجة."
            ),
            color=discord.Color.from_rgb(220, 20, 60),
        )
        embed.set_footer(text="لوحة الرومات المؤقتة • التغييرات تُنفّذ عند الطلب فقط")
        panel = TempVoicePanel()
        _apply_panel_emojis(panel, interaction.guild, {
            "tempvoice:rename": "tv_rename",
            "tempvoice:limit": "tv_invite",
            "tempvoice:privacy": "tv_shield",
            "tempvoice:text": "music_queue",
            "tempvoice:region": "tv_region",
            "tempvoice:bitrate": "tv_quality",
            "tempvoice:lock": "tv_lock",
            "tempvoice:unlock": "tv_unlock",
            "tempvoice:trust": "tv_trust",
            "tempvoice:untrust": "tv_shield",
            "tempvoice:invite": "tv_invite",
            "tempvoice:uninvite": "tv_remove",
            "tempvoice:kick": "tv_remove",
            "tempvoice:block": "tv_shield",
            "tempvoice:unblock": "tv_trust",
            "tempvoice:claim": "tv_crown",
            "tempvoice:transfer": "tv_crown",
            "tempvoice:delete": "tv_delete",
            "tempvoice:reset": "music_repeat",
        })
        await interaction.response.send_message(embed=embed, view=panel)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # Restore only explicitly persisted IDs. Never infer ownership from names.
        for guild in self.bot.guilds:
            settings = self.config.get(guild.id)
            if settings is None:
                continue
            raw_ids = settings.get("temporary_channel_ids", [])
            configured_ids = {
                int(channel_id) for channel_id in raw_ids if str(channel_id).isdigit()
            }
            valid_ids = {
                channel_id for channel_id in configured_ids
                if isinstance(guild.get_channel(channel_id), discord.VoiceChannel)
            }
            self.temporary_channel_ids.difference_update(configured_ids - valid_ids)
            settings["temporary_channel_ids"] = sorted(valid_ids)
            self.temporary_channel_ids.update(valid_ids)
        try:
            await asyncio.to_thread(_save_config, self.config)
        except OSError:
            logger.exception("Could not persist recovered temporary-room IDs")

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if member.guild is None:
            return

        guild = member.guild
        settings = self.config.get(guild.id, {})
        generator_id = settings.get("generator_channel_id")
        category_id = settings.get("category_id")

        # Create a channel when a member joins the generator channel.
        if (
            not member.bot
            and generator_id
            and after.channel is not None
            and after.channel.id == generator_id
        ):
            if member.id in self._creating_for:
                return
            self._creating_for.add(member.id)
            try:
                bot_member = guild.me
                if (
                    bot_member is None
                    or not bot_member.guild_permissions.manage_channels
                    or not bot_member.guild_permissions.move_members
                ):
                    logger.warning(
                        "Missing Manage Channels or Move Members permission in guild %s",
                        guild.id,
                    )
                    return

                category = guild.get_channel(category_id) if category_id else after.channel.category
                if not isinstance(category, discord.CategoryChannel):
                    category = after.channel.category

                overwrites: dict[discord.abc.Snowflake, discord.PermissionOverwrite] = {
                    guild.default_role: discord.PermissionOverwrite(
                        view_channel=True,
                        connect=False,
                    ),
                    member: discord.PermissionOverwrite(
                        view_channel=True,
                        connect=True,
                        manage_channels=True,
                        move_members=True,
                        mute_members=True,
                        deafen_members=True,
                    ),
                    bot_member: discord.PermissionOverwrite(
                        view_channel=True,
                        connect=True,
                        manage_channels=True,
                        move_members=True,
                    ),
                }
                temp_channel = await guild.create_voice_channel(
                    name=f"🔊・{member.display_name}",
                    category=category,
                    overwrites=overwrites,
                    reason=f"روم مؤقت للعضو {member} ({member.id})",
                )
                self.temporary_channel_ids.add(temp_channel.id)
                settings.setdefault("temporary_channel_ids", []).append(temp_channel.id)
                try:
                    await asyncio.to_thread(_save_config, self.config)
                    await member.move_to(temp_channel, reason="نقل العضو إلى رومه المؤقت")
                except (discord.Forbidden, discord.HTTPException, OSError):
                    # Roll back the channel if its owner cannot be moved into it.
                    self.temporary_channel_ids.discard(temp_channel.id)
                    settings["temporary_channel_ids"] = [
                        value for value in settings.get("temporary_channel_ids", [])
                        if int(value) != temp_channel.id
                    ]
                    try:
                        await asyncio.to_thread(_save_config, self.config)
                    except OSError:
                        logger.exception("Could not persist temporary-room rollback")
                    try:
                        await temp_channel.delete(reason="تنظيف روم تعذر نقل مالكه إليه")
                    except discord.DiscordException:
                        logger.exception("Could not delete orphan temporary room %s", temp_channel.id)
                    raise
            except discord.Forbidden:
                logger.warning("Insufficient permissions to create/move temporary voice channel")
            except discord.HTTPException:
                logger.exception("Could not create temporary voice channel")
            finally:
                self._creating_for.discard(member.id)

        # Remove an empty temporary channel after the last member leaves.
        if before.channel is not None and before.channel.id in self.temporary_channel_ids:
            if len(before.channel.members) == 0:
                deleted = False
                try:
                    await before.channel.delete(reason="حذف الروم المؤقت لأنه أصبح فارغًا")
                    deleted = True
                except discord.NotFound:
                    deleted = True
                except discord.Forbidden:
                    logger.warning("Cannot delete empty temporary channel %s", before.channel.id)
                except discord.HTTPException:
                    logger.exception("Failed deleting temporary channel %s", before.channel.id)

                if deleted:
                    self.temporary_channel_ids.discard(before.channel.id)
                    settings = self.config.get(guild.id)
                    if settings is not None:
                        settings["temporary_channel_ids"] = [
                            value for value in settings.get("temporary_channel_ids", [])
                            if int(value) != before.channel.id
                        ]
                        try:
                            await asyncio.to_thread(_save_config, self.config)
                        except OSError:
                            logger.exception("Could not persist temporary-room cleanup")



def _get_owned_temp_channel(interaction: discord.Interaction) -> discord.VoiceChannel | None:
    member = interaction.user
    if not isinstance(member, discord.Member) or member.voice is None:
        return None
    channel = member.voice.channel
    if not isinstance(channel, discord.VoiceChannel) or channel.id not in _all_temp_ids(interaction.client):
        return None
    if channel.overwrites_for(member).manage_channels is True:
        return channel
    return None


def _all_temp_ids(bot: commands.Bot) -> set[int]:
    cog = bot.get_cog("TemporaryVoice")
    return cog.temporary_channel_ids if cog else set()


def _owner(channel: discord.VoiceChannel) -> discord.Member | None:
    for target, overwrite in channel.overwrites.items():
        if isinstance(target, discord.Member) and overwrite.manage_channels is True:
            return target
    return None


async def _reply(interaction: discord.Interaction, message: str, *, ephemeral: bool = True) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=ephemeral)
    else:
        await interaction.response.send_message(message, ephemeral=ephemeral)


async def _room_or_reply(interaction: discord.Interaction) -> discord.VoiceChannel | None:
    channel = _get_owned_temp_channel(interaction)
    if channel is None:
        await _reply(interaction, "ادخل رومك الصوتي المؤقت الذي تملكه أولًا.")
    return channel


class ArabicRoomModal(discord.ui.Modal):
    def __init__(self, title: str, label: str, custom_id: str, *, default: str = "", max_length: int = 90):
        super().__init__(title=title, timeout=180)
        self.field = discord.ui.TextInput(label=label, custom_id=custom_id, default=default or None, max_length=max_length, required=True)
        self.add_item(self.field)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        channel = await _room_or_reply(interaction)
        if channel is None:
            return
        value = str(self.field.value).strip()
        try:
            if self.field.custom_id == "room_name":
                await channel.edit(name=f"🔊・{value[:90]}")
                msg = "تم تغيير اسم الروم."
            elif self.field.custom_id == "room_limit":
                amount = int(value)
                if not 0 <= amount <= 99:
                    raise ValueError
                await channel.edit(user_limit=amount)
                msg = "تم تحديث حد الأعضاء. الصفر يعني بلا حد."
            elif self.field.custom_id == "room_bitrate":
                amount = int(value)
                if not 8 <= amount <= 384:
                    raise ValueError
                await channel.edit(bitrate=amount * 1000)
                msg = "تم تحديث جودة الصوت."
            elif self.field.custom_id in {"room_trust", "room_untrust", "room_invite", "room_uninvite", "room_kick", "room_block", "room_unblock", "room_transfer"}:
                try:
                    user_id = int(value.replace("<@", "").replace("!", "").replace(">", ""))
                except ValueError:
                    await _reply(interaction, "اكتب آيدي العضو بالأرقام فقط.")
                    return
                member = channel.guild.get_member(user_id)
                if member is None:
                    try:
                        member = await channel.guild.fetch_member(user_id)
                    except discord.HTTPException:
                        await _reply(interaction, "ما لقيت العضو في السيرفر.")
                        return
                overwrite = channel.overwrites_for(member)
                action = self.field.custom_id
                current_owner = _owner(channel)
                if (
                    action in {"room_uninvite", "room_unblock", "room_untrust", "room_block"}
                    and current_owner
                    and current_owner.id == member.id
                ):
                    await _reply(interaction, "لا يمكن إزالة صلاحيات مالك الروم أو حظره عن طريق هذه الأزرار.")
                    return
                if action in {"room_trust", "room_invite"}:
                    overwrite.view_channel = True
                    overwrite.connect = True
                    await channel.set_permissions(member, overwrite=overwrite, reason="إدارة الروم المؤقت")
                    msg = "تم السماح للعضو بالدخول."
                elif action == "room_untrust":
                    overwrite.connect = False
                    await channel.set_permissions(member, overwrite=overwrite, reason="إلغاء الثقة في الروم")
                    msg = "تم منع العضو من الدخول."
                elif action == "room_uninvite":
                    await channel.set_permissions(member, overwrite=None, reason="إلغاء دعوة الروم")
                    msg = "تم إلغاء صلاحيات العضو الخاصة."
                elif action == "room_kick":
                    if member.voice and member.voice.channel == channel:
                        await member.move_to(None, reason="إخراج عضو من روم مؤقت")
                    msg = "تم إخراج العضو إذا كان داخل الروم."
                elif action == "room_block":
                    overwrite.view_channel = False
                    overwrite.connect = False
                    await channel.set_permissions(member, overwrite=overwrite, reason="حظر عضو من الروم")
                    msg = "تم حظر العضو من الروم."
                elif action == "room_unblock":
                    await channel.set_permissions(member, overwrite=None, reason="رفع الحظر عن الروم")
                    msg = "تم رفع الحظر الخاص عن العضو."
                else:
                    current = _owner(channel)
                    if current and current.id != interaction.user.id:
                        await _reply(interaction, "الروم له مالك بالفعل. المالك الحالي فقط يقدر ينقل الملكية.")
                        return
                    old = current
                    if old and old.id != member.id:
                        old_ow = channel.overwrites_for(old)
                        old_ow.manage_channels = False
                        old_ow.move_members = False
                        await channel.set_permissions(old, overwrite=old_ow)
                    overwrite.view_channel = True
                    overwrite.connect = True
                    overwrite.manage_channels = True
                    overwrite.move_members = True
                    await channel.set_permissions(member, overwrite=overwrite, reason="نقل ملكية الروم")
                    msg = f"تم نقل ملكية الروم إلى {member.mention}."
            else:
                msg = "تم."
            await _reply(interaction, msg)
        except ValueError:
            await _reply(interaction, "القيمة غير صحيحة. تأكد من الرقم المطلوب.")
        except discord.Forbidden:
            await _reply(interaction, "البوت ما عنده صلاحية كافية لتنفيذ العملية.")
        except discord.HTTPException:
            logger.exception("Temporary voice panel action failed")
            await _reply(interaction, "تعذر تنفيذ العملية. جرّب مرة ثانية.")


class KnockRoomSelect(discord.ui.View):
    def __init__(self, guild: discord.Guild, channels: list[discord.VoiceChannel]):
        super().__init__(timeout=60)
        self.guild_id = guild.id
        options = []
        for channel in channels[:25]:
            owner = _owner(channel)
            description = f"المالك: {owner.display_name}" if owner else "لا يوجد مالك معروف"
            options.append(
                discord.SelectOption(
                    label=channel.name[:100],
                    value=str(channel.id),
                    description=description[:100],
                )
            )
        select = discord.ui.Select(
            placeholder="اختر الروم الذي تريد طلب الدخول إليه",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="tempvoice:knock_select",
        )
        select.callback = self.select_room
        self.add_item(select)

    async def select_room(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        now = time.monotonic()
        previous = _knock_cooldowns.get(interaction.user.id, 0.0)
        if now - previous < _KNOCK_COOLDOWN_SECONDS:
            remaining = int(_KNOCK_COOLDOWN_SECONDS - (now - previous))
            await _reply(interaction, f"انتظر {remaining} ثانية قبل إرسال طلب دخول آخر.")
            return
        _knock_cooldowns[interaction.user.id] = now

        try:
            channel_id = int(interaction.data["values"][0])
            channel = interaction.guild.get_channel(channel_id) if interaction.guild else None
            if (
                not isinstance(channel, discord.VoiceChannel)
                or channel.id not in _all_temp_ids(interaction.client)
                or channel.guild.id != self.guild_id
            ):
                await _reply(interaction, "هذا الروم لم يعد متاحًا.")
                return
            owner = _owner(channel)
            if owner is None:
                await _reply(interaction, "ما قدرنا نحدد مالك الروم.")
                return
            if owner.id == interaction.user.id:
                await _reply(interaction, "أنت مالك هذا الروم بالفعل.")
                return
            await owner.send(
                f"العضو {interaction.user.mention} يطلب الدخول إلى رومك {channel.mention}."
            )
            await _reply(interaction, "أرسلنا طلبك لمالك الروم.")
        except discord.Forbidden:
            await _reply(interaction, "تعذر إرسال الطلب؛ قد تكون الرسائل الخاصة مقفلة.")
        except (ValueError, KeyError, discord.HTTPException):
            await _reply(interaction, "تعذر إرسال الطلب.")

def _apply_panel_emojis(
    view: discord.ui.View,
    guild: discord.Guild | None,
    emoji_map: dict[str, str],
) -> None:
    """Apply uploaded server emojis by name; leave Unicode fallbacks if missing."""
    if guild is None:
        return
    emojis = {emoji.name: emoji for emoji in guild.emojis}
    for item in view.children:
        custom_id = getattr(item, "custom_id", None)
        emoji_name = emoji_map.get(custom_id)
        if emoji_name and emoji_name in emojis:
            item.emoji = emojis[emoji_name]


class TempVoicePanel(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def modal(self, interaction: discord.Interaction, title: str, label: str, custom_id: str, default: str = "") -> None:
        if await _room_or_reply(interaction) is None:
            return
        await interaction.response.send_modal(ArabicRoomModal(title, label, custom_id, default=default))

    @discord.ui.button(label="تغيير الاسم", emoji="✏️", style=discord.ButtonStyle.secondary, custom_id="tempvoice:rename", row=0)
    async def rename(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        c = await _room_or_reply(interaction)
        if c: await interaction.response.send_modal(ArabicRoomModal("تغيير اسم الروم", "الاسم الجديد", "room_name", default=c.name.replace("🔊・", "")))

    @discord.ui.button(label="حد الأعضاء", emoji="👥", style=discord.ButtonStyle.secondary, custom_id="tempvoice:limit", row=0)
    async def limit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        c = await _room_or_reply(interaction)
        if c: await interaction.response.send_modal(ArabicRoomModal("حد الأعضاء", "عدد الأعضاء من 0 إلى 99", "room_limit", default=str(c.user_limit)))

    @discord.ui.button(label="الخصوصية", emoji="🙈", style=discord.ButtonStyle.secondary, custom_id="tempvoice:privacy", row=0)
    async def privacy(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        c = await _room_or_reply(interaction)
        if not c: return
        ow = c.overwrites_for(c.guild.default_role)
        private = ow.view_channel is False
        if private:
            ow.view_channel = True
            ow.connect = True
        else:
            ow.view_channel = False
            ow.connect = False
        try:
            await c.set_permissions(c.guild.default_role, overwrite=ow)
            await _reply(interaction, "تم جعل الروم عامًا." if private else "تم إخفاء الروم وقفل الدخول عن الأعضاء.")
        except discord.HTTPException:
            await _reply(interaction, "تعذر تغيير الخصوصية.")

    @discord.ui.button(label="دردشة الروم", emoji="💬", style=discord.ButtonStyle.secondary, custom_id="tempvoice:text", row=0)
    async def text_chat(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        c = await _room_or_reply(interaction)
        if not c: return
        ow = c.overwrites_for(c.guild.default_role)
        enabled = ow.send_messages is False
        ow.send_messages = None if enabled else False
        try:
            await c.set_permissions(c.guild.default_role, overwrite=ow)
            await _reply(interaction, "تم السماح بالدردشة." if enabled else "تم إيقاف الدردشة.")
        except discord.HTTPException: await _reply(interaction, "تعذر تغيير صلاحية الدردشة.")

    @discord.ui.button(label="المنطقة", emoji="🌐", style=discord.ButtonStyle.secondary, custom_id="tempvoice:region", row=0)
    async def region(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        c = await _room_or_reply(interaction)
        if not c: return
        options = [discord.SelectOption(label="تلقائي", value="auto"), discord.SelectOption(label="البرازيل", value="brazil"), discord.SelectOption(label="هونغ كونغ", value="hongkong"), discord.SelectOption(label="الهند", value="india"), discord.SelectOption(label="اليابان", value="japan"), discord.SelectOption(label="سنغافورة", value="singapore"), discord.SelectOption(label="جنوب أفريقيا", value="southafrica"), discord.SelectOption(label="سيدني", value="sydney"), discord.SelectOption(label="أوروبا الغربية", value="rotterdam"), discord.SelectOption(label="الولايات المتحدة", value="us-central")]
        view = RegionSelect(c.id, options)
        await interaction.response.send_message("اختر منطقة الصوت:", view=view, ephemeral=True)

    @discord.ui.button(label="جودة الصوت", emoji="📶", style=discord.ButtonStyle.secondary, custom_id="tempvoice:bitrate", row=1)
    async def bitrate(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        c = await _room_or_reply(interaction)
        if c: await interaction.response.send_modal(ArabicRoomModal("جودة الصوت", "معدل البت بالكيلوبت (8-384)", "room_bitrate", default=str(c.bitrate // 1000), max_length=3))

    @discord.ui.button(label="قفل", emoji="🔒", style=discord.ButtonStyle.secondary, custom_id="tempvoice:lock", row=1)
    async def lock(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        c = await _room_or_reply(interaction)
        if not c: return
        ow = c.overwrites_for(c.guild.default_role)
        ow.connect = False
        try:
            await c.set_permissions(c.guild.default_role, overwrite=ow)
            await _reply(interaction, "تم قفل الروم.")
        except discord.HTTPException: await _reply(interaction, "تعذر قفل الروم أو فتحه.")

    @discord.ui.button(label="فتح", emoji="🔓", style=discord.ButtonStyle.secondary, custom_id="tempvoice:unlock", row=1)
    async def unlock(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        c = await _room_or_reply(interaction)
        if not c: return
        ow = c.overwrites_for(c.guild.default_role); ow.connect = None
        try:
            await c.set_permissions(c.guild.default_role, overwrite=ow); await _reply(interaction, "تم فتح الروم.")
        except discord.HTTPException: await _reply(interaction, "تعذر فتح الروم.")

    @discord.ui.button(label="وثوق", emoji="✅", style=discord.ButtonStyle.secondary, custom_id="tempvoice:trust", row=1)
    async def trust(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.modal(interaction, "إضافة عضو موثوق", "آيدي العضو", "room_trust")

    @discord.ui.button(label="إلغاء الوثوق", emoji="🚫", style=discord.ButtonStyle.secondary, custom_id="tempvoice:untrust", row=1)
    async def untrust(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.modal(interaction, "إلغاء الوثوق", "آيدي العضو", "room_untrust")

    @discord.ui.button(label="دعوة", emoji="➕", style=discord.ButtonStyle.secondary, custom_id="tempvoice:invite", row=2)
    async def invite(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.modal(interaction, "دعوة عضو", "آيدي العضو", "room_invite")

    @discord.ui.button(label="إلغاء الدعوة", emoji="➖", style=discord.ButtonStyle.secondary, custom_id="tempvoice:uninvite", row=2)
    async def uninvite(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.modal(interaction, "إلغاء دعوة عضو", "آيدي العضو", "room_uninvite")

    @discord.ui.button(label="طلب دخول", emoji="🔔", style=discord.ButtonStyle.secondary, custom_id="tempvoice:knock", row=2)
    async def knock(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        guild = interaction.guild
        if guild is None:
            await _reply(interaction, "هذا الزر يعمل داخل السيرفر فقط.")
            return
        channels = sorted(
            (
                channel for channel_id in _all_temp_ids(interaction.client)
                if isinstance((channel := guild.get_channel(channel_id)), discord.VoiceChannel)
            ),
            key=lambda channel: channel.name.casefold(),
        )
        if not channels:
            await _reply(interaction, "ما فيه رومات مؤقتة متاحة لطلب الدخول.")
            return
        view = KnockRoomSelect(guild, channels)
        await interaction.response.send_message(
            "اختر الروم من القائمة لإرسال طلب الدخول لمالكه:",
            view=view,
            ephemeral=True,
        )

    @discord.ui.button(label="إخراج عضو", emoji="👋", style=discord.ButtonStyle.secondary, custom_id="tempvoice:kick", row=2)
    async def kick(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.modal(interaction, "إخراج عضو", "آيدي العضو", "room_kick")

    @discord.ui.button(label="حظر", emoji="⛔", style=discord.ButtonStyle.secondary, custom_id="tempvoice:block", row=2)
    async def block(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.modal(interaction, "حظر عضو من الروم", "آيدي العضو", "room_block")

    @discord.ui.button(label="رفع الحظر", emoji="☑️", style=discord.ButtonStyle.secondary, custom_id="tempvoice:unblock", row=3)
    async def unblock(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.modal(interaction, "رفع الحظر", "آيدي العضو", "room_unblock")

    @discord.ui.button(label="استلام الملكية", emoji="👑", style=discord.ButtonStyle.secondary, custom_id="tempvoice:claim", row=3)
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        member = interaction.user
        c = member.voice.channel if isinstance(member, discord.Member) and member.voice else None
        if not isinstance(c, discord.VoiceChannel) or c.id not in _all_temp_ids(interaction.client):
            await _reply(interaction, "ادخل رومًا مؤقتًا أولًا.")
            return
        owner = _owner(c)
        if (
            owner
            and owner.id != member.id
            and owner.voice is not None
            and owner.voice.channel == c
        ):
            await _reply(interaction, "المالك الحالي موجود في الروم؛ لا يمكن استلام الملكية الآن.")
            return
        if owner and owner.id != member.id:
            old_overwrite = c.overwrites_for(owner)
            old_overwrite.manage_channels = False
            old_overwrite.move_members = False
            try:
                await c.set_permissions(
                    owner,
                    overwrite=old_overwrite,
                    reason="استلام روم مالكه السابق غير موجود",
                )
            except discord.HTTPException:
                await _reply(interaction, "تعذر استلام الملكية.")
                return
        ow = c.overwrites_for(member)
        ow.view_channel = True; ow.connect = True; ow.manage_channels = True; ow.move_members = True
        try:
            await c.set_permissions(member, overwrite=ow)
            await _reply(interaction, "أصبحت مالك الروم.")
        except discord.HTTPException:
            await _reply(interaction, "تعذر استلام الملكية.")

    @discord.ui.button(label="نقل الملكية", emoji="🔁", style=discord.ButtonStyle.secondary, custom_id="tempvoice:transfer", row=3)
    async def transfer(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.modal(interaction, "نقل ملكية الروم", "آيدي العضو الجديد", "room_transfer")

    @discord.ui.button(label="حذف الروم", emoji="🗑️", style=discord.ButtonStyle.danger, custom_id="tempvoice:delete", row=3)
    async def delete_room(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        c = await _room_or_reply(interaction)
        if not c:
            return
        await interaction.response.send_message("جارٍ حذف رومك المؤقت.", ephemeral=True)
        cog = interaction.client.get_cog("TemporaryVoice")
        if cog:
            cog.temporary_channel_ids.discard(c.id)
            settings = cog.config.get(interaction.guild_id)
            if settings:
                settings["temporary_channel_ids"] = [
                    v for v in settings.get("temporary_channel_ids", []) if int(v) != c.id
                ]
                try:
                    await asyncio.to_thread(_save_config, cog.config)
                except OSError:
                    logger.exception("Could not persist temporary-room deletion")
        try:
            await c.delete(reason=f"حذف الروم بواسطة {interaction.user}")
        except discord.HTTPException:
            logger.exception("Could not delete temporary room %s", c.id)

    @discord.ui.button(label="إعادة ضبط", emoji="🔄", style=discord.ButtonStyle.secondary, custom_id="tempvoice:reset", row=3)
    async def reset(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        c = await _room_or_reply(interaction)
        if not c: return
        owner = interaction.user
        try:
            # Apply the reset in one channel PATCH instead of one API request per
            # overwrite plus another request for channel settings. This reduces
            # network traffic, rate-limit pressure, and reset latency on Railway.
            overwrites = {
                c.guild.default_role: discord.PermissionOverwrite(
                    view_channel=True,
                    connect=False,
                    send_messages=None,
                ),
                owner: discord.PermissionOverwrite(
                    view_channel=True,
                    connect=True,
                    manage_channels=True,
                    move_members=True,
                    mute_members=True,
                    deafen_members=True,
                ),
            }
            await c.edit(
                overwrites=overwrites,
                user_limit=0,
                bitrate=c.guild.bitrate_limit,
                rtc_region=None,
                reason=f"إعادة ضبط الروم بواسطة {owner}",
            )
            await _reply(interaction, "تمت إعادة ضبط إعدادات الروم وإزالة الاستثناءات الخاصة.")
        except (discord.HTTPException, AttributeError):
            logger.exception("Could not reset temporary room %s", c.id)
            await _reply(interaction, "تعذر إعادة ضبط الإعدادات. تحقق من صلاحيات البوت.")


class RegionSelect(discord.ui.View):
    def __init__(self, channel_id: int, options: list[discord.SelectOption]):
        super().__init__(timeout=60)
        self.channel_id = channel_id
        select = discord.ui.Select(placeholder="اختر المنطقة", options=options, custom_id="tempvoice:region_select")
        select.callback = self.select_region
        self.add_item(select)

    async def select_region(self, interaction: discord.Interaction) -> None:
        channel = _get_owned_temp_channel(interaction)
        if channel is None or channel.id != self.channel_id:
            await _reply(interaction, "ادخل رومك المؤقت الذي تملكه.")
            return
        try:
            await channel.edit(rtc_region=None if interaction.data["values"][0] == "auto" else interaction.data["values"][0])
            await _reply(interaction, "تم تحديث منطقة الصوت.")
        except discord.HTTPException:
            await _reply(interaction, "تعذر تغيير المنطقة؛ قد لا تكون المنطقة مدعومة.")


async def setup(bot: commands.Bot) -> None:
    bot.add_view(TempVoicePanel())
    await bot.add_cog(TemporaryVoice(bot))

import asyncio
import os
import tempfile
import types
import unittest
from unittest import mock

os.environ.setdefault("BOT_DATA_DIR", tempfile.mkdtemp())

try:
    import discord  # noqa: E402
    import main  # noqa: E402
except ModuleNotFoundError:
    main = None

EXPECTED_IDS = {
    "previous_button": "player:previous",
    "restart_button": "player:restart",
    "stop_button": "player:stop",
    "pause_button": "player:pause",
    "skip_button": "player:skip",
    "repeat_button": "player:repeat",
    "queue_button": "player:queue",
    "shuffle_button": "player:shuffle",
    "volume_down_button": "player:volume_down",
    "volume_up_button": "player:volume_up",
}


class _Silent(discord.AudioSource if main else object):
    def read(self):
        return b""


def _guild(guild_id=1, paused=False, voice=True, source=None):
    voice_client = None
    if voice:
        voice_client = types.SimpleNamespace(
            is_paused=lambda: paused,
            is_playing=lambda: not paused,
            channel="room",
            source=source,
        )
    return types.SimpleNamespace(id=guild_id, emojis=[], voice_client=voice_client)


@unittest.skipIf(main is None, "bot dependencies (yt-dlp/Flask/discord) are not installed")
class PlayerViewTests(unittest.TestCase):
    def test_view_is_persistent_with_fixed_custom_ids(self):
        async def run():
            view = main.PlayerView()
            self.assertTrue(view.is_persistent())
            for attribute, custom_id in EXPECTED_IDS.items():
                self.assertEqual(getattr(view, attribute).custom_id, custom_id)
            bot_like = mock.Mock()
            bot_like.add_view = mock.Mock()
            main.PlayerView()  # constructing without arguments must work for add_view()
        asyncio.run(run())

    def test_each_view_instance_has_its_own_buttons(self):
        async def run():
            first, second = main.PlayerView(), main.PlayerView()
            self.assertIsNot(first.repeat_button, second.repeat_button)
            first.repeat_button.style = discord.ButtonStyle.danger
            self.assertEqual(second.repeat_button.style, discord.ButtonStyle.secondary)
        asyncio.run(run())

    def test_button_order_is_unchanged(self):
        async def run():
            order = [child.custom_id for child in main.PlayerView().children]
            self.assertEqual(order, [
                "player:previous", "player:restart", "player:stop", "player:pause",
                "player:skip", "player:volume_down", "player:repeat", "player:queue",
                "player:shuffle", "player:volume_up",
            ])
        asyncio.run(run())

    def test_build_player_view_reflects_pause_and_repeat_state(self):
        async def run():
            main.repeat_guilds.add(7)
            try:
                view = main.build_player_view(_guild(7, paused=True))
                self.assertEqual(str(view.pause_button.emoji), "▶️")
                self.assertEqual(view.repeat_button.style, discord.ButtonStyle.primary)
            finally:
                main.repeat_guilds.discard(7)
            view = main.build_player_view(_guild(8, paused=False))
            self.assertEqual(view.repeat_button.style, discord.ButtonStyle.secondary)
        asyncio.run(run())

    def test_volume_click_uses_message_embed_and_updates_the_source(self):
        async def run():
            source = discord.PCMVolumeTransformer(_Silent(), volume=0.5)
            guild = _guild(42, source=source)
            embed = discord.Embed(description="song")
            interaction = types.SimpleNamespace(
                guild=guild,
                message=types.SimpleNamespace(embeds=[embed]),
                response=types.SimpleNamespace(edit_message=mock.AsyncMock()),
            )
            main.volumes[42] = 0.5
            view = main.PlayerView()
            await view._change_volume(interaction, main.VOLUME_STEP)
            expected = round(min(main.MAX_VOLUME, 0.5 + main.VOLUME_STEP), 2)
            self.assertEqual(source.volume, expected)
            call = interaction.response.edit_message.await_args.kwargs
            self.assertIn(f"{round(expected * 100)}%", call["embed"].footer.text)
            self.assertEqual(call["embed"].description, "song")
            self.assertIsInstance(call["view"], main.PlayerView)
            self.assertEqual(embed.footer.text, None)  # original embed untouched
            main.volumes.pop(42, None)
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()

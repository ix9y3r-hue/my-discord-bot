import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
import temp_voice


class TemporaryVoiceReliabilityTests(unittest.IsolatedAsyncioTestCase):
    def make_cog(self, guild_id=123, channel_id=456):
        cog = object.__new__(temp_voice.TemporaryVoice)
        cog.bot = Mock()
        cog.config = {guild_id: {"temporary_channel_ids": [channel_id]}}
        cog.temporary_channel_ids = {channel_id}
        cog._creating_for = set()
        return cog

    async def test_forbidden_delete_keeps_channel_tracked_then_success_removes_it(self):
        guild = SimpleNamespace(id=123)
        channel = SimpleNamespace(id=456, members=[])
        channel.delete = AsyncMock(
            side_effect=discord.Forbidden(Mock(status=403, reason="Forbidden"), "forbidden")
        )
        member = SimpleNamespace(guild=guild, bot=False)
        before = SimpleNamespace(channel=channel)
        after = SimpleNamespace(channel=None)
        cog = self.make_cog()

        await temp_voice.TemporaryVoice.on_voice_state_update(cog, member, before, after)

        self.assertIn(456, cog.temporary_channel_ids)
        self.assertIn(456, cog.config[123]["temporary_channel_ids"])

        channel.delete.side_effect = None
        with patch("temp_voice.asyncio.to_thread", new=AsyncMock(return_value=None)) as save:
            await temp_voice.TemporaryVoice.on_voice_state_update(cog, member, before, after)

        self.assertNotIn(456, cog.temporary_channel_ids)
        self.assertNotIn(456, cog.config[123]["temporary_channel_ids"])
        save.assert_awaited_once()

    def test_save_config_serializes_concurrent_writes_with_module_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.json"
            first_entered = threading.Event()
            release_first = threading.Event()
            active = 0
            max_active = 0
            active_lock = threading.Lock()

            real_dump = json.dump

            def checked_dump(*args, **kwargs):
                nonlocal active, max_active
                self.assertTrue(temp_voice._CONFIG_LOCK.locked())
                with active_lock:
                    active += 1
                    max_active = max(max_active, active)
                    if active == 1:
                        first_entered.set()
                time.sleep(0.03)
                with active_lock:
                    active -= 1
                return real_dump(*args, **kwargs)

            with (
                patch.object(temp_voice, "CONFIG_FILE", config_path),
                patch("temp_voice.json.dump", side_effect=checked_dump),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                first = pool.submit(temp_voice._save_config, {1: {"temporary_channel_ids": [10]}})
                self.assertTrue(first_entered.wait(timeout=2))
                second = pool.submit(temp_voice._save_config, {2: {"temporary_channel_ids": [20]}})
                first.result(timeout=3)
                second.result(timeout=3)

            self.assertEqual(max_active, 1)
            self.assertTrue(config_path.exists())


if __name__ == "__main__":
    unittest.main()

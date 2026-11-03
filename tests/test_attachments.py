"""One local contract check; does not capture a real desktop."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from voice_agent.attachments import file_inputs, take_screenshot


class AttachmentSmokeTest(unittest.IsolatedAsyncioTestCase):
    async def test_paths_and_temporary_screenshot(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "notes with spaces.txt"
            file.write_text("A local file")
            result = file_inputs([str(file), str(file), "notes.txt", str(file.with_name("missing"))])
            self.assertEqual(result["paths"], [str(file.resolve())])
            self.assertEqual(len(result["rejected"]), 2)

            async def capture(*command, **_options):
                Path(command[-1]).write_bytes(b"\x89PNG\r\n\x1a\nfixture")
                process = AsyncMock()
                process.returncode = 0
                process.communicate.return_value = (b"", b"")
                return process

            with tempfile.TemporaryDirectory(dir=folder) as screenshots:
                with patch("voice_agent.attachments.sys.platform", "darwin"), \
                     patch("voice_agent.attachments._screenshots") as temporary, \
                     patch("voice_agent.attachments.asyncio.create_subprocess_exec", side_effect=capture) as launch:
                    temporary.name = screenshots
                    result = await take_screenshot(region=True)
                    self.assertTrue(Path(result["paths"][0]).is_file())
                    self.assertIn("-i", launch.call_args.args)
                    process = AsyncMock()
                    process.returncode = 0
                    process.communicate.return_value = (b"", b"")
                    launch.side_effect = AsyncMock(return_value=process)
                    with self.assertRaisesRegex(RuntimeError, "cancelled"):
                        await take_screenshot(region=True)


if __name__ == "__main__":
    unittest.main()

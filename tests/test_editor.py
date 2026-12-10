"""Timeline placement and persistent preview cache checks."""
from pathlib import Path
import os
import tempfile
import unittest
from threading import Lock
from unittest.mock import Mock, patch

from desktop import Desktop
from montage_editor import MontageEditor
from preview_cache import cached_frame
from quickclip import Clip


class PreviewCacheTests(unittest.TestCase):
    def test_reuses_frame_and_invalidates_changed_recording(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "replay.mkv"
            source.write_bytes(b"first")
            render = Mock(return_value=b"P6\n160 90\n255\nframe")
            cache = Path(directory) / "cache"
            self.assertEqual(cached_frame(source, 2.5, render, cache), render.return_value)
            self.assertEqual(cached_frame(source, 2.5, render, cache), render.return_value)
            self.assertEqual(render.call_count, 1)
            cached_frame(source, 2.6, render, cache)
            self.assertEqual(render.call_count, 2)
            source.write_bytes(b"changed recording")
            os.utime(source, None)
            cached_frame(source, 2.5, render, cache)
            self.assertEqual(render.call_count, 3)


class TimelinePlacementTests(unittest.TestCase):
    def editor(self):
        editor = MontageEditor.__new__(MontageEditor)
        editor.order = [0, 1, 2, 3, 4]
        editor.best = [0, 1]
        editor.clips = [(Path(f"clip-{index}.mkv"), None) for index in editor.order]
        editor.current_index = 4
        editor.commit_current = Mock(return_value=True)
        editor.render = Mock()
        editor.notice = Mock()
        return editor

    def test_front_keeps_existing_opening_picks(self):
        editor = self.editor()
        editor.move_to("front")
        self.assertEqual(editor.order, [0, 1, 4, 2, 3])
        self.assertEqual(editor.best, [0, 1])
        editor.render.assert_called_once_with(4)

    def test_front_reorders_an_existing_opening_pick(self):
        editor = self.editor()
        editor.current_index = 1
        editor.move_to("front")
        self.assertEqual(editor.order, [1, 0, 2, 3, 4])
        self.assertEqual(editor.best, [0, 1])

    def test_middle_and_back_leave_opening_picks_in_front(self):
        editor = self.editor()
        editor.current_index = 0
        editor.move_to("middle")
        self.assertEqual(editor.order, [1, 2, 0, 3, 4])
        self.assertEqual(editor.best, [1])
        editor.current_index = 2
        editor.move_to("back")
        self.assertEqual(editor.order, [1, 0, 3, 4, 2])

    def test_double_click_previews_clicked_clip(self):
        editor = self.editor()
        editor.cancel_drag = Mock()
        editor.select_clip = Mock(return_value=True)
        editor.play_selected = Mock()
        self.assertEqual(editor.preview_clip(2), "break")
        editor.select_clip.assert_called_once_with(2)
        editor.play_selected.assert_called_once()


class ClipPlaybackTests(unittest.TestCase):
    def desktop(self):
        app = Desktop.__new__(Desktop)
        app.table = Mock()
        app.table.selection.return_value = ()
        app.busy = False
        app.montage_scanning = False
        app.radeon_decode = Mock()
        app.radeon_decode.get.return_value = False
        app.clip_preview_lock = Lock()
        app.clip_preview_number = 0
        app.clip_preview_processes = None
        app.messages = Mock()
        return app

    def test_new_preview_closes_previous_player_and_feeder(self):
        class ImmediateThread:
            def __init__(self, target, daemon):
                self.target = target

            def start(self):
                self.target()

        processes = [Mock() for _ in range(4)]
        for process in processes:
            process.poll.return_value = None
        with patch("desktop.shutil.which", return_value="ffplay"), \
                patch("desktop.preview_command", return_value=["ffmpeg"]), \
                patch("desktop.subprocess.Popen", side_effect=processes), \
                patch("desktop.Thread", ImmediateThread):
            app = self.desktop()
            app.preview(Path("first.mkv"), Clip(0, 1, ()))
            app.preview(Path("second.mkv"), Clip(2, 3, ()))
        processes[0].terminate.assert_called_once()
        processes[1].terminate.assert_called_once()
        processes[2].terminate.assert_not_called()
        processes[3].terminate.assert_not_called()
        self.assertEqual(app.clip_preview_processes, (processes[3], processes[2]))

    def test_older_queued_preview_cannot_reopen(self):
        threads = []

        class QueuedThread:
            def __init__(self, target, daemon):
                self.target = target
                threads.append(self)

            def start(self):
                pass

        with patch("desktop.shutil.which", return_value="ffplay"), \
                patch("desktop.preview_command", return_value=["ffmpeg"]), \
                patch("desktop.subprocess.Popen") as launch, \
                patch("desktop.Thread", QueuedThread):
            app = self.desktop()
            app.preview(Path("first.mkv"), Clip(0, 1, ()))
            app.preview(Path("second.mkv"), Clip(2, 3, ()))
            threads[0].target()
            launch.assert_not_called()
            threads[1].target()
            self.assertEqual(launch.call_count, 2)


if __name__ == "__main__":
    unittest.main()

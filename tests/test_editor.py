"""Timeline placement and persistent preview cache checks."""
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import Mock

from montage_editor import MontageEditor
from preview_cache import cached_frame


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

    def test_front_promotes_clip_into_opening_picks(self):
        editor = self.editor()
        editor.move_to("front")
        self.assertEqual(editor.order, [4, 0, 1, 2, 3])
        self.assertEqual(editor.best, [4, 0, 1])
        editor.render.assert_called_once_with(4)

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


if __name__ == "__main__":
    unittest.main()

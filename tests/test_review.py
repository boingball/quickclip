"""Run with python -m unittest discover -s tests (requires FFmpeg and FFprobe)."""
from pathlib import Path
import os
import tempfile
import unittest

import quickclip as qc
from scan_review import SavedScan

KILL, VEHICLE, ROCKET = "Kill feed", "Target: Vehicle", "Weapon: Rocket"


def clip(start, end, *cues):
    return qc.Clip(start, end, tuple(sorted({reason for _, reason in cues})), cues)


class ReviewTests(unittest.TestCase):
    def test_tick_rules(self):
        headshot, rocket = clip(0, 7, (4, "Award: HEADSHOT")), clip(0, 7, (4, ROCKET))
        self.assertTrue(qc.is_highlight(headshot) and qc.is_highlight(clip(0, 7, (4, VEHICLE))))
        self.assertFalse(qc.is_highlight(rocket) or qc.is_highlight(clip(0, 7, (4, KILL))))
        self.assertTrue(qc.has_details(rocket))
        self.assertFalse(qc.has_details(clip(0, 7, (4, KILL))))

    def test_long_shot_lead(self):
        self.assertEqual(qc.add_long_shot_lead(clip(50, 57, (54, KILL), (54, VEHICLE)), 1).start, 49)
        self.assertEqual(qc.add_long_shot_lead(clip(50, 57, (54, KILL), (54, ROCKET)), 1.5).start, 48.5)
        self.assertEqual(qc.add_long_shot_lead(clip(50, 57, (54, KILL)), 1).start, 50)
        self.assertEqual(qc.add_long_shot_lead(clip(.5, 7.5, (4.5, VEHICLE)), 1).start, 0)
        # The earlier kill already gives the vehicle kill enough lead-in, or part of it.
        self.assertEqual(qc.add_long_shot_lead(clip(50, 60, (54, KILL), (57, VEHICLE)), 1).start, 50)
        self.assertEqual(qc.add_long_shot_lead(clip(50, 60, (54, KILL), (54.5, VEHICLE)), 1).start, 49.5)
        # Reviews saved by older versions have no cue times.
        self.assertEqual(qc.add_long_shot_lead(qc.Clip(50, 57, (KILL, VEHICLE)), 1).start, 49)

    def test_longer_lead_does_not_repeat_footage(self):
        clips = [clip(10, 17, (14, KILL)), clip(16.5, 24.5, (21.5, VEHICLE)), clip(40, 47, (44, KILL))]
        self.assertEqual([item.start for item in qc.trim_overlaps(clips)], [10, 17, 40])

    def test_saved_choices(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "a.mkv"
            source.write_bytes(b"x")
            clips = [clip(0, 7, (4, KILL)), clip(20, 27, (24, VEHICLE))]
            saved = SavedScan.create(Path(temp) / "review", source, [source], "me", 4, 3, qc.KillFeedOptions())
            saved.save_result(qc.BatchResult(source, clips, [], []), [0])
            self.assertEqual(SavedScan.load(Path(temp) / "review").rejections[source], {0})
            saved.update_choices([(source, clips[0], True), (source, clips[1], False)])
            self.assertEqual(SavedScan.load(Path(temp) / "review").rejections[source], {1})


class ArrangementTests(unittest.TestCase):
    def test_montage_arrangement_survives_reopening(self):
        import desktop
        with tempfile.TemporaryDirectory() as temp:
            a, b = Path(temp) / "a.mkv", Path(temp) / "b.mkv"
            for path in (a, b):
                path.write_bytes(b"x")
            first = [clip(0, 7, (4, KILL)), clip(20, 27, (24, VEHICLE))]
            second = [clip(5, 12, (9, KILL))]
            saved = SavedScan.create(Path(temp) / "review", a, [a, b], "me", 4, 3, qc.KillFeedOptions())
            saved.save_result(qc.BatchResult(a, first, [], []))
            saved.save_result(qc.BatchResult(b, second, [], []))

            class App:
                clip_key = desktop.Desktop.clip_key
                save_arrangement = desktop.Desktop.save_arrangement
                restore_arrangement = desktop.Desktop.restore_arrangement

            app = App()
            app.saved_scan = saved
            app.clips = [(a, first[0]), (a, first[1]), (b, second[0])]
            app.montage_order, app.montage_best = [2, 0, 1], [1]
            app.montage_transition_overrides, app.montage_edits = {2: "Flash"}, {0: (1.0, 6.0, 0.5)}
            app.montage_intro = app.montage_music = app.montage_intro_transition = None
            app.montage_music_volume = 40
            app.save_arrangement()

            reopened = App()
            reopened.clips = [(a, first[0]), (a, first[1]), (b, second[0])]
            reopened.restore_arrangement(SavedScan.load(Path(temp) / "review"))
            self.assertEqual((reopened.montage_order, reopened.montage_best), ([2, 0, 1], [1]))
            self.assertEqual(reopened.montage_transition_overrides, {2: "Flash"})
            self.assertEqual(reopened.montage_edits, {0: (1.0, 6.0, 0.5)})
            self.assertEqual(reopened.montage_music_volume, 40)

            # Dropping a deleted recording keeps the arrangement of the rest.
            saved.remove_sources([b])
            again = App()
            again.clips = [(a, first[0]), (a, first[1])]
            again.restore_arrangement(SavedScan.load(Path(temp) / "review"))
            self.assertEqual(again.montage_order, [0, 1])


class DuplicateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="quickclip-qa-", dir=os.environ.get("QUICKCLIP_QA_TMP"))
        cls.addClassCleanup(cls.temp.cleanup)
        root = Path(cls.temp.name)
        cls.full, cls.copy, cls.late, cls.other = (root / name for name in
                                                   ("full.mkv", "copy.mp4", "late.mkv", "other.mkv"))
        for path, seed in ((cls.full, 1), (cls.other, 2)):
            qc.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=30",
                    "-vf", f"noise=alls=40:allf=t:all_seed={seed}", "-c:v", "libx264", "-preset", "ultrafast",
                    "-g", "30", str(path)])
        qc.run(["ffmpeg", "-v", "error", "-i", str(cls.full), "-c", "copy", str(cls.copy)])
        # A replay saved later: the same encoded pictures, starting 10 seconds further on.
        qc.run(["ffmpeg", "-v", "error", "-ss", "10", "-i", str(cls.full), "-c", "copy", str(cls.late)])

    def duplicates(self, *clips):
        return qc.find_duplicates(clips, [qc.clip_packets(*item) for item in clips])

    def test_copied_file(self):
        item = clip(14, 21, (18, KILL))
        self.assertEqual(self.duplicates((self.full, item), (self.copy, item)), {1: 0})

    def test_overlapping_replay_prefers_more_footage(self):
        cut_short = clip(14, 19, (18, KILL))
        self.assertEqual(self.duplicates((self.full, cut_short), (self.late, clip(4, 11, (8, KILL)))), {0: 1})

    def test_same_time_in_another_recording(self):
        item = clip(14, 21, (18, KILL))
        self.assertEqual(self.duplicates((self.full, item), (self.other, item)), {})

    def test_shared_footage_with_different_kills(self):
        self.assertEqual(self.duplicates((self.full, clip(12, 19, (16, KILL))),
                                         (self.late, clip(7, 14, (11, KILL)))), {})


if __name__ == "__main__":
    unittest.main()

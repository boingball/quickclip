"""Run with python -m unittest discover -s tests (requires FFmpeg and FFprobe)."""
from array import array
from pathlib import Path
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

import quickclip as qc
from desktop import matches_review_shortcut
from scan_review import SavedScan


def quiet(_message):
    pass


class TimelineTests(unittest.TestCase):
    def test_saved_review_reindexes_after_recording_removal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sources = [root / f"replay-{index}.mkv" for index in range(3)]
            for source in sources:
                source.write_bytes(b"recording")
            review = SavedScan.create(root / "review", root, sources, "Player", 3, 2,
                                      qc.KillFeedOptions())
            for index, source in enumerate(sources):
                review.save_result(qc.BatchResult(source, [qc.Clip(index, index + 1, ())], [], []))
            review.remove_sources([sources[1]])
            restored = SavedScan.load(root / "review")
            self.assertEqual(restored.sources, [sources[0], sources[2]])
            self.assertEqual(restored.results[sources[2]].clips[0].start, 2)

    def test_review_shortcuts_match_detected_kills_and_targets(self):
        single = qc.Clip(0, 3, (), ((1, "KILL badge"),))
        multi = qc.Clip(0, 3, (), ((1, "KILL badge"), (1, "Kills: 3")))
        headshot = qc.Clip(0, 3, ("Award: HEADSHOT",))
        rocket = qc.Clip(0, 3, ("Weapon: Rocket",))
        vehicle = qc.Clip(0, 3, ("Target: Vehicle",))
        helicopter = qc.Clip(0, 3, ("Target: Helicopter (BALLISTIC)",))
        self.assertTrue(all(matches_review_shortcut(clip, "Select all") for clip in
                            (single, multi, headshot, rocket, vehicle, helicopter)))
        self.assertFalse(matches_review_shortcut(single, "Multi-kill"))
        self.assertTrue(matches_review_shortcut(multi, "Multi-kill"))
        self.assertTrue(matches_review_shortcut(headshot, "Headshot"))
        self.assertFalse(matches_review_shortcut(single, "Headshot"))
        for clip in (rocket, vehicle, helicopter):
            self.assertTrue(matches_review_shortcut(clip, "Rocket / vehicle"))
        self.assertFalse(matches_review_shortcut(single, "Rocket / vehicle"))

    def test_grouped_kills_and_clamped_windows(self):
        self.assertEqual(qc.multi_kill_windows([(1, 1), (1, 1)], 15), [])
        for count in (2, 3, 4):
            kills = [(float(i), 1) for i in range(count)]
            self.assertEqual(qc.multi_kill_windows(kills, 15), [(0, count - 1 + .85)])
        kills = [(0, 1), (2.5, 1), (5, 1), (7.5, 1), (13, 2), (14.9, 1)]
        self.assertEqual(qc.multi_kill_windows(kills, 15), [(0, 8.35), (12.5, 15)])
        self.assertEqual(qc.speed_parts(5, [(3, 6), (-1, 2), (1, 4)], .5), [(0, 5, .5)])

    def test_duplicate_detector_cues_and_distinct_feed_lines(self):
        clip = qc.Clip(10, 20, (), ((12, "Kill feed"), (12, "Kill feed"),
                                  (12.25, "KILL badge"), (12.5, "Kill feed")))
        self.assertEqual(qc.clip_kills(clip), [(2, 1), (2.5, 1)])

    def test_random_seed(self):
        order = qc.montage_transitions("Random", 12, 103)
        self.assertEqual(order, qc.montage_transitions("Random", 12, 103))
        self.assertEqual(order[:6], order[6:])
        self.assertEqual(set(order), set(qc.TRANSITIONS[1:-1]))

    def test_video_and_audio_arguments_stay_scoped(self):
        source = Path(r"C:\Replay Folder\Battlefield (1).mkv")
        output = Path(r"C:\Output Folder\tmp clip.mkv")
        with patch.object(qc, "ffmpeg_features", return_value=["h264_amf"]), \
                patch.object(qc, "run_export") as encode:
            qc.encode_video(["ffmpeg"], ["-i", str(source), *qc.FLAC_ARGS], output,
                            quiet, qc.VideoAcceleration(decode=True, encode=True), 2)
        argv = encode.call_args.args[0]
        self.assertEqual(argv[argv.index("-i") + 1], str(source))
        self.assertEqual(argv[-1], str(output))
        self.assertEqual(argv[argv.index("-c:a") + 1], "flac")
        self.assertIn("-frame_size:a", argv)
        for flag in ("-usage", "-quality", "-rc", "-qp_i", "-qp_p", "-qp_b"):
            self.assertIn(flag + ":v", argv)
            self.assertNotIn(flag, argv)


class MontageTests(unittest.TestCase):
    def test_hdr_amf_requires_p010_in_ffmpeg_build(self):
        with patch.object(qc.shutil, "which", return_value="ffmpeg"), \
                patch.object(qc, "ffmpeg_features", return_value=["hevc_amf"]), \
                patch.object(qc, "run", return_value=b"Supported pixel formats: nv12 p010le\n"):
            qc.hevc_amf_10bit_available.cache_clear()
            self.assertTrue(qc.hevc_amf_10bit_available())
            self.assertTrue(qc.resolve_video_acceleration(qc.VideoAcceleration(encode=True), quiet).encode)
        with patch.object(qc.shutil, "which", return_value="ffmpeg"), \
                patch.object(qc, "ffmpeg_features", return_value=["hevc_amf"]), \
                patch.object(qc, "run", return_value=b"Supported pixel formats: nv12 yuv420p\n"):
            qc.hevc_amf_10bit_available.cache_clear()
            self.assertFalse(qc.hevc_amf_10bit_available())
        qc.hevc_amf_10bit_available.cache_clear()

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="quickclip-qa-", dir=os.environ.get("QUICKCLIP_QA_TMP"))
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name)
        cls.a = cls.root / "Replay A (10-bit).mkv"
        cls.b = cls.root / "Replay B.mkv"
        cls.make_recording(cls.a, 4, "30", "160x96", "yuv420p10le",
                           ["44100", "48000", "32000"], hdr=True)
        cls.make_recording(cls.b, 3, "24", "128x72", "yuv420p", ["48000"], stereo=True)

    @classmethod
    def make_recording(cls, path, duration, rate, size, pixel_format, sample_rates, *, hdr=False, stereo=False,
                       transfer="arib-std-b67"):
        command = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                   f"testsrc2=s={size}:r={rate}:d={duration}"]
        for index, sample_rate in enumerate(sample_rates):
            command += ["-f", "lavfi", "-i",
                        f"sine=f={220 * (index + 1)}:r={sample_rate}:d={duration}"]
        command += ["-map", "0:v"]
        for index in range(len(sample_rates)):
            command += ["-map", f"{index + 1}:a", f"-metadata:s:a:{index}",
                        f"title={('Game', 'Mic', 'Chat')[index]}"]
        if hdr:
            command += ["-vf", f"setparams=range=limited:color_primaries=bt2020:color_trc={transfer}:colorspace=bt2020nc",
                        "-x264-params", f"colorprim=bt2020:transfer={transfer}:colormatrix=bt2020nc"]
        qc.run(command + ["-c:v", "libx264", "-threads:v", "2", "-pix_fmt", pixel_format,
                          "-c:a", "pcm_s16le", "-ac:a", "2" if stereo else "1", str(path)])

    def candidates(self, offset=0):
        return [
            qc.BatchResult(self.a, [qc.Clip(.2 + offset, 3.7, (), ((1, "Kill feed"), (2.5, "Kill feed")))], [], []),
            qc.BatchResult(self.b, [qc.Clip(.1, 2.8, (), ((1, "Kill feed"),))], [], []),
        ]

    def test_intro_and_custom_order_survive_saved_job(self):
        output = self.root / "ordered-intro"
        intro = self.root / "intro-no-audio.mkv"
        qc.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                "color=c=red:s=128x72:r=24:d=1", "-c:v", "libx264", "-y", str(intro)])
        later = qc.Clip(2.0, 3.0, (), ((2.5, "Kill feed"),))
        earlier = qc.Clip(.2, 1.2, (), ((.7, "Kill feed"),))
        candidates = [qc.BatchResult(self.a, [later], [], []),
                      qc.BatchResult(self.a, [earlier], [], [])]
        job = qc.save_montage_job([self.a], candidates, output, 0, ordered=True, intro=intro)
        plan = json.loads(job.read_text(encoding="utf-8"))
        self.assertTrue(plan["ordered"])
        self.assertEqual([row["clips"][0][0] for row in plan["recordings"]], [2.0, .2])
        results, montage = qc.resume_montage_job(job, output, quiet)
        self.assertEqual([result.source for result in results], [intro, self.a, self.a])
        self.assertIsNotNone(montage)
        layout, _ = qc.validate_montage_media(montage, 3, 3, tolerance=.2)
        self.assertEqual((layout[0]["width"], layout[0]["height"]), (128, 72))

    def test_intro_works_with_styled_transition(self):
        output = self.root / "styled-intro"
        intro = self.root / "intro-styled.mkv"
        qc.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                "color=c=blue:s=128x72:r=24:d=1", "-c:v", "libx264", "-y", str(intro)])
        clips = [qc.BatchResult(self.b, [qc.Clip(.2, 1.5, (), ((.7, "Kill feed"),))], [], [])]
        job = qc.save_montage_job([self.b], clips, output, 0, intro=intro,
                                  style=qc.MontageStyle(transition="Slide"))
        _, montage = qc.resume_montage_job(job, output, quiet)
        self.assertIsNotNone(montage)
        qc.validate_montage_media(montage, 1, 2.3, tolerance=.5)

    def test_per_cut_transition_slow_playback_and_music(self):
        output = self.root / "editor-effects"
        music = self.root / "music.wav"
        qc.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                "sine=f=440:r=48000:d=1", "-y", str(music)])
        clips = [qc.BatchResult(self.b, [qc.Clip(.2, 1.2, ())], [], []),
                 qc.BatchResult(self.b, [qc.Clip(1.3, 2.3, ())], [], []),
                 qc.BatchResult(self.a, [qc.Clip(.2, 1.2, ())], [], [])]
        job = qc.save_montage_job([self.a, self.b], clips, output, 0, ordered=True,
                                  style=qc.MontageStyle(transition="Slide"),
                                  transition_overrides=["None", None], speeds=[.5, 1, 1],
                                  music=music, music_volume=30)
        plan = json.loads(job.read_text(encoding="utf-8"))
        self.assertEqual(plan["transition_overrides"], ["None", None])
        self.assertEqual(plan["recordings"][0]["speed"], .5)
        self.assertEqual(plan["music"]["volume"], 30)
        _, montage = qc.resume_montage_job(job, output, quiet)
        self.assertIsNotNone(montage)
        qc.validate_montage_media(montage, 1, 3.6, tolerance=.5)

    def test_transition_preview_renders_selected_effect(self):
        destination = self.root / "transition-preview.mkv"
        qc.render_transition_preview(self.a, qc.Clip(.5, 2.0, ()),
                                     self.b, qc.Clip(.5, 2.0, ()), "Flash", destination)
        qc.validate_montage_media(destination, 0, 1.6, tolerance=.2)


    def test_flac_block_size_and_three_tracks(self):
        command = ["ffmpeg", "-v", "error", "-i", str(self.a), "-map", "0:v", "-map", "0:a",
                   "-c:v", "copy", "-c:a", "flac", "-frame_size:a", "8", "-f", "null", "-"]
        with self.assertRaisesRegex(RuntimeError, "invalid block size: 8"):
            qc.run(command)
        dest = qc.export_clip(self.a, qc.Clip(.2, 3.7, ()), self.root / "Multitrack output", quiet)
        layout, _ = qc.validate_montage_media(dest, 3, 3.5)
        self.assertEqual([s["sample_rate"] for s in layout[1:]], ["44100", "48000", "32000"])

    def test_empty_tracks_fail_even_with_headers(self):
        dest = self.root / "empty.mkv"
        command = ["ffmpeg", "-v", "error", "-i", str(self.a), "-ss", "1", "-map", "0:v",
                   "-map", "0:a", "-af", "atrim=end_sample=0", "-c:v", "libx264", *qc.FLAC_ARGS]
        qc.run(command + [str(dest)])
        with self.assertRaisesRegex(ValueError, "no timestamped packets"):
            qc.validate_montage_media(dest, 3, 3)
        with self.assertRaisesRegex(RuntimeError, "FFmpeg argv"):
            bad = command + ["-frame_size:a", "8", "-y", str(dest)]
            qc.run_export(bad, "Synthetic invalid FLAC block size", quiet)

    def test_all_transitions(self):
        for transition in qc.TRANSITIONS:
            with self.subTest(transition=transition):
                candidates = self.candidates()
                output = self.root / transition
                style = qc.MontageStyle(transition=transition, slowmo_multikills=True)
                results, montage = qc.write_montage([self.a, self.b], candidates, output, quiet, style=style,
                                                    mic_mix_track=2)
                self.assertEqual([r.errors for r in results], [[], []])
                # At 30 fps, 85 source frames fall in the slow-motion window.
                # Twelve are eased at 0.75x and the other 73 play at 0.5x.
                expected_frames = 105 + 81 + (16 + 146 - 85) - (12 if transition != "None" else 0)
                expected = expected_frames / 30
                layout, _ = qc.validate_montage_media(montage, 1, expected, tolerance=.16)
                self.assertEqual(layout[0]["pix_fmt"], "yuv420p10le")
                self.assertEqual(layout[1]["sample_rate"], "48000")
                details = json.loads(qc.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                             "-count_frames", "-show_entries", "stream=nb_read_frames,color_transfer",
                                             "-of", "json", str(montage)]))["streams"][0]
                self.assertEqual(details["color_transfer"], "arib-std-b67")
                self.assertEqual(int(details["nb_read_frames"]), expected_frames)

    def test_hdr_transitions_and_slow_playback_keep_hlg(self):
        clips = [qc.BatchResult(self.a, [qc.Clip(.2, 1.2, ())], [], []),
                 qc.BatchResult(self.a, [qc.Clip(1.5, 2.5, ())], [], [])]
        for transition in ("Flip", "Whip pan", "Zoom punch", "Flash", "Pixelate", "Slide"):
            with self.subTest(transition=transition):
                results, montage = qc.write_montage(
                    [self.a], clips, self.root / f"HDR {transition}", quiet, ordered=True,
                    style=qc.MontageStyle(transition=transition), speeds=[.5, 1],
                    acceleration=qc.VideoAcceleration(encode=True, decode=True)
                    if transition == "Flip" else qc.VideoAcceleration())
                self.assertEqual([result.errors for result in results], [[], []])
                self.assertIsNotNone(montage)
                layout, _ = qc.montage_segment_info(montage)
                video = layout[0]
                self.assertEqual((video["width"], video["height"]), (160, 96))
                self.assertEqual(video["pix_fmt"], "yuv420p10le")
                self.assertEqual((video["color_transfer"], video["color_primaries"], video["color_space"]),
                                 ("arib-std-b67", "bt2020", "bt2020nc"))

    def test_radeon_hdr_uses_hevc_main10_when_available(self):
        if "libx265" not in qc.ffmpeg_features("ffmpeg", "-encoders"):
            self.skipTest("libx265 is needed to emulate the AMF output without a Radeon GPU")
        clips = [qc.BatchResult(self.a, [qc.Clip(.2, 1.2, ())], [], []),
                 qc.BatchResult(self.a, [qc.Clip(1.5, 2.5, ())], [], [])]
        original = qc.run_export
        amf_commands = []

        def emulate_amf(command, description, progress, duration=None):
            if "hevc_amf" in command:
                amf_commands.append(command)
                command = list(command)
                command[command.index("hevc_amf")] = "libx265"
                command[command.index("-pix_fmt:v") + 1] = "yuv420p10le"
                for option in ("-usage:v", "-quality:v", "-rc:v", "-qp_i:v", "-qp_p:v"):
                    position = command.index(option)
                    del command[position:position + 2]
                command[-1:-1] = ["-preset:v", "ultrafast", "-x265-params", "pools=1:frame-threads=1"]
            return original(command, description, progress, duration)

        with patch.object(qc, "hevc_amf_hdr_unavailable", return_value=None), \
                patch.object(qc, "_hdr_amf_failure", None), \
                patch.object(qc, "run_export", side_effect=emulate_amf):
            results, montage = qc.write_montage(
                [self.a], clips, self.root / "Radeon HDR emulated", quiet, ordered=True,
                output_format="mp4", style=qc.MontageStyle(transition="Slide"),
                acceleration=qc.VideoAcceleration(encode=True))
        self.assertEqual([result.errors for result in results], [[], []])
        # Two clip extractions and three styled pieces (two bodies and a transition).
        self.assertEqual(len(amf_commands), 5)
        self.assertTrue(all("p010le" in command and "main10" in command for command in amf_commands))
        # hevc_metadata cannot parse AMF's parameter sets at encoder start: never in the encode.
        self.assertFalse(any("-bsf:v" in command for command in amf_commands))
        details = json.loads(qc.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                     "-show_entries", "stream=codec_name,codec_tag_string,pix_fmt,color_transfer,"
                                     "color_primaries,color_space", "-of", "json", str(montage)]))["streams"][0]
        self.assertEqual((details["codec_name"], details["codec_tag_string"], details["pix_fmt"],
                          details["color_transfer"], details["color_primaries"], details["color_space"]),
                         ("hevc", "hvc1", "yuv420p10le", "arib-std-b67", "bt2020", "bt2020nc"))

    def test_radeon_hdr_clip_extraction_without_vui_still_reads_as_hdr(self):
        if "libx265" not in qc.ffmpeg_features("ffmpeg", "-encoders") or \
                "hevc_metadata" not in qc.ffmpeg_features("ffmpeg", "-bsfs"):
            self.skipTest("libx265 and hevc_metadata are needed to emulate an AMF build without colour VUI")
        original = qc.run_export

        def amf_without_vui(command, description, progress, duration=None):
            if "hevc_amf" in command:
                command = list(command)
                command[command.index("hevc_amf")] = "libx265"
                command[command.index("-pix_fmt:v") + 1] = "yuv420p10le"
                for option in ("-usage:v", "-quality:v", "-rc:v", "-qp_i:v", "-qp_p:v",
                               "-colorspace", "-color_primaries", "-color_trc", "-color_range"):
                    position = command.index(option)
                    del command[position:position + 2]
                # Like AMF in some drivers: the colour description comes out unspecified (2).
                strip = "hevc_metadata=colour_primaries=2:transfer_characteristics=2:matrix_coefficients=2"
                if "-bsf:v" in command:
                    position = command.index("-bsf:v") + 1
                    command[position] = strip + "," + command[position]
                else:
                    command[-1:-1] = ["-bsf:v", strip]
                command[-1:-1] = ["-preset:v", "ultrafast", "-x265-params", "pools=1:frame-threads=1"]
            return original(command, description, progress, duration)

        messages = []
        with patch.object(qc, "hevc_amf_hdr_unavailable", return_value=None), \
                patch.object(qc, "_hdr_amf_failure", None), \
                patch.object(qc, "run_export", side_effect=amf_without_vui):
            exported = qc.export_clip(self.a, qc.Clip(.2, 1.2, ()), self.root / "amf clip", messages.append,
                                      acceleration=qc.VideoAcceleration(encode=True))
        video = qc.montage_segment_info(exported)[0][0]
        self.assertEqual((video["codec_name"], video["pix_fmt"], video["color_transfer"], video["color_primaries"],
                          video["color_space"]), ("hevc", "yuv420p10le", "arib-std-b67", "bt2020", "bt2020nc"))
        self.assertFalse(any("Using CPU" in message for message in messages), messages)

    def test_hevc_without_colour_description_is_stamped_without_reencoding(self):
        if "libx265" not in qc.ffmpeg_features("ffmpeg", "-encoders") or \
                "hevc_metadata" not in qc.ffmpeg_features("ffmpeg", "-bsfs"):
            self.skipTest("libx265 and hevc_metadata are needed")
        plain = self.root / "untagged-hevc.mkv"
        qc.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=25:d=0.4",
                "-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-preset", "ultrafast",
                "-x265-params", "log-level=error:pools=1:frame-threads=1", str(plain)])
        profile = {"transfer": "arib-std-b67", "primaries": "bt2020", "space": "bt2020nc", "range": "tv"}
        self.assertFalse(qc.hdr_stream_matches(plain, profile))
        packets = qc.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=size",
                          "-of", "csv=p=0", str(plain)])
        self.assertTrue(qc.stamp_hevc_colour(plain, profile, lambda _: None))
        self.assertTrue(qc.hdr_stream_matches(plain, profile))
        self.assertEqual(len(qc.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                     "packet=size", "-of", "csv=p=0", str(plain)]).split()), len(packets.split()))

    def gpu_style_recording(self, name, *, hdr=False):
        """A recording like a GPU recorder's: no B-frames, a keyframe every second."""
        path = self.root / name
        if not path.exists():
            command = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x96:r=30:d=6",
                       "-f", "lavfi", "-i", "sine=f=440:r=48000:d=6", "-map", "0:v", "-map", "1:a",
                       "-metadata:s:a:0", "title=Game"]
            if hdr:
                command += ["-vf", "setparams=range=limited:color_primaries=bt2020:color_trc=arib-std-b67:"
                                   "colorspace=bt2020nc",
                            "-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-preset", "ultrafast",
                            "-x265-params", "log-level=error:pools=1:frame-threads=1:bframes=0:keyint=30:min-keyint=30:"
                                            "colorprim=bt2020:transfer=arib-std-b67:colormatrix=bt2020nc"]
            else:
                command += ["-c:v", "libx264", "-bf", "0", "-g", "30", "-pix_fmt", "yuv420p"]
            qc.run(command + ["-c:a", "pcm_s16le", str(path)])
        return path

    def test_clip_is_copied_from_the_keyframe_before_it(self):
        source = self.gpu_style_recording("GPU replay.mkv")
        commands = []
        original = qc.run_export

        def watch(command, description, progress, duration=None):
            commands.append(command)
            return original(command, description, progress, duration)

        with patch.object(qc, "run_export", side_effect=watch):
            path, start, end = qc.cut_clip(source, qc.Clip(2.4, 4.2, ()), self.root / "copied", quiet)
        self.assertEqual(start, 2.0)
        self.assertGreaterEqual(end, 4.2 - .05)
        self.assertEqual(len(commands), 1)
        self.assertIn("copy", commands[0])
        self.assertNotIn("libx264", commands[0])
        # The copied pictures are the recording's own packets, byte for byte.
        copied = [digest for _, digest in qc.keyframe_hashes(path, "%+#1")]
        original_keys = dict((time, digest) for time, digest in qc.keyframe_hashes(source, "1.9%2.1"))
        self.assertEqual(copied, [original_keys[2.0]])

    def test_b_frame_recordings_are_re_encoded_exactly(self):
        path, start, end = qc.cut_clip(self.b, qc.Clip(.6, 2.2, ()), self.root / "b-frames", quiet)
        self.assertEqual((start, end), (.6, 2.2))

    def test_copied_hdr_clips_make_a_styled_and_a_plain_montage(self):
        if "libx265" not in qc.ffmpeg_features("ffmpeg", "-encoders"):
            self.skipTest("libx265 is needed to make an HEVC HDR recording")
        source = self.gpu_style_recording("GPU HDR replay.mkv", hdr=True)
        clips = [qc.BatchResult(source, [qc.Clip(1.3, 3.0, (), ((2.2, "Kill feed"),))], [], []),
                 qc.BatchResult(source, [qc.Clip(3.6, 5.2, (), ((4.4, "Kill feed"),))], [], [])]
        original = qc.run_export
        for style in (qc.MontageStyle(), qc.MontageStyle(transition="Flash")):
            copies = []

            def watch(command, description, progress, duration=None):
                if "Copying" in description:
                    copies.append(command[command.index("-ss") + 1])
                return original(command, description, progress, duration)

            with patch.object(qc, "run_export", side_effect=watch):
                results, montage = qc.write_montage([source], clips, self.root / f"copied HDR {style.transition}",
                                                    quiet, ordered=True, style=style)
            self.assertEqual([result.errors for result in results], [[], []])
            video = qc.montage_segment_info(montage)[0][0]
            self.assertEqual((video["pix_fmt"], video["color_transfer"], video["color_primaries"]),
                             ("yuv420p10le", "arib-std-b67", "bt2020"))
            # Both clips are copied from their keyframes, a little before the cut.
            self.assertEqual([float(start) for start in copies], [1.0, 3.0])

    def test_partial_hdr_tags_are_completed_for_the_radeon(self):
        self.assertEqual(qc.hdr_colour_profile({"color_transfer": "smpte2084"}),
                         {"transfer": "smpte2084", "primaries": "bt2020", "space": "bt2020nc", "range": "tv"})
        self.assertIsNone(qc.hdr_colour_profile({"color_transfer": "bt709"}))

    def test_radeon_hdr_is_tried_without_p010_in_help_text(self):
        with patch.object(qc, "ffmpeg_features", return_value=["hevc_amf"]), \
                patch.object(qc.shutil, "which", return_value="ffmpeg"), \
                patch.object(qc, "_hdr_amf_failure", None):
            self.assertIsNone(qc.hevc_amf_hdr_unavailable())
        with patch.object(qc, "ffmpeg_features", return_value=["h264_amf"]), \
                patch.object(qc.shutil, "which", return_value="ffmpeg"):
            self.assertIn("no hevc_amf", qc.hevc_amf_hdr_unavailable())

    def test_progress_log_keeps_messages(self):
        with patch.object(qc, "settings_path", return_value=self.root / "logcfg" / "settings.json"):
            qc.log_progress("Radeon HDR encoding skipped: test reason.")
            self.assertIn("test reason", qc.progress_log_path().read_text(encoding="utf-8"))

    def test_radeon_hdr_failure_restarts_with_cpu(self):
        if "libx265" not in qc.ffmpeg_features("ffmpeg", "-encoders"):
            self.skipTest("libx265 is needed to emulate one completed AMF piece")
        clips = [qc.BatchResult(self.a, [qc.Clip(.2, 1.2, ())], [], []),
                 qc.BatchResult(self.a, [qc.Clip(1.5, 2.5, ())], [], [])]
        original = qc.run_export
        attempts = []
        messages = []

        def fail_amf(command, description, progress, duration=None):
            if "hevc_amf" in command:
                attempts.append(command)
                if len(attempts) > 1:
                    raise RuntimeError("Synthetic GPU Main10 failure after one piece")
                command = list(command)
                command[command.index("hevc_amf")] = "libx265"
                command[command.index("-pix_fmt:v") + 1] = "yuv420p10le"
                for option in ("-usage:v", "-quality:v", "-rc:v", "-qp_i:v", "-qp_p:v"):
                    position = command.index(option)
                    del command[position:position + 2]
                command[-1:-1] = ["-preset:v", "ultrafast", "-x265-params", "pools=1:frame-threads=1"]
            return original(command, description, progress, duration)

        with patch.object(qc, "hevc_amf_hdr_unavailable", return_value=None), \
                patch.object(qc, "_hdr_amf_failure", None), \
                patch.object(qc, "run_export", side_effect=fail_amf):
            results, montage = qc.write_montage(
                [self.a], clips, self.root / "Radeon HDR fallback", messages.append, ordered=True,
                style=qc.MontageStyle(transition="Flash"),
                acceleration=qc.VideoAcceleration(encode=True))
        self.assertEqual([result.errors for result in results], [[], []])
        self.assertGreaterEqual(len(attempts), 2)
        self.assertTrue(any("Retrying all montage pieces on the CPU" in message for message in messages))
        video = qc.montage_segment_info(montage)[0][0]
        self.assertEqual((video["codec_name"], video["pix_fmt"], video["color_transfer"]),
                         ("h264", "yuv420p10le", "arib-std-b67"))

    def test_sdr_only_transition_remains_sdr(self):
        clips = [qc.BatchResult(self.b, [qc.Clip(.1, 1.1, ())], [], []),
                 qc.BatchResult(self.b, [qc.Clip(1.3, 2.3, ())], [], [])]
        results, montage = qc.write_montage(
            [self.b], clips, self.root / "SDR transition", quiet, ordered=True,
            style=qc.MontageStyle(transition="Flip"))
        self.assertEqual([result.errors for result in results], [[], []])
        video = qc.montage_segment_info(montage)[0][0]
        self.assertEqual((video["pix_fmt"], video["color_transfer"]), ("yuv420p", "bt709"))

    def test_sdr_intro_keeps_hdr_resolution_and_hlg_output(self):
        music = self.root / "HDR music.wav"
        qc.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                "sine=f=440:r=48000:d=1", str(music)])
        clips = [qc.BatchResult(self.b, [qc.Clip(.2, 1.2, ())], [], []),
                 qc.BatchResult(self.a, [qc.Clip(.2, 1.2, ())], [], [])]
        results, montage = qc.write_montage(
            [self.b, self.a], clips, self.root / "HDR with SDR intro", quiet, ordered=True,
            intro_source=self.b, output_format="mp4", music=music, music_volume=30,
            style=qc.MontageStyle(transition="Flash"))
        self.assertEqual([result.errors for result in results], [[], []])
        self.assertIsNotNone(montage)
        video = qc.montage_segment_info(montage)[0][0]
        self.assertEqual((video["width"], video["height"]), (160, 96))
        self.assertEqual((video["pix_fmt"], video["color_transfer"]), ("yuv420p10le", "arib-std-b67"))

    def test_pq_hdr_and_vertical_framing_keep_hdr(self):
        source = self.root / "PQ HDR.mkv"
        self.make_recording(source, 2.2, "24", "128x72", "yuv420p10le", ["48000"],
                            hdr=True, transfer="smpte2084")
        clips = [qc.BatchResult(source, [qc.Clip(.1, .9, ())], [], []),
                 qc.BatchResult(source, [qc.Clip(1.1, 1.9, ())], [], [])]
        results, montage = qc.write_montage(
            [source], clips, self.root / "PQ transition", quiet, ordered=True,
            style=qc.MontageStyle(transition="Flash"))
        self.assertEqual([result.errors for result in results], [[], []])
        self.assertEqual(qc.montage_segment_info(montage)[0][0]["color_transfer"], "smpte2084")
        mixed = [clips[0], qc.BatchResult(self.a, [qc.Clip(.2, 1.2, ())], [], [])]
        results, montage = qc.write_montage(
            [source, self.a], mixed, self.root / "Mixed HDR profiles", quiet, ordered=True,
            style=qc.MontageStyle(transition="Slide"))
        self.assertEqual([result.errors for result in results], [[], []])
        video = qc.montage_segment_info(montage)[0][0]
        self.assertEqual((video["pix_fmt"], video["color_transfer"]), ("yuv420p", "bt709"))
        for mode in qc.VERTICAL_MODES[1:]:
            with self.subTest(mode=mode), patch.object(qc, "VERTICAL_SIZE", (240, 426)):
                results, montage = qc.write_montage(
                    [source], clips[:1], self.root / f"PQ {mode}", quiet, ordered=True,
                    style=qc.MontageStyle(vertical=mode))
                self.assertEqual([result.errors for result in results], [[]])
                video = qc.montage_segment_info(montage)[0][0]
                self.assertEqual((video["width"], video["height"], video["pix_fmt"],
                                  video["color_transfer"]), (240, 426, "yuv420p10le", "smpte2084"))

    def test_audio_marker_follows_video_through_full_clip_slowmo(self):
        source = self.root / "AV sync markers.mkv"
        qc.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=64x64:r=30:d=2",
                "-f", "lavfi", "-i",
                r"aevalsrc=if(between(t\,0.8\,1.2)\,.5*sin(2*PI*440*t)\,0):s=48000:d=2",
                "-vf", "drawbox=color=white:t=fill:enable='between(t,0.8,1.2)'",
                "-c:v", "libx264", "-threads:v", "2", "-c:a", "pcm_s16le", str(source)])
        clip = qc.Clip(0, 2, (), ((0, "Kills: 2"), (1.8, "Kill feed")))
        _, montage = qc.write_montage([source], [qc.BatchResult(source, [clip], [], [])],
                                      self.root / "AV sync output", quiet,
                                      style=qc.MontageStyle(slowmo_multikills=True))
        qc.validate_montage_media(montage, 1, 4, video_frames=120)
        base = ["ffmpeg", "-v", "error", "-i", str(montage)]
        video = qc.run(base + ["-an", "-vf", "scale=2:2,format=gray", "-f", "rawvideo", "-"])
        audio = array("h", qc.run(base + ["-vn", "-ac", "1", "-f", "s16le", "-"]))
        flash = next(index for index, value in enumerate(video[::4]) if value > 180) / 30
        beep = next(index for index, value in enumerate(audio) if abs(value) > 1000) / 48000
        self.assertAlmostEqual(flash, 1.6, delta=.04)
        self.assertAlmostEqual(beep, flash, delta=2 / 30)

    def test_styled_single_track_keeps_game_audio_when_mic_slot_matches(self):
        clip = qc.Clip(0, 2, ())
        _, montage = qc.write_montage([self.b], [qc.BatchResult(self.b, [clip], [], [])],
                                      self.root / "Single game track", quiet, mic_mix_track=1,
                                      style=qc.MontageStyle(mic_at_kills=True))
        samples = array("h", qc.run(["ffmpeg", "-v", "error", "-i", str(montage), "-vn", "-ac", "1",
                                     "-f", "s16le", "-"]))
        self.assertGreater(max(abs(value) for value in samples), 1000)

    def test_mixed_recordings_keep_all_original_tracks(self):
        output = self.root / "Mixed tracks"
        results, montage = qc.write_montage([self.a, self.b], self.candidates(), output, quiet,
                                            output_format="mp4", mic_mix_track=2)
        self.assertEqual([r.errors for r in results], [[], []])
        layout, _ = qc.validate_montage_media(montage, 4, 6.2)
        self.assertEqual([s["sample_rate"] for s in layout[1:]], ["48000"] * 4)

    def test_slowmo_setting_invalidates_only_affected_pieces(self):
        output = self.root / "Style edit"
        sources = [self.a, self.b]
        original = qc.run_export

        def interrupt(command, description, progress, duration=None):
            if "Joining" in description:
                raise qc.MontagePaused
            original(command, description, progress, duration)

        style = qc.MontageStyle(transition="Whip pan", slowmo_multikills=True)
        previous = qc.save_montage_job(sources, self.candidates(), output, 0, style=style)
        with patch.object(qc, "run_export", side_effect=interrupt):
            with self.assertRaises(qc.MontagePaused):
                qc.resume_montage_job(previous, output, quiet)
        changed = qc.MontageStyle(transition="Whip pan", slowmo_multikills=True, slowmo_speed=.25)
        job = qc.save_montage_job(sources, self.candidates(), output, 0, style=changed)
        self.assertNotEqual(job, previous)
        logs = []
        _, final = qc.resume_montage_job(job, output, logs.append)
        self.assertTrue(final.is_file())
        self.assertTrue(previous.is_file())
        self.assertEqual(sum("Reusing encoded clip." in line for line in logs), 2)
        self.assertEqual(sum("Reusing encoded piece." in line for line in logs), 1)
        self.assertTrue(any("Styling clip 2/2" in line and "Reusing" in line for line in logs))

    def test_resume_regenerates_only_invalid_media(self):
        output = self.root / "Resume"
        job = qc.save_montage_job([self.a, self.b], self.candidates(), output, 0,
                                  style=qc.MontageStyle(transition="Random"))
        stop = threading.Event()
        original = qc.run_export

        def interrupt(command, description, progress, duration=None):
            if "Joining" in description:
                raise qc.MontagePaused
            original(command, description, progress, duration)

        with patch.object(qc, "run_export", side_effect=interrupt):
            with self.assertRaises(qc.MontagePaused):
                qc.resume_montage_job(job, output, quiet, stop=stop)
        paths = sorted(job.parent.glob("segment-*.mkv"))
        paths[0].write_bytes(b"interrupted write")
        plan = next(job.parent.glob("transitions-*.json"))
        mtime = plan.stat().st_mtime_ns
        messages = []
        with patch.object(qc, "export_clip", wraps=qc.export_clip) as export:
            results, final = qc.resume_montage_job(job, output, messages.append)
        self.assertEqual([r.errors for r in results], [[], []])
        self.assertEqual(export.call_count, 1)
        self.assertEqual(export.call_args.args[0], self.a)
        self.assertEqual(plan.stat().st_mtime_ns, mtime)
        self.assertTrue(final.is_file())
        self.assertFalse(job.exists())

    def test_failed_clip_prevents_partial_montage(self):
        output = self.root / "Failure"
        original = qc.export_clip

        def fail(source, *args, **kwargs):
            if source == self.a:
                raise RuntimeError("FLAC encoder failed")
            return original(source, *args, **kwargs)

        with patch.object(qc, "export_clip", side_effect=fail):
            results, final = qc.write_montage([self.a, self.b], self.candidates(), output, quiet)
        self.assertIsNone(final)
        self.assertIn("Replay A (10-bit).mkv", results[0].errors[0])
        self.assertIn("0.20s", results[0].errors[0])
        self.assertFalse(list(output.glob("kill-montage*")))


if __name__ == "__main__":
    unittest.main()

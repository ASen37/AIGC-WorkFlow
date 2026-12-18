"""prep_jianying_pack.py 自动化测试套件（含阳性真实 FFmpeg 渲染测试与阴性校验测试）。"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from prep_jianying_pack import (
    ShotSpec,
    build_srt,
    export_jianying_pack,
    format_srt_timestamp,
    parse_manifest,
)


def _probe_video(video_path: Path) -> dict[str, object]:
    """调用 ffprobe 获取视频流的真实宽高、帧率与编码格式。"""
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        raise RuntimeError("测试环境缺少 ffprobe")
    completed = subprocess.run(
        [
            ffprobe_bin,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,r_frame_rate,codec_name",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    return json.loads(completed.stdout)


def _make_sample_image(path: Path, width: int = 720, height: int = 1280) -> None:
    """用 FFmpeg 生成单帧测试图片（模拟不同分辨率静图输入）。"""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("测试环境缺少 ffmpeg")
    subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c=0xD8BFA6:s={width}x{height}",
            "-frames:v",
            "1",
            str(path),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )


def _make_sample_video(path: Path, duration_sec: float = 2.0, width: int = 720, height: int = 1280, fps: int = 30) -> None:
    """用 FFmpeg 生成测试短视频（模拟 720P 30fps AI 视频输入）。"""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("测试环境缺少 ffmpeg")
    subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=duration={duration_sec}:size={width}x{height}:rate={fps}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )


class TestPrepJianyingPack(unittest.TestCase):
    """测试字幕时间码、清单校验及真实 FFmpeg 标准化渲染。"""

    def test_format_srt_timestamp_exact_values(self) -> None:
        self.assertEqual(format_srt_timestamp(0.0), "00:00:00,000")
        self.assertEqual(format_srt_timestamp(3.5), "00:00:03,500")
        self.assertEqual(format_srt_timestamp(65.125), "00:01:05,125")
        self.assertEqual(format_srt_timestamp(3661.004), "01:01:01,004")
        with self.assertRaises(ValueError):
            format_srt_timestamp(-0.1)

    def test_build_srt_accumulates_timings_accurately(self) -> None:
        shots = [
            ShotSpec("s1", "a.mp4", "video", 3.5, "static", "158小个子别再乱买长风衣了", "显高钩子"),
            ShotSpec("s2", "b.png", "image", 4.0, "zoom_in", "看这件高腰收腰剪裁", "高腰显瘦"),
        ]
        srt = build_srt(shots)
        expected = (
            "1\n00:00:00,000 --> 00:00:03,500\n158小个子别再乱买长风衣了\n\n"
            "2\n00:00:03,500 --> 00:00:07,500\n看这件高腰收腰剪裁\n"
        )
        self.assertEqual(srt, expected)

    def test_negative_manifest_validation_rejects_invalid_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            # 1. 空 shots 必须报错
            empty_manifest = tmp_dir / "empty.json"
            empty_manifest.write_text(json.dumps({"project_name": "demo", "shots": []}), encoding="utf-8")
            with self.assertRaises(ValueError):
                parse_manifest(empty_manifest)

            # 2. 非法时长（<=0）必须报错
            bad_dur = tmp_dir / "bad_dur.json"
            bad_dur.write_text(
                json.dumps(
                    {
                        "project_name": "demo",
                        "shots": [{"id": "s1", "file": "a.png", "type": "image", "duration_sec": 0}],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                parse_manifest(bad_dur)

            # 3. 缺少真实源文件必须抛 FileNotFoundError
            valid_manifest = tmp_dir / "valid.json"
            valid_manifest.write_text(
                json.dumps(
                    {
                        "project_name": "demo",
                        "shots": [{"id": "s1", "file": "not_exist.png", "type": "image", "duration_sec": 2.0}],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(FileNotFoundError):
                export_jianying_pack(
                    input_dir=tmp_dir,
                    manifest_path=valid_manifest,
                    output_dir=tmp_dir / "out",
                )

    def test_end_to_end_standardizes_image_and_video_to_1080x1920_25fps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            in_dir = tmp_dir / "raw"
            out_dir = tmp_dir / "ready"
            in_dir.mkdir()

            _make_sample_video(in_dir / "clip1.mp4", duration_sec=2.0, width=720, height=1280, fps=30)
            _make_sample_image(in_dir / "frame2.png", width=800, height=1200)

            manifest_path = tmp_dir / "02_manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "project_name": "女装带货测试",
                        "width": 1080,
                        "height": 1920,
                        "fps": 25,
                        "shots": [
                            {
                                "id": "opening",
                                "file": "clip1.mp4",
                                "type": "video",
                                "duration_sec": 1.5,
                                "motion": "static",
                                "subtitle": "开场钩子第一句",
                                "overlay_text": "小个子必看",
                            },
                            {
                                "id": "detail",
                                "file": "frame2.png",
                                "type": "image",
                                "duration_sec": 2.0,
                                "motion": "zoom_in",
                                "subtitle": "面料垂感细节特写",
                                "overlay_text": "抗皱垂感",
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            guide = export_jianying_pack(
                input_dir=in_dir,
                manifest_path=manifest_path,
                output_dir=out_dir,
                concat_preview=True,
            )

            self.assertEqual(guide["clip_count"], 2)
            self.assertEqual(guide["total_duration_sec"], 3.5)
            self.assertEqual(guide["resolution"], "1080x1920")
            self.assertEqual(guide["fps"], 25)

            clip1_out = out_dir / "01_opening.mp4"
            clip2_out = out_dir / "02_detail.mp4"
            preview_out = out_dir / "preview_roughcut.mp4"
            srt_out = out_dir / "subtitles.srt"

            self.assertTrue(clip1_out.is_file())
            self.assertTrue(clip2_out.is_file())
            self.assertTrue(preview_out.is_file())
            self.assertIn("00:00:01,500 --> 00:00:03,500", srt_out.read_text(encoding="utf-8"))

            for mp4 in (clip1_out, clip2_out, preview_out):
                info = _probe_video(mp4)
                stream = info["streams"][0]  # type: ignore[index]
                self.assertEqual(stream["width"], 1080)
                self.assertEqual(stream["height"], 1920)
                self.assertEqual(stream["codec_name"], "h264")
                self.assertEqual(stream["r_frame_rate"], "25/1")

            # 校验拼接后的粗剪视频携带统一 AAC 音频流（保证有声视频+静图拼接不丢声）
            audio_probe = subprocess.run(
                [
                    shutil.which("ffprobe") or "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    "a:0",
                    "-show_entries",
                    "stream=codec_name,channels,sample_rate",
                    "-of",
                    "json",
                    str(preview_out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
                timeout=30,
            )
            audio_streams = json.loads(audio_probe.stdout)["streams"]
            self.assertEqual(len(audio_streams), 1)
            self.assertEqual(audio_streams[0]["codec_name"], "aac")
            self.assertEqual(audio_streams[0]["channels"], 2)

            preview_duration = float(info["format"]["duration"])  # type: ignore[index]
            self.assertAlmostEqual(preview_duration, 3.5, delta=0.25)


if __name__ == "__main__":
    unittest.main()

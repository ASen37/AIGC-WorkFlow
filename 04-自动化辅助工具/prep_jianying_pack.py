"""剪映专业版素材标准化与批量导入包生成工具。

功能：
1. 读取分镜清单 JSON（02_manifest.json），严格校验镜头参数与输入素材存在性；
2. 调用本机 FFmpeg 将图片/视频统一标准化为 1080x1920（9:16 竖屏）、H.264、25fps；
3. 为静态首帧自动叠加柔和 Ken Burns 缓慢推进/拉远动效，减少付费图生视频消耗；
4. 输出按序号排列的视频素材包、标准 UTF-8 SRT 字幕与剪映导入指引 JSON；
5. 支持可选 --concat 生成粗剪预览视频（含可选配音音轨），便于提前验收节奏。
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

VALID_SHOT_TYPES = {"image", "video"}
VALID_MOTIONS = {"zoom_in", "zoom_out", "static"}
DEFAULT_FFMPEG_TIMEOUT_SEC = 180


@dataclass(frozen=True)
class ShotSpec:
    """单个镜头的标准化规格定义。"""

    shot_id: str
    file_name: str
    shot_type: str
    duration_sec: float
    motion: str
    subtitle: str
    overlay_text: str


@dataclass(frozen=True)
class Manifest:
    """整条视频工程的清单定义。"""

    project_name: str
    width: int
    height: int
    fps: int
    shots: list[ShotSpec]


class MediaProcessingError(RuntimeError):
    """FFmpeg 或 FFprobe 处理失败时抛出的显式异常。"""


def parse_manifest(manifest_path: Path) -> Manifest:
    """解析并校验分镜清单 JSON 文件。"""
    if not manifest_path.is_file():
        raise FileNotFoundError(f"未找到清单文件: {manifest_path}")

    raw_text = manifest_path.read_text(encoding="utf-8")
    try:
        data: dict[str, Any] = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"清单 JSON 格式非法: {manifest_path} ({exc})") from exc

    project_name = str(data.get("project_name", "")).strip()
    if not project_name:
        raise ValueError("清单缺少非空字段: project_name")

    width = int(data.get("width", 1080))
    height = int(data.get("height", 1920))
    fps = int(data.get("fps", 25))
    if width <= 0 or height <= 0 or fps <= 0:
        raise ValueError(f"画幅与帧率必须为正整数，当前: {width}x{height}@{fps}fps")

    raw_shots = data.get("shots")
    if not isinstance(raw_shots, list) or len(raw_shots) == 0:
        raise ValueError("清单字段 shots 必须为非空数组")

    shots: list[ShotSpec] = []
    for idx, item in enumerate(raw_shots, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {idx} 个镜头配置必须是对象")

        shot_id = str(item.get("id", f"shot_{idx:02d}")).strip()
        file_name = str(item.get("file", "")).strip()
        shot_type = str(item.get("type", "")).strip().lower()
        motion = str(item.get("motion", "zoom_in")).strip().lower()
        subtitle = str(item.get("subtitle", "")).strip()
        overlay_text = str(item.get("overlay_text", "")).strip()

        if not file_name:
            raise ValueError(f"镜头 {shot_id} 缺少 file 字段")
        if shot_type not in VALID_SHOT_TYPES:
            raise ValueError(f"镜头 {shot_id} 的 type 非法: {shot_type}，仅支持 {sorted(VALID_SHOT_TYPES)}")
        if motion not in VALID_MOTIONS:
            raise ValueError(f"镜头 {shot_id} 的 motion 非法: {motion}，仅支持 {sorted(VALID_MOTIONS)}")

        try:
            duration_sec = float(item.get("duration_sec", 0))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"镜头 {shot_id} 的 duration_sec 不是合法数字") from exc

        if duration_sec <= 0:
            raise ValueError(f"镜头 {shot_id} 的 duration_sec 必须大于 0，当前: {duration_sec}")

        shots.append(
            ShotSpec(
                shot_id=shot_id,
                file_name=file_name,
                shot_type=shot_type,
                duration_sec=duration_sec,
                motion=motion,
                subtitle=subtitle,
                overlay_text=overlay_text,
            )
        )

    return Manifest(
        project_name=project_name,
        width=width,
        height=height,
        fps=fps,
        shots=shots,
    )


def format_srt_timestamp(seconds: float) -> str:
    """将秒数格式化为标准 SRT 时间码 HH:MM:SS,mmm。"""
    if seconds < 0:
        raise ValueError(f"时间码不能为负数: {seconds}")
    total_ms = round(seconds * 1000)
    hours, remainder = divmod(total_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def build_srt(shots: list[ShotSpec]) -> str:
    """按镜头时间顺序拼接标准 SRT 字幕文本。"""
    blocks: list[str] = []
    cursor = 0.0
    subtitle_index = 1

    for shot in shots:
        start_sec = cursor
        end_sec = cursor + shot.duration_sec
        cursor = end_sec

        if not shot.subtitle:
            continue

        start_ts = format_srt_timestamp(start_sec)
        end_ts = format_srt_timestamp(end_sec)
        blocks.append(f"{subtitle_index}\n{start_ts} --> {end_ts}\n{shot.subtitle}\n")
        subtitle_index += 1

    return "\n".join(blocks)


def _probe_has_audio(media_path: Path, ffmpeg_bin: str = "ffmpeg") -> bool:
    """探测输入视频是否包含有效音频流，用于保证多段拼接流结构一致。"""
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        ffmpeg_path = Path(ffmpeg_bin)
        sibling = ffmpeg_path.with_name("ffprobe.exe" if ffmpeg_path.suffix == ".exe" else "ffprobe")
        ffprobe_bin = str(sibling) if sibling.is_file() else "ffprobe"

    try:
        completed = subprocess.run(
            [
                ffprobe_bin,
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=codec_type",
                "-of",
                "csv=p=0",
                str(media_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return completed.returncode == 0 and "audio" in completed.stdout


def _run_ffmpeg(args: list[str], timeout_sec: int = DEFAULT_FFMPEG_TIMEOUT_SEC) -> None:
    """执行 FFmpeg 命令并在失败时抛出带 stderr 的明确异常。"""
    try:
        completed = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise MediaProcessingError(f"FFmpeg 执行超时（>{timeout_sec}s）: {' '.join(args[:4])}") from exc
    except OSError as exc:
        raise MediaProcessingError(f"无法启动 FFmpeg 进程: {exc}") from exc

    if completed.returncode != 0:
        err_tail = (completed.stderr or "").strip()[-800:]
        raise MediaProcessingError(f"FFmpeg 退出码 {completed.returncode}: {err_tail}")


def _build_image_filter(width: int, height: int, fps: int, duration_sec: float, motion: str) -> str:
    """为静态图片构建适配竖屏 + 柔和推拉动效的 FFmpeg 滤镜链。"""
    total_frames = max(int(round(duration_sec * fps)), 1)
    # 先放大到 1.2 倍画幅再做平滑缩放裁切，避免 zoompan 锯齿与黑边
    pre_w = int(round(width * 1.2))
    pre_h = int(round(height * 1.2))
    base_fit = (
        f"scale={pre_w}:{pre_h}:force_original_aspect_ratio=increase,"
        f"crop={pre_w}:{pre_h},setsar=1"
    )

    if motion == "static":
        return (
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},setsar=1,fps={fps}"
        )

    step = 0.08 / max(total_frames, 1)
    if motion == "zoom_in":
        zoom_expr = f"min(1.0+{step:.6f}*on,1.08)"
    else:
        zoom_expr = f"max(1.08-{step:.6f}*on,1.0)"

    return (
        f"{base_fit},"
        f"zoompan=z='{zoom_expr}':"
        f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
        f"d={total_frames}:s={width}x{height}:fps={fps},setsar=1"
    )


def _build_video_filter(width: int, height: int, fps: int) -> str:
    """为视频构建统一分辨率、帧率与像素比的 FFmpeg 滤镜链。"""
    return (
        f"scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},fps={fps},setsar=1"
    )


def render_shot(
    shot: ShotSpec,
    src_path: Path,
    out_path: Path,
    width: int,
    height: int,
    fps: int,
    ffmpeg_bin: str = "ffmpeg",
) -> None:
    """将单个输入素材渲染为标准化的竖屏 MP4 片段。"""
    if not src_path.is_file():
        raise FileNotFoundError(f"镜头 {shot.shot_id} 对应的素材不存在: {src_path}")

    if shot.shot_type == "image":
        vf = _build_image_filter(width, height, fps, shot.duration_sec, shot.motion)
        cmd = [
            ffmpeg_bin,
            "-y",
            "-loop",
            "1",
            "-i",
            str(src_path),
            "-f",
            "lavfi",
            "-i",
            "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-vf",
            vf,
            "-t",
            f"{shot.duration_sec:.3f}",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-shortest",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
    else:
        vf = _build_video_filter(width, height, fps)
        has_audio = _probe_has_audio(src_path, ffmpeg_bin)
        if has_audio:
            cmd = [
                ffmpeg_bin,
                "-y",
                "-i",
                str(src_path),
                "-t",
                f"{shot.duration_sec:.3f}",
                "-vf",
                vf,
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-c:v",
                "libx264",
                "-preset",
                "medium",
                "-crf",
                "20",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-movflags",
                "+faststart",
                str(out_path),
            ]
        else:
            cmd = [
                ffmpeg_bin,
                "-y",
                "-i",
                str(src_path),
                "-f",
                "lavfi",
                "-i",
                "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-t",
                f"{shot.duration_sec:.3f}",
                "-vf",
                vf,
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "libx264",
                "-preset",
                "medium",
                "-crf",
                "20",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-shortest",
                "-movflags",
                "+faststart",
                str(out_path),
            ]

    _run_ffmpeg(cmd)


def concat_clips(
    clip_paths: list[Path],
    out_path: Path,
    audio_path: Path | None = None,
    ffmpeg_bin: str = "ffmpeg",
) -> None:
    """将标准化后的各段 MP4 顺序拼接为粗剪预览视频（可选叠加配音轨）。"""
    if not clip_paths:
        raise ValueError("待拼接的片段列表不能为空")

    concat_list_path = out_path.parent / "_concat_list.txt"
    lines = [f"file '{p.resolve().as_posix()}'" for p in clip_paths]
    concat_list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    try:
        if audio_path is not None:
            if not audio_path.is_file():
                raise FileNotFoundError(f"配音文件不存在: {audio_path}")
            cmd = [
                ffmpeg_bin,
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_list_path),
                "-i",
                str(audio_path),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-shortest",
                "-movflags",
                "+faststart",
                str(out_path),
            ]
        else:
            cmd = [
                ffmpeg_bin,
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_list_path),
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-movflags",
                "+faststart",
                str(out_path),
            ]
        _run_ffmpeg(cmd)
    finally:
        if concat_list_path.exists():
            concat_list_path.unlink()


def export_jianying_pack(
    input_dir: Path,
    manifest_path: Path,
    output_dir: Path,
    concat_preview: bool = False,
    audio_path: Path | None = None,
    ffmpeg_bin: str | None = None,
) -> dict[str, Any]:
    """主流程：校验清单 -> 渲染标准化镜头 -> 生成字幕与剪映导入清单。"""
    resolved_ffmpeg = ffmpeg_bin or shutil.which("ffmpeg")
    if not resolved_ffmpeg:
        raise MediaProcessingError("系统 PATH 中未找到 ffmpeg，请先安装 FFmpeg")

    manifest = parse_manifest(manifest_path)

    # 先全量校验输入文件存在，避免渲染到一半才报错
    missing_files = [
        str(input_dir / shot.file_name)
        for shot in manifest.shots
        if not (input_dir / shot.file_name).is_file()
    ]
    if missing_files:
        raise FileNotFoundError(f"缺少以下镜头素材文件: {', '.join(missing_files)}")

    output_dir.mkdir(parents=True, exist_ok=True)
    rendered_clips: list[Path] = []
    guide_items: list[dict[str, Any]] = []
    cursor_sec = 0.0

    for idx, shot in enumerate(manifest.shots, start=1):
        out_name = f"{idx:02d}_{shot.shot_id}.mp4"
        out_clip = output_dir / out_name
        src_file = input_dir / shot.file_name

        render_shot(
            shot=shot,
            src_path=src_file,
            out_path=out_clip,
            width=manifest.width,
            height=manifest.height,
            fps=manifest.fps,
            ffmpeg_bin=resolved_ffmpeg,
        )
        rendered_clips.append(out_clip)

        start_sec = round(cursor_sec, 3)
        end_sec = round(cursor_sec + shot.duration_sec, 3)
        cursor_sec = end_sec

        guide_items.append(
            {
                "order": idx,
                "shot_id": shot.shot_id,
                "output_file": out_name,
                "source_type": shot.shot_type,
                "start_sec": start_sec,
                "end_sec": end_sec,
                "duration_sec": shot.duration_sec,
                "subtitle": shot.subtitle,
                "overlay_text": shot.overlay_text,
            }
        )

    srt_content = build_srt(manifest.shots)
    srt_path = output_dir / "subtitles.srt"
    srt_path.write_text(srt_content, encoding="utf-8")

    preview_path: Path | None = None
    if concat_preview:
        preview_path = output_dir / "preview_roughcut.mp4"
        concat_clips(
            clip_paths=rendered_clips,
            out_path=preview_path,
            audio_path=audio_path,
            ffmpeg_bin=resolved_ffmpeg,
        )

    guide_payload: dict[str, Any] = {
        "project_name": manifest.project_name,
        "resolution": f"{manifest.width}x{manifest.height}",
        "fps": manifest.fps,
        "total_duration_sec": round(cursor_sec, 3),
        "clip_count": len(rendered_clips),
        "srt_file": srt_path.name,
        "preview_file": preview_path.name if preview_path else None,
        "clips": guide_items,
    }
    guide_path = output_dir / "import_guide.json"
    guide_path.write_text(
        json.dumps(guide_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return guide_payload


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="将 AI 生成的分段图片/视频素材统一标准化为剪映专业版可直接导入的竖屏素材包。"
    )
    parser.add_argument("--input-dir", required=True, type=Path, help="原始图片/视频素材目录")
    parser.add_argument("--manifest", required=True, type=Path, help="分镜清单 JSON 路径（02_manifest.json）")
    parser.add_argument("--output-dir", required=True, type=Path, help="输出目录（生成标准化 MP4 + SRT + 清单）")
    parser.add_argument("--concat", action="store_true", help="额外输出拼接后的粗剪预览 preview_roughcut.mp4")
    parser.add_argument("--audio", type=Path, default=None, help="可选：配合 --concat 叠加的配音音频文件")
    return parser


def main(argv: list[str] | None = None) -> int:
    """命令行入口。"""
    args = _build_arg_parser().parse_args(argv)
    try:
        result = export_jianying_pack(
            input_dir=args.input_dir,
            manifest_path=args.manifest,
            output_dir=args.output_dir,
            concat_preview=args.concat,
            audio_path=args.audio,
        )
    except (FileNotFoundError, ValueError, MediaProcessingError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    print(
        f"[OK] 已生成剪映素材包：{result['project_name']} | "
        f"{result['clip_count']} 段 | 总时长 {result['total_duration_sec']}s | "
        f"{result['resolution']}@{result['fps']}fps"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

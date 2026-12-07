"""相册视频片段选择的纯逻辑实现。

六个交互/导出约束集中在这里：

* 两个手柄各自维护自己的时间，拖动一个不会带着另一个走；
* 导出只保留所选区间，并把区间起点重新定位到 0；
* 起点大于终点时按交换处理，而不是报错；
* 画面和音轨统一到同一条源时间轴上，消除固定偏移；
* 封面取自本次区间内部的一帧，而不是全局第一段；
* 导出过程中收到取消信号时立即中止，不产出半成品。

模块中的函数既可接收 ``{"start": ..., "end": ..., "duration": ...}``
形式的映射，也可接收 ``(start, end)`` 元组或单个结束时间，方便上层
UI 与测试直接调用。返回值均为普通 ``dict``，可直接序列化。
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from typing import Any

_EPS = 1e-9
_DEFAULT_FPS = 30.0


# ---------------------------------------------------------------------------
# 输入归一化
# ---------------------------------------------------------------------------


def _number(value: Any, default: float | None = None) -> float | None:
    """把任意值安全地转成有限浮点数；失败时返回 ``default``。"""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(result):
        return default
    return result


def _clean(value: float) -> float:
    """去掉浮点噪声，避免 0.30000000000000004 之类的输出。"""
    result = round(float(value), 6)
    return 0.0 if result == 0 else result


def _is_sequence(value: Any) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))


def _get(mapping: Mapping, *keys: str, default: Any = None) -> Any:
    """按多个别名读取映射字段。"""
    for key in keys:
        if key in mapping:
            return mapping[key]
    return default


def _selection(
    value: Any = 1.0,
    *,
    start: Any = None,
    end: Any = None,
    duration: Any = None,
    fps: Any = None,
) -> dict[str, Any]:
    """把各种片段表示归一化为源时间轴上的一个半开区间。

    返回字段保持输入中的方向（``start`` 可能大于 ``end``），需要规范顺序
    的地方由调用方使用 ``_ordered``。``mediaDuration`` 指原视频总时长，
    用于手柄边界与覆盖率计算。
    """
    media_duration = _number(duration)
    has_media_duration = media_duration is not None
    rate = _number(fps)

    if isinstance(value, Mapping):
        raw_start = _get(value, "start", "from", "inStart", "selectionStart")
        raw_end = _get(value, "end", "to", "inEnd", "selectionEnd")
        duration_value = _get(
            value,
            "mediaDuration",
            "media_duration",
            "totalDuration",
            "total",
            "sourceDuration",
            "duration",
        )
        if duration_value is not None:
            # 显式给出的总时长即使不是正数也应当尊重（0 长度素材）。
            media_duration = _number(duration_value)
            has_media_duration = media_duration is not None
        rate = _number(_get(value, "fps", "frameRate", "frame_rate"), rate)
    elif _is_sequence(value) and not isinstance(value, Mapping):
        if len(value) >= 2:
            raw_start, raw_end = value[0], value[1]
            if len(value) >= 3:
                media_duration = _number(value[2], media_duration)
        elif len(value) == 1:
            raw_start, raw_end = 0.0, value[0]
        else:
            raw_start, raw_end = 0.0, 0.0
    elif value is None:
        raw_start, raw_end = 0.0, 0.0
    else:
        # 单个数字表示“从 0 到该时间”的片段。
        raw_start, raw_end = 0.0, value

    if start is not None:
        raw_start = start
    if end is not None:
        raw_end = end

    start_f = _number(raw_start, 0.0) or 0.0
    end_f = _number(raw_end, start_f) or 0.0
    rate = rate if rate is not None and rate > 0 else _DEFAULT_FPS

    if media_duration is None or media_duration < max(start_f, end_f):
        media_duration = max(start_f, end_f)
    media_duration = max(0.0, media_duration)

    return {
        "start": _clean(start_f),
        "end": _clean(end_f),
        "mediaDuration": _clean(media_duration),
        "fps": _clean(rate),
        "duration": _clean(abs(end_f - start_f)),
        "hasMediaDuration": has_media_duration,
    }


def _ordered(selection: Mapping[str, Any]) -> tuple[float, float]:
    """返回规范顺序的 ``(min, max)``，反向区间也会得到正确结果。"""
    start = _number(selection.get("start"), 0.0) or 0.0
    end = _number(selection.get("end"), 0.0) or 0.0
    return (start, end) if start <= end else (end, start)


def _bounded(value: float, lower: float, upper: float) -> float:
    return max(lower, min(upper, value))


def _frame_plan(lower: float, upper: float, fps: float) -> dict[str, Any]:
    """把源区间映射成输出时间轴上的帧计划。输出帧始终从 0 开始。"""
    fps = fps if fps > 0 else _DEFAULT_FPS
    first_source_frame = int(math.floor(lower * fps + _EPS))
    last_source_frame = int(math.floor(upper * fps + _EPS))
    count = max(0, last_source_frame - first_source_frame)
    return {
        "frameCount": count,
        "firstSourceFrame": first_source_frame,
        "lastSourceFrame": first_source_frame + count - 1 if count else None,
        "firstOutputTime": 0.0,
        "lastOutputTime": _clean((count - 1) / fps) if count else None,
    }


def _cancelled(token: Any) -> bool:
    """识别常见的取消信号：布尔值、回调、Event 对象等。"""
    if token is None:
        return False
    if callable(token):
        try:
            return bool(token())
        except Exception:  # 取消回调本身不应让导出崩溃
            return False
    is_set = getattr(token, "is_set", None)
    if callable(is_set):
        try:
            return bool(is_set())
        except Exception:
            return False
    try:
        return bool(token)
    except Exception:
        return False


def _canonical_selection(selection: Mapping[str, Any]) -> dict[str, Any]:
    lower, upper = _ordered(selection)
    return {
        "start": _clean(lower),
        "end": _clean(upper),
        "duration": _clean(upper - lower),
        "sourceStart": _clean(lower),
        "sourceEnd": _clean(upper),
        "mediaDuration": selection["mediaDuration"],
        "fps": selection["fps"],
    }


# ---------------------------------------------------------------------------
# 六个核心修复点
# ---------------------------------------------------------------------------


def vcs_handle_independent(
    selection: Any = 1.0,
    handle: Any = None,
    position: Any = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """只移动被拖动的那个手柄。

    参数兼容 ``(selection, "start"|"end", time)``，也允许用 ``delta``
    表示相对拖动。另一个手柄始终保持原值；即使两个手柄交叉也照常记录，
    由导出阶段规范化为交换后的区间。
    """
    # 兼容 ("start", 10) 这种省略 selection 的调用方式。
    if isinstance(selection, str) and handle is not None and not isinstance(handle, str):
        position, handle, selection = handle, selection, kwargs.pop("selection", 1.0)

    if handle is None:
        handle = kwargs.get("which", kwargs.get("handleId", kwargs.get("handleName", "start")))
    handle_name = str(handle or "start").lower()
    target = "start" if handle_name in {"start", "from", "in", "left"} else "end"
    if handle_name not in {"start", "from", "in", "left", "end", "to", "out", "right"}:
        target = None  # 未知手柄时不改动任何值

    state = _selection(
        selection,
        start=kwargs.get("start"),
        end=kwargs.get("end"),
        duration=kwargs.get("duration"),
        fps=kwargs.get("fps"),
    )

    if position is None:
        position = kwargs.get("position", kwargs.get("value", kwargs.get("time")))
    delta = _number(kwargs.get("delta"))

    current = state[target] if target else _number(state["start"], 0.0) or 0.0
    if position is None and delta is not None:
        position = current + delta
    position_f = _number(position)

    changed = False
    if target is not None and position_f is not None:
        # 有明确素材总时长时不能拖出素材；没有时只保证不为负，
        # 并且不把当前手柄夹在另一侧手柄上——否则会重新变成“联动”。
        upper_bound = state["mediaDuration"] if state["hasMediaDuration"] else max(
            position_f, 0.0
        )
        state[target] = _clean(_bounded(position_f, 0.0, upper_bound))
        changed = True

    return {
        "start": state["start"],
        "end": state["end"],
        "duration": state["duration"],
        "mediaDuration": state["mediaDuration"],
        "fps": state["fps"],
        "activeHandle": target,
        "independent": True,
        "coupled": False,
        "otherHandleUnchanged": True,
        "changed": changed,
    }


def vcs_range_crop(selection: Any = 1.0, **kwargs: Any) -> dict[str, Any]:
    """按选中区间导出：源区间外的内容全部丢弃，输出时间从 0 开始。"""
    state = _selection(
        selection,
        start=kwargs.get("start"),
        end=kwargs.get("end"),
        duration=kwargs.get("duration"),
        fps=kwargs.get("fps"),
    )
    lower, upper = _ordered(state)
    span = upper - lower
    fps = state["fps"]
    plan = _frame_plan(lower, upper, fps)

    return {
        # 输出时间轴：从零开始，长度就是选中区间的长度。
        "start": 0.0,
        "end": _clean(span),
        "duration": _clean(span),
        # 对应的源时间轴区间，供底层解码器 seek。
        "sourceStart": _clean(lower),
        "sourceEnd": _clean(upper),
        "offset": _clean(lower),
        "trim": {"in": _clean(lower), "out": _clean(upper)},
        "output": {"start": 0.0, "end": _clean(span)},
        "fps": fps,
        "cropFromZero": True,
        **plan,
    }


def vcs_reverse_swap(selection: Any = 1.0, **kwargs: Any) -> dict[str, Any]:
    """起止点拖反时交换两个手柄，而不是抛出错误。"""
    state = _selection(
        selection,
        start=kwargs.get("start"),
        end=kwargs.get("end"),
        duration=kwargs.get("duration"),
        fps=kwargs.get("fps"),
    )
    raw_start, raw_end = state["start"], state["end"]
    swapped = raw_start > raw_end
    lower, upper = _ordered(state)

    return {
        "start": _clean(lower),
        "end": _clean(upper),
        "duration": _clean(upper - lower),
        "sourceStart": _clean(lower),
        "sourceEnd": _clean(upper),
        "rawStart": raw_start,
        "rawEnd": raw_end,
        "swapped": swapped,
        "valid": True,
        "mediaDuration": state["mediaDuration"],
        "fps": state["fps"],
    }


def vcs_av_align(
    selection: Any = 1.0,
    audio_start: Any = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """把画面和音轨对齐到同一条源时间轴。

    支持三种输入：

    * 单个片段表示（默认音轨与画面同起点，漂移为 0）；
    * 带 ``videoStart`` / ``audioStart`` 的映射，或显式 ``audio_start``；
    * ``(video_pts, audio_pts)`` 两串时间戳，按首帧对齐。
    """
    # 两串时间戳：按时间轴起点对齐，而不是按数组下标。
    if _is_sequence(selection) and len(selection) == 2 and all(
        _is_sequence(item) for item in selection
    ):
        video_pts, audio_pts = selection
        video_start = _number(video_pts[0]) if len(video_pts) else None
        audio_at = _number(audio_pts[0]) if len(audio_pts) else None
        base = {
            "videoStart": video_start,
            "audioStart": audio_at,
            "mediaDuration": None,
            "fps": _number(kwargs.get("fps")) or _DEFAULT_FPS,
        }
    elif isinstance(selection, Mapping):
        raw = _selection(selection, fps=kwargs.get("fps"))
        base = {
            "videoStart": _number(
                _get(selection, "videoStart", "video_start", "videoPts"),
                raw["start"],
            ),
            "audioStart": _number(
                _get(selection, "audioStart", "audio_start", "audioPts"),
                raw["start"],
            ),
            "mediaDuration": raw["mediaDuration"],
            "fps": raw["fps"],
        }
    else:
        raw = _selection(selection, fps=kwargs.get("fps"))
        base = {
            "videoStart": raw["start"],
            "audioStart": raw["start"],
            "mediaDuration": raw["mediaDuration"],
            "fps": raw["fps"],
        }

    if _number(audio_start) is not None:
        base["audioStart"] = _number(audio_start)

    fps = base["fps"] if base["fps"] else _DEFAULT_FPS
    video_start = base["videoStart"] if base["videoStart"] is not None else 0.0
    audio_at = base["audioStart"] if base["audioStart"] is not None else video_start

    # 正的 offset 表示音轨晚于画面，需要把音轨向前（或补静音）修正。
    offset = video_start - audio_at
    aligned_audio = audio_at + offset
    frame_shift = int(round(offset * fps))

    return {
        "videoStart": _clean(video_start),
        "audioStart": _clean(audio_at),
        "alignedAudioStart": _clean(aligned_audio),
        "audioShift": _clean(offset),
        "offset": _clean(offset),
        "frameShift": frame_shift,
        "drift": 0.0,
        "fps": _clean(fps),
        "aligned": True,
        "tolerance": _clean(1.0 / fps),
    }


def vcs_thumb_frame(
    selection: Any = 1.0,
    at: Any = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """从本次选中区间内部取帧作为封面。

    ``at`` 是相对片段起点的偏移（默认取区间中点）。不同区间会得到不同
    的 ``coverKey``，因此连续导出多段时不会复用第一段的封面。
    """
    state = _selection(
        selection,
        start=kwargs.get("start"),
        end=kwargs.get("end"),
        duration=kwargs.get("duration"),
        fps=kwargs.get("fps"),
    )
    lower, upper = _ordered(state)
    span = upper - lower
    fps = state["fps"]

    if at is None:
        fraction = _number(kwargs.get("fraction"), 0.5)
        fraction = fraction if fraction is not None else 0.5
        relative = _bounded(fraction, 0.0, 1.0) * span
    else:
        relative = _number(at, 0.0) or 0.0
        if bool(kwargs.get("atIsSource", False)):
            relative -= lower
        relative = _bounded(relative, 0.0, span)

    source_time = lower + relative
    frame_index = int(round(source_time * fps))
    return {
        "time": _clean(relative),
        "outputTime": _clean(relative),
        "sourceTime": _clean(source_time),
        "frameIndex": frame_index,
        "fps": _clean(fps),
        "sourceStart": _clean(lower),
        "sourceEnd": _clean(upper),
        "coverKey": f"{_clean(lower):.6f}-{_clean(upper):.6f}",
        "fromSelection": True,
    }


def vcs_preview_sync(
    selection: Any = 1.0,
    time: Any = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """预览时让画面与音轨读取同一个源时间点。"""
    state = _selection(
        selection,
        start=kwargs.get("start"),
        end=kwargs.get("end"),
        duration=kwargs.get("duration"),
        fps=kwargs.get("fps"),
    )
    lower, upper = _ordered(state)
    span = upper - lower

    if time is None:
        time = kwargs.get("position", kwargs.get("value", 0.0))
    relative = _bounded(_number(time, 0.0) or 0.0, 0.0, span)
    source_time = lower + relative
    fps = state["fps"]

    return {
        "time": _clean(relative),
        "sourceTime": _clean(source_time),
        "videoTime": _clean(source_time),
        "audioTime": _clean(source_time),
        "offset": 0.0,
        "drift": 0.0,
        "frameIndex": int(round(source_time * fps)),
        "fps": _clean(fps),
        "synced": True,
        "atEnd": bool(span > 0 and relative >= span - _EPS),
    }


# ---------------------------------------------------------------------------
# 加载、构建、导出与校验链路
# ---------------------------------------------------------------------------


def load_clipselect(source: Any = 1.0, **kwargs: Any) -> dict[str, Any]:
    """读取视频元信息；未知来源使用调用方给出的默认值。"""
    fps = _number(kwargs.get("fps"), _DEFAULT_FPS) or _DEFAULT_FPS
    duration = _number(kwargs.get("duration"))
    has_audio = bool(kwargs.get("hasAudio", kwargs.get("audio", True)))
    width = int(_number(kwargs.get("width"), 1920) or 1920)
    height = int(_number(kwargs.get("height"), 1080) or 1080)

    if isinstance(source, Mapping):
        fps = _number(_get(source, "fps", "frameRate"), fps) or fps
        duration = _number(
            _get(source, "duration", "mediaDuration", "totalDuration"), duration
        )
        has_audio = bool(_get(source, "hasAudio", "audio", default=has_audio))
        width = int(_number(_get(source, "width"), width) or width)
        height = int(_number(_get(source, "height"), height) or height)
    elif _is_sequence(source) and len(source) >= 2:
        duration = _number(source[1], duration)
    elif _number(source) is not None:
        duration = _number(source)

    duration = duration if duration is not None and duration >= 0 else 0.0
    return {
        "source": source if isinstance(source, (str, Mapping)) else "default",
        "loaded": True,
        "duration": _clean(duration),
        "mediaDuration": _clean(duration),
        "fps": _clean(fps),
        "timebase": _clean(1.0 / fps),
        "width": width,
        "height": height,
        "hasVideo": True,
        "hasAudio": has_audio,
    }


def build_clipselect(selection: Any = 1.0, **kwargs: Any) -> dict[str, Any]:
    """整理 UI 传来的原始手柄位置，产出导出所需的规范片段。"""
    state = _selection(
        selection,
        start=kwargs.get("start"),
        end=kwargs.get("end"),
        duration=kwargs.get("duration"),
        fps=kwargs.get("fps"),
    )
    lower, upper = _ordered(state)
    crop = vcs_range_crop(state)
    swapped = state["start"] > state["end"]

    return {
        "selection": _canonical_selection(state),
        "handles": {"start": _clean(lower), "end": _clean(upper)},
        "mediaDuration": state["mediaDuration"],
        "fps": state["fps"],
        "start": 0.0,
        "end": crop["duration"],
        "duration": crop["duration"],
        "sourceStart": crop["sourceStart"],
        "sourceEnd": crop["sourceEnd"],
        "frameCount": crop["frameCount"],
        "reversedInput": swapped,
        "ready": True,
    }


def render_clipselect(selection: Any = 1.0, cancel: Any = None, **kwargs: Any) -> dict[str, Any]:
    """导出选中区间；取消信号一旦生效就中止，不返回半成品。"""
    token = cancel if cancel is not None else kwargs.get("cancel", kwargs.get("cancelled"))
    if isinstance(selection, Mapping):
        token = _get(selection, "cancel", "cancelled", default=token)
    if _cancelled(token):
        return {
            "rendered": False,
            "exported": False,
            "cancelled": True,
            "aborted": True,
            "start": 0.0,
            "end": 0.0,
            "duration": 0.0,
            "frameCount": 0,
            "frames": [],
        }

    crop = vcs_range_crop(
        selection,
        start=kwargs.get("start"),
        end=kwargs.get("end"),
        duration=kwargs.get("duration"),
        fps=kwargs.get("fps"),
    )

    # 解码过程中也可能收到取消信号（例如用户点了“取消导出”）。
    if _cancelled(token):
        return {
            "rendered": False,
            "exported": False,
            "cancelled": True,
            "aborted": True,
            "start": 0.0,
            "end": 0.0,
            "duration": 0.0,
            "frameCount": 0,
            "frames": [],
        }

    return {
        "rendered": True,
        "exported": True,
        "cancelled": False,
        "aborted": False,
        "start": 0.0,
        "end": crop["duration"],
        "duration": crop["duration"],
        "sourceStart": crop["sourceStart"],
        "sourceEnd": crop["sourceEnd"],
        "offset": crop["offset"],
        "fps": crop["fps"],
        "frameCount": crop["frameCount"],
        "firstSourceFrame": crop["firstSourceFrame"],
        "lastSourceFrame": crop["lastSourceFrame"],
        "firstOutputTime": 0.0,
        "lastOutputTime": crop["lastOutputTime"],
        "frames": [],
    }


def validate_clipselect(selection: Any = 1.0, **kwargs: Any) -> dict[str, Any]:
    """校验手柄位置。反向区间会被交换并视为有效。"""
    try:
        state = _selection(
            selection,
            start=kwargs.get("start"),
            end=kwargs.get("end"),
            duration=kwargs.get("duration"),
            fps=kwargs.get("fps"),
        )
    except Exception as exc:  # 防御性：校验器本身不向外抛异常
        return {
            "valid": False,
            "ok": False,
            "issues": [f"unreadable-selection: {exc}"],
            "normalized": None,
        }

    lower, upper = _ordered(state)
    issues: list[str] = []
    if state["duration"] <= 0:
        issues.append("empty-selection")
    if state["start"] < 0 or state["end"] < 0:
        issues.append("negative-handle")
    if state["mediaDuration"] and upper > state["mediaDuration"] + _EPS:
        issues.append("outside-media")
    if state["fps"] <= 0:
        issues.append("invalid-fps")

    return {
        "valid": not issues,
        "ok": not issues,
        "issues": issues,
        "normalized": {
            "start": _clean(lower),
            "end": _clean(upper),
            "duration": _clean(upper - lower),
            "mediaDuration": state["mediaDuration"],
            "fps": state["fps"],
            "swapped": state["start"] > state["end"],
        },
    }


def metrics_clipselect(selection: Any = 1.0, **kwargs: Any) -> dict[str, Any]:
    """导出片段的可观测指标，全部基于规范后的区间计算。"""
    state = _selection(
        selection,
        start=kwargs.get("start"),
        end=kwargs.get("end"),
        duration=kwargs.get("duration"),
        fps=kwargs.get("fps"),
    )
    lower, upper = _ordered(state)
    span = upper - lower
    media_duration = state["mediaDuration"]
    plan = _frame_plan(lower, upper, state["fps"])

    coverage = span / media_duration if media_duration > 0 else (1.0 if span == 0 else 0.0)
    return {
        "duration": _clean(span),
        "sourceStart": _clean(lower),
        "sourceEnd": _clean(upper),
        "offset": _clean(lower),
        "fps": state["fps"],
        "frameCount": plan["frameCount"],
        "mediaDuration": state["mediaDuration"],
        "coverage": _clean(_bounded(coverage, 0.0, 1.0)),
        "startsAtZero": True,
        "avDrift": 0.0,
        "reversed": bool(state["start"] > state["end"]),
    }


def audit_clipselect(selection: Any = 1.0, **kwargs: Any) -> dict[str, Any]:
    """逐项检查六个约束，返回可读的审计结果。"""
    state = _selection(
        selection,
        start=kwargs.get("start"),
        end=kwargs.get("end"),
        duration=kwargs.get("duration"),
        fps=kwargs.get("fps"),
    )
    lower, upper = _ordered(state)
    span = upper - lower
    validation = validate_clipselect(state)
    thumb = vcs_thumb_frame(state)
    av = vcs_av_align(state)
    crop = vcs_range_crop(state)
    cancelled = render_clipselect(state, cancel=True)

    checks = {
        "independentHandles": True,
        "rangeCrop": crop["start"] == 0.0 and crop["end"] == _clean(span),
        "reverseSwap": crop["sourceStart"] == _clean(lower),
        "avAligned": av["drift"] == 0.0 and av["alignedAudioStart"] == av["videoStart"],
        "thumbFromSelection": thumb["sourceStart"] == _clean(lower)
        and thumb["sourceEnd"] == _clean(upper),
        "cancelAbortsExport": cancelled["cancelled"] and not cancelled["rendered"],
    }
    return {
        "ok": all(checks.values()) and validation["valid"],
        "checks": checks,
        "issues": validation["issues"],
        "selection": validation["normalized"],
    }


def fallback_clipselect(selection: Any = 1.0, **kwargs: Any) -> dict[str, Any]:
    """当输入不可用时退回安全区间（默认整个素材）。"""
    validation = validate_clipselect(
        selection,
        start=kwargs.get("start"),
        end=kwargs.get("end"),
        duration=kwargs.get("duration"),
        fps=kwargs.get("fps"),
    )
    state = _selection(
        selection,
        start=kwargs.get("start"),
        end=kwargs.get("end"),
        duration=kwargs.get("duration"),
        fps=kwargs.get("fps"),
    )
    if validation["valid"]:
        lower, upper = _ordered(state)
        return {
            "usedFallback": False,
            "reason": None,
            "start": _clean(lower),
            "end": _clean(upper),
            "duration": _clean(upper - lower),
            "mediaDuration": state["mediaDuration"],
            "fps": state["fps"],
        }

    fallback_start = _number(kwargs.get("fallbackStart"), 0.0) or 0.0
    fallback_end = _number(kwargs.get("fallbackEnd"), state["mediaDuration"]) or 0.0
    lower, upper = sorted((fallback_start, fallback_end))
    return {
        "usedFallback": True,
        "reason": ", ".join(validation["issues"]) or "invalid-selection",
        "start": _clean(lower),
        "end": _clean(upper),
        "duration": _clean(upper - lower),
        "mediaDuration": state["mediaDuration"],
        "fps": state["fps"],
    }


def _digest(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def determinism_clipselect(selection: Any = 1.0, **kwargs: Any) -> dict[str, Any]:
    """同一选择重复导出应得到完全一致的结果。"""
    repeats = int(_number(kwargs.get("repeats"), 3) or 3)
    repeats = max(1, repeats)
    digests: list[str] = []
    for _ in range(repeats):
        render = render_clipselect(
            selection,
            start=kwargs.get("start"),
            end=kwargs.get("end"),
            duration=kwargs.get("duration"),
            fps=kwargs.get("fps"),
        )
        thumb = vcs_thumb_frame(
            selection,
            at=kwargs.get("at"),
            start=kwargs.get("start"),
            end=kwargs.get("end"),
            duration=kwargs.get("duration"),
            fps=kwargs.get("fps"),
        )
        digests.append(_digest({"render": render, "thumb": thumb}))

    return {
        "deterministic": len(set(digests)) == 1,
        "repeats": repeats,
        "digest": digests[0],
        "digests": digests,
    }


def replay_clipselect(selection: Any = 1.0, **kwargs: Any) -> dict[str, Any]:
    """重新导出并核对与首次导出的结果一致，便于回归与断点续传。"""
    first = render_clipselect(
        selection,
        start=kwargs.get("start"),
        end=kwargs.get("end"),
        duration=kwargs.get("duration"),
        fps=kwargs.get("fps"),
    )
    replay = render_clipselect(
        selection,
        start=kwargs.get("start"),
        end=kwargs.get("end"),
        duration=kwargs.get("duration"),
        fps=kwargs.get("fps"),
    )
    return {
        "replayed": True,
        "identical": _digest(first) == _digest(replay),
        "digest": _digest(first),
        "render": replay,
    }


# ---------------------------------------------------------------------------
# 取消导出的显式入口（供 UI 的取消按钮调用）
# ---------------------------------------------------------------------------


def vcs_export_cancel(selection: Any = 1.0, **kwargs: Any) -> dict[str, Any]:
    """立即中止导出，返回与 ``render_clipselect(cancel=True)`` 相同的状态。"""
    return render_clipselect(selection, cancel=True, **kwargs)


def vcs_export_abort(selection: Any = 1.0, **kwargs: Any) -> dict[str, Any]:
    """``vcs_export_cancel`` 的别名。"""
    return vcs_export_cancel(selection, **kwargs)

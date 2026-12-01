from __future__ import annotations

import base64
import io
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import wave
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any, Iterable, Iterator

from . import local_transcription as local


SOURCE = "dashscope"
DEFAULT_MODEL = "qwen-audio-3.1-asr-flash"
MODELS = (DEFAULT_MODEL, "qwen3-asr-flash")
DEFAULT_URL = "https://dashscope.aliyuncs.com/api/v1"
REQUEST_PATH = "/services/aigc/multimodal-generation/generation"
SAMPLE_RATE = 16000
CHUNK_SECONDS = 120


class CloudError(RuntimeError):
    def __init__(self, message: str, *, stop_job: bool = False) -> None:
        super().__init__(message)
        self.stop_job = stop_job


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Settings:
    key: str = field(repr=False)
    model: str
    base_url: str


def settings_from_body(body: Any) -> Settings | None:
    if body is None:
        return None
    if not isinstance(body, dict):
        raise ValueError("转写设置格式不正确。")
    engine = body.get("engine", "local")
    if engine == "local":
        return None
    if engine != "dashscope":
        raise ValueError("请选择本地 GPU 或百炼在线转写。")
    key = body.get("apiKey", "")
    if not isinstance(key, str) or not re.fullmatch(r"[!-~]{8,256}", key.strip()):
        raise ValueError("请输入有效格式的百炼 API Key。")
    model = body.get("model", DEFAULT_MODEL)
    if model not in MODELS:
        raise ValueError("请选择支持的百炼 ASR 模型。语音合成模型无法用于转写。")
    base = body.get("baseUrl") or DEFAULT_URL
    if not isinstance(base, str):
        raise ValueError("百炼 API 地址格式不正确。")
    url = urllib.parse.urlsplit(base.strip())
    host = url.hostname or ""
    known_host = host in {
        "dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com", "cn-beijing.maas.qianwenaiapi.com",
    } or re.fullmatch(r"[a-z0-9-]+\.(cn-beijing|ap-southeast-1)\.maas\.aliyuncs\.com", host)
    if (
        url.scheme != "https" or not known_host or url.netloc.lower() != host
        or url.path.rstrip("/") not in {"", "/api/v1"} or url.query or url.fragment
    ):
        raise ValueError("请输入百炼官方 HTTPS 地址，路径使用 /api/v1。")
    return Settings(key.strip(), model, f"https://{host}/api/v1")


def response_error(status: int | None = None, code: Any = "", request_id: Any = "") -> CloudError:
    code = code if isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,96}", code) else ""
    request_id = request_id if isinstance(request_id, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,96}", request_id) else ""
    stop_job = False
    if status == 402 or code in ("Arrearage", "InsufficientBalance", "AllocationQuota.FreeTierOnly",
                                 "BudgetLimitExceeded", "PostpaidBillOverdue"):
        message, stop_job = "百炼账户余额或额度不足，请检查费用与额度。", True
    elif status in (401, 403) or code in ("InvalidApiKey", "invalid_api_key", "InvalidAccessKeyId", "AccessDenied", "ModelAccessDenied"):
        message, stop_job = "百炼鉴权失败。请核对 API Key、地域和所选 ASR 模型权限。", True
    elif status == 404 or code in ("ModelNotFound", "ResourceNotFound", "InvalidModel"):
        message, stop_job = "百炼接口或 ASR 模型不可用。请检查服务地址及模型开通状态。", True
    elif status == 429 or code == "Throttling" or code.startswith("Throttling."):
        message, stop_job = "百炼请求达到限流，请稍后重试。", True
    elif code == "InvalidFile.AudioLengthError":
        message = "百炼判定该音频分段的时长超出模型允许范围。"
    elif code in ("DataInspectionFailed", "data_inspection_failed"):
        message = "百炼的内容检测拦截了该音频分段。"
    elif status == 413:
        message = "百炼拒绝了过大的请求。"
    elif status == 400 or code == "InvalidParameter":
        message = "百炼拒绝了当前请求。请核对模型及音频输入。"
    else:
        message = "百炼请求失败，请检查服务状态后重试。"
    details = [item for item in (f"HTTP {status}" if status is not None else "", code,
                                 f"请求 ID {request_id}" if request_id else "") if item]
    if details:
        message += f"（{' · '.join(details)}）"
    return CloudError(message, stop_job=stop_job)


def sse_objects(lines: Iterable[bytes]) -> Iterator[dict[str, Any]]:
    for line in lines:
        if line.startswith(b"data:"):
            data = line[5:].strip()
            if data and data != b"[DONE]":
                yield json.loads(data)


def response_objects(response: Any) -> Iterator[dict[str, Any]]:
    if response.headers.get_content_type() == "text/event-stream":
        yield from sse_objects(response)
    else:
        yield json.load(response)


def no_words(payload: dict[str, Any]) -> bool:
    code = payload.get("code")
    return code == "ASR_RESPONSE_HAVE_NO_WORDS" or (
        code == "CLIENT_ERROR" and payload.get("message") == "ASR_RESPONSE_HAVE_NO_WORDS"
    )


def response_segments(objects: Iterable[dict[str, Any]], offset: int, duration: int) -> list[dict[str, Any]]:
    completed: dict[tuple[Any, Any], dict[str, Any]] = {}
    full_text = ""
    unfinished: dict[tuple[Any, Any], str] = {}
    saw_result = False
    for payload in objects:
        if not isinstance(payload, dict):
            raise CloudError("百炼返回了无法读取的转写结果。")
        if payload.get("code"):
            if no_words(payload):
                saw_result = True
                continue
            raise response_error(code=payload["code"], request_id=payload.get("request_id"))
        output = payload.get("output")
        if not isinstance(output, dict):
            continue
        if isinstance(output.get("text"), str):
            saw_result = True
            full_text = output["text"].strip() or full_text
        choices = output.get("choices")
        if isinstance(choices, list):
            saw_result = True
            for choice in choices:
                if choice.get("finish_reason") == "length":
                    raise CloudError("百炼未返回完整的转写，请重试该课次。")
                content = choice.get("message", {}).get("content", [])
                if isinstance(content, str):
                    full_text += content
                elif isinstance(content, list):
                    full_text += "".join(item.get("text", "") for item in content if isinstance(item, dict))
        sentences = output.get("sentences")
        if not isinstance(sentences, list):
            sentences = [output["sentence"]] if isinstance(output.get("sentence"), dict) else []
        else:
            saw_result = True
        for sentence in sentences:
            if not isinstance(sentence, dict) or not isinstance(sentence.get("text"), str):
                continue
            saw_result = True
            text = sentence["text"].strip()
            begin, end = sentence.get("begin_time"), sentence.get("end_time")
            identity = sentence.get("channel_id", 0), sentence.get("sentence_id", begin)
            if identity in completed and not sentence.get("sentence_end", True):
                continue
            if text and sentence.get("sentence_end", True) and type(begin) is int and type(end) is int and 0 <= begin < end:
                begin, end = min(begin, duration), min(end, duration)
                if begin < end:
                    unfinished.pop(identity, None)
                    completed[identity] = {
                        "res": text, "startMs": offset + begin, "endMs": offset + end, "timestampPrecision": "sentence",
                    }
            else:
                if text:
                    unfinished[identity] = text

    if not saw_result:
        raise CloudError("百炼响应里没有可读取的转写结果。")
    if unfinished:
        raise CloudError("百炼返回了尚未完成的转写，请重试该课次。")
    segments = sorted(completed.values(), key=lambda item: (item["startMs"], item["endMs"]))
    if full_text and "".join(full_text.split()) != "".join(
        character for item in segments for character in item["res"] if not character.isspace()
    ):
        return [{"res": full_text.strip(), "startMs": offset, "endMs": offset + duration, "timestampPrecision": "chunk"}]
    return segments


def recognize_chunk(settings: Settings, data: bytes, offset: int, duration: int) -> list[dict[str, Any]]:
    base64_audio = "data:audio/wav;base64," + base64.b64encode(data).decode("ascii")
    uses_timestamps = settings.model == DEFAULT_MODEL
    if uses_timestamps:
        content = {"type": "input_audio", "input_audio": {"data": base64_audio}}
        parameters = {"format": "wav", "sample_rate": str(SAMPLE_RATE)}
    else:
        content = {"audio": base64_audio}
        parameters = {"asr_options": {"enable_itn": False}}
    body = {
        "model": settings.model,
        "input": {"messages": [{"role": "user", "content": [content]}]},
        "parameters": parameters,
    }
    request = urllib.request.Request(
        settings.base_url + REQUEST_PATH,
        data=json.dumps(body, separators=(",", ":")).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + settings.key,
            "Content-Type": "application/json",
            "X-DashScope-SSE": "enable" if uses_timestamps else "disable",
        },
        method="POST",
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=120) as response:
            return response_segments(response_objects(response), offset, duration)
    except urllib.error.HTTPError as exc:
        code = ""
        request_id = exc.headers.get("X-Request-Id", "")
        try:
            body = exc.read(8192)
            if exc.headers.get_content_type() == "text/event-stream":
                payload = next((event for event in sse_objects(body.splitlines())
                                if isinstance(event, dict) and event.get("code")), None)
            else:
                payload = json.loads(body)
            if isinstance(payload, dict):
                if exc.code == 400 and no_words(payload):
                    return []
                code = payload.get("code", "")
                request_id = payload.get("request_id") or request_id
        except (OSError, ValueError):
            pass
        finally:
            exc.close()
        raise response_error(exc.code, code, request_id) from None
    except OSError:
        raise CloudError("无法连接百炼或请求超时，请检查网络后重试。", stop_job=True) from None
    except (ValueError, TypeError, AttributeError):
        raise CloudError("百炼返回了无法读取的转写结果。") from None


def recognize_wave(path: Path, settings: Settings) -> Iterator[tuple[int, list[dict[str, Any]]]]:
    with wave.open(str(path), "rb") as audio:
        if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, SAMPLE_RATE):
            raise CloudError("音频预处理失败，请确认本地音频环境已就绪。")
        offset_frames = 0
        total_frames = audio.getnframes()
        if not total_frames:
            raise CloudError("音轨没有音频数据，请检查音轨是否完整。")
        chunk_frames = CHUNK_SECONDS * SAMPLE_RATE
        while offset_frames < total_frames:
            remaining = total_frames - offset_frames
            # Keep sub-second tails with the previous chunk instead of uploading them alone.
            size = remaining if chunk_frames < remaining < chunk_frames + SAMPLE_RATE else min(remaining, chunk_frames)
            data = audio.readframes(size)
            if len(data) != size * 2:
                raise CloudError("音频文件数据不完整，请重新提取音轨。")
            with io.BytesIO() as part:
                with wave.open(part, "wb") as writer:
                    writer.setparams(audio.getparams())
                    writer.writeframes(data)
                frames = len(data) // 2
                offset = round(1000 * offset_frames / SAMPLE_RATE)
                duration = round(1000 * frames / SAMPLE_RATE)
                try:
                    segments = recognize_chunk(settings, part.getvalue(), offset, duration)
                except CloudError as exc:
                    location = f"音轨 {offset / 1000:.2f}–{(offset + duration) / 1000:.2f} 秒"
                    raise CloudError(f"{exc}（{settings.model} · {location}）", stop_job=exc.stop_job) from None
            offset_frames += frames
            yield min(99, offset_frames * 100 // total_frames), segments


def transcribe_sources(
    sources: Iterable[tuple[int, dict[str, Any]]], settings: Settings,
) -> Iterator[dict[str, Any]]:
    yield {"kind": "device", "device": "dashscope"}
    with TemporaryDirectory(prefix="seu-cloud-asr-") as directory:
        for index, source in sources:
            started = perf_counter()
            original = Path(source["path"])
            path = original if source.get("temporaryAudio") else Path(directory) / f"{index}.wav"
            remaining = source.get("remainingUrls", [])
            audio_seconds = 0.0
            try:
                yield {"kind": "progress", "index": index, "percent": 0}
                if path != original:
                    preparation = perf_counter()
                    local.normalize_audio(original, path)
                    audio_seconds += perf_counter() - preparation
                segments = []
                while True:
                    for progress, part in recognize_wave(path, settings):
                        segments.extend(part)
                        yield {"kind": "progress", "index": index, "percent": progress}
                    if segments or not remaining:
                        break
                    yield {"kind": "extracting", "index": index}
                    preparation = perf_counter()
                    remaining = local.prefetch_replay_audio(remaining, path)
                    audio_seconds += perf_counter() - preparation
                    if remaining is None:
                        break
                if not segments:
                    raise CloudError("未识别到语音，请检查教师音轨。")
                outcome = {"kind": "result", "segments": segments}
            except CloudError as exc:
                outcome = {"kind": "fatal" if exc.stop_job else "error", "message": str(exc)}
            except (OSError, ValueError, RuntimeError, wave.Error):
                outcome = {"kind": "error", "message": "无法读取音轨，请检查音视频文件。"}
            finally:
                path.unlink(missing_ok=True)
            yield {
                **outcome, "index": index, "audioSeconds": audio_seconds,
                "recognitionSeconds": perf_counter() - started - audio_seconds,
            }
            if outcome["kind"] == "fatal":
                return

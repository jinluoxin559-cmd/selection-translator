from __future__ import annotations

import base64
import concurrent.futures
import json
import re
import threading
import time
from typing import Callable, Generator, List, Optional, Tuple
from urllib.parse import urlparse

import requests
from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QImage

from config import AppConfig, DEFAULT_SYSTEM_PROMPT
from format_utils import _split_md_row, clean_llm_markdown, looks_like_rich_markdown

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_THAI_RE = re.compile(r"[\u0E00-\u0E7F]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_ENG_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_EMPTY_TABLE_ROW_RE = re.compile(r"^\|(?:\s*\|)+$")
_FILENAME_RE = re.compile(
    r"\b[\w.-]+\.(?:exe|json|log|txt|py|md|png|jpg|jpeg|gif|pdf|docx?|xlsx?|pptx?|zip|rar|7z|html?|css|js|ts|bat|sh|dll|ini|cfg|yaml|yml)\b",
    re.IGNORECASE,
)

# Shared HTTP session with keep-alive connection pooling (saves TLS handshakes across parallel requests)
_HTTP_SESSION = requests.Session()
_HTTP_ADAPTER = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=16)
_HTTP_SESSION.mount("https://", _HTTP_ADAPTER)
_HTTP_SESSION.mount("http://", _HTTP_ADAPTER)


def _is_retryable_status(status_code: int) -> bool:
    return status_code in (408, 429, 500, 502, 503, 504)


def _sleep_cancelable(seconds: float, cancel_event: threading.Event | None) -> bool:
    """Sleep up to `seconds`, returning True if cancelled."""
    if seconds <= 0:
        return bool(cancel_event and cancel_event.is_set())
    if cancel_event is not None:
        return cancel_event.wait(seconds)
    time.sleep(seconds)
    return False


def _post_with_retry(
    endpoint: str,
    headers: dict,
    payload: dict,
    timeout: int,
    stream: bool,
    cancel_event: threading.Event | None = None,
    max_attempts: int = 3,
) -> requests.Response:
    """POST with automatic retry on stale keep-alive sockets, transient network drops, and HTTP 429/5xx."""
    proxies = _proxies_for(endpoint)
    backoffs = (0.5, 1.5, 3.0)
    last_exc: Exception | None = None

    for attempt in range(max_attempts):
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("已取消请求")
        try:
            resp = _HTTP_SESSION.post(
                endpoint,
                headers=headers,
                json=payload,
                stream=stream,
                timeout=timeout,
                proxies=proxies,
            )
        except requests.exceptions.ConnectionError as exc:
            last_exc = RuntimeError(f"无法连接到服务 ({endpoint})，请检查网络或本地服务是否已启动。")
            # Stale keep-alive connections often fail once; retry immediately on first drop
            if attempt + 1 < max_attempts:
                if _sleep_cancelable(0.15 if attempt == 0 else backoffs[min(attempt, len(backoffs) - 1)], cancel_event):
                    raise RuntimeError("已取消请求")
                continue
            raise last_exc from exc
        except requests.exceptions.Timeout as exc:
            last_exc = RuntimeError("请求超时，请检查网络或调大超时时间。")
            if attempt + 1 < max_attempts:
                if _sleep_cancelable(backoffs[min(attempt, len(backoffs) - 1)], cancel_event):
                    raise RuntimeError("已取消请求")
                continue
            raise last_exc from exc
        except requests.exceptions.RequestException as exc:
            last_exc = RuntimeError(f"网络请求失败：{exc}")
            if attempt + 1 < max_attempts:
                if _sleep_cancelable(backoffs[min(attempt, len(backoffs) - 1)], cancel_event):
                    raise RuntimeError("已取消请求")
                continue
            raise last_exc from exc

        if resp.status_code == 200:
            return resp

        detail = ""
        try:
            body = resp.json()
            detail = body.get("error", {}).get("message", "") or str(body)
        except Exception:
            detail = resp.text[:240]
        status_code = resp.status_code
        resp.close()

        if _is_retryable_status(status_code) and attempt + 1 < max_attempts:
            if _sleep_cancelable(backoffs[min(attempt, len(backoffs) - 1)], cancel_event):
                raise RuntimeError("已取消请求")
            continue

        if status_code == 401:
            raise RuntimeError(f"认证失败 (401)：API Key 无效或已过期。\n{detail}")
        if status_code == 404:
            raise RuntimeError(f"接口或模型不存在 (404)：请检查 API Base URL 与模型名称。\n{detail}")
        raise RuntimeError(f"接口返回错误 ({status_code})：{detail}")

    if last_exc:
        raise last_exc
    raise RuntimeError("网络请求失败")
def _is_local_or_lan(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return (
        host in ("localhost", "127.0.0.1", "::1")
        or host.startswith("192.168.")
        or host.startswith("10.")
        or any(host.startswith(f"172.{i}.") for i in range(16, 32))
    )


def _proxies_for(url: str) -> dict | None:
    if _is_local_or_lan(url):
        return {"http": None, "https": None}
    return None


def _contains_mostly_chinese(text: str) -> bool:
    if not text:
        return False
    # Ignore filenames (e.g. SelectionTranslator.exe), digits, dates, and table symbols when detecting language
    cleaned = _FILENAME_RE.sub("", text)
    cjk_count = len(_CJK_RE.findall(cleaned))
    if cjk_count == 0:
        return False
    latin_count = len(_LATIN_RE.findall(cleaned))
    thai_count = len(_THAI_RE.findall(cleaned))
    total_letters = cjk_count + latin_count + thai_count
    if total_letters == 0:
        return True
    return (cjk_count / total_letters) >= 0.30


def _build_system_message(
    base_prompt: str, text: str, target_lang: str, is_rich: bool = False
) -> str:
    """Place ALL translation & layout rules in the system prompt so the user message contains ONLY raw source text."""
    resolved = _resolve_target_lang(text, target_lang)
    lang_map = {
        "zh": "自然、准确的简体中文",
        "en": "自然、地道的英文",
        "th": "自然、地道的泰语（ภาษาไทย）",
        "ja": "自然、地道的日文",
        "ko": "自然、地道的韩文",
    }
    target_desc = lang_map.get(resolved, "自然、准确的简体中文")

    has_thai = bool(_THAI_RE.search(text))
    thai_hint = ""
    if resolved == "th":
        thai_hint = "\n泰语要求：请使用自然、礼貌、符合泰国本地日常/App界面及商务习惯的现代泰语，保留品牌名、产品名、数字、货币与日期格式。"
    elif has_thai and resolved == "zh":
        thai_hint = "\n泰语要求：请准确切分无空格泰语句子，保留品牌名、套餐名、数字与资费信息（如 บาท/เดือน 译为「泰铢/月」、ไม่รวม VAT 译为「不含增值税」），确保中文表达自然准确。"

    if is_rich:
        rules = (
            "排版要求：用户消息采用 Markdown 保留了原文的标题(#)、加粗(**)、列表(- / 1.)、表格(|...|)与 <br> 换行。"
            "请逐行逐列完整翻译所有源语言文本，1:1 保持所有 Markdown 符号、表格列数、<br> 换行、缩进和空行不变；"
            "若表格同时含中英文或泰文且目标为中文，保留已有中文仅翻译外文部分；不要包裹 ``` 代码块。"
        )
    else:
        rules = (
            "排版要求：严格 1:1 保留用户原文的换行、空行、缩进、编号/项目符号、制表符与段落结构，禁止把多行合并为一行；"
            "若原文不是 Markdown，不要额外添加任何 Markdown 符号。"
        )

    base = (base_prompt or "").strip() or DEFAULT_SYSTEM_PROMPT
    return (
        f"{base}\n"
        f"任务：将用户发送的整段原文直接翻译为{target_desc}。{thai_hint}\n"
        f"{rules}\n"
        "严禁输出任何指令说明、前缀或额外解释，只输出译文本身。"
    )


def _build_endpoint(api_base: str) -> str:
    base = api_base.strip().rstrip("/")
    if not base:
        raise ValueError("API Base URL 不能为空，请在设置中配置。")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def _build_headers(config: AppConfig) -> dict:
    headers = {"Content-Type": "application/json"}
    api_key = config.api_key.strip()
    is_local = "localhost" in config.api_base or "127.0.0.1" in config.api_base
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    elif is_local:
        headers["Authorization"] = "Bearer ollama"
    else:
        raise ValueError("未配置 API Key，请点击右上角 ⚙ 打开设置填写。")
    return headers


def _build_image_ocr_prompt(model_name: str = "") -> str:
    if model_name.lower() == "glm-4v-flash":
        return (
            "请准确识别并逐行提取图片中出现的所有原始文字（包括泰文、中文、英文、日文、韩文、数字及符号）。\n"
            "要求：\n"
            "1. 只输出图片中的原始文字，不要翻译，不要解释，不要使用 ``` 代码块；若包含泰文，请完整准确保留泰语辅音、元音和声调符号。\n"
            "2. 按图片从上到下的排版分行输出；只有当图片中明确是带表格线的多列表格时，才用 Markdown 表格输出，绝不要输出空白表格行。"
        )
    return (
        "请完整、逐行识别并提取图片中的全部原始文字（不要翻译，不要解释，严禁输出 JSON 格式，严禁使用 ``` 代码块；若包含泰文请准确保留所有泰语字符与声调符号）。\n"
        "- 若图片是表格或多列对齐列表，必须用标准 Markdown 表格（| 列1 | 列2 | ... |）完整输出每一行（从第一行到最后一行，包括第一列序号），绝不能遗漏任何一行或输出空表格行。\n"
        "- 表格单元格内如果有多行内容，必须在同一行内用 <br> 分隔，严禁把同一个表格行拆成多行。\n"
        "- 若图片是海报、App界面、普通段落、标题或列表，直接按原图换行逐行输出文字，不要强行套用表格。\n"
        "- 完整保留序号、文件名、人名、日期、数字和单位。"
    )


def _encode_image_data_url(png_bytes: bytes) -> str:
    """Compress large screenshots to crisp JPEG (quality 88) to cut upload size by 4x-6x."""
    if len(png_bytes) > 100_000:
        try:
            img = QImage()
            if img.loadFromData(png_bytes, "PNG"):
                buf = QBuffer()
                buf.open(QIODevice.OpenModeFlag.WriteOnly)
                if img.save(buf, "JPG", 88):
                    jpg_bytes = bytes(buf.data())
                    if jpg_bytes and len(jpg_bytes) < len(png_bytes) * 0.8:
                        return f"data:image/jpeg;base64,{base64.b64encode(jpg_bytes).decode('ascii')}"
        except Exception:
            pass
    return f"data:image/png;base64,{base64.b64encode(png_bytes).decode('ascii')}"


def _ocr_image_to_markdown(
    png_bytes: bytes,
    config: AppConfig,
    cancel_event: threading.Event | None = None,
) -> str:
    endpoint = _build_endpoint(config.api_base)
    headers = _build_headers(config)
    primary_model = (config.vision_model or "").strip() or config.model.strip()
    data_url = _encode_image_data_url(png_bytes)

    # Build fallback chain for Zhipu free vision endpoints:
    # Try primary (e.g. glm-4.6v-flash) twice with a short 0.5s backoff on 429 before falling back to glm-4v-flash.
    attempts: list[tuple[str, float]] = [(primary_model, 0.0)]
    if "open.bigmodel.cn" in endpoint.lower():
        if primary_model.lower() != "glm-4v-flash":
            attempts.append((primary_model, 0.5))
        for fb in ("glm-4.6v-flash", "glm-4v-flash"):
            if fb.lower() != primary_model.lower():
                attempts.append((fb, 0.0))

    last_err: Exception | None = None
    for idx, (model_name, wait_before) in enumerate(attempts):
        if cancel_event and cancel_event.is_set():
            return ""
        if wait_before > 0:
            if cancel_event and cancel_event.wait(wait_before):
                return ""
            elif not cancel_event:
                time.sleep(wait_before)

        # Zhipu glm-4v-flash strictly enforces max_tokens in [1, 1024]
        max_tok = 1024 if model_name.lower() == "glm-4v-flash" else 4096
        payload = {
            "model": model_name,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {"url": data_url},
                        },
                        {
                            "type": "text",
                            "text": _build_image_ocr_prompt(model_name),
                        },
                    ],
                }
            ],
            "max_tokens": max_tok,
            "temperature": 0.1,
            "stream": True,
        }
        # Disable thinking mode on Zhipu GLM-4.xV thinking models for faster direct OCR output
        if "open.bigmodel.cn" in endpoint.lower() and any(
            k in model_name.lower() for k in ("glm-4.6v", "glm-4.5v", "glm-4.1v")
        ):
            payload["thinking"] = {"type": "disabled"}

        try:
            is_last = idx + 1 >= len(attempts)
            chunks = list(
                _stream_chat_request(
                    endpoint,
                    headers,
                    payload,
                    max(config.timeout, 60),
                    cancel_event,
                    max_attempts=2 if is_last else 1,
                )
            )
            return clean_llm_markdown("".join(chunks))
        except RuntimeError as exc:
            last_err = exc
            # Fall back on 429 / busy / 5xx errors
            if idx + 1 < len(attempts) and any(
                tok in str(exc) for tok in ("(429)", "(500)", "(502)", "(503)", "访问量过大")
            ):
                continue
            raise

    if last_err:
        raise last_err
    return ""


def _resolve_target_lang(text: str, target_lang: str) -> str:
    if target_lang == "auto":
        return "en" if _contains_mostly_chinese(text) else "zh"
    if target_lang == "auto_th":
        return "th" if _contains_mostly_chinese(text) else "zh"
    return target_lang


def _segment_needs_translation(segment: str, resolved_lang: str) -> bool:
    s = segment.strip()
    if not s:
        return False
    # Skip pure numbers, dates, punctuation, or standalone filenames
    if re.fullmatch(r"[\d\s./:\-+%#,()\[\]@_]+", s):
        return False
    if _FILENAME_RE.fullmatch(s):
        return False

    if resolved_lang == "zh":
        if _THAI_RE.search(s):
            return True
        if any(ord(ch) > 127 and not _CJK_RE.match(ch) for ch in s):
            return True
        eng_words = _ENG_WORD_RE.findall(_FILENAME_RE.sub("", s))
        if not eng_words:
            return False
        cjk = _CJK_RE.findall(s)
        if not cjk:
            return True
        # Mixed line with Chinese: translate only if there is an actual English phrase (>= 3 words)
        return len(eng_words) >= 3
    if resolved_lang == "th":
        eng_words = _ENG_WORD_RE.findall(_FILENAME_RE.sub("", s))
        return bool(_CJK_RE.search(s) or eng_words)
    if resolved_lang == "en":
        return bool(_CJK_RE.search(s) or _THAI_RE.search(s))
    return True


def _is_pure_markdown_table(text: str) -> bool:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 3:
        return False
    if not all(ln.startswith("|") and ln.endswith("|") for ln in lines):
        return False
    return bool(re.match(r"^\|[\s:\-|]+\|$", lines[1]) and "-" in lines[1])


def _translate_markdown_table_fast(
    table_md: str,
    config: AppConfig,
    target_lang: str,
    cancel_event: threading.Event | None = None,
) -> str:
    """Translate only unique cells needing translation in parallel batches -> 3x-10x faster and 100% layout-safe."""
    resolved_lang = _resolve_target_lang(table_md, target_lang)
    lang_map = {
        "zh": "自然、准确的简体中文",
        "en": "自然、地道的英文",
        "th": "自然、地道的泰语（ภาษาไทย）",
        "ja": "自然、地道的日文",
        "ko": "自然、地道的韩文",
    }
    lang_desc = lang_map.get(resolved_lang, "自然、准确的简体中文")

    lines = [ln.strip() for ln in table_md.splitlines() if ln.strip()]
    rows = [_split_md_row(ln) for ln in lines]

    unique_segs: List[str] = []
    seen: set[str] = set()
    for r_idx, row in enumerate(rows):
        if r_idx == 1:
            continue
        for cell in row:
            for seg in re.split(r"<br\s*/?>", cell, flags=re.IGNORECASE):
                s = seg.strip()
                if s and s not in seen and _segment_needs_translation(s, resolved_lang):
                    seen.add(s)
                    unique_segs.append(s)

    if not unique_segs:
        return table_md

    endpoint = _build_endpoint(config.api_base)
    headers = _build_headers(config)
    timeout = max(config.timeout, 45)

    def _run_batch(batch: List[str]) -> dict[str, str]:
        if cancel_event and cancel_event.is_set():
            return {}
        numbered = "\n".join(f"[{i}] {txt}" for i, txt in enumerate(batch))
        extra_rule = (
            "若条目中同时含中文和英文，保留原有中文，仅翻译英文部分。"
            if resolved_lang == "zh"
            else "保留文件名、数字、日期和专有名词原样。"
        )
        sys_msg = (
            f"你是专业翻译助手。请将用户消息中的每条编号内容逐条翻译为{lang_desc}。\n"
            "规则：每条必须保留原编号前缀 [0]、[1]...，一对一逐行输出，不要合并或遗漏，不要输出任何额外说明或翻译指令。\n"
            f"{extra_rule}"
        )
        payload = {
            "model": config.model.strip(),
            "messages": [
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": numbered},
            ],
            "temperature": config.temperature,
            "max_tokens": 2048,
            "stream": False,
        }
        resp = _post_with_retry(
            endpoint,
            headers,
            payload,
            timeout=timeout,
            stream=False,
            cancel_event=cancel_event,
            max_attempts=3,
        )
        try:
            content = (resp.json()["choices"][0]["message"].get("content") or "").strip()
        finally:
            resp.close()
        mapped: dict[str, str] = {}
        for m in re.finditer(r"\[(\d+)\]\s*(.+)", content):
            idx = int(m.group(1))
            if 0 <= idx < len(batch):
                # Escape unescaped pipe characters so Markdown table column structure stays intact
                val = re.sub(r"(?<!\\)\|", r"\\|", m.group(2).strip())
                mapped[batch[idx]] = val
        return mapped

    batch_size = 8
    batches = [unique_segs[i : i + batch_size] for i in range(0, len(unique_segs), batch_size)]
    trans_map: dict[str, str] = {}
    # Keep concurrency <= 3 to respect free-tier API concurrency limits (avoids HTTP 429 spikes)
    max_workers = min(3, len(batches))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = [ex.submit(_run_batch, b) for b in batches]
        for fut in futures:
            if cancel_event and cancel_event.is_set():
                return ""
            trans_map.update(fut.result())

    out_lines: List[str] = []
    for r_idx, row in enumerate(rows):
        if r_idx == 1:
            out_lines.append("| " + " | ".join(["---"] * len(row)) + " |")
            continue
        new_row: List[str] = []
        for cell in row:
            segs = re.split(r"<br\s*/?>", cell, flags=re.IGNORECASE)
            new_segs = [trans_map.get(s.strip(), s.strip()) for s in segs]
            new_row.append(" <br> ".join(new_segs))
        out_lines.append("| " + " | ".join(new_row) + " |")
    return "\n".join(out_lines)


def _stream_chat_request(
    endpoint: str,
    headers: dict,
    payload: dict,
    timeout: int,
    cancel_event: threading.Event | None = None,
    max_attempts: int = 3,
) -> Generator[str, None, None]:
    resp = _post_with_retry(
        endpoint,
        headers,
        payload,
        timeout=timeout,
        stream=True,
        cancel_event=cancel_event,
        max_attempts=max_attempts,
    )

    resp.encoding = "utf-8"
    try:
        for raw_line in resp.iter_lines(decode_unicode=True):
            if cancel_event and cancel_event.is_set():
                break
            if not raw_line:
                continue
            line = raw_line.strip()
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            content = delta.get("content")
            if content:
                yield content
    except requests.exceptions.RequestException as exc:
        raise RuntimeError(f"流式接收中断：{exc}") from exc
    finally:
        resp.close()


def stream_translate(
    text: str,
    config: AppConfig,
    target_lang: str | None = None,
    cancel_event: threading.Event | None = None,
    is_rich: bool = False,
) -> Generator[str, None, None]:
    trimmed = text.strip("\r\n")
    if not trimmed.strip():
        return

    if len(trimmed) > config.max_chars:
        trimmed = trimmed[: config.max_chars]

    lang = target_lang or config.target_lang
    # Fast parallel cell-level translation for Markdown tables (e.g. copied from WPS/Word)
    if is_rich and _is_pure_markdown_table(trimmed):
        yield _translate_markdown_table_fast(trimmed, config, lang, cancel_event=cancel_event)
        return

    endpoint = _build_endpoint(config.api_base)
    headers = _build_headers(config)

    payload = {
        "model": config.model.strip(),
        "messages": [
            {
                "role": "system",
                "content": _build_system_message(config.system_prompt, trimmed, lang, is_rich=is_rich),
            },
            {"role": "user", "content": trimmed},
        ],
        "max_tokens": 4096,
        "temperature": config.temperature,
        "stream": True,
    }
    try:
        yield from _stream_chat_request(endpoint, headers, payload, max(config.timeout, 60), cancel_event)
    except RuntimeError as exc:
        # Fallback to Zhipu's alternate free text model if glm-4-flash is heavily rate-limited (429)
        if (
            "open.bigmodel.cn" in endpoint.lower()
            and payload["model"].lower() == "glm-4-flash"
            and ("(429)" in str(exc) or "访问量过大" in str(exc))
        ):
            payload["model"] = "glm-4-flash-250414"
            yield from _stream_chat_request(endpoint, headers, payload, max(config.timeout, 60), cancel_event)
        else:
            raise


def stream_translate_image(
    png_bytes: bytes,
    config: AppConfig,
    target_lang: str | None = None,
    cancel_event: threading.Event | None = None,
    on_status: Optional[Callable[[str], None]] = None,
) -> Generator[str, None, None]:
    """Two-stage screenshot pipeline:
    (1) JPEG-compressed layout-preserving OCR via vision model
    (2) Fast parallel cell-level translation for tables (or streaming translation for prose)."""
    if not png_bytes:
        return

    if on_status:
        on_status("步骤 1/2：正在识别截图文字与排版...")
    ocr_text = _ocr_image_to_markdown(png_bytes, config, cancel_event=cancel_event)
    if cancel_event and cancel_event.is_set():
        return
    if not ocr_text.strip():
        yield "（未能从截图中识别到文字）"
        return

    lang = target_lang or config.target_lang
    if _is_pure_markdown_table(ocr_text):
        if on_status:
            on_status("步骤 2/2：识别完成，正在多线程并行翻译表格...")
        result = _translate_markdown_table_fast(ocr_text, config, lang, cancel_event=cancel_event)
        if cancel_event and cancel_event.is_set():
            return
        yield result
        return

    if on_status:
        on_status("步骤 2/2：识别完成，正在翻译...")
    is_rich = looks_like_rich_markdown(ocr_text)
    yield from stream_translate(
        ocr_text,
        config,
        target_lang=lang,
        cancel_event=cancel_event,
        is_rich=is_rich,
    )


def test_connection(config: AppConfig) -> Tuple[bool, str]:
    try:
        endpoint = _build_endpoint(config.api_base)
        headers = _build_headers(config)
        payload = {
            "model": config.model.strip(),
            "messages": [
                {"role": "user", "content": "Translate 'Hello' to Chinese. Output only the translation."}
            ],
            "max_tokens": 256,
            "temperature": 0,
            "stream": False,
        }
        with requests.post(
            endpoint,
            headers=headers,
            json=payload,
            timeout=20,
            proxies=_proxies_for(endpoint),
        ) as resp:
            if resp.status_code != 200:
                try:
                    err = resp.json().get("error", {}).get("message", resp.text[:200])
                except Exception:
                    err = resp.text[:200]
                return False, f"HTTP {resp.status_code}: {err}"
            data = resp.json()
        msg_obj = data["choices"][0]["message"]
        content = (msg_obj.get("content") or msg_obj.get("reasoning_content") or "").strip()
        return True, f"连接成功！模型返回：{content or '(空)'}"
    except Exception as exc:
        return False, str(exc)


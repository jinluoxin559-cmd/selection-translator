from __future__ import annotations

import re
import threading
from typing import Callable, Optional

import pythoncom
import win32com.client

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_THAI_RE = re.compile(r"[\u0E00-\u0E7F]")

# SAPI5 SpeechVoiceSpeakFlags
_SVSFLAGS_ASYNC = 1
_SVSF_PURGE_BEFORE_SPEAK = 2


def _detect_voice_lang(text: str) -> str:
    if not text:
        return "en"
    thai = len(_THAI_RE.findall(text))
    cjk = len(_CJK_RE.findall(text))
    if thai >= 2 and thai >= cjk:
        return "th"
    non_space = len(re.sub(r"\s+", "", text))
    if non_space > 0 and (cjk / non_space) >= 0.25:
        return "zh"
    return "en"


class SpeechEngine:
    """Lightweight Windows SAPI5 TTS wrapper with auto EN/ZH voice selection and instant stop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._speaking = False
        self._cancel_event = threading.Event()
        self._gen = 0

    @property
    def is_speaking(self) -> bool:
        return self._speaking

    def stop(self) -> None:
        with self._lock:
            self._gen += 1
            self._cancel_event.set()
            self._speaking = False

    def speak(self, text: str, on_finished: Optional[Callable[[], None]] = None) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            if on_finished:
                on_finished()
            return

        with self._lock:
            self._gen += 1
            my_gen = self._gen
            self._cancel_event.set()
            cancel_evt = threading.Event()
            self._cancel_event = cancel_evt
            self._speaking = True

        threading.Thread(
            target=self._run_speak,
            args=(my_gen, cleaned, cancel_evt, on_finished),
            daemon=True,
        ).start()

    def _run_speak(
        self,
        my_gen: int,
        text: str,
        cancel_evt: threading.Event,
        on_finished: Optional[Callable[[], None]],
    ) -> None:
        pythoncom.CoInitialize()
        try:
            voice = win32com.client.Dispatch("SAPI.SpVoice")
            lang_code = _detect_voice_lang(text)
            self._select_voice(voice, lang_code)

            # Speak asynchronously so we can interrupt cleanly if stop() is called
            voice.Speak(text, _SVSFLAGS_ASYNC | _SVSF_PURGE_BEFORE_SPEAK)
            while not voice.WaitUntilDone(80):
                if cancel_evt.is_set():
                    try:
                        voice.Speak("", _SVSFLAGS_ASYNC | _SVSF_PURGE_BEFORE_SPEAK)
                    except Exception:
                        pass
                    break
        except Exception:
            pass
        finally:
            pythoncom.CoUninitialize()
            should_notify = False
            with self._lock:
                if self._gen == my_gen:
                    self._speaking = False
                    should_notify = not cancel_evt.is_set()
            if should_notify and on_finished:
                on_finished()

    @staticmethod
    def _select_voice(voice, lang_code: str) -> None:
        try:
            voices = voice.GetVoices()
            if lang_code == "th":
                keywords = ("thai", "th-", "pattara", "niwat", "premwadee")
            elif lang_code == "zh":
                keywords = ("chinese", "zh", "huihui", "yaoyao", "kangkang")
            else:
                keywords = ("english", "en-", "zira", "david", "mark")
            for idx in range(voices.Count):
                token = voices.Item(idx)
                desc = (token.GetDescription() or "").lower()
                if any(k in desc for k in keywords):
                    voice.Voice = token
                    return
        except Exception:
            pass


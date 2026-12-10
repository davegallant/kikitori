"""Single-worker audio transcription and crash recovery."""

import json
import hashlib
from pathlib import Path
from queue import Queue
from threading import Lock, Thread
from typing import Callable
from uuid import uuid4

from .source import download_audio, resolve_source, safe_http_client
from .store import EpisodeStore
from .translation import (
    BatchTranslator,
    MAX_TRANSLATION_ITEMS,
    MAX_TRANSLATION_REQUEST_BYTES,
    bounded_context,
    translation_request_size,
    translator_from_env,
)


NO_TRANSLATOR_MESSAGE = (
    "English translation is off. Set KIKITORI_TRANSLATOR to claude-code, claude, or local, "
    "restart Kikitori, then rebuild the English translation."
)


def _default_model():
    from faster_whisper import WhisperModel

    return WhisperModel("small", device="cpu", compute_type="int8")


def _serialize_segments(segments, include_words: bool) -> list[dict]:
    result = []
    for segment in segments:
        item = {"start": segment.start, "end": segment.end, "text": segment.text.strip()}
        if include_words:
            item["words"] = [
                {"start": word.start, "end": word.end, "word": word.word}
                for word in (segment.words or [])
            ]
        result.append(item)
    return result


def _timestamp(seconds: float) -> str:
    minutes, remainder = divmod(seconds, 60)
    return f"{int(minutes):02d}:{remainder:05.2f}"


def _write_atomic(path: Path, content: str) -> None:
    temporary = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class TranscriptionWorker:
    def __init__(
        self,
        store: EpisodeStore,
        model_factory: Callable = _default_model,
        resolver: Callable = resolve_source,
        downloader: Callable = download_audio,
        max_bytes: int = 500_000_000,
        translator_factory: Callable = translator_from_env,
    ):
        self.store = store
        self.model_factory = model_factory
        self.resolver = resolver
        self.downloader = downloader
        self.max_bytes = max_bytes
        self._model = None
        self.translator_factory = translator_factory
        self._translator = None
        self._translator_loaded = False
        self._queue: Queue[str | None] = Queue()
        self._pending: set[str] = set()
        self._lock = Lock()
        self._thread: Thread | None = None

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def submit(self, episode_id: str) -> None:
        episode = self.store.get(episode_id)
        if episode is None:
            raise KeyError(f"Episode not found: {episode_id}")
        with self._lock:
            if episode_id in self._pending:
                return
            self._pending.add(episode_id)
        self._queue.put(episode_id)

    def recover(self) -> None:
        for episode in self.store.list():
            if episode.stage not in {"complete", "failed"}:
                self.submit(episode.id)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.recover()
        self._thread = Thread(target=self._run, daemon=True, name="podcast-transcription")
        self._thread.start()

    def stop(self) -> None:
        if self._thread and self._thread.is_alive():
            self._queue.put(None)
            self._thread.join(timeout=1)

    def _run(self) -> None:
        while True:
            episode_id = self._queue.get()
            if episode_id is None:
                return
            try:
                self.process(episode_id)
            finally:
                with self._lock:
                    self._pending.discard(episode_id)

    def _model_instance(self):
        if self._model is None:
            self._model = self.model_factory()
        return self._model

    def _translator_instance(self):
        if not self._translator_loaded:
            self._translator = self.translator_factory()
            self._translator_loaded = True
        return self._translator

    def process(self, episode_id: str) -> None:
        episode = self.store.get(episode_id)
        if episode is None:
            return
        try:
            ja_path = (self.store.artifact_path(episode_id, episode.ja_json_filename)
                       if episode.ja_json_filename else None)
            if ja_path and ja_path.is_file():
                ja_data = json.loads(ja_path.read_text(encoding="utf-8"))
            else:
                audio_path = None
                if episode.audio_filename:
                    candidate = self.store.artifact_path(episode_id, episode.audio_filename)
                    if candidate.is_file():
                        audio_path = candidate
                if audio_path is None:
                    self.store.update(episode_id, stage="resolving", error=None)
                    with safe_http_client() as client:
                        source = self.resolver(episode.submitted_url, client)
                        self.store.update(
                            episode_id,
                            title=source.title,
                            source_url=source.source_url,
                            audio_url=source.audio_url,
                            source_id=source.source_id,
                            stage="downloading",
                        )
                        audio_path = self.downloader(
                            source,
                            self.store.artifact_path(episode_id, "audio"),
                            client,
                            max_bytes=self.max_bytes,
                        )
                    self.store.update(episode_id, audio_filename=audio_path.name)

                self.store.update(episode_id, stage="transcribing", error=None)
                model = self._model_instance()
                japanese, _ = model.transcribe(
                    str(audio_path), language="ja", word_timestamps=True, task="transcribe"
                )
                ja_data = _serialize_segments(japanese, include_words=True)
                _write_atomic(self.store.artifact_path(episode_id, "transcript_ja.json"),
                              json.dumps(ja_data, ensure_ascii=False, indent=2) + "\n")
                self.store.update(episode_id, ja_json_filename="transcript_ja.json")
            _write_atomic(self.store.artifact_path(episode_id, "transcript_ja.txt"),
                          "".join(f"[{_timestamp(item['start'])}] {item['text']}\n" for item in ja_data))
            self.store.update(episode_id, ja_text_filename="transcript_ja.txt")
        except Exception as exc:
            self.store.update(episode_id, stage="failed", error=str(exc) or type(exc).__name__)
            return
        try:
            translator = self._translator_instance()
            if translator is None:
                self._finish_japanese_only(episode_id, NO_TRANSLATOR_MESSAGE)
                return
            self.store.update(episode_id, stage="translating")
            self._translate(episode_id, ja_data, translator)
        except Exception as exc:
            detail = str(exc) or type(exc).__name__
            self._finish_japanese_only(episode_id, f"English translation failed: {detail}")

    def _finish_japanese_only(self, episode_id: str, message: str) -> None:
        """Complete with the saved Japanese; any earlier English stays until a rebuild succeeds."""
        self.store.update(episode_id, stage="complete", error=None, translation_error=message)

    def _translate(self, episode_id: str, ja_data: list[dict], translator) -> None:
        episode = self.store.get(episode_id)
        method = getattr(translator, "method", BatchTranslator.method)
        ja_fingerprint = hashlib.sha256(
            json.dumps(
                {"title": episode.title, "japanese": ja_data},
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        partial_path = self.store.artifact_path(episode_id, "transcript_en.partial.json")
        partial = None
        if partial_path.is_file():
            try:
                saved_partial = json.loads(partial_path.read_text(encoding="utf-8"))
                saved_translations = saved_partial["translations"]
                if (
                    saved_partial["translation_method"] == method
                    and
                    saved_partial["japanese_sha256"] == ja_fingerprint
                    and isinstance(saved_translations, list)
                    and len(saved_translations) == len(ja_data)
                    and all(
                        (not segment["text"].strip() and value == "")
                        or (segment["text"].strip() and (value is None or (isinstance(value, str) and bool(value.strip()))))
                        for segment, value in zip(ja_data, saved_translations)
                    )
                ):
                    partial = saved_translations
            except (KeyError, TypeError, ValueError):
                pass
        if partial is None:
            partial = ["" if not item["text"].strip() else None for item in ja_data]

        def save_partial():
            _write_atomic(partial_path, json.dumps({
                "translation_method": method,
                "japanese_sha256": ja_fingerprint,
                "translations": partial,
            }, ensure_ascii=False) + "\n")

        pending = [index for index, translation in enumerate(partial) if translation is None]
        context = (
            f"Episode title: {episode.title}\nJapanese transcript:\n"
            + "\n".join(segment["text"] for segment in ja_data if segment["text"].strip())
        )
        context = bounded_context(context)
        if hasattr(translator, "translate_many"):
            while pending:
                indexes = []
                candidate_texts = []
                for index in pending:
                    candidate_texts.append(ja_data[index]["text"])
                    if (
                        len(candidate_texts) > MAX_TRANSLATION_ITEMS
                        or translation_request_size(candidate_texts, context) > MAX_TRANSLATION_REQUEST_BYTES
                    ):
                        candidate_texts.pop()
                        break
                    indexes.append(index)
                if not indexes:
                    raise ValueError("A Japanese passage exceeds the translation request size limit")
                pending = pending[len(indexes):]
                translated = translator.translate_many(
                    candidate_texts, context=context
                )
                if len(translated) != len(indexes):
                    raise ValueError("Translation returned an invalid number of passages")
                for index, text in zip(indexes, translated):
                    text = text.strip()
                    if not text:
                        raise ValueError("Translation returned an empty passage")
                    partial[index] = text
                save_partial()
        else:
            for index in pending:
                text = translator(ja_data[index]["text"]).strip()
                if not text:
                    raise ValueError("Translation returned an empty passage")
                partial[index] = text
                save_partial()
        en_data = [
            {"start": segment["start"], "end": segment["end"], "text": translation or ""}
            for segment, translation in zip(ja_data, partial)
        ]

        artifacts = {
            "en_json_filename": ("transcript_en.json", json.dumps(en_data, ensure_ascii=False, indent=2) + "\n"),
            "en_text_filename": ("transcript_en.txt", "".join(f"[{_timestamp(item['start'])}] {item['text']}\n" for item in en_data)),
        }
        for filename, content in artifacts.values():
            _write_atomic(self.store.artifact_path(episode_id, filename), content)
        self.store.update(
            episode_id,
            stage="complete",
            error=None,
            translation_error=None,
            translation_method=method,
            **{field: filename for field, (filename, _) in artifacts.items()},
        )
        partial_path.unlink(missing_ok=True)

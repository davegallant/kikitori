import json
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

from kikitori.pipeline import TranscriptionWorker
from kikitori.source import SourceInfo
from kikitori.store import EpisodeStore


class FakeModel:
    def __init__(self):
        self.calls = []

    def transcribe(self, audio, **options):
        self.calls.append(options)
        if options.get("task") == "translate":
            return iter([SimpleNamespace(start=1.0, end=2.0, text=" Japanese companies.")]), None
        word = SimpleNamespace(start=1.0, end=1.5, word="日本の")
        segment = SimpleNamespace(start=1.0, end=2.0, text=" 日本の会社。", words=[word])
        return iter([segment]), SimpleNamespace(language="ja")


def fake_resolve(url, client):
    return SourceInfo(url, "https://example.com/audio.m4a", "Episode six", "episode-6")


def fake_download(source, destination, client, max_bytes):
    path = destination.with_suffix(".m4a")
    path.write_bytes(b"fake-audio")
    return path


def make_worker(store, model, **options):
    return TranscriptionWorker(
        store,
        model_factory=lambda: model,
        resolver=options.get("resolver", fake_resolve),
        downloader=options.get("downloader", fake_download),
        translator_factory=lambda: options.get("translator", lambda text: "Japanese companies."),
    )


def test_pipeline_writes_bilingual_artifacts_and_word_timestamps(tmp_path):
    store = EpisodeStore(tmp_path)
    episode = store.create("https://pocketcasts.com/episode")
    stages = []
    original_update = store.update

    def recording_update(episode_id, **fields):
        if "stage" in fields:
            stages.append(fields["stage"])
        return original_update(episode_id, **fields)

    store.update = recording_update
    model = FakeModel()
    make_worker(store, model).process(episode.id)

    saved = store.get(episode.id)
    assert saved.stage == "complete"
    assert stages == ["resolving", "downloading", "transcribing", "translating", "complete"]
    assert saved.title == "Episode six"
    assert saved.audio_filename == "audio.m4a"
    ja = json.loads(store.artifact_path(episode.id, saved.ja_json_filename).read_text())
    en = json.loads(store.artifact_path(episode.id, saved.en_json_filename).read_text())
    assert ja[0]["words"] == [{"start": 1.0, "end": 1.5, "word": "日本の"}]
    assert en[0]["text"] == "Japanese companies."
    assert "日本の会社。" in store.artifact_path(episode.id, saved.ja_text_filename).read_text()
    assert "Japanese companies." in store.artifact_path(episode.id, saved.en_text_filename).read_text()
    assert model.calls == [
        {"language": "ja", "word_timestamps": True, "task": "transcribe"},
    ]


def test_failed_job_is_visible_and_does_not_mark_complete(tmp_path):
    store = EpisodeStore(tmp_path)
    episode = store.create("https://example.com/bad")

    def fail_resolve(url, client):
        raise ValueError("No episode audio found")

    make_worker(store, FakeModel(), resolver=fail_resolve).process(episode.id)
    saved = store.get(episode.id)
    assert saved.stage == "failed"
    assert "No episode audio found" in saved.error
    assert saved.ja_json_filename is None


def test_restart_recovers_interrupted_job_from_saved_audio(tmp_path):
    store = EpisodeStore(tmp_path)
    episode = store.create("https://example.com/episode")
    store.artifact_path(episode.id, "audio.m4a").write_bytes(b"saved-audio")
    store.update(episode.id, stage="transcribing", audio_filename="audio.m4a")

    def should_not_resolve(url, client):
        raise AssertionError("saved audio should be reused")

    worker = make_worker(store, FakeModel(), resolver=should_not_resolve)
    worker.start()
    try:
        deadline = time.monotonic() + 3
        while store.get(episode.id).stage != "complete" and time.monotonic() < deadline:
            time.sleep(0.01)
        assert store.get(episode.id).stage == "complete"
    finally:
        worker.stop()


def test_failed_jobs_are_not_automatically_retried_on_restart(tmp_path):
    store = EpisodeStore(tmp_path)
    episode = store.create("https://example.com/bad")
    store.update(episode.id, stage="failed", error="bad audio")
    worker = make_worker(store, FakeModel())
    worker.recover()
    assert worker.pending_count == 0


def test_translation_failure_preserves_japanese_for_retry(tmp_path):
    store = EpisodeStore(tmp_path)
    episode = store.create("https://example.com/episode")
    model = FakeModel()

    def fail_translation(text):
        raise RuntimeError("Translation unavailable")

    make_worker(store, model, translator=fail_translation).process(episode.id)
    japanese_only = store.get(episode.id)
    assert japanese_only.stage == "complete"
    assert japanese_only.error is None
    assert japanese_only.translation_error == "English translation failed: Translation unavailable"
    assert japanese_only.ja_text_filename
    assert japanese_only.en_json_filename is None
    original = store.artifact_path(episode.id, japanese_only.ja_json_filename).read_bytes()
    make_worker(store, model).process(episode.id)
    saved = store.get(episode.id)
    assert saved.stage == "complete"
    assert saved.translation_error is None
    assert saved.en_json_filename
    assert len(model.calls) == 1
    assert store.artifact_path(episode.id, saved.ja_json_filename).read_bytes() == original


def test_saved_japanese_is_translated_passage_by_passage_without_audio(tmp_path):
    store = EpisodeStore(tmp_path)
    episode = store.create("https://example.com/episode")
    japanese = [
        {"start": 0.0, "end": 3.1, "text": "こんにちは。", "words": []},
        {"start": 3.1, "end": 9.0, "text": "今日は雨です。", "words": []},
    ]
    store.artifact_path(episode.id, "transcript_ja.json").write_text(json.dumps(japanese))
    store.update(episode.id, ja_json_filename="transcript_ja.json")
    model = FakeModel()
    translations = {"こんにちは。": "Hello.", "今日は雨です。": "It is raining today."}
    def no_download(*args):
        raise AssertionError("Translation must reuse saved Japanese")
    make_worker(store, model, resolver=no_download, translator=translations.__getitem__).process(episode.id)
    saved = store.get(episode.id)
    assert saved.stage == "complete"
    assert model.calls == []
    english = json.loads(store.artifact_path(episode.id, saved.en_json_filename).read_text())
    assert english == [
        {"start": segment["start"], "end": segment["end"], "text": translations[segment["text"]]}
        for segment in japanese
    ]
    assert saved.translation_method == "custom-ja-en-v1"
    assert saved.translation_error is None


def test_pipeline_batches_nonempty_passages_and_keeps_alignment(tmp_path):
    store = EpisodeStore(tmp_path)
    episode = store.create("https://example.com/episode")
    japanese = [
        {"start": 0.0, "end": 1.0, "text": "こんにちは。", "words": []},
        {"start": 1.0, "end": 2.0, "text": "", "words": []},
        {"start": 2.0, "end": 3.0, "text": "今日は雨です。", "words": []},
    ]
    store.artifact_path(episode.id, "transcript_ja.json").write_text(json.dumps(japanese))
    store.update(episode.id, ja_json_filename="transcript_ja.json")

    class BatchTranslator:
        def __init__(self):
            self.batches = []

        def translate_many(self, texts, context=None):
            self.batches.append(texts)
            return ["Hello.", "It is raining."]

    translator = BatchTranslator()
    def no_download(*args):
        raise AssertionError("Translation must reuse saved Japanese")
    make_worker(store, FakeModel(), resolver=no_download, translator=translator).process(episode.id)

    saved = store.get(episode.id)
    english = json.loads(store.artifact_path(episode.id, saved.en_json_filename).read_text())
    assert translator.batches == [["こんにちは。", "今日は雨です。"]]
    assert english == [
        {"start": 0.0, "end": 1.0, "text": "Hello."},
        {"start": 1.0, "end": 2.0, "text": ""},
        {"start": 2.0, "end": 3.0, "text": "It is raining."},
    ]


@pytest.mark.parametrize("method_changed", [False, True])
def test_retry_reuses_successful_translation_batches_from_the_same_method(tmp_path, method_changed):
    store = EpisodeStore(tmp_path)
    episode = store.create("https://example.com/episode")
    japanese = [
        {"start": float(index), "end": float(index + 1), "text": f"日本語{index}", "words": []}
        for index in range(51)
    ]
    store.artifact_path(episode.id, "transcript_ja.json").write_text(json.dumps(japanese))
    store.update(episode.id, ja_json_filename="transcript_ja.json")

    class BatchTranslator:
        def __init__(self):
            self.batches = []
            self.fail_second_batch = True

        def translate_many(self, texts, context=None):
            self.batches.append(texts)
            if self.fail_second_batch and len(self.batches) == 2:
                raise RuntimeError("Translator temporarily unavailable")
            return [f"English {text}" for text in texts]

    translator = BatchTranslator()
    def no_download(*args):
        raise AssertionError("Translation must reuse saved Japanese")
    make_worker(store, FakeModel(), resolver=no_download, translator=translator).process(episode.id)
    interrupted = store.get(episode.id)
    assert interrupted.stage == "complete"
    assert interrupted.translation_error == "English translation failed: Translator temporarily unavailable"
    assert interrupted.en_json_filename is None

    if method_changed:
        partial_path = store.artifact_path(episode.id, "transcript_en.partial.json")
        partial = json.loads(partial_path.read_text())
        partial["translation_method"] = "deepl-ja-en-v1"
        partial_path.write_text(json.dumps(partial))

    translator.fail_second_batch = False
    make_worker(store, FakeModel(), resolver=no_download, translator=translator).process(episode.id)

    saved = store.get(episode.id)
    assert saved.stage == "complete"
    assert saved.translation_error is None
    first_batch = [f"日本語{index}" for index in range(50)]
    retried = [first_batch, ["日本語50"]] if method_changed else [["日本語50"]]
    assert translator.batches == [first_batch, ["日本語50"], *retried]


def test_episode_finishes_japanese_only_when_translation_is_off(tmp_path):
    store = EpisodeStore(tmp_path)
    episode = store.create("https://example.com/episode")
    stages = []
    original_update = store.update

    def recording_update(episode_id, **fields):
        if "stage" in fields:
            stages.append(fields["stage"])
        return original_update(episode_id, **fields)

    store.update = recording_update
    worker = TranscriptionWorker(
        store,
        model_factory=FakeModel,
        resolver=fake_resolve,
        downloader=fake_download,
        translator_factory=lambda: None,
    )
    worker.process(episode.id)

    saved = store.get(episode.id)
    assert stages == ["resolving", "downloading", "transcribing", "complete"]
    assert saved.ja_json_filename and saved.ja_text_filename
    assert saved.en_json_filename is None
    assert "KIKITORI_TRANSLATOR" in saved.translation_error

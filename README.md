# Kikitori

<p align="center">
  <img src="src/kikitori/static/kikitori-cat.svg" alt="Cute cat wearing headphones" width="320">
</p>

A local library for Japanese podcast episodes. Add a public Pocket Casts or Apple Podcasts episode, or a direct audio URL, to create timestamped Japanese and English transcripts.

![Kikitori episode page](docs/images/kikitori-episode.png)

## Start

Install [Nix](https://nixos.org/download/) with flakes enabled and [just](https://just.systems/), then run:

```sh
just dev
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765). Transcription runs locally with Whisper, and processing can take several minutes. English translation is off until you choose a translator (see below).

The app listens only on your machine by default. Use `just dev 8766` to choose another port.

## Translation

Set `KIKITORI_TRANSLATOR` in the environment or in a `.env` file, then restart:

| Value | Translator | Setup |
| --- | --- | --- |
| `claude-code` | Headless [Claude Code](https://code.claude.com) on your Claude Pro or Max plan, default model `sonnet` | Install Claude Code and log in with `claude` |
| `claude` | Claude API, billed per token, default model `claude-opus-5-5` | `ant auth login`, or set `ANTHROPIC_API_KEY` |
| `local` | Any OpenAI-compatible server, default `qwen3:8b` at `http://127.0.0.1:11434/v1` (Ollama) | e.g. `ollama pull qwen3:8b` |
| `none` (default) | No English | |

Override the model with `KIKITORI_TRANSLATION_MODEL` and the local server with `KIKITORI_LOCAL_LLM_URL`. `claude-code` counts against your plan's usage limits and ignores `ANTHROPIC_API_KEY`, so it never bills per token. With `claude-code` or `claude`, Japanese transcript text is sent to Anthropic; with `local`, everything stays on your machine. If translation is off or fails, the episode still finishes with its Japanese transcript, and **Rebuild English translation** adds the English later without transcribing again.

## Library

Episodes, audio, and transcripts are saved in `./data/`. Keep this folder to preserve your library. To use a different location:

```sh
nix develop --command uv run kikitori --data-dir /path/to/library
```

The episode page includes playback, seekable timestamps, furigana, transcript downloads, and a link to the source. Search covers saved episode titles and transcript text. English translations can be rebuilt from the saved Japanese transcript without transcribing the audio again.

## Development

Run the test suite with:

```sh
nix develop --command uv run --extra test pytest -q
```

# GuardSense

A home security system that runs entirely on your own machine. It watches your RTSP cameras, notices people, works out
whether it is someone it knows, and lets you ask questions about what happened. No cloud, no accounts, no model downloads
at run time.

```
cameras -> capture -> server (web UI, SQLite) <-> agent -> Ollama (local AI)
```

- **capture** (`python -m capture`): reads the cameras, finds people (YOLOv8), tracks them (ByteTrack), recognises known people (OSNet re-id) and sends results to the server.
- **server** (`python -m server`): the web UI at http://localhost:8080 - live view, visits, people, rules, notifications, Ask, review, digests and health.
- **agent** (`python -m agent`): optional AI helper on 127.0.0.1:8090 that talks to a local Ollama. If it is off, everything except the AI pages keeps working.

Everyone it does not recognise is simply **unknown**; it does not try to tell delivery staff or other roles apart.

## Features

- **Live view and visits:** MJPEG feeds, one visit per person-appearance with snapshots, who it was, how long they stayed and a movement summary ("stood for 26 s, then walked away to the right").
- **People:** name an unknown person once and they are recognised afterwards; merge or delete people.
- **Rules and alerts:** by camera, person, time of day, night, duration. Alerts go to the browser, your phone (self-hosted ntfy) or a log. Rules can also be written in plain English; the server checks them and shows what they will do before you save.
- **False-alarm control:** exclude/include zones on `/zones`, a hold on things that never move (such as a parked bike), "Not a person" button, stricter matching at night.
- **Ask (`/ask`):** "Is anyone at the front door?", "Who came last night?", "Who stood at the gate for a long time?". It checks live status first, then recorded visits, and remembers the conversation.
- **Descriptions:** a short sentence per visit from a local vision model ("A person in a blue shirt has come to the front door").
- **Review (`/review`):** a visit is investigated automatically when an unknown person appears during `ODD_HOURS` or `CROWD_THRESHOLD` people are present at once (rules can also ask for one). The investigation checks earlier visits on every camera, compares each person with the people database, and has the vision model describe anyone not yet described. Suspicious or unclear ones wait for your decision.
- **Digest and health:** a daily summary (numbers always come from the database) and a read-only assistant that explains camera or system problems.

## Setup (Windows)

Requirements: Python 3.12, [Ollama](https://ollama.com) for the AI features, an NVIDIA GPU helps but is not required.

```powershell
python -m venv .venv
.\.venv\Scripts\activate
# torch first. NVIDIA GPU (CUDA 12.x):
pip install torch torchvision --index-url https://download.pytorch.org/whl/cu128
#   or CPU only:  pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu
pip install -r requirements/server.txt -r requirements/capture.txt -r requirements/agent.txt
copy .env.example .env
python -m tools.hash_password          # paste the output into .env as ADMIN_PASSWORD_HASH
```

Edit `.env`:
- camera addresses (`RTSP_<CAMERA_ID>` for each id in `CAMERA_IDS`; put `%40` for an `@` in a password),
- `INGEST_TOKEN` and `INTERNAL_API_TOKEN` (long random strings, e.g. `python -c "import secrets; print(secrets.token_urlsafe(32))"`),
- `INFERENCE_DEVICE=cuda` if you have a GPU.

**Model files** (provided by you or fetched once by `tools/setup_models.ps1`; the app never downloads on its own):
- `YOLO_MODEL`: a YOLOv8 `.pt`, e.g. `models/yolov8n.pt`.
- `REID_MODEL_PATH`: OSNet re-id weights matching `REID_MODEL_NAME` (torchreid model zoo, e.g. `osnet_ain_x1_0` trained on MSMT17).
  ImageNet weights are not accepted. Startup stops with a clear message if a file is missing.
- AI features: `ollama pull qwen3.5:2b` and `ollama pull nomic-embed-text`.

## Run

```powershell
.\scripts\run_all.ps1      # starts Ollama if needed, then server, agent and capture in separate windows
```

Open http://localhost:8080 and log in. To reach it from a phone on the same Wi-Fi, allow inbound TCP 8080 for the local
subnet in Windows Firewall and use `http://<this-pc-ip>:8080`.

Each part can also be started alone: `python -m server`, `python -m agent`, `python -m capture`.

## Tuning and tools

- `python -m tools.reembed` - recompute stored embeddings after changing the re-id model.
- `python -m tools.calibrate_reid` - after naming some people, suggests `REID_MATCH_THRESHOLD` / `REID_ENROLL_THRESHOLD`.
- `python -m tools.detector_eval` - compare YOLO models on your own frames with and without people.
- `python -m tools.check_offline` - confirms the server works with every non-local connection blocked.
- Lint: `ruff check .`

## Security notes

- The admin password is stored only as a scrypt hash; logins are rate limited and sessions expire.
- The UI is plain HTTP on your LAN, so the cookie is not `Secure` unless you set `COOKIE_SECURE=true` behind HTTPS.
- Capture and the agent authenticate to the server with bearer tokens; the agent never opens the database and only calls a local Ollama.
- Keep `.env` private: it holds the camera password and tokens (it is git-ignored).

## Notifications

`browser` (toast and sound), `ntfy` (self-hosted, phones receive it only on your home network) and `log`. `QUIET_HOURS` suppresses low and medium alerts.

## Limits of the small local model

The default `qwen3.5:2b` is small so it fits a 4 GB GPU. It can pick odd search filters or miss a detail in a rule draft,
which is why rules are always shown back to you before saving. Switching to a bigger model is one line (`LLM_MODEL` in `.env`).

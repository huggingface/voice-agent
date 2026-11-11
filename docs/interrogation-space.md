# Package the interrogation game as a Docker Space

The backend and room UI are developed separately. Once the room mock-up is approved
and its files are ready, assemble a Docker build context with:

```sh
python spaces/interrogation/prepare.py --room path/to/approved-room --output /tmp/lark-space
docker build -t lark-space /tmp/lark-space
docker run --rm -p 7860:7860 --env HF_TOKEN lark-space
```

The output directory must not already exist. The room must contain `index.html`
and use `/static/...` for its asset URLs. The staging command copies only four
backend modules and that room directory; it never copies the desktop app, coding
adapters, local configuration, repository history, or the full Python project.
Give it the room asset directory, not the repository root. The image installs
only aiohttp and its dependencies and runs as user 1000.
The Space metadata and user permissions follow the
[Hugging Face Docker Space guide](https://huggingface.co/docs/hub/spaces-sdks-docker).

Staging accepts HTML, CSS, JavaScript (`.js`/`.mjs`), browser images, fonts and media.
It rejects hidden paths, symlinks and other file types **before creating the bundle**.
Keep private files, Python source, JSON case data and build configuration outside
the room directory. This is a public-asset boundary, not a content scanner: every
accepted file must be intended for the browser.

The staged `README.md` contains the Docker Space metadata, and `Dockerfile` is at
the context root. Upload the **staged directory**, rather than this repository,
to the agreed Docker Space. With an existing empty Docker Space and authorization
to publish there, the upload command is:

```sh
hf upload OWNER/SPACE /tmp/lark-space . --repo-type space
```

Put `HF_TOKEN` in the Space's Secrets settings before starting a live voice session.
Do not put it in a Docker build argument or a file in the staged directory.
`HF_VOICE_URL` is an optional Space variable. No upload is performed by `prepare.py`.

The HTTP server binds `0.0.0.0:7860`; `PORT` can override the port for local use.
`GET /api/case` is the Docker health check and needs no voice token or model call.
The browser opens `/ws` after the player's Start click, and the server reserves
one player slot for at most 15 minutes. A second connection receives `busy`.
Closing a game releases its voice session and slot. The private suspect prompt
stays outside `/app/room`, the only directory exposed as static files.

## Offline validation

```sh
pytest -q tests/test_interrogation.py tests/test_interrogation_space.py
```

The packaging smoke test stages a temporary room, runs the actual server command
in that staged directory, and checks the HTML, static files, public dossier, and
source isolation. The backend tests use a local fake voice service to cover the
WebSocket lifecycle and tools. Neither suite calls a hosted model. A real browser,
microphone and hosted-voice smoke test is still needed before calling a deployed
Space playable.

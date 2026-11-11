---
title: The Lark Job
emoji: 🕵️
colorFrom: indigo
colorTo: gray
sdk: docker
app_port: 7860
pinned: false
---

# The Lark Job

A voice interrogation game. Read three evidence cards, question Ren Calder, and
connect the contradictions in his account. You can keep talking after a confession.

The browser uses your microphone only after you enter the room and allow access.
Use headphones. The server connects to a hosted voice service; no coding agent or
desktop audio device runs in this Space.

The Space owner must set `HF_TOKEN` as a **Space secret** for the voice service.
`HF_VOICE_URL` can select another compatible service. Credentials are never part
of the browser assets or public case dossier.

One player can use the room at a time. A voice session ends when its browser socket
closes or after 15 minutes. Opening the page and checking its public case do not
start a voice session.

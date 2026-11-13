"""Offline delivery/concurrency checks; no CLI inference, microphone or hosted voice."""

import asyncio
from unittest.mock import AsyncMock

from voice_agent.jobs import JobManager
from voice_agent.jobs.backends import CodexBackend, SteeringUnsupported, TurnEnded
from voice_agent.jobs.codex_app import CodexAppBackend


class ControlledAgent:
    def __init__(self, native=True):
        self.native = native
        self.turns, self.steers, self.interrupts = [], [], 0
        self.started = asyncio.Queue()

    async def run(self, prompt, cwd, session_id, emit):
        self.emit = emit
        finish = asyncio.Event()
        self.finish = finish
        self.turns.append((prompt, session_id))
        await emit("job_progress", "Connected", session_id="same-session")
        await emit("job_input", "")
        self.started.put_nowait(emit)
        await finish.wait()
        return {"state": "failed" if not self.native else "completed", "message": "Turn ended", "session_id": "same-session"}

    async def steer(self, text):
        if not self.native:
            raise SteeringUnsupported("No native steering")
        self.steers.append(text)

    async def interrupt(self):
        self.interrupts += 1
        if getattr(self, "late_prompt", False):
            await self.emit("job_waiting", "Late permission", request={"id": "late", "method": "permission"})
        self.finish.set()

    async def close(self):
        pass


def test_codex_desktop_queues_steering_without_touching_a_newer_typed_turn(tmp_path):
    async def run():
        agent = ControlledAgent()
        agent.turn = "voice-owned"
        agent._running = True
        agent.state = {"turns": [{"turnId": "newer-typed-turn", "status": "inProgress"}]}
        agent._control = AsyncMock()
        agent.steer = CodexAppBackend.steer.__get__(agent)
        jobs = JobManager(tmp_path, backends={"codex": lambda: agent})
        try:
            jid = (await jobs.start_agent("codex", "initial"))["job_id"]
            await agent.started.get()
            await jobs.queue_followup(jid, "later")
            receipt = await asyncio.wait_for(jobs.steer_agent(jid, "focus now"), 1)
            assert receipt["delivery"] == "queued" and "intended turn" in receipt["note"]
            assert agent.interrupts == 0 and len(agent.turns) == 1
            agent._control.assert_not_awaited()
            status = await jobs.get_status(jid)
            assert status["queued"] == ["focus now", "later"]
            row = next(line for line in reversed((await jobs.activity(jid))["lines"]) if line["text"] == "focus now")
            assert row["delivery"] == "queued"
            agent.finish.set()
            await agent.started.get()
            assert agent.turns[1] == ("focus now", "same-session")
            agent.finish.set()
            await agent.started.get()
            assert agent.turns[2] == ("later", "same-session")
        finally:
            await jobs.close()
    asyncio.run(asyncio.wait_for(run(), 3))


def test_queue_native_steer_and_interrupt_continue(tmp_path):
    async def run():
        for native in (True, False):
            agent = ControlledAgent(native)
            jobs = JobManager(tmp_path / str(native), backends={"fake": lambda: agent})
            try:
                jid = (await jobs.start_agent("fake", "initial"))["job_id"]
                await asyncio.wait_for(agent.started.get(), 2)
                queued = await jobs.queue_followup(jid, "later")
                receipt = next(l for l in (await jobs.activity(jid))["lines"] if l["text"] == "later")
                assert queued["delivery"] == receipt["delivery"] == "queued"
                if native:
                    saved = tmp_path / "restart"
                    saved.mkdir()
                    for name in ("jobs.json", "events.jsonl"):
                        (saved / name).write_bytes((jobs.root / name).read_bytes())
                    restored = JobManager(saved, backends={})
                    restored_rows = {l["id"]: l for l in (await restored.activity(jid))["lines"]}
                    assert restored_rows[receipt["id"]]["delivery"] == "cancelled"
                    assert (await restored.get_status(jid))["state"] == "disconnected"
                    await restored.close()
                assert len(agent.turns) == 1 and agent.interrupts == 0
                result = await jobs.steer_agent(jid, "focus now")
                assert result["delivery"] == ("steered" if native else "interrupted_and_sent")
                if native:
                    assert agent.steers == ["focus now"] and len(agent.turns) == 1
                    agent.finish.set()
                    emit = await asyncio.wait_for(agent.started.get(), 2)
                    assert agent.turns[1] == ("later", "same-session")
                    rows = {l["id"]: l for l in (await jobs.activity(jid))["lines"]}
                    assert rows[receipt["id"]]["delivery"] == "started"
                else:
                    emit = await asyncio.wait_for(agent.started.get(), 2)
                    assert agent.turns[1] == ("focus now", "same-session")
                    assert (await jobs.get_status(jid))["queued"] == ["later"]
                    assert not jobs.pending_notifications()  # interrupted turn is not announced as failed/done
                    assert agent.interrupts == 1
                await emit("job_waiting", "Allow?", request={"id": "permission", "method": "permission"})
                try:
                    await jobs.steer_agent(jid, "bypass the prompt")
                except ValueError:
                    pass
                else:
                    raise AssertionError("steering answered/bypassed a pending permission")
                agent.late_prompt = True
                await jobs.stop_agent(jid)
                assert (await jobs.get_status(jid))["queued"] == []
                assert not jobs.pending_notifications()
                if not native:
                    rows = {l["id"]: l for l in (await jobs.activity(jid))["lines"]}
                    assert rows[receipt["id"]]["delivery"] == "cancelled"
            finally:
                await jobs.close()

        # Native steering can lose a race with normal completion. Start the
        # correction in the same session rather than losing or duplicating it.
        for race in ("native", "interrupt"):
            agent = ControlledAgent(native=race == "native")
            jobs = JobManager(tmp_path / race, backends={"fake": lambda: agent})
            try:
                jid = (await jobs.start_agent("fake", "initial"))["job_id"]
                await asyncio.wait_for(agent.started.get(), 2)

                async def raced(text=None):
                    agent.finish.set()
                    await asyncio.sleep(0)
                    if race == "native":
                        raise TurnEnded("Already finished")
                    raise RuntimeError("Interrupt reply arrived after completion")
                if race == "native":
                    agent.steer = raced
                else:
                    agent.interrupt = raced
                result = await jobs.steer_agent(jid, "correction")
                assert result["delivery"] == "started"
                await asyncio.wait_for(agent.started.get(), 2)
                assert agent.turns == [("initial", None), ("correction", "same-session")]
            finally:
                agent.interrupt = ControlledAgent.interrupt.__get__(agent)
                await jobs.close()

    asyncio.run(asyncio.wait_for(run(), 10))


def test_codex_control_rpc_shares_the_event_reader():
    async def run():
        for outcome in ("accepted", "unsupported", "finished"):
            backend = CodexBackend()
            backend.io.process, backend.thread = object(), "thread"
            incoming = asyncio.Queue()
            events = []
            reads, peak = 0, 0

            async def read():
                nonlocal reads, peak
                reads += 1
                peak = max(peak, reads)
                try:
                    return await incoming.get()
                finally:
                    reads -= 1

            async def send(item):
                if item.get("method") == "turn/start":
                    incoming.put_nowait({"method": "turn/started", "params": {"turn": {"id": "turn"}}})
                elif item.get("method") == "turn/steer":
                    assert item["params"]["expectedTurnId"] == "turn"
                    incoming.put_nowait({"method": "item/commandExecution/outputDelta", "params": {"itemId": "cmd", "delta": "still running"}})
                    if outcome == "finished":
                        incoming.put_nowait({"method": "turn/completed", "params": {"turn": {"status": "completed"}}})
                    else:
                        reply = ({"result": {"turnId": "turn"}} if outcome == "accepted" else
                                 {"error": {"code": -32601, "message": "Unknown method"}})
                        incoming.put_nowait({"id": item["id"], **reply})

            async def emit(kind, text="", **extra):
                events.append((kind, text))
            backend.io.read, backend.io.send = read, send
            task = asyncio.create_task(backend.run("initial", "/unused", "thread", emit))
            await asyncio.wait_for(backend._turn_ready.wait(), 2)
            try:
                await backend.steer("correction")
                assert outcome == "accepted"
            except SteeringUnsupported:
                assert outcome == "unsupported"
            except TurnEnded:
                assert outcome == "finished"
            assert peak == 1 and ("job_trace", "still running") in events
            if not task.done():
                incoming.put_nowait({"method": "turn/completed", "params": {"turn": {"status": "completed"}}})
            assert (await asyncio.wait_for(task, 2))["state"] == "completed"

    asyncio.run(asyncio.wait_for(run(), 10))

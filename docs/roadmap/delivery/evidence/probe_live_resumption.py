"""Operator-only Live checkpoint qualification on a dedicated SDK connection."""
import argparse
import asyncio
import json
import os
import re
import secrets

from avi.providers.gemini_live import GeminiLiveProvider


class _ChallengeProvider(GeminiLiveProvider):
    """Count a real spoken response and check only synthetic challenge text."""

    def __init__(self):
        super().__init__(env={**os.environ, "AVIP_GEMINI_RESUMPTION": "1"})
        self.words = ""
        self.turns = asyncio.Queue(maxsize=4)
        self.turn_audio = False
        self.turn_checkpoints = 0

    def _handle_message(self, message):
        content = getattr(message, "server_content", None)
        text = getattr(getattr(content, "output_transcription", None), "text", None)
        if isinstance(text, str):
            self.words = (self.words + text)[-1024:]
        if getattr(message, "data", None):
            self.turn_audio = True
        before = self.resumption_updates
        stop = super()._handle_message(message)
        if content and content.turn_complete:
            words = re.findall(r"[a-z]+", self.words.casefold())
            self.turns.put_nowait((words, self.turn_audio))
            self.turn_checkpoints = before
            self.turn_audio = False
            self.words = ""
        return stop


async def qualify(report):
    words = ("apricot", "bamboo", "coral", "denim", "elm", "frost", "maple", "opal", "pearl", "violet")
    challenge = secrets.SystemRandom().sample(words, 3)
    provider = _ChallengeProvider()

    async def drain():
        async for event in provider.events():
            if event.kind == "error":
                raise RuntimeError("provider_failed")

    await provider.start()
    consumer = asyncio.create_task(drain())
    try:
        async with asyncio.timeout(90):
            await provider._submit_text(
                "Remember these three words in order: " + " ".join(challenge)
                + ". Answer this turn by saying only Ready."
            )
            _, report["pre_break_turn_audio"] = await provider.turns.get()
            # Wait for a checkpoint issued at or after the completed challenge.
            # A handle issued before the turn cannot prove context retention.
            while not provider._resume_handle or provider.resumption_updates <= provider.turn_checkpoints:
                await asyncio.sleep(.05)
            transport = provider._session._ws.transport  # pinned 2.34.0 SDK diagnostic only
            transport.abort()  # One genuine TCP loss on this probe's upstream socket only.
            while not provider.resumed_connections:
                if provider._state == "closed":
                    raise RuntimeError("resume_unavailable")
                await asyncio.sleep(.05)
            await provider._submit_text("Say the three words I asked you to remember previously, in order.")
            recalled, report["post_break_turn_audio"] = await provider.turns.get()
            report["resumed_connections"] = provider.resumed_connections
            report["transcript_recalled_challenge"] = any(
                recalled[i:i + len(challenge)] == challenge for i in range(len(recalled))
            )
            if (report["pre_break_turn_audio"] and report["post_break_turn_audio"]
                    and report["transcript_recalled_challenge"]):
                report["status"] = "observed"
    finally:
        await provider.close()
        await asyncio.gather(consumer, return_exceptions=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Allow two billable synthetic text-to-audio turns")
    args = parser.parse_args()
    report = {"status": "skipped", "boundary": "operator_induced_upstream_TCP_loss"}
    if not args.live or not all(os.environ.get(k, "").strip() for k in ("GEMINI_API_KEY", "GEMINI_LIVE_MODEL")):
        report["reason"] = "live_flag_and_gateway_credentials_required"
    else:
        report["status"] = "incomplete"
        try:
            asyncio.run(qualify(report))
        except Exception as exc:
            report["error_class"] = type(exc).__name__
    print(json.dumps(report, sort_keys=True))
    return int(report["status"] == "incomplete")


if __name__ == "__main__":
    raise SystemExit(main())

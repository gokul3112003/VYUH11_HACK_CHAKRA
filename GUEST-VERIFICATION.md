# Synthetic Reviewer Verification Notes

This isolated local reviewer package runs synthetic colonoscopy workflows with no real patient records or production credentials.

- **Verified capabilities:** signed-out gate, wrong-password handling, same-origin and loopback gating, strict cookie flags, isolated room sessions, WebSocket room pairing, ElevenLabs Scribe STT + Gemini structured clinical extraction (tested with mocks), ElevenLabs Flash TTS alert streaming (tested with mocks), preliminary report generation with pending pathology, and sign-off safeguards.
- **Public synthetic demo credentials:** `guest` / `chakra-demo` (local guest reviewer mode only).

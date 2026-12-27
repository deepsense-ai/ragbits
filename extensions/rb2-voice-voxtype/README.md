# rb2-voice-voxtype

VoxType as a transcription provider for `rb2-voice`. Install and configure the VoxType CLI and
its model on the machine running the provider, then configure `voice(transcriber=voxtype())`
(`from rb2.voice_voxtype import voxtype`). For environment discovery set `RAGBITS_VOICE_VOXTYPE=1`
and `RAGBITS_VOICE_TRANSCRIBER=voxtype`. It accepts PCM16 WAV, converts to mono 16 kHz and invokes
`voxtype --quiet --flash-attention transcribe FILE` with a 90-second deadline. Cancellation terminates the child.
It leaves the dictation daemon, clipboard and keyboard alone. It provides no speech synthesis.

For a remote ragbits server, select **VoxType (on this computer)** in the desktop setup instead:
transcription runs on the user's desktop and only the text is sent to the server. Spoken replies still
use the server's selected synthesizer. No API key is needed for local transcription.

Flash attention is enabled for the file invocation to reduce Whisper GPU memory use; this does
not change the user's saved VoxType configuration.

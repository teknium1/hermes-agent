from unittest.mock import patch

from apps.desktop.scripts import windwalker as worker, windwalker_live as live


def test_google_live_setup():
    spec = worker.session_spec()
    assert spec["model"] == "gemini-live-1"
    config = live.google_setup(spec, "resume")
    assert config["model"] == "models/gemini-live-1"
    assert config["sessionResumption"]["handle"] == "resume"
    assert config["tools"][0]["functionDeclarations"][0]["name"] == "desktop"
    assert config["inputAudioTranscription"] == {}
    assert config["systemInstruction"]["parts"][0]["text"] == spec["system_instruction"]
    with patch.object(live.websockets, "connect") as connect:
        live.connect("canary")
        assert "canary" not in connect.call_args.args[0]
        assert connect.call_args.kwargs["additional_headers"]["x-goog-api-key"] == "canary"
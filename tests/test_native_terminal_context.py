from routes.chat_routes import _parse_client_runtime_context


def test_native_terminal_context_keeps_safe_artifact_contract_only():
    parsed = _parse_client_runtime_context({
        "surface": "odysseus-native",
        "terminal_agent": True,
        "artifact_recovery_enabled": True,
        "input_files": [
            "/workspace/fixtures/video.mp4",
            "/workspace/../escape.mp4",
        ],
        "completion_requirements": {
            "required_artifacts": [
                "/workspace/index.html",
                "/workspace/images/craft_1.png",
                "/workspace/../escape",
            ],
            "verifier_required": True,
            "verifier_commands": ["rm -rf /"],
        },
        "host_shell_bridge": {"url": "http://127.0.0.1:1/run", "token": "x"},
    })

    assert parsed == {
        "surface": "odysseus-native",
        "terminal_agent": True,
        "artifact_recovery_enabled": True,
        "input_files": ["/workspace/fixtures/video.mp4"],
        "completion_requirements": {
            "required_artifacts": [
                "/workspace/index.html",
                "/workspace/images/craft_1.png",
            ],
            "verifier_required": False,
            "executable_verifier_available": False,
            "verifier_commands": [],
        },
    }



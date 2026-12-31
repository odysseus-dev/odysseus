"""Which files of a GGUF repository a download fetches."""
import shlex
from fnmatch import fnmatchcase
from types import SimpleNamespace

import httpx
import pytest

from routes import cookbook_routes
from routes.cookbook_helpers import ModelDownloadRequest, _validate_include
from services.cookbook import gguf_files
from services.cookbook.gguf_files import choose, patterns_for, quant_of, wanted_quant

# File names as publishers use them.
PLAIN = ["README.md", "Coder-7B-Q4_K_M.gguf", "Coder-7B-Q6_K.gguf", "Coder-7B-Q6_K_L.gguf", "Coder-7B-Q8_0.gguf"]
PARTS = ["Q8_0/Big-Q8_0-00001-of-00002.gguf", "Q8_0/Big-Q8_0-00002-of-00002.gguf", "Big-UD-Q4_K_XL.gguf",
         "MTP/mtp-Big-Q8_0.gguf", "MTP/mtp-Big-Q4_K_M.gguf", "mmproj-BF16.gguf", "mmproj-F16.gguf", "imatrix.gguf"]


@pytest.mark.parametrize("path, quant", [
    ("Coder-7B-Q6_K_L.gguf", "Q6_K_L"), ("gemma-4-26B_q4_0-it.gguf", "Q4_0"), ("Big-UD-IQ1_M-00001-of-00003.gguf", "UD-IQ1_M"),
    ("Q5_K_M/weights-00001-of-00002.gguf", "Q5_K_M"), ("gpt-oss-20b-mxfp4.gguf", "MXFP4"), ("model.fp16.gguf", "FP16"),
    ("stories15M.gguf", ""), ("Qwen4-35B-A3B.gguf", ""),
])
def test_the_quant_is_read_from_the_name(path, quant):
    assert quant_of(path) == quant


@pytest.mark.parametrize("files, include, chosen", [
    (PLAIN, "*Q6_K*", ["Coder-7B-Q6_K.gguf"]),
    (PLAIN, "*q6_k_l*", ["Coder-7B-Q6_K_L.gguf"]),
    # All parts, no draft model, and the file that lets the model see.
    (PARTS, "*Q8_0*", [*PARTS[:2], "mmproj-F16.gguf"]),
    (["m-q4_0.gguf"], None, ["m-q4_0.gguf"]),
])
def test_a_quant_means_that_version_of_the_model(files, include, chosen):
    choice = choose(files, include)
    assert (choice.files, choice.note) == (chosen, "")


@pytest.mark.parametrize("files, include, chosen", [
    # Only the draft model is stored as Q4_K_M here.
    (PARTS, "*Q4_K_M*", "Big-UD-Q4_K_XL.gguf"),
    # A catalog label that is no quant at all.
    (["gemma-4-26B_q4_0-it.gguf", "gemma-4-26B_q8_0-it.gguf"], "*QAT-INT4*", "gemma-4-26B_q4_0-it.gguf"),
    (["m-IQ4_XS.gguf", "m-Q4_K_S.gguf", "m-Q4_0.gguf"], "*Q4_K_M*", "m-Q4_K_S.gguf"),
    (["stories15M.gguf"], "*Q4_K_M*", "stories15M.gguf"),
])
def test_a_missing_quant_is_replaced_by_one_of_the_same_size(files, include, chosen):
    choice = choose(files, include)
    assert choice.files[0] == chosen
    assert choice.note.startswith(f"There is no {include.strip('*')} file here")


@pytest.mark.parametrize("files, include", [
    (["m-Q8_0.gguf", "m-F16.gguf"], "*Q4_K_M*"), (["m-F16.gguf"], "*Q4_K_M*"), (PLAIN, None), (PLAIN, "*nothing*")])
def test_a_larger_version_is_offered_and_not_chosen(files, include):
    choice = choose(files, include)
    assert choice.files == [] and "It has: " in choice.problem


@pytest.mark.parametrize("files, include", [
    (["model.safetensors", "config.json"], "*Q4_K_M*"), (["mmproj-F16.gguf"], "*Q4_K_M*"), (PLAIN, "*.gguf"), (PLAIN, "*")])
def test_other_requests_are_left_alone(files, include):
    assert choose(files, include) is None


def test_a_file_name_cannot_become_an_option():
    assert choose(["--local-dir=x-Q4_K_M.gguf", "m-Q4_K_M.gguf", "a b-Q4_K_M.gguf"], "*Q4_K_M*").files == ["m-Q4_K_M.gguf"]


def test_the_pattern_for_an_unknown_file_list():
    patterns = [_validate_include(pattern) for pattern in patterns_for("Q6_K")]
    named_after_the_quant = ["Q6_K.gguf", "q6_k-00001-of-00002.gguf", "files/Q6_K.gguf"]
    names = [*PLAIN, "m-q6_k.gguf", *named_after_the_quant, "Q6_K_L.gguf", "m-Q6_K_L.gguf", "Q6_K/m-00001-of-00002.gguf"]
    matched = [name for name in names if any(fnmatchcase(name, pattern) for pattern in patterns)]
    assert matched == ["Coder-7B-Q6_K.gguf", "m-q6_k.gguf", *named_after_the_quant]
    assert not any(fnmatchcase("m-BF16.gguf", pattern) for pattern in patterns_for("F16"))


@pytest.mark.parametrize("include, quant", [
    ("*Q4_K_M*", "Q4_K_M"), ("*-Q4_K_M*.gguf", "Q4_K_M"), ("Q8_0/*Q8_0*.gguf", "Q8_0"), ("m-Q4_K_M.gguf", ""), ("*.gguf", ""), (None, "")])
def test_which_patterns_name_a_quant(include, quant):
    assert wanted_quant(include) == quant


@pytest.fixture
def download(monkeypatch, tmp_path):
    """Start a download through the route and return the answer and the command it would run."""
    monkeypatch.setattr(cookbook_routes, "TMUX_LOG_DIR", tmp_path)
    monkeypatch.setattr(cookbook_routes, "require_admin", lambda request: None)
    monkeypatch.setattr(cookbook_routes, "load_stored_hf_token", lambda **kwargs: "")
    request = SimpleNamespace(state=SimpleNamespace(local_model_authority=True, current_user="admin"), app=None)

    async def launched(*args, **kwargs):
        return 0, b"", b""

    monkeypatch.setattr(cookbook_routes, "run_local_tmux_launch_async", launched)
    endpoint = next(route.endpoint for route in cookbook_routes.setup_cookbook_routes().routes
                    if route.path == "/api/model/download")

    async def start(files, **fields):
        async def list_files(repo_id, token="", timeout=15):
            if isinstance(files, Exception):
                raise files
            return dict.fromkeys(files, 1)

        monkeypatch.setattr(gguf_files, "list_files", list_files)
        answer = await endpoint(request, ModelDownloadRequest(**fields))
        script = "".join(path.read_text() for path in tmp_path.glob("*.sh"))
        command = next((line for line in script.splitlines() if " download " in line and "echo" not in line), "")
        return answer, shlex.split(command.split("<")[0])

    return start


@pytest.mark.asyncio
@pytest.mark.skipif(cookbook_routes.IS_WINDOWS, reason="reads the bash runner")
@pytest.mark.parametrize("files, request_, arguments", [
    (PLAIN, {"include": "*Q6_K*"}, ["--include", "Coder-7B-Q6_K.gguf"]),
    (PARTS, {"include": "*Q8_0*"}, [*PARTS[:2], "mmproj-F16.gguf"]),
    (httpx.ConnectError("offline"), {"include": "*Q6_K*"},
     [part for pattern in patterns_for("Q6_K") for part in ("--include", pattern)]),
    (PLAIN, {"include": "Coder-7B-Q8_0.gguf"}, ["--include", "Coder-7B-Q8_0.gguf"]),
])
async def test_the_command_names_the_files(download, files, request_, arguments):
    answer, command = await download(files, repo_id="org/Model-GGUF", **request_)
    assert answer["ok"] is True
    assert command == ["hf", "download", "org/Model-GGUF", *arguments]


@pytest.mark.asyncio
async def test_nothing_starts_when_the_quant_does_not_exist(download):
    answer, command = await download(["m-F16.gguf"], repo_id="org/Model-GGUF", include="*Q4_K_M*")
    assert (answer["ok"], command) == (False, [])
    assert "It has: F16" in answer["error"]


@pytest.mark.asyncio
@pytest.mark.skipif(cookbook_routes.IS_WINDOWS, reason="reads the bash runner")
async def test_other_repositories_are_downloaded_whole_without_a_lookup(download):
    answer, command = await download(AssertionError("must not be asked"), repo_id="org/Model")
    assert answer["ok"] is True
    assert command == ["hf", "download", "org/Model"]


@pytest.mark.asyncio
@pytest.mark.skipif(cookbook_routes.IS_WINDOWS, reason="reads the bash runner")
async def test_a_retry_fetches_fewer_files_at_a_time(download, tmp_path):
    answer, command = await download([], repo_id="org/Model", disable_hf_transfer=True)
    assert answer["ok"] is True
    assert command == ["hf", "download", "org/Model", "--max-workers", "4"]
    script = "".join(path.read_text() for path in tmp_path.glob("*.sh"))
    assert "install -q hf_transfer" not in script

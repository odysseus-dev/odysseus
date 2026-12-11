"""Regression coverage for the bounded Cookbook serve-variable contract."""
import pytest
from fastapi import HTTPException

from routes.cookbook_helpers import _validate_serve_cmd, _powershell_serve_statement
from tests.helpers.shell_argv import bash_argv


@pytest.mark.parametrize("ref", ["${HOME}", "$HOME"])
def test_home_reference_stays_a_single_arg(ref):
    cmd = f"llama-server --model {ref}/models/model.gguf"
    validated = _validate_serve_cmd(cmd)
    assert bash_argv(validated, home="/home/fixture with spaces") == (
        "<llama-server><--model></home/fixture with spaces/models/model.gguf>\n[exit 0]"
    )
    assert _powershell_serve_statement(validated) == (
        "& 'llama-server' '--model' ('' + $HOME + '/models/model.gguf')"
    )


def test_braced_model_file_preserves_path():
    cmd = "llama-server --model ${MODEL_FILE}"
    assert bash_argv(_validate_serve_cmd(cmd), model_file="/models/a b.gguf") == (
        "<llama-server><--model></models/a b.gguf>\n[exit 0]"
    )


@pytest.mark.parametrize("ref", ["$SECRET_FIXTURE", '"${SECRET_FIXTURE}"', "${SECRET_FIXTURE}"])
def test_unapproved_environment_reference_refused(ref):
    with pytest.raises(HTTPException) as exc:
        _validate_serve_cmd(f"llama-server --model {ref}")
    assert exc.value.status_code == 400


def test_literal_dollar_text_is_not_expanded():
    cmd = "llama-server --alias '${SECRET_FIXTURE}'"
    assert bash_argv(_validate_serve_cmd(cmd)) == bash_argv(cmd)


@pytest.mark.parametrize("ref", ["${HOME:-fallback}", "${HOME%/*}", "{one,two}"])
def test_no_general_brace_or_parameter_expansion(ref):
    with pytest.raises(HTTPException):
        _validate_serve_cmd(f"llama-server --model {ref}")

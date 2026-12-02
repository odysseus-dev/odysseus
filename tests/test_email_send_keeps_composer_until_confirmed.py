from pathlib import Path


def test_send_does_not_close_composer_before_delivery_confirmation():
    source = Path('static/js/document.js').read_text()
    start = source.index('async function _sendEmail()')
    end = source.index('async function _saveDraft()', start)
    block = source[start:end]

    await_at = block.index('const res = await sendRequest;')
    success_at = block.index('if (data.success) {')
    close_at = block.index('closeLibrary()', success_at)
    assert await_at < success_at < close_at
    assert block.index('closeLibrary()') == close_at
    assert block.index('closePanel()') > success_at

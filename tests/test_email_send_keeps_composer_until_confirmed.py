from tests.helpers.document_source import function_body


def test_send_closes_composer_after_the_send_request_is_committed():
    block = function_body('_sendEmail')

    request_at = block.index('const sendRequest = fetch(')
    close_at = block.index('closeLibrary()', request_at)
    await_at = block.index('const res = await sendRequest;')
    assert request_at < close_at < await_at
    assert block.count('closeLibrary()') == 1
    panel_at = block.index('closePanel()')
    assert close_at < panel_at < await_at

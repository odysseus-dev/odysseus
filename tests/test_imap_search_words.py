from mcp_servers import email_server
from src import imap_search


class _Connection:
    def __init__(self):
        self.searches = []

    def select(self, folder, readonly=False):
        return "OK", [b"1"]

    def uid(self, command, *args):
        self.searches.append(args)
        for arg in args:
            if isinstance(arg, str):
                arg.encode("ascii")  # as imaplib does
        return "OK", [b""]

    def close(self):
        pass

    def logout(self):
        pass


def _search(monkeypatch, query):
    connection = _Connection()
    monkeypatch.setattr(email_server, "_fixture_search_emails", lambda *a, **k: None)
    monkeypatch.setattr(email_server, "_indexed_search_emails", lambda *a, **k: [])
    monkeypatch.setattr(email_server, "_get_cached_summaries", lambda: {})
    monkeypatch.setattr(email_server, "_imap_connect", lambda account=None: connection)
    assert email_server._search_emails(query, folders=["INBOX"]) == []
    return connection.searches[0]


def test_the_words_may_be_in_different_parts_of_the_mail(monkeypatch):
    charset, criteria = _search(monkeypatch, "Anna lunch")

    assert charset is None
    assert 'FROM "Anna"' in criteria and 'SUBJECT "lunch"' in criteria and "Anna lunch" not in criteria


def test_a_quoted_phrase_stays_together(monkeypatch):
    assert 'SUBJECT "Friday lunch"' in _search(monkeypatch, '"Friday lunch"')[1]


def test_words_with_accents_are_sent_as_utf8(monkeypatch):
    keyword, charset, criteria = _search(monkeypatch, "café")

    assert (keyword, charset) == ("CHARSET", "UTF-8")
    assert 'SUBJECT "café"'.encode() in criteria


def test_a_quote_in_a_word_cannot_end_the_search_string():
    assert imap_search.criteria_for_terms(['a" ALL "b']).count('"a\\" ALL \\"b"') == 7

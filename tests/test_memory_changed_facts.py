"""A changed fact takes the place of the old one, and different facts stay apart."""
import pytest

from services.memory.remember import remember
from src.memory import HISTORY_LIMIT, MemoryManager


@pytest.fixture
def manager(tmp_path):
    return MemoryManager(str(tmp_path))


def _add(manager, text, owner="alex", **kwargs):
    return remember(manager, None, text, owner=owner, **kwargs)


@pytest.mark.parametrize("older,newer", [
    ("User lives in Lisbon", "User lives in Porto"),
    ("User's favorite editor is Vim", "User's favourite editor is Zed"),
    ("User's email is ana@contoso.com", "User's email is ana@fabrikam.com"),
    ("User's GPU is an RTX 3090", "User's GPU is now an RTX 5090"),
    ("User has a daughter named Rita, 6 years old", "User has a daughter named Rita, 7 years old"),
    ("User is vegetarian", "User eats fish and is no longer vegetarian"),
    ("Name is Alex", "Name is Alex Morgan"),
    ("I live in Lisbon", "I live in Porto"),
    ("My home is in Lisbon", "I live in Porto"),
    ("I like coffee", "I dislike coffee"),
    ("I dislike coffee", "I like coffee"),
    ("User likes coffee", "User dislikes coffee"),
    ("User has a car", "User has no car"),
    ("User has no car", "User has a car"),
    ("User owns a red sports car", "User owns no red sports car"),
    ("El usuario tiene coche", "El usuario no tiene coche"),
    # "OS" and the Spanish "o" are Portuguese words too, but these statements are not.
    ("User has a Mac OS laptop", "User has no Mac OS laptop"),
    ("User has no Mac OS laptop", "User has a Mac OS laptop"),
    ("User has a Synology NAS", "User has no Synology NAS"),
    ("User has a car in São Paulo", "User has no car in São Paulo"),
    ("El usuario tiene familia en São Paulo", "El usuario no tiene familia en São Paulo"),
    ("User has a Num Lock key", "User has no Num Lock key"),
    ("User has a NUMA server", "User has no NUMA server"),
    ("São Paulo allows drones", "São Paulo allows no drones"),
    ("São Paulo allows no drones", "São Paulo allows drones"),
    ("NUMA offers benefits", "NUMA offers no benefits"),
    ("NUMA offers no benefits", "NUMA offers benefits"),
    ("Num Lock causes me problems", "Num Lock causes me no problems"),
    ("Num Lock causes me no problems", "Num Lock causes me problems"),
    ("Num lock causes me problems", "Num lock causes me no problems"),
    ("User has a Seu Jorge album", "User has no Seu Jorge album"),
    ("I own a Seu Jorge album", "I own no Seu Jorge album"),
    ("Conozco a Sergio Moro", "No conozco a Sergio Moro"),
    ("Me gusta Seu Jorge", "No me gusta Seu Jorge"),
    ("L'utente mangia carne", "L'utente non mangia carne"),
    ("Mangio carne con Sergio Moro", "No mangio carne con Sergio Moro"),
    ("El usuario come carne o pescado", "El usuario no come carne o pescado"),
    ("Come carne o pescado", "No come carne o pescado"),
    ("El usuario está en casa", "El usuario no está en casa"),
    ("User can eat nuts", "User can't eat nuts"),
    ("User can eat nuts", "User can’t eat nuts"),
    ("User cannot eat nuts", "User can eat nuts"),
    ("User eats meat", "User won't eat meat"),
    # Portuguese "no" means "in the", so adding a location refines the earlier fact.
    ("Tenho um apartamento grande", "Tenho um apartamento grande no Porto"),
    ("Tem uma casa grande", "Tem uma casa grande no Porto"),
    ("Vive com três gatos pretos", "Vive com três gatos pretos no Porto"),
    ("Os pais vivem numa quinta grande", "Os pais vivem numa quinta grande no Alentejo"),
    ("O João tem casa grande amarela", "O João tem casa grande amarela no Porto"),
    ("O João vive sozinho", "O João vive sozinho no Porto"),
    ("O utente tem consulta geral", "O utente tem consulta geral no Porto"),
    ("O usuario vive sozinho", "O usuario vive sozinho no Porto"),
    ("Vive na Rua das Flores", "Vive na Rua das Flores no Porto"),
    ("Corre nas manhãs de domingo", "Corre nas manhãs de domingo no Porto"),
    ("Adora o mar calmo", "Adora o mar calmo no Porto"),
    ("Visita os avós maternos", "Visita os avós maternos no Porto"),
    ("Minha Mãe vive sozinha", "Minha Mãe vive sozinha no Porto"),
    ("Engenheiro civil sénior. Trabalha por turnos", "Engenheiro civil sénior. Trabalha por turnos no Porto"),
    ("Estudo Engenharia Informática", "Estudo Engenharia Informática no Porto"),
    ("Trabalho em contabilidade fiscal", "Trabalho em contabilidade fiscal no El Corte Inglés"),
])
def test_the_new_value_replaces_the_old_one_and_keeps_it(manager, older, newer):
    first = _add(manager, older).entry
    manager.change(lambda entries: entries[0].update(pinned=True, uses=4))

    kept = _add(manager, newer)

    assert (kept.outcome, kept.earlier) == ("changed", older)
    [entry] = manager.load(owner="alex")
    assert (entry["id"], entry["text"], entry["pinned"], entry["uses"]) == (first["id"], newer, True, 4)
    assert [(item["text"], item["reason"]) for item in entry["history"]] == [(older, "changed")]


@pytest.mark.parametrize("first,second", [
    ("User speaks Portuguese", "User speaks English"),
    ("User works on a project called Atlas", "User works on a project called Borealis"),
    ("User has a dog named Rex", "User has a cat named Tom"),
    ("User's sister is called Ana", "User's brother is called Rui"),
    ("User's name is Alex.", "User's username is alex."),
    ("User has a server with 64 GB of memory", "User has a laptop with 16 GB of memory"),
    ("I like coffee", "I dislike tea"),
    ("My home is at 5 Main Street", "I live in Lisbon"),
])
def test_different_facts_are_both_kept(manager, first, second):
    _add(manager, first)

    assert _add(manager, second).outcome == "added"
    assert [entry["text"] for entry in manager.load(owner="alex")] == [first, second]


@pytest.mark.parametrize("stored,again", [
    ("User likes hiking", "The user likes hiking."),
    ("My home is in Lisbon", "I live in Lisbon"),
    ("I live in Lisbon", "My home is in Lisbon"),
    ("User's home is in Lisbon", "User lives in Lisbon"),
    ("Name is Alex Morgan", "User's name is Alex."),
    ("User has a dog named Rex who barks", "User has a dog named Rex"),
    ("User has no car", "The user has no car."),
    # "No" means "in the" in Portuguese.
    ("O utilizador trabalha no Google", "O utilizador trabalha na Google"),
    ("O utilizador trabalha no Google de Lisboa", "O utilizador trabalha na Google"),
    ("Tenho um apartamento grande no Porto", "Tenho um apartamento grande"),
])
def test_a_repeated_fact_is_stored_once(manager, stored, again):
    _add(manager, stored)

    assert _add(manager, again).outcome == "known"
    assert [entry["text"] for entry in manager.load(owner="alex")] == [stored]


def test_one_person_never_changes_the_memory_of_another(manager):
    _add(manager, "User lives in Lisbon", owner="sam")
    manager.change(lambda entries: entries.append({"id": "old", "text": "User lives in Faro"}))

    assert _add(manager, "User lives in Porto").outcome == "added"
    assert {entry.get("owner"): entry["text"] for entry in manager.load_all()} == {
        "sam": "User lives in Lisbon", None: "User lives in Faro", "alex": "User lives in Porto"}


def test_the_history_does_not_grow_for_ever(manager):
    for number in range(HISTORY_LIMIT + 5):
        _add(manager, f"User lives in Town{number}")

    [entry] = manager.load(owner="alex")
    assert len(entry["history"]) == HISTORY_LIMIT
    assert entry["history"][-1]["text"] == f"User lives in Town{HISTORY_LIMIT + 3}"


@pytest.mark.parametrize("detailed,opposite", [
    ("User owns a red sports car with a sunroof", "User owns no red sports car"),
    ("User owns no red sports car with a sunroof", "User owns a red sports car"),
])
def test_a_detailed_fact_does_not_hide_its_opposite(manager, detailed, opposite):
    _add(manager, detailed)

    assert _add(manager, opposite).outcome != "known"
    assert opposite in [entry["text"] for entry in manager.load(owner="alex")]

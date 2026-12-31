"""Spanish requests route and authorize exactly like their English equivalents."""
import pytest

from src.agent_runtime.authority import create_request_authority
from src.request_language import spanish_routing_gloss
from src.turn_contract import required_read_operation_for_request


def granted(text):
    return {g.tool for g in create_request_authority(text).grants} - {"ask_user", "update_plan"}


@pytest.mark.parametrize("spanish, english", [
    ("Busca en la web el clima actual en Ciudad de México", "Search the web for the current weather in Mexico City"),
    ("¿Qué tiempo hace hoy en Madrid?", "What's the weather today in Madrid?"),
    ("Busca en internet las noticias de hoy", "Search online for today's news"),
    ("Muéstrame mis correos no leídos", "Show my unread emails"),
    ("Revisa mi bandeja de entrada", "Check my inbox"),
    ("Lee el último correo", "Read the latest email"),
    ("Envía un correo a ana@example.com diciendo que llego tarde", "Send an email to ana@example.com saying I'm late"),
    ("¿Qué eventos tengo en mi calendario mañana?", "What events do I have on my calendar tomorrow?"),
    ("Agrega una reunión con Pedro el viernes a las 10", "Add a meeting with Pedro on Friday at 10"),
    ("Crea una nota con la lista de compras: leche, pan", "Create a note with the grocery list: milk, bread"),
    ("Recuérdame llamar a mamá a las 6", "Remind me to call mom at 6"),
    ("Muestra mis tareas programadas", "Show my scheduled tasks"),
    ("Lista los archivos de la carpeta /workspace/input", "List the files in the folder /workspace/input"),
    ("Genera una imagen de un gato astronauta", "Generate an image of an astronaut cat"),
    ("Recuerda que mi color favorito es el azul", "Remember that my favorite color is blue"),
    ("Investiga sobre baterías de estado sólido", "Research solid state batteries"),
])
def test_spanish_request_gets_the_english_grant(spanish, english):
    assert granted(english)
    assert granted(spanish) == granted(english)


def test_negated_spanish_command_grants_no_more_than_english():
    assert granted("No envíes el correo todavía") <= granted("Don't send the email yet")


@pytest.mark.parametrize("text", [
    "Responde en español con una sola frase: ¿cuál es la capital de Francia?",
    "Hola, ¿cómo estás?",
    "Explícame qué es la fotosíntesis",
])
def test_conversational_spanish_grants_no_tools(text):
    assert granted(text) == set()


def test_literal_spans_survive_the_gloss_verbatim():
    gloss = spanish_routing_gloss(
        'Abre https://Example.com/Ruta?q=Año y lee "Mi Archivo" en /workspace/Datos/año.txt')
    assert "https://Example.com/Ruta?q=Año" in gloss
    assert '"Mi Archivo"' in gloss
    assert "/workspace/Datos/año.txt" in gloss


def test_english_requests_are_not_glossed():
    for text in ("Search the web for news", "Show my unread emails", "Remind me to call mom"):
        assert spanish_routing_gloss(text) is None


def test_spanish_read_request_resolves_the_english_read_operation():
    spanish = required_read_operation_for_request("Muestra mis tareas programadas")
    english = required_read_operation_for_request("Show my scheduled tasks")
    assert spanish == english

"""Deterministic Spanish → English gloss for request routing.

The turn-contract grammar (``src.turn_contract``) recognizes English request
phrasing only, so a Spanish request ("busca en la web el clima") classifies as
no capability and the agent is left without tools. This module produces a
word-level English rendering of the user's own text that the existing grammar
can classify. It is used strictly as a fallback when the English
classification finds nothing, so English behaviour is unchanged.

Security properties:
- No model call: the gloss is a fixed dictionary, so injected text cannot steer
  it beyond what the same words would do in English.
- Literal spans (URLs, e-mail addresses, paths, quoted or backticked text) are
  never translated, so exact-operation arguments derived from them are kept.
- Negation is carried over ("no envíes" → "do not send"), so the English
  grammar sees the same guards it sees for an English request.
"""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

# Literal spans that must reach the classifier byte-for-byte.
_LITERAL = re.compile(
    r"https?://\S+"
    r"|[\w.+-]+@[\w-]+(?:\.[\w-]+)+"
    r"|(?<!\w)(?:~|\.{1,2})?/[^\s\"'`]+"
    r"|`[^`]*`"
    r'|"[^"]*"'
    r"|“[^”]*”"
    r"|«[^»]*»"
    r"|(?<!\w)'[^'\n]*'(?!\w)"
)
_PLACEHOLDER = re.compile("\ue000(\\d+)\ue001")

# Words that mark Spanish and are not English words.
_SPANISH_WORDS = frozenset(
    "el la los las del que qué y mis tus sus por para una unos unas con es son "
    "esta este esto estos estas hoy mañana ayer cual cuál cuales cuáles como cómo "
    "donde dónde cuando cuándo quiero puedes podrías necesito dime busca buscar "
    "muestra muéstrame lee léeme revisa envía envia manda crea agrega añade borra "
    "elimina recuérdame correo correos calendario nota notas tarea tareas archivo "
    "archivos carpeta clima noticias también tambien sobre entre hay mi tu "
    "favor gracias hola ahora después despues antes de un al se lo le les su "
    "más mas pero muy imagen genera crea haz agrega tengo tienes todavía todavia".split()
)

# Interrogatives lose their accent in the gloss pass ("qué" → "que" = "that"),
# so they are rendered first, while the accent still marks the question.
# Accented forms are interrogative; unaccented ones only right after "¿".
_INTERROGATIVES = (
    (r"cuántos|cuántas|(?<=¿)cuantos|(?<=¿)cuantas", "how many"),
    (r"qué|(?<=¿)que", "what"),
    (r"cuáles|cuál|(?<=¿)cuales|(?<=¿)cual", "which"),
    (r"cómo|(?<=¿)como", "how"),
    (r"dónde|(?<=¿)donde", "where"),
    (r"cuándo|(?<=¿)cuando", "when"),
)
_INTERROGATIVE_RE = re.compile(
    r"(?<![\w\ue001])(?:"
    + "|".join(f"(?P<q{i}>{p})" for i, (p, _) in enumerate(_INTERROGATIVES))
    + r")(?!\w)",
    re.I,
)

_CLITIC = r"(?:me|te|lo|la|los|las|le|les|nos|melo|mela|selo|sela|noslo)?"


def _verb(*stems: str) -> str:
    return "(?:" + "|".join(stems) + ")" + _CLITIC


# Ordered: multi-word phrases precede the single words they contain, because a
# regex alternation takes the first alternative that matches at a position.
# Patterns are matched against accent-stripped lowercase text.
_GLOSSARY: tuple[tuple[str, str], ...] = (
    # Politeness / request framing
    (r"por favor", "please"),
    (r"(?:me )?(?:puedes|podrias|puede|podria|pudieras)", "can you"),
    (r"quiero que", "i want you to"),
    (r"necesito que", "i need you to"),
    (r"(?:me gustaria|quisiera)", "i would like"),
    # Web / browsing
    (r"(?:en|por) (?:la )?(?:web|internet|red)", "on the web"),
    (r"en linea", "online"),
    (r"(?:what|how|que|como) (?:tiempo|clima) (?:hace|hay|esta|tenemos)", "what is the weather"),
    (r"(?:el )?(?:tiempo|clima) (?:en|de|para)", "the weather in"),
    (r"pronostico(?: del tiempo)?", "weather forecast"),
    (r"(?:sitio|pagina) web", "website"),
    (r"sitios web", "websites"),
    (r"paginas web", "websites"),
    # Email
    (r"correos? electronicos?", "email"),
    (r"bandeja de entrada", "inbox"),
    (r"no leidos?", "unread"),
    (r"(?:correo|mensaje) no deseado", "spam"),
    # Notes / tasks / memory
    (r"lista de (?:compras|super|mandado)", "grocery checklist"),
    (r"lista de (?:pendientes|tareas)", "todo list"),
    (r"tareas? programadas?", "scheduled tasks"),
    (r"trabajos? programados?", "scheduled jobs"),
    (r"recuerdame", "remind me"),
    (r"(?:conversaciones|chats) (?:anteriores|pasad[oa]s)", "previous conversations"),
    # Files / UI / media
    (r"espacio de trabajo", "workspace"),
    (r"linea de comandos", "terminal"),
    (r"barra lateral", "sidebar"),
    (r"captura(?:s)? de pantalla", "screenshot"),
    (r"(?:crea|genera|haz|dibuja)(?:me)? (?:una|un) (imagen|dibujo|foto|ilustracion)", "generate an image"),
    # Negation keeps its scope for the English guards.
    (r"no", "do not"),
    # Verbs (imperative, infinitive, with clitics)
    (_verb("busca", "buscar", "busque", "buscame", "googlea"), "search"),
    (_verb("encuentra", "encontrar", "localiza", "localizar"), "find"),
    (_verb("muestra", "mostrar", "muestre", "ensena", "ensenar"), "show"),
    (_verb("enumera", "enumerar", "listar", "lista"), "list"),
    (_verb("lee", "leer", "lea"), "read"),
    (_verb("abre", "abrir", "abra"), "open"),
    (_verb("revisa", "revisar", "revise", "comprueba", "comprobar", "verifica", "verificar", "checa", "checar", "chequea", "consulta", "consultar"), "check"),
    (r"todavia", "yet"),
    (r"tengo", "do i have"),
    (r"tienes", "do you have"),
    (r"(?:resumelo|resumela|resumemelo)", "summarize it"),
    # Negative commands take the subjunctive: "no envíes", "no borres".
    (_verb("envia", "enviar", "envie", "envies", "manda", "mandar", "mande", "mandes"), "send"),
    (_verb("responde", "responder", "responda", "respondas", "contesta", "contestar", "contestes"), "reply"),
    (_verb("reenvia", "reenviar"), "forward"),
    (_verb("crea", "crear", "cree"), "create"),
    (_verb("haz", "hacer", "haga"), "make"),
    (_verb("escribe", "escribir", "escriba"), "write"),
    (_verb("redacta", "redactar"), "draft"),
    (_verb("agrega", "agregar", "anade", "anadir", "agregue", "agregues", "anadas"), "add"),
    (_verb("borra", "borrar", "borres", "elimina", "eliminar", "elimines", "quita", "quitar", "quites", "suprime"), "delete"),
    (_verb("edita", "editar", "modifica", "modificar"), "edit"),
    (_verb("cambia", "cambiar"), "change"),
    (_verb("actualiza", "actualizar"), "update"),
    (_verb("corrige", "corregir", "arregla", "arreglar"), "fix"),
    (_verb("programa", "programar", "programes", "agendar", "agendes"), "schedule"),
    (_verb("reprograma", "reprogramar"), "reschedule"),
    (_verb("mueve", "mover", "muevas"), "move"),
    (_verb("guarda", "guardar", "guardes"), "save"),
    (_verb("recuerda", "recordar"), "remember"),
    (_verb("olvida", "olvidar"), "forget"),
    (_verb("ejecuta", "ejecutar", "ejecutes", "corre", "correr", "corras", "lanza", "lanzar", "lances"), "run"),
    (_verb("descarga", "descargar", "descargues", "baja", "bajar", "bajes"), "download"),
    (_verb("investiga", "investigar"), "research"),
    (_verb("genera", "generar"), "generate"),
    (_verb("transcribe", "transcribir"), "transcribe"),
    (_verb("traduce", "traducir"), "translate"),
    (_verb("resume", "resumir", "resumeme", "resumelo", "resumela"), "summarize"),
    (_verb("navega", "navegar"), "browse"),
    (_verb("cancela", "cancelar", "canceles"), "cancel"),
    (_verb("deten", "detener", "parar"), "stop"),
    (_verb("activa", "activar", "habilita", "habilitar"), "enable"),
    (_verb("desactiva", "desactivar", "deshabilita", "deshabilitar"), "disable"),
    (_verb("archiva", "archivar", "archives"), "archive"),
    (_verb("analiza", "analizar"), "analyze"),
    (_verb("extrae", "extraer"), "extract"),
    (_verb("usa", "usar", "utiliza", "utilizar"), "use"),
    (_verb("dime", "dinos"), "tell me"),
    # Nouns
    (r"correos?", "email"), (r"emails?", "email"), (r"mails?", "mail"),
    (r"mensajes?", "message"), (r"buzon", "mailbox"), (r"asunto", "subject"),
    (r"remitente", "sender"), (r"destinatarios?", "recipient"), (r"adjuntos?", "attachment"),
    (r"borrador(?:es)?", "draft"), (r"contactos?", "contacts"),
    (r"calendario", "calendar"), (r"eventos?", "events"), (r"citas?", "appointments"),
    (r"reunion(?:es)?", "meetings"), (r"agenda", "agenda"),
    (r"notas?", "notes"), (r"tareas?", "tasks"), (r"pendientes?", "todos"),
    (r"recordatorios?", "reminders"), (r"automatizacion(?:es)?", "automations"),
    (r"habilidad(?:es)?", "skills"), (r"memorias?", "memory"),
    (r"documentos?", "documents"), (r"archivos?", "files"), (r"ficheros?", "files"),
    (r"carpetas?", "folders"), (r"directorio", "directory"), (r"repositorio", "repository"),
    (r"comandos?", "command"), (r"navegador", "browser"), (r"noticias", "news"),
    (r"clima", "weather"), (r"internet", "web"), (r"web", "web"),
    (r"paginas?", "page"), (r"sitios?", "sites"), (r"modelos?", "models"),
    (r"servidor(?:es)?", "servers"), (r"configuracion", "settings"), (r"ajustes", "settings"),
    (r"integracion(?:es)?", "integrations"), (r"investigacion", "research"),
    (r"sesion(?:es)?", "sessions"), (r"conversacion(?:es)?", "conversations"),
    (r"temas?", "theme"), (r"panel(?:es)?", "panels"), (r"imagen(?:es)?", "image"),
    (r"fotos?", "photo"), (r"texto", "text"), (r"videos?", "video"),
    (r"ultim[oa]s?", "latest"), (r"recientes?", "recent"), (r"actual(?:es)?", "current"),
    (r"nuev[oa]s?", "new"), (r"tod[oa]s", "all"), (r"hoy", "today"),
    (r"manana", "tomorrow"), (r"ayer", "yesterday"), (r"semana", "week"),
    # Function words
    (r"(?:el|la|los|las)", "the"), (r"(?:un|una|unos|unas)", "a"),
    (r"del", "of the"), (r"de", "of"), (r"en", "in"), (r"y", "and"), (r"o", "or"),
    (r"mis?", "my"), (r"tus?", "your"), (r"sus?", "their"), (r"para", "for"),
    (r"con", "with"), (r"sin", "without"), (r"sobre", "about"), (r"desde", "from"),
    (r"hasta", "until"), (r"que", "that"), (r"cual(?:es)?", "which"),
    (r"cuando", "when"), (r"donde", "where"), (r"como", "how"),
    (r"(?:este|esta|esto)", "this"), (r"(?:estos|estas)", "these"),
    (r"ahora", "now"), (r"tambien", "also"), (r"luego", "then"), (r"despues", "then"),
)

_GLOSS_RE = re.compile(
    r"(?<![\w\ue000])(?:"
    + "|".join(f"(?P<g{i}>{pattern})" for i, (pattern, _) in enumerate(_GLOSSARY))
    + r")(?![\w\ue001])"
)


def _strip_accents(value: str) -> str:
    decomposed = unicodedata.normalize("NFD", value)
    # Keep ñ distinct from n only where it matters: "año" vs "ano" never routes.
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def looks_spanish(text: str) -> bool:
    """True when the request reads as Spanish rather than English."""
    if re.search(r"[¿¡ñÑ]|[áéíóú]\w", text):
        return True
    words = re.findall(r"[a-záéíóúñü]+", text.casefold())
    return sum(word in _SPANISH_WORDS for word in words) >= 2


@lru_cache(maxsize=512)
def spanish_routing_gloss(text: str) -> str | None:
    """English gloss of a Spanish request for intent routing, else None."""
    if not isinstance(text, str) or not text.strip() or not looks_spanish(text):
        return None
    literals: list[str] = []

    def _hold(match: re.Match) -> str:
        literals.append(match.group(0))
        return f"\ue000{len(literals) - 1}\ue001"

    masked = _LITERAL.sub(_hold, text)
    masked = _INTERROGATIVE_RE.sub(
        lambda m: " " + _INTERROGATIVES[int(m.lastgroup[1:])][1], masked)
    lowered = _strip_accents(masked.replace("¿", " ").replace("¡", " ")).casefold()
    translated = _GLOSS_RE.sub(lambda m: _GLOSSARY[int(m.lastgroup[1:])][1], lowered)
    translated = re.sub(r"[ \t]{2,}", " ", translated).strip()
    gloss = _PLACEHOLDER.sub(lambda m: literals[int(m.group(1))], translated)
    return gloss if gloss != text else None

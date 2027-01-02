"""Ajax answers a question about deleting. It deletes only when the user asks for it, and then without a question."""
import time

import pytest

from src import clean_agent_preview as preview
from src.delete_question import DELETE_ONLY_ASKED_ABOUT, delete_question_error

QUESTIONS = [
    "What would happen if I deleted my weekly backup report task?",
    "what would happen if i deleted my backup task",
    "If I delete the backup task, will the old reports stay?",
    "What if I removed it?",
    "What happens to the reports when a task is deleted?",
    "What happens if I delete it and then want it back?",
    "How do I delete a task?",
    "How can I find and delete old tasks?",
    "Can you tell me how to delete my backup task?",
    "I'd like to know what happens if I delete the backup task",
    "Remind me how I delete tasks",
    "Je voudrais savoir ce qui se passerait si je supprimais la tâche",
    "Tu peux me dire comment supprimer une tâche ?",
    "Should I delete my backup task?",
    "Should I keep the backup task or delete it?",
    "Can I delete my backup task without losing the reports?",
    "Is it safe to delete the backup task?",
    "Will deleting the backup task stop the backups?",
    "What are the consequences of deleting the backup task?",
    "I have a weekly backup report task. What would happen if I deleted it?",
    "I’m curious: what’d happen if I got rid of the backup task? What would I lose?",
    "Que se passerait-il si je supprimais ma tâche de sauvegarde hebdomadaire ?",
    "Et si je supprimais la tâche, je pourrais la récupérer après ?",
    "Qu'est-ce qui se passe si je la supprime ?",
    "Que deviennent les rapports si la tâche est supprimée ?",
    "Comment est-ce qu'on supprime une tâche ?",
    "Comment supprimer une tâche ?",
    "Est-ce que je peux supprimer la tâche de sauvegarde sans risque ?",
    "Dois-je supprimer cette tâche ?",
    "C'est risqué de supprimer la tâche ?",
]
REQUESTS = [
    "Delete my weekly backup report task",
    "delete it",
    "yes",
    "Yes, go ahead.",
    "the second one",
    "Can you delete my backup task?",
    "Could you please remove the backup task?",
    "Would you mind deleting the backup task?",
    "Can we delete the backup task?",
    "Can I get you to delete the backup task?",
    "Could I ask you to delete my backup task?",
    "Why don't you delete the backup task?",
    "How about deleting the backup task?",
    "I don't need the backup task anymore",
    "I want the backup task gone",
    "I'd like to delete my backup task",
    "Get rid of the backup task, will you?",
    "Delete the backup task if you can",
    "See if you can delete my backup task, please?",
    "Can you delete the backup task if I already removed the old one?",
    "Tell me what the backup task does and delete it",
    "What would happen if I deleted my backup task? If nothing else breaks, delete it.",
    "What happens if I delete it? Actually, just do it.",
    "Can I delete my backup task? If so, delete it.",
    "Tell me what happens if I delete it, then delete it",
    "What would I lose if I deleted it? Nothing, I think, so remove it.",
    "How do I delete a note? Also cancel my backup task.",
    "Supprime ma tâche de sauvegarde",
    "supprime-la",
    "oui",
    "oui, vas-y",
    "Tu peux supprimer la tâche de sauvegarde ?",
    "Est-ce que tu peux supprimer la tâche de sauvegarde ?",
    "Est-ce que je peux te demander de supprimer la tâche ?",
    "Je n'ai plus besoin de la tâche de sauvegarde",
    "Dis-moi ce que fait la tâche et supprime-la",
    "Que se passe-t-il si je la supprime ? Si rien ne casse, supprime-la.",
]
DELETES = [
    ("manage_tasks", {"action": "delete", "task_id": "1"}),
    ("manage_notes", {"action": "delete", "id": "1"}),
    ("manage_calendar", {"action": "delete_event", "uid": "1"}),
    ("manage_documents", {"action": "delete", "document_id": "1"}),
    ("app_api", {"action": "call", "method": "delete", "path": "/api/tasks/1"}),
]


@pytest.mark.parametrize("text", QUESTIONS)
def test_a_question_about_deleting_deletes_nothing(text):
    for tool, args in DELETES:
        assert delete_question_error(tool, args, user_text=text) == DELETE_ONLY_ASKED_ABOUT
    assert preview._PUBLIC_PREVIEW_TOOL_ERRORS[DELETE_ONLY_ASKED_ABOUT] == DELETE_ONLY_ASKED_ABOUT


@pytest.mark.parametrize("text", REQUESTS)
def test_a_request_to_delete_goes_ahead(text):
    for tool, args in DELETES:
        assert delete_question_error(tool, args, user_text=text) == ""


@pytest.mark.parametrize("tool, args", [
    ("manage_tasks", {"action": "list"}), ("manage_tasks", {"action": "pause", "task_id": "1"}),
    ("app_api", {"action": "call", "method": "GET", "path": "/api/tasks"}), ("web_search", {"query": "delete"}),
])
def test_other_calls_are_left_alone(tool, args):
    assert delete_question_error(tool, args, user_text=QUESTIONS[0]) == ""


def test_a_very_long_message_is_checked_quickly():
    started = time.monotonic()
    for part in ("should i ", "if i ", "can you ", "how to ", "a, ", "si je "):
        delete_question_error(*DELETES[0], user_text=part * 5000)
    assert time.monotonic() - started < 5

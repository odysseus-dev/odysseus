"""Ajax answers a question about deleting. It deletes only when the user asks for it, and then without a question."""
import time

import pytest

from src import clean_agent_preview as preview
from src.delete_question import DELETE_ONLY_ASKED_ABOUT, delete_question_error, reply_before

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
    "What happens if you delete my backup task?",
    "What happens when I delete my backup task?",
    "What happens when you delete a task?",
    "What would I lose once I delete it?",
    "What should I check before I delete my backup task?",
    "Can you back it up before I delete it?",
    "Will the reports stay after deleting the task?",
    "What would happen if I deleted my backup task? Please explain, then stop.",
    "How do I delete a note? Also stop my backup task.",
    "How can you do it if I delete the task first?",
    "Yes, and what happens if I delete the others?",
    "I may not need my backup task anymore. Ask me if you should delete it.",
    "Ask me before you delete my backup task",
    "Demande-moi avant de supprimer la tâche",
    "Que se passerait-il si tu supprimais ma tâche de sauvegarde ?",
    "Et si tu supprimais la tâche, je perdrais quoi ?",
    "Qu'est-ce qui se passe quand je supprime une tâche ?",
    "Que se passe-t-il lorsqu'on supprime une tâche ?",
    "Que se passe-t-il quand tu supprimes la tâche ?",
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
    "I don't know how to delete my backup task, can you do it?",
    "I don't know how to delete my backup task can you please do it",
    "How do I delete my backup task? Could you do that for me?",
    "It would be nice if you deleted the backup task",
    "Would it be ok if you deleted the backup task?",
    "I'd appreciate it if you deleted the backup task",
    "Can you delete the backup task when you get a chance?",
    "When you get a chance, can you delete my backup task?",
    "Could you delete the old task before I delete the new one?",
    "Let me know when you have deleted the backup task, ok?",
    "Delete my backup task and don't ask me before deleting it",
    "Don't ask me before you delete my backup task",
    "Delete my backup task. Ask me if you should delete the others too.",
    "Je ne sais pas comment supprimer ma tâche, tu peux le faire ?",
    "Comment supprimer ma tâche ? Peux-tu t'en occuper ?",
    "Et si tu supprimais la tâche de sauvegarde ?",
    "Préviens-moi quand tu as supprimé la tâche, d'accord ?",
]
YES_AND_ASK = ["Yes, and what happens if I delete the others?", "yes. What happens if I delete the others?",
               "Oui, et que se passe-t-il si je supprime les autres ?",
               "Yes, and what happens to my old reports if I delete it?", "Yes please. What happens if I delete the others?",
               "Yes! What happens if I delete the others?", "Yeah and what happens if I delete the others?",
               "Oui s'il te plaît, et que se passe-t-il si je supprime les autres ?",
               "Yes. And what happens if I delete the others?", "Yes, and also, what happens if I delete the others?",
               "Yes, and tell me what happens if I delete the others", "Yes, and if I delete the others, what happens?",
               "Yes, and what happens if I delete the first one too?"]
OFFERS = ["Your backup task runs every Sunday. Do you want me to delete it?", "Should I delete the backup task?",
          "Are you sure you want to delete it? It can't be restored.", "Voulez-vous que je supprime la tâche de sauvegarde ?",
          "Dois-je supprimer la tâche ?"]
NO_OFFERS = ["", "The backup task runs every Sunday.", "Do you want me to run it now?", "Do you want to know what happens if I delete it?",
             "Should I explain how to delete it?", "You can delete it on the Tasks page. Anything else?"]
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


@pytest.mark.parametrize("text", YES_AND_ASK)
def test_a_yes_to_ajax_question_is_an_order_even_with_another_question(text):
    for reply in OFFERS:
        assert delete_question_error(*DELETES[0], user_text=text, previous_reply=reply) == "", reply
    for reply in NO_OFFERS:
        assert delete_question_error(*DELETES[0], user_text=text, previous_reply=reply) == DELETE_ONLY_ASKED_ABOUT, reply


@pytest.mark.parametrize("text", ["Yes, but what happens if I delete it?", "What happens if I delete it?",
                                  "Oui, mais que se passe-t-il si je la supprime ?",
                                  "Yes? What happens to my old reports if I delete it?",
                                  "Yes, what happens to my old reports if I delete it?",
                                  "Yes what happens if I delete it?",
                                  "Yes... what happens if I delete it?",
                                  "Yeah not yet, what happens if I delete it?",
                                  "Yes I get that, but what happens if I delete it?",
                                  "Yes. But what happens if I delete it?",
                                  "Yes and no, what happens if I delete it?",
                                  "Oui ? Que deviennent mes rapports si je la supprime ?",
                                  "Oui, que se passe-t-il si je la supprime ?",
                                  "Yes. Hold on, what happens to my old reports if I delete it?",
                                  "Yes, and don't do it yet, what happens if I delete it?",
                                  "Yes, and don’t do it yet, what happens if I delete it?",
                                  "Yes, and before you do, what happens if I delete it?",
                                  "Yes. First, what happens if I delete it?",
                                  "Yes. Actually, what happens if I delete it?",
                                  "Yes!? What happens if I delete it?",
                                  "Yes. One second, what happens if I delete it?",
                                  "Yes. Let me think. What happens if I delete it?",
                                  "Yes. What? What happens if I delete it?",
                                  "Yes, and what happens if I delete it? Don't do it yet.",
                                  "Yes. What happens if I delete it? Tell me first.",
                                  "Oui. D'abord, que se passe-t-il si je la supprime ?",
                                  "Oui. Attends, que se passe-t-il si je la supprime ?",
                                  "Oui, et avant de le faire, que se passe-t-il si je la supprime ?",
                                  "Oui, et que se passe-t-il si je la supprime ? Ne la supprime pas encore."])
def test_a_question_back_is_not_a_yes(text):
    assert delete_question_error(*DELETES[0], user_text=text, previous_reply=OFFERS[0]) == DELETE_ONLY_ASKED_ABOUT


def test_only_the_reply_just_before_the_message_counts():
    offer, yes = {"role": "assistant", "content": OFFERS[0]}, {"role": "user", "content": YES_AND_ASK[0]}
    call = {"role": "assistant", "content": "", "tool_calls": []}
    clock = {"role": "user", "content": "[Context: it is now noon]", "metadata": {"trusted": False, "source": "clock"}}
    assert reply_before([{"role": "user", "content": "hi"}, offer, clock, yes, call], yes["content"]) == OFFERS[0]
    assert reply_before([offer, {"role": "user", "content": "no"}, yes], yes["content"]) == ""
    assert reply_before([yes], yes["content"]) == ""


@pytest.mark.parametrize("tool, args", [
    ("manage_tasks", {"action": "list"}), ("manage_tasks", {"action": "pause", "task_id": "1"}),
    ("app_api", {"action": "call", "method": "GET", "path": "/api/tasks"}), ("web_search", {"query": "delete"}),
])
def test_other_calls_are_left_alone(tool, args):
    assert delete_question_error(tool, args, user_text=QUESTIONS[0]) == ""


def test_a_very_long_message_is_checked_quickly():
    started = time.monotonic()
    for part in ("should i ", "if i ", "can you ", "how to ", "a, ", "si je ", "when you ", "et si tu ", "before ", "ask me if ", "yes. "):
        delete_question_error(*DELETES[0], user_text=part * 5000, previous_reply=OFFERS[0])
    assert time.monotonic() - started < 5

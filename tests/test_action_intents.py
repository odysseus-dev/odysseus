import pytest

from src.action_intents import classify_tool_intent
from src.turn_contract import requested_capabilities


def test_calendar_entry_request_promotes_to_agent():
    assert classify_tool_intent("Can you add an entry to my calendar?").needs_tools
    intent = classify_tool_intent("Can you add an entry to my calendar?")
    assert intent.needs_tools
    assert intent.category == "calendar"


def test_calendar_imperative_variants_promote_to_agent():
    assert classify_tool_intent("add lunch with Sam to my calendar tomorrow at noon").needs_tools
    assert classify_tool_intent("schedule a call with Mina next Friday").needs_tools
    assert classify_tool_intent("put dentist appointment on my calendar").needs_tools
    assert classify_tool_intent("Alright. Recreate that same appointment").needs_tools
    assert classify_tool_intent("delete that actually").needs_tools
    assert classify_tool_intent("Okay delete that doctor appointment from the calendar").needs_tools
    assert classify_tool_intent("have another go at adding a test entry to the calendar").needs_tools
    assert classify_tool_intent(
        "Okay so you should be able to create that calendar event for tomorrow at 1:30 p.m. right for me to go to the hardware store"
    )
    assert classify_tool_intent(
        "make it an appointment at 12pm for me to visit the doctor it's tomorrow the 2nd of June 2026"
    )


def test_calendar_read_requests_promote_to_agent():
    assert classify_tool_intent("What upcoming events do I have?").needs_tools
    assert classify_tool_intent("Can you show my next appointments?").needs_tools
    assert classify_tool_intent("Do I have upcoming Taekwondo classes this week?").needs_tools
    assert classify_tool_intent("What's on my calendar tomorrow?").needs_tools
    assert classify_tool_intent("When is my next meeting?").needs_tools


def test_note_todo_and_reminder_actions_promote_to_agent():
    assert classify_tool_intent("add milk to my todo list").needs_tools
    assert classify_tool_intent("take a note that the server needs checking").needs_tools
    assert classify_tool_intent("set a reminder to call Pat at 4pm").needs_tools


def test_email_and_ui_actions_promote_to_agent():
    assert classify_tool_intent("reply to that email").needs_tools
    assert classify_tool_intent("mark those emails as read").needs_tools
    assert classify_tool_intent("open my calendar").needs_tools
    assert classify_tool_intent("turn off web search").needs_tools


def test_research_action_promotes_to_agent():
    assert classify_tool_intent("research cost effective local models").needs_tools
    assert classify_tool_intent("can you look into GPU hosting options").needs_tools


def test_explicit_web_search_promotes_to_agent():
    assert classify_tool_intent("use web search and find a recipe for chocolate chip cookies").needs_tools
    assert classify_tool_intent("do a web search for the best chocolate chip cookies").needs_tools
    assert classify_tool_intent("search the web for current RTX 3090 prices").needs_tools
    assert classify_tool_intent("use web search and find a recipe").category == "web"


def test_chinese_web_lookup_requests_route_to_web_tools():
    intent = classify_tool_intent("帮我查一下这些店铺的地址，我要去打卡")

    assert intent.needs_tools
    assert intent.category == "web"


def test_nearest_place_lookup_promotes_to_web_agent():
    intent = classify_tool_intent("from vasaplan stockholm where is closest parking")
    assert intent.needs_tools
    assert intent.category == "web"


def test_workspace_agent_requests_promote_to_shell_workspace():
    prompts = [
        "fix the bug in this repo",
        "run the tests for this project",
        "debug the server logs",
        "run a performance benchmark on this project",
        "inspect the traceback and patch the code",
    ]
    for prompt in prompts:
        intent = classify_tool_intent(prompt)
        assert intent.needs_tools
        assert intent.category == "workspace"


@pytest.mark.parametrize("prompt", [
    "My flight leaves from terminal 2.",
    "Terminal: 2, Gate: A.",
    "Terminal: North.",
    "Run from the terminal to your gate.",
    "In the terminal, free WiFi is available.",
    "I'm waiting in the terminal.",
    "What is terminal velocity?",
    "Terminal ID 0012 is printed on my card receipt.",
    "Terminal free wifi at the airport?",
    "From the terminal, find a train to the city center.",
    "Do not use the terminal.",
    "How do I open the terminal?",
    "Where is the bus terminal?",
    "Which terminals are connected?",
    "List restaurants in terminal 2.",
    "Can you show me where to eat in terminal 2?",
    "Use terminal 2 for departures.",
    "Check flight status in terminal 2.",
    "Check flight status in the terminal.",
])
def test_incidental_terminal_mentions_stay_in_chat(prompt):
    assert not classify_tool_intent(prompt).needs_tools


@pytest.mark.parametrize("prompt", [
    "Use the terminal to show disk usage.",
    "Can you please open a new terminal?",
    "Use the terminal to check memory usage.",
    "Use the terminal to check server status.",
    "Use the terminal to list memory usage.",
    "Check memory usage in the terminal.",
    "Can you check disk usage in the terminal?",
    "Run the server tests in the terminal.",
    "Check free memory in the terminal.",
    "List installed packages in the terminal.",
    "Can you open the terminal please?",
    "Use the terminal tool to check disk usage.",
    "Open a terminal window.",
    "Run uptime in the terminal.",
    "Run in the terminal: pwd",
    "Run in terminal: pwd",
    "Run ./configure in the terminal.",
    "Run python3.12 --version in the terminal.",
    "In the terminal, check disk usage.",
    "Using the terminal, show disk usage.",
    "In the terminal, please execute uptime.",
    "Run the terminal command pwd.",
    "Run this terminal command: pwd",
    "Execute this terminal command: ls -la",
    "Run the following terminal commands: pwd, ls",
    "Hi! Use the terminal to check uptime.",
    "Just use the terminal.",
    "Which Python version do I have? Use the terminal.",
    "Yes, use the terminal.",
    "I need you to run uptime in the terminal.",
    "Open up a terminal and run uptime.",
    "Launch htop in a terminal.",
    "Show my IP address using the terminal.",
    "Start the dev server in a terminal.",
    "Terminal: npm install",
    "Terminal: python3.12 --version",
    "In the terminal, ls src",
    "List files in the terminal.",
    "Run npm install inside the terminal.",
    "Terminal: pwd",
    "Terminal: echo hello",
])
def test_terminal_requests_keep_workspace_tools(prompt):
    assert classify_tool_intent(prompt).category == "workspace"
    assert requested_capabilities(prompt) == {"shell_files"}


def test_page_references_are_not_mistaken_for_named_computers():
    for prompt in (
        "What heading is visible on that page?",
        "Read it from the current page.",
        "Compare this with the same page.",
    ):
        intent = classify_tool_intent(prompt)
        assert intent.category != "workspace"

    intent = classify_tool_intent("check the service on odysseus")
    assert intent.needs_tools and intent.category == "workspace"


@pytest.mark.parametrize(
    "prompt",
    [
        "Who is Jensen Huang from NVIDIA?",
        "Who is Tim Cook from Apple?",
        "Who is Satya Nadella from Microsoft?",
        "What happened on Monday?",
        "What is the best book on Rome?",
        "Tell me a story from Japan",
        "What is the best GPU from NVIDIA?",
        "Who is running from the police?",
    ],
)
def test_people_and_topics_are_not_mistaken_for_named_computers(prompt):
    assert classify_tool_intent(prompt).reason != "named computer task request"
    assert "shell_files" not in requested_capabilities(prompt)


@pytest.mark.parametrize(
    "prompt",
    [
        "check disk usage on gpu-box",
        "how much free disk on gpu-box?",
        "what's the uptime on nas01",
        "list running processes on gpu-box",
        "is nginx running on gpu-box",
        "is ffmpeg installed on workstation",
        "what is the gpu usage on gpu-box",
        "copy the logs from gpu-box",
        "fetch the config file from prod-db",
        "download the checkpoint from gpu-box",
    ],
)
def test_computer_tasks_on_a_named_host_keep_shell_tools(prompt):
    assert classify_tool_intent(prompt).category == "workspace"
    assert requested_capabilities(prompt) == {"shell_files"}


def test_direct_code_requests_promote_to_workspace_agent():
    prompts = [
        "write a Python function that parses CSV",
        "write answer.json",
        "create app.ts",
        "edit src/app.py",
        "Can you create a script in this project?",
        "edit the React component to show a loading state",
        "I want you to build a small command-line tool",
        "Can you code this in the repo?",
    ]
    for prompt in prompts:
        intent = classify_tool_intent(prompt)
        assert intent.needs_tools
        assert intent.category == "workspace"


def test_code_explanations_stay_plain_chat():
    assert not classify_tool_intent("How do I write a Python function?").needs_tools
    assert not classify_tool_intent("Can you explain how a React component works?").needs_tools


def test_shell_diagnostic_commands_promote_to_agent():
    prompts = [
        "lsblk",
        "run lsblk",
        "df -h",
        "docker ps",
        "nvidia-smi",
        "can you run journalctl -u odysseus",
    ]
    for prompt in prompts:
        intent = classify_tool_intent(prompt)
        assert intent.needs_tools
        assert intent.category in {"shell", "workspace"}


def test_shell_command_explanations_stay_plain_chat():
    assert not classify_tool_intent("How do I use lsblk?").needs_tools
    assert not classify_tool_intent("Can you explain docker ps?").needs_tools


def test_explanatory_calendar_questions_stay_plain_chat():
    assert not classify_tool_intent("How do I add an entry to my calendar?").needs_tools
    assert not classify_tool_intent("What about the built-in Odysseus calendar, is that linked to email?").needs_tools
    assert not classify_tool_intent("Can you explain how calendar reminders work?").needs_tools
    intent = classify_tool_intent("How do I add an entry to my calendar?")
    assert not intent.needs_tools
    assert intent.reason == "explanatory feature question"


def test_contacts_lookup_promotes_to_agent():
    assert message_needs_tools("mi dici il numero di Paolo?")
    assert message_needs_tools("what is the phone number of Mario?")
    assert message_needs_tools("tell me Anna address")
    assert message_needs_tools("cerca Francesca nei contatti")
    assert message_needs_tools("do you have Giorgio phone?")
    assert classify_tool_intent("mi dici il numero di Paolo?").category == "contacts"
    assert classify_tool_intent("look up Marco in contacts").category == "contacts"


def test_files_lookup_promotes_to_agent():
    assert message_needs_tools("leggi il file README")
    assert message_needs_tools("read the CHANGELOG")
    assert message_needs_tools("what's in config.yaml")
    assert message_needs_tools("open Makefile")
    assert message_needs_tools("cosa c'è in server.log")
    assert classify_tool_intent("show me package.json").category == "files"
    assert classify_tool_intent("what does app.py contain").category == "files"
    # UI panel names must NOT be classified as files
    assert classify_tool_intent("open settings").category == "ui"
    assert classify_tool_intent("open my calendar").category == "ui"
    # Explanatory questions must NOT promote
    assert not message_needs_tools("how do I read files?")
    assert not message_needs_tools("what is a file system?")


def test_sessions_lookup_promotes_to_agent():
    assert message_needs_tools("search my chats for the bitcoin discussion")
    assert message_needs_tools("find the conversation about the project")
    assert message_needs_tools("cerca nelle chat il progetto")
    assert message_needs_tools("trova la conversazione sul viaggio")
    assert message_needs_tools("cosa abbiamo detto sul budget")
    assert classify_tool_intent("look through my conversations").category == "sessions"
    # Ambiguous "find" must NOT trigger sessions
    assert not message_needs_tools("find me a restaurant")


def test_router_reports_non_calendar_categories():
    assert classify_tool_intent("reply to that email").category == "email"
    assert classify_tool_intent("open my calendar").category == "ui"
    assert classify_tool_intent("research cost effective local models").category == "research"

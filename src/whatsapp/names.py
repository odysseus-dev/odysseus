"""Agent tool names, kept apart so permission modules can import them cheaply."""

READ_TOOLS = frozenset({
    "whatsapp_list_chats", "whatsapp_read_messages", "whatsapp_search_messages",
    "whatsapp_read_attachment", "whatsapp_list_drafts",
})
DRAFT_TOOLS = frozenset({"whatsapp_save_draft"})
# Every call needs the user's confirmation of the exact recipient and content.
# No permission mode, stored grant or earlier approval replaces it.
SEND_TOOLS = frozenset({"whatsapp_send_message", "whatsapp_send_file"})
ALL_TOOLS = READ_TOOLS | DRAFT_TOOLS | SEND_TOOLS

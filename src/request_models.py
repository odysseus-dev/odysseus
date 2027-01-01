from pydantic import BaseModel, Field
from typing import Optional, List


# Request Models
class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=50000, description="Chat message")
    session: str = Field(..., description="Session ID")
    incognito: bool = Field(default=False, description="Incognito requires /api/chat_stream")
    attachments: Optional[List[str]] = Field(default=[], description="Attachment IDs")
    use_web: Optional[bool] = Field(default=False, description="Enable web search")
    use_research: Optional[bool] = Field(default=False, description="Enable deep research")
    time_filter: Optional[str] = Field(default=None, description="Time filter for search")
    preset_id: Optional[str] = Field(default=None, description="Preset identifier")
    selected_endpoint_id: Optional[str] = Field(default=None, description="Selected model endpoint ID")
    reasoning_effort: Optional[str] = Field(default=None, description="Reasoning effort override")
    

    





class MemoryAddRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=5000, description="Memory text")
    category: str = Field(default="fact", description="Memory category")
    source: str = Field(default="user", description="Memory source")
    session_id: Optional[str] = Field(default=None, description="Associated session ID")





class PresetUpdateRequest(BaseModel):
    """Request model for updating custom preset configuration."""
    name: str = Field(
        "",
        max_length=50,
        description="Character display name (shown next to model name)"
    )
    enabled: bool = Field(
        True,
        description="Whether this character is active"
    )
    show_persona_name: bool = Field(
        True,
        description="Whether to show the persona name in the chat UI"
    )
    temperature: float = Field(
        1.0,
        ge=0.0,
        le=2.0,
        description="Temperature parameter for text generation (0.0-2.0)"
    )
    max_tokens: int = Field(
        0,
        ge=0,
        le=8192,
        description="Maximum number of tokens to generate (0 = no limit)"
    )
    system_prompt: str = Field(
        "",
        max_length=10000,
        description="System prompt to guide assistant behavior (empty = default)"
    )
    inject_prefix: str = Field(
        "",
        max_length=5000,
        description="Text to prepend to each outgoing user message"
    )
    inject_suffix: str = Field(
        "",
        max_length=5000,
        description="Text to append to each outgoing user message"
    )
    thinking_mode: str = Field(
        "",
        pattern="^(|on|off)$",
        description="Thinking override: empty uses the model default"
    )
    persona_memory: str = Field(
        "",
        max_length=6000,
        description="Auto-maintained continuity notes for this persona"
    )
    persona_memory_schema: str = Field(
        "general",
        max_length=40,
        pattern="^(general|health)$",
        description="Schema used by persona memory extraction"
    )


class DirectoryRequest(BaseModel):
    """Request model for directory operations."""
    directory: str = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Path to the directory"
    )





class SessionResponse(BaseModel):
    id: str = Field(..., description="Session ID")
    name: str = Field(..., description="Session name")
    model: str = Field(..., description="Model being used")
    rag: bool = Field(default=False, description="RAG enabled")
    archived: bool = Field(default=False, description="Whether session is archived")
    cwd: Optional[str] = Field(default=None, description="Persisted workspace cwd")
    is_incognito: bool = Field(default=False, description="Whether session is ephemeral incognito")

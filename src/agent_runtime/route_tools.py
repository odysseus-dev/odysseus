"""Tool-schema exclusions applied to what a route offers the model.

Offering a schema is not authority. This filter only decides which schemas the
model can see; execution is still gated by the loop and the dispatcher, and
only a one-use server record can cross the approval boundary. Candidate actions
stay visible after taint so the model can propose the exact call that the
server then seals for user approval.

The filter used to be a closure in `stream_agent_loop` over four enclosing
names. They are explicit arguments now; nothing here reads loop state.
"""
from __future__ import annotations

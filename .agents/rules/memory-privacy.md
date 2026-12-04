---
trigger: model_decision
description: "Apply whenever modifying memory extraction, LangMem prompts, agent system prompts, or memory REST endpoints."
---

# Memory Privacy & Extraction Guardrails

1. **User-Message Grounding:** Background memory extraction must extract strictly from `user_message`. Never extract facts from unconfirmed assistant suggestions or guesses. Only pass the preceding assistant question if `user_message` is a short confirmation (e.g., `"yes"`, `"that one"`).
2. **Deterministic Gate First:** Always run `should_extract_memories(user_message)` before invoking LangMem to skip greetings, trivial acknowledgments, and pure task commands.
3. **Strict Durability & Ownership:**
   - Save only durable, first-person facts about the user.
   - Ignore facts about friends, family, or third parties.
   - Ignore hypotheticals or tentative plans (`"thinking of"`, `"might"`, `"what if"`).
4. **Confidence Filter:** Drop any auto-extracted candidate where `confidence != "high"`.
5. **Sensitive Health Rule:** Never silently auto-extract `health` category facts in background tasks. `health` memories may only be saved via the foreground `save_memory` tool (`source="explicit"`) when explicitly stated or confirmed by the user.
6. **Provenance Tracking:** Always record `source="explicit"` for foreground tool saves and `source="auto_extracted"` for background pipeline saves.
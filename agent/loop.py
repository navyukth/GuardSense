"""Plain tool-calling loop used by Ask, rule authoring and the health agent (no framework needed)."""

import json
import logging

logger = logging.getLogger("guardsense.agent")

MAX_TOOL_CHARS = 2500   # tool output must fit the fixed context window


def tool_spec(name, description, properties=None, required=None):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties or {}, "required": required or []}}}


def truncate(value, limit=MAX_TOOL_CHARS):
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= limit else text[:limit] + f"... [truncated, {len(text) - limit} more chars]"


async def run_tool_loop(llm, system, user, tools, specs, max_steps, model=None, think=False, history=()):
    """tools: name -> async fn(**args). Returns {"answer", "steps": [{tool, args, result}], "hit_limit"}.
    After max_steps tool calls the model must answer without tools."""
    messages = [{"role": "system", "content": system}]
    for q, a in history:     # earlier turns of the conversation, so "and yesterday?" makes sense
        messages += [{"role": "user", "content": q}, {"role": "assistant", "content": a}]
    messages.append({"role": "user", "content": user})
    steps = []
    for _ in range(max_steps + 1):
        final = len(steps) >= max_steps
        result = await llm.chat(messages, model=model, tools=None if final else specs, think=think)
        if not result.tool_calls or final:
            return {"answer": result.content.strip(), "steps": steps, "hit_limit": final and bool(result.tool_calls)}

        messages.append({"role": "assistant", "content": result.content, "tool_calls": result.tool_calls})
        for call in result.tool_calls:
            fn = call.get("function", {})
            name, args = fn.get("name"), fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            try:
                if name not in tools:
                    raise KeyError(f"unknown tool {name!r}; available: {sorted(tools)}")
                output = await tools[name](**args)
            except Exception as e:  # tool errors go back to the model so it can correct itself
                logger.info("tool %s failed: %s", name, e)
                output = {"error": f"{type(e).__name__}: {e}"}
            steps.append({"tool": name, "args": args, "result": output})
            messages.append({"role": "tool", "tool_name": name, "content": truncate(output)})
    return {"answer": "", "steps": steps, "hit_limit": True}

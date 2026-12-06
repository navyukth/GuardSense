"""Phase 9: plain English -> rule JSON. The model only DRAFTS. The server validates the JSON with the
same strict schema the rule engine uses and writes the plain-English restatement itself (not the LLM),
so what you confirm is what will run. Nothing is saved from here."""

import json

from agent.scheduler import INTERACTIVE

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "cameras": {"type": "array", "items": {"type": "string"}},
        "identity": {"type": "object", "properties": {
            "type": {"type": "string", "enum": ["any", "unknown", "known", "people"]},
            "names": {"type": "array", "items": {"type": "string"}}}, "required": ["type"]},
        "time_window": {"type": "object", "properties": {"start": {"type": "string"}, "end": {"type": "string"}},
                        "required": ["start", "end"]},
        "days": {"type": "array", "items": {"type": "string", "enum": DAYS}},
        "min_duration_seconds": {"type": "number"},
        "categories": {"type": "array", "items": {"type": "string"}},
        "actions": {"type": "array", "items": {"type": "object", "properties": {
            "type": {"type": "string", "enum": ["notify", "investigate"]},
            "level": {"type": "string", "enum": ["low", "medium", "high"]}}, "required": ["type"]}},
        "cooldown_seconds": {"type": "number"},
    },
    "required": ["name", "cameras", "identity", "actions"],
}

SYSTEM = """You turn a home owner's sentence into ONE alert rule as JSON. Output JSON only.
Fields: name (short), cameras (list of camera ids, or ["*"] for all), identity ({{"type": "unknown"|"known"|"any"|"people",
"names": [...]}} - names only with type "people"), time_window ({{"start": "HH:MM", "end": "HH:MM"}} 24h, may cross midnight;
omit if no time is mentioned), days (subset of mon..sun; omit for every day), min_duration_seconds (omit unless a duration
is mentioned), actions (list of {{"type": "notify"|"investigate", "level": "low"|"medium"|"high"}}), cooldown_seconds.
Valid camera ids: {cameras}
Known people: {people}
Use only these camera ids and names exactly as written. "Stranger", "someone I don't know" => identity unknown.
"Check it out / look into it" => add an investigate action. Default action: notify, level medium.
"High priority / urgent" => notify with level high. "After 10pm" => time_window 22:00 to 06:00; "at night" => 22:00 to 06:00;
"between 9 and 5" => 09:00 to 17:00. ALWAYS include time_window when the sentence mentions any time.
Example: "tell me if a stranger is at the back door after 11pm" =>
{{"name": "Stranger at back door at night", "cameras": ["back_door"], "identity": {{"type": "unknown"}},
"time_window": {{"start": "23:00", "end": "06:00"}}, "actions": [{{"type": "notify", "level": "medium"}}]}}"""


def _clean(rule):
    """Drops empty optional fields the model tends to emit so strict validation does not reject them."""
    rule = {k: v for k, v in rule.items() if v not in (None, "", [], {})}
    ident = rule.get("identity") or {"type": "any"}
    if ident.get("type") != "people":
        ident.pop("names", None)
    rule["identity"] = ident
    return rule


def _normalise_cameras(rule, cameras):
    """'side gate' -> 'side_gate' when that is unambiguous; anything else is left for the server to flag."""
    by_key = {c.lower().replace(" ", "_").replace("-", "_"): c for c in cameras}
    rule["cameras"] = [by_key.get(str(c).lower().strip().replace(" ", "_").replace("-", "_"), c)
                       for c in rule.get("cameras", ["*"])]
    return rule


class RuleAuthor:
    def __init__(self, settings, llm, scheduler, server):
        self.s, self.llm, self.sched, self.server = settings, llm, scheduler, server

    async def draft(self, text):
        text = (text or "").strip()
        if not text or len(text) > 400:
            raise ValueError("describe the rule in 1-400 characters")

        cameras = (await self.server.get("/internal/cameras"))["camera_ids"]
        people = [p["name"] for p in (await self.server.get("/internal/people"))["people"]]

        async def run():
            messages = [{"role": "system", "content": SYSTEM.format(cameras=", ".join(cameras),
                                                                    people=", ".join(people) or "(none yet)")},
                        {"role": "user", "content": text}]
            error = None
            for _ in range(2):                       # one retry with the server's validation error
                result = await self.llm.chat(messages, model=self.s.llm_model, schema=SCHEMA, temperature=0.1)
                try:
                    rule = _normalise_cameras(_clean(result.json()), cameras)
                except (ValueError, AttributeError):
                    error = "the model did not return valid JSON"
                    continue
                try:
                    check = await self.server.post("/internal/rules/validate", rule)
                except Exception as e:
                    error = str(e)
                    if "400" not in error:
                        break
                    messages += [{"role": "assistant", "content": json.dumps(rule)},
                                 {"role": "user", "content": f"The rule was rejected: {error}. Fix it and output JSON only."}]
                    continue
                return {"ok": check["ok"], "rule": check["rule"], "description": check["description"],
                        "unknown_cameras": check["unknown_cameras"], "unknown_people": check["unknown_people"],
                        "valid_cameras": check["valid_cameras"], "valid_people": check["valid_people"],
                        "source_text": text}
            return {"ok": False, "error": error or "could not draft a rule", "source_text": text}

        return await self.sched.submit("rule_draft", INTERACTIVE, self.s.llm_model, run)

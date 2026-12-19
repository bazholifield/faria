"""The persona workbench: talk to FARIA in text, rate its replies, and revise the persona from your notes.

Tuning a persona by voice means a whole session per change, and remembering what was wrong with the
last one. Here a turn is a line of text, every reply can be rated (too soft, just right, too harsh)
with a note, and "revise" turns those ratings into a proposed edit of the persona text that you
accept or reject. Then you talk again.

The Helm (its Workbench tab) runs this as a one-shot command, JSON in and JSON out, so the Helm
doesn't need FARIA's dependencies:

    echo '{"op": "personas"}' | .venv/bin/python -m faria.tutor.workbench

Ops:
  personas  -> {personas: {name: text}, default}
  turn      {language, persona, persona_text?, history: [{role, content}], message}
            -> {reply, model, usage, cost_usd}
            The system prompt is the one a real spoken session would get: your learner profile, read
            only, the way the dev console's preview builds it. persona_text, when given, replaces
            the persona block, which is how an unsaved draft gets tried.
  revise    {persona, persona_text, feedback: [{learner, reply, rating, note}], wish?}
            -> {text, changes, model, cost_usd}
  save      {persona, text} -> {version}

Text only: no speech, and nothing is written to FARIA's database.
"""
from __future__ import annotations

import json
import re
import sys

import anthropic

from faria.config import load_settings
from faria.db.connection import connect
from faria.domain.correction import Aggressiveness, CorrectionPolicy, CorrectionStyle
from faria.domain.models import TokenUsage
from faria.server.dev import _preview_context
from faria.tutor.brain import TutorBrain
from faria.tutor.pricing import estimate_cost
from faria.tutor.prompts import DEFAULT_PERSONA, PromptSection, assemble_sections, personas, save_persona

# Revising a persona is a writing task about tone, done a few times a day at most: worth the most
# capable model. The server-side fallback answers if a safety classifier declines the request.
REVISE_MODEL = "claude-opus-5-5"
REVISE_BETAS = ["server-side-fallback-2026-07-01"]


def _system(req: dict) -> str:
    settings = load_settings()
    conn = connect(settings.db_path)
    try:
        ctx = _preview_context(conn, settings, req["language"], req.get("persona"), None, None, None)
        policy = CorrectionPolicy(settings.correction, Aggressiveness(ctx.profile.correction_aggressiveness),
                                  CorrectionStyle(ctx.profile.correction_style))
        sections = assemble_sections(ctx, policy.prompt_directives(ctx.focus_patterns, ctx.profile.level_overall),
                                     audio=True)
    finally:
        conn.close()
    if (req.get("persona_text") or "").strip():
        sections[0] = PromptSection(sections[0].name, req["persona_text"].strip())
    return "\n\n".join(s.text for s in sections)


def turn(req: dict) -> dict:
    settings = load_settings()
    history = [{"role": m["role"], "content": m["content"]} for m in req.get("history") or []]
    messages = [*history, {"role": "user", "content": req["message"]}]
    with TutorBrain(settings.models).stream_reply(_system(req), messages) as stream:
        final = stream.get_final_message()
    if final.stop_reason == "refusal":
        return {"reply": "", "refused": True, "model": final.model, "usage": {}, "cost_usd": 0.0}
    usage = TokenUsage.from_usage(final.usage)
    return {"reply": "".join(b.text for b in final.content if b.type == "text").strip(), "model": final.model,
            "usage": {"input": usage.input_tokens, "output": usage.output_tokens,
                      "cache_read": usage.cache_read_tokens, "cache_write": usage.cache_write_tokens},
            "cost_usd": estimate_cost(final.model, usage) or 0.0}


REVISE_PROMPT = """You are helping a language teacher tune the persona of FARIA, a spoken AI language tutor.
The persona text below is the first block of FARIA's system prompt: it sets character and tone only
(teaching method, corrections and the learner's profile are handled by other blocks).

The teacher talked to FARIA and rated some replies "too soft", "just right" or "too harsh", with
notes. Revise the persona so the next replies move the way the ratings ask: keep what the "just
right" replies did, fix what the others did. Change as little as you need; keep the teacher's own
wording where it works, and keep the same format (plain prose or short sections, no new headings
unless needed). Don't add rules about corrections or teaching method.

<persona name="{name}">
{persona}
</persona>

<ratings>
{ratings}
</ratings>
{wish}
Answer with the whole revised persona inside <persona>...</persona>, then two to four short
sentences inside <changes>...</changes> saying what you changed and why, in plain words."""


def revise(req: dict) -> dict:
    load_settings()  # loads .env, so the SDK finds the API key
    ratings = "\n\n".join(
        f"Learner: {f.get('learner', '')}\nFARIA: {f.get('reply', '')}\nRating: {f.get('rating', '')}"
        + (f"\nNote: {f['note']}" if f.get("note") else "")
        for f in req.get("feedback") or [])
    if not ratings:
        raise ValueError("rate a few replies first")
    wish = f"\nThe teacher also says: {req['wish'].strip()}\n" if (req.get("wish") or "").strip() else ""
    prompt = REVISE_PROMPT.format(name=req.get("persona", ""), persona=req["persona_text"].strip(), ratings=ratings, wish=wish)
    client = anthropic.Anthropic()
    msg = client.beta.messages.create(
        model=REVISE_MODEL, max_tokens=8000, betas=REVISE_BETAS,
        extra_body={"fallbacks": "default"},
        messages=[{"role": "user", "content": prompt}],
    )
    if msg.stop_reason == "refusal":
        raise ValueError("The model declined to revise this persona. Try rewording your notes.")
    text = "".join(b.text for b in msg.content if b.type == "text")
    persona = re.search(r"<persona[^>]*>\s*(.*?)\s*</persona>", text, re.S)
    changes = re.search(r"<changes>\s*(.*?)\s*</changes>", text, re.S)
    if not persona:
        raise ValueError("The revision came back without a persona; try again.")
    usage = TokenUsage.from_usage(msg.usage)
    return {"text": persona.group(1).strip(), "changes": changes.group(1).strip() if changes else "",
            "model": msg.model, "cost_usd": estimate_cost(msg.model, usage) or 0.0}


def main() -> int:
    req = json.loads(sys.stdin.read() or "{}")
    op = req.get("op")
    try:
        if op == "personas":
            out = {"personas": personas(), "default": DEFAULT_PERSONA}
        elif op == "turn":
            out = turn(req)
        elif op == "revise":
            out = revise(req)
        elif op == "save":
            out = {"version": save_persona(req["persona"], req["text"])}
        else:
            raise ValueError(f"unknown op {op!r}")
    except (ValueError, KeyError) as e:
        out = {"error": str(e)}
    except anthropic.APIError as e:  # the message only: never the request, which carries the key's headers
        out = {"error": f"The Claude API said: {getattr(e, 'message', None) or type(e).__name__}"}
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

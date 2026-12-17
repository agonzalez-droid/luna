# Models for Luna's chat

Luna chats through `luna/tools/agent.py`: a tool-calling loop that works with any
Ollama model that supports native tools. Local and free by default. `OLLAMA_MODEL`
in `.env` picks the model.

| Model | Pull | RAM | Notes |
|---|---|---|---|
| **qwen2.5:7b** (default) | `ollama pull qwen2.5:7b` | ~6 GB | Best tool-calling of the free ones. Picks the right tool, passes arguments cleanly. |
| llama3.1:8b | `ollama pull llama3.1:8b` | ~6 GB | Close second. Slightly chattier. |
| qwen2.5:3b | `ollama pull qwen2.5:3b` | ~3 GB | For laptops with 8 GB or less. Still calls tools; reasoning is thinner. |
| llama3.2:3b | `ollama pull llama3.2:3b` | ~3 GB | Fallback. Tool calling is hit-or-miss; fine for plain chat. |

Switch models:

```bash
ollama pull qwen2.5:7b
echo OLLAMA_MODEL=qwen2.5:7b >> .env
python -m luna.tools.agent      # REPL to try it
```

## Latency on CPU (no GPU)

Measured on Andres's Latitude 5310 (i5-10310U, no GPU), qwen2.5:3b, `OLLAMA_NUM_CTX=4096`, 2026-10-20:

- First message after a restart: ~60 s (model load + the full prompt read once).
- Plain follow-up: ~14 s.
- A tool call (two model passes): ~45 s.
- Idle warm-up is kept for 30 min (`keep_alive`), then the first message pays the load again.

What keeps it that fast: the system prompt and tool list are static per message so Ollama
reuses its prompt cache; the clock, service states and the memory summary ride on the user
turn instead. Only the 8 core tools are sent unless the message mentions a group (quant
research, property, study, follow-ups, queue, ops), so a 3B model also picks tools better.
`OLLAMA_NUM_CTX` caps memory; raise it only once the machine has proven stable.

A 7B model on this CPU is roughly twice as slow and uses ~6 GB. Step up only if the 3B
answers are not good enough.

## Claude API (recommended for chat)

Set `ANTHROPIC_API_KEY` and `LUNA_CHAT_BACKEND=claude` in `.env`. Chat uses `claude-haiku-5-5`
(about 2 s a reply, ~$0.001 a turn with the cached prompt); the heavy tier (memos, weekly letter)
uses `claude-sonnet-5-5`. Both are checked against `api_cost_cap_usd_month` in the limits file
before every call; past the cap, or with no key, chat falls back to the local Ollama model.
Trade orders, limit changes and small talk never reach either model (`agent.guard`).

### Claude API (details)

Set `LUNA_CHAT_BACKEND=claude` and `ANTHROPIC_API_KEY` in `.env`. Same tools, same memory,
better judgment, costs money. Spend is recorded in `data/llm_spend.sqlite` and shows in the
brief. If the API call fails, the agent falls back to Ollama for that message.

## No model at all

If Ollama is not running, chat still answers the obvious asks by keyword ("brief", "status",
"search my notes ...") and otherwise tells you to start Ollama. Nothing raises.

## OpenClaw

OpenClaw can mount Luna's tools over MCP: `python -m luna.tools.server --mcp`. Luna's own
agent loop exists so she works without OpenClaw; the two share the same tool registry.

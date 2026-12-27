# Testing a deployed Retell agent

`ClaudeTextAdapter` tests a prompt. `RetellChatAdapter`
([src/voice_agent_evals/adapters/retell.py](../src/voice_agent_evals/adapters/retell.py))
tests the agent you deployed: Retell runs its own prompt, model and tools, and
the suite plays the caller, runs the checks and asks the judge.

**Status:** built and tested against a fake Retell API. It has not been run
against a live Retell account. Endpoint and field names were checked against
Retell's API reference in December 2026.

## Set it up

1. In Retell, make a chat agent with the same response engine (prompt and
   functions) as the voice agent you want to test.
2. Point its custom functions at a test backend. **Never run evals against a
   production booking system.** The suite does not check this for you.
3. Add an agent file, for example `agents/booking-line.yaml`:

   ```yaml
   id: booking-line
   name: Booking line on Retell
   description: The deployed booking agent, tested through a chat agent.
   adapter: retell
   retell_agent_id: your_chat_agent_id
   ```

   There is no `prompt` or `model` here, because Retell holds both.
4. Export `RETELL_API_KEY`, and `ANTHROPIC_API_KEY` for the simulated caller
   and the judge.
5. Run one scenario first:
   `vae run --agent booking-line --mode live --scenario 04-opening-hours`

## What it does on a call

1. Opens a chat (`POST /create-chat`). The business facts and the scenario's
   call time go in `retell_llm_dynamic_variables`, under the same names the
   templates in `agents/` use: `business_name`, `business_kind`,
   `business_basics`, `business_facts`, `booking_guide` and `now`.
2. Takes the agent's begin message as the greeting. Without one, it sends
   `[call connected]` and waits for the agent to speak.
3. Sends each caller line (`POST /create-chat-completion`) with an idempotency
   key, so a retry never says the same line twice.
4. Pairs every tool call with its result. A result with `successful: false`
   counts as a failed call in the checks.
5. Ends the chat (`PATCH /end-chat`) when the caller hangs up or the call breaks.

A rate limit, a server error or a dropped connection is retried up to 3 times.
Opening a chat is only retried on a rate limit, because the first try may have
worked. If Retell still fails, that scenario is an `error`, never a pass.

## Limits

- **Live mode only.** Cassettes record Claude API calls, so a replay would miss
  Retell's side. The suite refuses `replay` and `record` for these agents.
- **Cost.** The dollar figure and `--budget-usd` cover the caller and the judge
  only. Retell bills its own usage.
- **Tools.** Bookings and escalations are checked from the tool calls Retell
  reports. The scenario's own mock backend (existing bookings, taken slots) is
  not connected to Retell, so scenarios that need those fixtures need the same
  data in your test backend.
- **Text only.** Speech to text errors, barge in, latency and accents need real
  calls on top of this suite.

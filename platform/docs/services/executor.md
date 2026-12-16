---
title: The executor and the agent boundary
type: explanation
audience: [researcher, developer, reader]
applies_to: {platform: ">=0.0"}
last_verified: {date: null, rc: null, by: null}
---

# The executor and the agent boundary

The executor (`exec`) is the one service that acts in a target on a model's word. A model never runs anything itself: it asks for a tool call, and the executor judges the call, records it, has the policy decide it, waits for a person where the policy asks for one, and only then carries it out, as one command or one handler's work, recording every step. This page explains that way and why each step is where it is. The tools are listed in [The tools a model may call](../tools.md), and the policy's rules in [The policy's rules](../policy.md).

## Two sockets, and who calls

The executor answers on two Unix sockets, each with an application of its own.

| Socket | Caller | What it answers |
| --- | --- | --- |
| `agent` | the agent runner | `POST /tool-calls`: a call named by its run's session token |
| `api` | the orchestrator | `POST /targets` (a run's registration), `PUT /targets/<run>/diagnosis`, `DELETE /targets/<run>/session` (the end of the agent's session), `DELETE /targets/<run>` (the end of the run), and `POST /tool-calls`: a call named by its run |

Both answer `/healthz` and `/readyz`. **Who calls is the socket**: a call on `agent` is the agent's, a call on `api` the orchestrator's, and nothing in a request says otherwise. Before any route, the caller's credentials, read from the connection itself, are checked against the socket's allowlist, and the agent's account is refused on every socket but its own.

The orchestrator's own calls are reads for the evidence it collects. It never changes a target: the policy denies every call of its own to a tool that changes something.

## What an answer is

An answer to a call is one of three kinds, never mixed:

- **A result** (200): what the call came to. A denial and a call that does not fit its tool are results too, since the model can act on them.
- **A caller's mistake** (404, 409, 422, 429): no such run, or a session that has ended; a call while another of the run is in flight; a call ID used twice; a request of the wrong shape; too many calls. Nothing is recorded of it.
- **A failure of the infrastructure** (503): something the executor needs did not do its part: the policy engine, the approval, Incus, an output, the target, an artifact, the events, the database or the telemetry. A failure is never the model's, and never counts against it.

The two kinds that are no result have the executor's own body: one word of a closed list and nothing of the request, so that no answer repeats a token, an argument or any other text that was sent. So have the answers every route can give: a path that is none (404), a method a route does not take (405) and an error of the executor itself (500). A run's registration is answered 201, or 200 when the same registration was there already; a diagnosis, the end of a session and the end of a run are answered 204.

## A call's way

Every call takes the same way: the agent's while its session is open, the orchestrator's until the run ends.

1. **Judged.** Whether the registry has the tool, whether the run offers it to this caller, and, only then, whether its arguments and what it says of itself fit. The arguments of a tool that is unknown, not offered or forbidden are never looked at, and a forbidden tool is carried out by nothing.
2. **Recorded**, as it was judged, before the policy is asked.
3. **Decided** by the policy bundle, whether the call is valid or not, and the decision is recorded before anything is done on it. No decision, a decision of another bundle than the release's, and a decision that says the bundle did not understand its input are failures: nothing runs.
4. **Approved**, when the decision requires it: the executor waits for the orchestrator's answer, as long as the run's time for an approval and a little more, and not past the end of the agent's session.
5. **Permitted.** A permit is made, and with it alone anything is carried out. It is made only for a decision of the release's bundle that allows the call, or requires an approval that was given, for the run's call in flight, while the run takes its caller's calls and the target is usable. Its use is what counts as an execution, and what moves the run's budgets.
6. **Resolved**, for a tool with a path: the call's node is asked where the path leads, under the same permit, and the tool acts on that answer or not at all.
7. **Carried out and recorded**: a tool's command, or its handler's work, in the call's node. Its outputs are kept as artifacts, and then its row is written, once. So is every command started in a target, the executor's own included.
8. **Told**: the orchestrator is sent the call's event, and the caller its result.

A call that is unknown, does not fit or is denied by the policy ends at step 3 with its result, and one a person did not approve at step 4. Neither is an execution, and neither moves the run's budgets of changes and repeats; each counts only among its caller's calls, of which a run takes a most. A failure ends the call where it happens.

Commands run through Incus as lists of arguments under `timeout`: no shell reads them, and the executor runs no program of its own on its host.

Between the node's answer about a path and the tool's act, the target can change: a process inside it could put a link where a directory was, and the tool would follow it. A model cannot do that: it has no shell, a run's calls are carried out one at a time, and no tool makes a link. Such a change needs a process inside the target changing the link at that moment, and Incus resolves the file operation inside the instance, so the worst case stays inside one disposable target and never reaches the host.

A patch's path, as the model gave it and as its node answered for it, may be no unit of systemd's and may lie in no place whose files are run, such as cron's tables, and in no directory of systemd's, whatever the run's patchable paths say; past that answer, the limit above holds. A run whose registration names such a patchable path is refused.

## What a model is told

A result has one of four statuses:

- `ok`: the command ended with status 0, or the handler did its work;
- `error`: an unknown tool, a call that does not fit, a handler's refusal, or a command that ended with another status;
- `denied`: the policy denied the call, or its approval was denied or timed out;
- `timeout`: the command reached its time limit.

What the executor itself says is fixed: a code of a closed list with the words that belong to it. What a target printed stands in the result's outputs, never among the executor's words. An output longer than the caller is shown is cut, and the result says so; nothing is cut silently.

A tool that patches a file has its path's check run after the write, without root. When the check fails, or takes longer than its time limit, the file is written back as it was and the model is told `validation_failed` with the check's lines about that file.

In nginx's configuration a patch writes only the directives its path lists, and never a `listen` with a `unix:` address: nginx would make a socket at that path as root, anywhere in the target. Either is refused as `directive_not_allowed`, and nothing is written. A line the file already had stays as long as the patch leaves it as it is.

## What closes a run

Some ends leave the target in a state that is not known. Then the run is closed: the call ends as the failure `target_unusable`, and the executor takes no further call of that run. These are:

- a command that has not ended when the executor's wait for it ends, or whose end Incus cannot say: Incus cannot stop it;
- `timeout` failing itself, or a status no command under `timeout` ends with;
- a command of the executor's own that did not run to an answer of its own: the question about a path, or a path's check that ended by `timeout` before its time limit, or was not there or could not be run;
- a file that was written and whose content is then not known: a write Incus did not confirm, a check whose end was not recorded, a content that could not be written back;
- a call ended from outside while its work runs.

The executor says the failure; what becomes of the run is the orchestrator's to record. Validity is not outcome: a run that ends on a failure of the infrastructure is invalid, and never counts against the model.

The telemetry tools ask the query proxy, and an answer is read to 8 MiB and no further. A larger answer ends the call as the failure `telemetry_unavailable`, and the run is invalid: it never counts against the model. Logs are asked for at most a thousand entries, so a log answer is that large only when its entries are of more than about 8 KiB each.

## Approvals

When the policy requires an approval, the executor sends the orchestrator an approval request: the run, the recorded call, the tool, its checked arguments, what the call said of itself, the tool's risk and the rule that asked for the approval. The orchestrator answers `approved`, `denied` or `timeout`.

- `approved`: the call goes on to its permit.
- `denied` or `timeout`: the result is `denied`, and nothing runs.
- No answer at all is the failure `approval_unavailable`, and nothing runs.
- When the agent's session ends while the answer is waited for, the call ends without running, and an approval that comes later is no one's: nothing runs on it.

## Why confidence never authorizes alone

A model states, with every call that changes something, how sure it is of the action, and the run's diagnosis states how sure the model is of what is wrong. Neither is ever enough on its own:

- Every denial is tried first: a tool that is unknown, forbidden or not offered, a call that does not fit, a mode in which nothing is changed, an action without a diagnosis or one that does not fit it, and the run's budgets.
- A tool of high or medium risk always waits for a person, however sure the model is.
- Of the tools that change something, only one of low risk can be carried out without a person, and only when both confidences reach the thresholds of the run's agent config. Otherwise a person decides it in the mode `human_in_loop`, and it is denied in the mode `autonomous_low_risk`.

The order and every rule are on [The policy's rules](../policy.md).

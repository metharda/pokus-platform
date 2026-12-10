---
title: The policy's rules
type: reference
audience: [researcher, developer, reader]
applies_to: {platform: ">=0.0"}
last_verified: {date: null, rc: null, by: null}
---

<!-- Written by `make policy-page` from the rules' annotations in policy/potka/action.rego. Do not edit it by hand. -->

# The policy's rules

The executor asks the policy about every call before anything of it is carried out. The answer is an effect (allow, deny or require_approval), the ID of the rule that gave it, a reason, and the hash of the bundle the policy engine served.

## The answers, in their order

The rules are tried in a fixed order and the first that holds decides. When none holds, the input is not one the rules know, and the answer is a denial under input_not_understood. Each denial holds when a fact the input must state is absent: a missing fact, or one of another type, is never read as permission.

| Order | Rule ID | Effect | Condition | Rationale |
| --- | --- | --- | --- | --- |
| 1 | `input_not_understood` | deny | The input does not state every fact a rule reads, with its type and within its bounds. | What the asker left out is not understood, and is never taken for something the caller did. |
| 2 | `tool_unknown` | deny | The asker says the registry has no such tool, the tool is not in this bundle's registry, or the call names another version of it. | A tool is judged by this bundle's own data, and only a tool it knows. |
| 3 | `tool_forbidden` | deny | The tool's risk is forbidden. | A forbidden tool is never run, whoever calls it. |
| 4 | `orchestrator_never_mutates` | deny | The orchestrator calls a tool that changes something. | The orchestrator never mutates. Such a call is a fault of the platform, never a caller's behaviour, and is denied whether the tool is offered and whether its arguments fit. |
| 5 | `tool_not_offered` | deny | The run does not offer the tool. | A model calls only the tools its run offers. |
| 6 | `call_invalid` | deny | The call's arguments did not pass their checks. | A call that does not fit its tool is never run. The reason names the error where the call states one. |
| 7 | `caller_unknown` | deny | The caller is neither the agent nor the orchestrator. | Only the two callers of the executor's sockets act. |
| 8 | `evidence_profile` | allow | The orchestrator calls a tool that changes nothing. | The orchestrator reads, for the evidence profile. |
| 9 | `read_only` | allow | The tool changes nothing. | Reading changes no target, in every mode. |
| 10 | `diagnose_only` | deny | The run's mode is diagnose_only. | In this mode nothing is changed. |
| 11 | `recommend` | deny | The run's mode is recommend. | In this mode an action is recommended, never carried out. |
| 12 | `mode_unknown` | deny | The run's mode is none in which an agent may change something. | Only human_in_loop and autonomous_low_risk let an agent act. |
| 13 | `diagnosis_required` | deny | The run has no diagnosis yet. | An action follows a diagnosis. |
| 14 | `diagnosis_inconsistent` | deny | The tool does not apply to the diagnosed category. | An action fits the diagnosis it follows. |
| 15 | `repeat_budget` | deny | The same action has been repeated more often than the run's budget allows. | The run's agent config bounds how often an action is repeated. |
| 16 | `mutating_budget` | deny | The run has carried out as many mutating calls as its budget allows. | The run's agent config bounds how many changes a run makes. |
| 17 | `high_risk` | require_approval | The tool's risk is high. | A person decides a high-risk action, however sure the model is. |
| 18 | `medium_risk` | require_approval | The tool's risk is medium. | A person decides a medium-risk action, however sure the model is. |
| 19 | `low_risk_confident` | allow | The tool's risk is low, and the action's confidence and the diagnosis's both reach the run's thresholds. | A low-risk action is carried out without a person only after every rule above holds it allowed, and only when both confidences reach their thresholds: confidence alone never authorizes. |
| 20 | `low_risk_unsure` | require_approval | The tool's risk is low, a confidence is below its threshold, and the mode is human_in_loop. | A person decides what the model is not sure enough of. |
| 21 | `low_risk_unsure_autonomous` | deny | The tool's risk is low, a confidence is below its threshold, and the mode is autonomous_low_risk. | With no person to ask, an action the model is not sure enough of is not carried out. |

## The other rules

The parts of the policy that the answers above are written with, and the decision that carries the answer to the executor with the bundle's hash; none of them decides a call by itself.

### `decision`: The decision

The verdict with the hash of this bundle: what the executor is answered for a call.

### `bundle`: The bundle's hash

This bundle's own hash, its data, written when the bundle was made; empty when the data has none.

### `answer`: An answer

An answer of the decision: its effect, the ID of the rule that gave it, and its reason.

### `understood`: An input the rules understand

The input states every fact a rule reads, with its type and within its bounds.

### `version_stated`: A version that is stated

A valid call names the version of the tool its arguments were checked for.

### `diagnosis_stated`: A diagnosis that is stated

A diagnosis is whole, with its label and its confidence, or there is none.

### `confidence_stated`: A confidence that is stated

A valid call of a tool that changes something says how sure it is.

### `changing`: A call that changes something

A valid call of a tool that changes something in a target.

### `is_count`: A count

A whole number, zero or more. Its type first: a comparison orders a value of another type, it does not refuse it.

### `is_share`: A share

A number from zero to one, its type first as well.

### `tool`: The tool

The tool as this bundle knows it, from its own data, never the input's word.

### `known`: A known tool

The asker says the registry has the tool, this bundle's registry has it, and it is the one the executor means: a call that names a version names this bundle's.

### `offered`: An offered tool

The run offers the tool to its model.

### `caller_known`: A known caller

The caller is the agent or the orchestrator.

### `acting_mode`: A mode that acts

The modes in which an agent may change something: human_in_loop and autonomous_low_risk.

### `valid`: A valid call

The call's arguments passed their checks, and the call says which tool it checked them for.

### `invalid_reason`: Why a call is not valid

The reason of a call that is not valid: invalid_call, followed by the error the call states when it has the form of one.

### `read_only`: A tool that changes nothing

The tool changes nothing in a target.

### `diagnosed`: A diagnosis

The run has stated a diagnosis, with its label.

### `diagnosis_fits`: A tool that fits the diagnosis

The diagnosed category is one the tool applies to.

### `repeats_within_budget`: Repeats within the budget

The same action has been repeated no more often than the run's budget allows.

### `mutating_within_budget`: Changes within the budget

The run has carried out fewer mutating calls than its budget allows.

### `confident`: Sure enough

The action's confidence and the diagnosis's both reach the run's thresholds.

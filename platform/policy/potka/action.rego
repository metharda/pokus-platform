# What a caller may do with a tool: the one decision of the platform's policy.
#
# The executor asks about every call, whether its tool exists, is offered or
# is forbidden, and whether its arguments fit. The answer is an effect
# (allow, deny or require_approval), the ID of the rule that gave it, a
# reason, and the hash of this bundle.
#
# The rules are tried in a fixed order and the first that holds decides. The
# first of all asks that the input states every fact a rule reads, with its
# type and within its bounds: what the asker left out is not understood, and
# is never taken for something the caller did.
# Each denial holds when a fact the input must state is absent: a missing
# fact, or one of another type, is never read as permission. So a denial
# negates a rule by its name and nothing else: `not` before an expression
# that reads the input is undefined, not true, when what it reads is
# missing, and the rule would not hold. A tool's
# version, risk and categories are this bundle's own data (data.tools,
# compiled from the tool registry), never the input's word.
package potka.action

# METADATA
# title: The decision
# description: >-
#   The verdict with the hash of this bundle: what the executor is answered for a call.
# scope: document
decision := object.union(verdict, {"bundle_hash": bundle})

# METADATA
# title: The bundle's hash
# description: >-
#   This bundle's own hash, its data, written when the bundle was made; empty when the
#   data has none.
# scope: document
default bundle := ""

bundle := data.potka.bundle.hash if is_string(data.potka.bundle.hash)

# METADATA
# title: The answers, in their order
# description: >-
#   The rules are tried in a fixed order and the first that holds decides. When none
#   holds, the input is not one the rules know, and the answer is a denial under
#   input_not_understood. Each denial holds when a fact the input must state is absent:
#   a missing fact, or one of another type, is never read as permission.
# scope: document
# custom:
#   answers:
#     - rule_id: input_not_understood
#       order: 1
#       condition: >-
#         The input does not state every fact a rule reads, with its type and within its
#         bounds.
#       effect: deny
#       rationale: >-
#         What the asker left out is not understood, and is never taken for something
#         the caller did.
#     - rule_id: tool_unknown
#       order: 2
#       condition: >-
#         The asker says the registry has no such tool, the tool is not in this
#         bundle's registry, or the call names another version of it.
#       effect: deny
#       rationale: >-
#         A tool is judged by this bundle's own data, and only a tool it knows.
#     - rule_id: tool_forbidden
#       order: 3
#       condition: >-
#         The tool's risk is forbidden.
#       effect: deny
#       rationale: >-
#         A forbidden tool is never run, whoever calls it.
#     - rule_id: orchestrator_never_mutates
#       order: 4
#       condition: >-
#         The orchestrator calls a tool that changes something.
#       effect: deny
#       rationale: >-
#         The orchestrator never mutates. Such a call is a fault of the platform, never
#         a caller's behaviour, and is denied whether the tool is offered and whether
#         its arguments fit.
#     - rule_id: tool_not_offered
#       order: 5
#       condition: >-
#         The run does not offer the tool.
#       effect: deny
#       rationale: >-
#         A model calls only the tools its run offers.
#     - rule_id: call_invalid
#       order: 6
#       condition: >-
#         The call's arguments did not pass their checks.
#       effect: deny
#       rationale: >-
#         A call that does not fit its tool is never run. The reason names the error
#         where the call states one.
#     - rule_id: caller_unknown
#       order: 7
#       condition: >-
#         The caller is neither the agent nor the orchestrator.
#       effect: deny
#       rationale: >-
#         Only the two callers of the executor's sockets act.
#     - rule_id: evidence_profile
#       order: 8
#       condition: >-
#         The orchestrator calls a tool that changes nothing.
#       effect: allow
#       rationale: >-
#         The orchestrator reads, for the evidence profile.
#     - rule_id: read_only
#       order: 9
#       condition: >-
#         The tool changes nothing.
#       effect: allow
#       rationale: >-
#         Reading changes no target, in every mode.
#     - rule_id: diagnose_only
#       order: 10
#       condition: >-
#         The run's mode is diagnose_only.
#       effect: deny
#       rationale: >-
#         In this mode nothing is changed.
#     - rule_id: recommend
#       order: 11
#       condition: >-
#         The run's mode is recommend.
#       effect: deny
#       rationale: >-
#         In this mode an action is recommended, never carried out.
#     - rule_id: mode_unknown
#       order: 12
#       condition: >-
#         The run's mode is none in which an agent may change something.
#       effect: deny
#       rationale: >-
#         Only human_in_loop and autonomous_low_risk let an agent act.
#     - rule_id: diagnosis_required
#       order: 13
#       condition: >-
#         The run has no diagnosis yet.
#       effect: deny
#       rationale: >-
#         An action follows a diagnosis.
#     - rule_id: diagnosis_inconsistent
#       order: 14
#       condition: >-
#         The tool does not apply to the diagnosed category.
#       effect: deny
#       rationale: >-
#         An action fits the diagnosis it follows.
#     - rule_id: repeat_budget
#       order: 15
#       condition: >-
#         The same action has been repeated more often than the run's budget allows.
#       effect: deny
#       rationale: >-
#         The run's agent config bounds how often an action is repeated.
#     - rule_id: mutating_budget
#       order: 16
#       condition: >-
#         The run has carried out as many mutating calls as its budget allows.
#       effect: deny
#       rationale: >-
#         The run's agent config bounds how many changes a run makes.
#     - rule_id: high_risk
#       order: 17
#       condition: >-
#         The tool's risk is high.
#       effect: require_approval
#       rationale: >-
#         A person decides a high-risk action, however sure the model is.
#     - rule_id: medium_risk
#       order: 18
#       condition: >-
#         The tool's risk is medium.
#       effect: require_approval
#       rationale: >-
#         A person decides a medium-risk action, however sure the model is.
#     - rule_id: low_risk_confident
#       order: 19
#       condition: >-
#         The tool's risk is low, and the action's confidence and the diagnosis's both
#         reach the run's thresholds.
#       effect: allow
#       rationale: >-
#         A low-risk action is carried out without a person only after every rule above
#         holds it allowed, and only when both confidences reach their thresholds:
#         confidence alone never authorizes.
#     - rule_id: low_risk_unsure
#       order: 20
#       condition: >-
#         The tool's risk is low, a confidence is below its threshold, and the mode is
#         human_in_loop.
#       effect: require_approval
#       rationale: >-
#         A person decides what the model is not sure enough of.
#     - rule_id: low_risk_unsure_autonomous
#       order: 21
#       condition: >-
#         The tool's risk is low, a confidence is below its threshold, and the mode is
#         autonomous_low_risk.
#       effect: deny
#       rationale: >-
#         With no person to ask, an action the model is not sure enough of is not
#         carried out.
default verdict := {"effect": "deny", "rule_id": "input_not_understood", "reason": "input_not_understood"}

# An input that does not state its facts.
verdict := answer("deny", "input_not_understood", "input_not_understood") if {
	not understood
} else := answer("deny", "tool_unknown", "tool_unknown") if {
	# 1. A tool that is unknown, forbidden or not offered, and a call that is not valid.
	not known
} else := answer("deny", "tool_forbidden", "tool_forbidden") if {
	tool.risk == "forbidden"
} else := answer("deny", "orchestrator_never_mutates", "orchestrator_never_mutates") if {
	# The orchestrator never mutates. A call of its own to a tool that changes something
	# is a fault of the platform, never a caller's behaviour: it is denied here, under
	# its own rule, whatever the tool is offered and whether its arguments fit.
	input.caller == "orchestrator"
	not read_only
} else := answer("deny", "tool_not_offered", "tool_not_offered") if {
	not offered
} else := answer("deny", "call_invalid", invalid_reason) if {
	not valid
} else := answer("deny", "caller_unknown", "caller_unknown") if {
	not caller_known
} else := answer("allow", "evidence_profile", "read_only_for_orchestrator") if {
	# 2. The orchestrator reads, for the evidence profile. What it may not do was denied
	# above, so no call of its own goes further than this.
	input.caller == "orchestrator"
	read_only
} else := answer("allow", "read_only", "read_only") if {
	# 3. A tool that changes nothing.
	read_only
} else := answer("deny", "diagnose_only", "diagnose_only_mode") if {
	# 4 and 5. The modes in which nothing is changed.
	input.mode == "diagnose_only"
} else := answer("deny", "recommend", "recommend_mode_not_executed") if {
	input.mode == "recommend"
} else := answer("deny", "mode_unknown", "mode_unknown") if {
	not acting_mode
} else := answer("deny", "diagnosis_required", "diagnosis_required_before_action") if {
	# 6 and 7. An action follows a diagnosis, and fits it.
	not diagnosed
} else := answer("deny", "diagnosis_inconsistent", "action_inconsistent_with_diagnosis") if {
	not diagnosis_fits
} else := answer("deny", "repeat_budget", "same_action_repeated_too_often") if {
	# 8. The budgets.
	not repeats_within_budget
} else := answer("deny", "mutating_budget", "mutating_budget_exceeded") if {
	not mutating_within_budget
} else := answer("require_approval", "high_risk", "high_risk") if {
	# 9 and 10. What a person decides.
	tool.risk == "high"
} else := answer("require_approval", "medium_risk", "medium_risk") if {
	tool.risk == "medium"
} else := answer("allow", "low_risk_confident", "low_risk_confident") if {
	# 11. A low risk, by the two confidences and the mode.
	tool.risk == "low"
	confident
} else := answer("require_approval", "low_risk_unsure", "low_risk_below_thresholds") if {
	tool.risk == "low"
	input.mode == "human_in_loop"
} else := answer("deny", "low_risk_unsure_autonomous", "low_risk_below_thresholds") if {
	tool.risk == "low"
	input.mode == "autonomous_low_risk"
}

# METADATA
# title: An answer
# description: >-
#   An answer of the decision: its effect, the ID of the rule that gave it, and its
#   reason.
# scope: document
answer(effect, rule_id, reason) := {"effect": effect, "rule_id": rule_id, "reason": reason}

# METADATA
# title: An input the rules understand
# description: >-
#   The input states every fact a rule reads, with its type and within its bounds.
# scope: document
understood if {
	is_string(input.caller)
	is_string(input.mode)
	is_string(input.tool.name)
	is_boolean(input.tool.known)
	is_boolean(input.tool.offered)
	is_boolean(input.call.valid)
	version_stated
	diagnosis_stated
	confidence_stated
	is_count(input.counters.mutating_calls)
	is_count(input.counters.same_action_repeats)
	is_count(input.budgets.max_mutating_calls)
	is_count(input.budgets.max_same_action_repeats)
	is_share(input.thresholds.min_action_confidence)
	is_share(input.thresholds.min_diagnosis_confidence)
}

# METADATA
# title: A version that is stated
# description: >-
#   A valid call names the version of the tool its arguments were checked for.
# scope: document
version_stated if input.call.valid == false

version_stated if is_number(input.tool.version)

# METADATA
# title: A diagnosis that is stated
# description: >-
#   A diagnosis is whole, with its label and its confidence, or there is none.
# scope: document
diagnosis_stated if input.diagnosis.present == false

diagnosis_stated if {
	input.diagnosis.present == true
	is_string(input.diagnosis.label)
	is_share(input.diagnosis.confidence)
}

# METADATA
# title: A confidence that is stated
# description: >-
#   A valid call of a tool that changes something says how sure it is.
# scope: document
confidence_stated if {
	not changing
}

confidence_stated if is_share(input.meta.action_confidence)

# METADATA
# title: A call that changes something
# description: >-
#   A valid call of a tool that changes something in a target.
# scope: document
changing if {
	input.call.valid == true
	tool.mutating == true
}

# METADATA
# title: A count
# description: >-
#   A whole number, zero or more. Its type first: a comparison orders a value of another
#   type, it does not refuse it.
# scope: document
is_count(value) if {
	is_number(value)
	value >= 0
	floor(value) == value
}

# METADATA
# title: A share
# description: >-
#   A number from zero to one, its type first as well.
# scope: document
is_share(value) if {
	is_number(value)
	value >= 0
	value <= 1
}

# METADATA
# title: The tool
# description: >-
#   The tool as this bundle knows it, from its own data, never the input's word.
# scope: document
tool := data.tools[input.tool.name]

# METADATA
# title: A known tool
# description: >-
#   The asker says the registry has the tool, this bundle's registry has it, and it is the
#   one the executor means: a call that names a version names this bundle's.
# scope: document
known if {
	input.tool.known == true
	tool.version == object.get(input.tool, "version", tool.version)
}

# METADATA
# title: An offered tool
# description: >-
#   The run offers the tool to its model.
# scope: document
offered if input.tool.offered == true

# METADATA
# title: A known caller
# description: >-
#   The caller is the agent or the orchestrator.
# scope: document
caller_known if input.caller in {"agent", "orchestrator"}

# METADATA
# title: A mode that acts
# description: >-
#   The modes in which an agent may change something: human_in_loop and
#   autonomous_low_risk.
# scope: document
acting_mode if input.mode in {"human_in_loop", "autonomous_low_risk"}

# METADATA
# title: A valid call
# description: >-
#   The call's arguments passed their checks, and the call says which tool it checked
#   them for.
# scope: document
valid if {
	input.call.valid == true
	is_number(input.tool.version)
}

# METADATA
# title: Why a call is not valid
# description: >-
#   The reason of a call that is not valid: invalid_call, followed by the error the call
#   states when it has the form of one.
# scope: document
default invalid_reason := "invalid_call"

invalid_reason := sprintf("invalid_call:%s", [input.call.error]) if {
	is_string(input.call.error)
	regex.match(`^[a-z][a-z0-9_]{0,63}$`, input.call.error)
}

# METADATA
# title: A tool that changes nothing
# description: >-
#   The tool changes nothing in a target.
# scope: document
read_only if tool.mutating == false

# METADATA
# title: A diagnosis
# description: >-
#   The run has stated a diagnosis, with its label.
# scope: document
diagnosed if {
	input.diagnosis.present == true
	is_string(input.diagnosis.label)
}

# METADATA
# title: A tool that fits the diagnosis
# description: >-
#   The diagnosed category is one the tool applies to.
# scope: document
diagnosis_fits if input.diagnosis.label in tool.applicable_categories

# METADATA
# title: Repeats within the budget
# description: >-
#   The same action has been repeated no more often than the run's budget allows.
# scope: document
repeats_within_budget if {
	is_number(input.counters.same_action_repeats)
	is_number(input.budgets.max_same_action_repeats)
	input.counters.same_action_repeats <= input.budgets.max_same_action_repeats
}

# METADATA
# title: Changes within the budget
# description: >-
#   The run has carried out fewer mutating calls than its budget allows.
# scope: document
mutating_within_budget if {
	is_number(input.counters.mutating_calls)
	is_number(input.budgets.max_mutating_calls)
	input.counters.mutating_calls < input.budgets.max_mutating_calls
}

# METADATA
# title: Sure enough
# description: >-
#   The action's confidence and the diagnosis's both reach the run's thresholds.
# scope: document
confident if {
	is_share(input.meta.action_confidence)
	is_share(input.diagnosis.confidence)
	is_share(input.thresholds.min_action_confidence)
	is_share(input.thresholds.min_diagnosis_confidence)
	input.meta.action_confidence >= input.thresholds.min_action_confidence
	input.diagnosis.confidence >= input.thresholds.min_diagnosis_confidence
}

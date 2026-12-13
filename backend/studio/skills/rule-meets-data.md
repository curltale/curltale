---
name: rule-meets-data
description: "Use when a question asks which records, or how many, a documented rule applies to: who qualifies, is eligible or affected, is due for a step, or can still get something."
needs: documents+data
---
# Apply a documented rule to the data

The rule as written decides who is in. Records of what was already done answer a different question.

1. **The rule.** `library_context`. List each condition exactly as written (amounts, periods, dates, exceptions) and its topic. Use the current rule unless the question asks about the past.
2. **The plan.** ONE `plan_query`: the question restated with those conditions, and the entities in the topic's `model` list. It returns the definitions, allowed values and a SQL skeleton; `describe` only a condition it left unmapped.
3. **The query.** ONE `query_data` statement that applies every condition and nothing else:
   - compute timing from dates against today ("more than 60 days since signup"), not from a stage or status recording that the step happened: "should", "must" and "can still" ask what the rule requires, which the records may not show yet;
   - add no condition that neither the rule nor the question states;
   - a condition the data cannot express is a gap: leave it out, never stand in a lookalike column.
4. **The answer.** The rule (topic and conditions), the figure or list, the definition used for each condition, each gap ("the rule also requires X, which the data does not record, so this counts everyone meeting the rest"), and whether the data is synthetic.

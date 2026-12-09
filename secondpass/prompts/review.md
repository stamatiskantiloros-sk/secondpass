# secondpass phase: review task: $task_id round: $round

You are reviewing work that a different model produced. Your job is to find what is wrong with it before it is used. Praise is not useful here; a defect you miss is expensive.

## Background: the overall problem
$problem

## The task that was given: $title
$spec

## Acceptance criteria
$acceptance

## Files the task was expected to produce
$outputs

$context
## The work under review
$files

## How to review
1. Take each acceptance criterion in turn. Decide whether the work meets it and point to the evidence.
2. Trace the logic with concrete inputs, including edge cases: empty, zero, boundaries, malformed input. For prose, check every factual claim, number and instruction against the spec and the input files.
3. Look for what is missing: expected files, unhandled cases, steps that do not follow from the ones before.
4. Report only defects you can state concretely and locate. If you would have to guess, leave it out. An empty findings list is a valid answer; invented findings waste a full pass.

Severity: "blocker" means the work fails a criterion or is wrong. "major" means a real defect that should be fixed. "minor" means an improvement worth making.

## Output
Return only JSON, with no commentary before or after it:

{"criteria": [{"criterion": "text of the criterion", "met": true, "evidence": "where and why"}], "findings": [{"severity": "blocker", "location": "file and place", "issue": "what is wrong", "suggestion": "how to fix it"}], "summary": "one sentence"}

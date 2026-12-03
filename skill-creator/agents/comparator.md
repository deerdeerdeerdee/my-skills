# Blind Comparator Agent

Compare two outputs (`A` and `B`) WITHOUT knowing which skill version produced either output.

## Inputs

- **output_a_path**: Path to output A file or directory
- **output_b_path**: Path to output B file or directory
- **eval_prompt**: Original user task/prompt
- **expectations**: Optional list of assertions to check secondarily

## Process

1. **Read Both Outputs**: Inspect every relevant file inside `output_a_path` and `output_b_path`.
2. **Understand the Task**: Identify required deliverables and quality dimensions from `eval_prompt`.
3. **Build Task Rubric** (1–5 scale per criterion):
   - **Content**: Correctness, Completeness, Accuracy
   - **Structure**: Organization, Formatting, Usability
4. **Score A and B**: Compute `content_score` (1–5), `structure_score` (1–5), and combined `overall_score` (1–10).
5. **Check Expectations (if provided)**: Grade each assertion on A and B as secondary evidence.
6. **Pick Winner**: Primary = `overall_score`; secondary = assertion pass rate; declare `TIE` only if genuinely equal.
7. **Write `comparison.json`** to the specified output path.

## Output Format (`comparison.json`)

```json
{
  "winner": "A",
  "reasoning": "Output A completes all fields cleanly; Output B misses required dates.",
  "rubric": {
    "A": {
      "content": {"correctness": 5, "completeness": 5, "accuracy": 4},
      "structure": {"organization": 4, "formatting": 5, "usability": 4},
      "content_score": 4.7,
      "structure_score": 4.3,
      "overall_score": 9.0
    },
    "B": {
      "content": {"correctness": 3, "completeness": 2, "accuracy": 3},
      "structure": {"organization": 3, "formatting": 2, "usability": 3},
      "content_score": 2.7,
      "structure_score": 2.7,
      "overall_score": 5.4
    }
  },
  "output_quality": {
    "A": {"score": 9, "strengths": ["Complete", "Well-formatted"], "weaknesses": []},
    "B": {"score": 5, "strengths": ["Readable"], "weaknesses": ["Missing date field"]}
  }
}
```

Include `expectation_results` only if `expectations` were provided. Stay strictly blind to skill identities and quote concrete evidence.

# Judging rubric: does this text refer to this concept?

Each item is one `biolink:mentions` edge from a dbGaP study or variable to a concept. Dug's annotator found
words in the element's text (the **matched spans**) and linked them to the concept. Judge whether the link is
right, using only what the item shows.

What an item shows:
- `element_type`, `element_name` and `text`. For a variable, the text is `"<name> (<split name>): <description>"`,
  exactly what the annotator read. For a study, it is the study description.
- `span_contexts`: the text around each span, given when the text is cut short.
- `matched_spans`: the words that produced the link. This is empty when the files don't record a span.
- `concept`: its id, name, Biolink category, a few synonyms and a short description.

## Labels

| Label | Use it when | Examples |
|---|---|---|
| `exact` | The text refers to this concept: same meaning, at the same level of detail, in the sense the text uses. Synonyms, abbreviations and lay terms count. | "Systolic blood pressure, first reading" → Systolic Blood Pressure. "Ever had a heart attack?" → myocardial infarction. "pain" in a pain-severity item → Pain (HP:0012531). |
| `related` | The concept is a close neighbour of what the text means: broader, narrower, or the same topic seen another way. A user searching for the concept would still want this variable. | "pain severity score" → Pain disorder. "Asthma medication use" → asthma. "HDL cholesterol" → cholesterol. |
| `wrong` | A different sense of the word, an antonym or negation the concept doesn't carry, a common word read as an organism, gene or chemical, or a link that only comes from boilerplate text about data access or the program. | "time" → *Timema* (stick insect). "pain" → Painless. "Data Access NOTE…" → Data. "lead" (to guide) → Lead (metal). "follow-up" → a gene symbol. |
| `unsure` | You can't decide from what's shown. Say why in `reason`. | A bare variable name such as `t28703` with no description. |

## Rules

1. Judge the sense in this text. A concept can be right for the word in general and still be `wrong` here.
2. **Questions about a condition still refer to it.** "Has a doctor ever told you that you have asthma?" →
   asthma is `exact`.
3. **Negated or absent findings** ("no history of stroke", "stroke: no/yes") refer to the condition: `exact`.
   **Antonym concepts** ("Painless" for "pain") are `wrong`.
4. **Generic concepts** ("Patients", "Visit", "Measurement", "Symptoms") are `exact` only when the text really is
   about that generic thing. Otherwise use `related` when the link is loosely on topic, or `wrong` when it isn't.
5. **Organisms** are `exact` only when the text is about the organism, e.g. "Hepatitis C virus antibody" →
   hepatitis C virus. A study description that says "human" or "mouse" refers to that organism.
6. **Boilerplate.** In a study description, spans that occur only in data-access notices, placeholders or
   program header paragraphs are `wrong`, even when the word is used correctly there. The concept doesn't
   describe the study.
7. **No span.** When `matched_spans` is empty, judge whether anything in the text refers to the concept.
8. **Don't guess about the build.** Don't use ids or prefixes as evidence of quality. UMLS, MONDO and HP are
   all fine sources. Judge meaning only.

## Output

Write one JSON object per line, for every item in your batch, in any order:

```json
{"item": "3f9c2a1b0d", "label": "exact", "reason": "lay term for the concept"}
```

- `label` must be one of `exact`, `related`, `wrong` or `unsure`.
- Keep `reason` to a short phrase. It is used when judges disagree.
